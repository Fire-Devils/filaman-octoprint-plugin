# coding=utf-8
"""Durable usage queue, checkpoint and sender.

Booking a consumption in FilaMan is not idempotent, so the queue is built around
"never book twice":

* An entry is persisted as ``sending`` BEFORE the POST goes out.
* After a crash a ``sending`` entry becomes ``uncertain`` and is never resent
  automatically (the user decides).
* Entry ids derived from a checkpoint (``<uuid>-t<tool>``) are remembered, also after
  the entry was sent, so recovering the same checkpoint twice cannot book twice.
"""
from __future__ import absolute_import, division, print_function, unicode_literals

import copy
import datetime
import json
import logging
import math
import os
import threading
import time
import uuid

from . import client as fm_client
from . import spools as fm_spools

PENDING = "pending"
SENDING = "sending"
UNCERTAIN = "uncertain"
FAILED = "failed"
STATES = (PENDING, SENDING, UNCERTAIN, FAILED)

BACKOFF_START = 5.0
BACKOFF_MAX = 300.0
MAX_SEEN_IDS = 500
TEMP_STATUSES = (401, 403, 429)

FORMAT_VERSION = 1


class QueueError(Exception):
    pass


class UnknownEntry(QueueError):
    pass


class EntryBusy(QueueError):
    """The entry is currently being sent."""


def iso_now(ts=None):
    dt = datetime.datetime.fromtimestamp(time.time() if ts is None else ts, datetime.timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "+00:00"


def atomic_write_json(path, data):
    """Write JSON atomically: tmp file, fsync, os.replace, fsync of the directory."""
    directory = os.path.dirname(path) or "."
    tmp = "%s.tmp-%d-%d" % (path, os.getpid(), threading.get_ident())
    try:
        with open(tmp, "wb") as fh:
            fh.write(json.dumps(data, indent=1, sort_keys=True).encode("utf-8"))
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    except BaseException:
        try:
            os.remove(tmp)
        except OSError:
            pass
        raise
    try:
        fd = os.open(directory, os.O_RDONLY)
        try:
            os.fsync(fd)
        finally:
            os.close(fd)
    except OSError:  # not supported everywhere (Windows)
        pass


def quarantine(path, logger=None, clock=time.time):
    """Rename a corrupt file to ``<path>.corrupt-<ts>`` (never overwrite). Returns new name."""
    stamp = int(clock())
    target = "%s.corrupt-%d" % (path, stamp)
    n = 0
    while os.path.exists(target):
        n += 1
        target = "%s.corrupt-%d-%d" % (path, stamp, n)
    try:
        os.replace(path, target)
    except OSError:
        if logger:
            logger.exception("Could not quarantine corrupt file %s", path)
        return None
    if logger:
        logger.error("Corrupt file %s moved to %s", path, target)
    return target


def _valid_entry(e):
    if not isinstance(e, dict):
        return False
    try:
        if not isinstance(e.get("id"), str) or not e["id"]:
            return False
        if isinstance(e.get("spool_id"), bool) or not isinstance(e.get("spool_id"), int):
            return False
        if isinstance(e.get("tool"), bool) or not isinstance(e.get("tool"), int):
            return False
        length = fm_spools.pos_num(e.get("length_mm"))
        if length is None:
            return False
        if e.get("state") not in STATES:
            return False
    except Exception:
        return False
    return True


def _normalize_entry(e):
    e.setdefault("created_at", iso_now())
    e.setdefault("note", "")
    if isinstance(e.get("attempts"), bool) or not isinstance(e.get("attempts"), int):
        e["attempts"] = 0
    if fm_spools.num(e.get("next_try")) is None:
        e["next_try"] = 0.0
    e.setdefault("error", None)
    return e


class UsageQueue(object):
    """Persistent queue of usage entries. Thread-safe."""

    def __init__(self, path, logger=None, clock=time.time):
        self.path = path
        self._log = logger or logging.getLogger(__name__)
        self._clock = clock
        self._lock = threading.RLock()
        self._entries = []
        self._seen = []  # ids that were completed or discarded (bounded)
        self.recovered_uncertain = 0
        self.quarantined = None
        self.load()

    # ---- persistence ----------------------------------------------------------

    def load(self):
        with self._lock:
            self._entries, self._seen = [], []
            self.recovered_uncertain = 0
            self.quarantined = None
            if not os.path.exists(self.path):
                return
            entries, seen, corrupt = [], [], False
            try:
                with open(self.path, "rb") as fh:
                    data = json.loads(fh.read().decode("utf-8"))
                if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
                    raise ValueError("unexpected structure")
                for e in data["entries"]:
                    if _valid_entry(e):
                        entries.append(_normalize_entry(e))
                    else:
                        corrupt = True
                raw_seen = data.get("seen_ids", [])
                if isinstance(raw_seen, list):
                    seen = [s for s in raw_seen if isinstance(s, str)][-MAX_SEEN_IDS:]
            except Exception:
                corrupt = True
                entries, seen = [], []
            if corrupt:
                self._log.error("Usage queue file is corrupt, starting from what could be read")
                self.quarantined = quarantine(self.path, self._log, self._clock)
            self._entries, self._seen = entries, seen
            changed = corrupt
            for e in self._entries:
                if e["state"] == SENDING:
                    e["state"] = UNCERTAIN
                    e["error"] = e.get("error") or "interrupted"
                    self.recovered_uncertain += 1
                    changed = True
            if changed and (self._entries or self._seen):
                self._persist()

    def _snapshot(self, entries, seen):
        return {"version": FORMAT_VERSION, "entries": entries, "seen_ids": seen}

    def _persist(self):
        atomic_write_json(self.path, self._snapshot(self._entries, self._seen))

    def _commit(self, entries, seen):
        """Persist candidate state; only adopt it in memory when the write succeeded."""
        atomic_write_json(self.path, self._snapshot(entries, seen))
        self._entries, self._seen = entries, seen

    # ---- queries ---------------------------------------------------------------

    def entries(self):
        with self._lock:
            return copy.deepcopy(self._entries)

    def get(self, entry_id):
        with self._lock:
            for e in self._entries:
                if e["id"] == entry_id:
                    return copy.deepcopy(e)
        return None

    def pending_count(self):
        with self._lock:
            return sum(1 for e in self._entries if e["state"] in (PENDING, SENDING))

    def knows(self, entry_id):
        with self._lock:
            return entry_id in self._seen or any(e["id"] == entry_id for e in self._entries)

    def next_due_in(self, now=None):
        """Seconds until the next pending entry is due (0 = now), None when none pending."""
        now = self._clock() if now is None else now
        with self._lock:
            times = [e["next_try"] for e in self._entries if e["state"] == PENDING]
        if not times:
            return None
        return max(0.0, min(times) - now)

    # ---- mutations -------------------------------------------------------------

    def add_many(self, items):
        """Add entries atomically. Items with an already known ``id`` are skipped.

        ``items``: iterable of dicts with spool_id, tool, length_mm and optional
        id / note / created_at. Returns the list of entries actually added.
        """
        with self._lock:
            entries = copy.deepcopy(self._entries)
            known = set(self._seen) | set(e["id"] for e in entries)
            added = []
            for item in items:
                entry_id = item.get("id") or uuid.uuid4().hex
                if entry_id in known:
                    self._log.info("Usage entry %s already known, ignored", entry_id)
                    continue
                entry = {
                    "id": entry_id,
                    "spool_id": item["spool_id"],
                    "tool": item["tool"],
                    "length_mm": float(item["length_mm"]),
                    "created_at": item.get("created_at") or iso_now(self._clock()),
                    "note": item.get("note") or "",
                    "state": PENDING,
                    "attempts": 0,
                    "next_try": 0.0,
                    "error": None,
                }
                if not _valid_entry(entry):
                    raise ValueError("invalid usage entry")
                known.add(entry_id)
                entries.append(entry)
                added.append(entry)
            if added:
                self._commit(entries, list(self._seen))
            return copy.deepcopy(added)

    def claim_next(self, now=None):
        """Pick the oldest due pending entry and persist it as ``sending``.

        Returns a copy or None. If the state cannot be persisted the entry is NOT
        returned (and stays pending): we must never send what we could not record.
        """
        now = self._clock() if now is None else now
        with self._lock:
            for idx, e in enumerate(self._entries):
                if e["state"] == PENDING and e["next_try"] <= now:
                    entries = copy.deepcopy(self._entries)
                    entries[idx]["state"] = SENDING
                    entries[idx]["attempts"] += 1
                    self._commit(entries, list(self._seen))  # may raise: nothing sent yet
                    return copy.deepcopy(self._entries[idx])
        return None

    def _find(self, entries, entry_id):
        for idx, e in enumerate(entries):
            if e["id"] == entry_id:
                return idx
        raise UnknownEntry(entry_id)

    def _update(self, entry_id, **changes):
        with self._lock:
            entries = copy.deepcopy(self._entries)
            idx = self._find(entries, entry_id)
            entries[idx].update(changes)
            self._commit(entries, list(self._seen))

    def _remove(self, entry_id):
        with self._lock:
            entries = copy.deepcopy(self._entries)
            idx = self._find(entries, entry_id)
            del entries[idx]
            seen = [s for s in self._seen if s != entry_id] + [entry_id]
            self._commit(entries, seen[-MAX_SEEN_IDS:])

    def mark_done(self, entry_id):
        self._remove(entry_id)

    def mark_pending(self, entry_id, error=None):
        """Back to pending with exponential backoff (5 s doubling to 300 s)."""
        with self._lock:
            e = self.get(entry_id)
            if e is None:
                raise UnknownEntry(entry_id)
            attempts = max(1, e["attempts"])
            delay = min(BACKOFF_START * (2 ** (attempts - 1)), BACKOFF_MAX)
            self._update(
                entry_id, state=PENDING, next_try=self._clock() + delay, error=error
            )

    def mark_failed(self, entry_id, error):
        self._update(entry_id, state=FAILED, error=error)

    def mark_uncertain(self, entry_id, error):
        self._update(entry_id, state=UNCERTAIN, error=error)

    def retry(self, entry_id):
        with self._lock:
            e = self.get(entry_id)
            if e is None:
                raise UnknownEntry(entry_id)
            if e["state"] == SENDING:
                raise EntryBusy(entry_id)
            self._update(entry_id, state=PENDING, attempts=0, next_try=0.0, error=None)

    def discard(self, entry_id):
        with self._lock:
            e = self.get(entry_id)
            if e is None:
                raise UnknownEntry(entry_id)
            if e["state"] == SENDING:
                raise EntryBusy(entry_id)
            self._remove(entry_id)


class CheckpointStore(object):
    """Accumulated, not-yet-queued lengths of a running job (one small JSON file)."""

    def __init__(self, path, logger=None, clock=time.time):
        self.path = path
        self._log = logger or logging.getLogger(__name__)
        self._clock = clock
        self._lock = threading.Lock()

    def write(self, ckpt_id, entries):
        with self._lock:
            atomic_write_json(
                self.path,
                {
                    "version": FORMAT_VERSION,
                    "uuid": ckpt_id,
                    "written_at": iso_now(self._clock()),
                    "entries": entries,
                },
            )

    def clear(self):
        with self._lock:
            try:
                os.remove(self.path)
            except FileNotFoundError:
                return
            try:
                fd = os.open(os.path.dirname(self.path) or ".", os.O_RDONLY)
                try:
                    os.fsync(fd)
                finally:
                    os.close(fd)
            except OSError:
                pass

    def read(self):
        """Return ``(uuid, entries)`` or None. A corrupt file is quarantined."""
        with self._lock:
            if not os.path.exists(self.path):
                return None
            try:
                with open(self.path, "rb") as fh:
                    data = json.loads(fh.read().decode("utf-8"))
                ckpt_id = data["uuid"]
                if not isinstance(ckpt_id, str) or not ckpt_id:
                    raise ValueError("bad uuid")
                entries = data["entries"]
                if not isinstance(entries, list):
                    raise ValueError("bad entries")
                return ckpt_id, entries
            except Exception:
                self._log.error("Checkpoint file is corrupt")
                quarantine(self.path, self._log, self._clock)
                return None


def entry_id_for(ckpt_id, tool):
    return "%s-t%d" % (ckpt_id, tool)


def recover_checkpoint(store, queue, logger=None):
    """Convert a left-over checkpoint into queue entries, then delete it.

    Safe to run any number of times and after a crash at any point: entry ids derive
    from the checkpoint uuid, and the queue ignores ids it already knows (also ids
    that were sent or discarded meanwhile). Returns the list of added entries.
    """
    log = logger or logging.getLogger(__name__)
    found = store.read()
    if found is None:
        return []
    ckpt_id, raw = found
    items = []
    for e in raw:
        if not isinstance(e, dict):
            continue
        spool_id, tool = e.get("spool_id"), e.get("tool")
        length = fm_spools.pos_num(e.get("length_mm"))
        if (
            isinstance(spool_id, bool) or not isinstance(spool_id, int)
            or isinstance(tool, bool) or not isinstance(tool, int)
            or tool < 0 or length is None
        ):
            log.warning("Ignoring invalid checkpoint entry")
            continue
        items.append(
            {
                "id": entry_id_for(ckpt_id, tool),
                "spool_id": spool_id,
                "tool": tool,
                "length_mm": length,
                "note": "OctoPrint (recovered after restart)",
            }
        )
    added = queue.add_many(items) if items else []  # raises on IO errors: keep checkpoint
    store.clear()
    if added:
        log.info("Recovered %d usage entries from checkpoint", len(added))
    return added


def recover_all(ckpt_path, queue, logger=None, clock=time.time):
    """Recover the checkpoint and any ``.recovery-*`` files left by an earlier failure.

    If recovery of the live checkpoint fails (e.g. disk error) the file is renamed to
    ``<path>.recovery-<ts>`` so a later flush cannot delete or overwrite it; it is
    retried at the next start. Returns the added entries.
    """
    import glob

    log = logger or logging.getLogger(__name__)
    added = []
    paths = [ckpt_path] + sorted(glob.glob(ckpt_path + ".recovery-*"))
    for path in paths:
        if not os.path.exists(path):
            continue
        store = CheckpointStore(path, log, clock)
        try:
            added.extend(recover_checkpoint(store, queue, log))
        except Exception:
            log.exception("Could not recover checkpoint %s", path)
            if path == ckpt_path:
                target = "%s.recovery-%d" % (path, int(clock()))
                n = 0
                while os.path.exists(target):
                    n += 1
                    target = "%s.recovery-%d-%d" % (path, int(clock()), n)
                try:
                    os.replace(path, target)
                except OSError:
                    log.exception("Could not preserve checkpoint %s", path)
    return added


class UsageSender(object):
    """Sends due queue entries one at a time. Call :meth:`run_once` from one thread."""

    def __init__(self, queue, client_factory, on_event=None, logger=None, clock=time.time):
        self.queue = queue
        self._client_factory = client_factory
        self._on_event = on_event or (lambda kind, entry, error: None)
        self._log = logger or logging.getLogger(__name__)
        self._clock = clock
        self._current = None
        self._lock = threading.Lock()

    @property
    def current_id(self):
        return self._current

    def _emit(self, kind, entry, error=None):
        try:
            self._on_event(kind, entry, error)
        except Exception:
            self._log.exception("usage event callback failed")

    def run_once(self, max_entries=50):
        """Process due entries. Returns the number of entries handled."""
        handled = 0
        while handled < max_entries:
            try:
                entry = self.queue.claim_next(self._clock())
            except Exception:
                self._log.exception("Could not persist usage state, not sending")
                return handled
            if entry is None:
                break
            handled += 1
            keep_going = self._send(entry)
            if not keep_going:
                break
        return handled

    def _send(self, entry):
        """Send one claimed entry. Returns False when the loop should pause."""
        entry_id = entry["id"]
        self._current = entry_id
        try:
            return self._send_claimed(entry)
        finally:
            self._current = None

    def _finish(self, op, *args):
        """Persist the outcome. If this fails the entry stays ``sending`` on disk,
        i.e. it turns ``uncertain`` after a restart: safe."""
        try:
            op(*args)
        except Exception:
            self._log.exception("Could not persist the result of a usage booking")

    def _send_claimed(self, entry):
        entry_id = entry["id"]
        try:
            client = self._client_factory()
            if client is None:
                raise fm_client.NotSent("not configured", reason="invalid_url")
            try:
                spool = client.get_spool(entry["spool_id"])
            except fm_client.Rejected as exc:
                if exc.status == 404:
                    # The spool was deleted in FilaMan: retrying can never work.
                    self._finish(self.queue.mark_failed, entry_id, "http_404")
                    self._emit("failed", entry, "http_404")
                    return True
                raise fm_client.NotSent(
                    "spool lookup failed: %s" % (exc.message or type(exc).__name__)
                )
            except fm_client.FilaManError as exc:
                # Any other failed fetch never sent anything: NotSent semantics.
                raise fm_client.NotSent(
                    "spool lookup failed: %s" % (exc.message or type(exc).__name__)
                )
            diameter, density = fm_spools.diameter_and_density(spool)
            weight = fm_spools.length_to_weight_g(entry["length_mm"], diameter, density)
            if not math.isfinite(weight) or weight <= 0:
                self._finish(self.queue.mark_failed, entry_id, "invalid_weight")
                self._emit("failed", entry, "invalid_weight")
                return True
            note = entry.get("note") or "OctoPrint"
        except fm_client.FilaManError as exc:
            self._finish(self.queue.mark_pending, entry_id, exc.message or "not_sent")
            return False
        except Exception as exc:
            self._log.exception("Unexpected error preparing a usage booking")
            self._finish(self.queue.mark_pending, entry_id, "internal_error")
            return True

        try:
            client.post_consumption(
                entry["spool_id"], -weight, entry.get("created_at") or iso_now(), note
            )
        except fm_client.NotSent as exc:
            self._finish(self.queue.mark_pending, entry_id, exc.message or "not_sent")
            return False
        except fm_client.Rejected as exc:
            if exc.status in TEMP_STATUSES:
                self._finish(self.queue.mark_pending, entry_id, "http_%s" % exc.status)
                return False
            error = "http_%s" % exc.status
            self._finish(self.queue.mark_failed, entry_id, error)
            self._emit("failed", entry, error)
            return True
        except fm_client.Uncertain as exc:
            error = "http_%s" % exc.status if exc.status else (exc.message or "uncertain")
            self._finish(self.queue.mark_uncertain, entry_id, error)
            self._emit("uncertain", entry, error)
            return True
        except Exception:
            # Anything unexpected after the request may have gone out: stay safe.
            self._log.exception("Unexpected error while booking usage")
            self._finish(self.queue.mark_uncertain, entry_id, "internal_error")
            self._emit("uncertain", entry, "internal_error")
            return True
        self._finish(self.queue.mark_done, entry_id)
        self._emit("done", entry, None)
        return True
