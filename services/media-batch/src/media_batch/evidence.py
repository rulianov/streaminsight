"""Evidence packages on Kubernetes (2.3.0, package 3C): the shared streamscope.evidence over the services' HTTP APIs.

    status     health-service   GET /api/status
    stream     probe-gateway    POST /api/capture (a snapshot of the rolling buffer in captures/, read here over the same volume)
    picture    probe-gateway    GET /api/streams/{id}/thumbnail
    analysis   ts-analysis      POST /api/analyze, GET /api/analysis/{id}
    timeline   metrics-service  GET /api/streams/{id}/series
    alarms     alarm-service    GET /api/alarms/episodes
    cleanup    media-catalog    DELETE /api/capture (the temporary snapshot)

This pod decodes nothing and starts no process. The packages are on the media-batch data volume, shared by the API replicas.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlencode

from streamscope import evidence

from .log import log

HTTP_TIMEOUT_S = 15
CAPTURE_TIMEOUT_S = 90        # probe-gateway waits up to 70 s for the probe
ANALYSIS_TIMEOUT_S = 600
VISIBLE_WAIT_S = 10           # a new file on NFS can take a moment to appear


class ClusterSource(evidence.Source):
    def __init__(self, urls: dict[str, str], files: Any, poll_s: float = 1.0) -> None:
        self.urls, self.files, self.poll_s = urls, files, poll_s

    # ---------------------------------------------------------------- HTTP
    def _call(self, service: str, path: str, method: str = "GET", body: Any = None,
              timeout: float = HTTP_TIMEOUT_S) -> tuple[bytes, Any]:
        base = self.urls.get(service)
        if not base:
            raise ValueError(f"{service} is not configured")
        request = urllib.request.Request(base.rstrip("/") + path, method=method,
                                         data=None if body is None else json.dumps(body).encode(),
                                         headers={"Content-Type": "application/json"} if body is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.read(), response.headers
        except urllib.error.HTTPError as exc:
            with exc:
                try:
                    message = json.loads(exc.read())["error"]
                except (ValueError, KeyError, TypeError):
                    message = f"answered {exc.code}"
            raise ValueError(f"{service}: {message}") from None
        except (urllib.error.URLError, OSError) as exc:
            raise ValueError(f"{service} is not reachable") from exc

    def _json(self, service: str, path: str, **kwargs: Any) -> Any:
        return json.loads(self._call(service, path, **kwargs)[0])

    # ---------------------------------------------------------------- Source
    def _streams(self) -> list[dict[str, Any]]:
        return self._json("health", "/api/status")["streams"]

    def item(self, stream_id: str) -> dict[str, Any] | None:
        return next((i for i in self._streams() if i.get("id") == stream_id), None)

    def down_channels(self) -> list[dict[str, Any]]:
        return [i for i in self._streams() if (i.get("channel") or {}).get("state") == "down"]

    def snapshot(self, stream_id: str, since: float) -> Path | None:
        reply = self._json("probe", "/api/capture", method="POST", body={"stream_id": stream_id, "analyze": False},
                           timeout=CAPTURE_TIMEOUT_S)
        value = reply["path"]
        deadline = time.time() + VISIBLE_WAIT_S
        while True:
            try:
                path = self.files.resolve_media(value)         # only a file below the media folders is read
                if path.is_file():
                    return path
            except (ValueError, OSError):
                if time.time() >= deadline:
                    raise
            if time.time() >= deadline:
                raise ValueError("the snapshot file is not visible on the shared volume")
            time.sleep(self.poll_s)

    def discard(self, path: Path) -> None:
        try:
            self._call("catalog", "/api/capture", method="DELETE", body={"path": str(path)})
        except ValueError as exc:
            log("evidence.snapshot.kept", level="warning", file=path.name, error=str(exc)[:200])
            raise

    def thumbnail(self, stream_id: str) -> tuple[bytes, float | None] | None:
        deadline = time.time() + 10
        while True:
            data, headers = self._call("probe", f"/api/streams/{quote(stream_id, safe='')}/thumbnail")
            if headers.get_content_type() == "image/jpeg":
                age = headers.get("X-Thumbnail-Age")
                return data, float(age) if age else None
            if not json.loads(data).get("pending") or time.time() >= deadline:
                return None
            time.sleep(self.poll_s)

    def analyze(self, snapshot: Path, trimmed: Path) -> dict[str, Any]:
        # ts-analysis reads the media volume only, so it gets the snapshot (the whole rolling buffer), not the trimmed copy.
        number = self._json("analysis", "/api/analyze", method="POST", body={"path": str(snapshot)})["analysis_id"]
        deadline = time.time() + ANALYSIS_TIMEOUT_S
        while True:
            row = self._json("analysis", f"/api/analysis/{int(number)}", timeout=60)
            if row.get("status") not in ("queued", "running"):
                if not row.get("result"):
                    raise ValueError(row.get("error") or "the analysis failed")
                return row["result"]
            if time.time() >= deadline:
                raise ValueError("the analysis did not finish in time")
            time.sleep(self.poll_s)

    def series(self, stream_id: str, since: float, until: float) -> list[dict[str, Any]]:
        query = urlencode({"since": f"{since:.3f}", "until": f"{until:.3f}"})
        return self._json("metrics", f"/api/streams/{quote(stream_id, safe='')}/series?{query}")["rows"]

    def events(self, stream_id: str, since: float, until: float) -> list[dict[str, Any]]:
        query = urlencode({"stream_id": stream_id, "since": f"{since:.3f}", "until": f"{until:.3f}", "limit": 200})
        return self._json("alarms", f"/api/alarms/episodes?{query}")["rows"]


def make(cfg: Any, files: Any) -> evidence.Evidence | None:
    """None when evidence packages are switched off."""
    if not cfg.evidence_dir:
        return None
    return evidence.Evidence(cfg.evidence_dir, ClusterSource(cfg.evidence_urls, files), max_bytes=cfg.evidence_max_bytes)
