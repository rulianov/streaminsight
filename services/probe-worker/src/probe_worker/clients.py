"""The two HTTP calls of a probe: ts-analysis (analysis of a finished capture) and media-catalog (capture metadata).

Plain http.client, one short connection per call, hard timeouts (the callers run on the legacy supervisor thread or the command pool).
"""
from __future__ import annotations

import http.client
import json
from typing import Any
from urllib.parse import quote, urlsplit


class HttpError(OSError):
    pass


def _call(base: str, method: str, path: str, body: dict[str, Any], timeout: float, expect: tuple[int, ...]) -> Any:
    parts = urlsplit(base)
    if parts.scheme not in ("http", ""):
        raise HttpError(f"unsupported url scheme {parts.scheme!r}")
    conn = http.client.HTTPConnection(parts.hostname or "", parts.port or 80, timeout=timeout)
    try:
        conn.request(method, path, json.dumps(body).encode(), {"Content-Type": "application/json", "Accept": "application/json"})
        response = conn.getresponse()
        raw = response.read(1 << 20)
        if response.status not in expect:
            raise HttpError(f"{parts.hostname} answered {response.status}")
        return json.loads(raw or b"null")
    except (http.client.HTTPException, ValueError) as exc:
        raise HttpError(f"{parts.hostname}: {type(exc).__name__}") from exc
    finally:
        conn.close()


class CatalogClient:
    """media-catalog `PUT /v1/files/meta {path, title, reference, description, source}` (2 s)."""

    def __init__(self, base_url: str, timeout_s: float = 2.0) -> None:
        self.base, self.timeout_s = base_url, timeout_s

    def put_meta(self, path: str, title: str, reference: str, description: str, source: str) -> dict[str, Any]:
        if not self.base:
            raise HttpError("PROBE_CATALOG_URL is empty")
        return _call(self.base, "PUT", "/v1/files/meta", {"path": path, "title": title, "reference": reference,
                                                          "description": description, "source": source}, self.timeout_s, (200,))


    def put_origin(self, path: str, origin: dict[str, Any]) -> dict[str, Any]:
        """1.4.0 (media-catalog 1.4.0, cycle 30): `PUT /v1/files/meta {path, origin}` is a partial update; origin.kind == "capture" may
        be up to 16 KiB. Raises HttpError (an older catalog answers 400 unknown field origin)."""
        if not self.base:
            raise HttpError("PROBE_CATALOG_URL is empty")
        return _call(self.base, "PUT", "/v1/files/meta", {"path": path, "origin": origin}, self.timeout_s, (200,))

    def delete_file(self, path: str) -> None:
        """`DELETE /v1/files?path=` (rollback of a group start only; best effort)."""
        if not self.base:
            raise HttpError("PROBE_CATALOG_URL is empty")
        _call(self.base, "DELETE", "/v1/files?path=" + quote(path, safe=""), {}, self.timeout_s, (200,))


class AnalysisClient:
    """ts-analysis `POST /v1/analyses {path}` -> `{"id": n}` (3 s)."""

    def __init__(self, base_url: str, timeout_s: float = 3.0) -> None:
        self.base, self.timeout_s = base_url, timeout_s

    def analyze(self, path: str) -> int:
        if not self.base:
            raise HttpError("PROBE_TS_ANALYSIS_URL is empty: automatic analysis is off")
        doc = _call(self.base, "POST", "/v1/analyses", {"path": path}, self.timeout_s, (200, 201, 202))
        if not isinstance(doc, dict) or "id" not in doc:
            raise HttpError("unexpected ts-analysis answer")
        return int(doc["id"])
