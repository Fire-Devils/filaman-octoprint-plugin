# coding=utf-8
import json
import os
import socket
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

# Never let a developer's proxy settings leak into tests talking to localhost.
for _var in ("HTTP_PROXY", "HTTPS_PROXY", "http_proxy", "https_proxy", "ALL_PROXY", "all_proxy"):
    os.environ.pop(_var, None)
os.environ["NO_PROXY"] = "*"


class FakeServer(object):
    """A real local HTTP server whose behaviour is scripted per test.

    ``responder(request)`` returns one of:
      ("json", status, obj [, headers]) | ("drop",) | ("sleep", seconds) | ("raw", bytes)
    """

    def __init__(self):
        self.requests = []
        self.responder = lambda req: ("json", 200, {"items": [], "total": 0, "page": 1, "page_size": 1})
        outer = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *args):
                pass

            def _handle(self):
                length = int(self.headers.get("Content-Length") or 0)
                body = self.rfile.read(length) if length else b""
                req = {
                    "method": self.command,
                    "path": self.path,
                    "headers": dict((k.lower(), v) for k, v in self.headers.items()),
                    "body": body,
                    "json": None,
                }
                try:
                    req["json"] = json.loads(body.decode("utf-8")) if body else None
                except Exception:
                    pass
                outer.requests.append(req)
                action = outer.responder(req)
                kind = action[0]
                if kind == "drop":
                    self.close_connection = True
                    try:
                        self.connection.shutdown(socket.SHUT_RDWR)
                    except OSError:
                        pass
                    self.connection.close()
                    return
                if kind == "sleep":
                    time.sleep(action[1])
                    self.close_connection = True
                    return
                if kind == "raw":
                    self.wfile.write(action[1])
                    self.close_connection = True
                    return
                _kind, status, obj = action[:3]
                headers = action[3] if len(action) > 3 else {}
                payload = obj if isinstance(obj, bytes) else json.dumps(obj).encode("utf-8")
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = do_PUT = do_DELETE = _handle

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.httpd.daemon_threads = True
        self.port = self.httpd.server_address[1]
        self.url = "http://127.0.0.1:%d" % self.port
        self.thread = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True)
        self.thread.start()

    def close(self):
        self.httpd.shutdown()
        self.httpd.server_close()


@pytest.fixture
def server():
    srv = FakeServer()
    yield srv
    srv.close()


@pytest.fixture
def second_server():
    srv = FakeServer()
    yield srv
    srv.close()


def free_port():
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


# ---------------------------------------------------------------------------------------
# A tiny FilaMan simulator + plugin harness
# ---------------------------------------------------------------------------------------

import logging
import re


def raw_spool(spool_id, remaining=800.0, location_id=None, diameter=1.75, density=1.24, **kw):
    spool = {
        "id": spool_id, "status_id": 1, "location_id": location_id, "lot_number": "L%d" % spool_id,
        "remaining_weight_g": remaining, "initial_total_weight_g": 1000.0, "low_weight_threshold_g": 50.0,
        "filament": {
            "id": 10 + spool_id, "designation": "PLA %d" % spool_id, "material_type": "PLA",
            "material_subgroup": None, "diameter_mm": diameter, "density_g_cm3": density,
            "manufacturer": {"id": 1, "name": "ACME"}, "manufacturer_color_name": "Red",
            "colors": [{"position": 1, "display_name_override": None,
                        "color": {"name": "red", "hex_code": "#FF0000"}}],
        },
    }
    spool.update(kw)
    return spool


class FilaManSim(object):
    """Responder for FakeServer implementing the parts of the API the plugin uses."""

    def __init__(self):
        self.spools = {1: raw_spool(1), 2: raw_spool(2), 3: raw_spool(3)}
        self.locations = [{"id": 1, "name": "Shelf"}, {"id": 2, "name": "Printer"}]
        self.events = []
        self.consumptions = []
        self.moves = []
        self.fail_moves = False
        self.auth_headers = []

    def __call__(self, req):
        self.auth_headers.append(req["headers"].get("authorization"))
        path = req["path"].split("?")[0]
        m = re.match(r"^/api/v1/spools/(\d+)$", path)
        if m and req["method"] == "GET":
            spool = self.spools.get(int(m.group(1)))
            return ("json", 200, spool) if spool else ("json", 404, {"detail": "not found"})
        m = re.match(r"^/api/v1/spools/(\d+)/consumptions$", path)
        if m and req["method"] == "POST":
            self.consumptions.append((int(m.group(1)), req["json"]))
            return ("json", 201, {"id": len(self.consumptions)})
        m = re.match(r"^/api/v1/spools/(\d+)/move$", path)
        if m and req["method"] == "POST":
            if self.fail_moves:
                return ("json", 500, {"detail": "boom"})
            spool_id = int(m.group(1))
            self.moves.append((spool_id, req["json"]["location_id"]))
            self.spools[spool_id]["location_id"] = req["json"]["location_id"]
            return ("json", 200, self.spools[spool_id])
        if path == "/api/v1/spools/all-events":
            return ("json", 200, {"items": list(self.events), "total": len(self.events), "page": 1, "page_size": 50})
        if path == "/api/v1/spools":
            items = [self.spools[k] for k in sorted(self.spools, reverse=True)]
            return ("json", 200, {"items": items, "total": len(items), "page": 1, "page_size": 200})
        if path == "/api/v1/locations" and req["method"] == "POST":
            loc = {"id": max([l["id"] for l in self.locations] or [0]) + 1, "name": req["json"]["name"]}
            self.locations.append(loc)
            return ("json", 201, loc)
        if path == "/api/v1/locations":
            return ("json", 200, {"items": self.locations, "total": len(self.locations), "page": 1, "page_size": 200})
        return ("json", 404, {"detail": "unknown"})

    def add_event(self, event_id, spool_id, event_type="measurement", device_id="scale-1"):
        self.events.insert(0, {"id": event_id, "spool_id": spool_id, "event_type": event_type,
                               "device_id": device_id, "event_at": "2026-01-01T00:00:00+00:00"})


class FakeManager(object):
    def __init__(self):
        self.messages = []

    def send_plugin_message(self, identifier, payload):
        self.messages.append(payload)

    def notices(self, code=None):
        return [m for m in self.messages if m.get("type") == "notice" and (code is None or m["code"] == code)]


class FakePrinter(object):
    def __init__(self):
        self.data = {"job": {"file": {"name": None}, "filament": None}}

    def get_current_data(self):
        return self.data


class FakeFileManager(object):
    def __init__(self):
        self.meta = {}  # (origin, path) -> metadata
        self.raise_error = False

    def get_metadata(self, origin, path):
        if self.raise_error:
            raise RuntimeError("boom")
        return self.meta.get((origin, path), {})


class FakeProfiles(object):
    def __init__(self, count=1):
        self.count = count

    def get_current_or_default(self):
        return {"extruder": {"count": self.count}}


def make_plugin(tmp_path, server=None, api_key="secret-key-123", tools=1, start_threads=False, **settings):
    from octoprint.plugin import PluginSettings
    from octoprint.settings import Settings

    from octoprint_filaman import FilaManPlugin

    p = FilaManPlugin()
    base = str(tmp_path / "ob")
    os.makedirs(base, exist_ok=True)
    st = Settings(configfile=os.path.join(base, "config.yaml"), basedir=base)
    p._settings = PluginSettings(st, "filaman", defaults=p.get_settings_defaults())
    p._logger = logging.getLogger("octoprint.plugins.filaman")
    p._identifier = "filaman"
    p._plugin_manager = FakeManager()
    p._printer = FakePrinter()
    p._printer_profile_manager = FakeProfiles(tools)
    p._file_manager = FakeFileManager()
    p._basefolder = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "octoprint_filaman")
    p._data_dir = str(tmp_path / "data")
    os.makedirs(p._data_dir, exist_ok=True)
    if server is not None:
        p._settings.set(["url"], server.url)
    if server is not None or "url" in settings:
        p._settings.set(["api_key"], api_key)
    for k, v in settings.items():
        p._settings.set([k], v)
    p.allowed = None  # None = everything allowed, otherwise a set of permission names
    p._permission_ok = lambda name: p.allowed is None or name in p.allowed
    p._init_state()
    if start_threads:
        p._start_threads()
    return p


def api_client(plugin):
    import flask

    app = flask.Flask("t")
    app.register_blueprint(plugin.get_blueprint(), url_prefix="/plugin/filaman")
    return app.test_client()


def gcode(plugin, line, tags=("source:file",)):
    plugin.on_gcode_sent(None, "sent", line, "", None, None, set(tags))
