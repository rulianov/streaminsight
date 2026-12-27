"""Settings per channel that 2.1.0 does not know (2.3.0, docs/design/product-implementation-plan.md 4.1).

They live in their own document, never in config.json `streams[]` (2.1.0 cannot start with an unknown key there):

    {"v":1,"contacts":{"sender":"","network":"","encoder":"","admin":""},"profile":null,"content":null,"expected":null,"links":null}

Docker: SQLite table `channel_settings`. Kubernetes: the LiveSource annotation `streaminsight.io/settings`, written by source-registry
with its own server-side-apply field manager so that an edit of the input (which applies only the registry's own fields) keeps it.

`links` (2.7.0) names the other inputs that carry the same channel:
`{"v":1,"items":[{"stream_id","relation":"backup"|"downstream"}]}`: `stream_id` is the backup of this channel, or the same channel
measured later. A link is saved on one of the two channels only. `markers` (2.7.0) is the ad marker supervision of the channel:
`{"v":1,"no_marker_h","no_return_s","overrun_s"}`, each null = that check off. The key is there only while one check is on.
`content` switches the black, frozen and silent checks of the channel on (2.4.0): content_check.py.
`expected` is the saved content of the channel (2.4.0): expected_content.py, which also has the one-click routes for it.
`profile` records the profile whose limits were applied (2.6.0): profiles.py. The limits themselves are input settings.

GET /api/channel-settings/{id}  -> {"id", "revision", "settings"}
PUT /api/channel-settings/{id}  {"revision": n, "settings": {...}} -> the same; 409 {"error","revision","settings"} on conflict.
GET /api/channel-links          -> {"v":1,"links":[{"stream_id","other","relation"}]}     (all channels)
GET /api/channel-markers        -> {"v":1,"markers":{id: markers}}                       (channels with a check on)
`settings` keys left out keep their stored value; `contacts`, when given, replaces all contacts. Revision 0: nothing saved yet.

Contacts may be personal data: they are never logged, never put in an error text and never shown on a read-only page.
"""
from __future__ import annotations

import json
import time
from typing import Any
from urllib.parse import unquote

from . import content_check, expected_content, profiles

PREFIX = "/api/channel-settings/"
LINKS_PATH, MARKERS_PATH = "/api/channel-links", "/api/channel-markers"
RELATIONS = ("backup", "downstream")
MAX_LINKS, MAX_ID = 8, 128
# marker check -> (lowest, highest)
MARKER_LIMITS = {"no_marker_h": (1, 168), "no_return_s": (10, 86400), "overrun_s": (1, 3600)}
VERSION = 1
MAX_BYTES = 16 * 1024                       # the whole stored document, UTF-8
ROLES = ("sender", "network", "encoder", "admin")     # the roles of static/ui/alarm-catalog.json
MAX_CONTACT = 200
RESERVED = ("profile", "content", "expected", "links")     # an object or null
OPTIONAL = ("markers",)                     # the same, but left out of the document while null
ANNOTATION = "streaminsight.io/settings"
FIELD_MANAGER = "source-registry-settings"  # must differ from the managers that apply the input itself


class Conflict(Exception):
    def __init__(self, revision: int, settings: dict[str, Any]) -> None:
        super().__init__("the channel settings were changed; load them again")
        self.revision, self.settings = revision, settings


class UnknownChannel(Exception):
    pass


def empty() -> dict[str, Any]:
    return {"v": VERSION, "contacts": dict.fromkeys(ROLES, ""), **dict.fromkeys(RESERVED)}


def clean_links(value: Any) -> dict[str, Any] | None:
    """The `links` document to store (None when it links nothing); ValueError when it is not one."""
    if not isinstance(value, dict) or set(value) - {"v", "items"} or value.get("v", VERSION) != VERSION:
        raise ValueError("links must be {v, items}")
    items = value.get("items")
    if not isinstance(items, list) or len(items) > MAX_LINKS:
        raise ValueError(f"links.items must be a list of at most {MAX_LINKS}")
    out: dict[str, str] = {}
    for item in items:
        if not isinstance(item, dict) or set(item) != {"stream_id", "relation"} or item["relation"] not in RELATIONS:
            raise ValueError(f"a link is {{stream_id, relation: {' or '.join(RELATIONS)}}}")
        other = item["stream_id"]
        if not isinstance(other, str) or not other or len(other) > MAX_ID or not other.isprintable() or other in out:
            raise ValueError("a link names another input, each once")
        out[other] = item["relation"]
    return {"v": VERSION, "items": [{"stream_id": k, "relation": r} for k, r in out.items()]} if out else None


def clean_markers(value: Any) -> dict[str, Any] | None:
    """The `markers` document to store (None when every check is off); ValueError when it is not one."""
    if not isinstance(value, dict) or set(value) - {"v", *MARKER_LIMITS} or value.get("v", VERSION) != VERSION:
        raise ValueError(f"markers must be {{v, {', '.join(MARKER_LIMITS)}}}")
    out: dict[str, Any] = {}
    for key, (low, high) in MARKER_LIMITS.items():
        limit = value.get(key)
        if limit is not None and (type(limit) is not int or not low <= limit <= high):
            raise ValueError(f"markers.{key} must be a whole number from {low} to {high}, or null")
        out[key] = limit
    return {"v": VERSION, **out} if any(v is not None for v in out.values()) else None


def links_of(settings: dict[str, Any]) -> list[dict[str, str]]:
    """The links of a stored document; [] when there are none or they are not readable."""
    try:
        return (clean_links(settings["links"]) or {}).get("items", []) if settings.get("links") else []
    except ValueError:
        return []


def markers_of(settings: dict[str, Any]) -> dict[str, Any] | None:
    try:
        return clean_markers(settings["markers"]) if settings.get("markers") else None
    except ValueError:
        return None


def links_view(documents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    """`documents`: {id: settings} of EVERY existing channel. Links to channels that are gone are left out."""
    return {"v": VERSION, "links": [{"stream_id": sid, "other": link["stream_id"], "relation": link["relation"]}
                                    for sid in sorted(documents) for link in links_of(documents[sid])
                                    if link["stream_id"] != sid and link["stream_id"] in documents]}


def markers_view(documents: dict[str, dict[str, Any]]) -> dict[str, Any]:
    found = {sid: markers_of(documents[sid]) for sid in sorted(documents)}
    return {"v": VERSION, "markers": {sid: doc for sid, doc in found.items() if doc}}


def merge(stored: dict[str, Any], change: Any, channel: str = "") -> dict[str, Any]:
    """The document after `change` (ValueError for anything it may not contain; texts never repeat a value)."""
    if not isinstance(change, dict):
        raise ValueError("settings must be an object")
    if change.get("v", VERSION) != VERSION:
        raise ValueError("unsupported settings version")
    if set(change) - {"v", "contacts", *RESERVED, *OPTIONAL}:
        raise ValueError("unknown setting")
    out = dict(stored)
    if "contacts" in change:
        contacts = change["contacts"]
        if not isinstance(contacts, dict) or set(contacts) - set(ROLES):
            raise ValueError(f"contacts must be an object with any of: {', '.join(ROLES)}")
        clean = dict.fromkeys(ROLES, "")
        for role, value in contacts.items():
            if not isinstance(value, str) or not value.isprintable() or len(value) > MAX_CONTACT:
                raise ValueError(f"a contact is one line of text of at most {MAX_CONTACT} characters")
            clean[role] = value.strip()
        out["contacts"] = clean
    if "markers" in change:
        markers = change["markers"]
        if markers is not None:
            markers = clean_markers(markers)
        out.pop("markers", None)
        if markers:
            out["markers"] = markers
    for key in RESERVED:
        if key in change:
            if change[key] is not None and not isinstance(change[key], dict):
                raise ValueError(f"{key} must be an object or null")
            out[key] = change[key]
            if change[key] is not None:
                if key == "expected":
                    out[key] = expected_content.clean(change[key])
                elif key == "profile":
                    out[key] = profiles.clean(change[key])
                elif key == "content":
                    out[key] = content_check.clean(change[key])
                else:
                    out[key] = clean_links(change[key])
                    if any(link["stream_id"] == channel for link in (out[key] or {}).get("items", [])):
                        raise ValueError("a channel cannot be linked to itself")
    return out


def encode(revision: int, settings: dict[str, Any]) -> str:
    text = json.dumps({**settings, "revision": revision}, separators=(",", ":"), ensure_ascii=False, allow_nan=False)
    if len(text.encode()) > MAX_BYTES:
        raise ValueError("the channel settings are larger than 16 KB")
    return text


def decode(text: str | None) -> tuple[int, dict[str, Any]]:
    """(revision, settings) of a stored document. Missing or unreadable (edited by hand): (0, empty), so it can be saved again."""
    try:
        data = json.loads(text) if text else None
        revision = data.pop("revision")
        if type(revision) is not int or not isinstance(data.get("contacts"), dict):
            raise ValueError
    except (ValueError, KeyError, TypeError, AttributeError):
        return 0, empty()
    settings = {**empty(), **data}             # keys a newer version added are kept
    settings["contacts"] = {**dict.fromkeys(ROLES, ""), **data["contacts"]}
    return revision, settings


class SqliteSettings:
    """The Docker store: one row per channel in the application database."""

    def __init__(self, manager: Any) -> None:
        self.manager, self.store = manager, manager.store

    def _known(self, channel: str) -> None:
        if not any(item.get("id") == channel for item in self.manager.settings.get("streams", [])):
            raise UnknownChannel(channel)

    def _table(self) -> None:
        self.store.db.execute("CREATE TABLE IF NOT EXISTS channel_settings ("
                              "stream_id TEXT PRIMARY KEY, data TEXT NOT NULL, revision INTEGER NOT NULL, updated REAL NOT NULL)")

    def _load(self, channel: str) -> tuple[int, dict[str, Any]]:
        row = self.store.db.execute("SELECT data FROM channel_settings WHERE stream_id=?", (channel,)).fetchone()
        return decode(row[0] if row else None)

    def all(self) -> dict[str, dict[str, Any]]:
        """{id: settings} of every channel."""
        ids = [item.get("id") for item in self.manager.settings.get("streams", [])]
        with self.store.lock, self.store.db:
            self._table()
            return {channel: self._load(channel)[1] for channel in ids}

    def get(self, channel: str) -> tuple[int, dict[str, Any]]:
        self._known(channel)
        with self.store.lock, self.store.db:
            self._table()
            return self._load(channel)

    def put(self, channel: str, revision: int, change: Any) -> tuple[int, dict[str, Any]]:
        self._known(channel)
        with self.store.lock, self.store.db:
            self._table()
            current, settings = self._load(channel)
            if current != revision:
                raise Conflict(current, settings)
            settings = merge(settings, change, channel)
            self.store.db.execute("INSERT OR REPLACE INTO channel_settings(stream_id,data,revision,updated) VALUES(?,?,?,?)",
                                  (channel, encode(current + 1, settings), current + 1, time.time()))
        return current + 1, settings

    def forget_removed(self) -> None:
        """Drop the rows of channels that no longer exist, so a new channel with an old id does not inherit them."""
        ids = [item.get("id") for item in self.manager.settings.get("streams", [])]
        with self.store.lock, self.store.db:
            self._table()
            self.store.db.execute(f"DELETE FROM channel_settings WHERE stream_id NOT IN ({','.join('?' * len(ids))})", ids)


def serve(handler: Any, store: Any, method: str, path: str) -> bool:
    """Answer a channel-settings request through `handler` (an ApiHandler) over `store`; False when `path` is not ours.

    `store` has get(id) and put(id, revision, change), both returning (revision, settings), and all() -> {id: settings}.
    Errors of the store itself (a KubeError) go to the caller."""
    if method == "GET" and path in (LINKS_PATH, MARKERS_PATH):
        handler._json((links_view if path == LINKS_PATH else markers_view)(store.all()))
        return True
    if not path.startswith(PREFIX):
        return False
    channel = unquote(path[len(PREFIX):])
    try:
        if method == "GET":
            revision, settings = store.get(channel)
        elif method == "PUT":
            if int(handler.headers.get("Content-Length", "0")) > 4 * MAX_BYTES:
                handler.close_connection = True
                raise ValueError("request body too large")
            body = handler._request_json()                  # read first: the connection stays usable after a refusal
            if handler.headers.get_content_type() != "application/json":
                raise ValueError("send the settings as application/json")
            if not isinstance(body, dict) or type(body.get("revision")) is not int or "settings" not in body:
                raise ValueError("send revision and settings")
            revision, settings = store.put(channel, body["revision"], body["settings"])
        else:
            handler.close_connection = True
            handler._json({"error": "not found"}, 404)
            return True
        handler._json({"id": channel, "revision": revision, "settings": settings})
    except UnknownChannel:
        handler._json({"error": "unknown input"}, 404)
    except Conflict as exc:
        handler._json({"error": str(exc), "revision": exc.revision, "settings": exc.settings}, 409)
    except ValueError as exc:
        handler._json({"error": str(exc)}, 400)
    return True


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES)."""
    if not path.startswith(PREFIX) and path not in (LINKS_PATH, MARKERS_PATH):
        return False
    return serve(handler, SqliteSettings(handler.manager), method, path)
