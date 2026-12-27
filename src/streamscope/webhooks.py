"""Outgoing webhooks (2.6.0, docs/design/product-implementation-plan.md 4.4): a signed JSON message when a channel changes state.

Management, ``/api/webhooks`` (``handle``; notification-service serves the same through ``serve``)::

    GET    /api/webhooks             -> {"v":1,"webhooks":[view],"limits":{...}}
    POST   /api/webhooks             {"name","url","secret","enabled"?,"inputs"?,"degraded"?,"delay_s"?} -> 201, view
    PUT    /api/webhooks/{id}        any of these -> view (an omitted or empty url or secret is kept)
    DELETE /api/webhooks/{id}        -> {"deleted": true}
    POST   /api/webhooks/{id}/test   {} -> {"ok":true,"detail"}; one attempt, only when a user asks for it

The URL and the secret are never returned: a view carries ``address`` (host and the last four characters) and ``secret_set``.

One message (``v`` 1)::

    {"v":1,"id","channel":{"id","name"},"state":"ok|degraded|down","previous","cause","sentence","since"}   (+ "test":true)

Headers: ``X-StreamInsight-Event`` (the id), ``X-StreamInsight-Timestamp`` (seconds, new at every attempt) and
``X-StreamInsight-Signature: sha256=<hex HMAC-SHA256(secret, timestamp + "." + body)>``. Delivery is at-least-once: anything
but a 2xx answer is retried, the same ``id`` and body, for 24 hours; a receiver must ignore an id it has seen. Messages of one
webhook go out in order. Redirects are not followed and no proxy is used. Loopback, link-local, unspecified and multicast
addresses are refused when the message is sent (the connection goes to the address that was checked); private ones are allowed.

A webhook switched on for incident messages (2.7.0, incident_messages.py) also gets the payloads of `incidents.message`
(``"type":"incident"``), and no state message for a channel of an open incident.

A muted or planned channel is not reported; what was last reported is kept, so a change that is still there afterwards is sent.

Docker: ``webhooks.json`` (settings, mode 0600) and ``webhooks-state.json`` (what was reported, the queue) beside the
notification settings, never inside them. A store has ``list_hooks()``, ``save_hook(hook)``, ``delete_hook(id) -> bool``,
``load_trackers()``, ``commit(trackers, events)``, ``head(id)``, ``done(id, event, now)``,
``retry(id, event, next_at, error, now)``, ``drop(id, event, error, now)`` and ``status(id)``.
"""
from __future__ import annotations

import hashlib
import hmac
import http.client
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urlsplit

from . import channel_status, incident_messages

PATH = "/api/webhooks"
VERSION = 1
MAX_HOOKS = 20
MAX_INPUTS = 500
MAX_URL = 2000
MIN_SECRET, MAX_SECRET = 16, 256
DEFAULT_DELAY_S, MAX_DELAY_S = 15, 3600
RESTORE_AFTER_S = 5.0
STARTUP_GRACE_S = 30.0
DETECT_EVERY_S = 2.0
TIMEOUT_S = 10.0
DEADLINE_S = 20.0                   # one attempt, however slowly the receiver answers
MAX_QUEUE = 1000                    # per webhook; the oldest leave first
EXPIRES_S = 86400.0
MAX_BACKOFF_S = 300.0
MAX_BODY = 64 << 10
TESTS_PER_MINUTE = 10
INPUT_ID = re.compile(r"[A-Za-z0-9_-]{1,64}")
HOOK_ID = re.compile(r"wh[0-9a-f]{8}")
INCIDENT_KEY = "#incident:"       # a tracker key that no input id can be: what `incidents.message` remembers for a webhook
NAT64 = ipaddress.ip_network("64:ff9b::/96")
LOG = logging.getLogger("streamscope.webhooks")
NO_STATUS = {"queued": 0, "delivered": 0, "dropped": 0, "last_ok": None, "last_error": "", "last_error_at": None}


class SendError(Exception):
    """Why a message did not arrive; the text never holds the URL or the secret."""


# ------------------------------------------------------------------------------------------------ addresses and sending
def blocked(address: str) -> bool:
    """An address a webhook may not connect to: this host, link-local (cloud metadata), unspecified, multicast, broadcast."""
    try:
        ip = ipaddress.ip_address(address.split("%")[0])
    except ValueError:
        return True
    if ip.version == 6:
        inner = ip.ipv4_mapped or ip.sixtofour
        if inner is None and (ip in NAT64 or 1 < int(ip) < 1 << 32):       # NAT64 and the old IPv4-compatible form
            inner = ipaddress.ip_address(int(ip) & 0xFFFFFFFF)
        ip = inner or ip
    if ip.version == 4 and (int(ip) >> 24 == 0 or str(ip) == "255.255.255.255"):
        return True
    return bool(ip.is_loopback or ip.is_link_local or ip.is_unspecified or ip.is_multicast or str(ip) == "fd00:ec2::254")


def check_url(value: Any) -> str:
    """A URL as it may be saved. A name is checked again, by its addresses, every time something is sent."""
    url = value.strip() if isinstance(value, str) else ""
    if not url or len(url) > MAX_URL or not url.isascii() or not url.isprintable() or " " in url or "\\" in url:
        raise ValueError("enter the address as one http:// or https:// URL")
    try:
        parts = urlsplit(url)
        host, _port = parts.hostname, parts.port
    except ValueError:
        raise ValueError("the address is not a valid URL") from None
    if parts.scheme not in ("http", "https") or not host:
        raise ValueError("the address must start with http:// or https://")
    if "@" in parts.netloc:
        raise ValueError("the address must not contain a user name or password")
    name = host.rstrip(".").lower()
    literal = True
    try:
        ipaddress.ip_address(name.split("%")[0])
    except ValueError:
        literal = False
    if name == "localhost" or name.endswith(".localhost") or (literal and blocked(name)):
        raise ValueError("this address cannot be used (loopback, link-local, unspecified or multicast)")
    return url


def address_hint(url: str) -> str:
    """What a view shows of a URL: scheme, host, port and the last four characters of a path or query."""
    if not url:
        return ""
    parts = urlsplit(url)
    rest = parts.path + ("?" + parts.query if parts.query else "")
    return f"{parts.scheme}://{parts.netloc}" + ("/…" + rest[-4:] if len(rest) > 8 else "/…" if len(rest) > 1 else "")


def sign(secret: str, timestamp: str, body: bytes) -> str:
    return "sha256=" + hmac.new(secret.encode(), timestamp.encode() + b"." + body, hashlib.sha256).hexdigest()


def post(url: str, body: bytes, headers: dict[str, str], refused: Callable[[str], bool] = blocked,
         timeout: float = TIMEOUT_S, deadline: float = DEADLINE_S) -> str:
    """POST once and return ``HTTP <status>`` for a 2xx answer; SendError for everything else. ``refused`` is replaced
    only by tests, whose receivers are on loopback."""
    parts = urlsplit(url)
    host, secure = parts.hostname or "", parts.scheme == "https"
    port = parts.port or (443 if secure else 80)
    try:
        found = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except (OSError, UnicodeError):
        raise SendError("the host name cannot be resolved") from None
    addresses = [a for a in dict.fromkeys(str(info[4][0]) for info in found) if not refused(a)]
    if not addresses:
        raise SendError("the host resolves to an address that cannot be used (loopback, link-local or unspecified)")
    sock = None
    failure = "connection failed"
    for address in addresses[:4]:
        try:
            sock = socket.create_connection((address, port), timeout)
            break
        except OSError as exc:
            failure = f"connection failed: {exc.strerror or type(exc).__name__}"
    if sock is None:
        raise SendError(failure)
    raw = sock
    timer = threading.Timer(deadline, lambda: _cut(raw))
    timer.daemon = True
    timer.start()
    try:
        if secure:
            sock = raw = ssl.create_default_context().wrap_socket(sock, server_hostname=host)
        connection = http.client.HTTPConnection(host, port, timeout=timeout)
        connection.sock = sock                              # the checked address: no second DNS lookup, no proxy
        netloc = parts.netloc
        connection.putrequest("POST", (parts.path or "/") + ("?" + parts.query if parts.query else ""), skip_host=True)
        for key, value in {"Host": netloc, "Content-Length": str(len(body)), "Connection": "close", **headers}.items():
            connection.putheader(key, value)
        connection.endheaders(body)
        status = connection.getresponse().status
    except ssl.SSLCertVerificationError:
        raise SendError("the server certificate is not trusted") from None
    except (OSError, http.client.HTTPException, ValueError) as exc:
        raise SendError(f"no answer: {type(exc).__name__}") from None
    finally:
        timer.cancel()
        sock.close()
    if 300 <= status < 400:
        raise SendError(f"HTTP {status}: redirects are not followed; enter the final address")
    if not 200 <= status < 300:
        raise SendError(f"HTTP {status}")
    return f"HTTP {status}"


def _cut(sock: socket.socket) -> None:
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass


def send_event(hook: dict[str, Any], event_id: str, body: str, now: float, transport: Callable[..., str] = post) -> str:
    if not hook.get("url") or not hook.get("secret"):
        raise SendError("the address or the secret is missing; save the webhook again")
    data, timestamp = body.encode(), str(int(now))
    return transport(hook["url"], data, {
        "Content-Type": "application/json", "User-Agent": "StreamInsight-webhook", "X-StreamInsight-Event": event_id,
        "X-StreamInsight-Timestamp": timestamp, "X-StreamInsight-Signature": sign(hook["secret"], timestamp, data)})


# ------------------------------------------------------------------------------------------------ settings
def normalise(body: Any, old: dict[str, Any] | None) -> dict[str, Any]:
    """A validated webhook from a request; ``old`` is the saved one (PUT)."""
    fields = {"name", "url", "secret", "enabled", "inputs", "degraded", "delay_s"}
    if not isinstance(body, dict) or set(body) - fields:
        raise ValueError("send name, url, secret and optionally enabled, inputs, degraded and delay_s")
    hook = dict(old) if old else {"id": "wh" + secrets.token_hex(4), "name": "", "url": "", "secret": "", "enabled": True,
                                  "inputs": [], "degraded": False, "delay_s": DEFAULT_DELAY_S}
    if "name" in body or not old:
        name = body.get("name")
        name = name.strip() if isinstance(name, str) else ""
        if not name or len(name) > 60 or not name.isprintable():
            raise ValueError("the name is one line of 1 to 60 characters")
        hook["name"] = name
    if body.get("url") not in (None, ""):
        hook["url"] = check_url(body["url"])
    if not hook["url"]:
        raise ValueError("enter the address (URL)")
    secret = body.get("secret")
    if secret not in (None, ""):
        if not isinstance(secret, str) or not MIN_SECRET <= len(secret) <= MAX_SECRET or not secret.isprintable():
            raise ValueError(f"the secret is {MIN_SECRET} to {MAX_SECRET} printable characters")
        hook["secret"] = secret
    if not hook["secret"]:
        raise ValueError("enter the secret that signs the messages")
    for key in ("enabled", "degraded"):
        if key in body:
            if not isinstance(body[key], bool):
                raise ValueError(f"{key} must be true or false")
            hook[key] = body[key]
    if "delay_s" in body:
        delay = body["delay_s"]
        if isinstance(delay, bool) or not isinstance(delay, int) or not 0 <= delay <= MAX_DELAY_S:
            raise ValueError(f"delay_s must be a whole number from 0 to {MAX_DELAY_S}")
        hook["delay_s"] = delay
    if "inputs" in body:
        ids = body["inputs"]
        if not isinstance(ids, list) or len(ids) > MAX_INPUTS or not all(isinstance(i, str) and INPUT_ID.fullmatch(i) for i in ids):
            raise ValueError(f"inputs: a list of at most {MAX_INPUTS} input ids (empty means all)")
        hook["inputs"] = list(dict.fromkeys(ids))
    return hook


def view(hook: dict[str, Any], status: dict[str, Any]) -> dict[str, Any]:
    return {**{k: hook[k] for k in ("id", "name", "enabled", "inputs", "degraded", "delay_s")},
            "address": hook.get("address") or address_hint(hook.get("url", "")), "secret_set": bool(hook.get("secret")),
            "status": {**NO_STATUS, **status}}


# ------------------------------------------------------------------------------------------------ what changed
def _message(event_id: str, sid: str, name: str, state: str, previous: str, cause: str, sentence: str, since: float) -> str:
    return json.dumps({"v": VERSION, "id": event_id, "channel": {"id": sid, "name": name}, "state": state, "previous": previous,
                       "cause": cause, "sentence": sentence, "since": round(since, 3)}, separators=(",", ":"))


def step(tracker: dict[str, Any] | None, hook: dict[str, Any], channel: dict[str, Any], now: float,
         may_report: bool = True, watch_s: float = 0.0) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """One look of one webhook at one monitored channel. ``watch_s``: how long a worsening must have been seen here before it is
    reported, whatever the channel's ``since`` says. ``tracker`` is what was last reported ({state, since, seen, seen_at};
    None: ok and nothing pending). Returns the new tracker and, when a message is due, its fields."""
    t = dict(tracker) if tracker else {"state": "ok", "since": None, "seen": None, "seen_at": None}
    state, reported = channel["state"], t["state"]
    changed = state != reported
    if not hook["degraded"]:                            # only Down and the end of a reported Down
        changed = (state == channel_status.DOWN) != (reported == channel_status.DOWN)
    if not changed:
        t.update(seen=None, seen_at=None)
        return (None if reported == "ok" else t), None
    if t["seen"] != state:
        t.update(seen=state, seen_at=now)
    worse = state == channel_status.DOWN or (state == channel_status.DEGRADED and reported == "ok")
    began = t["seen_at"]
    if worse and isinstance(channel.get("since"), (int, float)):
        began = min(channel["since"], now)
    hold = hook["delay_s"] if worse else RESTORE_AFTER_S
    if now - began < hold or (worse and now - t["seen_at"] < watch_s) or not may_report or (worse and channel.get("recovering")):
        return t, None
    sentence = f"{str(channel.get('sentence') or '').rstrip('.')}."
    if reported == channel_status.DOWN and t["since"] is not None:
        sentence += f" Down for {channel_status.format_duration(began - t['since'])}."
    event = {"state": state, "previous": reported, "cause": "" if state == "ok" else str(channel.get("cause") or ""),
             "sentence": sentence, "since": began}
    t = {"state": state, "since": began, "seen": None, "seen_at": None}
    return (None if state == "ok" else t), event


def detect(hooks: list[dict[str, Any]], trackers: dict[str, dict[str, dict[str, Any]]], streams: list[dict[str, Any]], now: float,
           silent: Callable[[str, float], bool], may_report: bool = True,
           incidents: tuple[set[str], list[dict[str, Any]] | None, list[dict[str, Any]]] | None = None,
           ) -> tuple[dict[str, dict[str, dict[str, Any]]], list[dict[str, Any]]]:
    """(new trackers, new events {hook_id, id, body, created}) for every enabled webhook over every channel. ``incidents``:
    (webhooks with incident messages on, the incidents as read now or None, the incidents as last known)."""
    after: dict[str, dict[str, dict[str, Any]]] = {}
    events: list[dict[str, Any]] = []
    looks: list[tuple[str, str, dict[str, Any] | None, bool]] = []      # (id, name, channel or None, keep only)
    for stream in streams:
        sid = stream["id"]
        if stream.get("frozen"):                        # a stale feed says nothing
            looks.append((sid, "", None, True))
            continue
        if stream.get("status") == "disabled" or not stream.get("enabled", True):
            continue
        channel = stream.get("channel")
        if not isinstance(channel, dict):
            try:
                channel = channel_status.derive(stream, now)
            except (KeyError, TypeError, ValueError):
                looks.append((sid, "", None, True))
                continue
        unknown = channel["state"] == channel_status.NOT_MONITORED or silent(sid, now)
        looks.append((sid, str(stream.get("name") or sid), None if unknown else channel, unknown))
    for hook in hooks:
        if not hook["enabled"]:
            continue
        before, kept = trackers.get(hook["id"], {}), {}
        covered: set[str] = set()
        watch_s = 0.0
        if incidents and hook["id"] in incidents[0]:
            covered = incident_messages.members(incidents[2])
            # the incident has to be there before a channel is reported on its own. Counted from when the change was first
            # seen: a channel's `since` can lie further back than the wait when its state is first reported.
            watch_s = incident_messages.WRITER_WAIT_S
            memory = {k[len(INCIDENT_KEY):]: v for k, v in before.items() if k.startswith(INCIDENT_KEY)}
            if incidents[1] is not None:
                payloads, memory = incident_messages.due(incidents[1], memory, now, silent, set(hook["inputs"]) or None)
                events.extend({"hook_id": hook["id"], "id": p["id"], "created": now, "body": json.dumps(p, separators=(",", ":"))}
                              for p in payloads)
            kept.update({INCIDENT_KEY + k: v for k, v in memory.items()})
        for sid, name, channel, keep in looks:
            if hook["inputs"] and sid not in hook["inputs"]:
                continue
            tracker = before.get(sid)
            if keep:                                    # muted, planned or no data: what was reported stays; timers restart
                if tracker and tracker["state"] != "ok":
                    kept[sid] = {**tracker, "seen": None, "seen_at": None}
                continue
            told = bool(tracker) and tracker["state"] != "ok" and tracker.get("told", True)     # its Down went out on its own
            tracker, event = step(tracker, hook, channel, now, may_report, watch_s)
            # a message left out for an incident owes nothing afterwards; an end is owed for whatever was sent
            send = bool(event) and (sid not in covered or (told and event["state"] == "ok"))
            if tracker:
                if event:
                    tracker["told"] = send or told
                kept[sid] = tracker
            if send:
                event_id = secrets.token_hex(16)
                events.append({"hook_id": hook["id"], "id": event_id, "created": now, "body": _message(event_id, sid, name, **event)})
        if kept:
            after[hook["id"]] = kept
    return after, events


class Dispatch:
    """The detection loop and one delivery thread per webhook with something due, over a store (file or PostgreSQL)."""

    def __init__(self, store: Any, streams: Callable[[], list[dict[str, Any]]], silent: Callable[[str, float], bool],
                 clock: Callable[[], float] = time.time, threaded: bool = True, transport: Callable[..., str] = post) -> None:
        self.store, self.streams, self.silent, self.clock, self.threaded, self.transport = store, streams, silent, clock, threaded, transport
        self.started = clock()
        self.incidents: Callable[[float], Any] | None = None       # now -> the `incidents` argument of `detect`
        self.last_detect = 0.0
        self.stop_event = threading.Event()
        self.thread: threading.Thread | None = None
        self.workers: dict[str, threading.Thread] = {}

    def detect(self, now: float) -> None:
        hooks = self.store.list_hooks()
        before = self.store.load_trackers()
        if not any(h["enabled"] for h in hooks):
            if before:
                self.store.commit({}, [])
            return
        try:
            streams = self.streams()
        except Exception:  # noqa: BLE001 - no list of channels: no decision
            return
        after, events = detect(hooks, before, streams, now, self.silent, now - self.started >= STARTUP_GRACE_S,
                               self.incidents(now) if self.incidents else None)
        if events or after != before:
            self.store.commit(after, events)

    def deliver(self, hook_id: str) -> None:
        """Send what is due for one webhook, oldest first; a failure waits and holds the later ones back."""
        while not self.stop_event.is_set():
            hook = next((h for h in self.store.list_hooks() if h["id"] == hook_id and h["enabled"]), None)
            event = self.store.head(hook_id) if hook else None
            now = self.clock()
            if not event:
                return
            if now - event["created"] > EXPIRES_S:
                self.store.drop(hook_id, event["id"], "not delivered within 24 hours", now)
                continue
            if event["next_at"] > now:
                return
            try:
                send_event(hook, event["id"], event["body"], now, self.transport)
            except SendError as exc:
                wait = min(5.0 * 2 ** min(event["attempts"], 10), MAX_BACKOFF_S)
                self.store.retry(hook_id, event["id"], self.clock() + wait, str(exc), self.clock())
                LOG.warning("webhook %s: %s", hook_id, exc)
                return
            self.store.done(hook_id, event["id"], self.clock())

    def pump(self) -> None:
        now = self.clock()
        for hook in self.store.list_hooks():
            event = self.store.head(hook["id"]) if hook["enabled"] else None
            if not event or (event["next_at"] > now and now - event["created"] <= EXPIRES_S):
                continue
            if not self.threaded:
                self.deliver(hook["id"])
                continue
            worker = self.workers.get(hook["id"])
            if worker is None or not worker.is_alive():
                worker = self.workers[hook["id"]] = threading.Thread(target=self._deliver_safely, args=(hook["id"],),
                                                                    name=f"webhook-{hook['id']}", daemon=True)
                worker.start()

    def _deliver_safely(self, hook_id: str) -> None:
        try:
            self.deliver(hook_id)
        except Exception as exc:  # noqa: BLE001 - the next round starts a new worker
            LOG.warning("webhook %s: delivery stopped (%s)", hook_id, type(exc).__name__)

    def tick(self) -> None:
        now = self.clock()
        if now - self.last_detect >= DETECT_EVERY_S:
            self.last_detect = now
            self.detect(now)
        self.pump()

    def run(self) -> None:
        while not self.stop_event.is_set():
            try:
                self.tick()
            except Exception as exc:  # noqa: BLE001 - whatever a payload or the store does, the loop goes on
                LOG.warning("webhooks: %s", type(exc).__name__)
            self.stop_event.wait(1.0)

    def start(self) -> None:
        if self.threaded and self.thread is None:
            self.thread = threading.Thread(target=self.run, name="webhooks", daemon=True)
            self.thread.start()

    def stop(self, timeout: float = 3.0) -> None:
        self.stop_event.set()
        deadline = time.monotonic() + timeout
        for thread in [self.thread, *self.workers.values()]:
            if thread is not None and thread.is_alive():
                thread.join(timeout=max(0.0, deadline - time.monotonic()))


# ------------------------------------------------------------------------------------------------ the Docker store
def _write(path: Path, doc: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(f".{os.getpid()}.tmp")
    tmp.unlink(missing_ok=True)
    with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        json.dump(doc, handle, separators=(",", ":"))
    os.replace(tmp, path)


class FileWebhooks:
    """``webhooks.json`` and ``webhooks-state.json``. Settings that cannot be read mean no webhooks and are left as they are."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.state_path = self.path.with_name(self.path.stem + "-state.json")
        self.lock = threading.RLock()
        self.hooks: dict[str, dict[str, Any]] = {}
        self.trackers: dict[str, dict[str, dict[str, Any]]] = {}
        self.queue: dict[str, list[dict[str, Any]]] = {}
        self.stats: dict[str, dict[str, Any]] = {}
        self.broken = False
        try:
            self.hooks = {h["id"]: h for h in (normalise_saved(item) for item in json.loads(self.path.read_text())["webhooks"])}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("cannot read %s (%s): no webhook is sent", self.path, type(exc).__name__)
            self.broken = True
        try:
            state = json.loads(self.state_path.read_text())
            self.trackers, self.queue, self.stats = dict(state["trackers"]), dict(state["queue"]), dict(state["status"])
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("cannot read %s (%s): the queue starts empty", self.state_path, type(exc).__name__)

    def _save_hooks(self, hooks: dict[str, dict[str, Any]]) -> None:
        if self.broken:
            raise OSError("the file of webhooks cannot be read: repair or remove webhooks.json, then restart")
        _write(self.path, {"v": VERSION, "webhooks": list(hooks.values())})
        self.hooks = hooks

    def _save_state(self) -> None:
        try:
            _write(self.state_path, {"v": VERSION, "trackers": self.trackers, "queue": self.queue, "status": self.stats})
        except OSError as exc:                          # a full disk: keep sending from memory
            LOG.warning("cannot write %s (%s)", self.state_path, type(exc).__name__)

    def list_hooks(self) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(h) for h in self.hooks.values()]

    def save_hook(self, hook: dict[str, Any]) -> None:
        with self.lock:
            if hook["id"] not in self.hooks and len(self.hooks) >= MAX_HOOKS:
                raise ValueError(f"at most {MAX_HOOKS} webhooks")
            self._save_hooks({**self.hooks, hook["id"]: dict(hook)})
            if not hook["enabled"]:
                self.queue.pop(hook["id"], None)
                self.trackers.pop(hook["id"], None)
                self._save_state()

    def delete_hook(self, hook_id: str) -> bool:
        with self.lock:
            if hook_id not in self.hooks:
                return False
            self._save_hooks({k: v for k, v in self.hooks.items() if k != hook_id})
            for part in (self.queue, self.trackers, self.stats):
                part.pop(hook_id, None)
            self._save_state()
            return True

    def load_trackers(self) -> dict[str, dict[str, dict[str, Any]]]:
        with self.lock:
            return json.loads(json.dumps(self.trackers))

    def commit(self, trackers: dict[str, Any], events: list[dict[str, Any]]) -> None:
        with self.lock:
            live = {k for k, h in self.hooks.items() if h["enabled"]}      # one may have gone since it was looked at
            self.trackers = {k: v for k, v in trackers.items() if k in live}
            for event in events:
                if event["hook_id"] in live:
                    queue = self.queue.setdefault(event["hook_id"], [])
                    queue.append({"id": event["id"], "body": event["body"], "created": event["created"], "attempts": 0, "next_at": 0.0})
                    if len(queue) > MAX_QUEUE:
                        status = self._status(event["hook_id"])
                        status["dropped"] += len(queue) - MAX_QUEUE
                        del queue[:-MAX_QUEUE]
            self._save_state()

    def _status(self, hook_id: str) -> dict[str, Any]:
        return self.stats.setdefault(hook_id, {k: v for k, v in NO_STATUS.items() if k != "queued"})

    def head(self, hook_id: str) -> dict[str, Any] | None:
        with self.lock:
            queue = self.queue.get(hook_id)
            return dict(queue[0]) if queue else None

    def _remove(self, hook_id: str, event_id: str) -> bool:
        queue = self.queue.get(hook_id, [])
        left = [e for e in queue if e["id"] != event_id]
        self.queue[hook_id] = left
        return len(left) != len(queue)

    def done(self, hook_id: str, event_id: str, now: float) -> None:
        with self.lock:
            if self._remove(hook_id, event_id):
                status = self._status(hook_id)
                status.update(delivered=status["delivered"] + 1, last_ok=now, last_error="")
                self._save_state()

    def retry(self, hook_id: str, event_id: str, next_at: float, error: str, now: float) -> None:
        with self.lock:
            for event in self.queue.get(hook_id, []):
                if event["id"] == event_id:
                    event.update(attempts=event["attempts"] + 1, next_at=next_at)
                    self._status(hook_id).update(last_error=error, last_error_at=now)
                    self._save_state()

    def drop(self, hook_id: str, event_id: str, error: str, now: float) -> None:
        with self.lock:
            if self._remove(hook_id, event_id):
                status = self._status(hook_id)
                status.update(dropped=status["dropped"] + 1, last_error=error, last_error_at=now)
                self._save_state()

    def status(self, hook_id: str) -> dict[str, Any]:
        with self.lock:
            return {**NO_STATUS, **self.stats.get(hook_id, {}), "queued": len(self.queue.get(hook_id, []))}


def normalise_saved(item: dict[str, Any]) -> dict[str, Any]:
    return {"id": str(item["id"]), "name": str(item["name"]), "url": str(item["url"]), "secret": str(item["secret"]),
            "enabled": item.get("enabled") is True, "inputs": [str(i) for i in item.get("inputs") or []],
            "degraded": item.get("degraded") is True, "delay_s": int(item.get("delay_s", DEFAULT_DELAY_S))}


# ------------------------------------------------------------------------------------------------ the API
def is_path(path: str) -> bool:
    return path == PATH or path.startswith(PATH + "/")


_TESTS: list[float] = []
_TESTS_LOCK = threading.Lock()


def _brake(now: float) -> None:
    with _TESTS_LOCK:
        _TESTS[:] = [t for t in _TESTS if 0 <= now - t < 60]
        if len(_TESTS) >= TESTS_PER_MINUTE:
            raise ValueError("too many test messages in the last minute; wait a moment")
        _TESTS.append(now)


def test_message(hook: dict[str, Any], now: float, transport: Callable[..., str] = post) -> str:
    event_id = secrets.token_hex(16)
    body = json.loads(_message(event_id, "test", "Test channel", "ok", "ok", "", "Test message from StreamInsight.", now))
    return send_event(hook, event_id, json.dumps({**body, "test": True}, separators=(",", ":")), now, transport)


def serve(handler: Any, store: Any, known: Callable[[str], bool], method: str, path: str,
          clock: Callable[[], float] = time.time, transport: Callable[..., str] = post) -> bool:
    """Answer a webhook request through `handler` (an ApiHandler); False, with nothing read, when `path` is not ours.
    `known(stream_id)` says whether the channel exists. ValueError and errors of the store go to the caller."""
    if not is_path(path):
        return False
    hook_id, _, action = path[len(PATH) + 1:].partition("/")
    hooks = {h["id"]: h for h in store.list_hooks()}
    body: Any = None
    if method in ("POST", "PUT"):
        if int(handler.headers.get("Content-Length", "0")) > MAX_BODY:
            handler.close_connection = True
            raise ValueError("request body too large")
        body = handler._request_json()                      # read first: the connection stays usable after a refusal
        if handler.headers.get_content_type() != "application/json":
            raise ValueError("send the webhook as application/json")   # forces a CORS preflight

    def missing() -> bool:
        handler.close_connection = True
        handler._json({"error": "webhook not found" if hook_id else "not found"}, 404)
        return True

    def save(old: dict[str, Any] | None) -> dict[str, Any]:
        hook = normalise(body, old)
        added = set(hook["inputs"]) - set(old["inputs"] if old else ())
        unknown = [i for i in sorted(added) if not known(i)]
        if unknown:
            raise ValueError(f"unknown input: {unknown[0]}")
        store.save_hook(hook)
        return view(hook, store.status(hook["id"]))

    if method == "GET" and path == PATH:
        handler._json({"v": VERSION, "webhooks": [view(h, store.status(h["id"])) for h in hooks.values()],
                       "limits": {"webhooks": MAX_HOOKS, "secret_min": MIN_SECRET, "secret_max": MAX_SECRET,
                                  "delay_s_max": MAX_DELAY_S, "delay_s_default": DEFAULT_DELAY_S}})
    elif method == "POST" and path == PATH:
        if len(hooks) >= MAX_HOOKS:
            raise ValueError(f"at most {MAX_HOOKS} webhooks")
        handler._json(save(None), 201)
    elif hook_id not in hooks:
        return missing()
    elif method == "PUT" and not action:
        handler._json(save(hooks[hook_id]))
    elif method == "DELETE" and not action:
        if not store.delete_hook(hook_id):
            return missing()
        handler._json({"deleted": True})
    elif method == "POST" and action == "test":
        now = clock()
        _brake(now)
        try:
            handler._json({"ok": True, "detail": test_message(hooks[hook_id], now, transport)})
        except SendError as exc:
            raise ValueError(f"the test message was not accepted: {exc}") from None
    else:
        return missing()
    return True


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES). The delivery thread is started by notify.Notifier."""
    if not is_path(path):
        return False
    manager = handler.manager

    def known(stream_id: str) -> bool:
        return any(item.get("id") == stream_id for item in manager.settings.get("streams", []))

    return serve(handler, manager.notifier.webhooks.store, known, method, path,
                 transport=manager.notifier.webhooks.transport)
