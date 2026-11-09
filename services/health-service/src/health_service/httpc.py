"""A tiny HTTP client for the service-to-service calls (alarm-service, notification-service, ts-analysis, the history owners, legacy-core). Standard
library only, no redirects, no proxy (in-cluster addresses), every call has a timeout. HTTP error statuses are returned, not raised (the callers relay
them); only a connection problem raises `Unavailable`."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import urlsplit


class Unavailable(Exception):
    pass


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *a: Any, **k: Any) -> None:
        return None


_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect)


def request(method: str, base: str, path: str, body: bytes | None = None, timeout: float = 5.0,
            content_type: str = "application/json") -> tuple[int, dict[str, str], bytes]:
    url = base.rstrip("/") + path
    if urlsplit(url).scheme not in ("http", "https"):
        raise Unavailable("bad URL scheme")
    req = urllib.request.Request(url, data=body, method=method, headers={"Content-Type": content_type, "Accept": "application/json"} if body is not None
                                 else {"Accept": "application/json"})
    try:
        with _OPENER.open(req, timeout=timeout) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as exc:
        return exc.code, dict(exc.headers or {}), exc.read()
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise Unavailable(type(exc).__name__) from None


def get_json(base: str, path: str, timeout: float = 5.0) -> Any:
    status, _, payload = request("GET", base, path, timeout=timeout)
    if status != 200:
        raise Unavailable(f"status {status}")
    try:
        return json.loads(payload)
    except ValueError:
        raise Unavailable("bad JSON") from None
