"""Read-only Kubernetes access: list and watch LiveSources. The gateway's Role grants get/list/watch on livesources and nothing else.

Exercised against a real API server only by the cluster tester (gates T0, G7); the unit tests use tests/fake_kube.py."""
from __future__ import annotations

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
    def watch_livesources(self, ns: str, resource_version: str, timeout_s: float) -> Iterator[tuple[str, dict[str, Any]]]: ...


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

    def list_livesources(self, ns: str) -> tuple[list[dict[str, Any]], str]:
        data = self._call(self.custom.list_namespaced_custom_object, GROUP, VERSION, ns, PLURAL)
        return data.get("items", []), data["metadata"]["resourceVersion"]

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
