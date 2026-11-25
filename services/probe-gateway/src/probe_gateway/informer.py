"""LiveSource informer (copy of the registry's, trimmed to what the gateway reads): list, then watch from the list's resourceVersion with
bookmarks; relist on 410 Gone or any watch error. `SourceCache` answers "which CR belongs to this source id?" without any API call.
"""
from __future__ import annotations

import threading
import time
from typing import Any

from .crmap import cr_name, engine_of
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
        self._objects: dict[str, dict[str, Any]] = {}

    def replace(self, items: list[dict[str, Any]]) -> None:
        with self._lock:
            self._objects = {i["metadata"]["name"]: i for i in items}

    def upsert(self, obj: dict[str, Any]) -> None:
        name = obj["metadata"]["name"]
        with self._lock:
            current = self._objects.get(name)
            if current is None or _rv_int(current) <= _rv_int(obj):
                self._objects[name] = obj

    def remove(self, name: str) -> None:
        with self._lock:
            self._objects.pop(name, None)

    def by_source_id(self, source_id: str) -> dict[str, Any] | None:
        with self._lock:
            obj = self._objects.get(cr_name(source_id))
            if obj is not None and (obj.get("spec") or {}).get("sourceId") == source_id:
                return obj
            return None

    def source_ids(self, engine: str) -> list[str]:
        """Source ids of the CRs whose engine annotation (default legacy) equals `engine`."""
        with self._lock:
            return [str((o.get("spec") or {}).get("sourceId")) for o in self._objects.values()
                    if engine_of(o) == engine and (o.get("spec") or {}).get("sourceId")]

    def spec_of(self, source_id: str) -> dict[str, Any] | None:
        obj = self.by_source_id(source_id)
        return (obj.get("spec") or {}) if obj is not None else None

    def __len__(self) -> int:
        with self._lock:
            return len(self._objects)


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
                log("informer.gone", level="warning")
                self._watching = False
            except Exception as exc:                          # noqa: BLE001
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
