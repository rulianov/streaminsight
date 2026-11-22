"""The monolith's file-source logic (streamscope.ingest.IngestManager, unmodified from the baseline) on PostgreSQL + the
`si-ingest-sources` Secret, plus the catalog adapter that stands in for the monolith's SQLite store."""
from __future__ import annotations

import hashlib
import json
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

from streamscope.ingest import SECRET_FIELDS, IngestManager

from .config import Config
from .kube import SecretMap
from .log import log
from .store import Store


class CatalogStore:
    """What IngestManager / InboxWatcher / Checksums need from a store, served by media-catalog over HTTP:
    PUT /v1/files/meta (metadata incl. the cycle 20 fields, media-catalog >= 1.2.0), GET /v1/files/meta."""

    def __init__(self, url: str, timeout: float = 15.0) -> None:
        self.url, self.timeout = url.rstrip("/"), timeout

    def _call(self, method: str, path: str, body: Any = None) -> Any:
        if not self.url:
            raise OSError("MI_CATALOG_URL is not set")
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": "application/json"})
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:
                return json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            raise OSError(f"media-catalog {method} {path}: {exc.code} {exc.read()[:200]!r}") from None

    def update_media_meta(self, path: str, fields: dict[str, Any]) -> dict[str, Any]:
        return self._call("PUT", "/v1/files/meta", {"path": path, **fields})

    def media_meta(self, path: str) -> dict[str, Any] | None:
        return self._call("GET", "/v1/files/meta?" + urllib.parse.urlencode({"path": path}))

    def delete_capture_meta(self, path: str) -> None:
        log("inbox.meta_moved", path=path)   # the catalog keeps the old row; harmless (orphan rows, design 2.2)

    def event(self, severity: str, source: str, code: str, message: str, timestamp: float | None = None) -> None:
        log("event", severity=severity, source=source, code=code, message=message)


def secret_fingerprint(source: dict[str, Any]) -> str:
    """Which secrets a source has (never the values): stored next to the row so a missing Secret key is visible."""
    return ",".join(f for f in SECRET_FIELDS if source.get(f))


class PgIngestManager(IngestManager):
    """IngestManager whose persistence hooks use PostgreSQL and the Secret. Every API call starts with refresh() so two
    replicas see the same sources and transfers; claims go through the database (SKIP LOCKED + lease)."""

    def __init__(self, cfg: Config, store: Store, secrets: SecretMap, targets: dict[str, Any], catalog: Any,
                 checksums: Any = None, start_threads: bool = True) -> None:
        self.cfg, self.db, self.secret_map = cfg, store, secrets
        self.secret_lock = threading.Lock()
        super().__init__(cfg.settings(), catalog, targets, Path(cfg.staging), Path(cfg.cache_dir),
                         Path(cfg.cache_dir), checksums, start_threads=False)
        if start_threads and self.enabled:
            self.start()
            threading.Thread(target=self._heartbeat_loop, name="ingest-lease", daemon=True).start()

    # ---- persistence hooks
    def _load_sources(self) -> dict[str, dict[str, Any]]:
        sources = self.db.load_sources()
        secrets = self.secret_map.read()
        for sid, source in sources.items():
            source.pop("_secret_fp", None)
            for field in SECRET_FIELDS:
                value = secrets.get(f"{sid}.{field}")
                if value:
                    source[field] = value
        return sources

    def _save_sources(self) -> None:
        changes: dict[str, str | None] = {}
        stored = self.secret_map.read()
        rows = {}
        for sid, source in self.sources.items():
            rows[sid] = {k: v for k, v in source.items() if k not in SECRET_FIELDS}
            rows[sid]["_secret_fp"] = secret_fingerprint(source)
            for field in SECRET_FIELDS:
                key = f"{sid}.{field}"
                value = source.get(field) or None
                if stored.get(key) != value:
                    changes[key] = value
        for key in stored:
            if key.split(".", 1)[0] not in self.sources:
                changes[key] = None
        with self.secret_lock:
            if changes:
                self.secret_map.update(changes)
            self.db.save_sources(rows)

    def _load_transfers(self) -> dict[str, dict[str, Any]]:
        return self.db.load_transfers()

    def _save_transfer(self, transfer: dict[str, Any]) -> None:
        self.db.save_transfer(transfer)

    def _delete_transfer(self, transfer_id: str) -> None:
        self.db.delete_transfer(transfer_id)

    # ---- multi-replica
    def refresh(self) -> None:
        with self.lock:
            self.sources = self._load_sources()
            fresh = self._load_transfers()
            for tid, transfer in self.transfers.items():   # keep live progress of this pod's copies
                if transfer.get("status") == "running" and tid in fresh and fresh[tid]["status"] == "running":
                    fresh[tid] = transfer
            self.transfers = fresh
        self._publish_roots()

    def claim(self) -> dict[str, Any] | None:
        eligible = [s["id"] for s in self.sources.values() if s["enabled"]
                    and self.running.get(s["id"], 0) < s.get("max_parallel", 1)]
        if not eligible:
            return None
        doc = self.db.claim(self.cfg.worker_id, self.cfg.lease_s, eligible, self.clock())
        if doc is None:
            return None
        self.transfers[doc["id"]] = doc
        self.running[doc["source_id"]] = self.running.get(doc["source_id"], 0) + 1
        self._set(doc, status="running", started=doc.get("started") or self.clock(), error="")
        return doc

    def _worker(self) -> None:
        while not self.stopping.is_set():
            try:
                with self.lock:
                    self.sources = self._load_sources()
            except Exception as exc:   # database or Secret briefly unavailable
                log("ingest.refresh_failed", level="warning", error=type(exc).__name__)
                self.stopping.wait(5.0)
                continue
            super_claim = None
            with self.lock:
                super_claim = self.claim()
            if super_claim is None:
                self.stopping.wait(5.0)
                continue
            try:
                self.run(super_claim)
            finally:
                with self.lock:
                    sid = super_claim["source_id"]
                    self.running[sid] = max(0, self.running.get(sid, 1) - 1)
                    self.cancel.pop(super_claim["id"], None)

    def _heartbeat_loop(self) -> None:
        while not self.stopping.wait(self.cfg.lease_s / 3):
            try:
                mine = [t["id"] for t in list(self.transfers.values()) if t["status"] == "running"
                        and t["id"] not in self.cancel]
                for tid, status in self.db.heartbeat(self.cfg.worker_id, mine, self.cfg.lease_s).items():
                    if status in ("paused", "cancelled"):   # changed through another replica's API
                        self.cancel[tid] = "pause" if status == "paused" else "cancel"
                reaped = self.db.reap(time.time())
                if reaped:
                    log("ingest.reaped", count=len(reaped))
            except Exception as exc:
                log("ingest.heartbeat_failed", level="warning", error=type(exc).__name__)


# ---------------------------------------------------------------------------------------------- password hashes
def _md4(data: bytes) -> bytes:
    """MD4 (RFC 1320). OpenSSL 3 hides it in the legacy provider, and Samba's NT hash needs it."""
    def f(x, y, z): return (x & y) | (~x & z)
    def g(x, y, z): return (x & y) | (x & z) | (y & z)
    def h(x, y, z): return x ^ y ^ z
    def rot(v, s): return ((v << s) | (v >> (32 - s))) & 0xFFFFFFFF
    msg = bytearray(data)
    length = (8 * len(data)) & 0xFFFFFFFFFFFFFFFF
    msg.append(0x80)
    while len(msg) % 64 != 56:
        msg.append(0)
    msg += length.to_bytes(8, "little")
    a, b, c, d = 0x67452301, 0xEFCDAB89, 0x98BADCFE, 0x10325476
    for offset in range(0, len(msg), 64):
        x = [int.from_bytes(msg[offset + 4 * i: offset + 4 * i + 4], "little") for i in range(16)]
        aa, bb, cc, dd = a, b, c, d
        for i, s in zip(range(16), (3, 7, 11, 19) * 4):
            k = i
            if i % 4 == 0: a = rot((a + f(b, c, d) + x[k]) & 0xFFFFFFFF, s)
            elif i % 4 == 1: d = rot((d + f(a, b, c) + x[k]) & 0xFFFFFFFF, s)
            elif i % 4 == 2: c = rot((c + f(d, a, b) + x[k]) & 0xFFFFFFFF, s)
            else: b = rot((b + f(c, d, a) + x[k]) & 0xFFFFFFFF, s)
        for i, (k, s) in enumerate(zip((0, 4, 8, 12, 1, 5, 9, 13, 2, 6, 10, 14, 3, 7, 11, 15), (3, 5, 9, 13) * 4)):
            if i % 4 == 0: a = rot((a + g(b, c, d) + x[k] + 0x5A827999) & 0xFFFFFFFF, s)
            elif i % 4 == 1: d = rot((d + g(a, b, c) + x[k] + 0x5A827999) & 0xFFFFFFFF, s)
            elif i % 4 == 2: c = rot((c + g(d, a, b) + x[k] + 0x5A827999) & 0xFFFFFFFF, s)
            else: b = rot((b + g(c, d, a) + x[k] + 0x5A827999) & 0xFFFFFFFF, s)
        for i, (k, s) in enumerate(zip((0, 8, 4, 12, 2, 10, 6, 14, 1, 9, 5, 13, 3, 11, 7, 15), (3, 9, 11, 15) * 4)):
            if i % 4 == 0: a = rot((a + h(b, c, d) + x[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            elif i % 4 == 1: d = rot((d + h(a, b, c) + x[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            elif i % 4 == 2: c = rot((c + h(d, a, b) + x[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
            else: b = rot((b + h(c, d, a) + x[k] + 0x6ED9EBA1) & 0xFFFFFFFF, s)
        a, b, c, d = (a + aa) & 0xFFFFFFFF, (b + bb) & 0xFFFFFFFF, (c + cc) & 0xFFFFFFFF, (d + dd) & 0xFFFFFFFF
    return b"".join(v.to_bytes(4, "little") for v in (a, b, c, d))


def nt_hash(password: str) -> str:
    return _md4(password.encode("utf-16-le")).hex().upper()


def sha512_crypt(password: str, salt: str | None = None, rounds: int = 5000) -> str:
    """glibc SHA-512 crypt ($6$), for /etc/shadow in the SFTP pod (Python 3.13 removed the crypt module)."""
    import secrets as pysecrets
    alphabet = "./0123456789ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz"
    salt = (salt or "".join(pysecrets.choice(alphabet) for _ in range(16)))[:16]
    pw, s = password.encode(), salt.encode()
    b = hashlib.sha512(pw + s + pw).digest()
    a = hashlib.sha512(pw + s)
    for i in range(len(pw) // 64):
        a.update(b)
    a.update(b[: len(pw) % 64])
    n = len(pw)
    while n:
        a.update(b if n & 1 else pw)
        n >>= 1
    a = a.digest()
    dp = hashlib.sha512(pw * len(pw)).digest()
    p = (dp * (len(pw) // 64 + 1))[: len(pw)]
    ds = hashlib.sha512(s * (16 + a[0])).digest()
    sb = (ds * (len(s) // 64 + 1))[: len(s)]
    c = a
    for i in range(rounds):
        h = hashlib.sha512()
        h.update(p if i & 1 else c)
        if i % 3:
            h.update(sb)
        if i % 7:
            h.update(p)
        h.update(c if i & 1 else p)
        c = h.digest()
    order = [(0, 21, 42), (22, 43, 1), (44, 2, 23), (3, 24, 45), (25, 46, 4), (47, 5, 26), (6, 27, 48), (28, 49, 7),
             (50, 8, 29), (9, 30, 51), (31, 52, 10), (53, 11, 32), (12, 33, 54), (34, 55, 13), (56, 14, 35),
             (15, 36, 57), (37, 58, 16), (59, 17, 38), (18, 39, 60), (40, 61, 19), (62, 20, 41)]
    out = []
    for x, y, z in order:
        v = (c[x] << 16) | (c[y] << 8) | c[z]
        for _ in range(4):
            out.append(alphabet[v & 63])
            v >>= 6
    v = c[63]
    for _ in range(2):
        out.append(alphabet[v & 63])
        v >>= 6
    prefix = "$6$" if rounds == 5000 else f"$6$rounds={rounds}$"
    return f"{prefix}{salt}${''.join(out)}"
