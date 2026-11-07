"""Minimal HTTP client for legacy-core and probe-gateway (connect 1 s, per-call read timeout)."""
from __future__ import annotations

import http.client
import socket
from urllib.parse import urlparse


class Unavailable(Exception):
    """Connection failure, timeout or malformed answer. Deliberately not an OSError (the copied handlers map OSError to HTTP 400)."""


class HttpClient:
    def __init__(self, base_url: str, connect_timeout: float = 1.0) -> None:
        parsed = urlparse(base_url)
        self.host, self.port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        self.https = parsed.scheme == "https"
        self.connect_timeout = connect_timeout

    def request(self, method: str, target: str, body: bytes | None = None, read_timeout: float = 10.0) -> tuple[int, dict[str, str], bytes]:
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=self.connect_timeout)
        try:
            conn.connect()
            conn.sock.settimeout(read_timeout)
            headers = {"Content-Type": "application/json", "Content-Length": str(len(body))} if body is not None else {}
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            payload = resp.read()
            relayed = {name: resp.getheader(name) for name in ("Content-Type", "Cache-Control") if resp.getheader(name)}
            if method == "HEAD" and resp.getheader("Content-Length"):
                relayed["Content-Length"] = resp.getheader("Content-Length")
            return resp.status, relayed, payload
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            raise Unavailable(str(exc)) from exc
        finally:
            conn.close()
