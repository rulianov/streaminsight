"""The data of the cluster for a share: GET requests to the services that own it. An error is an OSError."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any
from urllib.parse import quote, urlencode

from streamscope import share

from .config import Config

MAX_ANSWER = 32 << 20


class ClusterSource:
    def __init__(self, cfg: Config) -> None:
        self.cfg = cfg
        # no proxy from the environment: these are cluster addresses
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))

    def _get(self, base: str, path: str) -> tuple[int, str, bytes]:
        if not base:
            raise OSError("this service is not configured")
        with self.opener.open(base + path, timeout=self.cfg.timeout_s) as response:
            body = response.read(MAX_ANSWER + 1)
            if len(body) > MAX_ANSWER:
                raise OSError("the answer of a service is too large")
            return response.status, response.headers.get_content_type(), body

    def _json(self, base: str, path: str) -> Any:
        try:
            return json.loads(self._get(base, path)[2])
        except ValueError as exc:
            raise OSError("a service did not answer with JSON") from exc

    def channels(self) -> list[dict[str, Any]]:
        return self._json(self.cfg.status_url, "/api/status?lite=1")["streams"]

    def history(self, hours: int, ids: list[str]) -> dict[str, Any]:
        query = urlencode({"hours": hours, "ids": ",".join(ids)})
        return self._json(self.cfg.history_url, f"/api/channels/history?{query}")

    def picture(self, channel_id: str) -> bytes | None:
        try:
            status, mime, body = self._get(self.cfg.pictures_url, f"/api/streams/{quote(channel_id, safe='')}/thumbnail")
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                return None
            raise
        return body if status == 200 and mime == "image/jpeg" else None

    def report(self, run_id: str) -> dict[str, Any]:
        try:
            run = self._json(self.cfg.reports_url, f"/api/reports/runs/{quote(run_id, safe='')}?report=1")
        except urllib.error.HTTPError as exc:
            exc.close()
            if exc.code == 404:
                raise share.NotFound("report run not found") from None
            raise
        if "report" not in run:
            raise share.NotFound("this report run has no report (yet)")
        return run["report"]
