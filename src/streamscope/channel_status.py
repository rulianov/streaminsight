"""Channel status and its sentence (2.2.0, docs/design/product-implementation-plan.md 3.2).

``derive(item, now, catalog)`` turns one item of ``/api/status`` into the ``channel`` object. Pure; the Docker application
(``MonitorManager.status``) and health-service call it, so both forms agree.

It reads of ``item``: ``enabled``, ``status``, ``snapshot_age_s`` (or ``snapshot_at``), ``service`` (from
``service_state.ServiceTracker``), ``active_alarms`` and, without ``service`` (an older probe), ``last_packet_at``.

2.4.0, content checks (4.2): ``content`` = {state: off|ok|fault|unavailable, black_since, frozen_since, silent_since,
reason, differences}. See ``content_faults``. A content fault makes a channel Degraded, never Down: it is not part of the
per-second flags, so it never counts against availability. A channel with a content check switched on also gets
``content`` = {state: ok|fault|not_checked, reason} in the result: "not checked" is never reported as OK.
The sentence carries durations, never clock times: the page formats times itself from ``since``.
"""
from __future__ import annotations

from typing import Any

from . import alarm_catalog
from .service_state import (BITS, CAUSE_ORDER, DOWN_AFTER_S, ERRORED, MONITOR, PARTIAL, SEVERE, TOLERANCE_S,
                            UP_AFTER_S, cause_names)

OK, DEGRADED, DOWN, NOT_MONITORED = "ok", "degraded", "down", "not_monitored"

# 2.4.0: the content codes. The first three come from the ``*_since`` fields of ``content``.
CONTENT_SINCE = {"BLACK_PICTURE": "black_since", "FROZEN_PICTURE": "frozen_since", "SILENT_AUDIO": "silent_since"}
CONTENT_FAULTS = (*CONTENT_SINCE, "CONTENT_CHANGED")          # make a channel Degraded and send a message
CONTENT_UNAVAILABLE = "CONTENT_CHECK_UNAVAILABLE"             # a problem of the monitor: the status does not change
CONTENT_CODES = (*CONTENT_FAULTS, CONTENT_UNAVAILABLE)

STALE_S = 10.0              # state older than this is no current data
MIN_SAMPLES = 10
PARTIAL_AFTER_S = 2.0
ERRORED_LIMIT = 3           # errored seconds in the last 60 s

STALE_STATUSES = ("unresponsive", "restarting", "stopped")
LINK_STATUSES = ("failed", "connecting", "reconnecting")
SIGNAL_CODES = ("INPUT_FAILED", "INPUT_RECONNECT", "NO_SIGNAL")
# Which active alarm names an errored second, most telling first.
ERRORED_CODES = ("PACKET_LOSS", "SRT_DROPPED", "RIST_LOST", "TS_SYNC_LOSS", "SYNC_BYTE_ERROR", "TRANSPORT_ERROR", "CC_ERROR")
# Without ``service``: the cause an active viewer alarm stands for.
ALARM_CAUSES = {"NO_SIGNAL": "NO_SIGNAL", "INPUT_FAILED": "NO_SIGNAL", "INPUT_RECONNECT": "NO_SIGNAL",
                "TS_SYNC_LOSS": "SYNC_LOSS", "PAT_ERROR": "NO_PAT", "PMT_ERROR": "NO_PMT", "PID_ERROR": "PARTIAL",
                **{code: "ERRORED" for code in ERRORED_CODES if code != "TS_SYNC_LOSS"}}

# cause -> (what is wrong, "it is back" sentence, what it was)
PHRASES = {
    "NO_SIGNAL": ("No signal", "The signal is back", "It was missing"),
    "SYNC_LOSS": ("The stream is unreadable", "The stream is readable again", "It was unreadable"),
    "NO_PAT": ("The channel list (PAT) is missing", "The channel list (PAT) is back", "It was missing"),
    "NO_PMT": ("The programme description (PMT) is missing", "The programme description (PMT) is back", "It was missing"),
    "NO_VIDEO": ("No picture", "Picture is back", "It was missing"),
    "NO_AUDIO": ("No sound", "Sound is back", "It was missing"),
    "NO_PICTURE_NO_SOUND": ("No picture and no sound", "Picture and sound are back", "They were missing"),
    "HEAVY_LOSS": ("Heavy packet loss", "The heavy packet loss stopped", "It lasted"),
    "PARTIAL": ("Part of the picture or sound is missing", "All picture and sound are back", "A part was missing"),
    "ERRORED": ("Packets are being lost or damaged", "Packets are arriving complete", "Errors lasted"),
}
CONTENT_PHRASES = {"BLACK_PICTURE": "The picture is black", "FROZEN_PICTURE": "The picture is frozen",
                   "SILENT_AUDIO": "The sound is silent", "CONTENT_CHANGED": "The channel differs from what is expected"}
CAUSE_CODES = {"NO_SIGNAL": "NO_SIGNAL", "SYNC_LOSS": "TS_SYNC_LOSS", "NO_PAT": "PAT_ERROR", "NO_PMT": "PMT_ERROR",
               "NO_VIDEO": "PID_ERROR", "NO_AUDIO": "PID_ERROR", "HEAVY_LOSS": "PACKET_LOSS", "PARTIAL": "PID_ERROR",
               "ERRORED": "CC_ERROR"}


def format_duration(seconds: float) -> str:
    seconds = max(0, round(seconds))
    if seconds < 120:
        return f"{seconds} s"
    if seconds < 7200:
        return f"{seconds // 60} min"
    if seconds < 172800:
        return f"{seconds // 3600} h"
    return f"{seconds // 86400} days"


def _for(since: float | None, now: float) -> str:
    return "" if since is None else f" for {format_duration(now - since)}"


def _phrase_key(causes: list[str]) -> str:
    cause = causes[0]
    if cause in ("NO_VIDEO", "NO_AUDIO") and "NO_VIDEO" in causes and "NO_AUDIO" in causes:
        return "NO_PICTURE_NO_SOUND"
    return cause


def _partial_text(tracks: dict[str, Any] | None) -> str:
    parts = []
    for kind, word in (("video", "picture"), ("audio", "sound")):
        missing, total = (tracks or {}).get(kind) or (0, 0)
        if 0 < missing < total:
            parts.append(f"{missing} of {total} {word} tracks {'is' if missing == 1 else 'are'} missing")
    return " and ".join(parts) or PHRASES["PARTIAL"][0]


def _code(cause: str, status: Any, active: set[str]) -> str:
    if not cause:
        return ""
    if cause == "NO_SIGNAL":
        if status == "failed" or "INPUT_FAILED" in active:
            return "INPUT_FAILED"
        if status == "reconnecting" or "INPUT_RECONNECT" in active:
            return "INPUT_RECONNECT"
    if cause == "ERRORED":
        return next((code for code in ERRORED_CODES if code in active), CAUSE_CODES[cause])
    return CAUSE_CODES[cause]


def content_faults(item: dict[str, Any]) -> dict[str, float | None]:
    """``{code: since}`` of the content faults of one item, in the order they are named.

    Black, frozen and silent: ``content.black_since`` / ``frozen_since`` / ``silent_since``, read unless ``content.state``
    is off or ok. The detector sets a field only when the fault has lasted the configured time. A black picture is also a
    still one, so black hides frozen. CONTENT_CHANGED: a non-empty ``content.differences`` (the result of
    ``expected_content.compare``), or an active CONTENT_CHANGED alarm; independent of ``content.state``."""
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    faults: dict[str, float | None] = {}
    if content.get("state") in ("fault", "unavailable"):
        for code, key in CONTENT_SINCE.items():
            since = content.get(key)
            if isinstance(since, (int, float)) and not isinstance(since, bool):
                faults[code] = since
        if "BLACK_PICTURE" in faults:
            faults.pop("FROZEN_PICTURE", None)
    changed = [a.get("since") for a in item.get("active_alarms") or [] if a.get("code") == "CONTENT_CHANGED"]
    if changed or content.get("differences"):
        faults["CONTENT_CHANGED"] = changed[0] if changed else None
    return faults


def content_reason(content: dict[str, Any]) -> str:
    return " ".join(str(content.get("reason") or "").split())[:120].rstrip(".")


def _add_content(item: dict[str, Any], now: float, out: dict[str, Any]) -> dict[str, Any]:
    """Lay the content checks over a finished ``channel`` object."""
    content = item.get("content") if isinstance(item.get("content"), dict) else {}
    faults = content_faults(item)
    if content.get("state") in (None, "off") and not faults:
        return out
    if out["state"] in (DOWN, NOT_MONITORED) or item.get("status") not in (None, "running"):
        reason = "no current data" if out["state"] == NOT_MONITORED else "no signal to check"
        out["content"] = {"state": "not_checked", "reason": content_reason(content) or reason}
        return out
    if faults:
        out["content"] = {"state": "fault", "reason": content_reason(content)}
    elif content.get("state") == "ok":
        out["content"] = {"state": "ok", "reason": ""}
    else:
        reason = content_reason(content) or "the check gave no result"
        out["content"] = {"state": "not_checked", "reason": reason}
        if out["state"] == OK:
            out["sentence"] += f". Content not checked: {reason}"
    if not faults:
        return out
    # Delivery faults (severe, partial) are named before content, content before single packet errors.
    codes = list(faults)
    errored = [c for c in out["causes"] if c == "ERRORED"]
    causes = [c for c in out["causes"] if c != "ERRORED"] + codes + errored
    if causes[0] == codes[0]:
        since = faults[codes[0]]
        out.update(state=DEGRADED, since=since, cause=codes[0], code=codes[0],
                   sentence=CONTENT_PHRASES[codes[0]] + _for(since, now))
    out["causes"] = causes
    return out


def derive(item: dict[str, Any], now: float, catalog: dict[str, Any] | None = None,
           planned: dict[str, Any] | None = None) -> dict[str, Any]:
    """The ``channel`` object of one input. First matching rule wins: not monitored, Down, Degraded, OK.
    ``planned`` ({name, until}: a maintenance window covers the input) labels the result; the status stays the real one."""
    catalog = catalog or alarm_catalog.load()
    alarms = item.get("active_alarms") or []
    active = {a.get("code") for a in alarms}
    status = item.get("status")
    service = item.get("service")
    if not isinstance(service, dict) or "samples" not in service:
        service = None
    basis = "flags" if service else "fallback"
    technical = sum(1 for a in alarms if alarm_catalog.alarm_class(a.get("code"), catalog) == "technical")
    monitor = sorted((a for a in alarms if alarm_catalog.alarm_class(a.get("code"), catalog) == "monitor"),
                     key=lambda a: (a.get("priority", 9), a.get("code", "")))
    monitor_problem = alarm_catalog.name(monitor[0]["code"], catalog=catalog) if monitor else ""
    if not monitor_problem and service and (service.get("flags") or 0) & MONITOR:
        monitor_problem = "The monitor dropped packets itself"

    def result(state: str, sentence: str, since: float | None = None, causes: list[str] | None = None,
               recovering: bool = False) -> dict[str, Any]:
        causes = causes or []
        cause = causes[0] if causes else ""
        out = {"v": 1, "state": state, "since": since, "recovering": recovering, "cause": cause, "causes": causes,
                "code": _code(cause, status, active), "sentence": sentence, "monitor_problem": monitor_problem,
                "technical": technical, "basis": basis}
        if planned:
            out["planned"] = {"name": planned["name"], "until": planned["until"]}
        return out

    if status == "disabled" or item.get("enabled") is False:
        return result(NOT_MONITORED, "Monitoring is switched off")
    age = item.get("snapshot_age_s")
    if age is None:
        age = now - item["snapshot_at"] if item.get("snapshot_at") else 0.0
    if status in STALE_STATUSES or age > STALE_S:
        return _add_content(item, now, result(NOT_MONITORED, "No current data from the monitor",
                                              since=round(now - age, 3) if age > 0 else None))
    if service:
        return _add_content(item, now, _from_service(service, now, result))
    return _add_content(item, now, _from_alarms(item, alarms, now, catalog, result))


def _from_service(service: dict[str, Any], now: float, result: Any) -> dict[str, Any]:
    flags = service.get("flags") or 0
    tracks = service.get("tracks")
    since = service.get("since")
    at = service.get("at") or now
    severe_at = service.get("severe_at")
    if service.get("state") != "down" and service["samples"] < MIN_SAMPLES and severe_at is None:
        return result(NOT_MONITORED, "Monitoring has just started")

    if service.get("state") == "down":
        good_s = service.get("good_s") or 0
        causes = cause_names((flags & SEVERE) or (service.get("severe_flags") or 0) & SEVERE) or ["NO_SIGNAL"]
        problem, back, was = PHRASES[_phrase_key(causes)]
        if good_s > 0 and not flags & SEVERE:
            missing = "" if since is None else f". {was} for {format_duration(now - since - good_s)}"
            when = f" {format_duration(good_s)} ago" if causes[0] == "HEAVY_LOSS" else f" for {format_duration(good_s)}"
            return result(DOWN, f"{back}{when}{missing}", since=since, causes=causes, recovering=True)
        return result(DOWN, problem + _for(since, now), since=since, causes=causes)

    severe_now = bool(service.get("severe_s"))
    recent = severe_now or (severe_at is not None and at - severe_at < UP_AFTER_S - TOLERANCE_S)
    partial_since = service.get("partial_since")
    partial = partial_since is not None and at - partial_since >= PARTIAL_AFTER_S - TOLERANCE_S
    errored = service.get("errored_60s") or 0

    bits = 0
    if recent:
        bits |= (service.get("severe_flags") or flags) & SEVERE
    if partial:
        bits |= PARTIAL
    if errored >= ERRORED_LIMIT:
        bits |= ERRORED
    causes = cause_names(bits)
    if causes:
        cause = causes[0]
        if BITS[cause] & SEVERE:
            since = service.get("severe_since")
            problem = PHRASES[_phrase_key(causes)][0]
            if severe_now:
                sentence = problem + _for(since, now)
            else:
                sentence = (f"Short interruption {format_duration(now - severe_at)} ago: "
                            f"{problem[0].lower()}{problem[1:]}")
        elif cause == "PARTIAL":
            since = partial_since
            sentence = _partial_text(tracks) + _for(since, now)
        else:
            since = service.get("errored_since")
            sentence = f"{PHRASES['ERRORED'][0]}: errors in {errored} s of the last minute"
        return result(DEGRADED, sentence, since=since, causes=causes)

    video, audio = ((tracks or {}).get(kind) or [0, 0] for kind in ("video", "audio"))
    if audio[1] and not video[1]:
        sentence = "Sound is arriving"
    elif video[1] and not audio[1]:
        sentence = "Picture is arriving"
    else:
        sentence = "Picture and sound are arriving"
    return result(OK, sentence, since=since)


def _from_alarms(item: dict[str, Any], alarms: list[dict[str, Any]], now: float, catalog: dict[str, Any],
                 result: Any) -> dict[str, Any]:
    """An older probe without ``service``: status, last_packet_at and the active alarms."""
    status = item.get("status")
    if status == "starting":
        return result(NOT_MONITORED, "Monitoring is starting")
    last = item.get("last_packet_at") or None
    signal_since = min((a["since"] for a in alarms if a.get("code") in SIGNAL_CODES and a.get("since")), default=None)

    def lost(since: float | None) -> dict[str, Any]:
        down = since is None or now - since >= DOWN_AFTER_S
        return result(DOWN if down else DEGRADED, "No signal" + _for(since, now), since=since, causes=["NO_SIGNAL"])

    if status in LINK_STATUSES:
        return lost(last or signal_since)
    if last and now - last >= DOWN_AFTER_S:
        return lost(last)
    if not last:
        if signal_since is None:
            return result(NOT_MONITORED, "No data from the monitor yet")
        return lost(signal_since)

    found: dict[str, float | None] = {}
    for alarm in alarms:
        cause = ALARM_CAUSES.get(alarm.get("code"))
        if cause and alarm_catalog.alarm_class(alarm.get("code"), catalog) == "viewer":
            since = alarm.get("since")
            if cause not in found or (since is not None and (found[cause] is None or since < found[cause])):
                found[cause] = since
    if found:
        causes = [name for name in CAUSE_ORDER if name in found]
        cause = causes[0]
        return result(DEGRADED, PHRASES[cause][0] + _for(found[cause], now), since=found[cause], causes=causes)
    return result(OK, "Picture and sound are arriving")
