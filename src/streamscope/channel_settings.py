"""Settings per channel that 2.1.0 does not know (2.3.0, docs/design/product-implementation-plan.md 4.1).

They live in their own document, never in config.json `streams[]` (2.1.0 cannot start with an unknown key there):

    {"v":1,"contacts":{"sender":"","network":"","encoder":"","admin":""},"profile":null,"content":null,"expected":null,"links":null}

Docker: SQLite table `channel_settings`. Kubernetes: the LiveSource annotation `streaminsight.io/settings`, written by source-registry
with its own server-side-apply field manager so that an edit of the input (which applies only the registry's own fields) keeps it.

`content` switches the black, frozen and silent checks of the channel on (2.4.0): content_check.py.
`expected` is the saved content of the channel (2.4.0): expected_content.py, which also has the one-click routes for it.
`profile` records the profile whose limits were applied (2.6.0): profiles.py. The limits themselves are input settings.

GET /api/channel-settings/{id}  -> {"id", "revision", "settings"}
PUT /api/channel-settings/{id}  {"revision": n, "settings": {...}} -> the same; 409 {"error","revision","settings"} on conflict.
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
VERSION = 1
MAX_BYTES = 16 * 1024                       # the whole stored document, UTF-8
ROLES = ("sender", "network", "encoder", "admin")     # the roles of static/ui/alarm-catalog.json
MAX_CONTACT = 200
RESERVED = ("profile", "content", "expected", "links")     # an object or null (`links`: a later release)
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


def merge(stored: dict[str, Any], change: Any) -> dict[str, Any]:
    """The document after `change` (ValueError for anything it may not contain; texts never repeat a value)."""
    if not isinstance(change, dict):
        raise ValueError("settings must be an object")
    if change.get("v", VERSION) != VERSION:
        raise ValueError("unsupported settings version")
    if set(change) - {"v", "contacts", *RESERVED}:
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
            settings = merge(settings, change)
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

    `store` has get(id) and put(id, revision, change), both returning (revision, settings). Errors of the store itself (a
    KubeError) go to the caller."""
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
    if not path.startswith(PREFIX):
        return False
    return serve(handler, SqliteSettings(handler.manager), method, path)
