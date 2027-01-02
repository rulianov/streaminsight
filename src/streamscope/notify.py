"""Microsoft Teams, Slack, Telegram and email notifications for alarms, input outages and service health."""

from __future__ import annotations

import base64
import hashlib
import html
import ipaddress
import json
import logging
import os
import platform
import queue
import re
import secrets
import smtplib
import socket
import ssl
import textwrap
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from email import policy as email_policy
from email.headerregistry import Address
from email.message import EmailMessage
from email.utils import formatdate, make_msgid
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Callable
from urllib.parse import quote, urlencode, urlparse

from . import alarm_catalog, channel_status, incident_messages, tr101290, webhooks
from .mutes import FileMutes

# code -> (urgency: 1 critical, 2 warning, 3 information; short human label). Not the TR 101 290 priority (tr101290.py). Mirrors the codes monitor.StreamWorker stores: TR 101 290 codes are upper-cased there
# (CC_ERROR, PAT_ERROR, ...), so the catalogue and saved rules use that form too (cycle 23 A6).
ALARMS: dict[str, tuple[int, str]] = {
    "NO_SIGNAL": (1, "No signal"),
    "INPUT_FAILED": (1, "Input failed"),
    "INPUT_RECONNECT": (1, "SRT/RIST connection lost"),
    "PACKET_LOSS": (1, "Packet loss"),
    "RECEIVER_DROPS": (1, "Receiver socket drops"),
    "RECEIVER_RESTART": (1, "Receiver restarted"),
    "SRT_DROPPED": (1, "SRT packets dropped"),
    "RIST_LOST": (1, "RIST packets lost"),
    "TS_SYNC_LOSS": (1, "TS sync loss"),
    "PAT_ERROR": (1, "PAT error"),
    "PMT_ERROR": (1, "PMT error"),
    "CC_ERROR": (1, "Continuity errors"),
    "PID_ERROR": (1, "PID missing"),
    "RECEIVER_BACKLOG": (2, "Receiver backlog"),
    "MDI_DELAY_FACTOR": (2, "MDI delay factor high"),
    "PCR_ACCURACY": (2, "PCR accuracy"),
    "TRANSPORT_ERROR": (2, "Transport errors"),
    "CRC_ERROR": (2, "CRC errors"),
    "PCR_REPETITION_ERROR": (2, "PCR repetition"),
    "PCR_DISCONTINUITY_ERROR": (2, "PCR discontinuity"),
    "PTS_ERROR": (2, "PTS repetition"),
    "PCR_JITTER": (3, "PCR jitter"),
    "BITRATE": (3, "Bitrate out of range"),
    "SDT_ERROR": (3, "SDT error"),
    "UNREFERENCED_PID": (3, "Unreferenced PID"),
    "BLACK_PICTURE": (1, "Black picture"),
    "FROZEN_PICTURE": (1, "Frozen picture"),
    "SILENT_AUDIO": (1, "Silent sound"),
    "CONTENT_CHANGED": (2, "Content changed"),
    "CONTENT_CHECK_UNAVAILABLE": (3, "Content not checked"),
    "SCTE35_MISSING": (2, "No ad markers"),
    "SCTE35_NO_RETURN": (2, "Ad break did not end"),
    "SCTE35_BREAK_LONG": (2, "Ad break too long"),
    # 2.10.0: codes split off an old one (same urgency), then the new TR 101 290 checks (sent only when a rule names them)
    "SYNC_BYTE_ERROR": (1, "Sync byte error"),
    "PCR_INTERVAL_40MS": (2, "PCR above 40 ms"),
    "TABLE_CRC_ERROR": (2, "Marker table CRC errors"),
    "CAT_ERROR": (2, "CAT error"),
    "BUFFER_ERROR": (2, "Buffer error"),
    "NIT_ACTUAL_ERROR": (3, "NIT actual error"),
    "NIT_OTHER_ERROR": (3, "NIT other error"),
    "SI_REPETITION_ERROR": (3, "SI repetition"),
    "SDT_OTHER_ERROR": (3, "SDT other error"),
    "EIT_ACTUAL_ERROR": (3, "EIT actual error"),
    "EIT_OTHER_ERROR": (3, "EIT other error"),
    "EIT_PF_ERROR": (3, "EIT present/following error"),
    "RST_ERROR": (3, "RST error"),
    "TDT_ERROR": (3, "TDT error"),
    "DATA_DELAY_ERROR": (3, "Data delay"),
}
HEALTH = {
    "SERVICE_CRASH": "Service crashed",
    "HOST_REBOOT": "Server rebooted",
    "OOM_KILL": "Out-of-memory kill",
    "KERNEL_UDP_DROPS": "Kernel UDP drops",
    "KERNEL_BACKLOG_DROPS": "Kernel backlog drops",
    "KERNEL_UDP_ERRORS": "Kernel UDP errors",
    "HIGH_CPU": "High CPU",
    "HIGH_MEMORY": "High memory",
    "SWAP_IN_USE": "Swap in use",
    "DISK_LOW": "Disk space low",
    "NIC_DOWN": "Network interface down",
    "NIC_RX_DROPS": "NIC dropping packets",
    "NIC_RX_ERRORS": "NIC receive errors",
    "TELEMETRY_LOSS": "Receiver telemetry lost",
    "SERVICE_START": "Service started",
    "SERVICE_STOP": "Service stopped",
}
# Health conditions with an enter/recover pair; recovery is only sent if the problem was.
STATEFUL_HEALTH = {"HIGH_CPU", "HIGH_MEMORY", "SWAP_IN_USE", "DISK_LOW", "NIC_DOWN"}
# Represented by the Input down / restored messages when a rule watches input state.
INPUT_STATE_CODES = {"NO_SIGNAL", "INPUT_RECONNECT", "INPUT_FAILED"}
RANK = {"info": 0, "warning": 1, "critical": 2}
PRIORITY_SEVERITY = {1: "critical", 2: "warning", 3: "info"}
STYLE = {  # icon, Slack colour, Teams container style
    "critical": ("🔴", "#c33d32", "attention"),
    "warning": ("🟠", "#c17a16", "warning"),
    "info": ("🔵", "#285ea8", "accent"),
    "repeat": ("🔁", "#7b4fb0", "emphasis"),
    "ok": ("✅", "#167b5b", "good"),
}
ORDER = ["critical", "warning", "repeat", "info", "ok"]
TYPES = {"teams": "Microsoft Teams", "slack": "Slack", "telegram": "Telegram", "email": "Email"}
TEAMS_HOST_SUFFIXES = (
    ".logic.azure.com",
    ".powerplatform.com",
    ".powerautomate.com",
    ".webhook.office.com",
    ".logic.azure.us",
    ".powerplatform.microsoft.us",
)
SLACK_HOSTS = {"hooks.slack.com", "hooks.slack-gov.com"}
TELEGRAM_TOKEN = re.compile(r"\d{5,16}:[A-Za-z0-9_-]{30,64}")
TELEGRAM_CHAT = re.compile(r"-?\d{1,20}|@[A-Za-z][A-Za-z0-9_]{4,31}")
ID = re.compile(r"[a-z0-9]{8}")
INPUT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
CODE = re.compile(r"[A-Za-z0-9_]{1,40}")
LOG = logging.getLogger("streamscope.notify")
DEFAULTS: dict[str, Any] = {
    "enabled": False,
    "instance_name": "",
    "public_url": "",
    "input_down_after_s": 15,
    "group_window_s": 5,
    "max_per_minute": 10,
    "heartbeat_url": "",
    "heartbeat_interval_s": 60,
    "channels": [],
    "rules": [],
}
SIGNAL_LOSS_S = 3.0
RESTORE_AFTER_S = 5.0
STARTUP_GRACE_S = 30.0
GROUP_LINES = 8
MAX_TEXT = 280

# ---- email (docs/email-notification-design.md); keep these in source order, services/notification-service vendors them by name
SECRET_FIELDS = ("url", "bot_token", "password", "client_secret")
EMAIL_TRANSPORTS = {"smtp": "SMTP server", "graph": "Microsoft 365 (Graph)"}
SMTP_SECURITY = ("starttls", "tls", "none")
SMTP_PORTS = (25, 465, 587, 2525, 1025)
SMTP_DEFAULT_PORT = {"starttls": 587, "tls": 465, "none": 25}
EMAIL_ADDR = re.compile(
    r"[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@"
    r"(?:localhost|(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)"
)
MAIL_HOST = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)*")
GUID = re.compile(r"[0-9A-Fa-f]{8}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{4}-[0-9A-Fa-f]{12}")
EMAIL_CTRL = re.compile("[\x00-\x1f\x7f-\x9f\u202a-\u202e\u2066-\u2069]")
MAX_RECIPIENTS = 50
EMAIL_ROWS = 50
MAX_CA_PEM = 16384
SMTP_TIMEOUT_S = 10
GRAPH_LOGIN = "https://login.microsoftonline.com"
GRAPH_API = "https://graph.microsoft.com/v1.0"
GRAPH_SCOPE = "https://graph.microsoft.com/.default"
# severity -> (tint background, tint text, dark-mode background, dark-mode text, banner fill with white text)
EMAIL_TINT = {
    "critical": ("#fbeceb", "#9e2f26", "#3d2220", "#f4aba4", "#c33d32"),
    "warning": ("#fdf5e9", "#8a5610", "#3b2d17", "#f2c27c", "#a8650f"),
    "repeat": ("#f3eef9", "#5f3a8c", "#2f2641", "#d0b7ef", "#7b4fb0"),
    "info": ("#e9f0fa", "#1d4a86", "#1c2b41", "#9dc3f2", "#285ea8"),
    "ok": ("#e8f4ef", "#11604a", "#18322a", "#90d6ba", "#167b5b"),
}
# severity -> (banner and subject word, group heading, count word)
EMAIL_WORD = {
    "critical": ("CRITICAL", "Critical", "critical"),
    "warning": ("WARNING", "Warning", "warning"),
    "repeat": ("REPEATED", "Repeated", "repeated"),
    "info": ("INFO", "Info", "info"),
    "ok": ("RESOLVED", "Recovered", "recovered"),
}
DEFAULT_SUBJECT_PREFIX = "[StreamInsight]"
_GRAPH_TOKENS: dict[str, tuple[str, float]] = {}
_GRAPH_LOCK = threading.Lock()


class DeliveryError(Exception):
    def __init__(self, message: str, retry: bool = False, retry_after: float | None = None):
        super().__init__(message)
        self.retry = retry
        self.retry_after = retry_after


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def _agent() -> str:
    try:
        return f"StreamInsight/{version('streamscope')}"
    except PackageNotFoundError:
        return "StreamInsight"


def http_request(url: str, payload: dict[str, Any] | None, timeout: float = 10) -> str:
    """POST JSON (or GET when payload is None); raise DeliveryError with a secret-free message."""
    data = None if payload is None else json.dumps(payload).encode()
    request = urllib.request.Request(
        url,
        data,
        {"Content-Type": "application/json", "User-Agent": _agent()},
        method="GET" if payload is None else "POST",
    )
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            return response.read(4000).decode(errors="replace")
    except urllib.error.HTTPError as exc:
        body = exc.read(2000).decode(errors="replace")
        detail = body
        retry_after = exc.headers.get("Retry-After") if exc.headers else None
        try:
            parsed = json.loads(body)
            detail = parsed.get("description") or parsed.get("error", {}).get("message") or body
            retry_after = retry_after or (parsed.get("parameters") or {}).get("retry_after")
        except (ValueError, AttributeError):
            pass
        raise DeliveryError(
            f"HTTP {exc.code}: {str(detail).strip()[:200] or exc.reason}",
            retry=exc.code == 429 or exc.code >= 500,
            retry_after=float(retry_after) if retry_after else None,
        ) from None
    except (urllib.error.URLError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise DeliveryError(f"connection failed: {reason}", retry=True) from None


def _when(ts: float) -> str:
    return time.strftime("%b %d %H:%M:%S %Z", time.localtime(ts))


def _duration(seconds: float) -> str:
    seconds = int(max(seconds, 0))
    if seconds < 90:
        return f"{seconds} s"
    if seconds < 5400:
        return f"{round(seconds / 60)} min"
    if seconds < 172800:
        return f"{seconds / 3600:.1f} h".replace(".0 h", " h")
    return f"{seconds / 86400:.1f} days".replace(".0 days", " days")


def _short(text: Any, limit: int = MAX_TEXT) -> str:
    text = " ".join(str(text or "").split())
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _hint(value: str) -> str:
    if not value:
        return ""
    if value.startswith("http"):
        return f"{urlparse(value).hostname}/…{value[-4:]}"
    return f"{value.split(':')[0]}:…{value[-4:]}"


# ------------------------------------------------------------------ what a message says (2.2.0); services/notification-service vendors these
def _pid_variant(message: Any) -> str | None:
    """"video" or "audio" from a PID_ERROR message ("... on PID 257 (0x0101) AAC (ADTS), which the PMT ..."); None when it does not say."""
    found = re.search(r"\(0x[0-9A-Fa-f]{4}\) (.*?), which", str(message or ""))
    label = found.group(1) if found else ""
    if "video" in label:
        return "video"
    return "audio" if any(word in label for word in ("audio", "AAC", "AC-3")) else None


def _advice(code: str, variant: str | None = None) -> dict[str, str]:
    """``action`` (first step and whom to tell) and ``tell`` from the alarm catalogue; empty for an unknown code."""
    entry = alarm_catalog.entry(code, variant)
    if not entry:
        return {}
    role = alarm_catalog.role_name(entry["tell"])
    return {"action": f"First step: {entry['first_step']} Tell: {role}.", "tell": role}


def _alarm_texts(code: str, priority: int, message: Any) -> dict[str, str]:
    """Title and text of one alarm: readable name, plain sentence, advice, and the measured message as small print (``detail``).
    A code the catalogue does not know keeps its label and message."""
    match = code.upper()
    variant = _pid_variant(message) if match == "PID_ERROR" else None
    entry = alarm_catalog.entry(match, variant)
    if not entry:
        return {"title": ALARMS.get(match, (priority, code))[1], "text": _short(message)}
    return {"title": entry["name"], "text": entry["plain"], "detail": _short(message), **_advice(match, variant)}


def rule_wants(rule: dict[str, Any], code: str, urgency: int) -> bool:
    """Does this rule send alarms of this type? A type the rule names always (also by the old code it was split from);
    else by urgency, except the checks that are new in 2.10 and stay quiet until a rule names them."""
    match = str(code).upper()
    if match in rule["codes"] or tr101290.ALIASES.get(match) in rule["codes"]:
        return True
    return match not in tr101290.QUIET_CODES and urgency in rule["priorities"]


def _meta_code(code: str) -> str:
    """The meta line of a message: "TR 101 290 P1 · 1.4 Continuity count error · CC_ERROR" or "Other alarm · NO_SIGNAL"."""
    found = tr101290.indicator(str(code).upper())
    if found:
        return f"TR 101 290 P{found['priority']} · {found['no']} {found['name']} · {code}"
    return f"Other alarm · {code}"


def _channel_of(stream: dict[str, Any], now: float) -> dict[str, Any] | None:
    """The channel status of a stream when it rests on the per-second flags; None means: judge the stream by its status and packets."""
    channel = stream.get("channel")
    try:
        if not isinstance(channel, dict):
            service = stream.get("service")
            if not isinstance(service, dict) or "samples" not in service:
                return None
            channel = channel_status.derive(stream, now)
    except (KeyError, TypeError, ValueError):  # a malformed state must not stop the watch of the other inputs
        return None
    return channel if channel.get("basis") == "flags" and channel.get("state") != channel_status.NOT_MONITORED else None


def _reason(stream: dict[str, Any], now: float) -> str:
    status, last = stream.get("status"), stream.get("last_packet_at")
    error = _short(stream.get("error"), 120)
    if status == "failed":
        return f"Input failed: {error}" if error else "Input failed"
    if status == "reconnecting":
        return "SRT/RIST connection lost; reconnecting"
    if status == "restarting":
        return "Receiver restarting"
    if status == "unresponsive":
        return "Receiver unresponsive"
    if status in ("starting", "connecting"):
        return "Waiting for the source to connect"
    return f"No packets for {_duration(now - last)}" if last else "No packets received since start"


def _input_step(state: dict[str, Any], stream: dict[str, Any], now: float, ref: float, delay: float,
                may_report: bool) -> tuple[bool, str, dict[str, str]] | None:
    """One look at one input. Updates the detector ``state`` and returns ``(down, text, extra item fields)`` when a message is due.
    Down is the channel status when it rests on flags, else no fresh packets (``ref`` is the time the packets are compared with)."""
    service = stream.get("service") if isinstance(stream.get("service"), dict) else {}
    if state["down"] and service.get("samples", channel_status.MIN_SAMPLES) < channel_status.MIN_SAMPLES:
        state["good_since"] = None  # a receiver that just started cannot tell yet whether the fault is over
        return None
    channel = _channel_of(stream, now)
    if channel:
        if channel["state"] == channel_status.DOWN:
            since = channel.get("since") or now
            state["good_since"], state["bad_since"] = None, since
            if state["down"] or channel.get("recovering") or now - since < delay or not may_report:
                return None
            state["down"], state["down_since"] = True, since
            code, causes = channel.get("code") or "NO_SIGNAL", channel.get("causes") or []
            sides = [side for side, cause in (("video", "NO_VIDEO"), ("audio", "NO_AUDIO")) if cause in causes]
            variant = sides[0] if code == "PID_ERROR" and len(sides) == 1 else None
            extra = {**_advice(code, variant), "cause_code": code}
            if stream.get("error"):
                extra["detail"] = _short(stream["error"], 120)  # why an input could not be opened or the link broke
            return True, f"{channel['sentence']}.", extra
        state["bad_since"] = None
        state["good_since"] = state["good_since"] or now
        if not state["down"]:
            return None
        state["down"] = False
        end = service.get("since") if service.get("state") == "up" else None
        if not end or end < state["down_since"]:
            end = now
        return False, f"{channel['sentence']}. Down for {_duration(end - state['down_since'])}", {}
    last = stream.get("last_packet_at")
    status = stream.get("status")
    good = status == "running" and bool(last) and ref - last <= SIGNAL_LOSS_S
    if good:
        state["bad_since"] = None
        state["good_since"] = state["good_since"] or now
        if state["down"] and now - state["good_since"] >= RESTORE_AFTER_S:
            state["down"] = False
            return False, f"Receiving again after {_duration(now - state['down_since'])}", {}
        return None
    state["good_since"] = None
    if not state["bad_since"]:
        state["bad_since"] = last if last and status == "running" and now - last < 3600 else now
    if state["down"] or now - state["bad_since"] < delay or not may_report:
        return None
    state["down"] = True
    state["down_since"] = state["bad_since"]
    code = {"failed": "INPUT_FAILED", "reconnecting": "INPUT_RECONNECT", "restarting": "RECEIVER_RESTART",
            "unresponsive": "RECEIVER_RESTART"}.get(status, "NO_SIGNAL")
    return True, _reason(stream, now), {**_advice(code), "cause_code": code}


def _difference_text(differences: Any) -> str:
    """The first differences as one line; they are strings, or objects with ``message`` or ``text``."""
    if not isinstance(differences, list):
        return ""
    texts = [d if isinstance(d, str) else (d.get("message") or d.get("text")) if isinstance(d, dict) else "" for d in differences]
    return _short("; ".join([str(t) for t in texts if t][:3]), 200)


def _content_judge(stream: dict[str, Any], now: float) -> tuple[dict[str, tuple[float | None, str]], set[str]] | None:
    """``(present, gone)`` of the content codes: present {code: (since, sentence)}, gone = codes known to be over. A code in
    neither is unknown and its last state stays. None: nothing can be judged now (no current data, or the channel is down)."""
    content = stream.get("content")
    channel = _channel_of(stream, now)
    service = stream.get("service") if isinstance(stream.get("service"), dict) else {}
    if stream.get("status") != "running" or service.get("severe_s") or (channel and channel["state"] == channel_status.DOWN):
        return None  # without picture or sound arriving, no check can say that a fault is over
    content = content if isinstance(content, dict) else {}
    faults = channel_status.content_faults(stream)
    mode = content.get("state")
    present: dict[str, tuple[float | None, str]] = {}
    for code, since in faults.items():
        text = channel_status.CONTENT_PHRASES[code] + (f" for {channel_status.format_duration(now - since)}" if since else "")
        if code == "CONTENT_CHANGED" and _difference_text(content.get("differences")):
            text += f": {_difference_text(content.get('differences'))}"
        present[code] = (since, text.rstrip(".") + ".")
    unavailable = [a for a in stream.get("active_alarms") or [] if a.get("code") == channel_status.CONTENT_UNAVAILABLE]
    if unavailable and mode != "off":
        reason = channel_status.content_reason(content) or "the check gave no result"
        present[channel_status.CONTENT_UNAVAILABLE] = (unavailable[0].get("since"), f"Content not checked: {reason}.")
    gone: set[str] = set()
    if mode == "off":
        gone = {*channel_status.CONTENT_SINCE, channel_status.CONTENT_UNAVAILABLE}
    elif mode in ("ok", "fault"):
        gone = {*channel_status.CONTENT_SINCE, channel_status.CONTENT_UNAVAILABLE}
        if "BLACK_PICTURE" in faults:
            gone.discard("FROZEN_PICTURE")      # a black picture does not say whether it moves again
    if "differences" in content or mode == "off":
        gone.add("CONTENT_CHANGED")
    return present, gone - set(present)


def _content_items(active: set[tuple[str, ...]], rules: list[dict[str, Any]], stream: dict[str, Any], sid: str,
                   now: float) -> list[tuple[dict[str, Any], str, bool, dict[str, Any]]]:
    """Content messages due for one input: ``(rule, code, fault, item fields)``. ``active`` keeps, per rule, that a fault is
    known ``(rule, "content", sid, code)`` and that its message was sent ``(..., "sent")``; the caller adds "sent" after its
    repeat gate. A rule gets content messages when it watches the input state, or asks for the code or its priority."""
    judged = _content_judge(stream, now)
    if judged is None:
        return []
    present, gone = judged
    mode = (stream.get("content") or {}).get("state")
    out = []
    for rule in rules:
        for code in channel_status.CONTENT_CODES:
            priority = ALARMS[code][0]
            key = (rule["id"], "content", sid, code)
            wanted = rule["input_state"] and code != channel_status.CONTENT_UNAVAILABLE
            wanted = wanted or (rule["alarms"] and (priority in rule["priorities"] or code in rule["codes"]))
            if code in present:
                if not wanted or key in active:
                    continue
                active.add(key)
                since, text = present[code]
                severity = PRIORITY_SEVERITY[priority]
                out.append((rule, code, True, {"severity": severity, "title": alarm_catalog.name(code), "text": text,
                                               "priority": priority, "since": since or now, **_advice(code)}))
            elif code in gone and key in active:
                active.discard(key)
                sent = (*key, "sent") in active
                active.discard((*key, "sent"))
                if not sent or not rule["resolved"] or mode == "off":    # switched off: nothing was verified
                    continue
                name = alarm_catalog.name(code)
                title, text = f"{name} — ended", f"{name} is over."
                if code == "CONTENT_CHANGED":
                    title, text = "Content as expected again", "The channel matches what is expected again."
                elif code == channel_status.CONTENT_UNAVAILABLE:
                    title, text = "Content checked again", "Picture and sound are checked again."
                out.append((rule, code, False, {"severity": "ok", "title": title, "text": text, "priority": priority}))
    return out


def _hush(windows: dict[tuple[str, ...], dict[str, Any]], active: set[tuple[str, ...]], state: dict[str, Any] | None, sid: str) -> None:
    """A muted or planned channel: forget what was reported about it, its repeat windows included, so that a fault which is
    still there when the silence ends is announced once."""
    for full in [full for full in windows if full[1:3] in (("input", sid), ("alarm", sid), ("content", sid))]:
        windows.pop(full)
    active.difference_update({key for key in active if key[1:3] in (("input", sid), ("content", sid))})
    if state:
        state["down"] = False


# ------------------------------------------------------------------ rendering
def render(channel: dict[str, Any], items: list[dict[str, Any]], cfg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Platform payload for one notification or a grouped burst."""
    if channel["type"] == "email":
        return "", render_email(channel, items, cfg)
    if len(items) == 1:
        item = items[0]
        head, lines, link = f"{item['subject']} — {item['title']}", [item[k] for k in ("text", "action") if item.get(k)], item["link"]
        meta = [item["detail"], *item["meta"]] if item.get("detail") else item["meta"]
        severity = item["severity"]
    else:
        severity = min((i["severity"] for i in items), key=ORDER.index)
        subjects = {i["subject"] for i in items}
        head = f"{len(items)} notifications" + (f" · {len(subjects)} sources" if len(subjects) > 1 else "")
        ordered = sorted(items, key=lambda i: (ORDER.index(i["severity"]), i["ts"]))
        lines = [f"{STYLE[i['severity']][0]} {i['subject']} — {i['title']}" + (f" (tell: {i['tell']})" if i.get("tell") else "")
                 for i in ordered[:GROUP_LINES]]
        if len(items) > GROUP_LINES:
            lines.append(f"+{len(items) - GROUP_LINES} more")
        first, last = min(i["ts"] for i in items), max(i["ts"] for i in items)
        meta = [f"{_when(first)} – {time.strftime('%H:%M:%S', time.localtime(last))}", instance(cfg)]
        link = f"{cfg['public_url']}/#alarms" if cfg.get("public_url") else ""
    icon, color, style = STYLE[severity]
    title = f"{icon} {head}"
    kind = channel["type"]
    if kind == "slack":
        esc = lambda s: s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")  # noqa: E731
        context = " · ".join(esc(m) for m in meta) + (f" · <{link}|Open in StreamInsight>" if link else "")
        body = f"*{esc(title)}*" + "".join("\n" + esc(line) for line in lines)
        return channel["url"], {
            "text": title,
            "attachments": [
                {
                    "color": color,
                    "blocks": [
                        {"type": "section", "text": {"type": "mrkdwn", "text": body}},
                        {"type": "context", "elements": [{"type": "mrkdwn", "text": context}]},
                    ],
                }
            ],
        }
    if kind == "teams":
        card: dict[str, Any] = {
            "type": "AdaptiveCard",
            "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
            "version": "1.4",
            "msteams": {"width": "Full"},
            "body": [
                {
                    "type": "Container",
                    "style": style,
                    "bleed": True,
                    "items": [{"type": "TextBlock", "text": title, "weight": "Bolder", "size": "Medium", "wrap": True}],
                },
                *(
                    {"type": "TextBlock", "text": line, "wrap": True, "spacing": "Small" if n == 0 else "None"}
                    for n, line in enumerate(lines)
                ),
                {"type": "TextBlock", "text": " · ".join(meta), "isSubtle": True, "size": "Small", "wrap": True, "spacing": "Small"},
            ],
        }
        if link:
            card["actions"] = [{"type": "Action.OpenUrl", "title": "Open in StreamInsight", "url": link}]
        return channel["url"], {
            "type": "message",
            "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "contentUrl": None, "content": card}],
        }
    text = f"<b>{html.escape(title)}</b>" + "".join("\n" + html.escape(line) for line in lines)
    text += f"\n<i>{html.escape(' · '.join(meta))}</i>"
    if link:
        text += f'\n<a href="{html.escape(link)}">Open in StreamInsight</a>'
    payload: dict[str, Any] = {
        "chat_id": channel["chat_id"],
        "text": text[:4000],
        "parse_mode": "HTML",
        "link_preview_options": {"is_disabled": True},
    }
    if channel.get("thread_id"):
        payload["message_thread_id"] = channel["thread_id"]
    return f"https://api.telegram.org/bot{channel['bot_token']}/sendMessage", payload


def instance(cfg: dict[str, Any]) -> str:
    return cfg.get("instance_name") or platform.node() or "StreamInsight"


# ------------------------------------------------------------------ email: text helpers and settings
def _header_text(value: Any, limit: int = 200) -> str:
    """One line of printable text: control characters (CR, LF, NUL, C1) and bidi overrides become spaces; whitespace collapsed."""
    return _short(EMAIL_CTRL.sub(" ", str(value or "")), limit)


def _forbidden_ip(ip: Any) -> bool:
    mapped = getattr(ip, "ipv4_mapped", None)
    if mapped is not None:
        ip = mapped
    return bool(ip.is_unspecified or ip.is_multicast or ip.is_link_local or str(ip) in ("255.255.255.255", "fd00:ec2::254"))


def _addr(value: Any, name: str) -> str:
    text = str(value or "").strip()
    local, _, domain = text.partition("@")
    ok = bool(EMAIL_ADDR.fullmatch(text)) and len(local) <= 64 and len(domain) <= 253 and ".." not in local
    if ok:
        try:
            ok = Address(addr_spec=text).addr_spec == text
        except Exception:
            ok = False
    if not ok:
        raise ValueError(f"{name}: “{_header_text(text, 60)}” is not a valid email address")
    return text


def _addresses(value: Any, name: str) -> list[str]:
    if value is None:
        parts: list[str] = []
    elif isinstance(value, str):
        parts = re.split(r"[,;\s]+", value)
    elif isinstance(value, (list, tuple)):
        parts = [p for item in value for p in re.split(r"[,;\s]+", str(item))]
    else:
        raise ValueError(f"{name}: recipients must be a list of email addresses")
    if len(parts) > 500:
        raise ValueError(f"{name}: at most {MAX_RECIPIENTS} recipients are supported")
    found: list[str] = []
    seen: set[str] = set()
    for part in parts:
        if not part.strip():
            continue
        address = _addr(part, name)
        if address.lower() not in seen:
            seen.add(address.lower())
            found.append(address)
    return found


def _mail_host(value: Any, name: str) -> str:
    host = str(value or "").strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1]
    if not host:
        raise ValueError(f"{name}: enter the mail server host name")
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        if len(host) > 253 or not MAIL_HOST.fullmatch(host):
            raise ValueError(f"{name}: “{_header_text(host, 60)}” is not a valid server name (no http://, path or port)") from None
        return host.lower()
    if _forbidden_ip(ip):
        raise ValueError(f"{name}: {host} cannot be used as a mail server (unspecified, multicast or link-local address)")
    return str(ip)


def _plain(value: Any, limit: int, label: str, name: str, default: str = "") -> str:
    text = str(default if value is None else value).strip()
    if EMAIL_CTRL.search(text):
        raise ValueError(f"{name}: {label} must not contain line breaks or control characters")
    if len(text) > limit:
        raise ValueError(f"{name}: {label} is too long (at most {limit} characters)")
    return text


def _ca_pem(value: Any, name: str) -> str:
    pem = str(value or "").replace("\r\n", "\n").strip()
    if not pem:
        return ""
    if len(pem) > MAX_CA_PEM:
        raise ValueError(f"{name}: the CA certificate is too long (at most {MAX_CA_PEM} characters)")
    blocks = re.findall(r"-----BEGIN ([A-Z0-9 ]+)-----", pem)
    if not blocks or any(b != "CERTIFICATE" for b in blocks):
        raise ValueError(f"{name}: the CA certificate must be PEM text made of -----BEGIN CERTIFICATE----- blocks only")
    try:
        ssl.create_default_context(cadata=pem)
    except (ssl.SSLError, ValueError):
        raise ValueError(f"{name}: the CA certificate is not valid PEM") from None
    return pem + "\n"


def normalise_email(data: dict[str, Any], old: dict[str, Any], name: str) -> dict[str, Any]:
    """Validated email fields for one destination. A saved password or client secret is kept only while the endpoint and account are unchanged."""
    transport = str(data.get("transport") or "smtp")
    if transport not in EMAIL_TRANSPORTS:
        raise ValueError(f"{name}: choose SMTP server or Microsoft 365 (Graph)")
    out: dict[str, Any] = {"transport": transport}
    if transport == "smtp":
        host = _mail_host(data.get("host"), name)
        security = str(data.get("security") or "starttls")
        if security not in SMTP_SECURITY:
            raise ValueError(f"{name}: security must be STARTTLS, TLS or none")
        raw_port = data.get("port")
        try:
            port = SMTP_DEFAULT_PORT[security] if raw_port in (None, "") else int(raw_port)
        except (TypeError, ValueError):
            raise ValueError(f"{name}: the port must be a number") from None
        if port not in SMTP_PORTS:
            raise ValueError(f"{name}: port {port} is not a mail port ({', '.join(str(p) for p in SMTP_PORTS)})")
        auth = str(data.get("auth") or "login")
        if auth not in ("login", "none"):
            raise ValueError(f"{name}: sign-in must be an account or none")
        if auth == "login" and security == "none":
            raise ValueError(f"{name}: use STARTTLS or TLS when signing in")
        verify = bool(data.get("tls_verify", True))
        username = password = ""
        if auth == "login":
            username = _plain(data.get("username"), 256, "the user name", name)
            if not username:
                raise ValueError(f"{name}: enter the account user name")
            password = str(data.get("password") or "")
            if not password:
                same = old.get("transport") == "smtp" and all(
                    old.get(k, True if k == "tls_verify" else None) == v
                    for k, v in (("host", host), ("port", port), ("username", username), ("security", security), ("tls_verify", verify))
                )
                if not old.get("password"):
                    raise ValueError(f"{name}: enter the password")
                if not same:
                    raise ValueError(f"{name}: enter the password again — the server or account changed")
                password = old["password"]
            if len(password) > 512 or "\0" in password:
                raise ValueError(f"{name}: the password is too long or invalid (at most 512 characters)")
        out.update(host=host, port=port, security=security, auth=auth, username=username, password=password, tls_verify=verify, ca_pem=_ca_pem(data.get("ca_pem"), name))
        default_from = username if EMAIL_ADDR.fullmatch(username) else ""
    else:
        tenant = str(data.get("tenant_id") or "").strip()
        if not (GUID.fullmatch(tenant) or ("." in tenant and len(tenant) <= 253 and MAIL_HOST.fullmatch(tenant))):
            raise ValueError(f"{name}: the Directory (tenant) ID should be a GUID or a domain such as contoso.onmicrosoft.com")
        client = str(data.get("client_id") or "").strip()
        if not GUID.fullmatch(client):
            raise ValueError(f"{name}: the Application (client) ID should be a GUID")
        sender = _addr(data.get("sender"), name)
        secret = str(data.get("client_secret") or "")
        if not secret:
            if not old.get("client_secret"):
                raise ValueError(f"{name}: enter the client secret")
            if not (old.get("transport") == "graph" and old.get("tenant_id") == tenant and old.get("client_id") == client):
                raise ValueError(f"{name}: enter the client secret again — the tenant or application changed")
            secret = old["client_secret"]
        if len(secret) > 512 or "\0" in secret:
            raise ValueError(f"{name}: the client secret is too long or invalid (at most 512 characters)")
        out.update(tenant_id=tenant, client_id=client, client_secret=secret, sender=sender)
        default_from = sender
    from_value = str(data.get("from_addr") or "").strip() or default_from
    if not from_value:
        raise ValueError(f"{name}: enter the From address")
    out["from_addr"] = _addr(from_value, name)
    out["from_name"] = _plain(data.get("from_name") or None, 80, "the From name", name, "StreamInsight") or "StreamInsight"
    reply = str(data.get("reply_to") or "").strip()
    out["reply_to"] = _addr(reply, name) if reply else ""
    recipients: dict[str, list[str]] = {}
    taken: set[str] = set()
    for key in ("to", "cc", "bcc"):
        recipients[key] = [a for a in _addresses(data.get(key), name) if a.lower() not in taken]
        taken |= {a.lower() for a in recipients[key]}
    total = sum(len(v) for v in recipients.values())
    if not total:
        raise ValueError(f"{name}: add at least one recipient")
    if total > MAX_RECIPIENTS:
        raise ValueError(f"{name}: at most {MAX_RECIPIENTS} recipients are supported (you have {total})")
    out.update(recipients)
    out["subject_prefix"] = _plain(data.get("subject_prefix"), 40, "the subject prefix", name, DEFAULT_SUBJECT_PREFIX)
    interval = data.get("min_interval_s")
    out["min_interval_s"] = _int({"min_interval_s": 60 if interval in (None, "") else interval}, "min_interval_s", 0, 3600, f"{name}: minimum time between emails")
    fmt = str(data.get("format") or "html")
    if fmt not in ("html", "text"):
        raise ValueError(f"{name}: format must be HTML or text")
    out["format"] = fmt
    return out


# ------------------------------------------------------------------ email: rendering
def _is_server(item: dict[str, Any]) -> bool:
    """Server health item (alarm items carry a priority, input events an INPUT_* code)."""
    return "priority" not in item and bool(item.get("code")) and item["code"] not in ("INPUT_DOWN", "INPUT_RESTORED")


def _email_counts(items: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        counts[item["severity"]] = counts.get(item["severity"], 0) + 1
    return {sev: counts[sev] for sev in ORDER if sev in counts}


def _email_count_text(items: list[dict[str, Any]]) -> str:
    return ", ".join(f"{n} {EMAIL_WORD[sev][2]}" for sev, n in _email_counts(items).items())


def _email_inputs(items: list[dict[str, Any]]) -> list[str]:
    names: list[str] = []
    for item in items:
        name = _header_text(item["subject"], 80)
        if not _is_server(item) and name not in names:
            names.append(name)
    return names


def _email_worst(items: list[dict[str, Any]]) -> str:
    return min((i["severity"] for i in items), key=ORDER.index)


def _email_subject(channel: dict[str, Any], items: list[dict[str, Any]], cfg: dict[str, Any], test: Any = None) -> str:
    prefix = _header_text(channel.get("subject_prefix", DEFAULT_SUBJECT_PREFIX), 40)
    if test is not None:
        body = f"Test email · {instance(cfg)}"
    elif len(items) == 1:
        item = items[0]
        body = f"{EMAIL_WORD[item['severity']][0]} · {_header_text(item['subject'], 80)} — {_header_text(item['title'], 80)} ({instance(cfg)})"
    else:
        inputs = _email_inputs(items)
        part = f" · {len(inputs)} input{'s' if len(inputs) != 1 else ''}" if inputs else ""
        body = f"{_email_count_text(items)}{part} · {instance(cfg)}"
    return _header_text(f"{prefix} {body}" if prefix else body, 200)


def _email_duration(item: dict[str, Any]) -> str:
    since, severity, code = item.get("since"), item["severity"], str(item.get("code") or "")
    if since is not None and severity in ("ok", "repeat"):
        return _duration(item["ts"] - since)
    base = code[:-3] if code.endswith("_OK") else code
    if severity != "ok" and (code == "INPUT_DOWN" or code in channel_status.CONTENT_FAULTS or (_is_server(item) and base in STATEFUL_HEALTH and base == code)):
        return "ongoing"
    return "–"


def _email_code(item: dict[str, Any]) -> str:
    code = str(item.get("code") or "")
    return _meta_code(code) if item.get("priority") and code else code


def _email_safe_link(link: Any) -> str:
    text = str(link or "").strip()
    parsed = urlparse(text)
    if EMAIL_CTRL.search(text) or " " in text or parsed.scheme not in ("http", "https") or not parsed.hostname:
        return ""
    return text


def _email_head(channel: dict[str, Any], items: list[dict[str, Any]], cfg: dict[str, Any], test: Any = None) -> tuple[str, str, str, str]:
    """(severity, banner word, headline, when line)"""
    first, last = min(i["ts"] for i in items), max(i["ts"] for i in items)
    when = _when(first) if len(items) == 1 or int(first) == int(last) else f"{_when(first)} – {time.strftime('%H:%M:%S', time.localtime(last))}"
    when = f"{when} · {_header_text(instance(cfg), 80)}"
    if test is not None:
        return "ok", "TEST", "Test email", when
    severity = _email_worst(items)
    if len(items) == 1:
        return severity, EMAIL_WORD[severity][0], f"{_header_text(items[0]['title'], 120)} — {_header_text(items[0]['subject'], 120)}", when
    inputs = _email_inputs(items)
    origin = f"{len(inputs)} input{'s' if len(inputs) != 1 else ''}" if inputs else "this server"
    if inputs and any(_is_server(i) for i in items):
        origin += " and the server"
    return severity, EMAIL_WORD[severity][0], f"{len(items)} notifications from {origin}", when


def _email_summary(items: list[dict[str, Any]]) -> tuple[list[str], list[str]]:
    """(inputs still down in this batch, server conditions that are not recovered)"""
    down: list[str] = []
    for item in sorted(items, key=lambda i: i["ts"]):
        name = _header_text(item["subject"], 80)
        if item.get("code") == "INPUT_DOWN" and name not in down:
            down.append(name)
        elif item.get("code") == "INPUT_RESTORED" and name in down:
            down.remove(name)
    server = [f"{_header_text(i['title'], 80)} ({i['severity']})" for i in items if _is_server(i) and i["severity"] != "ok"]
    return down, list(dict.fromkeys(server))


def _email_zone(ts: float) -> str:
    stamp = time.localtime(ts)
    offset = time.strftime("%z", stamp)
    return f"{time.strftime('%Z', stamp)} (UTC{offset[:3]}:{offset[3:]})" if offset else time.strftime("%Z", stamp)


def _email_test_rows(channel: dict[str, Any]) -> list[tuple[str, str]]:
    """What a test email reports about the effective settings (never a secret)."""
    count = len(channel["to"]) + len(channel["cc"]) + len(channel["bcc"])
    rows = [("Transport", EMAIL_TRANSPORTS[channel["transport"]])]
    if channel["transport"] == "smtp":
        label = {"starttls": "STARTTLS", "tls": "TLS", "none": "none"}[channel["security"]]
        rows += [
            ("Server", f"{channel['host']}:{channel['port']}"),
            ("Security", label),
            ("Certificate check", "off (insecure)" if channel["security"] != "none" and not channel["tls_verify"] else "n/a" if channel["security"] == "none" else "on" + (" · custom CA" if channel["ca_pem"] else "")),
            ("Account", channel["username"] if channel["auth"] == "login" else "none (relay by address)"),
        ]
    else:
        rows += [("Sender mailbox", channel["sender"]), ("Tenant", channel["tenant_id"])]
    rows += [("From", f"{channel['from_name']} <{channel['from_addr']}>"), ("Recipients", str(count))]
    return [(k, _header_text(v, 120)) for k, v in rows]


def _email_ordered(items: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], int]:
    ordered = sorted(items, key=lambda i: (ORDER.index(i["severity"]), i["ts"]))
    return ordered[:EMAIL_ROWS], max(len(ordered) - EMAIL_ROWS, 0)


def _email_text(channel: dict[str, Any], items: list[dict[str, Any]], cfg: dict[str, Any], test: Any = None) -> str:
    severity, word, headline, when = _email_head(channel, items, cfg, test)
    shown, hidden = _email_ordered(items)
    lines = [f"{word} · {headline}", when]
    if test is None:
        lines.append(_email_count_text(items))
        down, server = _email_summary(items)
        if down:
            lines.append("Inputs down now: " + ", ".join(down))
        if server:
            lines.append("Server: " + ", ".join(server))
    else:
        lines += [""] + [f"{k + ':':<19}{v}" for k, v in test]
    for sev in ORDER:
        group = [i for i in shown if i["severity"] == sev]
        if not group:
            continue
        lines += ["", f"{EMAIL_WORD[sev][1].upper()} ({sum(1 for i in items if i['severity'] == sev)})"]
        for item in group:
            stamp = time.strftime("%H:%M:%S", time.localtime(item["ts"]))
            source = _header_text(item["subject"], 60) + (" (server)" if _is_server(item) else "")
            lines += textwrap.wrap(f"{stamp}  {source} — {_header_text(item['title'], 120)}", 78, initial_indent="  ", subsequent_indent=" " * 12) or [""]
            if item.get("text"):
                lines += textwrap.wrap(_header_text(item["text"], MAX_TEXT), 78, initial_indent=" " * 12, subsequent_indent=" " * 12)
            for key in ("action", "detail"):
                if item.get(key):
                    lines += textwrap.wrap(_header_text(item[key], MAX_TEXT), 78, initial_indent=" " * 12, subsequent_indent=" " * 12)
            detail = " · ".join(p for p in (_email_code(item), _email_duration(item)) if p and p != "–")
            if detail:
                lines.append(" " * 12 + detail)
    if hidden:
        lines += ["", f"+{hidden} more event{'s' if hidden != 1 else ''} not shown"]
    base = _email_safe_link(cfg.get("public_url"))
    if base:
        lines += ["", f"Open: {base}/#{'health' if all(_is_server(i) for i in items) else 'alarms'}"]
    why = "you sent a test from the destination dialog" if test is not None else "events matched your notification rules"
    lines += [
        "--",
        f"Times are {_email_zone(min(i['ts'] for i in items))}. StreamInsight {_header_text(instance(cfg), 80)} · destination “{_header_text(channel['name'], 60)}” · sent because {why}.",
        "This mailbox is not monitored; replies are not read.",
    ]
    return "\n".join(lines) + "\n"


def _email_html(channel: dict[str, Any], items: list[dict[str, Any]], cfg: dict[str, Any], preheader: str, test: Any = None) -> str:
    e = lambda s: html.escape(str(s), quote=True)  # noqa: E731
    severity, word, headline, when = _email_head(channel, items, cfg, test)
    shown, hidden = _email_ordered(items)
    banner = EMAIL_TINT["ok" if test is not None else severity][4]
    inst = _header_text(instance(cfg), 80)
    muted, line = "#60636a", "#e6e7e9"
    dark = "\n".join(
        f".si-t-{sev}{{background:{t[2]} !important;color:{t[3]} !important}}" for sev, t in EMAIL_TINT.items()
    )
    parts = [
        '<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">',
        '<meta name="color-scheme" content="light dark"><meta name="supported-color-schemes" content="light dark">',
        f"<title>{e(_email_subject(channel, items, cfg, test))}</title>",
        "<style>:root{color-scheme:light dark;supported-color-schemes:light dark}@media (prefers-color-scheme: dark){\n"
        ".si-bg{background:#121315 !important}.si-card{background:#1e1f22 !important;border-color:#34373c !important;color:#e8e9eb !important}\n"
        ".si-muted{color:#a3a7ae !important}.si-line{border-color:#34373c !important}.si-link{color:#8ab4f8 !important}\n"
        f"{dark}}}</style></head>",
        '<body class="si-bg" style="margin:0;padding:0;background:#eef0f2;-webkit-text-size-adjust:100%;">',
        f'<div style="display:none;max-height:0;overflow:hidden;opacity:0;color:#eef0f2;font-size:1px;line-height:1px;">{e(preheader)}{"&#847;&zwnj;&nbsp;" * 20}</div>',
        '<table role="presentation" class="si-bg" width="100%" cellpadding="0" cellspacing="0" border="0" style="background:#eef0f2;"><tr><td align="center" style="padding:24px 12px;">',
        '<!--[if mso]><table role="presentation" width="720" cellpadding="0" cellspacing="0" border="0"><tr><td><![endif]-->',
        '<table role="presentation" class="si-card" width="100%" cellpadding="0" cellspacing="0" border="0" style="max-width:720px;background:#ffffff;border:1px solid #d8dadd;'
        'border-radius:6px;font-family:Segoe UI,Helvetica,Arial,sans-serif;color:#202020;">',
        '<tr><td style="background:#181818;padding:14px 24px;border-radius:6px 6px 0 0;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0"><tr>'
        '<td style="font-size:16px;font-weight:700;color:#ffdb1c;letter-spacing:.3px;">&#9646;&#9646;&#9646; StreamInsight</td>'
        f'<td align="right" style="font-size:13px;color:#c9cbcf;">{e(inst)} · {"Test email" if test is not None else "Alert notification"}</td></tr></table></td></tr>',
        f'<tr><td style="background:{banner};padding:18px 24px;"><div style="font-size:12px;font-weight:700;color:#ffffff;text-transform:uppercase;letter-spacing:1px;">{e(word)}</div>'
        f'<div style="font-size:22px;line-height:28px;font-weight:700;color:#ffffff;margin-top:4px;">{e(headline)}</div>'
        f'<div style="font-size:14px;color:#ffffff;margin-top:6px;">{e(when).replace(" · ", " &nbsp;·&nbsp; ")}</div></td></tr>',
    ]
    if test is not None:
        parts.append('<tr><td style="padding:18px 24px 6px 24px;"><table role="presentation" cellpadding="0" cellspacing="0" border="0" style="font-size:13px;line-height:20px;">')
        parts += [
            f'<tr><td class="si-muted" style="padding:0 16px 2px 0;color:{muted};">{e(k)}</td><td style="padding:0 0 2px 0;font-weight:600;">{e(v)}</td></tr>' for k, v in test
        ]
        parts.append("</table></td></tr>")
    else:
        chips = "\n".join(
            f'<td style="padding:0 8px 8px 0;"><span class="si-t-{sev}" style="display:inline-block;padding:6px 12px;border-radius:14px;background:{EMAIL_TINT[sev][0]};'
            f'color:{EMAIL_TINT[sev][1]};font-size:13px;font-weight:700;">{n} {e(EMAIL_WORD[sev][2])}</span></td>'
            for sev, n in _email_counts(items).items()
        )
        down, server = _email_summary(items)
        facts = []
        if down:
            facts.append(f"<b>Inputs down now:</b> {e(', '.join(down))}.")
        if server:
            facts.append(f"<b>Server:</b> {e(', '.join(server))}.")
        parts.append(
            f'<tr><td style="padding:18px 24px 6px 24px;"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr>{chips}</tr></table>'
            + (f'<p style="margin:6px 0 0 0;font-size:14px;line-height:21px;">{"&nbsp; ".join(facts)}</p>' if facts else "")
            + "</td></tr>"
        )
    th = f'padding:8px 8px;border-bottom:2px solid #d8dadd;color:{muted};font-weight:600;'
    parts.append(
        '<tr><td style="padding:12px 24px 4px 24px;"><table role="presentation" width="100%" cellpadding="0" cellspacing="0" border="0" style="border-collapse:collapse;font-size:13px;line-height:18px;">'
        f'<tr><th align="left" class="si-muted si-line" style="{th}width:76px;">Time</th><th align="left" class="si-muted si-line" style="{th}width:130px;">Input / source</th>\n'
        f'<th align="left" class="si-muted si-line" style="{th}">Event</th><th align="left" class="si-muted si-line" style="{th}width:140px;">Code</th>\n'
        f'<th align="right" class="si-muted si-line" style="{th}width:64px;">Duration</th></tr>'
    )
    cell = f"padding:8px;border-bottom:1px solid {line};"
    mono = "font-family:Consolas,Menlo,monospace;"
    for sev in ORDER:
        group = [i for i in shown if i["severity"] == sev]
        if not group:
            continue
        bg, fg = EMAIL_TINT[sev][:2]
        parts.append(
            f'<tr><td colspan="5" class="si-t-{sev}" style="padding:14px 8px 6px 8px;border-left:4px solid {EMAIL_TINT[sev][4]};background:{bg};color:{fg};font-weight:700;font-size:13px;">'
            f'{e(EMAIL_WORD[sev][1])} ({sum(1 for i in items if i["severity"] == sev)})</td></tr>'
        )
        for item in group:
            stamp = time.strftime("%H:%M:%S", time.localtime(item["ts"]))
            name = e(_header_text(item["subject"], 80))
            link = _email_safe_link(item.get("link"))
            source = f'<a class="si-link" href="{e(link)}" style="color:#285ea8;text-decoration:none;font-weight:600;">{name}</a>' if link else f'<span style="font-weight:600;">{name}</span>'
            if _is_server(item):
                source += f' <span class="si-muted" style="color:{muted};">(server)</span>'
            text = _header_text(item["text"], MAX_TEXT) if item.get("text") else ""
            action = _header_text(item["action"], MAX_TEXT) if item.get("action") else ""
            detail = _header_text(item["detail"], MAX_TEXT) if item.get("detail") else ""
            parts.append(
                f'<tr><td valign="top" class="si-muted si-line" style="{cell}{mono}color:{muted};">{stamp}</td>\n'
                f'<td valign="top" class="si-line" style="{cell}">{source}</td>\n'
                f'<td valign="top" class="si-line" style="{cell}"><b>{e(_header_text(item["title"], 120))}</b>'
                + (f'<br><span class="si-muted" style="color:{muted};">{e(text)}</span>' if text else "")
                + (f"<br>{e(action)}" if action else "")
                + (f'<br><span class="si-muted" style="color:{muted};font-size:11px;">{e(detail)}</span>' if detail else "")
                + "</td>\n"
                f'<td valign="top" class="si-muted si-line" style="{cell}{mono}font-size:12px;color:{muted};">{e(_email_code(item))}</td>\n'
                f'<td valign="top" align="right" class="si-muted si-line" style="{cell}color:{muted};">{e(_email_duration(item))}</td></tr>'
            )
    if hidden:
        parts.append(f'<tr><td colspan="5" class="si-muted" style="padding:10px 8px;color:{muted};">+{hidden} more event{"s" if hidden != 1 else ""} not shown</td></tr>')
    parts.append("</table></td></tr>")
    base = _email_safe_link(cfg.get("public_url"))
    if base:
        target = f"{base}/#{'health' if all(_is_server(i) for i in items) else 'alarms'}"
        label = "Open health in StreamInsight" if target.endswith("#health") else "Open alarms in StreamInsight"
        parts.append(
            '<tr><td style="padding:18px 24px 6px 24px;"><table role="presentation" cellpadding="0" cellspacing="0" border="0"><tr><td bgcolor="#181818" style="border-radius:4px;">'
            f'<a href="{e(target)}" style="display:inline-block;padding:10px 18px;font-size:14px;font-weight:700;color:#ffdb1c;text-decoration:none;border-radius:4px;">{label}</a></td></tr></table></td></tr>'
        )
    why = "you sent a test from the destination dialog" if test is not None else "events matched your notification rules"
    parts.append(
        f'<tr><td class="si-muted si-line" style="padding:18px 24px 20px 24px;border-top:1px solid {line};font-size:12px;line-height:18px;color:{muted};">'
        f'Times are {e(_email_zone(min(i["ts"] for i in items)))}. Sent by StreamInsight on <b>{e(inst)}</b> to destination “{e(_header_text(channel["name"], 60))}” because {why}. '
        "Change recipients or rules in StreamInsight → Notifications. This mailbox is not monitored; replies are not read.</td></tr>"
        '</table><!--[if mso]></td></tr></table><![endif]--></td></tr></table></body></html>'
    )
    return "\n".join(parts)


def render_email(channel: dict[str, Any], items: list[dict[str, Any]], cfg: dict[str, Any], test: Any = None) -> dict[str, Any]:
    """Subject, plain text and HTML for one notification or a grouped burst. `test` (rows from _email_test_rows) makes it a test email."""
    severity = "ok" if test is not None else _email_worst(items)
    if len(items) == 1:
        item = items[0]
        preheader = f"{_header_text(item['title'], 100)} — {_header_text(item['subject'], 100)}" + (f": {_header_text(item['text'], 120)}" if item.get("text") else "")
    else:
        inputs = _email_inputs(items)
        first, last = min(i["ts"] for i in items), max(i["ts"] for i in items)
        names = ", ".join(inputs[:3]) + (f" and {len(inputs) - 3} more" if len(inputs) > 3 else "")
        preheader = f"{len(items)} events" + (f" on {names}" if names else "") + f" between {time.strftime('%H:%M:%S', time.localtime(first))} and {time.strftime('%H:%M:%S %Z', time.localtime(last))} on {_header_text(instance(cfg), 60)}"
    if test is not None:
        preheader = f"Test email from StreamInsight {_header_text(instance(cfg), 60)}"
    return {
        "subject": _email_subject(channel, items, cfg, test),
        "text": _email_text(channel, items, cfg, test),
        "html": _email_html(channel, items, cfg, preheader, test),
        "preheader": preheader,
        "count": len(items),
        "severity": severity,
        "instance": _header_text(instance(cfg), 80),
    }


def _sample_items(cfg: dict[str, Any], sample: str, now: float) -> list[dict[str, Any]]:
    """Invented items for the preview dialog."""
    base = cfg.get("public_url") or ""
    link = lambda view: f"{base}/#{view}" if base else ""  # noqa: E731
    inst = instance(cfg)

    def item(severity: str, ago: float, subject: str, title: str, text: str, code: str, priority: int | None = None, since: float | None = None,
             **extra: str) -> dict[str, Any]:
        found = {"severity": severity, "subject": subject, "title": title, "text": text, "meta": [code, _when(now - ago), inst], "ts": now - ago,
                 "link": link("health" if subject == inst else "alarms"), "code": code, **extra}
        if priority:
            found["priority"] = priority
        if since is not None:
            found["since"] = since
        return found

    def down(ago: float, subject: str, text: str, cause: str, since: float, variant: str | None = None) -> dict[str, Any]:
        return item("critical", ago, subject, "Input down", text, "INPUT_DOWN", since=since, **_advice(cause, variant))

    def alarm(severity: str, ago: float, subject: str, code: str, priority: int, message: str) -> dict[str, Any]:
        texts = _alarm_texts(code, priority, message)
        return item(severity, ago, subject, texts.pop("title"), texts.pop("text"), code, priority, **texts)

    if sample == "single":
        return [down(0, "Sports 1 HD", "No sound for 15 s.", "PID_ERROR", now - 15, "audio")]
    repeated = alarm("repeat", 33, "Movies East", "CC_error", 1, "CC discontinuity on PID 256 (0x0100)")
    repeated.update(title=f"{repeated['title']} repeated 14× in 15 min", text=f"Last: {repeated.pop('detail', '')}", since=now - 33 - 900)
    return [
        down(173, "Sports 1 HD", "No sound for 15 s.", "PID_ERROR", now - 188, "audio"),
        down(94, "News 24", "No signal for 15 s.", "NO_SIGNAL", now - 109),
        alarm("critical", 72, "Movies East", "CC_error", 1, "CC discontinuity on PID 256 (0x0100), 12 packets"),
        alarm("warning", 136, "Kids Channel", "PCR_ACCURACY", 2, "PCR accuracy 620 ns exceeds 500 ns on PID 4097 (0x1001)"),
        item("warning", 44, inst, "High CPU", "CPU 93% for 2 min (threshold 90%)", "HIGH_CPU"),
        repeated,
        item("ok", 109, "Weather Now", "Input restored", "Picture and sound are arriving. Down for 4 min", "INPUT_RESTORED", since=now - 109 - 240),
        item("ok", 19, inst, "Disk space low — recovered", "/data 71% used", "DISK_LOW_OK"),
    ]


def build_message(channel: dict[str, Any], payload: dict[str, Any], include_bcc: bool = False,
                  attachments: Any = ()) -> EmailMessage:
    """RFC 5322 message: headers from the channel (all sanitised), body from render_email(). Bcc goes in the envelope, not in the headers, unless include_bcc.
    `attachments` (or `payload["attachments"]`, cycle 22 reports): (filename, mime, bytes) triples, base64 parts after the body."""
    message = EmailMessage(policy=email_policy.SMTP.clone(cte_type="7bit"))
    domain = channel["from_addr"].rpartition("@")[2]
    message["Subject"] = _header_text(payload["subject"], 200)
    message["From"] = Address(display_name=_header_text(channel.get("from_name") or "StreamInsight", 80), addr_spec=channel["from_addr"])
    if channel.get("to"):
        message["To"] = [Address(addr_spec=a) for a in channel["to"]]
    if channel.get("cc"):
        message["Cc"] = [Address(addr_spec=a) for a in channel["cc"]]
    if include_bcc and channel.get("bcc"):
        message["Bcc"] = [Address(addr_spec=a) for a in channel["bcc"]]
    if channel.get("reply_to"):
        message["Reply-To"] = Address(addr_spec=channel["reply_to"])
    message["Date"] = formatdate(time.time(), localtime=True)
    message["Message-ID"] = make_msgid(domain=domain)
    message["Auto-Submitted"] = "auto-generated"
    message["X-Auto-Response-Suppress"] = "All"
    message["X-StreamInsight-Severity"] = _header_text(payload.get("severity") or "info", 20)
    message["X-StreamInsight-Instance"] = _header_text(payload.get("instance") or "", 80)
    message["X-StreamInsight-Count"] = str(int(payload.get("count") or 1))
    message.set_content(payload["text"], charset="utf-8")
    if channel.get("format", "html") != "text":
        message.add_alternative(payload["html"], subtype="html", charset="utf-8")
    for filename, mime, data in (attachments or payload.get("attachments") or ()):
        maintype, _, subtype = str(mime or "application/octet-stream").partition("/")
        message.add_attachment(bytes(data), maintype=maintype or "application", subtype=subtype or "octet-stream",
                               filename=_header_text(filename, 120) or "report")
    return message


# ------------------------------------------------------------------ email: transports (network I/O)
def _scrub(text: str, channel: dict[str, Any]) -> str:
    """Replace every secret of the channel, raw and in the encodings a protocol exchange could carry, with <secret> (bot tokens keep <token>)."""
    text = str(text).replace(channel.get("bot_token") or "\0", "<token>")
    user = str(channel.get("username") or "")
    for field in SECRET_FIELDS:
        value = str(channel.get(field) or "")
        if not value or field == "bot_token":
            continue
        forms = {value, quote(value, safe="")}
        for raw in (value, f"\0{user}\0{value}", f"{user}\0{value}", f"{user}\0{user}\0{value}"):
            forms.add(base64.b64encode(raw.encode()).decode())
            forms.add(base64.b64encode(raw.encode()).decode().rstrip("="))
        for form in sorted(forms, key=len, reverse=True):
            text = text.replace(form, "<secret>")
    return text


def _tls_context(channel: dict[str, Any]) -> ssl.SSLContext:
    context = ssl.create_default_context()
    context.minimum_version = ssl.TLSVersion.TLSv1_2
    if channel.get("ca_pem"):
        context.load_verify_locations(cadata=channel["ca_pem"])
    if channel.get("tls_verify") is False:
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
    return context


def _check_addr(host: str, port: int) -> str:
    """Resolve host and refuse unspecified, multicast and link-local (cloud metadata) addresses. Returns the address to connect to."""
    try:
        infos = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise DeliveryError(f"cannot resolve {_header_text(host, 80)}: {_header_text(getattr(exc, 'strerror', None) or exc, 100)}", retry=True) from None
    allowed = []
    for info in infos:
        try:
            ip = ipaddress.ip_address(str(info[4][0]).split("%")[0])
        except ValueError:
            continue
        if not _forbidden_ip(ip):
            allowed.append(str(ip))
    if not allowed:
        raise DeliveryError(f"{_header_text(host, 80)} resolves to an address that cannot be used as a mail server", retry=False)
    return allowed[0]


def _smtp_error(exc: BaseException) -> DeliveryError:
    """Map smtplib, ssl and socket errors to a short, secret-free DeliveryError with a hint."""
    if isinstance(exc, DeliveryError):
        return exc
    say = lambda value: _header_text(value.decode(errors="replace") if isinstance(value, bytes) else value, 200)  # noqa: E731
    if isinstance(exc, ssl.SSLCertVerificationError):
        return DeliveryError(f"certificate not trusted: add the CA or check the host name ({say(exc.verify_message or exc)})", retry=False)
    if isinstance(exc, ssl.SSLError):
        return DeliveryError(f"TLS error: {say(getattr(exc, 'reason', None) or exc)}", retry=True)
    if isinstance(exc, smtplib.SMTPNotSupportedError):
        return DeliveryError(f"{say(exc)} (check the security setting: STARTTLS and sign-in must be offered by the server)", retry=False)
    if isinstance(exc, smtplib.SMTPRecipientsRefused):
        shown = "; ".join(f"{_header_text(r, 80)} ({code} {say(msg)})" for r, (code, msg) in list(exc.recipients.items())[:3])
        return DeliveryError(f"all {len(exc.recipients)} recipients refused: {shown}", retry=False)
    if isinstance(exc, smtplib.SMTPResponseException):
        code, text = int(exc.smtp_code), say(exc.smtp_error)
        if code == 535 or (isinstance(exc, smtplib.SMTPAuthenticationError) and code != 530):
            return DeliveryError(f"{code}: the server rejected the user name or password ({text})", retry=False)
        hint = ""
        if code == 530:
            hint = " — the server wants STARTTLS or a sign-in first"
        elif "5.7.60" in text:
            hint = " — this account may not send as that From address"
        elif code in (550, 554) and ("5.7.1" in text or "relay" in text.lower()):
            hint = " — the server may require From to match the account, or relaying is not allowed from this address"
        return DeliveryError(f"{code}: {text}{hint}", retry=400 <= code < 500)
    if isinstance(exc, smtplib.SMTPServerDisconnected):
        return DeliveryError(f"connection failed: server closed the connection ({say(exc)})", retry=True)
    if isinstance(exc, smtplib.SMTPException):
        return DeliveryError(f"SMTP error: {say(exc)}", retry=False)
    if isinstance(exc, UnicodeError):
        return DeliveryError("an address, user name or password contains characters this server cannot accept", retry=False)
    if isinstance(exc, OSError):
        return DeliveryError(f"connection failed: {say(getattr(exc, 'strerror', None) or exc)}", retry=True)
    return DeliveryError(f"unexpected error: {type(exc).__name__}: {say(exc)}", retry=False)


def _smtp_login(smtp: smtplib.SMTP, user: str, password: str) -> None:
    if user.isascii() and password.isascii():
        smtp.login(user, password)  # picks CRAM-MD5, PLAIN or LOGIN from what the server offers
        return
    smtp.ehlo_or_helo_if_needed()
    if "PLAIN" not in smtp.esmtp_features.get("auth", "").upper().split():
        raise DeliveryError("the user name or password has characters outside ASCII and the server does not offer AUTH PLAIN", retry=False)
    code, reply = smtp.docmd("AUTH", "PLAIN " + base64.b64encode(f"\0{user}\0{password}".encode()).decode())
    if code != 235:
        raise smtplib.SMTPAuthenticationError(code, reply)


def _smtp_send(channel: dict[str, Any], payload: dict[str, Any], timeout: float = SMTP_TIMEOUT_S, smtp_override: Any = None) -> str:
    """One connection per message: connect, EHLO, STARTTLS, AUTH, send, QUIT. Returns the acceptance detail."""
    host, port, security = channel["host"], int(channel["port"]), channel["security"]
    message = build_message(channel, payload)
    recipients = [*channel["to"], *channel["cc"], *channel["bcc"]]
    smtp: smtplib.SMTP | None = None
    try:
        if smtp_override:  # tests only: connect here, but still verify the certificate against the configured host name
            target = (str(smtp_override[0]), int(smtp_override[1])) if not isinstance(smtp_override, str) else (smtp_override.rpartition(":")[0], int(smtp_override.rpartition(":")[2]))
        else:
            target = (_check_addr(host, port), port)
        helo = payload.get("instance")
        helo = helo if helo and MAIL_HOST.fullmatch(helo) else None
        context = _tls_context(channel) if security != "none" else None
        if security == "tls":
            smtp = smtplib.SMTP_SSL(local_hostname=helo, timeout=timeout, context=context)
        else:
            smtp = smtplib.SMTP(local_hostname=helo, timeout=timeout)
        smtp._host = host  # certificate host name; the socket goes to the address checked above (no second DNS lookup)
        smtp.connect(*target)
        smtp.ehlo()
        if security == "starttls":
            smtp.starttls(context=context)  # raises SMTPNotSupportedError when not offered: never falls back to plain text
            smtp.ehlo()
        if channel["auth"] == "login":
            _smtp_login(smtp, channel["username"], channel["password"])
        refused = smtp.sendmail(channel["from_addr"], recipients, message.as_bytes())
    except (smtplib.SMTPException, OSError, UnicodeError, DeliveryError) as exc:
        raise _smtp_error(exc) from None
    finally:
        if smtp is not None:
            try:
                smtp.quit()
            except Exception:
                smtp.close()
    if refused:
        shown = "; ".join(f"{_header_text(r, 80)} ({code} {_header_text(msg.decode(errors='replace') if isinstance(msg, bytes) else msg, 120)})" for r, (code, msg) in list(refused.items())[:3])
        return f"partial: {len(refused)} of {len(recipients)} recipients refused: {shown}"
    return f"Accepted by {host}:{port} for {len(recipients)} recipient{'s' if len(recipients) != 1 else ''}"


def _http_post(url: str, body: bytes, headers: dict[str, str], timeout: float) -> tuple[int, str, str | None]:
    request = urllib.request.Request(url, body, {"User-Agent": _agent(), **headers}, method="POST")
    try:
        with urllib.request.build_opener(_NoRedirect).open(request, timeout=timeout) as response:
            return response.status, response.read(4000).decode(errors="replace"), response.headers.get("Retry-After")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read(2000).decode(errors="replace"), exc.headers.get("Retry-After") if exc.headers else None
    except (urllib.error.URLError, OSError) as exc:
        raise DeliveryError(f"connection failed: {_header_text(getattr(exc, 'reason', exc), 120)}", retry=True) from None


def _retry_after(value: str | None) -> float | None:
    try:
        return min(float(value), 300.0) if value else None
    except ValueError:
        return None


def _graph_token(channel: dict[str, Any], timeout: float = SMTP_TIMEOUT_S, endpoints: dict[str, str] | None = None) -> str:
    """OAuth2 client-credentials token, cached in memory until five minutes before it expires."""
    login = (endpoints or {}).get("login") or GRAPH_LOGIN
    key = hashlib.sha256("\0".join((channel["tenant_id"], channel["client_id"], channel["client_secret"], login)).encode()).hexdigest()
    with _GRAPH_LOCK:
        cached = _GRAPH_TOKENS.get(key)
        if cached and time.time() < cached[1] - 300:
            return cached[0]
    form = urlencode({"grant_type": "client_credentials", "client_id": channel["client_id"], "client_secret": channel["client_secret"], "scope": GRAPH_SCOPE}).encode()
    status, body, retry_after = _http_post(f"{login}/{quote(channel['tenant_id'], safe='')}/oauth2/v2.0/token", form, {"Content-Type": "application/x-www-form-urlencoded", "Accept": "application/json"}, timeout)
    try:
        data = json.loads(body)
    except ValueError:
        data = {}
    if status == 200 and isinstance(data, dict) and data.get("access_token"):
        with _GRAPH_LOCK:
            _GRAPH_TOKENS[key] = (str(data["access_token"]), time.time() + float(data.get("expires_in") or 3600))
        return str(data["access_token"])
    error = str(data.get("error") or "") if isinstance(data, dict) else ""
    detail = _header_text(data.get("error_description") if isinstance(data, dict) else "", 150)
    retry = status == 429 or status >= 500
    if error == "invalid_client":
        raise DeliveryError("client secret rejected or expired (invalid_client): create a new secret in Entra ID and enter it again", retry=False)
    if error == "unauthorized_client" or "AADSTS700016" in detail:
        raise DeliveryError("the application (client) ID is not known in this tenant (unauthorized_client)", retry=False)
    if "AADSTS90002" in detail or "AADSTS900023" in detail:
        raise DeliveryError("the Directory (tenant) ID was not found", retry=False)
    raise DeliveryError(f"token request failed: HTTP {status} {_header_text(error, 40)} {detail}".strip(), retry=retry, retry_after=_retry_after(retry_after) if retry else None)


def _graph_send(channel: dict[str, Any], payload: dict[str, Any], timeout: float = SMTP_TIMEOUT_S, endpoints: dict[str, str] | None = None) -> str:
    """Microsoft Graph sendMail with the MIME message (Bcc in the headers: Graph has no envelope)."""
    api = (endpoints or {}).get("api") or GRAPH_API
    token = _graph_token(channel, timeout, endpoints)
    body = base64.b64encode(build_message(channel, payload, include_bcc=True).as_bytes())
    status, reply, retry_after = _http_post(f"{api}/users/{quote(channel['sender'], safe='@')}/sendMail", body, {"Authorization": f"Bearer {token}", "Content-Type": "text/plain"}, timeout)
    if status in (200, 202):
        return f"Accepted by Microsoft 365 ({status})"
    try:
        error = json.loads(reply).get("error", {})
        detail = _header_text(f"{error.get('code', '')} {error.get('message', '')}", 160)
    except (ValueError, AttributeError):
        detail = _header_text(reply, 160)
    if status == 401:
        with _GRAPH_LOCK:
            _GRAPH_TOKENS.clear()
        raise DeliveryError("HTTP 401: the access token was rejected; fetching a new one", retry=True)
    hint = {
        400: " — the message was refused; check the From address and recipients",
        403: " — Mail.Send is not granted, or the sender mailbox is outside the application's RBAC scope",
        404: " — the sender mailbox was not found (use its user principal name)",
    }.get(status, "")
    raise DeliveryError(f"HTTP {status}: {detail}{hint}".strip(), retry=status in (429, 503, 504), retry_after=_retry_after(retry_after))


def send_email(
    channel: dict[str, Any],
    payload: dict[str, Any],
    timeout: float = SMTP_TIMEOUT_S,
    endpoints: dict[str, str] | None = None,
    smtp_override: Any = None,
) -> str:
    """Deliver one rendered email; returns what the server said. `endpoints` and `smtp_override` redirect traffic in tests only."""
    try:
        if channel.get("transport") == "graph":
            return _graph_send(channel, payload, timeout, endpoints)
        return _smtp_send(channel, payload, timeout, smtp_override)
    except DeliveryError:
        raise
    except Exception as exc:  # a bug or odd input must become a logged failure, never a silent dead sender thread
        raise _smtp_error(exc) from None


# ------------------------------------------------------------------ settings
def _int(data: dict[str, Any], key: str, low: int, high: int, label: str) -> int:
    try:
        value = int(data.get(key, DEFAULTS.get(key, low)))
    except (TypeError, ValueError):
        raise ValueError(f"{label} must be a whole number") from None
    if not low <= value <= high:
        raise ValueError(f"{label} must be between {low} and {high}")
    return value


def _url(value: Any, label: str) -> str:
    value = str(value or "").strip().rstrip("/")
    if value:
        parsed = urlparse(value)
        if parsed.scheme not in ("http", "https") or not parsed.hostname:
            raise ValueError(f"{label} must be an http:// or https:// address")
    return value


def _name(value: Any, label: str) -> str:
    value = " ".join(str(value or "").split())
    if not value:
        raise ValueError(f"{label} needs a name")
    return value[:60]


def normalise_channel(data: dict[str, Any], previous: dict[str, dict[str, Any]]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("each destination must be an object")
    kind = data.get("type")
    if kind not in TYPES:
        raise ValueError("destination type must be Microsoft Teams, Slack, Telegram or email")
    cid = data.get("id") if isinstance(data.get("id"), str) and ID.fullmatch(data["id"]) else secrets.token_hex(4)
    name = _name(data.get("name"), "Destination")
    old = previous.get(cid) if previous.get(cid, {}).get("type") == kind else {}
    channel: dict[str, Any] = {"id": cid, "type": kind, "name": name, "enabled": bool(data.get("enabled", True))}
    if kind in ("teams", "slack"):
        url = str(data.get("url") or "").strip() or old.get("url", "")
        parsed = urlparse(url)
        host = (parsed.hostname or "").lower()
        if not url:
            raise ValueError(f"{name}: paste the webhook URL")
        if parsed.scheme != "https":
            raise ValueError(f"{name}: the webhook URL must start with https://")
        if kind == "teams" and not host.endswith(TEAMS_HOST_SUFFIXES):
            raise ValueError(f"{name}: this is not a Teams Workflows webhook URL (expected …logic.azure.com or …powerplatform.com)")
        if kind == "slack" and (host not in SLACK_HOSTS or not parsed.path.startswith("/services/")):
            raise ValueError(f"{name}: this is not a Slack incoming webhook URL (expected https://hooks.slack.com/services/…)")
        channel["url"] = url
    elif kind == "email":
        channel.update(normalise_email(data, old, name))
    else:
        token = str(data.get("bot_token") or "").strip() or old.get("bot_token", "")
        chat = str(data.get("chat_id") or "").strip()
        if not TELEGRAM_TOKEN.fullmatch(token):
            raise ValueError(f"{name}: the bot token should look like 123456789:AA… (from @BotFather)")
        if not TELEGRAM_CHAT.fullmatch(chat):
            raise ValueError(f"{name}: the chat ID should be a number such as -1001234567890 or @channelname")
        thread = data.get("thread_id")
        channel.update({"bot_token": token, "chat_id": chat, "thread_id": None})
        if thread not in (None, "", 0, "0"):
            try:
                channel["thread_id"] = int(thread)
            except (TypeError, ValueError):
                raise ValueError(f"{name}: topic ID must be a number") from None
    return channel


def normalise(data: dict[str, Any], previous: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(data, dict):
        raise ValueError("settings must be an object")
    cfg: dict[str, Any] = {
        "enabled": bool(data.get("enabled")),
        "instance_name": " ".join(str(data.get("instance_name") or "").split())[:60],
        "public_url": _url(data.get("public_url"), "StreamInsight address"),
        "input_down_after_s": _int(data, "input_down_after_s", 5, 3600, "Input down delay"),
        "group_window_s": _int(data, "group_window_s", 0, 120, "Grouping window"),
        "max_per_minute": _int(data, "max_per_minute", 1, 60, "Messages per minute"),
        "heartbeat_url": _url(data.get("heartbeat_url"), "Heartbeat URL"),
        "heartbeat_interval_s": _int(data, "heartbeat_interval_s", 30, 3600, "Heartbeat interval"),
    }
    channels_in = data.get("channels") or []
    rules_in = data.get("rules") or []
    if not isinstance(channels_in, list) or len(channels_in) > 20:
        raise ValueError("up to 20 destinations are supported")
    if not isinstance(rules_in, list) or len(rules_in) > 50:
        raise ValueError("up to 50 rules are supported")
    old = {c["id"]: c for c in previous.get("channels", [])}
    cfg["channels"] = [normalise_channel(c, old) for c in channels_in]
    ids = {c["id"] for c in cfg["channels"]}
    if len(ids) != len(cfg["channels"]):
        raise ValueError("destination IDs must be unique")
    rules = []
    for data_rule in rules_in:
        if not isinstance(data_rule, dict):
            raise ValueError("each rule must be an object")
        name = _name(data_rule.get("name"), "Rule")
        rid = data_rule.get("id") if isinstance(data_rule.get("id"), str) and ID.fullmatch(data_rule["id"]) else secrets.token_hex(4)
        targets = [c for c in data_rule.get("channels") or [] if c in ids]
        if not targets:
            raise ValueError(f"Rule “{name}”: choose at least one destination")
        inputs = [str(i) for i in data_rule.get("inputs") or []]
        if len(inputs) > 500 or not all(INPUT_ID.fullmatch(i) for i in inputs):
            raise ValueError(f"Rule “{name}”: invalid input selection")
        priorities = sorted({int(p) for p in data_rule.get("priorities") or [] if str(p) in ("1", "2", "3")})
        # Stored alarm codes are upper case; rules saved before cycle 23 hold e.g. "CC_error" and are migrated here.
        codes = sorted({str(c).upper() for c in data_rule.get("codes") or []})
        if len(codes) > 100 or not all(CODE.fullmatch(c) for c in codes):
            raise ValueError(f"Rule “{name}”: invalid alarm types")
        severity = data_rule.get("health_min_severity", "warning")
        if severity not in RANK:
            raise ValueError(f"Rule “{name}”: invalid health severity")
        rule = {
            "id": rid,
            "name": name,
            "enabled": bool(data_rule.get("enabled", True)),
            "channels": targets,
            "inputs": inputs,
            "alarms": bool(data_rule.get("alarms", True)),
            "priorities": priorities,
            "codes": codes,
            "input_state": bool(data_rule.get("input_state", True)),
            "health": bool(data_rule.get("health", False)),
            "health_min_severity": severity,
            "resolved": bool(data_rule.get("resolved", True)),
            "repeat_window_s": _int(data_rule, "repeat_window_s", 0, 86400, f"Rule “{name}” repeat window"),
            "repeat_digest": bool(data_rule.get("repeat_digest", True)),
        }
        if rule["alarms"] and not (priorities or codes):
            raise ValueError(f"Rule “{name}”: choose alarm priorities or types, or turn live alarms off")
        if not (rule["alarms"] or rule["input_state"] or rule["health"]):
            raise ValueError(f"Rule “{name}”: select at least one kind of notification")
        rules.append(rule)
    if len({r["id"] for r in rules}) != len(rules):
        raise ValueError("rule IDs must be unique")
    cfg["rules"] = rules
    return cfg


def public_channel(channel: dict[str, Any]) -> dict[str, Any]:
    view = {k: v for k, v in channel.items() if k not in SECRET_FIELDS}
    if channel.get("type") == "email":
        # never a hint: _hint() would echo the first and last characters of a password
        secret = channel.get("client_secret") if channel.get("transport") == "graph" else channel.get("password")
        return {**view, "hint": "", "configured": channel.get("auth") == "none" or bool(secret)}
    secret = channel.get("url") or channel.get("bot_token") or ""
    return {**view, "hint": _hint(secret), "configured": bool(secret)}


# ------------------------------------------------------------------ engine
class Notifier:
    def __init__(
        self,
        path: Path,
        streams: Callable[[], list[dict[str, Any]]],
        *,
        send: Callable[[str, dict[str, Any] | None], str] = http_request,
        send_email: Callable[[dict[str, Any], dict[str, Any]], str] = send_email,
        clock: Callable[[], float] = time.time,
        threaded: bool = True,
    ) -> None:
        self.path = Path(path)
        self.streams = streams
        self.send = send
        self.send_email = send_email
        self.clock = clock
        self.threaded = threaded
        self.lock = threading.RLock()
        self.settings: dict[str, Any] = json.loads(json.dumps(DEFAULTS))
        self.revision = ""
        self.load_error = ""
        self._load()
        self.queue: queue.Queue[tuple[str, dict[str, Any]]] = queue.Queue(maxsize=10000)
        self.dropped = 0
        self.windows: dict[tuple[str, ...], dict[str, Any]] = {}
        self.active: set[tuple[str, ...]] = set()
        self.pending: dict[str, list[dict[str, Any]]] = {}
        self.told: dict[str, set[str]] = {}     # per destination: inputs whose "Input down" went out and is not yet restored
        self.sent_times: dict[str, deque[float]] = {}
        self.inputs: dict[str, dict[str, Any]] = {}
        self.names: dict[str, str] = {}
        self.log: deque[dict[str, Any]] = deque(maxlen=200)
        self.stats: dict[str, dict[str, Any]] = {}
        self.heartbeat: dict[str, Any] = {}
        self.started = clock()
        self.last_watch = 0.0
        self.last_heartbeat = 0.0
        self.shutting_down = False
        self.stop_event = threading.Event()
        self.mutes = FileMutes(self.path.with_name("mutes.json"))
        self.planned: Callable[[str, float], dict[str, Any] | None] = lambda sid, now: None  # ReportService: maintenance
        # 2.6.0: outgoing webhooks have their own document, loop and threads; they work with notifications switched off
        self.webhooks = webhooks.Dispatch(webhooks.FileWebhooks(self.path.with_name("webhooks.json")), streams, self.silent,
                                          clock=clock, threaded=threaded)
        # 2.7.0: incident messages. The owner of the alarm store sets `incidents` to a function returning its incidents.
        self.incidents: Callable[[], list[dict[str, Any]]] | None = None
        self.incident_store = incident_messages.FileStore(self.path.with_name("incident-messages.json"))
        self.incident_source = incident_messages.Source(self._read_incidents, clock)
        self.incident_cover: dict[str, tuple[set[str] | None, set[str]]] = {}
        self.webhooks.incidents = self._webhook_incidents
        self.senders: dict[str, queue.Queue[Any]] = {}
        self.sender_threads: list[threading.Thread] = []
        self.thread = threading.Thread(target=self._run, name="notifier", daemon=True)

    # -------------------------------------------------------------- persistence
    def _load(self) -> None:
        try:
            raw = self.path.read_text()
        except FileNotFoundError:
            return
        except OSError as exc:
            self.load_error = f"cannot read {self.path}: {exc}"
            return
        try:
            self.settings = normalise(json.loads(raw), {})
            self.revision = hashlib.sha1(raw.encode()).hexdigest()[:12]
        except (ValueError, TypeError) as exc:
            self.load_error = f"{self.path} is invalid ({exc}); notifications are off until it is saved again"

    def save(self, data: dict[str, Any], revision: str | None = None) -> dict[str, Any]:
        with self.lock:
            if revision is not None and revision != self.revision:
                raise ValueError("notification settings were changed elsewhere; reload the page")
            cfg = normalise(data, self.settings)
            for channel in cfg["channels"]:
                if channel["type"] == "email" and channel.get("tls_verify") is False and channel.get("security") != "none":
                    LOG.warning("email destination %r does not verify the server certificate (insecure)", channel["name"])
            raw = json.dumps(cfg, indent=2) + "\n"
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
            fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
            with os.fdopen(fd, "w") as handle:
                handle.write(raw)
            os.replace(tmp, self.path)
            self.settings, self.revision, self.load_error = cfg, hashlib.sha1(raw.encode()).hexdigest()[:12], ""
        return self.public()

    def public(self) -> dict[str, Any]:
        with self.lock:
            cfg = self.settings
            return {
                "settings": {**cfg, "channels": [public_channel(c) for c in cfg["channels"]]},
                "revision": self.revision,
                "load_error": self.load_error,
                "path": str(self.path),
                "default_instance": platform.node(),
                "catalog": {
                    "alarms": [{"code": c, "priority": p, "label": alarm_catalog.name(c), "group": tr101290.group(c), "tr": tr101290.number(c),
                           "quiet": c in tr101290.QUIET_CODES} for c, (p, _label) in ALARMS.items()],
                    "health": [{"code": c, "label": label} for c, label in HEALTH.items()],
                },
                "log": list(self.log)[::-1],
                "stats": json.loads(json.dumps(self.stats)),
                "heartbeat": dict(self.heartbeat),
                "inputs_down": sorted(sid for sid, s in list(self.inputs.items()) if s.get("down")),
                "dropped": self.dropped,
            }

    # -------------------------------------------------------------- lifecycle
    def start(self) -> None:
        if self.threaded:
            self.thread.start()
            self.webhooks.start()

    def begin_shutdown(self) -> None:
        self.shutting_down = True
        self.webhooks.stop_event.set()                  # receivers that stop with the server must not be reported as down

    def stop(self) -> None:
        self.shutting_down = True
        self.webhooks.stop()
        if self.threaded and self.thread.is_alive():
            self.stop_event.set()
            self.thread.join(timeout=3)
        self.tick(flush_all=True)
        for sender in self.senders.values():
            sender.put(None)
        deadline = time.monotonic() + 5
        for thread in self.sender_threads:
            thread.join(timeout=max(0, deadline - time.monotonic()))

    def submit(self, kind: str, record: dict[str, Any]) -> None:
        """Store listener: never blocks or raises in the alarm path."""
        if not self.settings.get("enabled"):
            return
        try:
            self.queue.put_nowait((kind, record))
        except queue.Full:
            self.dropped += 1

    def _run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:  # keep the dispatcher alive whatever a payload contains
                self._log("", "", "failed", "notifier error", 0, str(exc)[:200])
            self.stop_event.wait(0.5)

    # -------------------------------------------------------------- dispatcher
    def tick(self, now: float | None = None, flush_all: bool = False) -> None:
        now = self.clock() if now is None else now
        with self.lock:
            cfg = self.settings
        while True:
            try:
                kind, record = self.queue.get_nowait()
            except queue.Empty:
                break
            if cfg["enabled"]:
                (self._alarm if kind == "alarm" else self._health)(cfg, record, now)
        if not cfg["enabled"]:
            self.pending.clear()
            self.windows.clear()
            self.active.clear()
            self.inputs.clear()
            self.incident_cover = {}
            self.incident_store.save_sent({})
            return
        if now - self.last_watch >= 2 and not self.shutting_down:
            self.last_watch = now
            self._watch_inputs(cfg, now)
            self._watch_incidents(cfg, now)
        self._expire(cfg, now)
        self._flush(cfg, now, flush_all)
        if cfg["heartbeat_url"] and now - self.last_heartbeat >= cfg["heartbeat_interval_s"] and not self.shutting_down:
            self.last_heartbeat = now
            self._submit_send("heartbeat", lambda: self._beat(cfg["heartbeat_url"]))

    def silent(self, sid: str, now: float) -> bool:
        """No message about this channel: muted, or inside a maintenance window."""
        return self.mutes.muted(sid, now) or self.planned(sid, now) is not None

    def _read_incidents(self) -> list[dict[str, Any]]:
        if self.incidents is None:
            raise LookupError("no incident store")
        return self.incidents()

    def _watch_incidents(self, cfg: dict[str, Any], now: float) -> None:
        selection = self.incident_store.get_incident_settings()
        if selection["rules"]:
            self.incident_source.poll(now)
        queued, sent, self.incident_cover = incident_messages.notify_step(
            cfg, selection, self.incident_source, self.incident_store.load_sent(), now, self.silent, _when, instance(cfg))
        for cid, item in queued:
            self._route(cfg, item, {cid}, now)
        self.incident_store.save_sent(sent)

    def _webhook_incidents(self, now: float) -> tuple[set[str], list[dict[str, Any]] | None, list[dict[str, Any]]] | None:
        on = set(self.incident_store.get_incident_settings()["webhooks"])
        if not on:
            return None
        self.incident_source.poll(now)
        return on, self.incident_source.fresh(now), self.incident_source.known(now)

    def _rules(self, cfg: dict[str, Any]) -> list[dict[str, Any]]:
        return [r for r in cfg["rules"] if r["enabled"]]

    def _gate(self, rule: dict[str, Any], key: tuple[str, ...], item: dict[str, Any], now: float) -> bool:
        window = rule["repeat_window_s"]
        if not window:
            return True
        full = (rule["id"], *key)
        current = self.windows.get(full)
        if current and now < current["until"]:
            current["count"] += 1
            current["first"] = current["first"] or item["ts"]
            current["last"] = item["ts"]
            current["sample"] = item
            return False
        self.windows[full] = {"until": now + window, "count": 0, "first": None, "last": None, "sample": item, "key": key}
        return True

    def _route(self, cfg: dict[str, Any], item: dict[str, Any], targets: set[str], now: float) -> None:
        enabled = {c["id"] for c in cfg["channels"] if c["enabled"]}
        for cid in targets & enabled:
            self.pending.setdefault(cid, []).append({**item, "queued": now})

    def _matches_input(self, rule: dict[str, Any], stream_id: str) -> bool:
        return not rule["inputs"] or stream_id in rule["inputs"]

    def _link(self, cfg: dict[str, Any], view: str) -> str:
        return f"{cfg['public_url']}/#{view}" if cfg["public_url"] else ""

    def _alarm(self, cfg: dict[str, Any], record: dict[str, Any], now: float) -> None:
        sid, code, priority = record["stream_id"], record["code"], int(record["priority"])
        if self.silent(sid, now) or str(code).upper() in channel_status.CONTENT_CODES:
            return  # content messages come from the channel state (_watch_inputs): one per fault, and one when it ends
        pid = record.get("pid")
        match = str(code).upper()  # case-insensitive: codes are stored upper case, older senders used "CC_error"
        meta = [_meta_code(code)]
        if pid is not None:
            meta.append(f"PID {pid} (0x{int(pid):04X})")
        meta += [_when(record["ts"]), instance(cfg)]
        item = {
            "severity": PRIORITY_SEVERITY.get(priority, "info"),
            "subject": self.names.get(sid, sid),
            **_alarm_texts(str(code), priority, record.get("message")),
            "meta": meta,
            "ts": record["ts"],
            "link": self._link(cfg, f"alarms/{sid}"),
            "code": code,
            "priority": priority,
        }
        targets: set[str] = set()
        for rule in self._rules(cfg):
            if not rule["alarms"] or not self._matches_input(rule, sid):
                continue
            if not rule_wants(rule, match, priority):
                continue
            if rule["input_state"] and match in INPUT_STATE_CODES and match not in rule["codes"]:
                continue
            if self._gate(rule, ("alarm", sid, match), item, now):
                targets |= set(rule["channels"])
        self._route(cfg, item, targets, now)

    def _health(self, cfg: dict[str, Any], record: dict[str, Any], now: float) -> None:
        code = record["code"]
        recovered = code.endswith("_OK")
        base = code[:-3] if recovered else code
        label = HEALTH.get(base, base.replace("_", " ").capitalize())
        severity = "ok" if recovered else record["severity"] if record["severity"] in RANK else "info"
        item = {
            "severity": severity,
            "subject": instance(cfg),
            "title": f"{label} — recovered" if recovered else label,
            "text": _short(record.get("message")),
            "meta": [code, _when(record["ts"])],
            "ts": record["ts"],
            "link": self._link(cfg, "health"),
            "code": code,
        }
        targets: set[str] = set()
        for rule in self._rules(cfg):
            if not rule["health"]:
                continue
            key = (rule["id"], "health", base)
            if recovered:
                if rule["resolved"] and key in self.active:
                    self.active.discard(key)
                    targets |= set(rule["channels"])
                continue
            if RANK[severity] < RANK[rule["health_min_severity"]]:
                continue
            if self._gate(rule, ("health", base), item, now):
                targets |= set(rule["channels"])
                if base in STATEFUL_HEALTH:
                    self.active.add(key)
        self._route(cfg, item, targets, now)

    def _watch_inputs(self, cfg: dict[str, Any], now: float) -> None:
        try:
            streams = self.streams()
        except Exception:
            return
        seen = set()
        for stream in streams:
            sid = stream["id"]
            self.names[sid] = stream.get("name") or sid
            if stream.get("status") == "disabled" or not stream.get("enabled", True):
                self.inputs.pop(sid, None)
                self.active.difference_update({key for key in self.active if key[1:3] == ("content", sid)})
                continue
            seen.add(sid)
            state = self.inputs.setdefault(sid, {"down": False, "bad_since": None, "good_since": now})
            silent = self.silent(sid, now)
            if silent:
                _hush(self.windows, self.active, state, sid)
            step = _input_step(state, stream, now, now, cfg["input_down_after_s"], not silent and now - self.started >= STARTUP_GRACE_S)
            if step:
                self._input_event(cfg, sid, step[0], step[1], now, step[2])
            if not silent and now - self.started >= STARTUP_GRACE_S and not state["down"]:
                self._content_events(cfg, stream, sid, now)
        for sid in set(self.inputs) - seen:
            self.inputs.pop(sid)
            self.active.difference_update({key for key in self.active if key[1:3] == ("content", sid)})

    def _input_event(self, cfg: dict[str, Any], sid: str, down: bool, text: str, now: float, extra: dict[str, str]) -> None:
        state = self.inputs[sid]
        extra = dict(extra)
        cause = extra.pop("cause_code", "")
        item = {
            "severity": "critical" if down else "ok",
            "subject": self.names.get(sid, sid),
            "title": "Input down" if down else "Input restored",
            "text": text,
            "meta": [f"since {_when(state['down_since'])}" if down else f"down {_when(state['down_since'])} – {time.strftime('%H:%M:%S', time.localtime(now))}",
                     *([cause] if cause else []), instance(cfg)],
            **extra,
            "ts": now,
            "link": self._link(cfg, f"alarms/{sid}"),
            "code": "INPUT_DOWN" if down else "INPUT_RESTORED",
            "since": state["down_since"],
            "sid": sid,
        }
        targets: set[str] = set()
        for rule in self._rules(cfg):
            if not rule["input_state"] or not self._matches_input(rule, sid):
                continue
            key = (rule["id"], "input", sid)
            if down:
                if self._gate(rule, ("input", sid), item, now):
                    self.active.add(key)
                    targets |= set(rule["channels"])
            elif rule["resolved"] and key in self.active:
                self.active.discard(key)
                targets |= set(rule["channels"])
        self._route(cfg, item, targets, now)

    def _content_events(self, cfg: dict[str, Any], stream: dict[str, Any], sid: str, now: float) -> None:
        rules = [r for r in self._rules(cfg) if self._matches_input(r, sid)]
        for rule, code, fault, fields in _content_items(self.active, rules, stream, sid, now):
            item = {"subject": self.names.get(sid, sid), **fields,
                    "meta": [_meta_code(code), _when(fields.get("since", now)), instance(cfg)],
                    "ts": now, "link": self._link(cfg, f"alarms/{sid}"), "code": code}
            if fault:
                if not self._gate(rule, ("content", sid, code), item, now):
                    continue
                self.active.add((rule["id"], "content", sid, code, "sent"))
            self._route(cfg, item, set(rule["channels"]), now)

    def _expire(self, cfg: dict[str, Any], now: float) -> None:
        rules = {r["id"]: r for r in self._rules(cfg)}
        for full, window in list(self.windows.items()):
            if now < window["until"]:
                continue
            rule = rules.get(full[0])
            muted = full[1] in ("input", "alarm", "content") and self.silent(full[2], now)
            if muted or not rule or not window["count"]:
                self.windows.pop(full)
                continue
            if rule["repeat_digest"]:
                self._route(cfg, self._digest(cfg, rule, window), set(rule["channels"]), now)
            window.update(until=now + rule["repeat_window_s"], count=0, first=None, last=None)

    def _digest(self, cfg: dict[str, Any], rule: dict[str, Any], window: dict[str, Any]) -> dict[str, Any]:
        sample, count, span = window["sample"], window["count"], _duration(rule["repeat_window_s"])
        kind = window["key"][0]
        if kind == "input":
            sid = window["key"][1]
            down = self.inputs.get(sid, {}).get("down")
            title = f"Input unstable — {count} more outage{'s' if count > 1 else ''} in {span}"
            text = "Currently down" if down else "Currently receiving"
            first_meta = "INPUT_DOWN"
            sample = {k: v for k, v in sample.items() if down or k not in ("action", "tell", "detail")}
        else:
            label = sample["title"]
            title = f"{label} repeated {count}× in {span}"
            last = sample.get("detail") or sample["text"]
            text = f"Last: {last}" if last else ""
            first_meta = sample["meta"][0]
            sample = {k: v for k, v in sample.items() if k != "detail"}
        meta = [first_meta, f"{_when(window['first'])} – {time.strftime('%H:%M:%S', time.localtime(window['last']))}", instance(cfg)]
        ts = window["last"] or sample["ts"]
        return {**sample, "severity": "repeat", "title": title, "text": text, "meta": meta, "ts": ts, "since": ts - rule["repeat_window_s"]}

    def _flush(self, cfg: dict[str, Any], now: float, flush_all: bool) -> None:
        channels = {c["id"]: c for c in cfg["channels"] if c["enabled"]}
        for cid, items in list(self.pending.items()):
            if not items:
                continue
            channel = channels.get(cid)
            if not channel:
                self.pending.pop(cid)
                continue
            items, waiting = incident_messages.split(items, now, self.incident_cover.get(cid), flush_all, self.told.get(cid, ()))
            self.pending[cid] = items + waiting
            if not items:
                continue
            if not flush_all and now - items[0]["queued"] < cfg["group_window_s"]:
                continue
            times = self.sent_times.setdefault(cid, deque())
            interval = channel.get("min_interval_s", 0) if channel["type"] == "email" else 0
            while times and now - times[0] >= max(60, interval):
                times.popleft()
            if interval and times and now - times[-1] < interval and not flush_all:
                continue  # email pacing: everything meanwhile stays pending and goes out in the next mail
            if sum(1 for t in times if now - t < 60) >= cfg["max_per_minute"] and not flush_all:
                continue
            times.append(now)
            self.pending[cid] = waiting
            told = self.told.setdefault(cid, set())
            for entry in items:
                if entry.get("code") == "INPUT_DOWN":
                    told.add(entry["sid"])
                elif entry.get("code") == "INPUT_RESTORED":
                    told.discard(entry["sid"])
            url, payload = render(channel, items, cfg)
            title = items[0]["title"] if len(items) == 1 else f"{len(items)} notifications"
            subject = items[0]["subject"] if len(items) == 1 else ""
            self._submit_send(cid, lambda c=channel, u=url, p=payload, t=title, s=subject, n=len(items): self._deliver(c, u, p, t, s, n))

    def _submit_send(self, key: str, job: Callable[[], None]) -> None:
        if not self.threaded:
            job()
            return
        sender = self.senders.get(key)
        if sender is None:
            sender = self.senders[key] = queue.Queue()

            def work(q: queue.Queue[Any] = sender) -> None:
                while True:
                    task = q.get()
                    if task is None:
                        return
                    try:
                        task()
                    except Exception:
                        pass

            thread = threading.Thread(target=work, name=f"notify-{key}", daemon=True)
            self.sender_threads.append(thread)
            thread.start()
        sender.put(job)

    def _deliver(self, channel: dict[str, Any], url: str, payload: dict[str, Any], title: str, subject: str, count: int, attempts: int = 3, result: dict[str, Any] | None = None) -> str | None:
        error = ""
        for attempt in range(1, attempts + 1):
            try:
                detail = self.send_email(channel, payload) if channel["type"] == "email" else self.send(url, payload)
                if result is not None:
                    result["detail"] = detail
                note = detail if channel["type"] == "email" and str(detail).startswith("partial:") else ""
                self._log(channel["id"], channel["name"], "sent", f"{subject} — {title}" if subject else title, count, note, attempt)
                with self.lock:
                    stats = self.stats.setdefault(channel["id"], {"sent": 0, "failed": 0})
                    stats.update(sent=stats["sent"] + 1, last_ok=self.clock(), last_error="")
                return None
            except DeliveryError as exc:
                error = _scrub(str(exc), channel)
                if not exc.retry or attempt == attempts:
                    break
                if self.threaded and self.stop_event.wait(min(exc.retry_after or 2 * attempt, 60)):
                    break
        self._log(channel["id"], channel["name"], "failed", f"{subject} — {title}" if subject else title, count, error, attempts)
        with self.lock:
            stats = self.stats.setdefault(channel["id"], {"sent": 0, "failed": 0})
            stats.update(failed=stats["failed"] + 1, last_error=error, last_error_at=self.clock())
        return error

    def _beat(self, url: str) -> None:
        try:
            self.send(url, None)
            self.heartbeat = {"ok": True, "at": self.clock()}
        except DeliveryError as exc:
            self.heartbeat = {"ok": False, "at": self.clock(), "error": str(exc)}

    def _log(self, cid: str, name: str, outcome: str, title: str, count: int, error: str, attempts: int = 1) -> None:
        with self.lock:
            self.log.append({"ts": self.clock(), "channel_id": cid, "channel": name, "status": outcome,
                             "title": title, "count": count, "error": error, "attempts": attempts})

    # -------------------------------------------------------------- reports (cycle 22)
    def email_destinations(self) -> list[dict[str, Any]]:
        """Email destinations for report schedules: id, name, enabled (never a secret or an address)."""
        with self.lock:
            return [{"id": c["id"], "name": c["name"], "enabled": c["enabled"]}
                    for c in self.settings["channels"] if c["type"] == "email"]

    def send_report(self, channel_id: str, payload: dict[str, Any], to: str = "", timeout: float = 180.0) -> dict[str, Any]:
        """Send a report mail (payload: subject, text, html, attachments) through one email destination. It queues behind
        the destination's alarm mails (same sender thread) and keeps its minimum interval; `to` replaces the recipients
        with one test address. Works whether or not alarm notifications are switched on. Returns {ok, detail|error}."""
        with self.lock:
            channel = next((c for c in self.settings["channels"] if c["id"] == channel_id and c["type"] == "email"), None)
        if channel is None:
            return {"ok": False, "error": "email destination not found"}
        if not channel["enabled"]:
            return {"ok": False, "error": f"destination \u201c{channel['name']}\u201d is disabled"}
        if str(to or "").strip():
            try:
                one = _addresses(to, channel["name"])
            except ValueError as exc:
                return {"ok": False, "error": str(exc)}
            if len(one) != 1:
                return {"ok": False, "error": "a test send takes one email address"}
            channel = {**channel, "to": one, "cc": [], "bcc": []}
        payload = {"severity": "info", "count": 1, **payload}
        done = threading.Event()
        result: dict[str, Any] = {}

        def job() -> None:
            try:
                interval = channel.get("min_interval_s", 0)
                with self.lock:
                    times = self.sent_times.setdefault(channel_id, deque())
                    wait = interval - (self.clock() - times[-1]) if times and interval else 0
                if wait > 0 and self.threaded:
                    self.stop_event.wait(wait)
                with self.lock:
                    times.append(self.clock())
                result["error"] = self._deliver(channel, "", payload, "Report", payload.get("subject", ""), 1, result=result)
            finally:
                done.set()

        self._submit_send(channel_id, job)
        if not done.wait(timeout):
            return {"ok": False, "error": "timed out waiting for the mail server"}
        if result.get("error"):
            return {"ok": False, "error": result["error"]}
        return {"ok": True, "detail": result.get("detail", "")}

    # -------------------------------------------------------------- test messages
    def test(self, data: dict[str, Any]) -> dict[str, Any]:
        data = dict(data)
        test_to = data.pop("test_to", "")
        with self.lock:
            cfg = self.settings
            channel = normalise_channel(data, {c["id"]: c for c in cfg["channels"]})
        if channel["type"] == "email":
            if str(test_to or "").strip():
                one = _addresses(test_to, channel["name"])
                if len(one) != 1:
                    raise ValueError(f"{channel['name']}: “Send test to” takes one email address")
                channel = {**channel, "to": one, "cc": [], "bcc": []}
            now = self.clock()
            item = {
                "severity": "info",
                "subject": "Example input",
                "title": "Example — not a real alarm",
                "text": "This row shows where an alarm would appear. Nothing is wrong.",
                "meta": ["EXAMPLE", _when(now)],
                "ts": now,
                "link": self._link(cfg, "notifications"),
                "code": "EXAMPLE",
                "priority": 3,
            }
            payload = render_email(channel, [item], cfg, test=_email_test_rows(channel))
            result: dict[str, Any] = {}
            error = self._deliver(channel, "", payload, "Test email", "", 1, attempts=1, result=result)
            if error:
                raise ValueError(f"{TYPES[channel['type']]} rejected the test: {error}")
            return {"ok": True, "detail": result.get("detail", "")}
        item = {
            "severity": "ok",
            "subject": instance(cfg),
            "title": "Test notification",
            "text": f"“{channel['name']}” is set up correctly. Alarms that match your rules will look like this.",
            "meta": [TYPES[channel["type"]], _when(self.clock())],
            "ts": self.clock(),
            "link": self._link(cfg, "notifications"),
        }
        url, payload = render(channel, [item], cfg)
        error = self._deliver(channel, url, payload, "Test notification", "", 1, attempts=1)
        if error:
            raise ValueError(f"{TYPES[channel['type']]} rejected the test: {error}")
        return {"ok": True}

    def preview(self, data: dict[str, Any]) -> dict[str, Any]:
        """Render a sample email for the draft destination without sending anything; no secret is needed or returned."""
        draft = dict(data.get("channel") or {})
        sample = data.get("sample", "burst")
        if draft.get("type") != "email":
            raise ValueError("preview is available for email destinations")
        if sample not in ("single", "burst"):
            raise ValueError("sample must be single or burst")
        if not draft.get("name"):
            draft["name"] = "Email"
        with self.lock:
            cfg = self.settings
        # nothing is sent, so a missing secret is not an error here (the response never contains one)
        for field in ("password", "client_secret"):
            if not str(draft.get(field) or "").strip():
                draft[field] = "preview-only"
        channel = normalise_channel(draft, {})
        now = self.clock()
        payload = render_email(channel, _sample_items(cfg, sample, now), cfg)
        message = build_message(channel, payload)
        return {"subject": payload["subject"], "text": payload["text"], "html": payload["html"], "bytes": len(message.as_bytes())}
