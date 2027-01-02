"""API routes added from 2.2.0 on, in front of GroupApiHandler (app.py). They are not in ApiHandler.do_GET because services pin that
method by digest. This module does not import app.py: app.py puts ExtRoutes in front of its handler, and alarm-service calls
alarm_episodes over its own store, so both forms give the same answers.

A feature has its own route module in MODULES with `handle(handler, method, path, query) -> bool`: True when it answered
(`handler` is the ApiHandler, so _json, _send, _request_json, manager, headers), False without having read the body when the
path is not its own. `method` is GET (also for HEAD), POST, PUT or DELETE. It imports neither app.py nor api_ext, so a
Kubernetes service can call the same function from its own handler.
"""
from __future__ import annotations

import logging
import math
import time
from typing import Any

from . import (alarm_search, channel_metrics, channel_settings, evidence, expected_content, history, incident_api, incident_messages, input_test,
               link_loss, mutes, profiles, scte35_watch, share, webhooks)
from .reporting import channel_history

LOG = logging.getLogger(__name__)
EPISODE_PATHS = ("/api/alarms/episodes", "/v1/alarms/episodes")
MODULES = (expected_content, channel_settings, input_test, mutes, evidence, channel_history, share, webhooks, channel_metrics, profiles,
           incident_api, scte35_watch, incident_messages,
           link_loss, alarm_search)


def alarm_filters(query: dict[str, str], now: float) -> dict[str, Any]:
    """The filters of /api/alarms/spans, with the same error texts (ApiHandler._alarm_report)."""
    until = float(query["until"]) if query.get("until") else now
    since = float(query["since"]) if query.get("since") else until - 60 * float(query.get("minutes", 15))
    if not (math.isfinite(since) and math.isfinite(until)):
        raise ValueError("time range is not a number")
    if since >= until:
        raise ValueError("time range is empty")
    split = lambda key: [item for item in (query.get(key) or "").split(",") if item]
    return {
        "since": since, "until": until, "stream_id": query.get("stream_id"), "stream_ids": split("stream_ids"),
        "code": query.get("code"), "priority": int(query["priority"]) if query.get("priority") else None,
        "pid": int(query["pid"]) if query.get("pid") else None, "codes": split("codes"),
        "priorities": [int(p) for p in split("priorities")],
    }


def alarm_episodes(store: Any, query: dict[str, str]) -> dict[str, Any]:
    now = time.time()
    if query.get("format") == "columns":
        return history.episodes_columns(store, alarm_filters(query, now), now)
    limit = int(query.get("limit") or history.DEFAULT_EPISODES)
    if limit < 0:
        raise ValueError("limit must not be negative")
    return history.episodes_report(store, alarm_filters(query, now), now, min(limit, history.MAX_SPANS))


class ExtRoutes:
    """Mixin for a request handler; anything else goes to the class behind it."""

    def _module(self, method: str) -> bool:
        path, query = self._query()
        try:
            return any(module.handle(self, method, path, query) for module in MODULES)
        except (KeyError, TypeError, ValueError, OSError) as exc:
            self._json({"error": str(exc)}, 400)
            return True

    def do_GET(self) -> None:
        path, query = self._query()
        if path not in EPISODE_PATHS:
            if self._module("GET"):
                return None
            return super().do_GET()
        try:
            self._json(alarm_episodes(self.manager.store, query))
        except (KeyError, ValueError, OSError) as exc:
            self._json({"error": str(exc)}, 400)

    do_HEAD = do_GET

    def do_POST(self) -> None:
        if not self._module("POST"):
            super().do_POST()

    def do_PUT(self) -> None:
        if not self._module("PUT"):
            super().do_PUT()

    def do_DELETE(self) -> None:
        if self._module("DELETE"):
            return
        if not self.path.startswith("/api/streams/"):
            super().do_DELETE()
            return
        before, answer = self._input_ids(), self._json

        def clean_then_answer(data: object, *args: Any, **kwargs: Any) -> None:
            # Before the answer: whoever is told "deleted" must not find the channel's settings or share links still there.
            # Each on its own, and none may lose the answer: the channel is already deleted.
            for cleanup in (lambda: channel_settings.SqliteSettings(self.manager).forget_removed(),
                            lambda: share.forget_removed(self.manager),
                            lambda: channel_history.mark_removed(self.manager, before - self._input_ids())):
                try:
                    cleanup()
                except Exception:  # noqa: BLE001
                    LOG.warning("clean-up after deleting a channel failed", exc_info=True)
            answer(data, *args, **kwargs)

        self._json = clean_then_answer
        try:
            super().do_DELETE()
        finally:
            del self._json

    def _input_ids(self) -> set[str]:
        return {str(item.get("id")) for item in self.manager.settings.get("streams", [])}
