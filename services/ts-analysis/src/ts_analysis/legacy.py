"""HTTP client for legacy-core: list merge (connect 1 s, read 5 s) and request forwarding (read 70 s)."""
from __future__ import annotations

import http.client
import json
import socket
from typing import Any
from urllib.parse import urlparse

RELAYED = ("Content-Type", "Cache-Control", "Content-Disposition")


class LegacyUnavailable(Exception):
    """Connection failure, timeout or a malformed answer. Deliberately not an OSError (the handlers map OSError to 400)."""


class LegacyClient:
    def __init__(self, base_url: str, connect_timeout: float = 1.0) -> None:
        parsed = urlparse(base_url)
        self.host, self.port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        self.https = parsed.scheme == "https"
        self.connect_timeout = connect_timeout

    def request(self, method: str, target: str, body: bytes | None = None, read_timeout: float = 5.0
                ) -> tuple[int, dict[str, str], bytes]:
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=self.connect_timeout)
        try:
            conn.connect()
            conn.sock.settimeout(read_timeout)
            headers = {"Content-Type": "application/json", "Content-Length": str(len(body))} if body is not None else {}
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            payload = resp.read()
            relayed = {name: resp.getheader(name) for name in RELAYED if resp.getheader(name)}
            if method == "HEAD" and resp.getheader("Content-Length"):
                relayed["Content-Length"] = resp.getheader("Content-Length")      # no body is read for HEAD: relay the advertised size
            return resp.status, relayed, payload
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            raise LegacyUnavailable(str(exc)) from exc
        finally:
            conn.close()

    def forward(self, method: str, target: str, body: bytes | None = None) -> tuple[int, dict[str, str], bytes]:
        return self.request(method, target, body, read_timeout=70.0)

    def list(self, query: str) -> bytes:
        status, _, payload = self.request("GET", "/api/analyses" + (f"?{query}" if query else ""))
        if status != 200:
            raise LegacyUnavailable(f"legacy-core answered {status}")
        return payload


def parse_rows(payload: bytes) -> list[dict[str, Any]]:
    try:
        rows = json.loads(payload)
    except ValueError as exc:
        raise LegacyUnavailable(f"bad JSON from legacy-core: {exc}") from exc
    if not isinstance(rows, list):
        raise LegacyUnavailable("legacy-core list is not an array")
    return rows
