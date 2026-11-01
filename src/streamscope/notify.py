"""Microsoft Teams, Slack and Telegram notifications for alarms, input outages and service health."""

from __future__ import annotations

import hashlib
import html
import json
import os
import platform
import queue
import re
import secrets
import threading
import time
import urllib.error
import urllib.request
from collections import deque
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlparse

# code -> (priority, short human label); mirrors monitor/analyzer alarm codes.
ALARMS: dict[str, tuple[int, str]] = {
    "NO_SIGNAL": (1, "No signal"),
    "INPUT_FAILED": (1, "Input failed"),
    "INPUT_RECONNECT": (1, "SRT/RIST connection lost"),
    "PACKET_LOSS": (1, "Packet loss"),
    "RECEIVER_DROPS": (1, "Receiver socket drops"),
    "RECEIVER_RESTART": (1, "Receiver restarted"),
    "SRT_DROPPED": (1, "SRT packets dropped"),
    "RIST_LOST": (1, "RIST packets lost"),
    "TS_sync_loss": (1, "TS sync loss"),
    "PAT_error": (1, "PAT error"),
    "PMT_error": (1, "PMT error"),
    "CC_error": (1, "Continuity errors"),
    "PID_error": (1, "PID missing"),
    "RECEIVER_BACKLOG": (2, "Receiver backlog"),
    "MDI_DELAY_FACTOR": (2, "MDI delay factor high"),
    "PCR_ACCURACY": (2, "PCR accuracy"),
    "Transport_error": (2, "Transport errors"),
    "CRC_error": (2, "CRC errors"),
    "PCR_repetition_error": (2, "PCR repetition"),
    "PCR_discontinuity_error": (2, "PCR discontinuity"),
    "PTS_error": (2, "PTS repetition"),
    "PCR_JITTER": (3, "PCR jitter"),
    "BITRATE": (3, "Bitrate out of range"),
    "SDT_error": (3, "SDT error"),
    "Unreferenced_PID": (3, "Unreferenced PID"),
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
TYPES = {"teams": "Microsoft Teams", "slack": "Slack", "telegram": "Telegram"}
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


# ------------------------------------------------------------------ rendering
def render(channel: dict[str, Any], items: list[dict[str, Any]], cfg: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Platform payload for one notification or a grouped burst."""
    if len(items) == 1:
        item = items[0]
        head, lines, meta, link = f"{item['subject']} — {item['title']}", [item["text"]] if item["text"] else [], item["meta"], item["link"]
        severity = item["severity"]
    else:
        severity = min((i["severity"] for i in items), key=ORDER.index)
        subjects = {i["subject"] for i in items}
        head = f"{len(items)} notifications" + (f" · {len(subjects)} sources" if len(subjects) > 1 else "")
        ordered = sorted(items, key=lambda i: (ORDER.index(i["severity"]), i["ts"]))
        lines = [f"{STYLE[i['severity']][0]} {i['subject']} — {i['title']}" for i in ordered[:GROUP_LINES]]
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
        raise ValueError("destination type must be Microsoft Teams, Slack or Telegram")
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
        codes = sorted({str(c) for c in data_rule.get("codes") or []})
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
    secret = channel.get("url") or channel.get("bot_token") or ""
    view = {k: v for k, v in channel.items() if k not in ("url", "bot_token")}
    return {**view, "hint": _hint(secret), "configured": bool(secret)}


# ------------------------------------------------------------------ engine
class Notifier:
    def __init__(
        self,
        path: Path,
        streams: Callable[[], list[dict[str, Any]]],
        *,
        send: Callable[[str, dict[str, Any] | None], str] = http_request,
        clock: Callable[[], float] = time.time,
        threaded: bool = True,
    ) -> None:
        self.path = Path(path)
        self.streams = streams
        self.send = send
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
                    "alarms": [{"code": c, "priority": p, "label": label} for c, (p, label) in ALARMS.items()],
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

    def begin_shutdown(self) -> None:
        self.shutting_down = True

    def stop(self) -> None:
        self.shutting_down = True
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
            return
        if now - self.last_watch >= 2 and not self.shutting_down:
            self.last_watch = now
            self._watch_inputs(cfg, now)
        self._expire(cfg, now)
        self._flush(cfg, now, flush_all)
        if cfg["heartbeat_url"] and now - self.last_heartbeat >= cfg["heartbeat_interval_s"] and not self.shutting_down:
            self.last_heartbeat = now
            self._submit_send("heartbeat", lambda: self._beat(cfg["heartbeat_url"]))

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
        pid = record.get("pid")
        meta = [f"P{priority} · {code}"]
        if pid is not None:
            meta.append(f"PID {pid} (0x{int(pid):04X})")
        meta += [_when(record["ts"]), instance(cfg)]
        item = {
            "severity": PRIORITY_SEVERITY.get(priority, "info"),
            "subject": self.names.get(sid, sid),
            "title": ALARMS.get(code, (priority, code))[1],
            "text": _short(record.get("message")),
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
            if priority not in rule["priorities"] and code not in rule["codes"]:
                continue
            if rule["input_state"] and code in INPUT_STATE_CODES and code not in rule["codes"]:
                continue
            if self._gate(rule, ("alarm", sid, code), item, now):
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
                continue
            seen.add(sid)
            last = stream.get("last_packet_at")
            status = stream.get("status")
            good = status == "running" and bool(last) and now - last <= SIGNAL_LOSS_S
            state = self.inputs.setdefault(sid, {"down": False, "bad_since": None, "good_since": now})
            if good:
                state["bad_since"] = None
                state["good_since"] = state["good_since"] or now
                if state["down"] and now - state["good_since"] >= RESTORE_AFTER_S:
                    state["down"] = False
                    self._input_event(cfg, sid, False, f"Receiving again after {_duration(now - state['down_since'])}", now)
                continue
            state["good_since"] = None
            if not state["bad_since"]:
                state["bad_since"] = last if last and status == "running" and now - last < 3600 else now
            if (
                not state["down"]
                and now - state["bad_since"] >= cfg["input_down_after_s"]
                and now - self.started >= STARTUP_GRACE_S
            ):
                state["down"] = True
                state["down_since"] = state["bad_since"]
                self._input_event(cfg, sid, True, self._reason(stream, now), now)
        for sid in set(self.inputs) - seen:
            self.inputs.pop(sid)

    @staticmethod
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

    def _input_event(self, cfg: dict[str, Any], sid: str, down: bool, text: str, now: float) -> None:
        state = self.inputs[sid]
        item = {
            "severity": "critical" if down else "ok",
            "subject": self.names.get(sid, sid),
            "title": "Input down" if down else "Input restored",
            "text": text,
            "meta": [f"since {_when(state['down_since'])}" if down else f"down {_when(state['down_since'])} – {time.strftime('%H:%M:%S', time.localtime(now))}", instance(cfg)],
            "ts": now,
            "link": self._link(cfg, f"alarms/{sid}"),
            "code": "INPUT_DOWN" if down else "INPUT_RESTORED",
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

    def _expire(self, cfg: dict[str, Any], now: float) -> None:
        rules = {r["id"]: r for r in self._rules(cfg)}
        for full, window in list(self.windows.items()):
            if now < window["until"]:
                continue
            rule = rules.get(full[0])
            if not rule or not window["count"]:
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
        else:
            label = sample["title"]
            title = f"{label} repeated {count}× in {span}"
            text = f"Last: {sample['text']}" if sample["text"] else ""
            first_meta = sample["meta"][0]
        meta = [first_meta, f"{_when(window['first'])} – {time.strftime('%H:%M:%S', time.localtime(window['last']))}", instance(cfg)]
        return {**sample, "severity": "repeat", "title": title, "text": text, "meta": meta, "ts": window["last"] or sample["ts"]}

    def _flush(self, cfg: dict[str, Any], now: float, flush_all: bool) -> None:
        channels = {c["id"]: c for c in cfg["channels"] if c["enabled"]}
        for cid, items in list(self.pending.items()):
            if not items:
                continue
            channel = channels.get(cid)
            if not channel:
                self.pending.pop(cid)
                continue
            if not flush_all and now - items[0]["queued"] < cfg["group_window_s"]:
                continue
            times = self.sent_times.setdefault(cid, deque())
            while times and now - times[0] >= 60:
                times.popleft()
            if len(times) >= cfg["max_per_minute"] and not flush_all:
                continue
            times.append(now)
            self.pending[cid] = []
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

    def _deliver(self, channel: dict[str, Any], url: str, payload: dict[str, Any], title: str, subject: str, count: int, attempts: int = 3) -> str | None:
        error = ""
        for attempt in range(1, attempts + 1):
            try:
                self.send(url, payload)
                self._log(channel["id"], channel["name"], "sent", f"{subject} — {title}" if subject else title, count, "", attempt)
                with self.lock:
                    stats = self.stats.setdefault(channel["id"], {"sent": 0, "failed": 0})
                    stats.update(sent=stats["sent"] + 1, last_ok=self.clock(), last_error="")
                return None
            except DeliveryError as exc:
                error = str(exc).replace(channel.get("bot_token") or "\0", "<token>")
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

    # -------------------------------------------------------------- test messages
    def test(self, data: dict[str, Any]) -> dict[str, Any]:
        with self.lock:
            cfg = self.settings
            channel = normalise_channel(data, {c["id"]: c for c in cfg["channels"]})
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
