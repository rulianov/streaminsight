"""Kubernetes access behind a small synchronous interface (tests use tests/fakes.FakeKube). Allowed by the chart's Roles (design 8):
Leases (get/create/update), LiveSources of the ingest namespace (get/list/watch) and ONE Secret by name (get/update/patch). No list/watch of Secrets."""
from __future__ import annotations

import base64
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
    def read_secret(self, ns: str, name: str) -> tuple[dict[str, str], str]: ...
    def replace_secret(self, ns: str, name: str, data: dict[str, str], resource_version: str) -> str: ...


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
        self._client = client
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

    # ---- LiveSources (read only)
    def list_livesources(self, ns: str) -> list[dict[str, Any]]:
        return self._call(self.custom.list_namespaced_custom_object, "streaminsight.io", "v1alpha1", ns, "livesources").get("items", [])

    # ---- the webhook Secret (one name)
    def read_secret(self, ns: str, name: str) -> tuple[dict[str, str], str]:
        secret = self._plain(self._call(self.core.read_namespaced_secret, name, ns))
        data = {k: base64.b64decode(v).decode() for k, v in (secret.get("data") or {}).items()}
        return data, secret["metadata"]["resourceVersion"]

    def replace_secret(self, ns: str, name: str, data: dict[str, str], resource_version: str) -> str:
        """Compare-and-swap through metadata.resourceVersion (409 = somebody else wrote)."""
        body = {"apiVersion": "v1", "kind": "Secret", "metadata": {"name": name, "namespace": ns, "resourceVersion": resource_version,
                                                                     "labels": {"app.kubernetes.io/part-of": "streaminsight"}},
                "type": "Opaque", "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}}
        out = self._plain(self._call(self.core.replace_namespaced_secret, name, ns, body))
        return out["metadata"]["resourceVersion"]
