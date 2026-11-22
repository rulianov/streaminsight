"""Minimal in-cluster Kubernetes client (stdlib urllib): two Secrets by name (CAS on resourceVersion) and the scale of
the upload-server Deployments. The chart's Role allows exactly this (deploy/media-ingest/templates/rbac.yaml)."""
from __future__ import annotations

import base64
import json
import ssl
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any, Protocol

SA = Path("/var/run/secrets/kubernetes.io/serviceaccount")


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
    def read_secret(self, ns: str, name: str) -> tuple[dict[str, str], str]: ...
    def replace_secret(self, ns: str, name: str, data: dict[str, str], resource_version: str) -> str: ...
    def get_replicas(self, ns: str, deployment: str) -> tuple[int, int]: ...
    def set_replicas(self, ns: str, deployment: str, replicas: int) -> None: ...


class KubeApi:
    def __init__(self, host: str = "https://kubernetes.default.svc", sa: Path = SA) -> None:
        self.host = host
        self.token_file = sa / "token"
        self.context = ssl.create_default_context(cafile=str(sa / "ca.crt"))

    def _call(self, method: str, path: str, body: Any = None, content_type: str = "application/json") -> Any:
        data = json.dumps(body).encode() if body is not None else None
        request = urllib.request.Request(self.host + path, data=data, method=method, headers={
            "Authorization": "Bearer " + self.token_file.read_text().strip(), "Accept": "application/json",
            "Content-Type": content_type})
        try:
            with urllib.request.urlopen(request, context=self.context, timeout=15) as response:
                return json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            if exc.code == 404:
                raise NotFound() from None
            if exc.code == 409:
                raise Conflict() from None
            raise KubeError(exc.code, exc.reason) from None

    def read_secret(self, ns: str, name: str) -> tuple[dict[str, str], str]:
        secret = self._call("GET", f"/api/v1/namespaces/{ns}/secrets/{name}")
        data = {k: base64.b64decode(v).decode() for k, v in (secret.get("data") or {}).items()}
        return data, secret["metadata"]["resourceVersion"]

    def replace_secret(self, ns: str, name: str, data: dict[str, str], resource_version: str) -> str:
        body = {"apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                "metadata": {"name": name, "namespace": ns, "resourceVersion": resource_version,
                             "labels": {"app.kubernetes.io/part-of": "streaminsight"}},
                "data": {k: base64.b64encode(v.encode()).decode() for k, v in data.items()}}
        return self._call("PUT", f"/api/v1/namespaces/{ns}/secrets/{name}", body)["metadata"]["resourceVersion"]

    def get_replicas(self, ns: str, deployment: str) -> tuple[int, int]:
        scale = self._call("GET", f"/apis/apps/v1/namespaces/{ns}/deployments/{deployment}/scale")
        return int(scale.get("spec", {}).get("replicas") or 0), int(scale.get("status", {}).get("replicas") or 0)

    def set_replicas(self, ns: str, deployment: str, replicas: int) -> None:
        self._call("PATCH", f"/apis/apps/v1/namespaces/{ns}/deployments/{deployment}/scale",
                   {"spec": {"replicas": replicas}}, "application/merge-patch+json")


class SecretMap:
    """One Secret as {key: value}; update() is compare-and-swap on resourceVersion, retried on a lost race."""

    def __init__(self, kube: Kube, ns: str, name: str) -> None:
        self.kube, self.ns, self.name = kube, ns, name

    def read(self) -> dict[str, str]:
        try:
            return self.kube.read_secret(self.ns, self.name)[0]
        except NotFound:
            return {}

    def update(self, changes: dict[str, str | None], attempts: int = 3) -> None:
        for attempt in range(attempts):
            data, rv = self.kube.read_secret(self.ns, self.name)
            merged = {k: v for k, v in data.items() if changes.get(k, v) is not None}
            merged.update({k: v for k, v in changes.items() if v is not None})
            if merged == data:
                return
            try:
                self.kube.replace_secret(self.ns, self.name, merged, rv)
                return
            except Conflict:
                if attempt == attempts - 1:
                    raise
