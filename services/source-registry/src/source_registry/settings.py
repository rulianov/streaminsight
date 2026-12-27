"""Channel settings on Kubernetes (streamscope/channel_settings.py): the LiveSource annotation `streaminsight.io/settings`.

Written by server-side apply under its own field manager and with the object's resourceVersion as precondition. An apply of the
input itself (api or follower, this version or an older one) removes only fields its own manager applied, so it keeps the annotation.
Every read asks the API server: with two replicas the informer cache may be a moment behind a save.
"""
from __future__ import annotations

from typing import Any

from streamscope import channel_settings as cs

from .crmap import API_VERSION, KIND, cr_name
from .informer import SourceCache
from .k8s import Conflict, Kube

ATTEMPTS = 3


class AnnotationSettings:
    def __init__(self, kube: Kube, namespace: str, cache: SourceCache) -> None:
        self.kube, self.ns, self.cache = kube, namespace, cache

    def _object(self, channel: str) -> dict[str, Any]:
        obj = self.kube.get_livesource(self.ns, cr_name(channel))
        if obj is None or (obj.get("spec") or {}).get("sourceId") != channel:
            raise cs.UnknownChannel(channel)
        return obj

    @staticmethod
    def _stored(obj: dict[str, Any]) -> tuple[int, dict[str, Any]]:
        return cs.decode((obj["metadata"].get("annotations") or {}).get(cs.ANNOTATION))

    def all(self) -> dict[str, dict[str, Any]]:
        """{id: settings} of every channel, from one list of the API server."""
        return {sid: self._stored(obj)[1] for obj in self.kube.list_livesources(self.ns)[0]
                if (sid := (obj.get("spec") or {}).get("sourceId"))}

    def get(self, channel: str) -> tuple[int, dict[str, Any]]:
        return self._stored(self._object(channel))

    def put(self, channel: str, revision: int, change: Any) -> tuple[int, dict[str, Any]]:
        for attempt in range(ATTEMPTS):
            obj = self._object(channel)
            current, settings = self._stored(obj)
            if current != revision:
                raise cs.Conflict(current, settings)
            settings = cs.merge(settings, change, channel)
            name = obj["metadata"]["name"]
            body = {"apiVersion": API_VERSION, "kind": KIND, "metadata": {
                "name": name, "namespace": self.ns, "resourceVersion": obj["metadata"]["resourceVersion"],
                "annotations": {cs.ANNOTATION: cs.encode(current + 1, settings)}}}
            try:
                self.cache.upsert(self.kube.apply_livesource(self.ns, name, body, cs.FIELD_MANAGER))
                return current + 1, settings
            except Conflict:                           # the object changed for another reason (status, an edit): read again
                if attempt == ATTEMPTS - 1:
                    raise
        raise AssertionError("unreachable")
