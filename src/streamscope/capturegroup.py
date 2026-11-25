"""Cycle 30: multi-stream (companion) capture planner.

Pure functions, no I/O and no imports from the rest of the package, so the monolith (MonitorManager, in process) and the
cluster (probe-gateway, over NATS) run the very same validation, naming, timing and response rules. A group is N ordinary
per-input recordings that share one start instant t0, one group id and one stop (docs/cycle30-multi-capture.md).
"""
from __future__ import annotations

import os
import re
import time
from typing import Any

GROUP_VERSION = 1
GROUP_ID_RE = re.compile(r"^g[0-9a-f]{6}$")
MAX_LABEL = 32
DEFAULT_MAX_MEMBERS = 4
MIN_MAX_MEMBERS, MAX_MAX_MEMBERS = 2, 8
DEFAULT_STOP_MARGIN_S = 0.5
MIN_FREE_BYTES = 2 << 30  # same floor as monitor.MIN_FREE_BYTES
MAX_RECORD_SECONDS = 24 * 3600
TITLE_LIMIT = 120
HEARTBEAT_S = 5.0
SIBLING_TIMEOUT_S = 20.0
MODES = ("record", "manual", "trigger", "buffer")
ON_MEMBER_STOP = ("stop_all", "continue")
WATCH = ("main", "any")
# end reasons that are not "ended early" (they never cascade to the other members)
NORMAL_END_REASONS = ("duration reached", "stopped manually")


class GroupError(ValueError):
    """A request or state the group cannot accept; the text is the API error."""


class NoSuchGroup(LookupError):
    """Unknown or finished group id (HTTP 404)."""

    def __init__(self, group_id: str) -> None:
        super().__init__(f"no running group {group_id}")
        self.group_id = group_id


# ------------------------------------------------------------------ small helpers
def new_group_id() -> str:
    return "g" + os.urandom(3).hex()


def valid_group_id(value: Any) -> bool:
    return isinstance(value, str) and bool(GROUP_ID_RE.match(value))


def max_members(settings: dict[str, Any]) -> int:
    try:
        value = int(settings.get("capture_group_max_members", DEFAULT_MAX_MEMBERS))
    except (TypeError, ValueError):
        value = DEFAULT_MAX_MEMBERS
    return max(MIN_MAX_MEMBERS, min(MAX_MAX_MEMBERS, value))


def stop_margin(settings: dict[str, Any]) -> float:
    try:
        value = float(settings.get("capture_group_stop_margin_s", DEFAULT_STOP_MARGIN_S))
    except (TypeError, ValueError):
        value = DEFAULT_STOP_MARGIN_S
    return max(0.0, min(10.0, value))


def capabilities(settings: dict[str, Any]) -> dict[str, Any]:
    return {
        "groups": True,
        "version": GROUP_VERSION,
        "max_members": max_members(settings),
        "watch": list(WATCH),
        "on_member_stop": list(ON_MEMBER_STOP),
        "stop_margin_s": stop_margin(settings),
        "ad_hoc_urls": False,
    }


def input_label(item: dict[str, Any]) -> str:
    name = item.get("name") or item["id"]
    return f"{name} ({item['id']})" if name != item["id"] else item["id"]


def _display(item: dict[str, Any]) -> str:
    return item.get("name") or item["id"]


def clean_label(value: Any) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise GroupError("label must be text")
    value = "".join(c for c in value if c.isprintable()).strip()
    if len(value) > MAX_LABEL:
        raise GroupError(f"label is longer than {MAX_LABEL} characters")
    return value


def member_title(name: str, label: str) -> str:
    """Title of one member file: "<name> · <label>", the name alone, or empty without a name."""
    if not name:
        return ""
    return (f"{name} · {label}" if label else name)[:TITLE_LIMIT]


def name_suffix(group_id: str) -> str:
    return f"-{group_id}"


def stop_plan(now: float, margin: float) -> float:
    """t1: the instant every member stops at (a cut in the near future so all end on the same packet stamp)."""
    return now + margin


def fire_window(t: float, pre_s: float, post_s: float) -> tuple[float, float]:
    return t - pre_s, t + post_s


def is_early_end(reason: str | None) -> bool:
    """A member ended on its own account (write error, disk, size limit, restart): the failure policy applies."""
    if not reason:
        return False
    return reason not in NORMAL_END_REASONS and not reason.startswith("companion ")


def cascade_reason(label_or_input: str, reason: str) -> str:
    return f'companion "{label_or_input}" stopped: {reason}'


def liveness(last_seen: dict[Any, float], now: float, timeout: float = SIBLING_TIMEOUT_S) -> list[Any]:
    """Keys of the members whose last heartbeat is older than `timeout` seconds (they count as ended early)."""
    return sorted((key for key, seen in last_seen.items() if now - seen > timeout), key=str)


def member_names(own_name: str, own_id: str, siblings: list[str]) -> list[str]:
    """File names of every member, derived from this member's name (same stamp and suffix, input id differs)."""
    prefix = f"{own_id}-"
    if not own_name.startswith(prefix):
        return [own_name if sid == own_id else "" for sid in siblings]
    rest = own_name[len(prefix):]
    return [f"{sid}-{rest}" for sid in siblings]


def follower_spec(leader: dict[str, Any]) -> dict[str, Any]:
    """Trigger spec of a follower: same windows and options as the leader, no condition of its own."""
    keys = ("pre_s", "post_s", "analyze", "rearm", "cooldown_s")
    return {k: leader[k] for k in keys if k in leader}


# ------------------------------------------------------------------ planning
def _inputs_by_id(inputs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    return {item["id"]: item for item in inputs}


def _check_trigger(request: dict[str, Any], min_ring: int, tight: str) -> dict[str, Any]:
    """The worker's arm_trigger rules, so a bad trigger is refused before any member is touched."""
    from .psi import SPLICE_COMMANDS

    scte35, alarm, loss = bool(request.get("scte35")), bool(request.get("alarm")), bool(request.get("packet_loss"))
    if not (scte35 or alarm or loss):
        raise GroupError("choose at least one trigger condition")
    pre_s, post_s = float(request.get("pre_s", 30)), float(request.get("post_s", 60))
    if not 0 <= pre_s <= min_ring:
        raise GroupError(
            f'{tight} keeps only {min_ring} s of rolling buffer; "before" can be at most {min_ring} s for this group'
        )
    if not 1 <= post_s <= MAX_RECORD_SECONDS:
        raise GroupError(f"capture after the trigger must be between 1 s and {MAX_RECORD_SECONDS // 3600} h")
    commands = [str(c) for c in request.get("scte35_commands") or []]
    unknown = [c for c in commands if c not in SPLICE_COMMANDS.values()]
    if unknown:
        raise GroupError(f"unknown SCTE-35 command: {', '.join(unknown)}")
    priority = int(request.get("alarm_priority", 2))
    if priority not in (1, 2, 3):
        raise GroupError("alarm priority must be 1, 2 or 3")
    cooldown = float(request.get("cooldown_s", 0))
    if cooldown < 0:
        raise GroupError("cooldown cannot be negative")
    return {
        "scte35": scte35,
        "scte35_commands": commands,
        "alarm": alarm,
        "alarm_priority": priority,
        "alarm_codes": [str(c).upper() for c in request.get("alarm_codes") or []],
        "packet_loss": loss,
        "pre_s": pre_s,
        "post_s": post_s,
        "analyze": bool(request.get("analyze", True)),
        "rearm": bool(request.get("rearm", False)),
        "cooldown_s": cooldown,
    }


def plan(
    request: dict[str, Any],
    inputs: list[dict[str, Any]],
    settings: dict[str, Any],
    now: float,
    *,
    mode: str | None = None,
    meta: dict[str, str] | None = None,
    free_bytes: int | None = None,
    write_bps_in_use: float = 0.0,
    gid: str | None = None,
) -> dict[str, Any]:
    """Validate a group request and build every member's spec.

    request: the POST body (stream_id, companions, label, group, duration_s, include_buffer, analyze, trigger fields);
    inputs: [{id, name, enabled, status, capture_seconds, bitrate_bps, recording, trigger}] of every input;
    meta: the shared title/reference/description, already cleaned by the caller (clean_capture_meta).
    """
    mode = mode or ("record" if request.get("duration_s") else "manual")
    if mode not in MODES:
        raise GroupError("unknown capture mode")
    companions = request.get("companions")
    if not isinstance(companions, list) or not companions:
        raise GroupError("companions must be a non-empty list")
    main_id = request["stream_id"]
    entries: list[tuple[str, str]] = [(main_id, clean_label(request.get("label")))]
    for item in companions:
        if not isinstance(item, dict) or not isinstance(item.get("stream_id"), str):
            raise GroupError("each companion needs a stream_id")
        entries.append((item["stream_id"], clean_label(item.get("label"))))
    limit = max_members(settings)
    if len(entries) > limit:
        raise GroupError(f"a group can have at most {limit} streams")
    if len({sid for sid, _ in entries}) != len(entries):
        raise GroupError("each input can be in the group once")
    known = _inputs_by_id(inputs)
    if main_id not in known:
        raise GroupError("stream is not running")
    options = request.get("group") or {}
    if not isinstance(options, dict):
        raise GroupError("group must be an object")
    on_stop = options.get("on_member_stop", "stop_all")
    if on_stop not in ON_MEMBER_STOP:
        raise GroupError("on_member_stop must be stop_all or continue")
    watch = options.get("watch", "main") if mode == "trigger" else None
    if mode == "trigger" and watch not in WATCH:
        raise GroupError("watch must be main or any")

    rows = []
    for sid, label in entries:
        item = known.get(sid)
        if item is None:
            raise GroupError(f"{sid}: unknown input")
        name = _display(item)
        if not item.get("enabled", True) or item.get("status") != "running":
            raise GroupError(f"{name}: input is not running")
        rows.append((item, label))
    for item, _ in rows:
        if mode != "buffer" and item.get("recording"):
            raise GroupError(f"{_display(item)} is already recording; stop it first")
        if mode == "trigger" and item.get("trigger"):
            raise GroupError(f"{_display(item)} already has a trigger armed; disarm it first")

    ring = {item["id"]: int(item.get("capture_seconds") or 0) for item, _ in rows}
    tight_item = min((item for item, _ in rows), key=lambda i: ring[i["id"]])
    min_ring = ring[tight_item["id"]]

    duration = request.get("duration_s")
    duration = float(duration) if duration else None
    include_buffer = bool(request.get("include_buffer", False))
    analyze = bool(request.get("analyze", True))
    trigger: dict[str, Any] | None = None
    pre_s: float | None = None
    post_s: float | None = None
    if mode == "trigger":
        trigger = _check_trigger(request, min_ring, _display(tight_item))
        pre_s, post_s = trigger["pre_s"], trigger["post_s"]
    elif mode in ("record", "manual"):
        if mode == "record" and duration is None:
            raise GroupError("duration_s is required for a fixed-length recording")
        if mode == "manual":
            duration = None
        if duration is not None and not 1 <= duration <= MAX_RECORD_SECONDS:
            raise GroupError(f"duration must be between 1 s and {MAX_RECORD_SECONDS // 3600} h")
        pre_s = float(min_ring) if include_buffer else None
    else:  # buffer: one window snapshot [t0 - min ring, t0] per member
        pre_s = float(min_ring)

    # resource checks (6.4)
    rate = sum(float(item.get("bitrate_bps") or 0) for item, _ in rows)
    if mode == "record" and duration is not None and free_bytes is not None:
        need = rate / 8 * (duration + (pre_s or 0))
        room = max(0, free_bytes - MIN_FREE_BYTES)
        if need > room:
            raise GroupError(
                f"this group needs about {need / 1e9:.0f} GB; {room / 1e9:.0f} GB are free above the 2 GiB reserve"
            )
    cap = float(settings.get("max_capture_write_bps") or 0)
    if cap > 0 and mode != "buffer" and write_bps_in_use + rate > cap:
        raise GroupError(
            f"capture write budget reached ({(write_bps_in_use + rate) / 1e6:.0f} of {cap / 1e6:.0f} Mb/s in use)"
        )

    meta = dict(meta or {})
    gid = gid or new_group_id()
    group_name = meta.get("title", "")
    ids = [item["id"] for item, _ in rows]
    labels = [label for _, label in rows]
    size = len(rows)
    suffix = name_suffix(gid)
    group = {
        "id": gid,
        "mode": mode,
        "name": group_name,
        "reference": meta.get("reference", ""),
        "description": meta.get("description", ""),
        "t0": now if mode != "trigger" else None,
        "duration_s": duration,
        "include_buffer": include_buffer,
        "pre_s": pre_s,
        "post_s": post_s,
        "watch": watch,
        "on_member_stop": on_stop,
        "analyze": analyze,
        "size": size,
        "stop_margin_s": stop_margin(settings),
        "rearm": bool(trigger and trigger["rearm"]),
    }
    members = []
    for index, (item, label) in enumerate(rows):
        role = None
        if mode == "trigger":
            role = "leader" if (index == 0 or watch == "any") else "follower"
        state = {
            "id": gid, "index": index, "size": size, "label": label, "role": role or "member", "t0": group["t0"],
            "name": group_name, "reference": group["reference"], "mode": mode, "watch": watch,
            "on_member_stop": on_stop,
            "siblings": ids, "labels": labels,
        }
        member_meta = {
            "title": member_title(group_name, label),
            "reference": group["reference"],
            "description": group["description"],
        }
        where = f', group "{group_name}" {index + 1} of {size}' if group_name else f", group {gid} {index + 1} of {size}"
        head = {
            "record": "Live recording of input", "manual": "Live recording of input",
            "buffer": "Rolling buffer snapshot of input", "trigger": "Triggered capture of input",
        }[mode]
        spec: dict[str, Any] = {"group": state, "meta": member_meta, "name_suffix": suffix, "analyze": analyze}
        if mode in ("record", "manual"):
            spec.update(
                start_at=now, pre_s=pre_s, include_buffer=include_buffer, duration_s=duration,
                source=f"{head} {input_label(item)}{where}",
            )
        elif mode == "buffer":
            spec.update(since=now - (pre_s or 0), until=now, source=f"{head} {input_label(item)}{where}")
        else:
            worker_spec = dict(trigger) if role == "leader" else {
                **{k: False for k in ("scte35", "alarm", "packet_loss")}, **follower_spec(trigger),
                "scte35_commands": [], "alarm_priority": 2, "alarm_codes": [],
            }
            spec.update(trigger=worker_spec, source_head=head, source_tail=f"{input_label(item)}{where}",
                        input=input_label(item))
        members.append({
            "index": index, "stream_id": item["id"], "label": label, "input_name": _display(item),
            "role": role, "spec": spec,
        })
    return {"group": group, "members": members}


# ------------------------------------------------------------------ responses and rollback
def member_row(member: dict[str, Any], state: dict[str, Any] | None = None, **extra: Any) -> dict[str, Any]:
    row = {"index": member["index"], "stream_id": member["stream_id"], "label": member["label"]}
    if state:
        row["name"] = state.get("name")
    row.update(extra)
    return row


def group_response(
    planned: dict[str, Any], replies: list[dict[str, Any]], state: str = "recording", t0: float | None = None
) -> dict[str, Any]:
    """The `group` block of a start/arm response from the members' replies ({index, state?, cmd_latency_ms?, ...})."""
    group = planned["group"]
    by_index = {r["index"]: r for r in replies}
    members = []
    for member in planned["members"]:
        reply = by_index.get(member["index"], {})
        row = {
            "index": member["index"], "stream_id": member["stream_id"], "label": member["label"],
            "name": reply.get("name"), "state": reply.get("state", state),
        }
        if "cmd_latency_ms" in reply or state == "recording":
            row["cmd_latency_ms"] = reply.get("cmd_latency_ms")
            row["clock_offset_ms"] = reply.get("clock_offset_ms", 0.0)
        if member["role"]:
            row["role"] = member["role"]
        for key in ("path", "analysis_id"):
            if key in reply:
                row[key] = reply[key]
        members.append(row)
    block = {
        "id": group["id"], "t0": t0 if t0 is not None else group["t0"], "mode": group["mode"],
        "on_member_stop": group["on_member_stop"], "members": members,
    }
    if group["mode"] == "trigger":
        block["watch"] = group["watch"]
    return block


def rollback_needed(replies: list[dict[str, Any]]) -> list[int]:
    """Member indexes to stop and delete when any member failed to start (all or nothing)."""
    if all(r.get("ok") for r in replies):
        return []
    return sorted(r["index"] for r in replies if r.get("ok"))


def start_failure(planned: dict[str, Any], replies: list[dict[str, Any]]) -> str:
    failed = next(r for r in sorted(replies, key=lambda r: r["index"]) if not r.get("ok"))
    member = next(m for m in planned["members"] if m["index"] == failed["index"])
    return f"{member['input_name']}: {failed.get('error') or 'failed to start'}; nothing was recorded"


def stop_response(planned_group: dict[str, Any], rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"id": planned_group["id"], "members": rows}


# ------------------------------------------------------------------ meta
def build_origin(
    group: dict[str, Any], own_name: str, own_id: str, measured: dict[str, Any] | None = None
) -> dict[str, Any]:
    """`capture_meta.origin` of one member file (4.3). `group` is the member's group state."""
    siblings = list(group.get("siblings") or [own_id])
    labels = list(group.get("labels") or [""] * len(siblings))
    names = member_names(own_name, own_id, siblings)
    block = {
        "id": group["id"], "name": group.get("name") or "", "mode": group.get("mode"),
        "index": group.get("index", 0), "label": group.get("label") or "", "size": group.get("size", len(siblings)),
        "watch": group.get("watch"), "on_member_stop": group.get("on_member_stop", "stop_all"),
        "members": [
            {"index": i, "stream_id": sid, "label": labels[i] if i < len(labels) else "", "name": names[i]}
            for i, sid in enumerate(siblings)
        ],
        "t0": group.get("t0"), "t_end": None, "pre_roll_s": 0, "first_packet_at": None, "start_skew_ms": None,
        "cmd_latency_ms": None, "clock_offset_ms": 0.0, "backfill_short_ms": 0, "stop_late_ms": 0,
        "end_reason": None, "trigger_reason": None,
    }
    block.update(measured or {})
    return {"kind": "capture", "v": GROUP_VERSION, "group": block}


def group_of(state: dict[str, Any] | None) -> dict[str, Any] | None:
    """The `group` block of a recording/trigger state, or None for a single capture."""
    group = state.get("group") if isinstance(state, dict) else None
    return group if isinstance(group, dict) and group.get("id") else None


def now() -> float:  # indirection so tests can pin the clock
    return time.time()
