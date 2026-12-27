"""/api/incidents and the incident writer (2.7.0, docs/design/incidents-contract.md). The rules are in incidents.py.

The single application runs the writer as a thread (`start`); on Kubernetes alarm-service runs the same `write` loop and answers
with the same `serve`.
"""
from __future__ import annotations

import logging
import re
import threading
import time
from typing import Any, Callable, Mapping

from . import channel_settings, incidents

LOG = logging.getLogger(__name__)
PATH = "/api/incidents"
ROUTE = re.compile(PATH + r"/(\d{1,18})(?:/(own|notes))?")
MAX_BODY = 16 * 1024                # a note of 2000 characters, escaped
EVERY_S = 5.0
PRUNE_EVERY_S = 3600.0


# ---------------------------------------------------------------------------------------------------------- the writer
def look(store: Any, status: Mapping[str, Any], links: Mapping[str, Any], pending: Mapping[str, float] | None,
         now: float) -> Mapping[str, float] | None:
    """One look. Returns the new `pending`; unchanged when another writer had the lock."""
    channels = incidents.channels_from_status(status["streams"])
    result = store.step_incidents(lambda open_now: incidents.step(open_now, channels, links, now, pending))
    return pending if result is None else result


def write(store: Any, sources: Callable[[], tuple[Mapping[str, Any], Mapping[str, Any]]], stop: threading.Event,
          failed: Callable[[Exception], None], every: float = EVERY_S, clock: Callable[[], float] = time.time) -> None:
    """Look every `every` seconds until `stop`. `sources()` -> (status, links) of a complete answer; it raises when either
    cannot be read, and the look is skipped (a channel that is missing counts as deleted). `failed` hears of the first error
    of a run of errors."""
    pending: Mapping[str, float] | None = None
    pruned, failing = 0.0, False
    while not stop.wait(every):
        try:
            status, links = sources()
            if stop.is_set():       # an application that is stopping reports its channels as failed
                return
            now = clock()
            pending = look(store, status, links, pending, now)
            if now - pruned >= PRUNE_EVERY_S:
                store.prune_incidents(now)
                pruned = now
            failing = False
        except Exception as exc:  # noqa: BLE001 - the writer must go on
            if not failing:
                failed(exc)
            failing = True


def _read(manager: Any) -> tuple[dict[str, Any], dict[str, Any]]:
    documents = channel_settings.SqliteSettings(manager).all()
    return manager.status(lite=True), {sid: channel_settings.links_of(doc) for sid, doc in documents.items()}


def start(manager: Any) -> Callable[[], None]:
    """The writer of the single application; returns what stops it."""
    stop = threading.Event()
    thread = threading.Thread(target=write, name="incidents", daemon=True, args=(
        manager.store, lambda: _read(manager), stop, lambda exc: LOG.warning("incidents: look failed", exc_info=exc)))
    thread.start()

    def halt() -> None:
        stop.set()
        if thread.is_alive() and thread is not threading.current_thread():
            thread.join(timeout=10)

    return halt


# ---------------------------------------------------------------------------------------------------------- the API
def is_path(path: str) -> bool:
    return path == PATH or path.startswith(PATH + "/")


def serve(handler: Any, store: Any, context: Callable[[], tuple[Mapping[str, Any], Mapping[str, Any]]], method: str, path: str,
          query: dict[str, str], clock: Callable[[], float] = time.time) -> bool:
    """Answer through `handler` (an ApiHandler); False, with nothing read, when `path` is not ours. `context()` -> (links,
    states by channel id) for the comparison of linked channels. ValueError and errors of the store go to the caller."""
    if not is_path(path):
        return False
    match = ROUTE.fullmatch(path)
    number, action = (int(match[1]), match[2]) if match else (None, None)

    def answer(incident: dict[str, Any] | None, code: int = 200) -> None:
        if incident is None:
            handler._json({"error": "unknown incident"}, 404)
        else:
            handler._json(incidents.detail(incident, *context()), code)

    if method == "GET" and path == PATH:
        state, limit = incidents.list_query(query)
        handler._json(incidents.list_body(store.list_incidents(state, limit), store.open_incident_count()))
    elif method == "GET" and number is not None and action is None:
        answer(store.get_incident(number))
    elif method == "POST" and action:
        if int(handler.headers.get("Content-Length", "0")) > MAX_BODY:
            handler.close_connection = True
            raise ValueError("request body too large")
        body = handler._request_json()                      # read first: the connection stays usable after a refusal
        if handler.headers.get_content_type() != "application/json":
            raise ValueError("send it as application/json")                 # forces a CORS preflight
        act, code = (incidents.own, 200) if action == "own" else (incidents.add_note, 201)
        try:
            saved = store.change_incident(number, lambda incident: act(incident, body, clock()))
        except incidents.Closed as exc:
            handler._json({"error": str(exc)}, 409)
        else:
            answer(saved, code)
    else:
        handler.close_connection = True
        handler._json({"error": "not found"}, 404)
    return True


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if not is_path(path):
        return False
    manager = handler.manager

    def context() -> tuple[Mapping[str, Any], Mapping[str, Any]]:
        status, links = _read(manager)
        return links, {c["id"]: c for c in incidents.channels_from_status(status["streams"])}

    return serve(handler, manager.store, context, method, path, query)
