"""Incidents: which channel problems belong together and when they are over (2.7.0, docs/design/incidents-contract.md).

Pure: no database, no clock, no network. The writer (one only) calls `step` with the stored open incidents and the current
channel states and saves what comes back. Everything that decides about an incident is in the incident itself, so a restart of
the writer creates no duplicate.

* A channel opens an incident when it is Down, or has been Degraded for 60 s. Planned maintenance opens none.
* A channel whose fault began within 60 s of an incident's start joins it when it shares a network interface or a sender with a
  channel of it, or is linked to one (main/backup). The page calls this "possibly related".
* An incident closes when every channel of it has been OK for 5 minutes. A channel that fails again before that stays in it.
"""
from __future__ import annotations

import copy
import math
from typing import Any, Collection, Iterable, Mapping
from urllib.parse import parse_qsl, urlsplit

from . import channel_status

VERSION = 1
OPEN, CLOSED = "open", "closed"
DOWN, DEGRADED, OK, NOT_MONITORED = channel_status.DOWN, channel_status.DEGRADED, channel_status.OK, channel_status.NOT_MONITORED
DEGRADED_OPEN_S = 60.0
GROUP_WINDOW_S = 60.0
CLOSE_AFTER_S = 300.0
OPEN_HOLD_S = 5.0               # an incident is this old before its first message, so channels failing together are in it
UPDATE_HOLD_S = 30.0            # at least this long between two messages of one incident (never delays "cleared")
MAX_NAME, MAX_NOTE, MAX_NOTES = 60, 2000, 200
DEFAULT_LIMIT, MAX_LIMIT = 50, 200
RELATED = ("interface", "sender", "linked")
RELATED_TEXT = {"interface": "same network interface", "sender": "same sender", "linked": "linked channels"}


class Closed(Exception):
    """The action needs an open incident (HTTP 409)."""


# ---------------------------------------------------------------------------------------------------------- the channels
def sender_of(url: str, link_mode: str = "caller") -> str:
    """Who sends the stream, as far as the address says: the host an SRT or RIST caller connects to, or the source of a
    source-specific multicast (`udp://source@group:port`, `?sources=`). "" when not known."""
    try:
        parts = urlsplit(url)
        scheme, query = parts.scheme.lower(), {k.lower(): v for k, v in parse_qsl(parts.query)}
        if scheme in ("srt", "rist"):
            listener = link_mode == "listener" or query.get("mode") == "listener" or parts.netloc.startswith("@")
            return "" if listener else (parts.hostname or "")
        if scheme in ("udp", "rtp"):
            return parts.username or query.get("sources", "").split(",")[0]
    except ValueError:
        pass
    return ""


def interface_of(url: str, interface: str) -> str:
    """The network interface the stream arrives on. UDP and RTP without one use the default interface, which they share;
    for SRT and RIST nothing is assumed."""
    if interface.strip():
        return interface.strip()
    return "default" if url.split(":", 1)[0].lower() in ("udp", "rtp") else ""


def _number(value: Any) -> float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(value) else None


def channels_from_status(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """What `step` needs of the items of `/api/status`. An item without `channel` counts as not monitored."""
    out = []
    for item in items:
        channel = item.get("channel") if isinstance(item.get("channel"), dict) else {}
        url = str(item.get("url") or "")
        causes = [str(c) for c in channel.get("causes") or []]
        key = channel_status._phrase_key(causes) if causes else ""
        phrase = channel_status.PHRASES.get(key, ("",))[0] or channel_status.CONTENT_PHRASES.get(key, "")
        out.append({"id": str(item.get("id")), "name": str(item.get("name") or item.get("id")),
                    "state": channel.get("state") or NOT_MONITORED, "since": _number(channel.get("since")),
                    "cause": causes[0] if causes else "", "sentence": phrase,
                    "planned": bool(channel.get("planned")),
                    "gone": item.get("status") == "disabled" or item.get("enabled") is False,
                    "interface": interface_of(url, str(item.get("interface") or "")),
                    "sender": sender_of(url, str(item.get("link_mode") or "caller"))})
    return out


def _linked(links: Mapping[str, Any], a: str, b: str) -> bool:
    return any(item.get("stream_id") == other for one, other in ((a, b), (b, a)) for item in links.get(one) or [])


def _reasons(incident: Mapping[str, Any], channel: Mapping[str, Any], links: Mapping[str, Any]) -> set[str]:
    out = set()
    for member in incident["channels"]:
        for key in ("interface", "sender"):
            if channel[key] and member[key] == channel[key]:
                out.add(key)
        if _linked(links, member["id"], channel["id"]):
            out.add("linked")
    return out


# ---------------------------------------------------------------------------------------------------------- the lifecycle
def _member(channel: Mapping[str, Any], began: float) -> dict[str, Any]:
    return {**{k: channel[k] for k in ("id", "name", "state", "cause", "sentence", "interface", "sender")},
            "began": began, "ok_since": None}


def _refresh(member: dict[str, Any], channel: Mapping[str, Any] | None, now: float) -> None:
    if channel is None or channel["gone"]:          # deleted or switched off: nothing to wait for
        member.update(state=NOT_MONITORED, ok_since=member["ok_since"] or now)
        return
    state = channel["state"]
    member["name"] = channel["name"]
    if state in (DOWN, DEGRADED):
        # texts are changed only with the state or the cause, so that an unchanged incident is not written again
        member.update(state=state, ok_since=None, cause=channel["cause"], sentence=channel["sentence"])
    elif state == OK:
        member.update(state=OK, ok_since=member["ok_since"] or now)
    else:                                           # no current data is not OK
        member.update(state=NOT_MONITORED, ok_since=None)


def step(incidents: list[dict[str, Any]], channels: list[dict[str, Any]], links: Mapping[str, list[dict[str, str]]], now: float,
         pending: Mapping[str, float] | None = None) -> tuple[list[dict[str, Any]], dict[str, float]]:
    """One look of the writer. `incidents`: the stored OPEN incidents. `channels`: `channels_from_status` of a complete,
    successful status answer (skip the look otherwise: a missing channel counts as deleted). `links`: {id: [{"stream_id",
    "relation"}]}. `pending`: the second result of the previous call; losing it (restart) only delays, because `since` of the
    channel status says when the fault began.

    Returns (the incidents to save, pending). A new incident has `id` None; the store gives it one. Nothing is changed in
    place."""
    pending = dict(pending or {})
    by_id = {c["id"]: c for c in channels}
    open_now = [copy.deepcopy(i) for i in incidents if i["state"] == OPEN]
    before = [copy.deepcopy(i) for i in open_now]
    members: set[str] = set()
    for incident in open_now:
        for member in incident["channels"]:
            members.add(member["id"])
            _refresh(member, by_id.get(member["id"]), now)

    ready: list[tuple[float, str]] = []
    waiting: dict[str, float] = {}
    for channel in channels:
        cid = channel["id"]
        if cid in members or channel["planned"] or channel["gone"] or channel["state"] not in (DOWN, DEGRADED):
            continue
        since = channel["since"]
        since = now if since is None or since > now else since
        began = min(pending.get(cid, since), since)
        if channel["state"] == DOWN or now - began >= DEGRADED_OPEN_S:
            ready.append((began, cid))
        else:
            waiting[cid] = began

    for began, cid in sorted(ready):
        channel = by_id[cid]
        for incident in sorted(open_now, key=lambda i: i["started"]):
            if abs(began - incident["started"]) <= GROUP_WINDOW_S:
                reasons = _reasons(incident, channel, links)
                if reasons:
                    incident["channels"].append(_member(channel, began))
                    incident["related"] = [r for r in RELATED if r in reasons or r in incident["related"]]
                    incident["started"] = min(incident["started"], began)
                    break
        else:
            open_now.append({"v": VERSION, "id": None, "state": OPEN, "started": began, "opened": now, "updated": now,
                             "closed": None, "revision": 0, "severity": DEGRADED, "related": [], "owner": None,
                             "channels": [_member(channel, began)], "notes": []})

    changed = []
    for index, incident in enumerate(open_now):
        if any(m["state"] == DOWN for m in incident["channels"]):
            incident["severity"] = DOWN
        if all(m["ok_since"] is not None and now - m["ok_since"] >= CLOSE_AFTER_S for m in incident["channels"]):
            incident.update(state=CLOSED, closed=now)
        if index >= len(before) or incident != before[index]:
            incident.update(revision=incident["revision"] + 1, updated=now)
            changed.append(incident)
    return changed, waiting


# ---------------------------------------------------------------------------------------------------------- user actions
def _text(value: Any, limit: int, what: str, lines: bool = False) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{what} must be text")
    value = value.replace("\r\n", "\n").strip()
    if len(value) > limit or not (value.replace("\n", "") if lines else value).isprintable():
        raise ValueError(f"{what} is {'text' if lines else 'one line'} of at most {limit} characters")
    return value


def _body(body: Any, keys: tuple[str, ...]) -> Mapping[str, Any]:
    if not isinstance(body, dict) or set(body) - set(keys):
        raise ValueError(f"send an object with: {', '.join(keys)}")
    return body


def _touched(incident: Mapping[str, Any], now: float, **change: Any) -> dict[str, Any]:
    return {**copy.deepcopy(dict(incident)), **change, "revision": incident["revision"] + 1, "updated": now}


def own(incident: Mapping[str, Any], body: Any, now: float) -> dict[str, Any]:
    """"I am on it": {"name": "typed name"}; "" releases. There is no login, so the page shows "entered name"."""
    name = _text(_body(body, ("name",)).get("name"), MAX_NAME, "the name")
    if incident["state"] != OPEN:
        raise Closed("the incident is closed")
    return _touched(incident, now, owner={"name": name, "at": now} if name else None)


def add_note(incident: Mapping[str, Any], body: Any, now: float) -> dict[str, Any]:
    """{"text", "name"?}; also for a closed incident."""
    body = _body(body, ("text", "name"))
    text = _text(body.get("text"), MAX_NOTE, "a note", lines=True)
    if not text:
        raise ValueError("a note needs a text")
    notes = list(incident["notes"])
    if len(notes) >= MAX_NOTES:
        raise ValueError(f"an incident holds at most {MAX_NOTES} notes")
    notes.append({"id": len(notes) + 1, "at": now, "name": _text(body.get("name", ""), MAX_NAME, "the name"), "text": text})
    return _touched(incident, now, notes=notes)


# ---------------------------------------------------------------------------------------------------------- API views
def title(incident: Mapping[str, Any]) -> str:
    channels = incident["channels"]
    phrases = {m["sentence"] for m in channels}
    phrase = phrases.pop() if len(phrases) == 1 else ""
    if len(channels) == 1:
        return f"{channels[0]['name']}: {phrase or 'problem'}"
    return f"{len(channels)} channels: {phrase}" if phrase else f"{len(channels)} channels with problems"


def summary(incident: Mapping[str, Any]) -> dict[str, Any]:
    out = {k: copy.deepcopy(v) for k, v in incident.items() if k != "notes"}
    notes = incident.get("notes")
    out.update(title=title(incident), note_count=len(notes) if notes is not None else incident.get("note_count", 0))
    return out


def compare_links(links: Mapping[str, list[dict[str, str]]], states: Mapping[str, Mapping[str, Any]],
                  only: Collection[str] | None = None) -> list[dict[str, str]]:
    """Status of linked channels side by side (C5: status only, not content). `states`: {id: {"name", "state"}}. A link to a
    channel that is not in `states` is left out. `only`: the links that touch one of these ids.

    Entries {"stream_id", "other", "relation", "verdict", "text"}; "backup": `other` is the backup of `stream_id`;
    "downstream": `other` is the same channel measured later. Verdicts: both_ok, main_bad, backup_bad, both_bad,
    fault_at_or_before, fault_between, only_earlier_bad, unknown."""
    out = []
    for cid in sorted(links):
        for link in links[cid] or []:
            other, relation = link["stream_id"], link["relation"]
            if other == cid or cid not in states or other not in states or (only is not None and cid not in only and other not in only):
                continue
            a, b = states[cid], states[other]
            bad = [{OK: False, DOWN: True, DEGRADED: True}.get(s["state"]) for s in (a, b)]
            if None in bad:
                verdict, text = "unknown", "One of the two is not monitored"
            elif relation == "backup":
                verdict, text = {(False, False): ("both_ok", "Main and backup good"),
                                 (True, False): ("main_bad", "Main bad, backup good"),
                                 (False, True): ("backup_bad", "Main good, backup bad"),
                                 (True, True): ("both_bad", "Main and backup both bad")}[tuple(bad)]
            else:
                verdict, text = {(False, False): ("both_ok", "Good at both points"),
                                 (True, True): ("fault_at_or_before", f"The fault starts at or before {a['name']}"),
                                 (False, True): ("fault_between", f"The fault starts between {a['name']} and {b['name']}"),
                                 (True, False): ("only_earlier_bad", f"Bad at {a['name']}, good at {b['name']}")}[tuple(bad)]
            out.append({"stream_id": cid, "other": other, "relation": relation, "verdict": verdict, "text": text})
    return out


def detail(incident: Mapping[str, Any], links: Mapping[str, list[dict[str, str]]] | None = None,
           states: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """One incident with its notes and, for its channels, the comparison with the linked ones."""
    ids = {m["id"] for m in incident["channels"]}
    return {**summary(incident), "notes": copy.deepcopy(list(incident["notes"])),
            "links": compare_links(links or {}, states or {}, ids)}


def list_query(query: Mapping[str, str]) -> tuple[str, int]:
    """(state: open|closed|all, limit) of GET /api/incidents."""
    state = query.get("state") or OPEN
    if state not in (OPEN, CLOSED, "all"):
        raise ValueError("state is open, closed or all")
    limit = int(query.get("limit") or DEFAULT_LIMIT)
    if limit < 1:
        raise ValueError("limit must be at least 1")
    return state, min(limit, MAX_LIMIT)


def list_body(incidents: Iterable[Mapping[str, Any]], open_count: int) -> dict[str, Any]:
    """`incidents` as the store returned them: open ones first, then by start, newest first."""
    ordered = sorted(incidents, key=lambda i: (i["state"] != OPEN, -i["started"], -(i["id"] or 0)))
    return {"v": VERSION, "open": open_count, "incidents": [summary(i) for i in ordered]}


# ---------------------------------------------------------------------------------------------------------- messages
def _payload(incident: Mapping[str, Any], event: str, number: int, channels: list[dict[str, Any]],
             released: str = "") -> dict[str, Any]:
    owner = (incident["owner"] or {}).get("name")
    related = list(incident["related"])
    shown = {**incident, "channels": channels}
    head = f"Incident #{incident['id']}"
    if event == "cleared":
        over = max((m["ok_since"] or incident["closed"] for m in incident["channels"]), default=incident["closed"])
        heading = f"{head} cleared: {title(shown)}"
        text = (f"All channels have been OK for {channel_status.format_duration(CLOSE_AFTER_S)}. "
                f"The problem lasted {channel_status.format_duration(over - incident['started'])}.")
    else:
        heading = f"{head}{' updated' if event == 'updated' else ''}: {title(shown)}"
        text = "Affected: " + ", ".join(m["name"] for m in channels) + "."
        if related and len(channels) > 1:
            text += f" Possibly related: {', '.join(RELATED_TEXT[r] for r in related)}."
        if owner:
            text += f" {owner} is on it."
        elif released:
            text += f" {released} is no longer on it."
    return {"v": VERSION, "type": "incident", "event": event, "id": f"incident-{incident['id']}-{number}", "title": heading,
            "text": text,
            "incident": {"id": incident["id"], "revision": incident["revision"], "state": incident["state"],
                         "severity": incident["severity"], "started": incident["started"], "closed": incident["closed"],
                         "related": related, "owner": owner,
                         "channels": [{k: m[k] for k in ("id", "name", "state", "cause", "sentence", "began")} for m in channels]}}


def message(incident: Mapping[str, Any], sent: Mapping[str, Any] | None, now: float, silent: Collection[str] = (),
            only: Collection[str] | None = None) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """The message due for one destination, and what to remember. `sent`: what `message` returned last for this destination
    and incident (None: nothing sent). `silent`: muted or planned channels. `only`: the channels of the destination's rule.

    One "opened", "updated" when a channel is added, Degraded becomes Down or somebody takes it (at most one per 30 s), and one
    "cleared" if "opened" was sent. The returned memory is JSON; keep it until the incident is closed and done."""
    channels = [m for m in incident["channels"] if m["id"] not in silent and (only is None or m["id"] in only)]
    owner = (incident["owner"] or {}).get("name")
    if sent is None:
        if incident["state"] != OPEN or not channels or now - incident["opened"] < OPEN_HOLD_S:
            return None, None
        event, known, number = "opened", [], 1
    elif sent["done"]:
        return None, dict(sent)
    else:
        known, number = sent["channels"], sent["n"] + 1
        if incident["state"] == CLOSED:
            if not channels:
                return None, {**sent, "done": True}
            event = "cleared"
        else:
            news = (any(m["id"] not in known for m in channels) or owner != sent["owner"]
                    or (sent["severity"] == DEGRADED and incident["severity"] == DOWN))
            if not news or not channels or now - sent["at"] < UPDATE_HOLD_S:
                return None, dict(sent)
            event = "updated"
    after = {"n": number, "at": now, "severity": incident["severity"], "owner": owner, "done": event == "cleared",
             "channels": list(dict.fromkeys([*known, *(m["id"] for m in channels)]))}
    released = (sent["owner"] or "") if sent and not owner else ""
    return _payload(incident, event, number, channels, released), after
