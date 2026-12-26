"""Black, frozen and silent checks (2.4.0): from the LiveSource's channel settings to the pod annotation the probe reads.

The settings annotation is written by source-registry (streamscope/channel_settings.py). Only the keys of `content` are copied to the pod:
never the contacts or anything else of that document. The probe validates the values again (streamscope/content_check.py).
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from . import consts as C

KEYS = ("enabled", "black_s", "frozen_s", "silent_s")
QUIET_KEYS = ("checks", "days", "from", "to")
NO_MEMORY = "the node has no memory left for the check"


def limit_reason(limit: int) -> str:
    return f"the trial checks at most {limit} channels at once"


def wanted(cr: Mapping[str, Any]) -> dict[str, Any] | None:
    """The `content` settings of a LiveSource with the check switched on, else None."""
    text = ((cr.get("metadata") or {}).get("annotations") or {}).get(C.A_SETTINGS)
    try:
        content = json.loads(text)["content"]
        if content.get("enabled") is not True:
            return None
        out = {key: content[key] for key in KEYS if isinstance(content.get(key), (bool, int))}
        quiet = content.get("quiet")
        out["quiet"] = [{key: item[key] for key in QUIET_KEYS if key in item} for item in quiet if isinstance(item, dict)] \
            if isinstance(quiet, list) else []
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return out


def annotation(content: Mapping[str, Any], zone: str, blocked: str | None) -> str:
    return json.dumps({"v": 1, **content, "tz": zone, "blocked": blocked}, separators=(",", ":"), sort_keys=True)


def holds_slot(value: str | None, limit_text: str) -> bool:
    """A pod annotation of a channel that is being checked (not one that waits for the trial limit)."""
    try:
        return json.loads(value)["blocked"] != limit_text
    except (TypeError, ValueError, KeyError):
        return False


def admit(candidates: list[tuple[str, bool]], limit: int) -> set[str]:
    """`candidates` = (name, holds a slot) in channel order; those holding one keep it."""
    return {name for name, _ in sorted(candidates, key=lambda item: not item[1])[:max(limit, 0)]}
