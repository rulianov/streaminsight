"""Frame affinity: forward `GET|HEAD /api/media/frame|index` one hop to the replica that owns (resolved path, stream).

Why: the frame cache is per pod (emptyDir) and the decode lock / slots / IndexCache are per process, while the gateway
has no stable session persistence. Rendezvous hashing over the ready peers (headless Service A records) gives every
client the same owner for a file stream, so hit rates and locking behave like the single legacy process.
Never wrong, only cold: cache folders are keyed by file size, mtime and decoder revision.
"""
from __future__ import annotations

import collections
import hashlib
import json
import socket
import threading
from typing import Any, Callable

from .log import log

HOP_HEADER = "X-SI-Hop"
RELAY_HEADERS = ("Content-Type", "Content-Length", "Cache-Control", "X-Frame-Info", "X-Served-By", "X-SI-Pod")
CHUNK = 1 << 20
SMALL_BODY = 4 << 20       # frames and indexes: read whole and sent with the head in one write


def owner_of(peers: list[str], path: str, stream: int | str) -> str:
    """Rendezvous (highest random weight) hashing: stable for a fixed peer set, ~1/N remap when a peer comes or goes."""
    return max(peers, key=lambda ip: hashlib.sha1(f"{ip}|{path}|{stream}".encode()).digest())


def resolve_peers(dns_name: str) -> list[str]:
    infos = socket.getaddrinfo(dns_name, None, socket.AF_INET, socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


class Counters:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.values = {"frame_local_hit": 0, "frame_local_miss": 0, "forwarded": 0, "affinity_fallback": 0, "relay_cache_hit": 0}

    def add(self, name: str, n: int = 1) -> None:
        with self.lock:
            self.values[name] += n

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return dict(self.values)


class RelayCache:
    """Byte-bounded LRU of frames this replica relayed from their owner, so a repeated frame is answered here without the hop.

    Entries are keyed by the exact request target plus the identity (size, mtime_ns) of the media file, the same identity
    that keys the owner's on-disk frame cache, so a replaced file never serves an old frame. Memory only: nothing is written
    to this replica's frame cache, the owner stays the only place frames are decoded and stored. An entry is stored with
    `cached: true` in X-Frame-Info, which is what the owner would answer for the same request a moment later."""

    def __init__(self, max_bytes: int) -> None:
        self.max_bytes, self.bytes = max_bytes, 0
        self._items: collections.OrderedDict[tuple[str, int, int], tuple[list[tuple[str, str]], bytes]] = collections.OrderedDict()
        self._lock = threading.Lock()

    def get(self, target: str, sig: tuple[int, int]) -> tuple[list[tuple[str, str]], bytes] | None:
        if not self.max_bytes:
            return None
        with self._lock:
            item = self._items.get((target, *sig))
            if item is not None:
                self._items.move_to_end((target, *sig))
            return item

    def put(self, target: str, sig: tuple[int, int], headers: list[tuple[str, str]], body: bytes) -> None:
        if not self.max_bytes or len(body) > self.max_bytes // 4:
            return
        replay = []
        for name, value in headers:
            if name.lower() == "x-frame-info":
                try:
                    value = json.dumps({**json.loads(value), "cached": True})
                except (ValueError, TypeError):
                    return
            replay.append((name, value))
        replay.append(("X-SI-Relay", "cache"))
        key = (target, *sig)
        with self._lock:
            old = self._items.pop(key, None)
            if old:
                self.bytes -= len(old[1])
            self._items[key] = (replay, body)
            self.bytes += len(body)
            while self.bytes > self.max_bytes and self._items:
                _, (_h, dropped) = self._items.popitem(last=False)
                self.bytes -= len(dropped)


class RelayConn:
    """One keep-alive connection to a peer, spoken raw: the request is a prebuilt byte string and the response head is
    parsed with readline() (http.client's email-based header parser costs more than the rest of the hop)."""

    def __init__(self, sock: socket.socket) -> None:
        self.sock = sock
        self.rfile = sock.makefile("rb", 65536)

    def close(self) -> None:
        for closer in (self.rfile.close, self.sock.close):
            try:
                closer()
            except OSError:
                pass


class Forward:
    """Result of a hop: status, relayed headers, and the body (`body` when it was read whole, else call `stream`)."""

    def __init__(self, status: int, headers: list[tuple[str, str]], conn: RelayConn, length: int | None,
                 keep: bool, release: Callable[[bool], None]) -> None:
        self.status, self.headers, self._conn, self._length, self._keep, self._release = status, headers, conn, length, keep, release
        self.body: bytes | None = None

    def read_small(self, limit: int = SMALL_BODY) -> bool:
        """Read the whole body when it is known and at most `limit` bytes (the caller can then send head+body in one write)."""
        if self._length is None or self._length > limit:
            return False
        ok = False
        try:
            self.body = self._conn.rfile.read(self._length) if self._length else b""
            ok = len(self.body) == self._length
        finally:
            self._release(ok and self._keep)
            self._release = lambda _ok: None
        if not ok:
            raise OSError("peer closed before the end of the body")
        return True

    def stream(self, write: Callable[[bytes], Any]) -> None:
        ok = False
        try:
            left = self._length
            while left is None or left > 0:
                chunk = self._conn.rfile.read(CHUNK if left is None else min(CHUNK, left))
                if not chunk:
                    break
                write(chunk)
                if left is not None:
                    left -= len(chunk)
            ok = left in (0, None)
            if left:
                raise OSError("peer closed before the end of the body")
        finally:
            self._release(ok and self._keep)


class Affinity:
    def __init__(self, enabled: bool, pod_ip: str, dns_name: str, port: int, refresh_s: float, connect_s: float,
                 read_s: float, resolver: Callable[[str], list[str]] = resolve_peers) -> None:
        self.enabled, self.pod_ip, self.dns_name, self.port = enabled, pod_ip, dns_name, port
        self.refresh_s, self.connect_s, self.read_s, self.resolver = refresh_s, connect_s, read_s, resolver
        self.counters = Counters()
        self.relay = RelayCache(0)                   # api.build() sizes it from MI_RELAY_CACHE_BYTES
        self._peers: list[str] = []
        self._idle: dict[str, list[RelayConn]] = {}
        self._lock = threading.Lock()
        self.halt = threading.Event()

    # ---- peers
    @property
    def peers(self) -> list[str]:
        return list(self._peers)

    def refresh(self) -> None:
        try:
            peers = self.resolver(self.dns_name)
        except OSError as exc:                       # NXDOMAIN while no pod is ready, DNS hiccup: keep the last set
            if self._peers:
                log("peers.error", level="warning", error=str(exc)[:200])
            return
        if peers != self._peers:
            log("peers.changed", peers=peers, previous=self._peers)
            with self._lock:
                for ip in [ip for ip in self._idle if ip not in peers]:
                    for conn in self._idle.pop(ip):
                        conn.close()
            self._peers = peers

    def start(self) -> None:
        if not self.enabled:
            return
        self.refresh()

        def loop() -> None:
            while not self.halt.wait(self.refresh_s):
                self.refresh()
        threading.Thread(target=loop, name="peers", daemon=True).start()

    # ---- routing
    def owner(self, path: str, stream: int | str) -> str | None:
        """IP of the owner, or None when this request must be served locally (off, fewer than 2 peers, we own it)."""
        peers = self._peers
        if not self.enabled or len(peers) < 2:
            return None
        owner = owner_of(peers, path, stream)
        return None if owner == self.pod_ip else owner

    # ---- one hop
    def _take(self, ip: str) -> tuple[RelayConn | None, bool]:
        with self._lock:
            idle = self._idle.get(ip)
            if idle:
                return idle.pop(), True
        return None, False

    def _give(self, ip: str, conn: RelayConn, reusable: bool) -> None:
        if not reusable or ip not in self._peers:
            conn.close()
            return
        with self._lock:
            self._idle.setdefault(ip, []).append(conn)

    def _connect(self, ip: str) -> RelayConn:
        host, _, port = ip.partition(":")          # "ip" in the cluster; "ip:port" lets tests run replicas on one host
        sock = socket.create_connection((host, int(port) if port else self.port), timeout=self.connect_s)
        sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        sock.settimeout(self.read_s)
        return RelayConn(sock)

    @staticmethod
    def _head(conn: RelayConn) -> tuple[int, dict[str, str], bool]:
        """Status line and headers of the response. Raises on anything we do not relay raw (chunked, 1xx, garbage)."""
        line = conn.rfile.readline(8192)
        parts = line.split(None, 2)
        if len(parts) < 2 or not parts[0].startswith(b"HTTP/1.") or not parts[1].isdigit():
            raise OSError("bad status line from peer")
        status, http11 = int(parts[1]), parts[0] == b"HTTP/1.1"
        headers: dict[str, str] = {}
        for _ in range(100):
            line = conn.rfile.readline(65537)
            if line in (b"\r\n", b"\n"):
                break
            if not line or not line.endswith(b"\n"):
                raise OSError("bad header from peer")
            name, sep, value = line.decode("latin-1").partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        else:
            raise OSError("too many headers from peer")
        if status < 200 or "transfer-encoding" in headers:
            raise OSError("unsupported response framing")
        keep = http11 and headers.get("connection", "").lower() != "close"
        return status, headers, keep

    def forward(self, ip: str, method: str, target: str) -> Forward | None:
        """Send the request to the owner. None = could not even get a status line (caller serves locally)."""
        host = ip.partition(":")[0]
        request = f"{method} {target} HTTP/1.1\r\nHost: {host}\r\n{HOP_HEADER}: 1\r\nAccept-Encoding: identity\r\n\r\n".encode("latin-1")
        for attempt in (0, 1):
            conn, reused = self._take(ip)
            try:
                if conn is None:
                    conn = self._connect(ip)
                conn.sock.sendall(request)
                status, headers, keep = self._head(conn)
            except (OSError, ValueError, UnicodeError):
                if conn is not None:
                    conn.close()
                if reused and attempt == 0:           # stale keep-alive connection: retry once on a fresh one
                    continue
                return None
            relayed = [(h, headers[h.lower()]) for h in RELAY_HEADERS if h.lower() in headers]
            length = int(headers["content-length"]) if headers.get("content-length", "").isdigit() else None
            if method == "HEAD" or status in (204, 304):
                length = 0
            elif length is None:
                keep = False                           # body delimited by close
            return Forward(status, relayed, conn, length, keep, lambda ok, c=conn: self._give(ip, c, ok))
        return None


def log_counters(aff: Affinity, stop: threading.Event, interval: float = 60.0) -> None:
    while not stop.wait(interval):
        log("affinity.counters", peers=len(aff.peers), **aff.counters.snapshot())
