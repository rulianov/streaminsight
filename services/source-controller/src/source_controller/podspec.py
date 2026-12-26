"""Classification and pod rendering (design 3). The template and the variants are the cycle 12 files, unchanged:
`deploy/probe-worker/pod-template.yaml` and `pod-variants.yaml` (copied into the image by prepare-context.sh), so a probe sees the same
annotations, env and mounts whether the cycle 12 fixture or this operator created it. What the operator adds on top is listed in `render`.
"""
from __future__ import annotations

import copy
import hashlib
import json
from ipaddress import IPv4Address, ip_address
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit, urlunsplit

import yaml

from . import consts as C
from .model import Model, Resources, disk_ring_size_mib
from .quantity import fmt_mem

MAX_POD_NAME = 60
MBB_SUFFIX = "-b"


class Refused(Exception):
    """The spec cannot run on a probe (reason is shown in ConfigValid / status.reason). Never a value, only field names and classes."""

    def __init__(self, message: str, reason: str = "Unsupported") -> None:
        super().__init__(message)
        self.reason = reason


def classify(spec: Mapping[str, Any], test_inputs: bool = False) -> str:
    """udp/rtp Class D with an interface -> multicast-host; srt/rist caller -> cni; srt/rist listener and unicast UDP -> listener-host.
    `file://` (cycle 14 loopback test input, probe-worker PROBE_TEST_INPUTS=1) -> cni, only with `test_inputs`; otherwise refused with reason TestInputDisabled."""
    url = urlsplit(str(spec.get("url", "")))
    scheme = url.scheme.lower()
    if scheme == "file":
        if not test_inputs:
            raise Refused("file:// inputs are test inputs and config.testInputs is false", "TestInputDisabled")
        if not url.path.startswith("/") or url.netloc:
            raise Refused("file:// input needs an absolute path and no host")
        return C.CLASS_CNI
    mode = (spec.get("link") or {}).get("mode", "caller")
    if scheme in ("udp", "rtp"):
        try:
            address = ip_address(url.hostname or "")
        except ValueError:
            raise Refused("udp input without an IPv4 literal host") from None
        if not isinstance(address, IPv4Address):
            raise Refused("udp input without an IPv4 literal host")
        if address.is_multicast:
            if not spec.get("interface"):
                raise Refused("multicast input without an interface")
            return C.CLASS_MULTICAST
        return C.CLASS_LISTENER
    if scheme in ("srt", "rist"):
        return C.CLASS_LISTENER if mode == "listener" else C.CLASS_CNI
    raise Refused(f"unsupported scheme {scheme!r}")


def source_key(source_id: str) -> str:
    return hashlib.sha256(source_id.encode()).hexdigest()[:10]


def pod_name(cr_name: str, slot: int = 0) -> str:
    name = f"probe-{cr_name}" + (MBB_SUFFIX if slot else "")
    if len(name) > MAX_POD_NAME + 2:
        raise Refused("pod name would exceed 62 characters")
    return name


def slot_of(name: str) -> int:
    return 1 if name.endswith(MBB_SUFFIX) else 0


def with_port(url: str, port: int) -> str:
    parts = urlsplit(url)
    host = parts.hostname or ""
    host = f"[{host}]" if ":" in host else host
    return urlunsplit((parts.scheme, f"{host}:{port}", parts.path, parts.query, parts.fragment))


def spec_json(spec: Mapping[str, Any]) -> str:
    return json.dumps(spec, separators=(",", ":"), sort_keys=True)


def template_hash(spec: Mapping[str, Any], probe_class: str, record: bool) -> str:
    """Everything that, when edited, must replace the pod: the spec without `position` (patched in place), the class, who is the record."""
    body = {k: v for k, v in spec.items() if k != "position"}
    return hashlib.sha256(json.dumps({"spec": body, "class": probe_class, "record": record}, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()[:16]


def _fill(node: Any, mapping: Mapping[str, str]) -> Any:
    if isinstance(node, dict):
        return {k: _fill(v, mapping) for k, v in node.items()}
    if isinstance(node, list):
        return [_fill(v, mapping) for v in node]
    if isinstance(node, str) and node.startswith("@") and node.endswith("@") and node in mapping:
        return mapping[node]
    return node


class Templates:
    def __init__(self, directory: str | Path) -> None:
        self.dir = Path(directory)
        self.template = yaml.safe_load((self.dir / "pod-template.yaml").read_text())
        self.variants = yaml.safe_load((self.dir / "pod-variants.yaml").read_text())
        digest = hashlib.sha256()
        for name in ("pod-template.yaml", "pod-variants.yaml"):
            digest.update((self.dir / name).read_bytes())
        self.rev = digest.hexdigest()[:12]               # a changed template is an image-like (paced) change, not a spec edit

    @staticmethod
    def default_dir() -> Path:
        return Path(__file__).resolve().parents[4] / "deploy" / "probe-worker"


class PodBuilder:
    def __init__(self, templates: Templates, model: Model, namespace: str = "streaminsight-ingest", apparmor_unconfined: bool = True,
                 termination_grace_s: int = 90, test_inputs: bool = False) -> None:
        self.templates, self.model, self.namespace = templates, model, namespace
        self.test_inputs = test_inputs
        self.apparmor_unconfined, self.termination_grace_s = apparmor_unconfined, termination_grace_s

    def render(self, cr: Mapping[str, Any], *, image: str, version: str, resources: Resources, sized_mbps: int, basis: str,
               active: bool, record: bool, slot: int = 0, listen: tuple[str, int] | None = None,
               extra_annotations: Mapping[str, str] | None = None) -> dict[str, Any]:
        """Template + variants (as tests/cycle12/fixture/fixture.py) plus: label managed-by / cr instead of `fixture`, controller ownerReference,
        resizePolicy NotRequired for cpu and memory, PROBE_SHADOW / PROBE_ACTIVE env, the `active` file in the config projection, the
        operator annotations, and for listener-host the allocated node and port."""
        spec, meta = cr["spec"], cr["metadata"]
        probe_class = classify(spec, self.test_inputs)
        disk = spec.get("ringBuffer") == "disk"
        pod_spec_doc: dict[str, Any] = dict(spec)
        if probe_class == C.CLASS_LISTENER:
            if listen is None:
                raise Refused("listener-host needs an allocated node and port")
            pod_spec_doc["url"] = with_port(spec["url"], listen[1])           # the pod-local copy carries the allocated port
        mapping = {
            "@NAME@": pod_name(meta["name"], slot), "@CR_NAME@": meta["name"], "@CR_UID@": meta.get("uid", ""),
            "@SOURCE_KEY@": source_key(spec["sourceId"]), "@CLASS@": probe_class, "@VERSION@": version, "@IMAGE@": image,
            "@GENERATION@": str(meta.get("generation", 1)), "@SPEC_JSON@": spec_json(pod_spec_doc), "@CPU@": f"{resources.cpu_m}m",
            "@MEM_REQUEST@": fmt_mem(resources.request), "@MEM_LIMIT@": fmt_mem(resources.limit),
        }
        pod = _fill(copy.deepcopy(self.templates.template), mapping)
        pod["metadata"]["labels"].pop("streaminsight.io/fixture", None)
        pod["metadata"]["labels"].update({C.L_MANAGED_BY: C.MANAGED_BY, C.L_CR: meta["name"]})
        pod["metadata"]["ownerReferences"] = [{"apiVersion": C.API_VERSION, "kind": C.KIND, "name": meta["name"], "uid": meta.get("uid", ""),
                                               "controller": True, "blockOwnerDeletion": True}]
        pod["metadata"]["annotations"].update({
            C.A_TEMPLATE_HASH: template_hash(spec, probe_class, record), C.A_SIZED_BPS: str(sized_mbps * 1_000_000), C.A_SIZED_BASIS: basis,
            C.A_ACTIVE: "true" if active else "false", C.A_TEMPLATE_REV: self.templates.rev, C.A_MODEL_VERSION: self.model.version,
        })
        pod["metadata"]["annotations"].update(extra_annotations or {})
        pspec = pod["spec"]
        pspec["terminationGracePeriodSeconds"] = self.termination_grace_s
        if not self.apparmor_unconfined:
            pspec["securityContext"].pop("appArmorProfile", None)
        main = pspec["containers"][0]
        main["resizePolicy"] = [{"resourceName": "cpu", "restartPolicy": "NotRequired"}, {"resourceName": "memory", "restartPolicy": "NotRequired"}]
        main["env"] = list(main["env"]) + [{"name": "PROBE_SHADOW", "value": "false" if record else "true"},
                                           {"name": "PROBE_ACTIVE", "value": "true" if active else "false"}]
        config = next(v for v in pspec["volumes"] if v["name"] == "config")
        config["projected"]["sources"][0]["downwardAPI"]["items"] += [
            {"path": path, "fieldRef": {"fieldPath": f"metadata.annotations['{annotation}']"}}
            for path, annotation in (("active", C.A_ACTIVE), ("content", C.A_CONTENT), ("expected", C.A_EXPECTED))]
        extra = self.templates.variants
        if probe_class == C.CLASS_MULTICAST:
            pspec.update(_fill(copy.deepcopy(extra["multicast-host"]), {"@INTERFACE@": spec["interface"]})["podSpec"])
        elif probe_class == C.CLASS_LISTENER:
            node, port = listen                                           # type: ignore[misc]
            pspec.update({"hostNetwork": True, "dnsPolicy": "ClusterFirstWithHostNet",
                          "nodeSelector": {"kubernetes.io/hostname": node, "streaminsight.io/listener": "true"}})
            main["ports"] = [{"containerPort": port, "protocol": "UDP"}]    # hostNetwork: becomes a hostPort, the scheduler's NodePorts filter refuses a clash
            pod["metadata"]["annotations"][C.A_LISTEN_PORT] = str(port)
        if disk:
            patch = _fill(copy.deepcopy(extra["disk-ring"]), {"@RING_SIZE@": f"{disk_ring_size_mib(spec, sized_mbps, self.model)}Mi"})
            pspec["volumes"] += patch["volumes"]
            main["volumeMounts"] += patch["volumeMounts"]
        secret = ((spec.get("link") or {}).get("passphraseSecretRef") or {}).get("name")
        if secret:
            patch = _fill(copy.deepcopy(extra["passphrase"]), {"@SECRET_NAME@": secret})
            config["projected"]["sources"] += patch["projectedSources"]
        return pod
