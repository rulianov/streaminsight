"""``GET /metrics/channels`` (2.6.0): the status of every channel in the Prometheus text format, the same in both forms
(the single application here, health-service in Kubernetes).

* ``streaminsight_channel_state{channel,name,state}``: 1 for the current state (ok, degraded, down, not_monitored), else 0.
* ``streaminsight_channel_cause_info{channel,name,cause}``: 1, only while there is a cause.
* ``streaminsight_channel_state_since_timestamp_seconds``: since when, only when known.
* ``streaminsight_channel_bitrate_bits_per_second``: only while the channel is monitored and its input is running.
* ``streaminsight_channel_viewer_episodes_active`` / ``_24h``: alarm episodes (per alarm code and PID) of the codes that
  viewers notice: running now / seen in the last 24 hours. Left out when the alarms cannot be read, and then
  ``streaminsight_channel_alarm_data_up`` is 0: "no data" must not look like "no episodes".

``channel`` is the input id. No addresses: URL, interface and status sentence are not exported.

It imports neither app.py nor api_ext; the functions before `handle` are pure.
"""
from __future__ import annotations

import time
from typing import Any, Iterable
from urllib.parse import urlencode

from . import alarm_catalog, history
from .reporting import channel_history

PATH = "/metrics/channels"
CONTENT_TYPE = "text/plain; version=0.0.4; charset=utf-8"
STATES = ("ok", "degraded", "down", "not_monitored")
WINDOW_S = 86400.0
PREFIX = "streaminsight_channel_"


def viewer_codes() -> list[str]:
    catalog = alarm_catalog.load()
    return sorted(code for code in catalog["alarms"] if alarm_catalog.alarm_class(code, catalog) == "viewer")


def episode_filters(now: float) -> dict[str, Any]:
    """The filters of `Store.alarm_spans` for the viewer episodes of the window (the keys of api_ext.alarm_filters)."""
    return {"since": now - WINDOW_S, "until": now, "stream_id": None, "stream_ids": [], "code": None, "priority": None,
            "pid": None, "codes": viewer_codes(), "priorities": []}


def episode_query(now: float) -> str:
    """The same as a query string of ``/v1/alarms/episodes``."""
    return urlencode({"since": f"{now - WINDOW_S:.3f}", "until": f"{now:.3f}", "limit": history.MAX_SPANS,
                      "codes": ",".join(viewer_codes())})


def _count(out: dict[str, list[int]], sid: str, active: bool) -> None:
    counts = out.setdefault(sid, [0, 0])
    counts[0] += active
    counts[1] += 1


def count_runs(runs: Iterable[dict[str, Any]], now: float, removed: dict[str, float] | None = None
               ) -> dict[str, list[int]]:
    """``{input id: [active, in the window]}`` from `Store.alarm_spans`, by the rules of `history.episodes_report`.
    ``removed``: when the input that had this id before was deleted; what ended before then is not counted."""
    out: dict[str, list[int]] = {}
    for run in runs:
        sid = run["stream_id"]
        gone = (removed or {}).get(sid, 0.0)
        if run["last_ts"] > gone and run["last_ts"] + history.ALARM_REPEAT_S >= now - WINDOW_S and run["first_ts"] <= now:
            _count(out, sid, run["last_ts"] >= now - history.SPAN_GAP_S)
    return out


def count_rows(rows: Iterable[dict[str, Any]], removed: dict[str, float] | None = None) -> dict[str, list[int]]:
    """The same from the rows of an episodes answer. A finished episode whose last record is not later than
    `channel_history.SETTLE_S` after the deletion of the input's predecessor is that one's."""
    out: dict[str, list[int]] = {}
    for row in rows:
        gone = (removed or {}).get(str(row.get("stream_id")))
        if gone is not None and isinstance(row.get("end"), (int, float)) and \
                row["end"] - history.ALARM_REPEAT_S <= gone + channel_history.SETTLE_S:
            continue
        if row.get("class") == "viewer":
            _count(out, str(row["stream_id"]), row.get("active") is True)
    return out


def _label(value: Any) -> str:
    return str(value).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _number(value: Any) -> str | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or abs(value) == float("inf"):
        return None
    return str(int(value)) if value == int(value) else f"{value:.3f}"


def render(items: Iterable[dict[str, Any]], episodes: dict[str, list[int]] | None) -> str:
    """The text from the items of ``/api/status`` (each with its ``channel`` object) and `count_runs` or `count_rows`;
    ``episodes`` None: the alarms could not be read."""
    families: dict[str, tuple[str, list[str]]] = {name: (text, []) for name, text in (
        ("state", "1 for the current state of the channel"),
        ("cause_info", "Why the channel is down or degraded"),
        ("state_since_timestamp_seconds", "Unix time since when the channel has its state"),
        ("bitrate_bits_per_second", "Received bitrate"),
        ("viewer_episodes_active", "Alarm episodes viewers notice, running now"),
        ("viewer_episodes_24h", "Alarm episodes viewers notice, seen in the last 24 hours"))}

    def add(name: str, labels: str, value: Any) -> None:
        number = _number(value)
        if number is not None:
            families[name][1].append(f"{PREFIX}{name}{{{labels}}} {number}")

    for item in items:
        sid = str(item.get("id"))
        channel = item.get("channel") or {}
        state = channel.get("state") if channel.get("state") in STATES else "not_monitored"
        labels = f'channel="{_label(sid)}",name="{_label(item.get("name") or sid)}"'
        for name in STATES:
            add("state", f'{labels},state="{name}"', int(name == state))
        if channel.get("cause"):
            add("cause_info", f'{labels},cause="{_label(channel["cause"])}"', 1)
        add("state_since_timestamp_seconds", labels, channel.get("since"))
        if state != "not_monitored" and item.get("status") == "running":
            add("bitrate_bits_per_second", labels, (item.get("metrics") or {}).get("bitrate_bps"))
        if episodes is not None:
            active, total = episodes.get(sid, (0, 0))
            add("viewer_episodes_active", labels, active)
            add("viewer_episodes_24h", labels, total)

    lines = []
    for name, (text, samples) in families.items():
        if samples:
            lines += [f"# HELP {PREFIX}{name} {text}", f"# TYPE {PREFIX}{name} gauge", *samples]
    lines += [f"# HELP {PREFIX}alarm_data_up 1 when the alarm episodes could be read",
              f"# TYPE {PREFIX}alarm_data_up gauge", f"{PREFIX}alarm_data_up {int(episodes is not None)}"]
    return "\n".join(lines) + "\n"


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if path != PATH or method != "GET":
        return False
    manager = handler.manager
    items = manager.status(lite=True)["streams"]
    now = time.time()
    try:
        episodes = count_runs(manager.store.alarm_spans(episode_filters(now)), now, channel_history.removed(manager))
    except Exception:  # noqa: BLE001 - the channel states must be served even when the alarms cannot be read
        episodes = None
    handler._send(render(items, episodes).encode(), CONTENT_TYPE)
    return True
