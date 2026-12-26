"""Kubernetes access behind a small interface (the unit tests use tests/fake_kube.py with the same methods).

Writes are SERVER-SIDE APPLY only (`application/apply-patch+yaml`), so no `last-applied-configuration` annotation is ever created and
managedFields hold field paths, not values (design 3.2). The Role of each service decides what it may call; no service has
get/list/watch on Secrets (only the primary-mode journal, by name).

This module is exercised against a real API server only by the cluster tester (gates T0, G2, G5); the unit tests cover the callers.
"""
from __future__ import annotations

import json
from typing import Any, Iterator, Protocol

from .crmap import GROUP, PLURAL, VERSION


class KubeError(Exception):
    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"{status} {reason}".strip())
        self.status = status
        self.reason = reason


class NotFound(KubeError):
    def __init__(self, reason: str = "not found") -> None:
        super().__init__(404, reason)


class Conflict(KubeError):
    def __init__(self, reason: str = "conflict") -> None:
        super().__init__(409, reason)


class Gone(KubeError):
    def __init__(self, reason: str = "resource version too old") -> None:
        super().__init__(410, reason)


class Kube(Protocol):
    def list_livesources(self, ns: str) -> tuple[list[dict[str, Any]], str]: ...
    def get_livesource(self, ns: str, name: str) -> dict[str, Any] | None: ...
    def watch_livesources(self, ns: str, resource_version: str, timeout_s: float) -> Iterator[tuple[str, dict[str, Any]]]: ...
    def apply_livesource(self, ns: str, name: str, body: dict[str, Any], field_manager: str) -> dict[str, Any]: ...
    def delete_livesource(self, ns: str, name: str) -> None: ...
    def apply_secret(self, ns: str, name: str, body: dict[str, Any], field_manager: str) -> dict[str, Any]: ...
    def delete_secret(self, ns: str, name: str) -> None: ...
    def get_secret(self, ns: str, name: str) -> dict[str, Any] | None: ...
    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None: ...
    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]: ...


APPLY = "application/apply-patch+yaml"


class KubeApi:
    """The real thing, on the official `kubernetes` client (in-cluster config)."""

    def __init__(self) -> None:
        from kubernetes import client, config
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        self._client = client
        self.custom = client.CustomObjectsApi()
        self.core = client.CoreV1Api()
        self.coord = client.CoordinationV1Api()

    @staticmethod
    def _wrap(exc: Exception) -> KubeError:
        status = getattr(exc, "status", 0) or 0
        reason = getattr(exc, "reason", "") or ""
        if status == 404:
            return NotFound(reason)
        if status == 409:
            return Conflict(reason)
        if status == 410:
            return Gone(reason)
        return KubeError(status, reason)

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        from kubernetes.client.rest import ApiException
        try:
            return fn(*args, **kwargs)
        except ApiException as exc:
            raise self._wrap(exc) from None

    # ---- LiveSources
    def list_livesources(self, ns: str) -> tuple[list[dict[str, Any]], str]:
        data = self._call(self.custom.list_namespaced_custom_object, GROUP, VERSION, ns, PLURAL)
        return data.get("items", []), data["metadata"]["resourceVersion"]

    def get_livesource(self, ns: str, name: str) -> dict[str, Any] | None:
        try:
            return self._call(self.custom.get_namespaced_custom_object, GROUP, VERSION, ns, PLURAL, name)
        except NotFound:
            return None

    def watch_livesources(self, ns: str, resource_version: str, timeout_s: float) -> Iterator[tuple[str, dict[str, Any]]]:
        from kubernetes import watch
        from kubernetes.client.rest import ApiException
        stream = watch.Watch().stream(
            self.custom.list_namespaced_custom_object, GROUP, VERSION, ns, PLURAL,
            resource_version=resource_version, allow_watch_bookmarks=True, timeout_seconds=int(timeout_s))
        try:
            for event in stream:
                kind, obj = event["type"], event["object"]
                if kind == "ERROR":
                    code = (obj or {}).get("code") if isinstance(obj, dict) else None
                    if code == 410:
                        raise Gone()
                    raise KubeError(code or 0, "watch error")
                yield kind, obj
        except ApiException as exc:
            raise self._wrap(exc) from None

    def apply_livesource(self, ns: str, name: str, body: dict[str, Any], field_manager: str) -> dict[str, Any]:
        result = self._call(self.custom.patch_namespaced_custom_object, GROUP, VERSION, ns, PLURAL, name, body,
                            field_manager=field_manager, force=True, _content_type=APPLY)
        if not isinstance(result, dict) or not (result.get("metadata") or {}).get("name"):
            # kubernetes client 37.0.1 returns None for the 201 of a server-side-apply CREATE of a custom object (found in the cycle 11
            # cluster test: the seed pass wrote the CRs but counted 0 writes and the cache upsert failed). Read the object back instead.
            result = self._call(self.custom.get_namespaced_custom_object, GROUP, VERSION, ns, PLURAL, name)
        return result

    def delete_livesource(self, ns: str, name: str) -> None:
        try:
            self._call(self.custom.delete_namespaced_custom_object, GROUP, VERSION, ns, PLURAL, name)
        except NotFound:
            pass

    # ---- Secrets (create / patch / delete only; get only for the journal)
    def apply_secret(self, ns: str, name: str, body: dict[str, Any], field_manager: str) -> dict[str, Any]:
        result = self._call(self.core.patch_namespaced_secret, name, ns, body, field_manager=field_manager, force=True,
                            _content_type=APPLY)
        return self._client.ApiClient().sanitize_for_serialization(result)

    def delete_secret(self, ns: str, name: str) -> None:
        try:
            self._call(self.core.delete_namespaced_secret, name, ns)
        except NotFound:
            pass

    def get_secret(self, ns: str, name: str) -> dict[str, Any] | None:
        try:
            result = self._call(self.core.read_namespaced_secret, name, ns)
        except NotFound:
            return None
        return self._client.ApiClient().sanitize_for_serialization(result)

    # ---- Leases
    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None:
        try:
            result = self._call(self.coord.read_namespaced_lease, name, ns)
        except NotFound:
            return None
        return self._client.ApiClient().sanitize_for_serialization(result)

    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._client.ApiClient().sanitize_for_serialization(self._call(self.coord.create_namespaced_lease, ns, body))

    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._client.ApiClient().sanitize_for_serialization(
            self._call(self.coord.replace_namespaced_lease, name, ns, body))


def lease_body(name: str, ns: str, holder: str, duration_s: int, annotations: dict[str, str] | None = None,
               resource_version: str | None = None, now: str | None = None) -> dict[str, Any]:
    import datetime as dt
    stamp = now or dt.datetime.now(dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"
    metadata: dict[str, Any] = {"name": name, "namespace": ns}
    if annotations is not None:
        metadata["annotations"] = annotations
    if resource_version:
        metadata["resourceVersion"] = resource_version
    return {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": metadata,
            "spec": {"holderIdentity": holder, "leaseDurationSeconds": duration_s, "renewTime": stamp, "acquireTime": stamp}}


def dumps(obj: Any) -> str:
    return json.dumps(obj, separators=(",", ":"), sort_keys=True)
