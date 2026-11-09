"""Environment configuration (env `NA_*`, design 3.1). One process, no database, no Kubernetes API."""
from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass

DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"
DEFAULT_NIC_EXCLUDE = r"^(lo|veth.*|cni.*|flannel.*|cali.*|vxlan.*|tunl.*|kube-ipvs.*|docker.*)$"


def _version() -> str:
    try:
        from importlib.metadata import version
        return version("node-agent")
    except Exception:                                              # noqa: BLE001
        return "0"


@dataclass(frozen=True)
class Config:
    node_name: str
    nats_url: str
    bucket: str
    interval_s: float
    http_port: int
    nic_include: str
    nic_exclude: str
    cgroup_root: str
    proc_root: str
    sys_root: str
    node_disks: tuple[tuple[str, str, str], ...]       # (label, mount path inside the container, logical path shown in the report)
    max_pods: int
    stale_s: float
    version: str

    @staticmethod
    def from_env(env: dict[str, str] | None = None) -> "Config":
        e = os.environ if env is None else env
        node = e.get("NODE_NAME", "")
        if not node:
            raise ValueError("NODE_NAME is not set (downward API spec.nodeName)")
        interval = float(e.get("NA_INTERVAL_S", "5"))
        if not 1.0 <= interval <= 60.0:
            raise ValueError("NA_INTERVAL_S must be between 1 and 60")
        for key in ("NA_NIC_INCLUDE", "NA_NIC_EXCLUDE"):
            try:
                re.compile(e.get(key, ""))                          # fail at start on a bad regular expression
            except re.error as exc:
                raise ValueError(f"{key} is not a valid regular expression: {exc}") from None
        disks = []
        for item in json.loads(e.get("NA_NODE_DISKS") or "[]"):
            label, mount = str(item["label"]), str(item["mount"])
            disks.append((label, mount, str(item.get("display") or f"node:{item.get('hostPath', mount)}")))
        return Config(
            node_name=node,
            nats_url=e["NA_NATS_URL"] if "NA_NATS_URL" in e else DEFAULT_NATS_URL,
            bucket=e.get("NA_KV_BUCKET", "NODE_STATE"),
            interval_s=interval,
            http_port=int(e.get("NA_HTTP_PORT", "9479")),
            nic_include=e.get("NA_NIC_INCLUDE", ""),
            nic_exclude=e["NA_NIC_EXCLUDE"] if "NA_NIC_EXCLUDE" in e else DEFAULT_NIC_EXCLUDE,
            cgroup_root=e.get("NA_POD_CGROUP_ROOT", "/host/cgroup"),
            proc_root=e.get("NA_PROC_ROOT", "/proc"),
            sys_root=e.get("NA_SYS_ROOT", "/sys"),
            node_disks=tuple(disks),
            max_pods=int(e.get("NA_MAX_PODS", "1000")),
            stale_s=float(e.get("NA_STALE_S", "20")),
            version=e.get("NA_VERSION") or _version(),
        )


def node_key(name: str) -> str:
    """KV keys are subject tokens: every character outside [-_a-zA-Z0-9] becomes `_` (node names may contain dots)."""
    return re.sub(r"[^-_a-zA-Z0-9]", "_", name)
