"""Black, frozen and silent checks and the expected content (2.4.0): from the LiveSource's channel settings to the pod annotations the
probe reads.

The settings annotation is written by source-registry (streamscope/channel_settings.py). Only the known keys of `content` and `expected` are
copied to the pod: never the contacts or anything else of that document. The probe validates the values again (streamscope/content_check.py,
streamscope/expected_content.py). `expected` has an annotation of its own: a 2.4.0 probe switches its checks off on an unknown key in
the `content` annotation.
"""
from __future__ import annotations

import json
from typing import Any, Mapping

from . import consts as C

KEYS = ("enabled", "black_s", "frozen_s", "silent_s")
QUIET_KEYS = ("checks", "days", "from", "to")
PROGRAM_KEYS = ("number", "captions", "scte35")
TRACK_KEYS = {"video": ("pid", "codec", "width", "height"), "audio": ("pid", "codec", "language")}
MAX_EXPECTED_BYTES = 64 * 1024        # all annotations of a pod together may hold 256 KiB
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


def expected(cr: Mapping[str, Any]) -> str | None:
    """The annotation value for the saved expected content of a LiveSource; None without one, or when it is too large."""
    text = ((cr.get("metadata") or {}).get("annotations") or {}).get(C.A_SETTINGS)
    try:
        saved = json.loads(text)["expected"]
        programs = [{**{key: program[key] for key in PROGRAM_KEYS if key in program},
                     **{kind: [{key: track[key] for key in keys if key in track} for track in program.get(kind) or []]
                        for kind, keys in TRACK_KEYS.items()}} for program in saved["programs"]]
        out = json.dumps({"v": saved.get("v", 1), "programs": programs}, separators=(",", ":"), sort_keys=True)
    except (TypeError, ValueError, KeyError, AttributeError):
        return None
    return out if len(out.encode()) <= MAX_EXPECTED_BYTES else None


def annotation(content: Mapping[str, Any], zone: str, blocked: str | None) -> str:
    return json.dumps({"v": 1, **content, "tz": zone, "blocked": blocked}, separators=(",", ":"), sort_keys=True)


def holds_slot(value: str | None, limit_text: str) -> bool:
    """A pod annotation of a channel that is being checked (not one that waits for the trial limit)."""
    try:
        doc = json.loads(value)
        return doc["enabled"] is True and doc["blocked"] != limit_text
    except (TypeError, ValueError, KeyError):
        return False


def admit(candidates: list[tuple[str, bool]], limit: int) -> set[str]:
    """`candidates` = (name, holds a slot) in channel order; those holding one keep it."""
    return {name for name, _ in sorted(candidates, key=lambda item: not item[1])[:max(limit, 0)]}
