# coding=utf-8
import json
import logging
import os
import time

import pytest

from conftest import FilaManSim, api_client, gcode, make_plugin, raw_spool
from octoprint_filaman import spools as fs

BASE = "/plugin/filaman"


@pytest.fixture
def sim(server):
    s = FilaManSim()
    server.responder = s
    return s


@pytest.fixture
def env(tmp_path, server, sim):
    p = make_plugin(tmp_path, server, tools=2)
    return p, api_client(p), server, sim


def post(client, path, body=None, raw=None):
    if raw is not None:
        return client.post(BASE + path, data=raw, content_type="application/json")
    return client.post(BASE + path, json=body)


# ---- state --------------------------------------------------------------------------------------


def test_state_needs_no_network(env):
    p, c, server, _sim = env
    before = len(server.requests)
    for _ in range(3):
        data = c.get(BASE + "/state").get_json()
    assert len(server.requests) == before
    assert data["configured"] is True and data["connected"] is None
    assert [t["tool"] for t in data["tools"]] == [0, 1]
    assert set(data) == {"configured", "connected", "error", "track_usage", "tools", "suggestion",
                         "queue", "check_before_print", "warn_low_margin_g"}
    assert data["queue"] == {"pending": 0, "entries": []}


def test_state_after_select_has_slim_spool_and_used_mm(env):
    p, c, *_ = env
    r = post(c, "/tools/0/spool", {"spool_id": 1})
    assert r.status_code == 200
    t0 = r.get_json()["tools"][0]
    assert t0["spool_id"] == 1 and t0["used_mm"] == 0
    assert t0["spool"] == {
        "id": 1, "name": "PLA 1", "manufacturer": "ACME", "material": "PLA", "subgroup": None,
        "color_name": "Red", "colors": ["#ff0000"], "remaining_g": 800.0, "initial_g": 1000.0,
        "low_threshold_g": 50.0, "location_id": None, "lot_number": "L1", "diameter_mm": 1.75,
        "density_g_cm3": 1.24}
    p.on_event("PrintStarted", {"name": "a"})
    gcode(p, "G1 E12.34")
    assert c.get(BASE + "/state").get_json()["tools"][0]["used_mm"] == 12.3


def test_state_includes_queue_entries_and_pending_count(env):
    p, c, *_ = env
    p._queue.add_many([{"spool_id": 1, "tool": 0, "length_mm": 5.0, "id": "a"},
                       {"spool_id": 1, "tool": 0, "length_mm": 5.0, "id": "b"}])
    p._queue.claim_next(); p._queue.mark_uncertain("a", "read timeout")
    q = c.get(BASE + "/state").get_json()["queue"]
    assert q["pending"] == 1 and {e["id"]: e["state"] for e in q["entries"]} == {"a": "uncertain", "b": "pending"}


def test_state_for_unconfigured_plugin(tmp_path):
    p = make_plugin(tmp_path)
    data = api_client(p).get(BASE + "/state").get_json()
    assert data["configured"] is False


def test_invalid_url_reported_in_state(tmp_path):
    p = make_plugin(tmp_path, url="not a url", api_key="k")
    p._refresh_cache()
    d = api_client(p).get(BASE + "/state").get_json()
    assert d["configured"] is False and d["error"] == "invalid_url"


def test_connection_state_and_missing_spool_notice_once(env):
    p, c, server, sim = env
    p.select_spool(0, 1)
    p._refresh_cache()
    d = c.get(BASE + "/state").get_json()
    assert d["connected"] is True and d["error"] is None
    sim.spools[1]["remaining_weight_g"] = 700.0
    p._refresh_cache()
    assert c.get(BASE + "/state").get_json()["tools"][0]["spool"]["remaining_g"] == 700.0
    del sim.spools[1]
    p._refresh_cache(); p._refresh_cache()
    assert len(p._plugin_manager.notices("spool_missing")) == 1
    d = c.get(BASE + "/state").get_json()
    assert d["tools"][0]["spool_id"] == 1  # selection is kept
    assert d["connected"] is True
    server.responder = lambda r: ("json", 401, {})
    p._refresh_cache()
    d = c.get(BASE + "/state").get_json()
    assert d["connected"] is False and d["error"] == "auth"


def test_unreachable_sets_error(tmp_path):
    from conftest import free_port
    p = make_plugin(tmp_path, url="http://127.0.0.1:%d" % free_port(), api_key="k")
    p._refresh_cache()
    d = p._build_state()
    assert d["connected"] is False and d["error"] == "not_reachable"


# ---- spools / locations ---------------------------------------------------------------------------


def test_spools_list_cache_and_refresh(env):
    p, c, server, sim = env
    r = c.get(BASE + "/spools").get_json()
    assert [s["id"] for s in r["spools"]] == [3, 2, 1]
    n = len(server.requests)
    c.get(BASE + "/spools")
    assert len(server.requests) == n  # cached
    sim.spools[4] = raw_spool(4)
    assert [s["id"] for s in c.get(BASE + "/spools").get_json()["spools"]] == [3, 2, 1]
    assert [s["id"] for s in c.get(BASE + "/spools?refresh=1").get_json()["spools"]] == [4, 3, 2, 1]


def test_spools_unreachable_is_502(tmp_path):
    from conftest import free_port
    p = make_plugin(tmp_path, url="http://127.0.0.1:%d" % free_port(), api_key="k")
    r = api_client(p).get(BASE + "/spools")
    assert r.status_code == 502 and r.get_json()["error"]["code"] == "not_reachable"


def test_locations(env):
    _p, c, *_ = env
    assert c.get(BASE + "/locations").get_json() == {"locations": [{"id": 1, "name": "Shelf"}, {"id": 2, "name": "Printer"}]}


def test_slim_spool_defensive():
    assert fs.slim_spool(None) is None and fs.slim_spool({"id": "x"}) is None and fs.slim_spool({"id": True}) is None
    s = fs.slim_spool({"id": 5, "filament": {"colors": [
        {"position": 2, "color": {"hex_code": "00FF00"}},
        {"position": 1, "color": {"hex_code": "#0000ff", "name": "Blue"}},
        {"position": 3, "color": {"hex_code": "javascript:alert(1)"}},
        {"position": 4, "color": None}, "junk"],
        "designation": "<img src=x onerror=alert(1)>"}, "remaining_weight_g": float("nan")})
    assert s["colors"] == ["#0000ff", "#00ff00"]
    assert s["color_name"] == "Blue" and s["remaining_g"] is None
    assert s["name"] == "<img src=x onerror=alert(1)>"  # untrusted, escaped by the frontend
    assert s["diameter_mm"] == 1.75 and s["density_g_cm3"] == 1.24
    assert fs.slim_spool({"id": 1, "filament": {"designation": "x" * 1000}})["name"] == "x" * 200


# ---- set spool ---------------------------------------------------------------------------------------


def test_set_spool_errors(env):
    p, c, server, sim = env
    assert post(c, "/tools/0/spool", {"spool_id": 99}).status_code == 404
    for body in ({"spool_id": "1"}, {"spool_id": 0}, {"spool_id": -1}, {"spool_id": 1.5},
                 {"spool_id": True}, {}, {"id": 1}):
        assert post(c, "/tools/0/spool", body).status_code == 400, body
    assert post(c, "/tools/0/spool", raw="{bad").status_code == 400
    assert post(c, "/tools/0/spool", raw="[1]").status_code == 400
    for tool in ("abc", "-1", "1.5", "+1", "01", "5", "99999"):
        assert post(c, "/tools/%s/spool" % tool, {"spool_id": 1}).status_code == 400, tool
    assert p._selected == {}


def test_set_spool_unreachable_is_502(tmp_path):
    from conftest import free_port
    p = make_plugin(tmp_path, url="http://127.0.0.1:%d" % free_port(), api_key="k")
    r = post(api_client(p), "/tools/0/spool", {"spool_id": 1})
    assert r.status_code == 502 and p._selected == {}


def test_set_spool_auth_error_is_502(env):
    p, c, server, _sim = env
    server.responder = lambda r: ("json", 401, {"detail": "no"})
    r = post(c, "/tools/0/spool", {"spool_id": 1})
    assert r.status_code == 502 and r.get_json()["error"]["code"] == "auth"


def test_clear_spool_with_null_even_for_unknown_tool(env):
    p, c, *_ = env
    post(c, "/tools/1/spool", {"spool_id": 2})
    r = post(c, "/tools/1/spool", {"spool_id": None})
    assert r.status_code == 200 and r.get_json()["tools"][1]["spool_id"] is None
    assert post(c, "/tools/0/spool", {"spool_id": None}).status_code == 200


def test_tool_beyond_count_rejected_for_new_selection(env):
    _p, c, *_ = env
    assert post(c, "/tools/2/spool", {"spool_id": 1}).status_code == 400


# ---- permissions ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("method,path,perm", [
    ("get", "/state", "STATUS"), ("get", "/spools", "STATUS"), ("get", "/locations", "STATUS"),
    ("get", "/requirements", "STATUS"),
    ("post", "/tools/0/spool", "PLUGIN_FILAMAN_MANAGE"), ("post", "/suggestion/accept", "PLUGIN_FILAMAN_MANAGE"),
    ("post", "/suggestion/dismiss", "PLUGIN_FILAMAN_MANAGE"), ("post", "/queue/x/retry", "PLUGIN_FILAMAN_MANAGE"),
    ("post", "/queue/x/discard", "PLUGIN_FILAMAN_MANAGE"), ("post", "/test", "SETTINGS"),
    ("post", "/locations/lookup", "SETTINGS"), ("post", "/locations/create", "SETTINGS"),
])
def test_permissions_are_enforced_per_endpoint(env, method, path, perm):
    p, c, *_ = env
    everything = {"STATUS", "PLUGIN_FILAMAN_MANAGE", "SETTINGS"}
    p.allowed = everything - {perm}
    r = getattr(c, method)(BASE + path, json={"spool_id": 1, "id": "x", "url": "http://x"}) if method == "post" else c.get(BASE + path)
    assert r.status_code == 403
    assert r.get_json()["error"]["code"] == "forbidden"
    p.allowed = {perm}
    r = getattr(c, method)(BASE + path, json={"spool_id": 1, "id": "x", "url": "http://x"}) if method == "post" else c.get(BASE + path)
    assert r.status_code != 403


def test_manage_permission_registered_for_user_group():
    from octoprint_filaman import _get_permissions
    perm = _get_permissions()[0]
    assert perm["key"] == "MANAGE" and perm["default_groups"] == ["users"] and not perm["dangerous"]


# ---- suggestion + queue endpoints -------------------------------------------------------------------------


def test_suggestion_accept_dismiss_and_409(env):
    p, c, *_ = env
    with p._lock:
        p._suggestion = {"id": "abc", "spool": {}, "spool_id": 2, "tool": 1, "expires_at": "x"}
        p._suggestion_expires = time.time() + 100
    assert post(c, "/suggestion/accept", {"id": "old"}).status_code == 409
    assert post(c, "/suggestion/accept", {}).status_code == 400
    assert post(c, "/suggestion/dismiss", {"id": "old"}).status_code == 409
    r = post(c, "/suggestion/accept", {"id": "abc"})
    assert r.status_code == 200 and r.get_json()["tools"][1]["spool_id"] == 2 and r.get_json()["suggestion"] is None
    assert post(c, "/suggestion/accept", {"id": "abc"}).status_code == 409
    with p._lock:
        p._suggestion = {"id": "d", "spool": {}, "spool_id": 3, "tool": 0, "expires_at": "x"}
        p._suggestion_expires = time.time() + 100
    assert post(c, "/suggestion/dismiss", {"id": "d"}).get_json()["suggestion"] is None
    assert p._selected == {1: 2}


def test_expired_suggestion_is_gone(env):
    p, c, *_ = env
    with p._lock:
        p._suggestion = {"id": "abc", "spool": {}, "spool_id": 2, "tool": 1, "expires_at": "x"}
        p._suggestion_expires = time.time() - 1
    assert c.get(BASE + "/state").get_json()["suggestion"] is None
    assert post(c, "/suggestion/accept", {"id": "abc"}).status_code == 409


def test_suggestion_accept_failure_keeps_suggestion(env):
    p, c, server, sim = env
    with p._lock:
        p._suggestion = {"id": "abc", "spool": {}, "spool_id": 2, "tool": 1, "expires_at": "x"}
        p._suggestion_expires = time.time() + 100
    server.responder = lambda r: ("drop",)
    assert post(c, "/suggestion/accept", {"id": "abc"}).status_code == 502
    assert p._suggestion is not None


def test_queue_retry_discard_endpoints(env):
    p, c, *_ = env
    p._queue.add_many([{"spool_id": 1, "tool": 0, "length_mm": 5.0, "id": "a"},
                       {"spool_id": 1, "tool": 0, "length_mm": 5.0, "id": "b"},
                       {"spool_id": 1, "tool": 0, "length_mm": 5.0, "id": "s"}])
    p._queue.claim_next(); p._queue.mark_failed("a", "http_400")
    p._queue.claim_next(); p._queue.mark_uncertain("b", "x")
    p._queue.claim_next()  # s is "sending"
    assert post(c, "/queue/nope/retry").status_code == 404
    assert post(c, "/queue/nope/discard").status_code == 404
    assert post(c, "/queue/s/retry").status_code == 409
    assert post(c, "/queue/s/discard").status_code == 409
    r = post(c, "/queue/a/retry")
    assert r.status_code == 200
    assert {e["id"]: e["state"] for e in r.get_json()["queue"]["entries"]}["a"] == "pending"
    r = post(c, "/queue/b/discard")
    assert "b" not in [e["id"] for e in r.get_json()["queue"]["entries"]]


# ---- requirements ---------------------------------------------------------------------------------------------


def set_job(p, **tools):
    p._printer.data = {"job": {"file": {"name": "a.gcode"},
                               "filament": dict((k, {"length": v, "volume": 1}) for k, v in tools.items())}}


def req(c):
    return c.get(BASE + "/requirements").get_json()


def test_requirements_unavailable_without_job(env):
    _p, c, *_ = env
    assert req(c) == {"available": False, "tools": [], "problems": []}


def test_requirements_unavailable_without_analysis(env):
    p, c, *_ = env
    p._printer.data = {"job": {"file": {"name": "a.gcode"}, "filament": None}}
    assert req(c)["available"] is False


def test_requirements_ok(env):
    p, c, *_ = env
    p.select_spool(0, 1)
    set_job(p, tool0=1000.0)
    r = req(c)
    assert r["available"] and r["problems"] == []
    row = r["tools"][0]
    assert row["tool"] == 0 and row["spool_id"] == 1 and row["ok"] is True
    assert row["weight_g"] == pytest.approx(2.98, abs=0.01) and row["remaining_g"] == 800.0


def test_requirements_problems(env):
    p, c, server, sim = env
    set_job(p, tool0=1000.0, tool1=1000.0)
    r = req(c)
    assert sorted((x["tool"], x["code"]) for x in r["problems"]) == [(0, "no_spool"), (1, "no_spool")]
    assert all(t["ok"] is False and t["weight_g"] is None for t in r["tools"])
    sim.spools[1]["remaining_weight_g"] = 2.0
    sim.spools[2]["remaining_weight_g"] = None
    p.select_spool(0, 1); p.select_spool(1, 2)
    r = req(c)
    codes = dict((x["tool"], x["code"]) for x in r["problems"])
    assert codes == {0: "not_enough", 1: "unknown_remaining"}
    rows = dict((t["tool"], t) for t in r["tools"])
    assert rows[0]["ok"] is False and rows[1]["ok"] is None


def test_requirements_margin(env):
    p, c, server, sim = env
    sim.spools[1]["remaining_weight_g"] = 102.0
    p.select_spool(0, 1)
    set_job(p, tool0=1000.0)  # needs ~2.98 g
    assert req(c)["problems"] == []
    p._settings.set(["warn_low_margin_g"], 100)
    p._reload_config()
    assert req(c)["problems"][0]["code"] == "not_enough"


def test_requirements_ignores_junk(env):
    p, c, *_ = env
    p._printer.data = {"job": {"file": {"name": "a"}, "filament": {"tool0": {"length": float("nan")}, "x": 1, "toolx": {"length": 5}, "tool1": None}}}
    assert req(c) == {"available": True, "tools": [], "problems": []}


# ---- requirements for a stored file ------------------------------------------------------------------


def put_file(p, path, **tools):
    p._file_manager.meta[("local", path)] = {"analysis": {"filament": dict(
        (k, {"length": v, "volume": 1}) for k, v in tools.items())}}


def req_file(c, origin, path):
    r = c.get(BASE + "/requirements", query_string={"origin": origin, "path": path})
    assert r.status_code == 200
    return r.get_json()


def test_requirements_for_file_uses_file_analysis_not_selected_job(env):
    p, c, *_ = env
    p.select_spool(0, 1)
    set_job(p, tool0=999999.0)  # must be ignored
    put_file(p, "sub/a.gcode", tool0=1000.0)
    r = req_file(c, "local", "sub/a.gcode")
    assert r["available"] and r["tools"][0]["length_mm"] == 1000.0 and r["problems"] == []


def test_requirements_for_file_reports_problems(env):
    p, c, *_ = env
    put_file(p, "a.gcode", tool0=1000.0)
    assert req_file(c, "local", "a.gcode")["problems"] == [{"tool": 0, "code": "no_spool"}]


@pytest.mark.parametrize("origin,path", [
    ("local", "missing.gcode"), ("sdcard", "a.gcode"), ("", "a.gcode"), ("local", ""),
    ("local", "../etc/passwd"), ("local", "/abs/a.gcode"), ("local", "a/../../b"), ("local", "x" * 5000),
    ("local", "a\x00b"), ("other", "a.gcode"),
])
def test_requirements_for_file_rejects_or_misses_quietly(env, origin, path):
    p, c, *_ = env
    put_file(p, "a.gcode", tool0=1000.0)
    p._file_manager.meta[("sdcard", "a.gcode")] = p._file_manager.meta[("local", "a.gcode")]
    assert req_file(c, origin, path) == {"available": False, "tools": [], "problems": []}


def test_requirements_for_file_without_analysis_or_on_error(env):
    p, c, *_ = env
    p._file_manager.meta[("local", "n.gcode")] = {"hash": "x"}
    p._file_manager.meta[("local", "m.gcode")] = {"analysis": {"filament": None}}
    p._file_manager.meta[("local", "k.gcode")] = {"analysis": "junk"}
    for name in ("n.gcode", "m.gcode", "k.gcode"):
        assert req_file(c, "local", name)["available"] is False
    put_file(p, "a.gcode", tool0=1.0)
    p._file_manager.raise_error = True
    assert req_file(c, "local", "a.gcode")["available"] is False


def test_requirements_with_only_one_param_falls_back_to_job(env):
    p, c, *_ = env
    set_job(p, tool0=1000.0)
    r = c.get(BASE + "/requirements", query_string={"origin": "local"}).get_json()
    assert r["available"] is True
    r = c.get(BASE + "/requirements", query_string={"path": "a.gcode"}).get_json()
    assert r["available"] is True


# ---- locations lookup / create from the settings form --------------------------------------------------


def test_lookup_with_form_credentials_before_anything_is_saved(tmp_path, server, sim):
    p = make_plugin(tmp_path)  # nothing stored
    c = api_client(p)
    r = post(c, "/locations/lookup", {"url": server.url, "api_key": "typed", "verify_tls": True})
    assert r.status_code == 200
    assert r.get_json() == {"locations": [{"id": 1, "name": "Shelf"}, {"id": 2, "name": "Printer"}]}
    assert sim.auth_headers[-1] == "ApiKey typed"


def test_lookup_stored_key_only_for_same_server(tmp_path, server, second_server, sim):
    p = make_plugin(tmp_path, server)
    c = api_client(p)
    post(c, "/locations/lookup", {"url": server.url, "api_key": ""})
    assert sim.auth_headers[-1] == "ApiKey secret-key-123"
    n = len(sim.auth_headers)
    second_server.responder = sim
    post(c, "/locations/lookup", {"url": second_server.url, "api_key": ""})
    assert all(h != "ApiKey secret-key-123" for h in sim.auth_headers[n:])


def test_lookup_never_weakens_tls(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    seen = []
    import octoprint_filaman.client as fc
    orig = fc.FilaManClient.__init__

    def spy(self, url, key, verify_tls=True, **kw):
        seen.append(verify_tls)
        orig(self, url, key, verify_tls, **kw)

    fc.FilaManClient.__init__ = spy
    try:
        post(api_client(p), "/locations/lookup", {"url": server.url, "api_key": "", "verify_tls": False})
    finally:
        fc.FilaManClient.__init__ = orig
    assert seen == [True]  # stored setting verifies, so the form cannot weaken it


def test_lookup_errors(tmp_path, server, sim):
    c = api_client(make_plugin(tmp_path))
    assert post(c, "/locations/lookup", raw="[]").status_code == 400
    assert post(c, "/locations/lookup", {"url": "", "api_key": "x"}).status_code == 502


def test_create_location(env):
    p, c, server, sim = env
    p._loc_cache = (time.time(), [{"id": 9, "name": "stale"}])
    r = post(c, "/locations/create", {"url": server.url, "api_key": "k", "name": "  Box  "})
    assert r.status_code == 200
    assert r.get_json() == {"location": {"id": 3, "name": "Box"}, "created": True}
    assert p._loc_cache[1] is None  # cache invalidated
    assert c.get(BASE + "/locations").get_json()["locations"][-1] == {"id": 3, "name": "Box"}


def test_create_returns_existing_case_insensitive(env):
    p, c, server, sim = env
    r = post(c, "/locations/create", {"url": server.url, "api_key": "k", "name": " shelf "})
    assert r.get_json() == {"location": {"id": 1, "name": "Shelf"}, "created": False}
    assert len(sim.locations) == 2


@pytest.mark.parametrize("name", [None, "", "   ", 5, "x" * 101])
def test_create_rejects_bad_name(env, name):
    p, c, server, sim = env
    r = post(c, "/locations/create", {"url": server.url, "api_key": "k", "name": name})
    assert r.status_code == 400 and r.get_json()["error"]["code"] == "bad_request"
    assert len(sim.locations) == 2
