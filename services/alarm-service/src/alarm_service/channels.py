"""What the incidents need of other services: the channel states (health-service `/api/status`) and the links between channels
(source-registry `/api/channel-links`). The pod needs the health-client label of the health-service NetworkPolicy."""
from __future__ import annotations

import http.client
import json
import urllib.request
from typing import Any

from streamscope import incidents

from .config import Config
from .log import log

MAX_BYTES = 32 << 20
ERRORS = (OSError, ValueError, KeyError, TypeError, AttributeError, http.client.HTTPException)


class Channels:
    def __init__(self, cfg: Config, timeout: float = 4.0) -> None:
        self.status_url = cfg.health_url.rstrip("/") + "/api/status?lite=1"
        self.links_url = cfg.sources_url.rstrip("/") + "/api/channel-links"
        self.timeout = timeout
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))     # in-cluster only

    def _get(self, url: str) -> Any:
        with self.opener.open(url, timeout=self.timeout) as response:
            return json.loads(response.read(MAX_BYTES))

    def read(self) -> tuple[dict[str, Any], dict[str, list[dict[str, str]]]]:
        """(status, {channel: links}); raises one of ERRORS when either answer is missing or has another shape."""
        status = self._get(self.status_url)
        if not isinstance(status["streams"], list):
            raise ValueError("status without a list of streams")
        links: dict[str, list[dict[str, str]]] = {}
        for item in self._get(self.links_url)["links"]:
            links.setdefault(item["stream_id"], []).append({"stream_id": item["other"], "relation": item["relation"]})
        return status, links

    def context(self) -> tuple[dict[str, Any], dict[str, Any]]:
        """(links, states) for one incident's detail; both empty when they cannot be read: the incident is still shown."""
        try:
            status, links = self.read()
            return links, {c["id"]: c for c in incidents.channels_from_status(status["streams"])}
        except ERRORS as exc:
            log("incidents.context_unavailable", level="warning", error=str(exc)[:200])
            return {}, {}
