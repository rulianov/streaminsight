"""Forwarding to legacy-core (mirror mode) and the read-your-writes wait (design 4.1)."""
from __future__ import annotations

import http.client
import socket
from typing import Any
from urllib.parse import urlparse

from .informer import SourceCache

RELAYED = ("Content-Type", "Cache-Control", "Content-Disposition")
CONNECT_TIMEOUT_S = 2.0
READ_TIMEOUT_S = 60.0
READ_TIMEOUT_APPLY_S = 300.0         # legacy joins every restarted worker for up to 15 s each


class LegacyUnavailable(Exception):
    """Connection failure, timeout, malformed answer or a 5xx. Deliberately not an OSError (handlers map OSError to 400)."""


class LegacyClient:
    def __init__(self, base_url: str, connect_timeout: float = CONNECT_TIMEOUT_S) -> None:
        parsed = urlparse(base_url)
        self.host, self.port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        self.https = parsed.scheme == "https"
        self.connect_timeout = connect_timeout

    def request(self, method: str, target: str, body: bytes | None = None, content_type: str | None = None,
                read_timeout: float = READ_TIMEOUT_S, accept_5xx: bool = False) -> tuple[int, dict[str, str], bytes]:
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=self.connect_timeout)
        try:
            conn.connect()
            conn.sock.settimeout(read_timeout)
            headers: dict[str, str] = {}
            if body is not None:
                headers["Content-Length"] = str(len(body))
                if content_type:
                    headers["Content-Type"] = content_type
            conn.request(method, target, body=body, headers=headers)
            resp = conn.getresponse()
            payload = resp.read() if method != "HEAD" else b""
            relayed = {name: resp.getheader(name) for name in RELAYED if resp.getheader(name)}
            if method == "HEAD" and resp.getheader("Content-Length"):
                relayed["Content-Length"] = resp.getheader("Content-Length")       # relay the advertised size
            if resp.status >= 500 and not accept_5xx:
                raise LegacyUnavailable(f"legacy-core answered {resp.status}")
            return resp.status, relayed, payload
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            raise LegacyUnavailable(type(exc).__name__) from exc
        finally:
            conn.close()


def public_expected(config: dict[str, Any]) -> dict[str, Any]:
    """The part of legacy's answer the mirror must reproduce: the input settings (never live state)."""
    from .crmap import PUBLIC_KEYS
    out = {k: config[k] for k in PUBLIC_KEYS if k in config}
    if "passphrase_set" in config:
        out["passphrase_set"] = config["passphrase_set"]
    return out


def wait_for_projection(cache: SourceCache, expected: dict[str, dict[str, Any] | None], timeout_s: float) -> bool:
    """Block until the informer shows legacy's new state for every affected id (None = must be absent)."""
    if not expected:
        return True
    return cache.wait_until(lambda: all(cache.projection_matches(sid, exp) for sid, exp in expected.items()), timeout_s)
