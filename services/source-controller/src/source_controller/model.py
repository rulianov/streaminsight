"""The sizing model (design 4.1, refit constants of archive/cycles-0-25:docs/cycle12-shadow-final.md section 5). Pure functions, no I/O.

    mbps            = bucket(bitrate)            5 Mb/s steps with 2 % slack: 20.0015 Mb/s -> 20, 38.2 -> 40
    CPU request     = 75 m + 9 m x mbps          no CPU limit (plan 5.4)
    memory request  = 75 Mi + 1.06 x ring + 10 Mi x tool        ring = captureSeconds x mbps / 8 MiB (disk ring: / 13.6)
    memory limit    = request + 512 Mi           256 kernel receive queue + 256 thumbnail decode: seconds-long bursts a resize cannot beat

The supervisor (34.7 MiB) and its resource tracker (13.3 MiB) are inside the 75 Mi intercept (user decision 6: kept in this cycle).
`Model.version` is stamped on `status.sizing.modelVersion`; changing any constant triggers a paced refit of every pod.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, replace
from typing import Any, Mapping
from urllib.parse import urlparse

from .quantity import GIB, MIB, fmt_cpu, fmt_mem

BASES = ("spec", "measured", "legacy", "default")


@dataclass(frozen=True)
class Model:
    version: str = "c13-1"
    cpuBaseMilli: float = 75.0
    cpuPerMbpsMilli: float = 9.0
    memoryBaseMiB: float = 75.0
    memoryRingFactor: float = 1.06
    memoryToolMiB: float = 10.0
    memorySupervisorMiB: float = 0.0          # folded into memoryBaseMiB by the refit; key kept for values.yaml podTemplate compatibility
    memoryLimitHeadroomMiB: float = 512.0
    defaultBitrateMbps: float = 20.0
    memoryContentMiB: float = 256.0           # 2.4.0: added to a probe whose picture and sound are checked (FFmpeg: 40-60 MB HD, 220 MB UHD)
    cpuContentMilli: float = 100.0            # measured 45-105 millicores, key frames only
    bucketMbps: float = 5.0
    bucketSlack: float = 0.02
    diskRingDivisor: float = 13.6

    @staticmethod
    def from_mapping(values: Mapping[str, Any] | None) -> "Model":
        known = {f for f in Model.__dataclass_fields__}
        values = {k: v for k, v in (values or {}).items() if k in known}
        base = Model()
        return replace(base, **{k: (str(v) if k == "version" else float(v)) for k, v in values.items()})


@dataclass(frozen=True)
class Resources:
    cpu_m: int
    request: int            # bytes
    limit: int              # bytes

    def as_k8s(self) -> dict[str, dict[str, str]]:
        return {"requests": {"cpu": fmt_cpu(self.cpu_m), "memory": fmt_mem(self.request)}, "limits": {"memory": fmt_mem(self.limit)}}


def bucket_mbps(bitrate_bps: float, model: Model = Model()) -> int:
    """Round UP to the bucket width, but forgive `bucketSlack` of a bucket (F-T5: 20.0015 Mb/s must not become 25)."""
    width = model.bucketMbps
    return int(width * max(1, math.ceil(bitrate_bps / 1e6 / width - model.bucketSlack)))


def is_tool(spec: Mapping[str, Any]) -> bool:
    return urlparse(str(spec.get("url", ""))).scheme.lower() in ("srt", "rist")


def ring_mib(spec: Mapping[str, Any], mbps: float, model: Model = Model()) -> float:
    seconds = int(spec.get("captureSeconds") or 60)
    ring = seconds * mbps / 8
    return ring / model.diskRingDivisor if spec.get("ringBuffer") == "disk" else ring


def resources_for(spec: Mapping[str, Any], mbps: float, model: Model = Model()) -> Resources:
    request_mib = (model.memoryBaseMiB + model.memoryRingFactor * ring_mib(spec, mbps, model)
                   + (model.memoryToolMiB if is_tool(spec) else 0.0) + model.memorySupervisorMiB)
    checked = bool(spec.get("contentCheck"))                   # set by the reconciler, not a spec field
    if checked:
        request_mib += model.memoryContentMiB
    request = math.ceil(round(request_mib, 6)) * MIB          # round first: 1.06 x 150 must not become 159.00000000000003 -> 160
    cpu = model.cpuBaseMilli + model.cpuPerMbpsMilli * mbps + (model.cpuContentMilli if checked else 0.0)
    return Resources(cpu_m=int(round(cpu)), request=request,
                     limit=request + int(model.memoryLimitHeadroomMiB) * MIB)


def disk_ring_size_mib(spec: Mapping[str, Any], mbps: float, model: Model = Model()) -> int:
    """emptyDir sizeLimit of a disk ring: 1.25 x (ring + one 4 s segment) + 64 MiB, as the cycle 12 fixture."""
    buffer_mib = int(spec.get("captureSeconds") or 60) * mbps / 8
    return math.ceil(1.25 * (buffer_mib + 4 * mbps / 8) + 64)


def basis_mbps(spec: Mapping[str, Any], measured_peak_bps: float | None, legacy_bps: float | None, model: Model = Model()) -> tuple[int, str]:
    """Bitrate basis for a NEW pod (design 4.2): spec value, else the measured peak of a previous pod, else legacy's current bitrate, else the default."""
    expected = float(spec.get("expectedBitrateBps") or 0)
    if expected > 0:
        return bucket_mbps(expected, model), "spec"
    if measured_peak_bps and measured_peak_bps > 0:
        return bucket_mbps(measured_peak_bps, model), "measured"
    if legacy_bps and legacy_bps > 0:
        return bucket_mbps(legacy_bps, model), "legacy"
    return bucket_mbps(model.defaultBitrateMbps * 1e6, model), "default"


def desired_resources(spec: Mapping[str, Any], sized_mbps: float, limit_floor: int, model: Model = Model(),
                      min_request: int = 0, cap_limit: int = 8 * GIB) -> tuple[Resources, bool]:
    """What the pod spec should say for a sized bucket. The limit never drops below `limit_floor` (the persisted safety/oom/no-shrink
    value); `min_request` is the 1.1 x working-set rule of a shrink. Returns (resources, capped): capped is True when the model or floor
    wanted more than `cap_limit` (MemoryCapReached)."""
    base = resources_for(spec, sized_mbps, model)
    wanted_limit = max(base.limit, limit_floor)
    limit = min(wanted_limit, cap_limit)
    request = min(max(base.request, min_request), limit)
    return Resources(base.cpu_m, request, limit), wanted_limit > cap_limit
