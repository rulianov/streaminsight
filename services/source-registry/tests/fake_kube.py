"""In-memory stand-in for the Kubernetes API calls the registry makes (same methods as k8s.Kube).

It models what the design relies on:
- server-side apply: an apply REPLACES the spec, merges labels/annotations, REMOVES annotation keys this manager applied before and now
  omits, and is a no-op (no resourceVersion bump, no watch event) when nothing changes;
- watch with resourceVersions, BOOKMARK events and a one-shot 410 Gone;
- garbage collection of Secrets whose ownerReference points at a deleted LiveSource;
- Leases with compare-and-swap on resourceVersion;
- the ValidatingAdmissionPolicy `si-source-secrets-guard` for Secret writes by the registry service accounts (a Python transcription
  of the CEL expression, because no CEL evaluator is available offline; the cluster test T0.3 proves the real one).
"""
from __future__ import annotations

import copy
import json
import threading
import time
import uuid
from typing import Any, Iterator

from source_registry.k8s import Conflict, Gone, KubeError, NotFound

GUARDED_USERS = ("system:serviceaccount:streaminsight-ingest:source-registry-follower",
                 "system:serviceaccount:streaminsight-staging:source-registry")


class Forbidden(KubeError):
    def __init__(self, reason: str) -> None:
        super().__init__(422, reason)


class FakeKube:
    def __init__(self, user: str = "system:serviceaccount:streaminsight-ingest:source-registry-follower") -> None:
        self.lock = threading.RLock()
        self.rv = 0
        self.livesources: dict[tuple[str, str], dict[str, Any]] = {}
        self.secrets: dict[tuple[str, str], dict[str, Any]] = {}
        self.leases: dict[tuple[str, str], dict[str, Any]] = {}
        self.events: list[tuple[int, str, dict[str, Any]]] = []
        self.owned_annotations: dict[tuple[str, str, str], set[str]] = {}      # (ns, name, manager) -> annotation keys
        self.gone_next_watch = False
        self.fail_next: list[str] = []                                           # method names that raise once
        self.calls: list[tuple[str, str]] = []
        self.user = user
        self.vap = True
        self.list_count = 0
        self.watch_epoch = 0

    # ---- helpers
    def _bump(self) -> str:
        self.rv += 1
        return str(self.rv)

    def _record(self, kind: str, obj: dict[str, Any]) -> None:
        self.events.append((int(obj["metadata"]["resourceVersion"]), kind, copy.deepcopy(obj)))

    def _maybe_fail(self, method: str) -> None:
        if method in self.fail_next:
            self.fail_next.remove(method)
            raise KubeError(500, "injected")

    def _vap(self, operation: str, old: dict[str, Any] | None, new: dict[str, Any] | None) -> None:
        if not self.vap or self.user not in GUARDED_USERS:
            return
        label = "streaminsight.io/component"
        good_old = old is not None and ((old.get("metadata") or {}).get("labels") or {}).get(label) == "source-passphrase"
        good_new = new is not None and ((new.get("metadata") or {}).get("labels") or {}).get(label) == "source-passphrase"
        ok = (operation == "CREATE" or good_old) and (operation == "DELETE" or good_new)
        if not ok:
            raise Forbidden("the source registry may only write Secrets labelled streaminsight.io/component=source-passphrase")

    # ---- LiveSources
    def list_livesources(self, ns: str) -> tuple[list[dict[str, Any]], str]:
        with self.lock:
            self._maybe_fail("list_livesources")
            self.list_count += 1
            items = [copy.deepcopy(o) for (n, _), o in self.livesources.items() if n == ns]
            return items, str(self.rv)

    def get_livesource(self, ns: str, name: str) -> dict[str, Any] | None:
        with self.lock:
            self._maybe_fail("get_livesource")
            current = self.livesources.get((ns, name))
            return copy.deepcopy(current) if current else None

    def watch_livesources(self, ns: str, resource_version: str, timeout_s: float) -> Iterator[tuple[str, dict[str, Any]]]:
        with self.lock:
            if self.gone_next_watch:
                self.gone_next_watch = False
                raise Gone()
        cursor, deadline = int(resource_version), time.monotonic() + timeout_s
        epoch = self.watch_epoch
        while time.monotonic() < deadline:
            if self.watch_epoch != epoch:
                raise Gone()                                  # expire_watches(): every running watch gets 410
            with self.lock:
                pending = [(rv, k, o) for rv, k, o in self.events if rv > cursor and o["metadata"].get("namespace") == ns]
            for rv, kind, obj in pending:
                cursor = rv
                yield kind, obj
            if not pending:
                yield "BOOKMARK", {"metadata": {"resourceVersion": str(self.rv)}}
                time.sleep(0.01)

    def apply_livesource(self, ns: str, name: str, body: dict[str, Any], field_manager: str) -> dict[str, Any]:
        with self.lock:
            self._maybe_fail("apply_livesource")
            self.calls.append(("apply_livesource", name))
            if body["metadata"]["name"] != name or body["kind"] != "LiveSource":
                raise KubeError(400, "bad body")
            current = self.livesources.get((ns, name))
            wanted = body["metadata"].get("resourceVersion")           # optimistic concurrency of an apply
            if wanted is not None and (current is None or current["metadata"]["resourceVersion"] != wanted):
                raise Conflict("the object has been modified")
            new = copy.deepcopy(body)
            new["metadata"]["namespace"] = ns
            ann_in = dict((body["metadata"].get("annotations") or {}))
            if current is None:
                new["metadata"]["uid"] = str(uuid.uuid4())
                new["metadata"]["creationTimestamp"] = "2026-11-03T00:00:00Z"
                new["metadata"]["annotations"] = ann_in
            else:
                new["metadata"]["uid"] = current["metadata"]["uid"]
                new["metadata"]["creationTimestamp"] = current["metadata"]["creationTimestamp"]
                for part in ("spec", "status"):              # SSA: a partial apply (metadata only) keeps what other managers own
                    if part not in body and part in current:
                        new[part] = copy.deepcopy(current[part])
                ann = dict(current["metadata"].get("annotations") or {})
                for key in self.owned_annotations.get((ns, name, field_manager), set()) - set(ann_in):
                    ann.pop(key, None)                            # SSA: omitted fields this manager owned are removed
                ann.update(ann_in)
                labels = dict(current["metadata"].get("labels") or {})
                labels.update(body["metadata"].get("labels") or {})
                new["metadata"]["labels"] = labels
                new["metadata"]["annotations"] = ann
            if not new["metadata"]["annotations"]:
                new["metadata"].pop("annotations")
            self.owned_annotations[(ns, name, field_manager)] = set(ann_in)
            if current is not None:
                probe_a, probe_b = copy.deepcopy(current), copy.deepcopy(new)
                for obj in (probe_a, probe_b):
                    obj["metadata"].pop("resourceVersion", None)
                if json.dumps(probe_a, sort_keys=True) == json.dumps(probe_b, sort_keys=True):
                    return copy.deepcopy(current)                 # no-op apply
            new["metadata"]["resourceVersion"] = self._bump()
            self.livesources[(ns, name)] = new
            self._record("ADDED" if current is None else "MODIFIED", new)
            return copy.deepcopy(new)

    def delete_livesource(self, ns: str, name: str) -> None:
        with self.lock:
            self._maybe_fail("delete_livesource")
            self.calls.append(("delete_livesource", name))
            current = self.livesources.pop((ns, name), None)
            if current is None:
                return
            gone = copy.deepcopy(current)
            gone["metadata"]["resourceVersion"] = self._bump()
            self._record("DELETED", gone)
            uid = current["metadata"]["uid"]
            for key, secret in list(self.secrets.items()):
                if any(r.get("uid") == uid for r in secret["metadata"].get("ownerReferences", [])):
                    del self.secrets[key]                          # garbage collector (not subject to the admission policy)

    # ---- Secrets
    def apply_secret(self, ns: str, name: str, body: dict[str, Any], field_manager: str) -> dict[str, Any]:
        with self.lock:
            self._maybe_fail("apply_secret")
            self.calls.append(("apply_secret", name))
            current = self.secrets.get((ns, name))
            self._vap("CREATE" if current is None else "UPDATE", current, body)
            new = copy.deepcopy(body)
            new["metadata"]["namespace"] = ns
            if "last-applied-configuration" in json.dumps(new):
                raise AssertionError("client-side apply annotation must never exist")
            if current is not None:
                new["metadata"]["uid"] = current["metadata"]["uid"]
                probe_a, probe_b = copy.deepcopy(current), copy.deepcopy(new)
                for obj in (probe_a, probe_b):
                    obj["metadata"].pop("resourceVersion", None)
                if json.dumps(probe_a, sort_keys=True) == json.dumps(probe_b, sort_keys=True):
                    return copy.deepcopy(current)
            else:
                new["metadata"]["uid"] = str(uuid.uuid4())
            new["metadata"]["resourceVersion"] = self._bump()
            self.secrets[(ns, name)] = new
            return copy.deepcopy(new)

    def delete_secret(self, ns: str, name: str) -> None:
        with self.lock:
            self._maybe_fail("delete_secret")
            self.calls.append(("delete_secret", name))
            current = self.secrets.get((ns, name))
            if current is None:
                return
            self._vap("DELETE", current, None)
            del self.secrets[(ns, name)]

    def get_secret(self, ns: str, name: str) -> dict[str, Any] | None:
        with self.lock:
            current = self.secrets.get((ns, name))
            return copy.deepcopy(current) if current else None

    # ---- Leases
    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None:
        with self.lock:
            current = self.leases.get((ns, name))
            return copy.deepcopy(current) if current else None

    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            key = (ns, body["metadata"]["name"])
            if key in self.leases:
                raise Conflict("exists")
            new = copy.deepcopy(body)
            new["metadata"]["resourceVersion"] = self._bump()
            self.leases[key] = new
            return copy.deepcopy(new)

    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            current = self.leases.get((ns, name))
            if current is None:
                raise NotFound()
            if body["metadata"].get("resourceVersion") != current["metadata"]["resourceVersion"]:
                raise Conflict("resourceVersion mismatch")
            new = copy.deepcopy(body)
            new["metadata"]["resourceVersion"] = self._bump()
            self.leases[(ns, name)] = new
            return copy.deepcopy(new)

    # ---- test helpers
    def expire_watches(self) -> None:
        self.watch_epoch += 1

    def operator_edit(self, ns: str, name: str, fn: Any) -> None:
        """Change a stored LiveSource like another actor would (kubectl annotate, the operator): bumps the version, emits an event."""
        with self.lock:
            obj = self.livesources[(ns, name)]
            fn(obj)
            obj["metadata"]["resourceVersion"] = self._bump()
            self._record("MODIFIED", obj)

    def cr_names(self, ns: str) -> list[str]:
        with self.lock:
            return sorted(n for (m, n) in self.livesources if m == ns)

    def snapshot_rvs(self, ns: str) -> dict[str, str]:
        with self.lock:
            return {n: o["metadata"]["resourceVersion"] for (m, n), o in self.livesources.items() if m == ns}

    def everything_text(self, skip_secret_data: bool = True) -> str:
        """All stored objects as text, for leak scans. Secret `data` is skipped by default (the one allowed place)."""
        with self.lock:
            parts = [json.dumps(o, sort_keys=True) for o in self.livesources.values()]
            parts += [json.dumps(o, sort_keys=True) for o in self.leases.values()]
            for secret in self.secrets.values():
                copy_ = copy.deepcopy(secret)
                if skip_secret_data and (copy_["metadata"].get("labels") or {}).get("streaminsight.io/component") == "source-passphrase":
                    copy_.pop("data", None)
                parts.append(json.dumps(copy_, sort_keys=True))
            parts += [json.dumps(e[2], sort_keys=True) for e in self.events]
            return "\n".join(parts)
