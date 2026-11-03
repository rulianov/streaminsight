"""Frame affinity: forward `GET|HEAD /api/media/frame|index` one hop to the replica that owns (resolved path, stream).

Why: the frame cache is per pod (emptyDir) and the decode lock / slots / IndexCache are per process, while the gateway
has no stable session persistence. Rendezvous hashing over the ready peers (headless Service A records) gives every
client the same owner for a file stream, so hit rates and locking behave like the single legacy process.
Never wrong, only cold: cache folders are keyed by file size, mtime and decoder revision.
"""
from __future__ import annotations

import hashlib
import http.client
import socket
import threading
from typing import Any, Callable

from .log import log

HOP_HEADER = "X-SI-Hop"
RELAY_HEADERS = ("Content-Type", "Content-Length", "Cache-Control", "X-Frame-Info", "X-Served-By", "X-SI-Pod")
CHUNK = 1 << 20


def owner_of(peers: list[str], path: str, stream: int | str) -> str:
    """Rendezvous (highest random weight) hashing: stable for a fixed peer set, ~1/N remap when a peer comes or goes."""
    return max(peers, key=lambda ip: hashlib.sha1(f"{ip}|{path}|{stream}".encode()).digest())


def resolve_peers(dns_name: str) -> list[str]:
    infos = socket.getaddrinfo(dns_name, None, socket.AF_INET, socket.SOCK_STREAM)
    return sorted({info[4][0] for info in infos})


class Counters:
    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.values = {"frame_local_hit": 0, "frame_local_miss": 0, "forwarded": 0, "affinity_fallback": 0}

    def add(self, name: str, n: int = 1) -> None:
        with self.lock:
            self.values[name] += n

    def snapshot(self) -> dict[str, int]:
        with self.lock:
            return dict(self.values)


class Forward:
    """Result of a hop: status, headers and an open response to stream from."""

    def __init__(self, status: int, headers: list[tuple[str, str]], response: http.client.HTTPResponse,
                 release: Callable[[bool], None]) -> None:
        self.status, self.headers, self.response, self._release = status, headers, response, release

    def stream(self, write: Callable[[bytes], Any]) -> None:
        ok = False
        try:
            while True:
                chunk = self.response.read(CHUNK)
                if not chunk:
                    break
                write(chunk)
            ok = True
        finally:
            self._release(ok and not self.response.will_close)


class Affinity:
    def __init__(self, enabled: bool, pod_ip: str, dns_name: str, port: int, refresh_s: float, connect_s: float,
                 read_s: float, resolver: Callable[[str], list[str]] = resolve_peers) -> None:
        self.enabled, self.pod_ip, self.dns_name, self.port = enabled, pod_ip, dns_name, port
        self.refresh_s, self.connect_s, self.read_s, self.resolver = refresh_s, connect_s, read_s, resolver
        self.counters = Counters()
        self._peers: list[str] = []
        self._idle: dict[str, list[http.client.HTTPConnection]] = {}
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
    def _take(self, ip: str) -> tuple[http.client.HTTPConnection | None, bool]:
        with self._lock:
            idle = self._idle.get(ip)
            if idle:
                return idle.pop(), True
        return None, False

    def _give(self, ip: str, conn: http.client.HTTPConnection, reusable: bool) -> None:
        if not reusable or ip not in self._peers:
            conn.close()
            return
        with self._lock:
            self._idle.setdefault(ip, []).append(conn)

    def _connect(self, ip: str) -> http.client.HTTPConnection:
        host, _, port = ip.partition(":")          # "ip" in the cluster; "ip:port" lets tests run replicas on one host
        conn = http.client.HTTPConnection(host, int(port) if port else self.port, timeout=self.connect_s)
        conn.connect()
        conn.sock.settimeout(self.read_s)
        return conn

    def forward(self, ip: str, method: str, target: str) -> Forward | None:
        """Send the request to the owner. None = could not even get a status line (caller serves locally)."""
        headers = {HOP_HEADER: "1", "Accept-Encoding": "identity"}
        for attempt in (0, 1):
            conn, reused = self._take(ip)
            try:
                if conn is None:
                    conn = self._connect(ip)
                conn.request(method, target, headers=headers)
                resp = conn.getresponse()
            except (OSError, http.client.HTTPException):
                if conn is not None:
                    conn.close()
                if reused and attempt == 0:           # stale keep-alive connection: retry once on a fresh one
                    continue
                return None
            relayed = [(h, resp.getheader(h)) for h in RELAY_HEADERS if resp.getheader(h) is not None]
            return Forward(resp.status, relayed, resp, lambda ok, c=conn: self._give(ip, c, ok))
        return None


def log_counters(aff: Affinity, stop: threading.Event, interval: float = 60.0) -> None:
    while not stop.wait(interval):
        log("affinity.counters", peers=len(aff.peers), **aff.counters.snapshot())
