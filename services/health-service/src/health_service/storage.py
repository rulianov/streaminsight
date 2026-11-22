"""Disk usage for the Health page in the cluster (cycle 19, design B.3): the `storage` block of `/api/health` and `/v1/health`.

* `StorageRunner` (Lease leader only, from `Runtime.periodic`): every `interval_s` (900 s on NFS) one bounded walk of the configured PVC folders with the
  vendored `diskusage.scan` (each PVC is mounted once, read-only, at its root), plus the PostgreSQL database sizes and the NATS JetStream account usage
  (no walk). The result is ONE row of `storage_report`, written with the leader epoch (a fenced leader writes nothing).
  The walk runs in a thread of this process, not in a child process as in the monolith: health-service has no receiver supervisors competing for the
  GIL, its pods run with the RuntimeDefault AppArmor profile (signalling a child is what plan 10.5 saw denied) and the walk has its own deadline.
* `StorageView` (every replica): reads that row (30 s cache) and builds the block with the vendored `diskusage.report` (filesystem totals are statvfs of
  the local mounts, so every replica answers the same)."""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

import psycopg

from . import diskusage_vendored as D
from .log import log

STORAGE_ID = "cluster"
TOP = 8


def build_spec(categories: tuple[dict[str, Any], ...] | list[dict[str, Any]]) -> dict[str, Any]:
    """Chart `storage.categories` ({key, label, mount, subdir, claim, breakdown, labels}) -> a diskusage spec. Paths shown are logical (`pvc:<claim>/<subdir>`)."""
    out = []
    for c in categories:
        mount = str(c["mount"]).rstrip("/") or "/"
        sub = str(c.get("subdir") or "").strip("/")
        claim = c.get("claim") or ""
        item: dict[str, Any] = {"key": c["key"], "label": c.get("label") or c["key"], "path": f"{mount}/{sub}" if sub else mount, "kind": "dir",
                                "breakdown": bool(c.get("breakdown")), "labels": dict(c.get("labels") or {})}
        if claim:
            item.update(fs_id=f"pvc:{claim}", fs_label=f"pvc:{claim}", display_path=f"pvc:{claim}/{sub}" if sub else f"pvc:{claim}")
        out.append(item)
    return {"categories": out}


def _top(children: list[tuple[str, int]], label: Callable[[str], str]) -> list[dict[str, Any]]:
    children = sorted(children, key=lambda kv: -kv[1])
    out = [{"name": n, "label": label(n), "bytes": int(b)} for n, b in children[:TOP]]
    if children[TOP:]:
        out.append({"name": "", "label": f"Other ({len(children) - TOP} items)", "other": True, "bytes": int(sum(b for _, b in children[TOP:]))})
    return out


def pg_sizes(store: Any) -> dict[str, Any]:
    """PostgreSQL: every database this role may connect to (CONNECT is granted to PUBLIC unless revoked), children per database; when only the own
    database is visible, children per schema of it. Needs no extra privilege."""
    dbs = [(str(n), int(b)) for n, b in store.q("SELECT datname, pg_database_size(datname) FROM pg_database "
                                                 "WHERE NOT datistemplate AND has_database_privilege(datname, 'CONNECT')")]
    if len(dbs) > 1:
        children = _top(dbs, lambda n: f"database {n}")
    else:
        schemas = store.q("SELECT n.nspname, sum(pg_total_relation_size(c.oid))::bigint FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                          "WHERE c.relkind IN ('r', 'm') AND n.nspname NOT IN ('pg_catalog', 'information_schema') AND n.nspname NOT LIKE 'pg_toast%' "
                          "GROUP BY 1")
        children = _top([(str(n), int(b or 0)) for n, b in schemas], lambda n: f"schema {n}")
    return {"key": "postgres", "label": "PostgreSQL", "path": "si-pg", "kind": "service", "bytes": sum(b for _, b in dbs), "files": None,
            "children": children}


def jetstream_usage(url: str, timeout: float = 10.0) -> dict[str, Any]:
    """NATS JetStream account info (`$JS.API.INFO`): storage bytes and the limit, children per stream. One short-lived connection."""
    import asyncio

    import nats

    async def go() -> dict[str, Any]:
        nc = await nats.connect(url, connect_timeout=3, allow_reconnect=False, max_reconnect_attempts=0, name="health-service-storage")
        try:
            jsm = nc.jsm()
            info = await jsm.account_info()
            streams = await jsm.streams_info()
            return {"storage": int(info.storage or 0), "max_storage": int(getattr(info.limits, "max_storage", -1) or -1),
                    "streams": [(s.config.name, int(s.state.bytes or 0)) for s in streams
                                if getattr(s.config.storage, "value", s.config.storage) != "memory"]}
        finally:
            await nc.close()
    data = asyncio.run(asyncio.wait_for(go(), timeout))
    row = {"key": "jetstream", "label": "NATS JetStream", "path": "JetStream file storage", "kind": "service", "bytes": data["storage"], "files": None,
           "children": _top(data["streams"], lambda n: f"stream {n}")}
    if data["max_storage"] > 0:
        row["limit_bytes"] = data["max_storage"]
    return row


class StorageRunner:
    """Leader side. `due(now, epoch)` from `Runtime.periodic`; the first scan runs `first_delay_s` after the first call (after a takeover too)."""

    def __init__(self, store: Any, spec: dict[str, Any], interval_s: float = 900.0, timeout_s: float = 120.0, max_entries: int = 2_000_000,
                 postgres: bool = True, nats_url: str = "", jetstream: bool = True, clock: Callable[[], float] = time.time, threaded: bool = True,
                 first_delay_s: float = 30.0, jetstream_fn: Callable[[str], dict[str, Any]] = jetstream_usage,
                 scan_fn: Callable[..., dict[str, Any]] = D.scan) -> None:
        self.store, self.spec, self.interval_s, self.timeout_s, self.max_entries = store, spec, float(interval_s), float(timeout_s), int(max_entries)
        self.postgres, self.nats_url, self.jetstream, self.clock, self.threaded = postgres, nats_url, jetstream, clock, threaded
        self.first_delay_s, self.jetstream_fn, self.scan_fn = first_delay_s, jetstream_fn, scan_fn
        self.next_at: float | None = None
        self.thread: threading.Thread | None = None
        self.runs = 0

    def due(self, now: float, epoch: int) -> bool:
        if self.next_at is None:
            self.next_at = now + self.first_delay_s
        if now < self.next_at or (self.thread is not None and self.thread.is_alive()):
            return False
        self.next_at = now + self.interval_s
        if self.threaded:
            self.thread = threading.Thread(target=self.run_once, args=(epoch,), name="storage-scan", daemon=True)
            self.thread.start()
        else:
            self.run_once(epoch)
        return True

    def run_once(self, epoch: int) -> dict[str, Any] | None:
        started = self.clock()
        errors: list[str] = []
        scan = None
        try:
            scan = self.scan_fn(self.spec, self.timeout_s, self.max_entries)
        except Exception as exc:                                       # noqa: BLE001
            errors.append(f"disk walk failed: {type(exc).__name__}: {str(exc)[:200]}")
        extra: list[dict[str, Any]] = []
        if self.postgres:
            try:
                extra.append(pg_sizes(self.store))
            except psycopg.Error as exc:
                errors.append(f"PostgreSQL sizes unavailable: {str(exc).strip()[:160]}")
        if self.jetstream and self.nats_url:
            try:
                extra.append(self.jetstream_fn(self.nats_url))
            except Exception as exc:                                   # noqa: BLE001
                errors.append(f"JetStream usage unavailable: {type(exc).__name__}")
        body = {"scan": scan, "extra": extra, "errors": errors, "at": started, "interval_s": self.interval_s, "next_at": self.next_at}
        try:
            self.store.storage_put(epoch, STORAGE_ID, body)
        except Exception as exc:                                       # noqa: BLE001  (fenced or database down: the next leader / interval tries again)
            log("storage.store_failed", level="error", error=f"{type(exc).__name__}: {str(exc)[:200]}")
            return None
        self.runs += 1
        log("storage.scanned", seconds=round(self.clock() - started, 2), entries=(scan or {}).get("entries"), complete=(scan or {}).get("complete"),
            errors=len(errors))
        return body


def partitions() -> list[dict[str, Any]]:
    try:
        import psutil
        return [{"mount": p.mountpoint, "fstype": p.fstype} for p in psutil.disk_partitions(all=True) if p.mountpoint.startswith("/mnt/")]
    except Exception:                                                  # noqa: BLE001
        return []


class StorageView:
    """Every replica: the `storage` block from the stored report, cached `ttl_s`. PostgreSQL down: the last block (None before the first one)."""

    def __init__(self, store: Any, spec: dict[str, Any], interval_s: float, clock: Callable[[], float] = time.time, ttl_s: float = 30.0,
                 parts: Callable[[], list[dict[str, Any]]] = partitions) -> None:
        self.store, self.spec, self.interval_s, self.clock, self.ttl_s, self.parts = store, spec, interval_s, clock, ttl_s, parts
        self.cached: dict[str, Any] | None = None
        self.at = float("-inf")
        self.lock = threading.Lock()

    def block(self) -> dict[str, Any] | None:
        now = self.clock()
        with self.lock:
            if now - self.at < self.ttl_s:
                return self.cached
        try:
            row = self.store.storage_get(STORAGE_ID)
        except psycopg.Error:
            return self.cached
        body = (row or {}).get("body")
        if not body:
            state, error, scan, extra, next_at = "pending", "", None, [], None
        else:
            errors = list(body.get("errors") or [])
            state, error = ("error" if errors else "ok"), "; ".join(errors)
            scan, extra, next_at = body.get("scan"), body.get("extra") or [], body.get("next_at")
        try:
            block = D.report(scan, self.spec, state, error, self.interval_s, next_at, self.parts(), extra)
        except OSError as exc:
            block = D.report(None, {"categories": []}, "error", f"filesystem totals unavailable: {exc}", self.interval_s, next_at, [], extra)
        with self.lock:
            self.cached, self.at = block, now
        return block
