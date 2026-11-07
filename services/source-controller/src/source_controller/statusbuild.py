"""LiveSource.status computation and merge-patch diff (design 2). Pure: the reconciler decides WHAT is true, this module shapes it, keeps
`lastTransitionTime` only on a status change, quantizes `measured`, and produces the smallest merge patch (None when nothing differs)."""
from __future__ import annotations

import copy
from typing import Any, Mapping

from . import consts as C
from .model import bucket_mbps, Model
from .podview import iso

Cond = tuple[str, str, str, str]          # (type, "True"|"False"|"Unknown", reason, message)


def conditions(prev: list[dict[str, Any]] | None, items: list[Cond], now: float) -> list[dict[str, Any]]:
    old = {c.get("type"): c for c in prev or []}
    out = []
    for ctype, status, reason, message in items:
        before = old.get(ctype)
        stamp = before["lastTransitionTime"] if before and before.get("status") == status and before.get("lastTransitionTime") else iso(now)
        entry = {"type": ctype, "status": status, "reason": reason, "lastTransitionTime": stamp}
        if message:
            entry["message"] = message[:1000]
        out.append(entry)
    return out


def quantize_measured(prev: Mapping[str, Any] | None, new: dict[str, Any], model: Model) -> dict[str, Any]:
    """Rewrite `measured` only when the 5 Mb/s bucket of the bitrate or of the peak changes (a steady source writes a few times per day)."""
    if not prev:
        return new
    try:
        same = (bucket_mbps(prev["bitrateBps"], model) == bucket_mbps(new["bitrateBps"], model)
                and bucket_mbps(prev["peakBitrateBps"], model) == bucket_mbps(new["peakBitrateBps"], model))
    except (KeyError, TypeError):
        same = False
    return dict(prev) if same else new


def merge_diff(prev: Mapping[str, Any] | None, new: Mapping[str, Any], depth: int = 0) -> dict[str, Any]:
    """JSON merge patch that turns `prev` into `new`: changed keys, None for removed ones (one nesting level of objects is compared
    key by key; lists and deeper values are replaced whole). Empty dict = no write needed."""
    prev = prev or {}
    patch: dict[str, Any] = {}
    for key, value in new.items():
        old = prev.get(key)
        if old == value:
            continue
        if isinstance(value, dict) and isinstance(old, dict) and depth < 1:
            sub = merge_diff(old, value, depth + 1)
            if sub:
                patch[key] = sub
        else:
            patch[key] = copy.deepcopy(value)
    for key in prev:
        if key not in new:
            patch[key] = None
    return patch
