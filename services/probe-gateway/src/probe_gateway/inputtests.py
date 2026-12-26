"""Input tests (2.3.0) are run by source-controller: it may create pods, this service may not. The request holds a passphrase;
nothing of it is logged."""
from __future__ import annotations

import json
import urllib.error
import urllib.request
from typing import Any

from .log import log

PATH = "/v1/input-tests"
TIMEOUT_S = 15.0
UNAVAILABLE = "input tests are unavailable; try again"


class ControllerTests:
    def __init__(self, base_url: str) -> None:
        self.base = base_url
        self.opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))     # in-cluster only

    def _call(self, path: str, data: bytes | None = None) -> tuple[int, dict[str, Any]]:
        if not self.base:
            return 503, {"error": UNAVAILABLE}
        request = urllib.request.Request(self.base + path, data=data, headers={"Content-Type": "application/json"} if data else {})
        try:
            with self.opener.open(request, timeout=TIMEOUT_S) as response:
                status, raw = response.status, response.read()
        except urllib.error.HTTPError as exc:
            status, raw = exc.code, exc.read()
        except (OSError, ValueError) as exc:
            log("inputtest.unavailable", level="warning", error=type(exc).__name__)
            return 503, {"error": UNAVAILABLE}
        try:
            body = json.loads(raw)
            if isinstance(body, dict) and (status < 400 or "error" in body):
                return status, body
        except ValueError:
            pass
        return 503, {"error": UNAVAILABLE}

    def start(self, request: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return self._call(PATH, json.dumps(request).encode())

    def get(self, test_id: str) -> tuple[int, dict[str, Any]]:
        if not test_id.isalnum():                       # never a path of its own on the controller
            return 404, {"error": "unknown test"}
        return self._call(f"{PATH}/{test_id}")
