"""Kubernetes access behind a small synchronous interface (tests/fake_kube.py implements the same methods).

Reads come from the informer caches, never from here (design 3). Writes: pod create / delete (uid precondition) / merge-patch of metadata, the
`pods/resize` subresource, `livesources/status` and `proberollouts/status` merge-patch, events.k8s.io events, Leases. NO Secret access of any
kind (design 7). The one exception (2.3.0): `create` of the passphrase Secret of an input test, never get, list, patch or delete.
Calls are made from worker threads (the official client is blocking).
"""
from __future__ import annotations

from typing import Any, Protocol


class KubeError(Exception):
    def __init__(self, status: int, reason: str = "") -> None:
        super().__init__(f"{status} {reason}".strip())
        self.status, self.reason = status, reason


class NotFound(KubeError):
    def __init__(self, reason: str = "not found") -> None:
        super().__init__(404, reason)


class Conflict(KubeError):
    def __init__(self, reason: str = "conflict") -> None:
        super().__init__(409, reason)


class Invalid(KubeError):
    def __init__(self, reason: str = "invalid") -> None:
        super().__init__(422, reason)


class Kube(Protocol):
    def create_pod(self, ns: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def delete_pod(self, ns: str, name: str, uid: str | None = None, grace_s: int | None = None) -> None: ...
    def patch_pod(self, ns: str, name: str, patch: dict[str, Any]) -> dict[str, Any]: ...
    def resize_pod(self, ns: str, name: str, patch: dict[str, Any]) -> dict[str, Any]: ...
    def patch_livesource_status(self, ns: str, name: str, status: dict[str, Any]) -> dict[str, Any]: ...
    def patch_rollout_status(self, ns: str, name: str, status: dict[str, Any]) -> dict[str, Any]: ...
    def create_event(self, ns: str, body: dict[str, Any]) -> None: ...
    def create_secret(self, ns: str, body: dict[str, Any]) -> None: ...
    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None: ...
    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def list_pod_metrics(self, ns: str) -> list[dict[str, Any]]: ...
    def list_livesources(self, ns: str) -> list[dict[str, Any]]: ...
    def list_pods(self, ns: str, selector: str) -> list[dict[str, Any]]: ...
    def list_nodes(self) -> list[dict[str, Any]]: ...
    def get_rollout(self, ns: str, name: str) -> dict[str, Any] | None: ...


MERGE = "application/merge-patch+json"
STRATEGIC = "application/strategic-merge-patch+json"


class KubeApi:
    """The real thing on the official `kubernetes` client (in-cluster config; kubeconfig for a local run)."""

    def __init__(self, qps: float = 50.0, burst: int = 100) -> None:
        from kubernetes import client, config
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        configuration = client.Configuration.get_default_copy()
        configuration.connection_pool_maxsize = 32
        self._client = client
        self.api = client.ApiClient(configuration)
        self.core = client.CoreV1Api(self.api)
        self.custom = client.CustomObjectsApi(self.api)
        self.coord = client.CoordinationV1Api(self.api)
        self.events = client.EventsV1Api(self.api)
        from .limiter import TokenBucket
        self._bucket = TokenBucket(qps, burst)

    @staticmethod
    def _wrap(exc: Exception) -> KubeError:
        status = getattr(exc, "status", 0) or 0
        reason = getattr(exc, "reason", "") or ""
        body = getattr(exc, "body", "") or ""
        if status == 404:
            return NotFound(reason)
        if status == 409:
            return Conflict(reason)
        if status == 422:
            return Invalid(str(body)[:1500] or reason)
        return KubeError(status, reason)

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        import time
        from kubernetes.client.rest import ApiException
        while not self._bucket.try_acquire():                  # client-side QPS 50 / burst 100 (design 6)
            time.sleep(min(0.05, self._bucket.wait_time()))
        try:
            return fn(*args, **kwargs)
        except ApiException as exc:
            raise self._wrap(exc) from None

    def _plain(self, obj: Any) -> dict[str, Any]:
        return self.api.sanitize_for_serialization(obj)

    # ---- pods
    def create_pod(self, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._plain(self._call(self.core.create_namespaced_pod, ns, body, field_manager="source-controller"))

    def delete_pod(self, ns: str, name: str, uid: str | None = None, grace_s: int | None = None) -> None:
        options = self._client.V1DeleteOptions(grace_period_seconds=grace_s,
                                               preconditions=self._client.V1Preconditions(uid=uid) if uid else None)
        try:
            self._call(self.core.delete_namespaced_pod, name, ns, body=options)
        except NotFound:
            pass

    def patch_pod(self, ns: str, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        return self._plain(self._call(self.core.patch_namespaced_pod, name, ns, patch, field_manager="source-controller",
                                      _content_type=MERGE))

    def resize_pod(self, ns: str, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        """PATCH pods/<name>/resize (strategic merge keyed by container name)."""
        return self._plain(self._call(self.core.patch_namespaced_pod_resize, name, ns, patch, field_manager="source-controller",
                                      _content_type=STRATEGIC))

    def list_pod_metrics(self, ns: str) -> list[dict[str, Any]]:
        try:
            data = self._call(self.custom.list_namespaced_custom_object, "metrics.k8s.io", "v1beta1", ns, "pods")
        except KubeError:
            return []
        return data.get("items", [])

    # ---- the passphrase of an input test (owned by its pod; never read back)
    def create_secret(self, ns: str, body: dict[str, Any]) -> None:
        self._call(self.core.create_namespaced_secret, ns, body, field_manager="source-controller")

    # ---- one-time priming of the caches (the watch then keeps them current)
    def list_livesources(self, ns: str) -> list[dict[str, Any]]:
        return self._call(self.custom.list_namespaced_custom_object, "streaminsight.io", "v1alpha1", ns, "livesources").get("items", [])

    def list_pods(self, ns: str, selector: str) -> list[dict[str, Any]]:
        return self._plain(self._call(self.core.list_namespaced_pod, ns, label_selector=selector)).get("items", [])

    def list_nodes(self) -> list[dict[str, Any]]:
        return self._plain(self._call(self.core.list_node)).get("items", [])

    def get_rollout(self, ns: str, name: str) -> dict[str, Any] | None:
        try:
            return self._call(self.custom.get_namespaced_custom_object, "streaminsight.io", "v1alpha1", ns, "proberollouts", name)
        except NotFound:
            return None

    # ---- custom resources
    def patch_livesource_status(self, ns: str, name: str, status: dict[str, Any]) -> dict[str, Any]:
        return self._call(self.custom.patch_namespaced_custom_object_status, "streaminsight.io", "v1alpha1", ns, "livesources", name,
                          {"status": status}, field_manager="source-controller", _content_type=MERGE)

    def patch_rollout_status(self, ns: str, name: str, status: dict[str, Any]) -> dict[str, Any]:
        return self._call(self.custom.patch_namespaced_custom_object_status, "streaminsight.io", "v1alpha1", ns, "proberollouts", name,
                          {"status": status}, field_manager="source-controller", _content_type=MERGE)

    # ---- events.k8s.io
    def create_event(self, ns: str, body: dict[str, Any]) -> None:
        self._call(self.events.create_namespaced_event, ns, body)

    # ---- leases
    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None:
        try:
            return self._plain(self._call(self.coord.read_namespaced_lease, name, ns))
        except NotFound:
            return None

    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._plain(self._call(self.coord.create_namespaced_lease, ns, body))

    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]:
        return self._plain(self._call(self.coord.replace_namespaced_lease, name, ns, body))
