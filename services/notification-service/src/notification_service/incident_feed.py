"""alarm-service's incidents (2.7.0), read by a thread so that no message waits for them. Nothing is asked for while no rule
and no webhook has incident messages switched on."""
from __future__ import annotations

import json
import threading
import urllib.request
from typing import Any

from streamscope import incident_messages

from .log import log
from .store import PgStore

EVERY_S = 5.0
TIMEOUT_S = 5.0
MAX_BYTES = 8 << 20


def fetch(base_url: str) -> list[dict[str, Any]]:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))          # inside the cluster: never through a proxy
    with opener.open(f"{base_url}/api/incidents?state=all&limit={incident_messages.LIST_LIMIT}", timeout=TIMEOUT_S) as response:
        body = response.read(MAX_BYTES + 1)
    if len(body) > MAX_BYTES:
        raise ValueError("the list of incidents is too large")
    return json.loads(body)["incidents"]


def poll_if_wanted(source: incident_messages.Source, store: PgStore) -> None:
    doc = store.get_incident_settings()
    if doc["rules"] or doc["webhooks"]:
        source.poll()


def start(base_url: str, store: PgStore, stop: threading.Event | None = None) -> incident_messages.Source:
    source = incident_messages.Source(lambda: fetch(base_url))
    stop = stop or threading.Event()

    def run() -> None:
        while not stop.wait(EVERY_S):
            try:
                poll_if_wanted(source, store)
            except Exception as exc:  # noqa: BLE001  (database down: try again)
                log("incidents.settings_failed", level="warning", error=type(exc).__name__)

    threading.Thread(target=run, name="incidents", daemon=True).start()
    return source
