# coding=utf-8
"""FilaMan plugin for OctoPrint: pick the spool per tool and book filament usage."""
from __future__ import absolute_import, division, print_function, unicode_literals

import collections
import datetime
import json
import logging
import os
import threading
import time
import uuid

import flask
import octoprint.plugin

from . import client as fm_client
from . import spools as fm_spools
from . import usage as fm_usage
from .extrusion import ExtrusionCounter

__plugin_name__ = "FilaMan"
__plugin_pythoncompat__ = ">=3.9,<4"

CHECKPOINT_INTERVAL = 15.0
REFRESH_INTERVAL = 60.0
LIST_CACHE_SECONDS = 30.0
SUGGESTION_TTL = 600.0
BASELINE_GAP = 600.0
MAX_TOOLS = 64
AUTOSET_MODES = ("off", "confirm", "auto")
ACTIVE_PRINT_EVENTS_END = ("PrintDone", "PrintFailed", "PrintCancelled")

DEFAULT_SETTINGS = {
    "url": "",
    "api_key": "",
    "verify_tls": True,
    "selected_spools": {},
    "autoset_mode": "off",
    "autoset_tool": 0,
    "autoset_interval": 5,
    "autoset_device_id": None,
    "location_id": None,
    "restore_location": True,
    "check_before_print": True,
    "warn_low_margin_g": 0,
    "track_usage": True,
}


def _valid_id(value):
    return isinstance(value, int) and not isinstance(value, bool) and value >= 1


def _convert_locations(raw):
    out = []
    for loc in raw:
        if isinstance(loc, dict) and _valid_id(loc.get("id")):
            out.append({"id": loc["id"], "name": str(loc.get("name") or "")[:200]})
    return out


class _Config(object):
    """Immutable snapshot of the settings the workers need."""

    def __init__(self, settings):
        def get(key):
            return settings.get([key])

        raw_url = get("url") or ""
        self.url_error = False
        try:
            self.url = fm_client.normalize_url(raw_url)
        except ValueError:
            self.url, self.url_error = "", True
        self.api_key = get("api_key") or ""
        if not isinstance(self.api_key, str):
            self.api_key = ""
        self.verify_tls = bool(get("verify_tls"))
        mode = get("autoset_mode")
        self.autoset_mode = mode if mode in AUTOSET_MODES else "off"
        self.autoset_tool = self._int(get("autoset_tool"), 0, 0, MAX_TOOLS - 1)
        self.autoset_interval = self._int(get("autoset_interval"), 5, 2, 60)
        device = get("autoset_device_id")
        self.autoset_device_id = str(device) if device not in (None, "") else None
        loc = get("location_id")
        self.location_id = loc if _valid_id(loc) else None
        self.restore_location = bool(get("restore_location"))
        self.check_before_print = bool(get("check_before_print"))
        margin = fm_spools.num(get("warn_low_margin_g"))
        self.warn_low_margin_g = margin if margin is not None and margin >= 0 else 0.0
        self.track_usage = bool(get("track_usage"))

    @staticmethod
    def _int(value, default, low, high):
        try:
            if isinstance(value, bool):
                raise ValueError
            value = int(float(value))
        except (TypeError, ValueError, OverflowError):
            return default
        return max(low, min(high, value))

    @property
    def configured(self):
        return bool(self.url and self.api_key)

    def identity(self):
        return (self.url, self.api_key, self.verify_tls)


class FilaManPlugin(
    octoprint.plugin.SettingsPlugin,
    octoprint.plugin.TemplatePlugin,
    octoprint.plugin.AssetPlugin,
    octoprint.plugin.BlueprintPlugin,
    octoprint.plugin.EventHandlerPlugin,
    octoprint.plugin.StartupPlugin,
    octoprint.plugin.ShutdownPlugin,
):
    def __init__(self):
        super(FilaManPlugin, self).__init__()
        self._lock = threading.RLock()  # guards counter, selection and print flags
        self._ckpt_lock = threading.RLock()  # always taken BEFORE self._lock
        self._counter = ExtrusionCounter()
        self._print_active = False
        self._job_note = "OctoPrint"
        self._ckpt_id = uuid.uuid4().hex
        self._ckpt_dirty = False
        self._ckpt_last_write = 0.0
        self._ckpt_last_written = None
        self._selected = {}  # int tool -> spool id
        self._spool_cache = {}  # spool id -> slim spool
        self._list_cache = (0.0, None)
        self._loc_cache = (0.0, None)
        self._missing_notified = set()
        self._connected = None
        self._error = None
        self._suggestion = None
        self._suggestion_expires = 0.0
        self._autoset_baseline = None
        self._autoset_last_ok = 0.0
        self._poll_lock = threading.Lock()
        self._prev_loc = {}
        self._cfg = None
        self._queue = None
        self._ckpt = None
        self._sender = None
        self._data_dir = None
        self._running = False
        self._tasks = collections.deque()
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._worker = None
        self._poller = None
        self._poller_stop = None
        self._refresh_due = 0.0

    # ---------------------------------------------------------------- settings

    def get_update_information(self):
        return {
            "filaman": {
                "displayName": "FilaMan",
                "displayVersion": self._plugin_version,
                "type": "github_release",
                "user": "Fire-Devils",
                "repo": "filaman-octoprint-plugin",
                "current": self._plugin_version,
                "pip": "https://github.com/Fire-Devils/filaman-octoprint-plugin/archive/{target_version}.zip",
            }
        }

    def get_settings_defaults(self):
        return json.loads(json.dumps(DEFAULT_SETTINGS))

    def get_settings_version(self):
        return 1

    def get_settings_restricted_paths(self):
        return {"admin": [["api_key"], ["url"]], "never": [["selected_spools"]]}

    def on_settings_load(self):
        data = super(FilaManPlugin, self).on_settings_load()
        stored = bool(self._settings.get(["api_key"]))
        data["api_key"] = ""  # the stored key is never sent to a browser
        data["api_key_set"] = stored and self._permission_ok("SETTINGS")
        return data

    def on_settings_save(self, data):
        data = dict(data) if isinstance(data, dict) else {}
        # Not editable through the settings dialog: stale values would override
        # the live selection / are derived values.
        data.pop("selected_spools", None)
        data.pop("api_key_set", None)
        key = data.get("api_key")
        if not isinstance(key, str) or not key.strip():
            data.pop("api_key", None)  # empty keeps the stored key
        else:
            data["api_key"] = key.strip()
        if not isinstance(data.get("url"), str):
            data.pop("url", None)  # hidden from this user (restricted path): keep it
        if "url" in data:
            data["url"] = data["url"].strip()
        if "api_key" not in data:
            # The stored key belongs to the stored address and TLS setting: never send
            # it elsewhere or over a less protected connection.
            moved = "url" in data and not self._same_server(data["url"], self._settings.get(["url"]))
            weaker = (
                "verify_tls" in data
                and not data["verify_tls"]
                and bool(self._settings.get(["verify_tls"]))
            )
            if moved or weaker:
                data["api_key"] = ""
        self._sanitize_settings(data)
        old = self._cfg.identity() if self._cfg else None
        result = super(FilaManPlugin, self).on_settings_save(data)
        self._reload_config()
        if old is not None and self._cfg.identity() != old:
            with self._lock:
                self._autoset_baseline = None
                self._suggestion = None
                self._connected = None
                self._error = None
                self._spool_cache = {}
                self._list_cache = (0.0, None)
                self._loc_cache = (0.0, None)
                self._missing_notified = set()
        self._request_refresh()
        self._send_state()
        return result

    @staticmethod
    def _same_server(url, stored):
        """True when both addresses are equal after normalization."""
        try:
            return fm_client.normalize_url(url) == fm_client.normalize_url(stored or "")
        except ValueError:
            return False

    @staticmethod
    def _sanitize_settings(data):
        if "autoset_mode" in data and data["autoset_mode"] not in AUTOSET_MODES:
            data["autoset_mode"] = "off"
        for key, default, low, high in (
            ("autoset_interval", 5, 2, 60),
            ("autoset_tool", 0, 0, MAX_TOOLS - 1),
        ):
            if key in data:
                data[key] = _Config._int(data[key], default, low, high)
        if "location_id" in data and not _valid_id(data["location_id"]):
            data["location_id"] = None
        if "autoset_device_id" in data:
            dev = data["autoset_device_id"]
            data["autoset_device_id"] = str(dev).strip() or None if dev is not None else None
        if "warn_low_margin_g" in data:
            margin = fm_spools.num(data["warn_low_margin_g"])
            data["warn_low_margin_g"] = margin if margin is not None and margin >= 0 else 0
        for key in ("verify_tls", "restore_location", "check_before_print", "track_usage"):
            if key in data:
                data[key] = bool(data[key])

    # ------------------------------------------------------------ mixin: UI

    def get_template_configs(self):
        return [
            dict(type="sidebar", name="FilaMan", template="filaman_sidebar.jinja2",
                 custom_bindings=True, icon="fas fa-fill-drip"),
            dict(type="settings", name="FilaMan", template="filaman_settings.jinja2",
                 custom_bindings=True),
            dict(type="generic", template="filaman_modals.jinja2"),
        ]

    def is_template_autoescaped(self):
        return True

    def get_assets(self):
        return {"js": ["js/filaman.js"], "css": ["css/filaman.css"]}

    def is_blueprint_csrf_protected(self):
        return True

    # ---------------------------------------------------------------- startup

    def on_after_startup(self):
        self._data_dir = self.get_plugin_data_folder()
        os.makedirs(self._data_dir, exist_ok=True)
        self._init_state()
        self._start_threads()

    def _init_state(self):
        """Load persisted state and recover a left-over checkpoint (no threads)."""
        self._reload_config()
        self._load_selection()
        self._prev_loc = self._load_prev_loc()
        self._queue = fm_usage.UsageQueue(
            os.path.join(self._data_dir, "usage_queue.json"), self._logger
        )
        self._ckpt = fm_usage.CheckpointStore(
            os.path.join(self._data_dir, "checkpoint.json"), self._logger
        )
        try:
            fm_usage.recover_all(self._ckpt.path, self._queue, self._logger)
        except Exception:
            self._logger.exception("Could not recover the usage checkpoint")
        self._sender = fm_usage.UsageSender(
            self._queue, self._client, self._on_usage_event, self._logger
        )
        for entry in self._queue.entries():
            if entry["state"] == fm_usage.UNCERTAIN:
                self._notice("warning", "usage_uncertain", {"spool_id": entry["spool_id"]})

    def _start_threads(self):
        self._stop.clear()
        self._running = True
        self._worker = threading.Thread(target=self._worker_loop, name="FilaManWorker")
        self._worker.daemon = True
        self._worker.start()
        self._ensure_poller()

    def on_shutdown(self):
        self._running = False
        self._stop.set()
        self._wake.set()
        if self._poller_stop is not None:
            self._poller_stop.set()
        for thread in (self._worker, self._poller):
            if thread is not None and thread.is_alive():
                thread.join(5.0)
        try:  # keep whatever is not queued yet for the next start
            self._flush_checkpoint(force=True)
        except Exception:
            self._logger.exception("Could not write the checkpoint at shutdown")

    # ---------------------------------------------------------------- config

    def _reload_config(self):
        cfg = _Config(self._settings)
        with self._lock:
            self._cfg = cfg
        self._apply_g90()
        self._ensure_poller()  # stops a running poller first ...
        if not cfg.configured or cfg.autoset_mode == "off":
            with self._lock:  # ... so a later "on" starts from a fresh baseline
                self._autoset_baseline = None
                self._suggestion = None
        return cfg

    def _apply_g90(self):
        """OctoPrint's feature.g90InfluencesExtruder (same path in 1.10 and 2.x)."""
        try:
            flag = self._settings.global_get_boolean(["feature", "g90InfluencesExtruder"])
        except Exception:
            flag = False
        self._counter.set_g90_influences_extruder(flag)

    def _client(self):
        cfg = self._cfg
        if cfg is None or not cfg.configured:
            return None
        return fm_client.FilaManClient(cfg.url, cfg.api_key, cfg.verify_tls)

    def _load_selection(self):
        raw = self._settings.get(["selected_spools"]) or {}
        selected = {}
        if isinstance(raw, dict):
            for tool, spool_id in raw.items():
                try:
                    t = int(tool)
                except (TypeError, ValueError):
                    continue
                if 0 <= t < MAX_TOOLS and _valid_id(spool_id):
                    selected[t] = spool_id
        with self._lock:
            self._selected = selected

    def _save_selection(self):
        """Persist selection (lock held by caller or not needed for a copy)."""
        data = dict((str(t), s) for t, s in sorted(self._selected.items()))
        self._settings.set(["selected_spools"], data)
        self._settings.save()

    def _prev_loc_path(self):
        return os.path.join(self._data_dir, "locations.json")

    def _load_prev_loc(self):
        path = self._prev_loc_path()
        try:
            with open(path, "rb") as fh:
                raw = json.loads(fh.read().decode("utf-8"))
            return dict(
                (int(k), v if _valid_id(v) else None) for k, v in raw.items()
            )
        except FileNotFoundError:
            return {}
        except Exception:
            self._logger.error("Previous-location file is corrupt, ignoring it")
            fm_usage.quarantine(path, self._logger)
            return {}

    def _save_prev_loc(self):
        try:
            fm_usage.atomic_write_json(
                self._prev_loc_path(), dict((str(k), v) for k, v in self._prev_loc.items())
            )
        except Exception:
            self._logger.exception("Could not save previous spool locations")

    def _tool_count(self):
        try:
            count = int(self._printer_profile_manager.get_current_or_default()["extruder"]["count"])
        except Exception:
            count = 1
        return max(1, min(count, MAX_TOOLS))

    # ----------------------------------------------------------------- hook

    def on_gcode_sent(self, comm, phase, cmd, cmd_type, gcode, subcode=None, tags=None, *args, **kwargs):
        """octoprint.comm.protocol.gcode.sent. Cheap: no IO, never raises."""
        try:
            # The lock makes "take usage + change spool" atomic with respect to
            # counting; it is only ever held for CPU work or a short file write.
            with self._lock:
                cfg = self._cfg
                counted = bool(cfg is not None and cfg.track_usage and tags and "source:file" in tags)
                if self._counter.process(cmd, count=counted) and counted:
                    self._ckpt_dirty = True
        except Exception:
            pass
        return None

    # ---------------------------------------------------------------- events

    def on_event(self, event, payload):
        try:
            if event == "PrintStarted":
                self._on_print_started(payload)
            elif event == "PrintPaused":
                self._commit_usage("paused")
            elif event in ACTIVE_PRINT_EVENTS_END:
                with self._lock:
                    self._print_active = False
                self._commit_usage(event, drop_negative=True)
                self._request_refresh()
            elif event in ("Connecting", "Disconnected", "PrinterReset"):
                # The firmware starts over: forget modal state (never the totals).
                # Connecting/Disconnected precede any line of the new session, so a
                # late handler cannot wipe state set by lines already sent.
                self._counter.reset_modal()
            elif event == "Connected":
                with self._lock:
                    if not self._print_active:
                        self._counter.reset_modal()
            elif event == "SettingsUpdated":
                self._apply_g90()
                self._send_state()
            elif event == "PrinterProfileModified":
                self._send_state()
        except Exception:
            self._logger.exception("Error while handling event %s", event)

    def _on_print_started(self, payload):
        name = ""
        if isinstance(payload, dict):
            name = str(payload.get("name") or payload.get("path") or "")
        # No reset of the accumulation: the first lines may already be counted.
        with self._lock:
            self._print_active = True
            self._job_note = ("OctoPrint: " + name)[:120] if name else "OctoPrint"
        self._send_state()

    # ------------------------------------------------------------ accounting

    def _take_entries_locked(self, tools=None, drop_negative=False):
        """Take accumulated lengths, return ``(entries, notices, lengths)``. Lock held."""
        lengths = self._counter.take(tools)
        if drop_negative:
            for tool in (list(self._counter.peek().keys()) if tools is None else list(tools)):
                self._counter.drop_negative(tool)
        entries, notices = [], []
        for tool, length in sorted(lengths.items()):
            spool_id = self._selected.get(tool)
            if spool_id is None:
                notices.append(("warning", "usage_no_spool", {"tool": tool, "length_mm": round(length, 1)}))
                self._logger.warning("Dropping %.1f mm of filament used by tool %d: no spool selected", length, tool)
                continue
            entries.append(
                {
                    "id": fm_usage.entry_id_for(self._ckpt_id, tool),
                    "spool_id": spool_id,
                    "tool": tool,
                    "length_mm": length,
                    "note": self._job_note,
                    "_restore": (tool, length),
                }
            )
        if lengths:
            self._ckpt_dirty = True
        return entries, notices, lengths

    def _queue_entries_locked(self, entries, lengths):
        """Persist entries (lock held). On failure the lengths go back to the counter."""
        try:
            if entries:
                self._queue.add_many(
                    [dict((k, v) for k, v in e.items() if not k.startswith("_")) for e in entries]
                )
        except Exception:
            for tool, length in lengths.items():
                self._counter.restore(tool, length)
            raise
        if entries:
            # Ids of the next entries must differ from the ones just used.
            self._ckpt_id = uuid.uuid4().hex

    def _commit_usage(self, reason, drop_negative=False):
        with self._lock:
            entries, notices, lengths = self._take_entries_locked(None, drop_negative)
            try:
                self._queue_entries_locked(entries, lengths)
            except Exception:
                self._logger.exception("Could not queue filament usage (%s)", reason)
                self._notice("error", "usage_failed", {"spool_id": None, "error": "queue_write_failed"})
                return
        for level, code, data in notices:
            self._notice(level, code, data)
        self._flush_checkpoint(force=True)
        if entries:
            self._logger.info("Queued filament usage for %d tool(s) (%s)", len(entries), reason)
            self._wake.set()
            self._send_state()

    def _snapshot_checkpoint_locked(self):
        entries = []
        for tool, length in sorted(self._counter.peek().items()):
            spool_id = self._selected.get(tool)
            if length > 0 and spool_id is not None:
                entries.append({"tool": tool, "spool_id": spool_id, "length_mm": length})
        return self._ckpt_id, entries

    def _flush_checkpoint(self, force=False):
        """Write (or clear) the checkpoint if something changed."""
        if self._ckpt is None:
            return
        with self._ckpt_lock:
            with self._lock:
                if not force and not self._ckpt_dirty:
                    return
                self._ckpt_dirty = False
                ckpt_id, entries = self._snapshot_checkpoint_locked()
            marker = (ckpt_id, json.dumps(entries, sort_keys=True))
            try:
                if not entries:
                    self._ckpt.clear()
                    self._ckpt_last_written = None
                elif marker != self._ckpt_last_written:
                    self._ckpt.write(ckpt_id, entries)
                    self._ckpt_last_written = marker
                self._ckpt_last_write = time.time()
            except Exception:
                with self._lock:
                    self._ckpt_dirty = True
                self._logger.exception("Could not write the usage checkpoint")

    # ----------------------------------------------------------- spool access

    @staticmethod
    def _error_for(exc):
        """Map a client error to ``(http_status, {error:{code,message}})``."""
        if isinstance(exc, fm_client.Rejected) and exc.status == 404:
            code, message, status = "not_found", "Spool not found", 404
        else:
            code = fm_client.error_code(exc)
            message, status = "FilaMan is not reachable or refused the request", 502
        return status, {"error": {"code": code, "message": message}}

    def _error_response_for(self, exc):
        status, payload = self._error_for(exc)
        return flask.jsonify(payload), status

    def _fetch_slim(self, spool_id):
        """Fetch one spool (network). Raises FilaManError."""
        client = self._client()
        if client is None:
            raise fm_client.NotSent("not configured", reason="invalid_url")
        slim = fm_spools.slim_spool(client.get_spool(spool_id))
        if slim is None:
            raise fm_client.InvalidResponse("bad spool")
        return slim

    def select_spool(self, tool, spool_id):
        """Select (or clear, ``spool_id=None``) the spool of a tool.

        Returns ``(status, payload)`` where status is 0 on success. Network access
        happens before the lock; usage of the old spool is queued under the lock
        before the selection changes.
        """
        slim = None
        if spool_id is not None:
            try:
                slim = self._fetch_slim(spool_id)
            except fm_client.FilaManError as exc:
                return self._error_for(exc)

        with self._lock:
            old_selection = dict(self._selected)
            old_here = old_selection.get(tool)
            clash = [t for t, s in old_selection.items() if spool_id is not None and s == spool_id and t != tool]
            affected = []
            if old_here != spool_id:
                affected.append(tool)
            affected.extend(clash)
            if not affected:
                if slim is not None:
                    self._spool_cache[spool_id] = slim
                return 0, None
            entries, notices, lengths = self._take_entries_locked(affected, drop_negative=True)
            try:
                self._queue_entries_locked(entries, lengths)
            except Exception:
                self._logger.exception("Could not queue filament usage before changing spool")
                return 500, {"error": {"code": "queue_write_failed", "message": "Could not save usage"}}
            for t in clash:
                self._selected.pop(t, None)
            if spool_id is None:
                self._selected.pop(tool, None)
            else:
                self._selected[tool] = spool_id
                self._spool_cache[spool_id] = slim
            new_selection = dict(self._selected)
            self._ckpt_dirty = True
            try:
                self._save_selection()
            except Exception:
                self._logger.exception("Could not save the spool selection")
        for level, code, data in notices:
            self._notice(level, code, data)
        self._flush_checkpoint(force=True)
        if entries:
            self._wake.set()
        self._schedule_location_change(old_selection, new_selection)
        self._send_state()
        return 0, None

    def _schedule_location_change(self, old_selection, new_selection):
        old_ids, new_ids = set(old_selection.values()), set(new_selection.values())
        released = sorted(old_ids - new_ids)
        acquired = sorted(new_ids - old_ids)
        if not released and not acquired:
            return

        def task():
            cfg = self._cfg
            for spool_id in released:
                self._restore_location(spool_id, cfg)
            for spool_id in acquired:
                self._move_to_location(spool_id, cfg)

        self._tasks.append(task)
        self._wake.set()

    def _move_to_location(self, spool_id, cfg):
        if cfg is None or cfg.location_id is None:
            return
        client = self._client()
        if client is None:
            return
        try:
            spool = fm_spools.slim_spool(client.get_spool(spool_id))
            if spool is None or spool["location_id"] == cfg.location_id:
                return  # already there: no move, nothing to restore later
            if spool_id not in self._prev_loc:
                self._prev_loc[spool_id] = spool["location_id"]
                self._save_prev_loc()
            client.move_spool(spool_id, cfg.location_id, "Selected in OctoPrint")
            self._logger.info("Moved spool %d to the configured location", spool_id)
        except Exception as exc:
            self._logger.warning("Could not move spool %d: %s", spool_id, getattr(exc, "message", type(exc).__name__))
            self._notice("warning", "move_failed", {"spool_id": spool_id, "error": fm_client.error_code(exc)})

    def _restore_location(self, spool_id, cfg):
        if cfg is None or not cfg.restore_location or cfg.location_id is None:
            return
        if spool_id not in self._prev_loc:
            return
        client = self._client()
        if client is None:
            return
        try:
            spool = fm_spools.slim_spool(client.get_spool(spool_id))
            previous = self._prev_loc.get(spool_id)
            if spool is not None and spool["location_id"] == cfg.location_id:
                client.move_spool(spool_id, previous, "Released in OctoPrint")
            self._prev_loc.pop(spool_id, None)
            self._save_prev_loc()
        except Exception as exc:
            self._logger.warning("Could not move spool %d back: %s", spool_id, getattr(exc, "message", type(exc).__name__))
            self._notice("warning", "move_failed", {"spool_id": spool_id, "error": fm_client.error_code(exc)})

    # --------------------------------------------------------------- workers

    def _request_refresh(self):
        self._refresh_due = 0.0
        self._wake.set()

    def _worker_loop(self):
        while not self._stop.is_set():
            self._wake.clear()
            try:
                self._worker_tick()
            except Exception:
                self._logger.exception("FilaMan worker error")
            timeout = 1.0
            try:
                due = self._queue.next_due_in()
                if due is not None:
                    timeout = min(timeout, max(0.05, due))
            except Exception:
                pass
            self._wake.wait(timeout)

    def _worker_tick(self):
        while self._tasks and not self._stop.is_set():
            task = self._tasks.popleft()
            try:
                task()
            except Exception:
                self._logger.exception("FilaMan task failed")
        if self._sender is not None and self._cfg is not None and self._cfg.configured:
            self._sender.run_once()
        now = time.time()
        if now >= self._refresh_due:
            self._refresh_due = now + REFRESH_INTERVAL
            self._refresh_cache()
        if self._ckpt_dirty and self._print_active and now - self._ckpt_last_write >= CHECKPOINT_INTERVAL:
            self._flush_checkpoint()
        if self._suggestion is not None and time.time() >= self._suggestion_expires:
            with self._lock:
                self._suggestion = None
            self._send_state()

    def _on_usage_event(self, kind, entry, error):
        if kind == "done":
            self._request_refresh()  # remaining weight changed
            self._send_state()
        elif kind == "uncertain":
            self._notice("warning", "usage_uncertain", {"spool_id": entry["spool_id"]})
            self._send_state()
        elif kind == "failed":
            self._notice("error", "usage_failed", {"spool_id": entry["spool_id"], "error": error})
            self._send_state()

    def _refresh_cache(self):
        """Refresh connection state and the cached spools of the selection."""
        cfg = self._cfg
        client = self._client()
        before = self._view_marker()
        if client is None:
            with self._lock:
                self._connected = None
                self._error = "invalid_url" if cfg is not None and cfg.url_error else None
            if before != self._view_marker():
                self._send_state()
            return
        with self._lock:
            ids = sorted(set(self._selected.values()))
        connected, error = True, None
        try:
            if not ids:
                client.probe()
            for spool_id in ids:
                try:
                    slim = fm_spools.slim_spool(client.get_spool(spool_id))
                except fm_client.Rejected as exc:
                    if exc.status == 404:
                        self._spool_missing(spool_id)
                        continue
                    raise
                if slim is not None:
                    with self._lock:
                        self._spool_cache[spool_id] = slim
                    self._missing_notified.discard(spool_id)
        except fm_client.FilaManError as exc:
            connected, error = False, fm_client.error_code(exc)
        except Exception:
            self._logger.exception("Unexpected error while refreshing spools")
            connected, error = False, "error"
        with self._lock:
            self._connected, self._error = connected, error
        if before != self._view_marker():
            self._send_state()

    def _view_marker(self):
        with self._lock:
            return (
                self._connected,
                self._error,
                json.dumps(self._spool_cache, sort_keys=True, default=str),
            )

    def _spool_missing(self, spool_id):
        if spool_id in self._missing_notified:
            return
        self._missing_notified.add(spool_id)
        for tool, sid in list(self._selected.items()):
            if sid == spool_id:
                self._notice("warning", "spool_missing", {"tool": tool, "spool_id": spool_id})

    # ---- autoset poller ------------------------------------------------------

    def _ensure_poller(self):
        cfg = self._cfg
        want = bool(cfg and cfg.configured and cfg.autoset_mode != "off" and self._running)
        alive = self._poller is not None and self._poller.is_alive() and not (
            self._poller_stop is not None and self._poller_stop.is_set()
        )
        if want and not alive:
            stop = threading.Event()
            self._poller_stop = stop
            self._poller = threading.Thread(
                target=self._poller_loop, args=(stop,), name="FilaManAutoset"
            )
            self._poller.daemon = True
            self._poller.start()
        elif not want and alive:
            self._poller_stop.set()

    def _poller_loop(self, stop):
        while not stop.is_set() and not self._stop.is_set():
            cfg = self._cfg
            if cfg is None or not cfg.configured or cfg.autoset_mode == "off":
                return
            try:
                with self._poll_lock:  # never two polls at once (quick off/on)
                    if stop.is_set() or self._stop.is_set():
                        return
                    self.poll_autoset_once(stop)
            except Exception:
                self._logger.debug("Autoset poll failed", exc_info=True)
            stop.wait(cfg.autoset_interval)

    @staticmethod
    def _is_weighing(event):
        return (
            isinstance(event, dict)
            and event.get("event_type") in ("measurement", "spool_full")
            and event.get("device_id") is not None
        )

    def poll_autoset_once(self, stop=None):
        cfg = self._cfg
        client = self._client()
        if client is None or cfg.autoset_mode == "off":
            return
        events = client.list_events(50)
        ids = [e["id"] for e in events if isinstance(e, dict) and _valid_id(e.get("id"))]
        newest = max(ids) if ids else 0
        with self._lock:
            if stop is not None and stop.is_set():
                return  # switched off meanwhile: do not touch the baseline
            now = time.time()
            if self._autoset_baseline is not None and now - self._autoset_last_ok > BASELINE_GAP:
                self._autoset_baseline = None  # long gap: old weighings are stale
            self._autoset_last_ok = now
            baseline = self._autoset_baseline
            if baseline is None:
                self._autoset_baseline = newest  # first poll only sets the baseline
                return
            self._autoset_baseline = max(baseline, newest)
        fresh = [
            e for e in events
            if self._is_weighing(e) and _valid_id(e.get("id")) and e["id"] > baseline
            and _valid_id(e.get("spool_id"))
            and (cfg.autoset_device_id is None or str(e.get("device_id")) == cfg.autoset_device_id)
        ]
        if not fresh:
            return
        chosen = max(fresh, key=lambda e: e["id"])
        spool_id, tool = chosen["spool_id"], cfg.autoset_tool
        if tool >= self._tool_count():
            self._logger.warning("Autoset tool %d does not exist on this printer", tool)
            return
        if self._selected.get(tool) == spool_id:
            return
        if stop is not None and stop.is_set():
            return
        if cfg.autoset_mode == "auto" and not self._print_active:
            status, _payload = self.select_spool(tool, spool_id)
            if status == 0:
                self._notice("info", "autoset_assigned", {"tool": tool, "spool_id": spool_id})
            return
        try:
            slim = self._fetch_slim(spool_id)
        except fm_client.FilaManError:
            return
        with self._lock:
            self._suggestion = {
                "id": uuid.uuid4().hex,
                "spool": slim,
                "spool_id": spool_id,
                "tool": tool,
                "expires_at": datetime.datetime.fromtimestamp(
                    time.time() + SUGGESTION_TTL, datetime.timezone.utc
                ).strftime("%Y-%m-%dT%H:%M:%S+00:00"),
            }
            self._suggestion_expires = time.time() + SUGGESTION_TTL
        self._send_state()

    # ------------------------------------------------------------- messaging

    def _notice(self, level, code, data=None):
        self._message({"type": "notice", "level": level, "code": code, "data": data or {}})

    def _send_state(self):
        self._message({"type": "state"})

    def _message(self, payload):
        try:
            if self._plugin_manager is not None:
                self._plugin_manager.send_plugin_message(self._identifier, payload)
        except Exception:
            self._logger.debug("send_plugin_message failed", exc_info=True)

    # ------------------------------------------------------------------ API

    def _permission_ok(self, name):
        try:
            from octoprint.access.permissions import Permissions

            perm = getattr(Permissions, name, None)
            return bool(perm is not None and perm.can())
        except Exception:
            return False

    @staticmethod
    def _err(code, message, status):
        return flask.jsonify({"error": {"code": code, "message": message}}), status

    def _deny(self, name):
        if self._permission_ok(name):
            return None
        return self._err("forbidden", "Permission denied", 403)

    def _json_body(self):
        body = flask.request.get_json(silent=True)
        return body if isinstance(body, dict) else None

    def _build_state(self):
        cfg = self._cfg
        count = self._tool_count()
        with self._lock:
            tools_set = set(range(count)) | set(self._selected.keys())
            net = self._counter.peek()
            tools = []
            for tool in sorted(tools_set):
                spool_id = self._selected.get(tool)
                tools.append(
                    {
                        "tool": tool,
                        "spool": self._spool_cache.get(spool_id) if spool_id is not None else None,
                        "spool_id": spool_id,
                        "used_mm": round(max(net.get(tool, 0.0), 0.0), 1),
                    }
                )
            suggestion = self._suggestion
            if suggestion is not None and time.time() >= self._suggestion_expires:
                suggestion = self._suggestion = None
            suggestion = dict(suggestion) if suggestion else None
            connected, error = self._connected, self._error
        entries = self._queue.entries() if self._queue else []
        return {
            "configured": bool(cfg and cfg.configured),
            "connected": connected,
            "error": error,
            "track_usage": bool(cfg and cfg.track_usage),
            "tools": tools,
            "suggestion": suggestion,
            "queue": {
                "pending": self._queue.pending_count() if self._queue else 0,
                "entries": entries,
            },
            "check_before_print": bool(cfg and cfg.check_before_print),
            "warn_low_margin_g": cfg.warn_low_margin_g if cfg else 0,
        }

    def _state_response(self):
        return flask.jsonify(self._build_state())

    @octoprint.plugin.BlueprintPlugin.route("/state", methods=["GET"])
    def api_state(self):
        denied = self._deny("STATUS")
        if denied:
            return denied
        return self._state_response()

    def _cached_list(self, attr, fetch, convert, force):
        ts, items = getattr(self, attr)
        if not force and items is not None and time.time() - ts < LIST_CACHE_SECONDS:
            return items
        client = self._client()
        if client is None:
            raise fm_client.NotSent("not configured", reason="invalid_url")
        items = convert(fetch(client))
        setattr(self, attr, (time.time(), items))
        return items

    @octoprint.plugin.BlueprintPlugin.route("/spools", methods=["GET"])
    def api_spools(self):
        denied = self._deny("STATUS")
        if denied:
            return denied
        force = flask.request.args.get("refresh") in ("1", "true")
        try:
            items = self._cached_list(
                "_list_cache",
                lambda c: c.list_spools(),
                lambda raw: [s for s in (fm_spools.slim_spool(r) for r in raw) if s is not None],
                force,
            )
        except fm_client.FilaManError as exc:
            return self._error_response_for(exc)
        with self._lock:
            for spool in items:
                if spool["id"] in self._spool_cache or spool["id"] in self._selected.values():
                    self._spool_cache[spool["id"]] = spool
        return flask.jsonify({"spools": items})

    @octoprint.plugin.BlueprintPlugin.route("/locations", methods=["GET"])
    def api_locations(self):
        denied = self._deny("STATUS")
        if denied:
            return denied

        try:
            items = self._cached_list(
                "_loc_cache", lambda c: c.list_locations(), _convert_locations,
                flask.request.args.get("refresh") in ("1", "true"),
            )
        except fm_client.FilaManError as exc:
            return self._error_response_for(exc)
        return flask.jsonify({"locations": items})

    @octoprint.plugin.BlueprintPlugin.route("/tools/<tool>/spool", methods=["POST"])
    def api_set_spool(self, tool):
        denied = self._deny("PLUGIN_FILAMAN_MANAGE")
        if denied:
            return denied
        try:
            tool_no = int(tool)
            if tool_no < 0 or str(tool_no) != tool.strip():
                raise ValueError
        except ValueError:
            return self._err("bad_request", "Invalid tool", 400)
        body = self._json_body()
        if body is None or "spool_id" not in body:
            return self._err("bad_request", "Expected {spool_id: int|null}", 400)
        spool_id = body["spool_id"]
        if spool_id is not None and not _valid_id(spool_id):
            return self._err("bad_request", "spool_id must be a positive integer or null", 400)
        if tool_no >= MAX_TOOLS or (
            spool_id is not None and tool_no >= self._tool_count() and tool_no not in self._selected
        ):
            return self._err("bad_request", "Unknown tool", 400)
        status, payload = self.select_spool(tool_no, spool_id)
        if status:
            return flask.jsonify(payload), status
        return self._state_response()

    def _current_suggestion(self, body):
        if body is None or not isinstance(body.get("id"), str):
            return None, self._err("bad_request", "Expected {id}", 400)
        with self._lock:
            sug = self._suggestion
            if sug is not None and time.time() >= self._suggestion_expires:
                sug = self._suggestion = None
            if sug is None or sug["id"] != body["id"]:
                return None, self._err("outdated", "The suggestion is outdated", 409)
            return dict(sug), None

    @octoprint.plugin.BlueprintPlugin.route("/suggestion/accept", methods=["POST"])
    def api_suggestion_accept(self):
        denied = self._deny("PLUGIN_FILAMAN_MANAGE")
        if denied:
            return denied
        sug, error = self._current_suggestion(self._json_body())
        if error:
            return error
        status, payload = self.select_spool(sug["tool"], sug["spool_id"])
        if status:
            return flask.jsonify(payload), status
        with self._lock:
            if self._suggestion is not None and self._suggestion["id"] == sug["id"]:
                self._suggestion = None
        return self._state_response()

    @octoprint.plugin.BlueprintPlugin.route("/suggestion/dismiss", methods=["POST"])
    def api_suggestion_dismiss(self):
        denied = self._deny("PLUGIN_FILAMAN_MANAGE")
        if denied:
            return denied
        sug, error = self._current_suggestion(self._json_body())
        if error:
            return error
        with self._lock:
            if self._suggestion is not None and self._suggestion["id"] == sug["id"]:
                self._suggestion = None
        return self._state_response()

    def _queue_action(self, entry_id, action):
        denied = self._deny("PLUGIN_FILAMAN_MANAGE")
        if denied:
            return denied
        try:
            if action == "retry":
                self._queue.retry(entry_id)
            else:
                self._queue.discard(entry_id)
        except fm_usage.UnknownEntry:
            return self._err("not_found", "Unknown queue entry", 404)
        except fm_usage.EntryBusy:
            return self._err("busy", "The entry is being sent right now", 409)
        except Exception:
            self._logger.exception("Queue action %s failed", action)
            return self._err("queue_write_failed", "Could not save the queue", 500)
        self._wake.set()
        self._send_state()
        return self._state_response()

    @octoprint.plugin.BlueprintPlugin.route("/queue/<entry_id>/retry", methods=["POST"])
    def api_queue_retry(self, entry_id):
        return self._queue_action(entry_id, "retry")

    @octoprint.plugin.BlueprintPlugin.route("/queue/<entry_id>/discard", methods=["POST"])
    def api_queue_discard(self, entry_id):
        return self._queue_action(entry_id, "discard")

    @octoprint.plugin.BlueprintPlugin.route("/requirements", methods=["GET"])
    def api_requirements(self):
        denied = self._deny("STATUS")
        if denied:
            return denied
        origin = flask.request.args.get("origin")
        path = flask.request.args.get("path")
        if origin is not None and path is not None:
            return flask.jsonify(self._requirements(self._file_filament(origin, path)))
        return flask.jsonify(self._requirements(self._job_filament()))

    def _file_filament(self, origin, path):
        """Filament analysis of a stored file (local storage only), or None."""
        try:
            if origin != "local" or not isinstance(path, str):
                return None
            if not path or len(path) > 1024 or "\x00" in path or path.startswith("/"):
                return None
            if ".." in path.replace("\\", "/").split("/"):
                return None
            meta = self._file_manager.get_metadata(origin, path)
            filament = ((meta or {}).get("analysis") or {}).get("filament")
            return filament if isinstance(filament, dict) and filament else None
        except Exception:
            return None

    def _job_filament(self):
        try:
            job = self._printer.get_current_data().get("job", {})
            if not (job.get("file") or {}).get("name"):
                return None
            filament = job.get("filament")
            return filament if isinstance(filament, dict) and filament else None
        except Exception:
            return None

    def _requirements(self, filament):
        if not filament:
            return {"available": False, "tools": [], "problems": []}
        cfg = self._cfg
        margin = cfg.warn_low_margin_g if cfg else 0.0
        tools, problems = [], []
        for key, info in sorted(filament.items()):
            if not (isinstance(key, str) and key.startswith("tool") and key[4:].isdigit()):
                continue
            length = fm_spools.pos_num((info or {}).get("length")) if isinstance(info, dict) else None
            if length is None:
                continue
            tool = int(key[4:])
            with self._lock:
                spool_id = self._selected.get(tool)
                spool = self._spool_cache.get(spool_id) if spool_id is not None else None
            row = {"tool": tool, "length_mm": length, "weight_g": None, "spool_id": spool_id,
                   "remaining_g": None, "ok": None}
            if spool_id is None:
                problems.append({"tool": tool, "code": "no_spool"})
                row["ok"] = False
            else:
                diameter = spool["diameter_mm"] if spool else fm_spools.DEFAULT_DIAMETER_MM
                density = spool["density_g_cm3"] if spool else fm_spools.DEFAULT_DENSITY
                needed = fm_spools.length_to_weight_g(length, diameter, density)
                row["weight_g"] = round(needed, 2)
                remaining = spool["remaining_g"] if spool else None
                row["remaining_g"] = remaining
                if remaining is None:
                    problems.append({"tool": tool, "code": "unknown_remaining", "needed_g": round(needed, 2)})
                elif remaining - needed < margin:
                    row["ok"] = False
                    problems.append({"tool": tool, "code": "not_enough", "needed_g": round(needed, 2),
                                     "remaining_g": remaining, "margin_g": margin})
                else:
                    row["ok"] = True
            tools.append(row)
        return {"available": True, "tools": tools, "problems": problems}

    def _form_credentials(self, body=None):
        """Credentials typed into the settings form: ``(url, key, verify)`` or None.

        An empty key falls back to the stored one only for the stored server and
        never with weaker TLS verification than stored.
        """
        if body is None:
            body = self._json_body()
        if body is None:
            return None
        url = body.get("url")
        key = body.get("api_key")
        url = url.strip() if isinstance(url, str) else ""
        key = key.strip() if isinstance(key, str) else ""
        verify = body.get("verify_tls")
        verify = True if verify is None else bool(verify)
        if not key:
            cfg = self._cfg
            if cfg is not None and cfg.api_key and cfg.url and self._same_server(url, cfg.url):
                key = cfg.api_key
                verify = verify or cfg.verify_tls  # never weaker than stored
        return url, key, verify

    def _form_client(self):
        """Returns ``(client, body, None)`` or ``(None, None, error_response)``."""
        body = self._json_body()
        creds = self._form_credentials(body)
        if creds is None:
            return None, None, self._err("bad_request", "Expected a JSON object", 400)
        try:
            return fm_client.FilaManClient(*creds), body, None
        except ValueError:
            return None, None, self._err("bad_request", "Invalid FilaMan address", 400)

    @octoprint.plugin.BlueprintPlugin.route("/locations/lookup", methods=["POST"])
    def api_locations_lookup(self):
        denied = self._deny("SETTINGS")
        if denied:
            return denied
        client, _body, error = self._form_client()
        if error is not None:
            return error
        try:
            items = _convert_locations(client.list_locations())
        except fm_client.FilaManError as exc:
            return self._error_response_for(exc)
        return flask.jsonify({"locations": items})

    @octoprint.plugin.BlueprintPlugin.route("/locations/create", methods=["POST"])
    def api_locations_create(self):
        denied = self._deny("SETTINGS")
        if denied:
            return denied
        client, body, error = self._form_client()
        if error is not None:
            return error
        name = body.get("name")
        name = name.strip() if isinstance(name, str) else ""
        if not 1 <= len(name) <= 100:
            return self._err("bad_request", "The name must have 1 to 100 characters", 400)
        try:
            for loc in _convert_locations(client.list_locations()):
                if loc["name"].strip().casefold() == name.casefold():
                    return flask.jsonify({"location": loc, "created": False})
            made = _convert_locations([client.create_location(name)])
            if not made:
                raise fm_client.InvalidResponse("unexpected response shape")
        except fm_client.FilaManError as exc:
            return self._error_response_for(exc)
        self._loc_cache = (0.0, None)
        return flask.jsonify({"location": made[0], "created": True})

    @octoprint.plugin.BlueprintPlugin.route("/test", methods=["POST"])
    def api_test(self):
        denied = self._deny("SETTINGS")
        if denied:
            return denied
        creds = self._form_credentials()
        if creds is None:
            return self._err("bad_request", "Expected a JSON object", 400)
        url, key, verify = creds
        code, message = fm_client.check_connection(url, key, verify)
        return flask.jsonify({"ok": code == "ok", "code": code, "message": message})


def _get_permissions(*args, **kwargs):
    from octoprint.access import ADMIN_GROUP, USER_GROUP  # noqa: F401

    return [
        {
            "key": "MANAGE",
            "name": "Manage FilaMan",
            "description": "Allows selecting spools and managing the usage queue of the FilaMan plugin.",
            "roles": ["manage"],
            "dangerous": False,
            "default_groups": [USER_GROUP],
        }
    ]


__plugin_implementation__ = None
__plugin_hooks__ = {}


def __plugin_load__():
    global __plugin_implementation__, __plugin_hooks__
    plugin = FilaManPlugin()
    __plugin_implementation__ = plugin
    __plugin_hooks__ = {
        "octoprint.comm.protocol.gcode.sent": plugin.on_gcode_sent,
        "octoprint.access.permissions": _get_permissions,
        "octoprint.plugin.softwareupdate.check_config": plugin.get_update_information,
    }
