"""Reverse proxy for sources still run by legacy-core, history requests and the method-split fallback (design 5.1).

The upstream's answer is relayed verbatim: status, headers (minus hop-by-hop ones) and body. The body is streamed in chunks when the
upstream announces a length; HEAD relays the advertised Content-Length without a body.
"""
from __future__ import annotations

import http.client
import socket
from typing import Any, Callable
from urllib.parse import urlparse

HOP_BY_HOP = {"connection", "keep-alive", "proxy-authenticate", "proxy-authorization", "te", "trailers", "transfer-encoding", "upgrade",
              "date", "server"}
FORWARDED_REQUEST_HEADERS = ("Content-Type", "Accept", "Range", "If-None-Match", "If-Modified-Since")
# History answers are large JSON: the upstream compresses them when the browser accepts it (Content-Encoding is relayed as is).
HISTORY_REQUEST_HEADERS = FORWARDED_REQUEST_HEADERS + ("Accept-Encoding",)
CHUNK = 64 * 1024


class UpstreamUnavailable(Exception):
    """Connect/read failure or timeout. Not an OSError (the handlers map OSError to 400)."""


class Upstream:
    def __init__(self, base_url: str, label: str, connect_timeout: float = 2.0) -> None:
        parsed = urlparse(base_url)
        self.host, self.port = parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80)
        self.https = parsed.scheme == "https"
        self.label = label
        self.connect_timeout = connect_timeout

    def open(self, method: str, target: str, body: bytes | None, headers: dict[str, str], timeout: float
             ) -> tuple[http.client.HTTPConnection, http.client.HTTPResponse]:
        cls = http.client.HTTPSConnection if self.https else http.client.HTTPConnection
        conn = cls(self.host, self.port, timeout=self.connect_timeout)
        try:
            conn.connect()
            conn.sock.settimeout(timeout)
            hdrs = dict(headers)
            if body is not None:
                hdrs["Content-Length"] = str(len(body))
            conn.request(method, target, body=body, headers=hdrs)
            return conn, conn.getresponse()
        except (OSError, http.client.HTTPException, socket.timeout) as exc:
            conn.close()
            raise UpstreamUnavailable(type(exc).__name__) from exc


def request_headers(handler_headers: Any, allowed: tuple[str, ...] = FORWARDED_REQUEST_HEADERS) -> dict[str, str]:
    return {name: handler_headers[name] for name in allowed if handler_headers.get(name)}


def relay(handler: Any, upstream: Upstream, target: str, body: bytes | None, timeout: float, extra: dict[str, str] | None = None,
          write_header: Callable[[str, str], None] | None = None, allowed: tuple[str, ...] = FORWARDED_REQUEST_HEADERS) -> int:
    """Send `target` to the upstream and write its answer to `handler`. Returns the status. Raises UpstreamUnavailable before
    anything was written (the caller turns that into a 502); a failure while streaming the body just ends the connection."""
    conn, resp = upstream.open(handler.command, target, body, request_headers(handler.headers, allowed), timeout)
    try:
        status = resp.status
        length = resp.getheader("Content-Length")
        payload = b""
        if handler.command != "HEAD" and length is None:
            try:
                payload = resp.read()
            except (OSError, http.client.HTTPException, socket.timeout) as exc:
                raise UpstreamUnavailable(type(exc).__name__) from exc
            length = str(len(payload))
        handler.send_response(status)
        for name, value in resp.getheaders():
            if name.lower() in HOP_BY_HOP or name.lower() == "content-length":
                continue
            handler.send_header(name, value)
        if length is not None:
            handler.send_header("Content-Length", length)
        for name, value in (extra or {}).items():
            handler.send_header(name, value)
        handler.end_headers()
        if handler.command == "HEAD":
            return status
        if payload:
            handler.wfile.write(payload)
            return status
        remaining = int(length or 0)
        while remaining > 0:
            chunk = resp.read(min(CHUNK, remaining))
            if not chunk:
                handler.close_connection = True
                break
            handler.wfile.write(chunk)
            remaining -= len(chunk)
        return status
    finally:
        conn.close()
