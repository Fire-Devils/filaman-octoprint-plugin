# coding=utf-8
"""Loads the plugin in a real OctoPrint process (slow; select with -m integration)."""
import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
OCTOPRINT = os.path.join(ROOT, ".venv", "bin", "octoprint")
API_KEY = "integrationtestkey0123456789abcdef"

pytestmark = pytest.mark.integration


def _port():
    for port in (5055, 0):
        s = socket.socket()
        try:
            s.bind(("127.0.0.1", port))
            return s.getsockname()[1]
        except OSError:
            continue
        finally:
            s.close()


def _request(port, path, method="GET", body=None, key=API_KEY):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request("http://127.0.0.1:%d%s" % (port, path), data=data, method=method)
    if key:
        req.add_header("X-Api-Key", key)
    if data is not None:
        req.add_header("Content-Type", "application/json")
    try:
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.status, resp.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


@pytest.mark.skipif(not os.path.exists(OCTOPRINT), reason="no .venv/bin/octoprint")
def test_plugin_loads_in_real_octoprint():
    dev = os.path.join(ROOT, ".octoprint-dev")
    os.makedirs(dev, exist_ok=True)
    basedir = tempfile.mkdtemp(prefix="it-", dir=dev)
    port = _port()
    with open(os.path.join(basedir, "config.yaml"), "w") as fh:
        fh.write(
            "api:\n  key: %s\n"
            "accessControl:\n  enabled: false\n"
            "server:\n  firstRun: false\n  onlineCheck:\n    enabled: false\n"
            "  pluginBlacklist:\n    enabled: false\n  seenWizards: {}\n"
            "plugins:\n  _disabled:\n  - announcements\n  - tracking\n  - softwareupdate\n  - pluginmanager\n"
            % API_KEY
        )
    env = dict(os.environ, NO_PROXY="*")
    proc = subprocess.Popen(
        [OCTOPRINT, "serve", "--basedir", basedir, "--host", "127.0.0.1", "--port", str(port)],
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, env=env, cwd=basedir,
    )
    output = b""
    try:
        deadline = time.time() + 90
        up = False
        while time.time() < deadline and proc.poll() is None:
            try:
                status, _ = _request(port, "/api/version")
                if status == 200:
                    up = True
                    break
            except Exception:
                time.sleep(0.5)
        assert up, "OctoPrint did not come up"

        # the plugin's API answers
        status, body = _request(port, "/plugin/filaman/state")
        assert status == 200, body
        state = json.loads(body)
        assert state["configured"] is False and state["tools"][0]["tool"] == 0
        assert _request(port, "/plugin/filaman/requirements")[0] == 200
        assert _request(port, "/plugin/filaman/state", key="wrong")[0] in (401, 403)

        # settings round trip never returns the key
        status, body = _request(port, "/api/settings")
        assert status == 200
        plugin_settings = json.loads(body)["plugins"]["filaman"]
        assert plugin_settings["api_key"] == "" and plugin_settings["api_key_set"] is False
        status, _ = _request(port, "/api/settings", "POST", {"plugins": {"filaman": {
            "url": "http://127.0.0.1:1/", "api_key": "super-secret", "autoset_mode": "off"}}})
        assert status == 200
        _status, body = _request(port, "/api/settings")
        assert "super-secret" not in body
        assert json.loads(body)["plugins"]["filaman"]["api_key_set"] is True
        state = json.loads(_request(port, "/plugin/filaman/state")[1])
        assert state["configured"] is True

        # the page renders with the plugin's templates and assets
        status, html = _request(port, "/", key=None)
        assert status == 200
        assert "sidebar_plugin_filaman" in html and "settings_plugin_filaman" in html and "PLUGIN_FILAMAN_MANAGE" in html
        assert _request(port, "/plugin/filaman/static/js/filaman.js", key=None)[0] == 200
        assert _request(port, "/plugin/filaman/static/css/filaman.css", key=None)[0] == 200
    finally:
        proc.send_signal(signal.SIGINT)
        try:
            output, _ = proc.communicate(timeout=30)
        except subprocess.TimeoutExpired:
            proc.kill()
            output, _ = proc.communicate()

    log_path = os.path.join(basedir, "logs", "octoprint.log")
    log = open(log_path, errors="replace").read() if os.path.exists(log_path) else ""
    log += output.decode("utf-8", "replace")
    records = re.split(r"\n(?=\d{4}-\d{2}-\d{2} )", log)
    # (the project folder name contains "FilaMan", so match the plugin's logger/module names)
    mine = re.compile(r"octoprint\.plugins\.filaman|octoprint_filaman|plugin:? ?filaman", re.I)
    bad = [r for r in records
           if mine.search(r) and re.match(r"[^\n]* - (ERROR|CRITICAL|WARNING) - ", r)]
    assert not bad, "plugin errors in the OctoPrint log:\n" + "\n---\n".join(bad[:5])
    assert "super-secret" not in log
    assert "octoprint.plugins.filaman" in log or "filaman" in log.lower()  # the plugin was loaded
    shutil.rmtree(basedir, ignore_errors=True)
