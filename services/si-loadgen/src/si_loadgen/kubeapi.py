"""A minimal in-cluster Kubernetes API client (stdlib only: urllib + the ServiceAccount token). No kubeconfig is ever read.

Only what the bench needs: list / get / create / patch / delete with label selectors, a streaming watch, and the raw GET used for /metrics and /readyz.
`BenchGuardKube` wraps it with the one rule that matters for safety: every mutating call is refused unless the target namespace is one of the two bench
namespaces and (for create) the object carries `streaminsight.io/bench=c14`; deletes by selector always add that label to the selector.
"""
from __future__ import annotations

import json
import os
import ssl
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Iterator

from . import BENCH_LABEL, BENCH_NAMESPACES, BENCH_VALUE

SA_DIR = "/var/run/secrets/kubernetes.io/serviceaccount"


class KubeError(Exception):
    def __init__(self, status: int, message: str) -> None:
        super().__init__(f"HTTP {status}: {message[:300]}")
        self.status = status


class Refused(Exception):
    """A mutating call outside the bench scope was refused before it was sent."""


class KubeApi:
    def __init__(self, host: str | None = None, token: str | None = None, ca_file: str | None = None, timeout: float = 30.0) -> None:
        if host is None:
            host = f"https://{os.environ.get('KUBERNETES_SERVICE_HOST', 'kubernetes.default.svc')}:{os.environ.get('KUBERNETES_SERVICE_PORT', '443')}"
        self.host, self.timeout = host.rstrip("/"), timeout
        self._token = token
        self.ctx = ssl.create_default_context(cafile=ca_file or (f"{SA_DIR}/ca.crt" if os.path.exists(f"{SA_DIR}/ca.crt") else None)) if host.startswith("https") else None

    @property
    def token(self) -> str:
        if self._token is not None:
            return self._token
        with open(f"{SA_DIR}/token") as handle:                 # re-read every call: the projected token rotates
            return handle.read().strip()

    def request(self, method: str, path: str, body: Any = None, query: dict[str, str] | None = None, content_type: str = "application/json",
                raw: bool = False, timeout: float | None = None) -> Any:
        url = self.host + path + ("?" + urllib.parse.urlencode(query) if query else "")
        data = None if body is None else (body if isinstance(body, bytes) else json.dumps(body).encode())
        req = urllib.request.Request(url, data=data, method=method, headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json",
                                                                             **({"Content-Type": content_type} if data is not None else {})})
        try:
            with urllib.request.urlopen(req, timeout=timeout or self.timeout, context=self.ctx) as resp:
                payload = resp.read()
        except urllib.error.HTTPError as exc:
            raise KubeError(exc.code, exc.read().decode("utf-8", "replace")) from None
        except (urllib.error.URLError, OSError) as exc:
            raise KubeError(0, str(exc)) from None
        if raw:
            return payload
        return json.loads(payload) if payload else {}

    def get(self, path: str, query: dict[str, str] | None = None) -> Any:
        return self.request("GET", path, query=query)

    def watch(self, path: str, query: dict[str, str] | None = None, timeout_s: int = 300) -> Iterator[dict[str, Any]]:
        q = {**(query or {}), "watch": "true", "timeoutSeconds": str(timeout_s), "allowWatchBookmarks": "true"}
        url = self.host + path + "?" + urllib.parse.urlencode(q)
        req = urllib.request.Request(url, headers={"Authorization": f"Bearer {self.token}", "Accept": "application/json"})
        with urllib.request.urlopen(req, timeout=timeout_s + 10, context=self.ctx) as resp:
            for line in resp:
                line = line.strip()
                if line:
                    yield json.loads(line)

    # ---- path helpers
    @staticmethod
    def ns_path(kind: str, ns: str, name: str | None = None) -> str:
        base = {"pods": "/api/v1", "configmaps": "/api/v1", "services": "/api/v1", "persistentvolumeclaims": "/api/v1", "events": "/api/v1",
                "deployments": "/apis/apps/v1", "statefulsets": "/apis/apps/v1", "jobs": "/apis/batch/v1", "cronjobs": "/apis/batch/v1",
                "livesources": "/apis/streaminsight.io/v1alpha1", "proberollouts": "/apis/streaminsight.io/v1alpha1", "networkpolicies": "/apis/networking.k8s.io/v1"}[kind]
        return f"{base}/namespaces/{ns}/{kind}" + (f"/{name}" if name else "")

    def list(self, kind: str, ns: str, selector: str = "", limit: int = 0) -> list[dict[str, Any]]:
        items: list[dict[str, Any]] = []
        query = {"labelSelector": selector} if selector else {}
        while True:
            q = dict(query)
            if limit:
                q["limit"] = str(limit)
            doc = self.get(self.ns_path(kind, ns), q)
            items += doc.get("items", [])
            token = (doc.get("metadata") or {}).get("continue")
            if not token:
                return items
            query["continue"] = token


class BenchGuardKube:
    """Mutations only inside the bench namespaces, only on objects labelled streaminsight.io/bench=c14."""

    def __init__(self, api: Any) -> None:
        self.api = api

    @staticmethod
    def _check_ns(ns: str) -> None:
        if ns not in BENCH_NAMESPACES:
            raise Refused(f"namespace {ns!r} is not a bench namespace")

    def create(self, kind: str, ns: str, body: dict[str, Any]) -> dict[str, Any]:
        self._check_ns(ns)
        labels = (body.get("metadata") or {}).get("labels") or {}
        if labels.get(BENCH_LABEL) != BENCH_VALUE:
            raise Refused(f"refusing to create an object without {BENCH_LABEL}={BENCH_VALUE}")
        return self.api.request("POST", self.api.ns_path(kind, ns), body)

    def patch(self, kind: str, ns: str, name: str, patch: dict[str, Any]) -> dict[str, Any]:
        self._check_ns(ns)
        obj = self.api.get(self.api.ns_path(kind, ns, name))
        if ((obj.get("metadata") or {}).get("labels") or {}).get(BENCH_LABEL) != BENCH_VALUE:
            raise Refused(f"{kind}/{name} is not labelled {BENCH_LABEL}={BENCH_VALUE}")
        return self.api.request("PATCH", self.api.ns_path(kind, ns, name), patch, content_type="application/merge-patch+json")

    def delete(self, kind: str, ns: str, name: str, grace_s: int = 5) -> None:
        self._check_ns(ns)
        obj = self.api.get(self.api.ns_path(kind, ns, name))
        if ((obj.get("metadata") or {}).get("labels") or {}).get(BENCH_LABEL) != BENCH_VALUE:
            raise Refused(f"{kind}/{name} is not labelled {BENCH_LABEL}={BENCH_VALUE}")
        self.api.request("DELETE", self.api.ns_path(kind, ns, name), {"gracePeriodSeconds": grace_s, "propagationPolicy": "Background"})

    def list(self, kind: str, ns: str, selector: str = "") -> list[dict[str, Any]]:
        self._check_ns(ns)
        sel = f"{BENCH_LABEL}={BENCH_VALUE}" + (f",{selector}" if selector else "")
        return self.api.list(kind, ns, sel)

    def delete_all(self, kind: str, ns: str, selector: str = "", per_second: float = 50.0, grace_s: int = 5) -> int:
        """Delete every labelled object of `kind` (the selector always includes the bench label), paced."""
        self._check_ns(ns)
        n = 0
        for obj in self.list(kind, ns, selector):
            try:
                self.api.request("DELETE", self.api.ns_path(kind, ns, obj["metadata"]["name"]), {"gracePeriodSeconds": grace_s, "propagationPolicy": "Background"})
                n += 1
            except KubeError as exc:
                if exc.status != 404:
                    raise
            time.sleep(1.0 / per_second)
        return n
