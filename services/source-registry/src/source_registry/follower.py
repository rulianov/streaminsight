"""Follower (design 4.2): mirrors legacy-core's `config.json` input list into LiveSource CRs and passphrase Secrets.

legacy-core stays authoritative; this process only reads the file (PVC mounted read-only) and server-side-applies the projection.
Passphrases are read here and nowhere else (public_config strips them from every API answer). They are never logged, never put
in a CR, and never exported: the only remembered trace is a per-process HMAC (random key), used to skip rewriting an unchanged Secret.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Any, Callable

from .config import Config
from .crmap import (A_ENGINE, assign_positions, cr_body, cr_name, engine_of, full_item, secret_body, source_key,
                    storable_problem, to_spec, values_equal)
from .informer import SourceCache
from .k8s import Conflict, Kube, KubeError, lease_body
from .log import log
from .metrics import Metrics

ALLOW_DELETE = "streaminsight.io/allow-delete-count"
ANN_HEARTBEAT = "streaminsight.io/heartbeat-unix"
ANN_LAST_SYNC = "streaminsight.io/last-sync-unix"
ANN_SOURCES = "streaminsight.io/sources"
ANN_SECRETS = "streaminsight.io/secrets"
ANN_ERRORS = "streaminsight.io/errors"
ANN_BLOCKED = "streaminsight.io/blocked-deletes"
MAX_ERRORS_IN_LEASE = 50


@dataclass
class PassResult:
    skipped: bool = False
    ok: bool = True
    created: int = 0
    patched: int = 0
    deleted: int = 0
    secrets_written: int = 0
    unmappable: int = 0
    blocked_deletes: int = 0
    parse_failed: bool = False
    errors: dict[str, str] = field(default_factory=dict)


class Follower:
    def __init__(self, kube: Kube, cache: SourceCache, cfg: Config, metrics: Metrics | None = None,
                 clock: Callable[[], float] = time.time) -> None:
        self.kube, self.cache, self.cfg = kube, cache, cfg
        self.metrics = metrics or Metrics()
        self.clock = clock
        self._key = os.urandom(16)
        self._pp: dict[str, str] = {}                  # source id -> HMAC of the passphrase last written
        self._sig: tuple[int, int, int] | None = None
        self._last_ok = False
        self._last_full = 0.0
        self._allow_seen: str | None = None
        self._consume_allow = False
        self.errors: dict[str, str] = {}
        self.blocked_deletes = 0
        self.sources = 0
        self.secrets = 0
        self.last_sync = 0.0
        self.last_loop_ok = 0.0
        self._stop = threading.Event()
        self._lease_rv: str | None = None

    # ------------------------------------------------------------------ helpers
    def _digest(self, passphrase: str) -> str:
        return hmac.new(self._key, passphrase.encode(), hashlib.sha256).hexdigest()

    def _read(self) -> dict[str, Any] | None:
        path = self.cfg.config_path
        for attempt in (0, 1):
            try:
                with open(path, "rb") as handle:
                    data = json.loads(handle.read())
                return data if isinstance(data, dict) else None
            except json.JSONDecodeError:
                if attempt == 0:
                    time.sleep(0.1)                     # a reader can race a non-atomic writer once
        return None

    def _allow_count(self) -> int | None:
        try:
            lease = self.kube.get_lease(self.cfg.namespace, self.cfg.follower_lease)
        except KubeError:
            return None
        raw = ((lease or {}).get("metadata", {}).get("annotations") or {}).get(ALLOW_DELETE)
        self._allow_seen = raw
        try:
            return int(raw) if raw is not None else None
        except ValueError:
            return None

    # ------------------------------------------------------------------ one pass
    def run_pass(self, force: bool = False) -> PassResult:
        now = self.clock()
        try:
            st = os.stat(self.cfg.config_path)
        except OSError as exc:
            self._last_ok = False
            log("follower.stat_failed", level="warning", error=type(exc).__name__)
            return PassResult(ok=False, errors={"*": "config file unreadable"})
        sig = (st.st_ino, st.st_mtime_ns, st.st_size)
        full_due = now - self._last_full >= self.cfg.resync_s
        if not force and sig == self._sig and self._last_ok and not full_due:
            return PassResult(skipped=True)
        settings = self._read()
        if settings is None or not isinstance(settings.get("streams", []), list):
            self._last_ok = False
            self.metrics.inc("follower_parse_failures_total")
            log("follower.parse_failed", level="warning")
            return PassResult(ok=False, parse_failed=True, errors={"*": "config file is not valid JSON"})
        if full_due or force:
            self._pp.clear()                            # re-apply every Secret on a full resync (cheap SSA no-op when equal)
        result = self._apply(settings["streams"], now)
        self._sig = sig
        self._last_ok = result.ok
        if result.ok:
            self._last_full = now
        return result

    def _apply(self, streams: list[Any], now: float) -> PassResult:
        result = PassResult()
        ns, manager = self.cfg.namespace, self.cfg.field_manager_follower
        # ---- desired state from the file
        desired: dict[str, dict[str, Any]] = {}
        in_file: set[str] = set()
        for index, raw in enumerate(streams):
            label = raw.get("id") if isinstance(raw, dict) and isinstance(raw.get("id"), str) else f"#{index}"
            try:
                item = full_item(raw)
            except (TypeError, AttributeError):
                result.errors[label] = "entry does not match the input settings"
                continue
            in_file.add(item["id"] if isinstance(item["id"], str) else label)
            if item["id"] in desired:
                result.errors[label] = "duplicate id"
                continue
            problem = storable_problem(item)
            if problem:
                result.errors[label] = f"unmappable: {problem}"
                continue
            desired[item["id"]] = item
        result.unmappable = len(result.errors)
        # ---- current CRs
        existing_by_id: dict[str, dict[str, Any]] = {}
        by_name: dict[str, dict[str, Any]] = {}
        for obj in self.cache.objects():
            by_name[obj["metadata"]["name"]] = obj
            sid = (obj.get("spec") or {}).get("sourceId")
            if sid:
                existing_by_id[sid] = obj
        managed = {sid: o for sid, o in existing_by_id.items() if engine_of(o) != "probe"}     # engine=probe CRs are never touched
        for sid in list(desired):
            if sid in existing_by_id and engine_of(existing_by_id[sid]) == "probe":
                del desired[sid]
                continue
            clash = by_name.get(cr_name(sid))
            if clash is not None and (clash.get("spec") or {}).get("sourceId") != sid:
                result.errors[sid] = "name collision with another source"
                del desired[sid]
        positions = assign_positions(list(desired), {sid: (o.get("spec") or {}).get("position", 0)
                                                     for sid, o in existing_by_id.items()})
        # ---- deletes (guarded)
        candidates = [sid for sid in managed if sid not in in_file]
        blocked = 0
        threshold = max(2, int(self.cfg.mass_delete_ratio * len(managed)))
        if candidates and (len(candidates) > threshold or (not streams and managed)):
            allowed = self._allow_count()
            if allowed == len(candidates):
                self._consume_allow = True
                log("follower.mass_delete_released", level="warning", count=len(candidates))
            else:
                blocked = len(candidates)
                candidates = []
                log("follower.mass_delete_blocked", level="error", count=blocked)
        result.blocked_deletes = blocked
        self.blocked_deletes = blocked
        self.metrics.set("follower_mass_delete_blocked", 1 if blocked else 0)
        # ---- writes
        counters = {"created": 0, "patched": 0, "secrets": 0}
        lock = threading.Lock()

        def upsert(sid: str) -> None:
            item = desired[sid]
            passphrase = item["passphrase"]
            name = cr_name(sid)
            current = managed.get(sid)
            spec = to_spec(item, positions[sid], name if passphrase else None)
            stored = current
            if current is None or not values_equal(spec, current.get("spec") or {}):
                carry = current is None or (current["metadata"].get("annotations") or {}).get(A_ENGINE)
                body = cr_body({**item, "passphrase": passphrase}, positions[sid], ns, manager,
                               engine="legacy" if carry else None,
                               passphrase_generation=None)
                body["spec"] = spec
                stored = self.kube.apply_livesource(ns, name, body, manager)
                self.cache.upsert(stored)
                with lock:
                    counters["created" if current is None else "patched"] += 1
            if passphrase:
                digest = self._digest(passphrase)
                if self._pp.get(sid) != digest:
                    self.kube.apply_secret(ns, name, secret_body(name, ns, source_key(sid), manager,
                                                                 (stored or {}).get("metadata", {}).get("uid"), passphrase, name),
                                           manager)
                    self._pp[sid] = digest
                    with lock:
                        counters["secrets"] += 1
            elif current is not None and ((current.get("spec") or {}).get("link") or {}).get("passphraseSecretRef"):
                self.kube.delete_secret(ns, name)                   # CR (ref removed) was applied above
                self._pp.pop(sid, None)

        def delete(sid: str) -> None:
            name = cr_name(sid)
            self.kube.delete_livesource(ns, name)
            self.cache.remove(name)
            self._pp.pop(sid, None)

        tasks: list[tuple[str, Callable[[], None]]] = [(sid, (lambda s=sid: upsert(s))) for sid in desired]
        tasks += [(sid, (lambda s=sid: delete(s))) for sid in candidates]

        def run(task: tuple[str, Callable[[], None]]) -> tuple[str, str | None]:
            try:
                task[1]()
                return task[0], None
            except Exception as exc:                                # noqa: BLE001
                log("follower.write_failed", level="error", id=task[0], error=type(exc).__name__)
                return task[0], f"write failed: {type(exc).__name__}"

        if tasks:
            with ThreadPoolExecutor(max_workers=min(self.cfg.write_concurrency, len(tasks))) as pool:
                for sid, error in pool.map(run, tasks):
                    if error:
                        result.errors[sid] = error
                        result.ok = False
        result.created, result.patched = counters["created"], counters["patched"]
        result.secrets_written = counters["secrets"]
        result.deleted = len(candidates) if result.ok else 0
        self.errors = dict(result.errors)
        self.sources = len(desired)
        self.secrets = sum(1 for item in desired.values() if item["passphrase"])
        self.last_sync = now
        self.metrics.set("follower_unmappable_sources", result.unmappable)
        self.metrics.set("follower_sources", self.sources)
        self.metrics.inc("follower_writes_total", result.created + result.patched + result.secrets_written + len(candidates))
        if result.created or result.patched or result.deleted or result.secrets_written:
            log("follower.synced", created=result.created, patched=result.patched, deleted=result.deleted,
                secrets=result.secrets_written, errors=len(result.errors))
        return result

    # ------------------------------------------------------------------ heartbeat (Lease)
    def acquire_lease(self, wait_s: float = 45.0) -> None:
        """Refuse a second follower: the Lease holder renews it every 5 s, so a fresh foreign holder blocks us."""
        deadline = time.monotonic() + wait_s
        while True:
            try:
                lease = self.kube.get_lease(self.cfg.namespace, self.cfg.follower_lease)
                if lease is None:
                    self.kube.create_lease(self.cfg.namespace, self._lease_body(None, {}))
                    return
                annotations = (lease["metadata"].get("annotations") or {})
                holder = (lease.get("spec") or {}).get("holderIdentity")
                age = self.clock() - float(annotations.get(ANN_HEARTBEAT, 0) or 0)
                if not holder or holder == self.cfg.pod_name or age > 3 * 5 + 10:
                    self.kube.replace_lease(self.cfg.namespace, self.cfg.follower_lease,
                                            self._lease_body(lease["metadata"]["resourceVersion"], annotations))
                    return
            except Conflict:
                pass
            if time.monotonic() >= deadline:
                raise SystemExit("another source-registry follower holds the lease")
            time.sleep(1.0)

    def _lease_body(self, rv: str | None, current: dict[str, str]) -> dict[str, Any]:
        annotations = {k: v for k, v in current.items() if k.startswith("streaminsight.io/") and k not in (
            ANN_HEARTBEAT, ANN_LAST_SYNC, ANN_SOURCES, ANN_SECRETS, ANN_ERRORS, ANN_BLOCKED)}
        if self._consume_allow:
            annotations.pop(ALLOW_DELETE, None)
        annotations.update({
            ANN_HEARTBEAT: f"{self.clock():.3f}", ANN_LAST_SYNC: f"{self.last_sync:.3f}",
            ANN_SOURCES: str(self.sources), ANN_SECRETS: str(self.secrets), ANN_BLOCKED: str(self.blocked_deletes),
            ANN_ERRORS: json.dumps([{"id": k, "reason": v} for k, v in list(self.errors.items())[:MAX_ERRORS_IN_LEASE]]),
        })
        return lease_body(self.cfg.follower_lease, self.cfg.namespace, self.cfg.pod_name, 15, annotations, rv)

    def heartbeat(self) -> None:
        try:
            lease = self.kube.get_lease(self.cfg.namespace, self.cfg.follower_lease)
            if lease is None:
                self.kube.create_lease(self.cfg.namespace, self._lease_body(None, {}))
                return
            self.kube.replace_lease(self.cfg.namespace, self.cfg.follower_lease,
                                    self._lease_body(lease["metadata"]["resourceVersion"], lease["metadata"].get("annotations") or {}))
            self._consume_allow = False
        except Conflict:
            pass                                                    # next beat
        except Exception as exc:                                    # noqa: BLE001
            log("follower.heartbeat_failed", level="warning", error=type(exc).__name__)

    # ------------------------------------------------------------------ loop
    def stop(self) -> None:
        self._stop.set()

    def healthy(self, max_age_s: float = 60.0) -> bool:
        return self.clock() - self.last_loop_ok < max_age_s

    def status(self) -> dict[str, Any]:
        return {"sources": self.sources, "secrets": self.secrets, "last_sync": self.last_sync,
                "errors": [{"id": k, "reason": v} for k, v in self.errors.items()], "blocked_deletes": self.blocked_deletes,
                "healthy": self.healthy()}

    def run_forever(self) -> None:
        next_beat = 0.0
        while not self._stop.is_set():
            started = time.monotonic()
            try:
                result = self.run_pass()
                if result.skipped or result.ok:
                    self.last_loop_ok = self.clock()
            except Exception as exc:                                # noqa: BLE001  (a bug must not stop mirroring)
                log("follower.pass_crashed", level="error", error=type(exc).__name__)
            if started >= next_beat:
                self.heartbeat()
                next_beat = started + 5.0
            self._stop.wait(max(0.0, self.cfg.poll_s - (time.monotonic() - started)))
