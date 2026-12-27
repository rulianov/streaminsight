"""Incident messages (2.7.0, docs/design/incidents-contract.md, package 7C): one message per incident, updates and "cleared".

Off by default and switched on per notification rule and per webhook::

    GET /api/incident-messages   -> {"v":1,"rules":[rule id],"webhooks":[webhook id]}
    PUT /api/incident-messages   {"rules":[...],"webhooks":[...]} -> the same

The switch has its own document, never the notification settings (an older release must still read those): Docker
``incident-messages.json`` and what was sent in ``incident-messages-state.json``, beside them; Kubernetes tables of
notification-service, which serves the route through `serve`. A store has ``get_incident_settings()`` and
``save_incident_settings(doc)``.

What is said and when is decided by `incidents.message`; this module says to whom:

* a notification destination gets them when a switched-on rule sends to it, for the channels of those rules (`destinations`,
  `notify_step`). Its "Input down" and "Input restored" messages for a channel of an open incident are left out, and one for a
  channel that is in none yet waits `WRITER_WAIT_S` for the incident to appear (`split`);
* a webhook gets the payload as it is (webhooks.detect).

When the incidents cannot be read, nothing is sent and the memory stays; the separate messages keep working.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from pathlib import Path
from typing import Any, Callable, Collection, Iterable, Mapping

from . import incidents

PATH = "/api/incident-messages"
VERSION = 1
MAX_BODY = 16384
MAX_IDS = 100
LIST_LIMIT = incidents.MAX_LIMIT
FRESH_S = 30.0          # messages are decided only on a list at most this old
STALE_S = 120.0         # and the separate messages are left out on the strength of one at most this old
WRITER_WAIT_S = 15.0    # the writer looks every 5 s: how long a separate Down message waits for its incident
LOG = logging.getLogger("streamscope.incident_messages")
EMPTY: dict[str, Any] = {"v": VERSION, "rules": [], "webhooks": []}

Memory = dict[tuple[str, str], dict[str, Any]]      # (destination id, incident id) -> memory of incidents.message


class Source:
    """The incidents as last read. `fetch()` returns open and recently closed incident documents and raises when it cannot."""

    def __init__(self, fetch: Callable[[], list[dict[str, Any]]], clock: Callable[[], float] = time.time) -> None:
        self.fetch, self.clock = fetch, clock
        self._state: tuple[list[dict[str, Any]], float, bool] = ([], float("-inf"), False)

    def poll(self, now: float | None = None) -> None:
        now = self.clock() if now is None else now
        try:
            self._state = (list(self.fetch()), now, True)
        except Exception as exc:  # noqa: BLE001 - whatever fails, nothing is decided on it
            if self._state[2] or self._state[1] == float("-inf"):
                LOG.warning("incidents cannot be read (%s): no incident message is sent", type(exc).__name__)
            self._state = (self._state[0], self._state[1], False)

    def fresh(self, now: float) -> list[dict[str, Any]] | None:
        items, at, ok = self._state
        return items if ok and now - at <= FRESH_S else None

    def known(self, now: float) -> list[dict[str, Any]]:
        items, at, _ok = self._state
        return items if now - at <= STALE_S else []


def members(items: Iterable[Mapping[str, Any]]) -> set[str]:
    """The channels of the open incidents."""
    return {m["id"] for i in items if i["state"] == incidents.OPEN for m in i["channels"]}


def due(items: Iterable[Mapping[str, Any]], sent: Mapping[str, Mapping[str, Any]], now: float,
        silent: Callable[[str, float], bool], only: Collection[str] | None) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """For one destination: the payloads due, and its new memory {incident id: memory}. `items`: a successful read; the memory
    of an incident that is no longer in it, or is done, is dropped."""
    payloads, after = [], {}
    for incident in sorted(items, key=lambda i: i["id"]):
        key = str(incident["id"])
        quiet = {m["id"] for m in incident["channels"] if silent(m["id"], now)}
        payload, memory = incidents.message(incident, sent.get(key), now, silent=quiet, only=only)
        if payload:
            payloads.append(payload)
        if memory and not (memory["done"] and incident["state"] == incidents.CLOSED):
            after[key] = memory
    return payloads, after


# ---------------------------------------------------------------------------------------------- notification destinations
def destinations(cfg: Mapping[str, Any], rules: Collection[str]) -> dict[str, set[str] | None]:
    """{destination id: the channels its switched-on rules watch (None: all)}."""
    enabled = {c["id"] for c in cfg.get("channels", []) if c["enabled"]}
    out: dict[str, set[str] | None] = {}
    for rule in cfg.get("rules", []):
        if not rule["enabled"] or rule["id"] not in rules:
            continue
        for cid in enabled.intersection(rule["channels"]):
            scope = out.get(cid, set())
            out[cid] = None if scope is None or not rule["inputs"] else scope | set(rule["inputs"])
    return out


def item(payload: Mapping[str, Any], now: float, when: Callable[[float], str], instance: str, public_url: str) -> dict[str, Any]:
    """The payload as one item of a notification (notify.render)."""
    incident = payload["incident"]
    head = f"Incident #{incident['id']}"
    down = incident["severity"] == incidents.DOWN
    return {"severity": "ok" if payload["event"] == "cleared" else "critical" if down else "warning", "subject": head,
            "title": payload["title"][len(head):].lstrip(": "), "text": payload["text"],
            "meta": [f"started {when(incident['started'])}", instance], "ts": now,
            "link": f"{public_url}/#incidents" if public_url else "", "code": "INCIDENT", "priority": 1 if down else 2,
            "key": payload["id"]}


def notify_step(cfg: Mapping[str, Any], selection: Mapping[str, Any], source: Source | None, memory: Memory, now: float,
                silent: Callable[[str, float], bool], when: Callable[[float], str], instance: str,
                ) -> tuple[list[tuple[str, dict[str, Any]]], Memory, dict[str, tuple[set[str] | None, set[str]]]]:
    """One look for the notification destinations: ([(destination id, item)], new memory, cover for `split`)."""
    targets = destinations(cfg, set(selection.get("rules") or ()))
    if not targets:
        return [], {}, {}
    memory = {key: value for key, value in memory.items() if key[0] in targets}
    fresh = source.fresh(now) if source else None
    in_incident = members(source.known(now)) if source else set()
    cover = {cid: (scope, in_incident) for cid, scope in targets.items()}
    if fresh is None:
        return [], memory, cover
    queued: list[tuple[str, dict[str, Any]]] = []
    after: Memory = {}
    for cid, scope in targets.items():
        sent = {key[1]: value for key, value in memory.items() if key[0] == cid}
        payloads, kept = due(fresh, sent, now, silent, scope)
        queued += [(cid, item(p, now, when, instance, cfg.get("public_url") or "")) for p in payloads]
        after.update({(cid, key): value for key, value in kept.items()})
    return queued, after, cover


def split(items: list[dict[str, Any]], now: float, cover: tuple[set[str] | None, set[str]] | None,
          flush_all: bool = False, told: Collection[str] = ()) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """(items to send, items that wait) of one destination; the "Input down/restored" items (they carry `sid`) of channels in an
    incident are in neither. ``told``: the channels whose "Input down" was sent to this destination on its own - their "Input
    restored" is sent whatever incident they are in by then."""
    if cover is None:
        return items, []
    scope, in_incident = cover
    restored = {i.get("sid") for i in items if i.get("code") == "INPUT_RESTORED"}
    send, wait = [], []
    for entry in items:
        sid = entry.get("sid")
        if sid is None or (scope is not None and sid not in scope) or (entry.get("code") == "INPUT_RESTORED" and sid in told):
            send.append(entry)
        elif sid in in_incident:
            continue
        elif (not flush_all and entry.get("code") == "INPUT_DOWN" and entry["severity"] == "critical" and sid not in restored
              and now - entry.get("queued", entry["since"]) < WRITER_WAIT_S):
            wait.append(entry)
        else:
            send.append(entry)
    return send, wait


# ---------------------------------------------------------------------------------------------------------------- settings
def normalise(body: Any, rules: Collection[str], webhooks: Collection[str]) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) - {"v", "rules", "webhooks"} or body.get("v", VERSION) != VERSION:
        raise ValueError("send rules and webhooks")
    out: dict[str, Any] = {"v": VERSION}
    for key, known, what in (("rules", rules, "rule"), ("webhooks", webhooks, "webhook")):
        ids = body.get(key)
        if not isinstance(ids, list) or len(ids) > MAX_IDS or not all(isinstance(i, str) for i in ids):
            raise ValueError(f"{key} is a list of {what} ids")
        unknown = [i for i in ids if i not in known]
        if unknown:
            raise ValueError(f"unknown {what}: {unknown[0][:64]}")
        out[key] = list(dict.fromkeys(ids))
    return out


def view(doc: Mapping[str, Any], rules: Collection[str], webhooks: Collection[str]) -> dict[str, Any]:
    """Without the ids of rules and webhooks that were deleted, so that it can be sent back."""
    return {"v": VERSION, "rules": [i for i in doc.get("rules") or [] if i in rules],
            "webhooks": [i for i in doc.get("webhooks") or [] if i in webhooks]}


def serve(handler: Any, store: Any, rules: Callable[[], Collection[str]], webhooks: Callable[[], Collection[str]],
          method: str, path: str) -> bool:
    """Answer GET or PUT through `handler` (an ApiHandler); False, with nothing read, for anything else."""
    if path != PATH or method not in ("GET", "PUT"):
        return False
    if method == "GET":
        handler._json(view(store.get_incident_settings(), rules(), webhooks()))
        return True
    if int(handler.headers.get("Content-Length", "0")) > MAX_BODY:
        handler.close_connection = True
        raise ValueError("request body too large")
    body = handler._request_json()                          # read first: the connection stays usable after a refusal
    if handler.headers.get_content_type() != "application/json":
        raise ValueError("send the settings as application/json")      # forces a CORS preflight
    doc = normalise(body, rules(), webhooks())
    store.save_incident_settings(doc)
    handler._json(doc)
    return True


class FileStore:
    """The Docker store. Files that cannot be read mean nothing switched on, or nothing sent yet."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.state_path = self.path.with_name(self.path.stem + "-state.json")
        self.lock = threading.Lock()
        self.settings: dict[str, Any] = dict(EMPTY)
        self.sent: Memory = {}
        try:
            doc = json.loads(self.path.read_text())
            self.settings = {"v": VERSION, "rules": [str(i) for i in doc["rules"]], "webhooks": [str(i) for i in doc["webhooks"]]}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("cannot read %s (%s): no incident message is sent", self.path, type(exc).__name__)
        try:
            self.sent = {(str(d), str(i)): dict(m) for d, i, m in json.loads(self.state_path.read_text())["sent"]}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("cannot read %s (%s): nothing counts as sent", self.state_path, type(exc).__name__)

    @staticmethod
    def _write(path: Path, doc: Mapping[str, Any]) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(doc) + "\n")
        os.replace(tmp, path)

    def get_incident_settings(self) -> dict[str, Any]:
        with self.lock:
            return json.loads(json.dumps(self.settings))

    def save_incident_settings(self, doc: dict[str, Any]) -> None:
        with self.lock:
            self._write(self.path, doc)
            self.settings = doc

    def load_sent(self) -> Memory:
        return dict(self.sent)

    def save_sent(self, sent: Memory) -> None:
        if sent == self.sent:
            return
        self.sent = dict(sent)
        try:
            self._write(self.state_path, {"v": VERSION, "sent": [[d, i, m] for (d, i), m in sent.items()]})
        except OSError as exc:                              # a full disk: keep going from memory
            LOG.warning("cannot write %s (%s)", self.state_path, type(exc).__name__)


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if path != PATH:
        return False
    notifier = handler.manager.notifier
    return serve(handler, notifier.incident_store, lambda: {r["id"] for r in notifier.settings["rules"]},
                 lambda: {h["id"] for h in notifier.webhooks.store.list_hooks()}, method, path)
