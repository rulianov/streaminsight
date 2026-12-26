"""Primary-mode writer (design 4.7): the CRs and passphrase Secrets are the store. Built and unit-tested in cycle 11; run in a cluster
only in a scratch namespace (gate G5) until cycle 13 flips single sources to engine=probe.

  1. WriterLease: Lease `source-registry-writer`, CAS on holderIdentity, 15 s, renewed every 5 s while a request runs.
  2. RegistryManager runs the unbound legacy method; its `_write_config` calls CrWriter.apply(full list) which computes the diff.
  3. More than one object to write: a journal Secret (label source-passphrase, so the admission policy allows it) holds the whole
     change set; it is re-applied on start and before every write (idempotent server-side apply) and deleted afterwards.
"""
from __future__ import annotations

import base64
import json
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Callable

from . import removed
from .config import Config
from .crmap import (A_ENGINE, A_RECORD, A_PASSPHRASE_GEN, assign_positions, is_saved, cr_body, cr_name, full_item, secret_body, source_key,
                    storable_problem, to_spec, values_equal)
from .informer import SourceCache
from .k8s import Conflict, Kube, lease_body
from .log import log

JOURNAL_VERSION = 1


class LeaseBusy(Exception):
    """The writer lease is held by another request (map to 503, never to 400)."""


class WriterLease:
    def __init__(self, kube: Kube, namespace: str, name: str, holder: str, duration_s: int = 15, renew_s: float = 5.0,
                 clock: Callable[[], float] = time.time) -> None:
        self.kube, self.ns, self.name, self.holder = kube, namespace, name, holder
        self.duration_s, self.renew_s, self.clock = duration_s, renew_s, clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def _body(self, holder: str, rv: str | None) -> dict[str, Any]:
        return lease_body(self.name, self.ns, holder, self.duration_s, {"streaminsight.io/renew-unix": f"{self.clock():.3f}"}, rv)

    def acquire(self, wait_s: float = 20.0, poll_s: float = 0.1) -> None:
        deadline = time.monotonic() + wait_s
        while True:
            try:
                lease = self.kube.get_lease(self.ns, self.name)
                if lease is None:
                    self.kube.create_lease(self.ns, self._body(self.holder, None))
                    return
                spec = lease.get("spec") or {}
                renewed = float(((lease.get("metadata") or {}).get("annotations") or {}).get("streaminsight.io/renew-unix", 0))
                free = not spec.get("holderIdentity") or spec.get("holderIdentity") == self.holder \
                    or self.clock() - renewed > spec.get("leaseDurationSeconds", self.duration_s)
                if free:
                    self.kube.replace_lease(self.ns, self.name, self._body(self.holder, lease["metadata"]["resourceVersion"]))
                    return
            except Conflict:
                pass
            if time.monotonic() >= deadline:
                raise LeaseBusy("another request is writing the sources")
            time.sleep(poll_s)

    def _renew_loop(self) -> None:
        while not self._stop.wait(self.renew_s):
            try:
                lease = self.kube.get_lease(self.ns, self.name)
                if lease and (lease.get("spec") or {}).get("holderIdentity") == self.holder:
                    self.kube.replace_lease(self.ns, self.name, self._body(self.holder, lease["metadata"]["resourceVersion"]))
            except Exception as exc:                       # noqa: BLE001
                log("lease.renew_failed", level="warning", error=type(exc).__name__)

    def __enter__(self) -> "WriterLease":
        self.acquire()
        self._stop.clear()
        self._thread = threading.Thread(target=self._renew_loop, name="writer-lease", daemon=True)
        self._thread.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=2)
        try:
            lease = self.kube.get_lease(self.ns, self.name)
            if lease and (lease.get("spec") or {}).get("holderIdentity") == self.holder:
                self.kube.replace_lease(self.ns, self.name, self._body("", lease["metadata"]["resourceVersion"]))
        except Exception as exc:                           # noqa: BLE001
            log("lease.release_failed", level="warning", error=type(exc).__name__)


class CrWriter:
    def __init__(self, kube: Kube, cache: SourceCache, cfg: Config, engine: str = "probe", record: str | None = None) -> None:
        self.kube, self.cache, self.cfg, self.engine = kube, cache, cfg, engine
        self.record = record                              # annotation value for NEW CRs (cycle 16a G-d); None = no record annotation
        self.writes = 0

    # ------------------------------------------------------------------ planning
    def plan(self, streams: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """The change set (journal format) turning the cache into `streams`. Raises ValueError (a 400 text) for an item the CRD
        cannot hold (documented deviations D1-D3b); nothing is written then."""
        existing = {(o.get("spec") or {}).get("sourceId"): o for o in self.cache.objects()}
        items = []
        for raw in streams:
            item = full_item(raw)
            problem = storable_problem(item)
            if problem:
                raise ValueError(problem)
            items.append(item)
        positions = assign_positions([i["id"] for i in items], {k: (v.get("spec") or {}).get("position", 0)
                                                                   for k, v in existing.items() if k})
        ops: list[dict[str, Any]] = []
        for item in items:
            source_id = item["id"]
            passphrase = item["passphrase"]
            current = existing.get(source_id)
            had_ref = bool(current and ((current.get("spec") or {}).get("link") or {}).get("passphraseSecretRef"))
            if is_saved(passphrase):
                pp = "keep" if had_ref else "none"                 # a Saved value can only come from an existing ref
            elif passphrase:
                pp = "set"
            else:
                pp = "clear" if had_ref else "none"
            name = cr_name(source_id)
            spec = to_spec(item, positions[source_id], name if pp in ("keep", "set") else None)
            gen = int(((current or {}).get("metadata", {}).get("annotations") or {}).get(A_PASSPHRASE_GEN, 0) or 0)
            if current is not None and pp in ("keep", "none") and values_equal(spec, current.get("spec") or {}):
                continue
            op: dict[str, Any] = {"op": "upsert", "id": source_id, "position": positions[source_id], "pp": pp,
                                  "gen": gen + 1 if pp in ("set", "clear") else gen, "new": current is None,
                                  "item": {k: v for k, v in item.items() if k != "passphrase"}}
            if pp == "set":
                op["passphrase"] = str(passphrase)
            ops.append(op)
        for source_id in existing:
            if source_id and source_id not in positions:
                ops.append({"op": "delete", "id": source_id})
        return ops

    # ------------------------------------------------------------------ execution (idempotent: SSA)
    def apply(self, streams: list[dict[str, Any]]) -> None:
        self.recover()
        ops = self.plan(streams)
        if ops:
            self.execute(ops)

    def execute(self, ops: list[dict[str, Any]]) -> None:
        ns = self.cfg.namespace
        journal = len(ops) > 1
        if journal:
            payload = json.dumps({"v": JOURNAL_VERSION, "ops": ops}).encode()
            self.kube.apply_secret(ns, self.cfg.journal_secret, {
                "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                "metadata": {"name": self.cfg.journal_secret, "namespace": ns,
                             "labels": {"streaminsight.io/component": "source-passphrase",
                                        "app.kubernetes.io/managed-by": "source-registry"}},
                "data": {"journal": base64.b64encode(payload).decode()}}, self.cfg.field_manager_api)
        self._run(ops)
        if journal:
            self.kube.delete_secret(ns, self.cfg.journal_secret)

    def recover(self) -> int:
        """Re-apply a journal left by a crashed write. Returns the number of operations replayed."""
        try:
            secret = self.kube.get_secret(self.cfg.namespace, self.cfg.journal_secret)
        except Exception as exc:                            # noqa: BLE001  (no `get` right in some scratch setups)
            log("journal.read_failed", level="warning", error=type(exc).__name__)
            return 0
        if not secret:
            return 0
        ops = json.loads(base64.b64decode(secret["data"]["journal"]))["ops"]
        for op in ops:
            op["new"] = False                               # the object may already exist now
        log("journal.replay", level="warning", operations=len(ops))
        self._run(ops)
        self.kube.delete_secret(self.cfg.namespace, self.cfg.journal_secret)
        return len(ops)

    def _run(self, ops: list[dict[str, Any]]) -> None:
        workers = min(self.cfg.write_concurrency, len(ops))
        if workers <= 1:
            for op in ops:
                self._one(op)
            return
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for future in [pool.submit(self._one, op) for op in ops]:
                future.result()

    def _one(self, op: dict[str, Any]) -> None:
        ns = self.cfg.namespace
        if op["op"] == "delete":
            name = cr_name(op["id"])
            self.kube.delete_livesource(ns, name)
            self.cache.remove(name)
            self.writes += 1
            removed.tell(self.cfg.metrics_url, op["id"])
            return
        item = dict(op["item"])
        pp = op["pp"]
        item["passphrase"] = "x" if pp in ("keep", "set") else ""     # only presence matters for the CR body
        existing = self.cache.by_source_id(op["id"])
        name = cr_name(op["id"])
        # SSA removes fields this manager applied earlier and now omits, so an existing engine annotation is carried over
        # the same for the record annotation (an operator flip to record=probe, or a kubectl annotate, is never reverted)
        existing_ann = (existing["metadata"].get("annotations") or {}) if existing is not None else {}
        engine = self.engine if existing is None else existing_ann.get(A_ENGINE)
        record = self.record if existing is None else existing_ann.get(A_RECORD)
        body = cr_body(item, op["position"], ns, self.cfg.field_manager_api, engine=engine, record=record,
                       passphrase_generation=op["gen"] if op["gen"] else None)
        stored = self.kube.apply_livesource(ns, name, body, self.cfg.field_manager_api)
        self.cache.upsert(stored)
        self.writes += 1
        if pp == "set":
            self.kube.apply_secret(ns, name, secret_body(name, ns, source_key(op["id"]), self.cfg.field_manager_api,
                                                         stored["metadata"].get("uid"), op["passphrase"], name),
                                   self.cfg.field_manager_api)
        elif pp == "clear":
            self.kube.delete_secret(ns, name)
