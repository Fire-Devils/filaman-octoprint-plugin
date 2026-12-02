# coding=utf-8
import json
import logging
import os

import pytest

from conftest import FilaManSim, api_client, gcode, make_plugin

BASE = "/plugin/filaman"
KEY = "secret-key-123"


class FakeUser(object):
    is_anonymous = False

    def __init__(self, admin=True):
        self.admin = admin

    def has_permission(self, perm):
        return self.admin


@pytest.fixture(autouse=True)
def current_user(monkeypatch):
    import flask_login
    user = FakeUser()
    monkeypatch.setattr(flask_login, "current_user", user)
    return user


@pytest.fixture
def sim(server):
    s = FilaManSim()
    server.responder = s
    return s


# ---- API key masking -----------------------------------------------------------------------------


def test_settings_load_never_contains_the_key(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    data = p.on_settings_load()
    assert data["api_key"] == "" and data["api_key_set"] is True
    assert KEY not in json.dumps(data, default=str)
    assert "selected_spools" in data


def test_settings_load_for_non_admin(tmp_path, server, sim, current_user):
    p = make_plugin(tmp_path, server)
    p.allowed = {"STATUS"}
    current_user.admin = False
    data = p.on_settings_load()
    assert data["api_key"] == "" and data["api_key_set"] is False
    assert not data["url"]  # restricted for non-admins
    assert KEY not in json.dumps(data, default=str)


def test_restricted_paths_cover_key_and_url():
    from octoprint_filaman import FilaManPlugin
    paths = FilaManPlugin().get_settings_restricted_paths()
    assert ["api_key"] in paths["admin"] and ["url"] in paths["admin"]
    assert ["selected_spools"] in paths["never"]


def test_settings_load_with_key_unset(tmp_path):
    p = make_plugin(tmp_path)
    assert p.on_settings_load()["api_key_set"] is False


@pytest.mark.parametrize("empty", ["", "   ", None, 5, [], {}])
def test_saving_empty_key_keeps_the_stored_one(tmp_path, server, sim, empty):
    p = make_plugin(tmp_path, server)
    p.on_settings_save({"api_key": empty, "track_usage": False})
    assert p._settings.get(["api_key"]) == KEY
    assert p._cfg.api_key == KEY and p._cfg.track_usage is False


def test_saving_new_key_replaces_and_strips(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    p.on_settings_save({"api_key": "  new-key  "})
    assert p._cfg.api_key == "new-key"
    assert p.on_settings_load()["api_key"] == ""


def test_save_ignores_selection_and_derived_fields(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    p.select_spool(0, 1)
    p.on_settings_save({"selected_spools": {"0": 3, "1": 2}, "api_key_set": True, "track_usage": False})
    assert p._selected == {0: 1}
    assert p._settings.get(["selected_spools"]) == {"0": 1}
    assert p._settings.get(["api_key_set"]) is None


def test_save_validates_values(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    p.on_settings_save({"autoset_interval": 1, "autoset_mode": "bogus", "location_id": "5",
                        "warn_low_margin_g": -3, "autoset_tool": -2, "autoset_device_id": "  ", "url": "  http://x:1/ "})
    c = p._cfg
    assert (c.autoset_interval, c.autoset_mode, c.location_id, c.warn_low_margin_g, c.autoset_tool) == (2, "off", None, 0.0, 0)
    assert c.autoset_device_id is None and c.url == "http://x:1"
    p.on_settings_save({"autoset_interval": 999, "autoset_mode": "auto", "location_id": 4,
                        "warn_low_margin_g": "12.5", "autoset_tool": "1", "autoset_device_id": "dev"})
    c = p._cfg
    assert (c.autoset_interval, c.autoset_mode, c.location_id, c.autoset_tool, c.autoset_device_id) == (60, "auto", 4, 1, "dev")
    assert c.warn_low_margin_g == 0.0  # strings are not numbers


def test_save_accepts_url_variants(tmp_path):
    p = make_plugin(tmp_path)
    for raw in ("http://h:8000", "http://h:8000/", "http://h:8000/api/v1", "http://h:8000/api/v1/"):
        p.on_settings_save({"url": raw})
        assert p._cfg.url == "http://h:8000"


def test_no_key_in_logs_responses_files_or_notices(tmp_path, server, sim, caplog):
    caplog.set_level(logging.DEBUG)
    p = make_plugin(tmp_path, server)
    c = api_client(p)
    p.select_spool(0, 1)
    responses = []
    # a server that echoes the key everywhere, fails, drops and sleeps
    for responder in (
        lambda r: ("json", 400, {"detail": "bad " + r["headers"].get("authorization", "")}),
        lambda r: ("json", 500, {"detail": "boom " + KEY}),
        lambda r: ("drop",),
        lambda r: ("json", 302, {}, {"Location": "http://127.0.0.1:1/?k=" + KEY}),
    ):
        server.responder = responder
        p.on_event("PrintStarted", {"name": "a"})
        gcode(p, "G1 E100")
        p.on_event("PrintDone", {})
        p._sender.run_once()
        p._refresh_cache()
        p.select_spool(0, 2)
        p.select_spool(0, 1)
        for path in ("/state", "/spools?refresh=1", "/locations"):
            responses.append(c.get(BASE + path).get_data(as_text=True))
        responses.append(c.post(BASE + "/test", json={"url": server.url, "api_key": ""}).get_data(as_text=True))
        responses.append(c.post(BASE + "/test", json={"url": server.url, "api_key": KEY}).get_data(as_text=True))
        responses.append(c.post(BASE + "/tools/0/spool", json={"spool_id": 1}).get_data(as_text=True))
    blob = "\n".join(responses) + caplog.text + json.dumps(p._plugin_manager.messages)
    blob += json.dumps(p._queue.entries())
    for name in os.listdir(p._data_dir):
        blob += open(os.path.join(p._data_dir, name), errors="replace").read()
    assert KEY not in blob


def test_client_repr_and_error_text_hide_key(tmp_path):
    from octoprint_filaman.client import FilaManClient
    assert KEY not in repr(FilaManClient("http://x", KEY))


# ---- /test must not leak the stored key -----------------------------------------------------------------


def do_test(c, **body):
    return c.post(BASE + "/test", json=body).get_json()


def keys_seen(srv):
    return [r["headers"].get("authorization") for r in srv.requests]


def test_test_uses_stored_key_only_for_the_stored_server(tmp_path, server, second_server, sim):
    second_server.responder = FilaManSim()
    p = make_plugin(tmp_path, server)
    c = api_client(p)
    r = do_test(c, url=server.url, api_key="", verify_tls=True)
    assert r == {"ok": True, "code": "ok", "message": "Connected"}
    assert keys_seen(server) == ["ApiKey " + KEY]

    # other host/port: the stored key must not be sent
    r = do_test(c, url=second_server.url, api_key="")
    assert keys_seen(second_server) == [None]
    assert KEY not in json.dumps(r)

    # explicit key is used as typed, for any server
    do_test(c, url=second_server.url, api_key="typed-key")
    assert keys_seen(second_server)[-1] == "ApiKey typed-key"


@pytest.mark.parametrize("variant", ["{u}/", "{u}/api/v1", "{u}/api/v1/", "  {u}  ", "{U}"])
def test_test_url_variants_of_stored_server_use_stored_key(tmp_path, server, sim, variant):
    p = make_plugin(tmp_path, server)
    c = api_client(p)
    url = variant.format(u=server.url, U=server.url.upper().replace("HTTP", "http"))
    do_test(c, url=url, api_key="")
    assert keys_seen(server)[-1] == "ApiKey " + KEY


def test_test_other_scheme_or_port_same_host_is_a_different_origin(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    c = api_client(p)
    host_port = server.url.split("//")[1]
    host = host_port.split(":")[0]
    # https on the same host:port (will fail TLS but must not send anything), other port
    r = do_test(c, url="https://" + host_port, api_key="")
    assert r["code"] == "tls" and server.requests == []
    do_test(c, url="http://%s:%d" % (host, int(host_port.split(":")[1]) + 1), api_key="")
    assert server.requests == []
    # same host + port spelled differently via userinfo is rejected outright
    r = do_test(c, url="http://evil@" + host_port, api_key="")
    assert r["code"] == "error" and server.requests == []


def test_test_redirect_does_not_forward_key(tmp_path, server, second_server, sim):
    second_server.responder = FilaManSim()
    server.responder = lambda r: ("json", 302, {}, {"Location": second_server.url + "/api/v1/spools"})
    p = make_plugin(tmp_path, server)
    r = do_test(api_client(p), url=server.url, api_key="")
    assert r["ok"] is False and r["code"] == "error"
    assert second_server.requests == []


def test_test_without_stored_key_sends_no_header(tmp_path, server, sim):
    p = make_plugin(tmp_path)
    r = do_test(api_client(p), url=server.url, api_key="")
    assert keys_seen(server) == [None]
    assert r["ok"] is True  # sim does not demand auth


def test_test_codes_and_validation(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    c = api_client(p)
    server.responder = lambda r: ("json", 401, {})
    assert do_test(c, url=server.url, api_key="x")["code"] == "auth"
    server.responder = lambda r: ("json", 404, {})
    assert do_test(c, url=server.url, api_key="x")["code"] == "not_filaman"
    assert do_test(c, url="", api_key="x")["code"] == "error"
    assert c.post(BASE + "/test", data="{bad", content_type="application/json").status_code == 400
    assert c.post(BASE + "/test", json=[1]).status_code == 400
    assert do_test(c, url=123, api_key=5)["code"] == "error"


def test_test_verify_tls_flag_is_passed(tmp_path, server, sim, monkeypatch):
    seen = []
    import requests
    real = requests.Session.request

    def spy(self, *a, **kw):
        seen.append(kw.get("verify"))
        return real(self, *a, **kw)
    monkeypatch.setattr(requests.Session, "request", spy)
    c = api_client(make_plugin(tmp_path, server))
    do_test(c, url=server.url, api_key="k", verify_tls=False)
    do_test(c, url=server.url, api_key="k")
    assert seen == [False, True]


def test_test_response_never_contains_stored_key_even_if_server_echoes_it(tmp_path, server, sim):
    server.responder = lambda r: ("json", 400, {"detail": "your key " + r["headers"].get("authorization", "")})
    p = make_plugin(tmp_path, server)
    raw = api_client(p).post(BASE + "/test", json={"url": server.url, "api_key": ""}).get_data(as_text=True)
    assert KEY not in raw


def test_csrf_protection_flag(tmp_path):
    assert make_plugin(tmp_path).is_blueprint_csrf_protected() is True


# ---- plugin metadata --------------------------------------------------------------------------------------


def test_templates_assets_and_defaults(tmp_path):
    p = make_plugin(tmp_path)
    cfgs = p.get_template_configs()
    by_type = dict((c["type"], c) for c in cfgs)
    assert by_type["sidebar"]["template"] == "filaman_sidebar.jinja2" and by_type["sidebar"]["custom_bindings"] is True
    assert by_type["settings"]["template"] == "filaman_settings.jinja2" and by_type["settings"]["custom_bindings"] is True
    assert by_type["generic"]["template"] == "filaman_modals.jinja2"
    assert p.get_assets() == {"js": ["js/filaman.js"], "css": ["css/filaman.css"]}
    d = p.get_settings_defaults()
    assert d == {"url": "", "api_key": "", "verify_tls": True, "selected_spools": {}, "autoset_mode": "off",
                 "autoset_tool": 0, "autoset_interval": 5, "autoset_device_id": None, "location_id": None,
                 "restore_location": True, "check_before_print": True, "warn_low_margin_g": 0, "track_usage": True}


def test_plugin_load_registers_hooks():
    import octoprint_filaman as m
    m.__plugin_load__()
    assert set(m.__plugin_hooks__) == {
        "octoprint.comm.protocol.gcode.sent",
        "octoprint.access.permissions",
        "octoprint.plugin.softwareupdate.check_config",
    }
    assert m.__plugin_implementation__ is not None
    assert m.__plugin_pythoncompat__ == ">=3.9,<4"


# ---- stored key stays with the stored address -----------------------------------------------------


@pytest.mark.parametrize("url", ["http://evil.example", "https://127.0.0.1:1", "", "not a url"])
def test_changing_the_address_without_key_drops_the_stored_key(tmp_path, server, sim, url):
    p = make_plugin(tmp_path, server)
    p.on_settings_save({"url": url, "api_key": ""})
    assert not p._settings.get(["api_key"])


def test_changing_the_path_drops_the_key_and_test_does_not_use_it(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    other = p._settings.get(["url"]) + "/other"
    assert not p._same_server(other, p._settings.get(["url"]))
    p.on_settings_save({"url": other})
    assert not p._settings.get(["api_key"])


def test_address_variants_and_typed_key_keep_working(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    url = p._settings.get(["url"])
    p.on_settings_save({"url": url + "/api/v1/", "api_key": ""})
    assert p._settings.get(["api_key"]) == KEY
    p.on_settings_save({"url": "http://new.example", "api_key": "new-key"})
    assert p._settings.get(["api_key"]) == "new-key"


def test_hidden_url_does_not_clear_anything(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    url = p._settings.get(["url"])
    p.on_settings_save({"url": None, "api_key": ""})
    assert p._settings.get(["url"]) == url and p._settings.get(["api_key"]) == KEY


@pytest.mark.parametrize("stored,typed_key,expected", [(True, "", True), (False, "", False), (True, "typed", False)])
def test_stored_key_is_never_tested_with_weaker_tls(tmp_path, server, sim, monkeypatch, stored, typed_key, expected):
    import octoprint_filaman
    p = make_plugin(tmp_path, server)
    p.on_settings_save({"verify_tls": stored, "api_key": KEY})
    seen = []
    monkeypatch.setattr(octoprint_filaman.fm_client, "check_connection",
                        lambda url, key, verify: seen.append((key, verify)) or ("ok", ""))
    r = api_client(p).post(BASE + "/test", json={"url": p._settings.get(["url"]), "api_key": typed_key,
                                                 "verify_tls": False})
    assert r.status_code == 200 and seen == [(typed_key or KEY, expected)]


def test_switching_tls_verification_off_needs_the_key_again(tmp_path, server, sim):
    p = make_plugin(tmp_path, server)
    p.on_settings_save({"verify_tls": True, "api_key": KEY})
    p.on_settings_save({"verify_tls": True, "api_key": ""})
    assert p._settings.get(["api_key"]) == KEY
    p.on_settings_save({"verify_tls": False})
    assert not p._settings.get(["api_key"])
    p.on_settings_save({"verify_tls": False, "api_key": KEY})
    p.on_settings_save({"verify_tls": True})
    assert p._settings.get(["api_key"]) == KEY


def test_test_uses_address_and_key_of_one_snapshot(tmp_path, server, sim, monkeypatch):
    import octoprint_filaman
    p = make_plugin(tmp_path, server)
    p._settings.set(["url"], "http://new.example")  # settings changed, snapshot still old
    seen = []
    monkeypatch.setattr(octoprint_filaman.fm_client, "check_connection",
                        lambda url, key, verify: seen.append(key) or ("ok", ""))
    api_client(p).post(BASE + "/test", json={"url": "http://new.example", "api_key": ""})
    assert seen == [""]
