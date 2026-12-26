"""Muting a channel: /api/mutes (2.3.0, docs/design/product-implementation-plan.md 4.1).

A muted channel sends no alarm or input message; its status and its availability stay as they are. One mute per channel, at
most 7 days; muting a muted channel replaces the mute.

    GET    /api/mutes      -> {"v":1,"mutes":[{"id","stream_id","start","end","reason"}]}   (running ones)
    POST   /api/mutes      {"stream_id","duration_s","reason"?} -> 201, the mute
    DELETE /api/mutes/{id} -> {"deleted": true}

Docker: `mutes.json` beside the notification settings, never inside them or config.json (a rollback ignores the file).
Kubernetes: table `mutes` of notification-service, which serves the same routes through `serve`.

A store has `list_mutes(now)`, `add_mute(mute, now)` and `delete_mute(id, now) -> bool`.
"""
from __future__ import annotations

import json
import logging
import math
import os
import secrets
import threading
import time
from pathlib import Path
from typing import Any, Callable

PATH = "/api/mutes"
VERSION = 1
MAX_DURATION_S = 7 * 86400
MAX_REASON = 200
MAX_BODY = 4096
LOG = logging.getLogger("streamscope.mutes")


def is_path(path: str) -> bool:
    return path == PATH or path.startswith(PATH + "/")


def new_mute(body: Any, now: float) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) - {"stream_id", "duration_s", "reason"}:
        raise ValueError("send stream_id, duration_s and optionally reason")
    sid, duration, reason = body.get("stream_id"), body.get("duration_s"), body.get("reason", "")
    if not isinstance(sid, str) or not sid:
        raise ValueError("stream_id is required")
    if isinstance(duration, bool) or not isinstance(duration, (int, float)) or not math.isfinite(duration) or duration < 1:
        raise ValueError("duration_s must be a number of seconds, at least 1")
    if duration > MAX_DURATION_S:
        raise ValueError("a mute lasts at most 7 days")
    if not isinstance(reason, str) or not reason.isprintable() or len(reason) > MAX_REASON:
        raise ValueError(f"the reason is one line of text of at most {MAX_REASON} characters")
    return {"id": secrets.token_hex(4), "stream_id": sid, "start": now, "end": now + duration, "reason": reason.strip()}


class FileMutes:
    """The Docker store. A file that cannot be read means no mutes: messages are sent."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock = threading.Lock()
        self.mutes: dict[str, dict[str, Any]] = {}          # stream id -> mute
        try:
            for item in json.loads(self.path.read_text())["mutes"]:
                self.mutes[str(item["stream_id"])] = {
                    "id": str(item["id"]), "stream_id": str(item["stream_id"]), "start": float(item["start"]),
                    "end": float(item["end"]), "reason": str(item.get("reason") or "")}
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("cannot read %s (%s): no channel is muted", self.path, type(exc).__name__)
            self.mutes = {}

    def _running(self, now: float) -> dict[str, dict[str, Any]]:
        return {sid: m for sid, m in self.mutes.items() if m["end"] > now}

    def _write(self, mutes: dict[str, dict[str, Any]]) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps({"v": VERSION, "mutes": list(mutes.values())}) + "\n")
        os.replace(tmp, self.path)
        self.mutes = mutes

    def muted(self, stream_id: str, now: float) -> bool:
        mute = self.mutes.get(stream_id)
        return mute is not None and mute["end"] > now

    def list_mutes(self, now: float) -> list[dict[str, Any]]:
        with self.lock:
            return sorted((dict(m) for m in self._running(now).values()), key=lambda m: (m["start"], m["stream_id"]))

    def add_mute(self, mute: dict[str, Any], now: float) -> None:
        with self.lock:
            self._write({**self._running(now), mute["stream_id"]: dict(mute)})

    def delete_mute(self, mute_id: str, now: float) -> bool:
        with self.lock:
            running = self._running(now)
            left = {sid: m for sid, m in running.items() if m["id"] != mute_id}
            if len(left) == len(running):
                return False
            self._write(left)
            return True


def serve(handler: Any, store: Any, known: Callable[[str], bool], method: str, path: str,
          clock: Callable[[], float] = time.time) -> bool:
    """Answer a mute request through `handler` (an ApiHandler); False, with nothing read, when `path` is not ours.
    `known(stream_id)` says whether the channel exists. ValueError and errors of the store go to the caller."""
    if not is_path(path):
        return False
    now = clock()
    if method == "GET" and path == PATH:
        handler._json({"v": VERSION, "mutes": store.list_mutes(now)})
    elif method == "POST" and path == PATH:
        if int(handler.headers.get("Content-Length", "0")) > MAX_BODY:
            handler.close_connection = True
            raise ValueError("request body too large")
        body = handler._request_json()                      # read first: the connection stays usable after a refusal
        if handler.headers.get_content_type() != "application/json":
            raise ValueError("send the mute as application/json")      # forces a CORS preflight
        mute = new_mute(body, now)
        if not known(mute["stream_id"]):
            handler._json({"error": "unknown input"}, 404)
        else:
            store.add_mute(mute, now)
            handler._json(mute, 201)
    elif method == "DELETE" and path.startswith(PATH + "/") and store.delete_mute(path[len(PATH) + 1:], now):
        handler._json({"deleted": True})
    else:
        handler.close_connection = True
        handler._json({"error": "mute not found" if method == "DELETE" else "not found"}, 404)
    return True


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if not is_path(path):
        return False
    manager = handler.manager

    def known(stream_id: str) -> bool:
        return any(item.get("id") == stream_id for item in manager.settings.get("streams", []))

    return serve(handler, manager.notifier.mutes, known, method, path)
