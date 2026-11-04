"""LiveSource informer: list, then watch from the list's resourceVersion with bookmarks; on 410 Gone (or any watch error) relist.

`SourceCache` is the read model the API serves from: objects by name, ordered by (spec.position, name), plus a Condition that
the mirror wait (design 4.1 step 4) blocks on.
"""
from __future__ import annotations

import threading
import time
from typing import Any, Callable

from .crmap import PUBLIC_KEYS, engine_of, from_spec
from .k8s import Gone, Kube
from .log import log

WATCH_TIMEOUT_S = 240.0


def _rv_int(obj: dict[str, Any]) -> int:
    try:
        return int((obj.get("metadata") or {}).get("resourceVersion") or 0)
    except ValueError:
        return 0


class SourceCache:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._cond = threading.Condition(self._lock)
        self._objects: dict[str, dict[str, Any]] = {}
        self._version = 0

    # ---- mutation (informer thread, or the primary writer for read-your-writes)
    def replace(self, items: list[dict[str, Any]]) -> None:
        with self._cond:
            self._objects = {i["metadata"]["name"]: i for i in items}
            self._version += 1
            self._cond.notify_all()

    def upsert(self, obj: dict[str, Any]) -> None:
        name = obj["metadata"]["name"]
        with self._cond:
            current = self._objects.get(name)
            if current is not None and _rv_int(current) > _rv_int(obj):
                return                          # never go back in time (a late watch event of our own write)
            self._objects[name] = obj
            self._version += 1
            self._cond.notify_all()

    def remove(self, name: str) -> None:
        with self._cond:
            if self._objects.pop(name, None) is not None:
                self._version += 1
                self._cond.notify_all()

    # ---- reads
    def objects(self) -> list[dict[str, Any]]:
        with self._lock:
            return sorted(self._objects.values(),
                          key=lambda o: ((o.get("spec") or {}).get("position", 1 << 62), o["metadata"]["name"]))

    def get(self, name: str) -> dict[str, Any] | None:
        with self._lock:
            return self._objects.get(name)

    def by_source_id(self, source_id: str) -> dict[str, Any] | None:
        from .crmap import cr_name
        with self._lock:
            obj = self._objects.get(cr_name(source_id))
            if obj is not None and (obj.get("spec") or {}).get("sourceId") == source_id:
                return obj
            return None

    def __len__(self) -> int:
        with self._lock:
            return len(self._objects)

    def legacy_dicts(self, make_saved: Callable[[], str] | None = None) -> list[dict[str, Any]]:
        """All sources in `position` order as full legacy-shaped dicts (passphrase = Saved placeholder or "")."""
        from .crmap import saved
        out = []
        for obj in self.objects():
            spec = obj.get("spec") or {}
            if "sourceId" not in spec:
                continue
            out.append(from_spec(spec, make_saved or saved))
        return out

    def item(self, source_id: str) -> dict[str, Any] | None:
        obj = self.by_source_id(source_id)
        return from_spec(obj["spec"]) if obj else None

    def view(self, source_id: str) -> dict[str, Any] | None:
        obj = self.by_source_id(source_id)
        return None if obj is None else self.describe(obj)

    @staticmethod
    def describe(obj: dict[str, Any]) -> dict[str, Any]:
        from .crmap import public_view
        return {**public_view(from_spec(obj["spec"])), "engine": engine_of(obj),
                "resource_version": obj["metadata"].get("resourceVersion", "")}

    # ---- mirror wait
    def projection_matches(self, source_id: str, expected: dict[str, Any] | None) -> bool:
        """expected None: the id must be absent. Else the cached public fields must equal `expected` (numeric compare)."""
        current = self.item(source_id)
        if expected is None:
            return current is None
        if current is None:
            return False
        probe = {k: expected[k] for k in PUBLIC_KEYS if k in expected}
        subset = {k: current[k] for k in probe}
        from .crmap import values_equal
        ok = all(values_equal(probe[k], subset[k]) for k in probe)
        if "passphrase_set" in expected:
            ok = ok and bool(current["passphrase"]) == bool(expected["passphrase_set"])
        return ok

    def wait_until(self, predicate: Callable[[], bool], timeout_s: float) -> bool:
        deadline = time.monotonic() + timeout_s
        with self._cond:
            while True:
                if predicate():
                    return True
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    return False
                self._cond.wait(min(remaining, 0.25))


class Informer:
    def __init__(self, kube: Kube, namespace: str, cache: SourceCache | None = None, backoff_s: float = 1.0,
                 watch_timeout_s: float = WATCH_TIMEOUT_S) -> None:
        self.kube, self.namespace = kube, namespace
        self.cache = cache if cache is not None else SourceCache()
        self.backoff_s = backoff_s
        self.watch_timeout_s = watch_timeout_s
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._listed = False
        self._watching = False
        self.relists = 0
        self.last_error = ""

    @property
    def synced(self) -> bool:
        return self._listed and self._watching

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="informer", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)

    def refresh(self) -> None:
        """Fresh list under the primary writer lease: another replica may have written a moment ago."""
        items, _ = self.kube.list_livesources(self.namespace)
        self.cache.replace(items)

    def wait_synced(self, timeout_s: float = 10.0) -> bool:
        deadline = time.monotonic() + timeout_s
        while time.monotonic() < deadline:
            if self.synced:
                return True
            time.sleep(0.01)
        return self.synced

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                items, rv = self.kube.list_livesources(self.namespace)
                self.cache.replace(items)
                self.last_error = ""
                self._listed, self._watching = True, False
                self.relists += 1
                self._watch_from(rv)
            except Gone:
                log("informer.gone", level="warning")        # relist at once
                self._watching = False
            except Exception as exc:                          # noqa: BLE001  (network, API server restart)
                self._watching = False
                self.last_error = type(exc).__name__
                log("informer.error", level="warning", error=type(exc).__name__)
                self._stop.wait(self.backoff_s)

    def _watch_from(self, rv: str) -> None:
        while not self._stop.is_set():
            self._watching = True
            for kind, obj in self.kube.watch_livesources(self.namespace, rv, self.watch_timeout_s):
                if self._stop.is_set():
                    return
                new_rv = (obj.get("metadata") or {}).get("resourceVersion")
                if new_rv:
                    rv = new_rv
                if kind == "BOOKMARK":
                    continue
                if kind in ("ADDED", "MODIFIED"):
                    self.cache.upsert(obj)
                elif kind == "DELETED":
                    self.cache.remove(obj["metadata"]["name"])
