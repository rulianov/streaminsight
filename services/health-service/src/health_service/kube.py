"""Kubernetes access behind a small synchronous interface (tests use tests/fakes.FakeKube). Allowed by the chart's RBAC (design 13): Leases of its own
name (get/create/update), `pods` get/list/watch in each app namespace, `livesources` get/list/watch in the ingest namespace, `nodes` get/list/watch
(ClusterRole). NEVER `nodes/proxy`, `pods/exec`, Secrets, or any write on pods or LiveSources."""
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


class Kube(Protocol):
    def get_lease(self, ns: str, name: str) -> dict[str, Any] | None: ...
    def create_lease(self, ns: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def replace_lease(self, ns: str, name: str, body: dict[str, Any]) -> dict[str, Any]: ...
    def list_livesources(self, ns: str) -> list[dict[str, Any]]: ...
    def list_pods(self, ns: str) -> list[dict[str, Any]]: ...
    def list_nodes(self) -> list[dict[str, Any]]: ...


class KubeApi:
    """The real thing on the official `kubernetes` client (in-cluster config; kubeconfig for a local run)."""

    def __init__(self) -> None:
        from kubernetes import client, config
        try:
            config.load_incluster_config()
        except config.ConfigException:
            config.load_kube_config()
        configuration = client.Configuration.get_default_copy()
        configuration.connection_pool_maxsize = 8
        self.api = client.ApiClient(configuration)
        self.core = client.CoreV1Api(self.api)
        self.custom = client.CustomObjectsApi(self.api)
        self.coord = client.CoordinationV1Api(self.api)

    @staticmethod
    def _wrap(exc: Exception) -> KubeError:
        status = getattr(exc, "status", 0) or 0
        reason = getattr(exc, "reason", "") or ""
        if status == 404:
            return NotFound(reason)
        if status == 409:
            return Conflict(reason)
        return KubeError(status, reason)

    def _call(self, fn: Any, *args: Any, **kwargs: Any) -> Any:
        from kubernetes.client.rest import ApiException
        try:
            return fn(*args, **kwargs)
        except ApiException as exc:
            raise self._wrap(exc) from None

    def _plain(self, obj: Any) -> dict[str, Any]:
        return self.api.sanitize_for_serialization(obj)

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

    # ---- read only lists
    def list_livesources(self, ns: str) -> list[dict[str, Any]]:
        return self._call(self.custom.list_namespaced_custom_object, "streaminsight.io", "v1alpha1", ns, "livesources").get("items", [])

    def list_pods(self, ns: str) -> list[dict[str, Any]]:
        return [self._plain(p) for p in self._call(self.core.list_namespaced_pod, ns, limit=5000).items]

    def list_nodes(self) -> list[dict[str, Any]]:
        return [self._plain(n) for n in self._call(self.core.list_node).items]
