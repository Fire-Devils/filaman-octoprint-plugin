# coding=utf-8
import time

import pytest
import requests

from octoprint_filaman import client as fc
from octoprint_filaman.client import (
    FilaManClient, InvalidResponse, NotSent, Rejected, Uncertain,
    check_connection, normalize_url, same_origin,
)

from conftest import free_port

FAST = (1, 0.6)


def mk(server, key="k3y", **kw):
    kw.setdefault("timeout", FAST)
    return FilaManClient(server.url, key, **kw)


# ---- URL handling -------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("http://h:8000", "http://h:8000"),
    ("http://h:8000/", "http://h:8000"),
    ("http://h:8000/api/v1", "http://h:8000"),
    ("http://h:8000/api/v1/", "http://h:8000"),
    ("https://h/sub/api/v1", "https://h/sub"),
    ("  https://h  ", "https://h"),
    ("", ""),
    (None, ""),
])
def test_normalize_url(raw, expected):
    assert normalize_url(raw) == expected


@pytest.mark.parametrize("raw", [
    "h:8000", "ftp://h", "http://", "http://user:pw@h", "http://h?x=1", "http://h:99999999",
])
def test_normalize_url_rejects(raw):
    with pytest.raises(ValueError):
        normalize_url(raw)


def test_same_origin():
    assert same_origin("http://a:80", "http://A")
    assert same_origin("https://a", "https://a:443/x")
    assert same_origin("http://a.", "http://a")
    assert not same_origin("http://a", "https://a")
    assert not same_origin("http://a:8000", "http://a:8001")
    assert not same_origin("http://a", "http://b")
    assert not same_origin("", "")
    assert not same_origin("garbage", "garbage")


# ---- success paths -----------------------------------------------------------------


def test_sends_api_key_header_and_never_follows_nothing(server):
    server.responder = lambda r: ("json", 200, {"items": [], "total": 0})
    mk(server).probe()
    req = server.requests[0]
    assert req["headers"]["authorization"] == "ApiKey k3y"
    assert req["path"].startswith("/api/v1/spools?")


def test_no_key_no_header(server):
    mk(server, key="").probe()
    assert "authorization" not in server.requests[0]["headers"]


def test_pagination_collects_all_pages(server):
    def responder(req):
        page = int(req["path"].split("page=")[1].split("&")[0])
        items = [{"id": page * 10 + i} for i in range(2)]
        return ("json", 200, {"items": items, "total": 6, "page": page, "page_size": 2})
    server.responder = responder
    spools = mk(server).list_spools()
    assert [s["id"] for s in spools] == [10, 11, 20, 21, 30, 31]
    assert len(server.requests) == 3


def test_pagination_stops_on_empty_page(server):
    server.responder = lambda r: ("json", 200, {"items": [], "total": 99})
    assert mk(server).list_spools() == []
    assert len(server.requests) == 1


def test_post_consumption_body(server):
    server.responder = lambda r: ("json", 201, {"id": 1})
    mk(server).post_consumption(7, -1.5, "2026-01-01T00:00:00+00:00", "note")
    req = server.requests[0]
    assert req["method"] == "POST" and req["path"] == "/api/v1/spools/7/consumptions"
    assert req["json"] == {"delta_weight_g": -1.5, "event_at": "2026-01-01T00:00:00+00:00", "note": "note"}


def test_create_location(server):
    server.responder = lambda r: ("json", 201, {"id": 5, "name": "Box"})
    assert mk(server).create_location("Box")["id"] == 5
    req = server.requests[0]
    assert req["method"] == "POST" and req["path"] == "/api/v1/locations" and req["json"] == {"name": "Box"}


@pytest.mark.parametrize("body", [[1], {"name": "x"}, b"nope"])
def test_create_location_bad_shape(server, body):
    server.responder = lambda r: ("json", 201, body)
    with pytest.raises(fc.InvalidResponse):
        mk(server).create_location("Box")


@pytest.mark.parametrize("w", [0, 1.0, float("nan"), float("inf"), -float("inf"), "x", None])
def test_post_consumption_rejects_bad_weight_before_sending(server, w):
    with pytest.raises(NotSent):
        mk(server).post_consumption(7, w, "2026-01-01T00:00:00+00:00", "n")
    assert server.requests == []


def test_post_2xx_with_non_json_body_is_success(server):
    server.responder = lambda r: ("json", 200, b"not json at all")
    mk(server).post_consumption(7, -1.0, "2026-01-01T00:00:00+00:00", "n")


# ---- error classification against a real server ---------------------------------------


def test_connection_refused_is_not_sent():
    c = FilaManClient("http://127.0.0.1:%d" % free_port(), "k", timeout=FAST)
    with pytest.raises(NotSent) as ei:
        c.post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
    assert ei.value.reason == "unreachable"


def test_dns_failure_is_not_sent():
    c = FilaManClient("http://filaman-does-not-exist.invalid", "k", timeout=FAST)
    with pytest.raises(NotSent):
        c.probe()


def test_tls_to_plain_http_is_not_sent_tls(server):
    c = FilaManClient(server.url.replace("http://", "https://"), "k", timeout=FAST)
    with pytest.raises(NotSent) as ei:
        c.probe()
    assert ei.value.reason == "tls"
    assert server.requests == []  # handshake failed before any HTTP request


def test_read_timeout_after_sending_is_uncertain(server):
    server.responder = lambda r: ("sleep", 2.0)
    t0 = time.time()
    with pytest.raises(Uncertain):
        mk(server).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
    assert time.time() - t0 < 1.9
    assert len(server.requests) == 1  # it did reach the server; no retry


def test_dropped_connection_after_sending_is_uncertain(server):
    server.responder = lambda r: ("drop",)
    with pytest.raises(Uncertain):
        mk(server).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
    assert len(server.requests) == 1  # never retried


def test_post_2xx_with_unreadable_body_is_success(server):
    server.responder = lambda r: ("raw", b"HTTP/1.1 201 Created\r\nContent-Length: 100\r\n\r\nabc")
    mk(server).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")


@pytest.mark.parametrize("status,exc", [(500, Uncertain), (400, Rejected)])
def test_post_error_status_with_unreadable_body_keeps_its_class(server, status, exc):
    server.responder = lambda r: ("raw", ("HTTP/1.1 %d X\r\nContent-Length: 100\r\n\r\nabc" % status).encode())
    with pytest.raises(exc):
        mk(server).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")


def test_truncated_get_body_is_an_error(server):
    server.responder = lambda r: ("raw", b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nabc")
    with pytest.raises(Uncertain):
        mk(server).probe()


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirect_is_rejected_and_not_followed(server, second_server, status):
    second_server.responder = lambda r: ("json", 200, {})
    server.responder = lambda r: ("json", status, {}, {"Location": second_server.url + "/x"})
    with pytest.raises(Rejected) as ei:
        mk(server).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
    assert ei.value.status == status
    assert second_server.requests == []  # key never sent to the redirect target


@pytest.mark.parametrize("status", [400, 401, 403, 404, 409, 422, 429])
def test_4xx_is_rejected(server, status):
    server.responder = lambda r: ("json", status, {"detail": "nope"})
    with pytest.raises(Rejected) as ei:
        mk(server).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
    assert ei.value.status == status
    assert ei.value.message == "nope"


@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_5xx_is_uncertain(server, status):
    server.responder = lambda r: ("json", status, {"detail": "boom"})
    with pytest.raises(Uncertain) as ei:
        mk(server).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
    assert ei.value.status == status


def test_error_message_never_contains_key(server):
    server.responder = lambda r: ("json", 400, {"detail": "bad key k3y here"})
    with pytest.raises(Rejected) as ei:
        mk(server).probe()
    assert "k3y" not in ei.value.message
    assert "k3y" not in repr(mk(server))


def test_invalid_json_on_get(server):
    server.responder = lambda r: ("json", 200, b"<html>")
    with pytest.raises(InvalidResponse):
        mk(server).probe()


def test_wrong_shape_on_probe(server):
    server.responder = lambda r: ("json", 200, {"hello": "world"})
    with pytest.raises(InvalidResponse):
        mk(server).probe()


def test_netrc_or_url_auth_cannot_override_header(server, monkeypatch, tmp_path):
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 127.0.0.1 login evil password evil\n")
    monkeypatch.setenv("NETRC", str(netrc))
    mk(server).probe()
    assert server.requests[0]["headers"]["authorization"] == "ApiKey k3y"


# ---- classification of exception flavours (no sockets) ----------------------------------


def _raise(exc):
    def fake(self, *a, **kw):
        raise exc
    return fake


@pytest.mark.parametrize("exc,expected", [
    (requests.exceptions.ConnectTimeout("t"), NotSent),
    (requests.exceptions.ReadTimeout("t"), Uncertain),
    (requests.exceptions.SSLError("[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed"), NotSent),
    (requests.exceptions.SSLError("[SSL: UNEXPECTED_EOF_WHILE_READING] EOF"), Uncertain),
    (requests.exceptions.SSLError("t"), Uncertain),
    (requests.exceptions.InvalidURL("t"), NotSent),
    (requests.exceptions.MissingSchema("t"), NotSent),
    (requests.exceptions.ChunkedEncodingError("t"), Uncertain),
    (requests.exceptions.ConnectionError("weird"), Uncertain),
    (requests.exceptions.TooManyRedirects("t"), Uncertain),
])
def test_exception_flavours(monkeypatch, exc, expected):
    monkeypatch.setattr(requests.Session, "request", _raise(exc))
    with pytest.raises(expected):
        FilaManClient("http://x", "k").post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")


def test_ssl_error_on_get_is_always_not_sent(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", _raise(requests.exceptions.SSLError("EOF")))
    with pytest.raises(NotSent) as ei:
        FilaManClient("http://x", "k").probe()
    assert ei.value.reason == "tls"


def test_ssl_error_wrapped_in_max_retry_error(monkeypatch):
    from urllib3.exceptions import MaxRetryError, SSLError as U3SSL
    wrapped = requests.exceptions.SSLError(MaxRetryError(None, "/x", U3SSL("EOF occurred")))
    monkeypatch.setattr(requests.Session, "request", _raise(wrapped))
    with pytest.raises(Uncertain):
        FilaManClient("http://x", "k").post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")


def test_real_certificate_failure_on_post_is_not_sent(tmp_path):
    import shutil, ssl, subprocess, threading
    from http.server import BaseHTTPRequestHandler, HTTPServer
    if not shutil.which("openssl"):
        pytest.skip("no openssl")
    cert, key = str(tmp_path / "c.pem"), str(tmp_path / "k.pem")
    subprocess.check_call(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", key, "-out", cert,
                           "-days", "1", "-subj", "/CN=localhost"], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    hits = []

    class H(BaseHTTPRequestHandler):
        def do_POST(self):
            hits.append(1)
            self.send_response(201); self.send_header("Content-Length", "0"); self.end_headers()
        log_message = lambda *a: None

    httpd = HTTPServer(("127.0.0.1", 0), H)
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(cert, key)
    httpd.socket = ctx.wrap_socket(httpd.socket, server_side=True)
    threading.Thread(target=httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
    try:
        url = "https://127.0.0.1:%d" % httpd.server_address[1]
        with pytest.raises(NotSent) as ei:
            FilaManClient(url, "k", verify_tls=True, timeout=FAST).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
        assert ei.value.reason == "tls" and hits == []
        FilaManClient(url, "k", verify_tls=False, timeout=FAST).post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")
        assert hits == [1]
    finally:
        httpd.shutdown(); httpd.server_close()


def test_unexpected_exception_after_request_is_uncertain(monkeypatch):
    monkeypatch.setattr(requests.Session, "request", _raise(RuntimeError("x")))
    with pytest.raises(Uncertain):
        FilaManClient("http://x", "k").post_consumption(1, -1.0, "2026-01-01T00:00:00+00:00", "n")


# ---- check_connection codes ---------------------------------------------------------------


def test_check_ok(server):
    assert check_connection(server.url, "k", True)[0] == "ok"


def test_check_not_reachable():
    code, _ = check_connection("http://127.0.0.1:%d" % free_port(), "k", True)
    assert code == "not_reachable"


def test_check_tls(server):
    code, _ = check_connection(server.url.replace("http://", "https://"), "k", True)
    assert code == "tls"


@pytest.mark.parametrize("status,code", [(401, "auth"), (403, "auth"), (404, "not_filaman"), (400, "error"), (302, "error")])
def test_check_status_codes(server, status, code):
    server.responder = lambda r: ("json", status, {})
    assert check_connection(server.url, "k", True)[0] == code


def test_check_5xx_is_error(server):
    server.responder = lambda r: ("json", 500, {})
    assert check_connection(server.url, "k", True)[0] == "error"


def test_check_html_page_is_not_filaman(server):
    server.responder = lambda r: ("json", 200, b"<html>login</html>")
    assert check_connection(server.url, "k", True)[0] == "not_filaman"
    server.responder = lambda r: ("json", 200, {"unrelated": 1})
    assert check_connection(server.url, "k", True)[0] == "not_filaman"


def test_check_invalid_url():
    assert check_connection("nope", "k", True)[0] == "error"
    assert check_connection("", "k", True)[0] == "error"


def test_error_code_mapping():
    assert fc.error_code(NotSent("x", reason="tls")) == "tls"
    assert fc.error_code(NotSent("x")) == "not_reachable"
    assert fc.error_code(Rejected("x", status=401)) == "auth"
    assert fc.error_code(Rejected("x", status=404)) == "not_found"
    assert fc.error_code(Uncertain("x")) == "not_reachable"
    assert fc.error_code(Uncertain("x", status=500)) == "error"
    assert fc.error_code(InvalidResponse("x")) == "not_filaman"
