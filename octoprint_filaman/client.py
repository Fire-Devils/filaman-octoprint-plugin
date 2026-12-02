# coding=utf-8
"""Small stateless HTTP client for the FilaMan REST API.

Errors are classified by what is known about the request:

* :class:`NotSent`   - the request certainly did not reach the server (DNS, refused,
  connect timeout, TLS handshake, invalid URL). Safe to retry.
* :class:`Rejected`  - the server answered with 4xx or 3xx. Retrying the same request
  will not help (except 401/403/429, which the caller may treat as temporary).
* :class:`Uncertain` - the request may or may not have been processed (read timeout,
  connection dropped after sending, 5xx). Never resend a non-idempotent request.

There are no automatic retries and redirects are never followed.
"""
from __future__ import absolute_import, division, print_function, unicode_literals

import json
import math

import requests

try:  # urllib3 is a dependency of requests
    from urllib3.exceptions import (
        ConnectTimeoutError,
        MaxRetryError,
        NewConnectionError,
        ProtocolError,
        SSLError as Urllib3SSLError,
    )
except Exception:  # pragma: no cover
    ConnectTimeoutError = MaxRetryError = NewConnectionError = ProtocolError = None
    Urllib3SSLError = None

try:
    from urllib.parse import urlsplit
except ImportError:  # pragma: no cover
    from urlparse import urlsplit

DEFAULT_TIMEOUT = (3, 10)
MAX_BODY_BYTES = 32 * 1024 * 1024
MAX_PAGES = 200
USER_AGENT = "FilaMan-OctoPrint-Plugin"


class FilaManError(Exception):
    """Base class. ``status`` is the HTTP status or None, ``message`` is safe to show."""

    def __init__(self, message="", status=None):
        super(FilaManError, self).__init__(message)
        self.message = message
        self.status = status


class NotSent(FilaManError):
    """Request did not leave this machine / never reached the server."""

    def __init__(self, message="", reason="unreachable"):
        super(NotSent, self).__init__(message)
        self.reason = reason  # "unreachable", "tls" or "invalid_url"


class Rejected(FilaManError):
    """Server answered 4xx or 3xx."""


class Uncertain(FilaManError):
    """Outcome unknown: read timeout, dropped connection or 5xx."""


class InvalidResponse(FilaManError):
    """Server answered 2xx but the body is not what a FilaMan server sends."""


# ---- URL helpers --------------------------------------------------------------


def normalize_url(url):
    """Return the base URL without trailing slash and without ``/api/v1``.

    Returns ``""`` for empty input and raises ValueError for unusable URLs.
    """
    if url is None:
        return ""
    url = url.strip()
    if not url:
        return ""
    url = url.rstrip("/")
    if url.lower().endswith("/api/v1"):
        url = url[: -len("/api/v1")].rstrip("/")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("http", "https") or not parts.hostname:
        raise ValueError("URL must start with http:// or https://")
    if parts.username is not None or parts.password is not None:
        raise ValueError("URL must not contain credentials")
    if parts.query or parts.fragment:
        raise ValueError("URL must not contain a query or fragment")
    try:
        parts.port  # noqa - raises ValueError for bad ports
    except ValueError:
        raise ValueError("invalid port")
    return url


def _origin(url):
    parts = urlsplit(url)
    scheme = (parts.scheme or "").lower()
    host = (parts.hostname or "").lower().rstrip(".")
    try:
        port = parts.port
    except ValueError:
        port = None
    if port is None:
        port = 443 if scheme == "https" else 80
    return scheme, host, port


def same_origin(a, b):
    """True when scheme, host and port of both URLs are equal."""
    try:
        oa, ob = _origin(a or ""), _origin(b or "")
    except Exception:
        return False
    return bool(oa[0] and oa[1]) and oa == ob


def mask_secret(text, secret):
    if secret and text:
        return text.replace(secret, "***")
    return text


def _no_auth(request):
    """Prevent requests from adding netrc / URL credentials over our header."""
    return request


# ---- client ------------------------------------------------------------------------


class FilaManClient(object):
    """Stateless and thread-safe: every call uses its own short-lived session."""

    def __init__(self, url, api_key, verify_tls=True, timeout=DEFAULT_TIMEOUT):
        self.base = normalize_url(url)
        self.api_key = api_key or ""
        self.verify_tls = bool(verify_tls)
        self.timeout = timeout

    def __repr__(self):  # never leak the key
        return "<FilaManClient %s>" % self.base

    # -- low level ------------------------------------------------------------

    @staticmethod
    def _is_cert_error(exc):
        """True for certificate verification failures (the handshake never completed)."""
        import ssl

        seen, stack = set(), [exc]
        while stack:
            cur = stack.pop()
            if cur is None or id(cur) in seen:
                continue
            seen.add(id(cur))
            if isinstance(cur, ssl.SSLCertVerificationError):
                return True
            text = str(cur).lower()
            if "certificate verify failed" in text or "certificate_verify_failed" in text:
                return True
            stack.extend(a for a in getattr(cur, "args", ()) if isinstance(a, BaseException))
            stack.append(getattr(cur, "reason", None))
            stack.append(cur.__cause__)
        return False

    def _classify_exception(self, exc, write=False):
        """Classify a requests exception. For writes only certificate verification
        errors count as "not sent": urllib3 wraps handshake and read SSL errors alike."""
        text = mask_secret(str(exc), self.api_key)
        if isinstance(
            exc,
            (
                requests.exceptions.MissingSchema,
                requests.exceptions.InvalidSchema,
                requests.exceptions.InvalidURL,
                requests.exceptions.InvalidHeader,
            ),
        ):
            return NotSent("invalid url", reason="invalid_url")
        if isinstance(exc, requests.exceptions.SSLError):
            if write and not self._is_cert_error(exc):
                return Uncertain("TLS error")
            return NotSent("TLS error", reason="tls")
        if isinstance(exc, requests.exceptions.ProxyError):
            return NotSent("proxy error", reason="unreachable")
        if isinstance(exc, requests.exceptions.ConnectTimeout):
            return NotSent("connect timeout", reason="unreachable")
        if isinstance(exc, requests.exceptions.ReadTimeout):
            return Uncertain("read timeout")
        if isinstance(exc, requests.exceptions.ConnectionError):
            inner = exc.args[0] if exc.args else None
            if MaxRetryError is not None and isinstance(inner, MaxRetryError):
                reason = getattr(inner, "reason", None)
                if Urllib3SSLError is not None and isinstance(reason, Urllib3SSLError):
                    if write and not self._is_cert_error(exc):
                        return Uncertain("TLS error")
                    return NotSent("TLS error", reason="tls")
                if isinstance(reason, (NewConnectionError, ConnectTimeoutError)):
                    return NotSent("connection failed", reason="unreachable")
                # Retries exhausted for some other reason: unknown whether sent.
                return Uncertain("connection error")
            if ProtocolError is not None and isinstance(inner, ProtocolError):
                return Uncertain("connection dropped")
            # Unknown ConnectionError flavour: the request may have been sent.
            return Uncertain("connection error: %s" % text[:100])
        return Uncertain("request failed: %s" % type(exc).__name__)

    def _request(self, method, path, params=None, json_body=None):
        if not self.base:
            raise NotSent("not configured", reason="invalid_url")
        url = self.base + "/api/v1" + path
        headers = {"Accept": "application/json", "User-Agent": USER_AGENT}
        if self.api_key:
            headers["Authorization"] = "ApiKey " + self.api_key
        session = requests.Session()
        try:
            try:
                response = session.request(
                    method,
                    url,
                    params=params,
                    json=json_body,
                    headers=headers,
                    timeout=self.timeout,
                    verify=self.verify_tls,
                    allow_redirects=False,
                    auth=_no_auth,
                    stream=True,
                )
                try:
                    try:
                        body = self._read_body(response)
                    except FilaManError:
                        if method == "GET":
                            raise
                        body = b""  # the status line is what counts for a write
                    except requests.exceptions.RequestException:
                        if method == "GET":
                            raise
                        body = b""
                finally:
                    response.close()
            except FilaManError:
                raise
            except requests.exceptions.RequestException as exc:
                raise self._classify_exception(exc, write=(method != "GET"))
            except Exception as exc:
                # e.g. ValueError from a malformed header: nothing was sent
                if isinstance(exc, (ValueError, UnicodeError)):
                    raise NotSent("invalid request", reason="invalid_url")
                raise Uncertain("request failed: %s" % type(exc).__name__)
        finally:
            session.close()

        status = response.status_code
        if 200 <= status < 300:
            return status, body
        message = self._error_message(body)
        if 300 <= status < 400:
            raise Rejected("redirect (%d) not followed" % status, status=status)
        if 400 <= status < 500:
            raise Rejected(message or ("HTTP %d" % status), status=status)
        raise Uncertain(message or ("HTTP %d" % status), status=status)

    @staticmethod
    def _read_body(response):
        chunks = []
        size = 0
        for chunk in response.iter_content(chunk_size=65536):
            size += len(chunk)
            if size > MAX_BODY_BYTES:
                raise Uncertain("response too large")
            chunks.append(chunk)
        return b"".join(chunks)

    def _error_message(self, body):
        import json

        try:
            data = json.loads(body.decode("utf-8", "replace"))
        except Exception:
            return ""
        message = ""
        if isinstance(data, dict):
            detail = data.get("detail", data.get("message"))
            if isinstance(detail, str):
                message = detail
            elif isinstance(detail, list) and detail:
                first = detail[0]
                if isinstance(first, dict) and isinstance(first.get("msg"), str):
                    message = first["msg"]
            err = data.get("error")
            if not message and isinstance(err, dict) and isinstance(err.get("message"), str):
                message = err["message"]
        return mask_secret(message, self.api_key)[:200]

    def _get_json(self, path, params=None):
        import json

        _status, body = self._request("GET", path, params=params)
        try:
            return json.loads(body.decode("utf-8"))
        except Exception:
            raise InvalidResponse("response is not JSON")

    # -- API ---------------------------------------------------------------------

    def probe(self):
        """Cheap reachability/auth/shape check. Returns the parsed first page."""
        data = self._get_json("/spools", {"page": 1, "page_size": 1})
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise InvalidResponse("unexpected response shape")
        return data

    def get_spool(self, spool_id):
        data = self._get_json("/spools/%d" % int(spool_id))
        if not isinstance(data, dict) or "id" not in data:
            raise InvalidResponse("unexpected response shape")
        return data

    def _paginate(self, path, page_size=200, extra=None):
        items = []
        page = 1
        while page <= MAX_PAGES:
            params = {"page": page, "page_size": page_size}
            params.update(extra or {})
            data = self._get_json(path, params)
            if not isinstance(data, dict) or not isinstance(data.get("items"), list):
                raise InvalidResponse("unexpected response shape")
            chunk = data["items"]
            items.extend(chunk)
            total = data.get("total")
            if not chunk or (isinstance(total, int) and len(items) >= total):
                break
            page += 1
        return items

    def list_spools(self):
        return self._paginate(
            "/spools", extra={"sort_by": "id", "sort_order": "desc"}
        )

    def list_locations(self):
        return self._paginate("/locations")

    def create_location(self, name):
        """Create a location (needs ``locations:create``). Returns the created dict."""
        _status, body = self._request("POST", "/locations", json_body={"name": name})
        try:
            data = json.loads(body.decode("utf-8"))
        except Exception:
            raise InvalidResponse("response is not JSON")
        if not isinstance(data, dict) or "id" not in data:
            raise InvalidResponse("unexpected response shape")
        return data

    def list_events(self, page_size=50):
        data = self._get_json(
            "/spools/all-events",
            {
                "page": 1,
                "page_size": page_size,
                "sort_by": "event_at",
                "sort_order": "desc",
            },
        )
        if not isinstance(data, dict) or not isinstance(data.get("items"), list):
            raise InvalidResponse("unexpected response shape")
        return data["items"]

    def post_consumption(self, spool_id, delta_weight_g, event_at, note):
        """Book a consumption. NOT idempotent: never call twice for one entry."""
        if (
            not isinstance(delta_weight_g, (int, float))
            or math.isnan(delta_weight_g)
            or math.isinf(delta_weight_g)
            or delta_weight_g >= 0
        ):
            raise NotSent("invalid weight", reason="invalid_request")
        self._request(
            "POST",
            "/spools/%d/consumptions" % int(spool_id),
            json_body={
                "delta_weight_g": delta_weight_g,
                "event_at": event_at,
                "note": note,
            },
        )

    def move_spool(self, spool_id, location_id, note):
        self._request(
            "POST",
            "/spools/%d/move" % int(spool_id),
            json_body={"location_id": location_id, "note": note},
        )


def error_code(exc):
    """Map a client exception to a short machine readable code."""
    if isinstance(exc, NotSent):
        return "tls" if exc.reason == "tls" else (
            "invalid_url" if exc.reason == "invalid_url" else "not_reachable"
        )
    if isinstance(exc, Rejected):
        if exc.status in (401, 403):
            return "auth"
        return "not_found" if exc.status == 404 else "error"
    if isinstance(exc, Uncertain):
        return "not_reachable" if exc.status is None else "error"
    if isinstance(exc, InvalidResponse):
        return "not_filaman"
    return "error"


def check_connection(url, api_key, verify_tls):
    """Run a connection test and return ``(code, message)``.

    Codes: ok, not_reachable, tls, auth, not_filaman, error. Never raises.
    """
    try:
        client = FilaManClient(url, api_key, verify_tls)
    except ValueError as exc:
        return "error", str(exc)
    try:
        client.probe()
    except NotSent as exc:
        if exc.reason == "tls":
            return "tls", "TLS certificate could not be verified"
        if exc.reason == "invalid_url":
            return "error", "invalid URL"
        return "not_reachable", "FilaMan could not be reached"
    except Rejected as exc:
        if exc.status in (401, 403):
            return "auth", "The API key was not accepted"
        if exc.status == 404:
            return "not_filaman", "This does not look like a FilaMan server"
        return "error", exc.message or "unexpected answer"
    except Uncertain as exc:
        if exc.status is None:
            return "not_reachable", "FilaMan did not answer in time"
        return "error", exc.message or "server error"
    except InvalidResponse:
        return "not_filaman", "This does not look like a FilaMan server"
    except Exception:
        return "error", "unexpected error"
    return "ok", "Connected"


