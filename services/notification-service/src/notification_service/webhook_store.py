"""The PostgreSQL store of streamscope.webhooks (2.6.0): tables `webhooks*` (schema 5). The URL and the signing secret are keys
`<webhook id>.target` and `<webhook id>.hmac` of the webhook Secret (suffixes the destination settings never remove); PostgreSQL holds only
the address hint. The leader passes its epoch, so a fenced old leader cannot queue messages."""
from __future__ import annotations

import secrets as random
import threading
from typing import Any, Callable

from psycopg.types.json import Jsonb

from streamscope import webhooks

from .secrets import WebhookSecrets
from .store import FencedError, PgStore

FIELDS = ("name", "enabled", "inputs", "degraded", "delay_s")


def silence(store: PgStore, planned: Callable[[str, float], dict[str, Any] | None] | None) -> Callable[[str, float], bool]:
    """Muted or inside a maintenance window, as Engine.silent. The mutes are read once per look, not once per channel."""
    cache: list[Any] = [None, {}]                            # time of the look, {source id: end}

    def silent(stream_id: str, now: float) -> bool:
        if cache[0] != now:
            cache[:] = [now, {m["stream_id"]: m["end"] for m in store.list_mutes(now)}]
        return cache[1].get(stream_id, 0.0) > now or (planned is not None and planned(stream_id, now) is not None)
    return silent


class PgWebhooks:
    def __init__(self, store: PgStore, secrets: WebhookSecrets, clock: Callable[[], float], epoch: int | None = None) -> None:
        self.store, self.secrets, self.clock, self.epoch = store, secrets, clock, epoch
        self._lock = threading.Lock()
        self._stamps: tuple[str, ...] | None = None          # the rows' stamps the cached Secret belongs to
        self._data: dict[str, str] = {}

    def _secret(self, stamps: tuple[str, ...]) -> dict[str, str]:
        with self._lock:
            if stamps != self._stamps:
                self._data, _rv = self.secrets.read()
                self._stamps = stamps
            return self._data

    def list_hooks(self) -> list[dict[str, Any]]:
        rows = self.store.q("SELECT id, doc, stamp FROM webhooks ORDER BY created, id")
        if not rows:
            return []
        data = self._secret(tuple(r[2] for r in rows))
        return [{**doc, "id": hid, "url": data.get(f"{hid}.target", ""), "secret": data.get(f"{hid}.hmac", "")} for hid, doc, _ in rows]

    def save_hook(self, hook: dict[str, Any]) -> None:
        hid = hook["id"]
        self.secrets.update({f"{hid}.target": hook["url"], f"{hid}.hmac": hook["secret"]})      # Secret first, as the destinations
        doc = {**{k: hook[k] for k in FIELDS}, "address": webhooks.address_hint(hook["url"])}
        with self.store.tx() as c:
            c.execute("LOCK TABLE webhooks IN SHARE ROW EXCLUSIVE MODE")
            count, known = c.execute("SELECT count(*), coalesce(bool_or(id = %s), false) FROM webhooks", (hid,)).fetchone()
            if not known and count >= webhooks.MAX_HOOKS:
                raise ValueError(f"at most {webhooks.MAX_HOOKS} webhooks")
            c.execute("INSERT INTO webhooks (id, doc, stamp, created) VALUES (%s, %s, %s, %s) ON CONFLICT (id) DO UPDATE SET doc = EXCLUDED.doc, "
                      "stamp = EXCLUDED.stamp", (hid, Jsonb(doc), random.token_hex(8), self.clock()))
            if not hook["enabled"]:
                c.execute("DELETE FROM webhook_events WHERE hook_id = %s", (hid,))
                c.execute("DELETE FROM webhook_trackers WHERE hook_id = %s", (hid,))

    def delete_hook(self, hook_id: str) -> bool:
        with self.store.tx() as c:
            found = c.execute("DELETE FROM webhooks WHERE id = %s", (hook_id,)).rowcount > 0
            for table in ("webhook_events", "webhook_trackers", "webhook_status"):
                c.execute(f"DELETE FROM {table} WHERE hook_id = %s", (hook_id,))
        if found:
            self.secrets.update({f"{hook_id}.target": None, f"{hook_id}.hmac": None})
        return found

    def load_trackers(self) -> dict[str, dict[str, dict[str, Any]]]:
        out: dict[str, dict[str, dict[str, Any]]] = {}
        for hid, sid, doc in self.store.q("SELECT hook_id, source_id, doc FROM webhook_trackers"):
            out.setdefault(hid, {})[sid] = doc
        return out

    def commit(self, trackers: dict[str, Any], events: list[dict[str, Any]]) -> None:
        """What was reported and the new messages in one transaction."""
        with self.store.tx() as c:
            if self.epoch is not None:
                row = c.execute("SELECT epoch FROM leader WHERE id = 1 FOR SHARE").fetchone()
                if not row or row[0] != self.epoch:
                    raise FencedError("another instance is the leader")
            live = {r[0] for r in c.execute("SELECT id FROM webhooks WHERE (doc->>'enabled')::boolean FOR SHARE").fetchall()}
            c.execute("DELETE FROM webhook_trackers")
            for hid, channels in trackers.items():
                for sid, doc in channels.items():
                    if hid in live:
                        c.execute("INSERT INTO webhook_trackers (hook_id, source_id, doc) VALUES (%s, %s, %s)", (hid, sid, Jsonb(doc)))
            for e in events:
                if e["hook_id"] in live:
                    c.execute("INSERT INTO webhook_events (hook_id, id, body, created) VALUES (%s, %s, %s, %s)",
                              (e["hook_id"], e["id"], e["body"], e["created"]))
            for hid in {e["hook_id"] for e in events} & live:
                over = c.execute("DELETE FROM webhook_events WHERE hook_id = %s AND seq <= (SELECT seq FROM webhook_events WHERE hook_id = %s "
                                 "ORDER BY seq DESC OFFSET %s LIMIT 1)", (hid, hid, webhooks.MAX_QUEUE)).rowcount
                if over:
                    self._count(c, hid, "dropped", over)

    @staticmethod
    def _count(c: Any, hook_id: str, column: str, n: int) -> None:
        c.execute(f"INSERT INTO webhook_status (hook_id, {column}) VALUES (%s, %s) ON CONFLICT (hook_id) DO UPDATE SET "
                  f"{column} = webhook_status.{column} + EXCLUDED.{column}", (hook_id, n))

    def head(self, hook_id: str) -> dict[str, Any] | None:
        rows = self.store.q("SELECT id, body, created, attempts, next_at FROM webhook_events WHERE hook_id = %s ORDER BY seq LIMIT 1", (hook_id,))
        return dict(zip(("id", "body", "created", "attempts", "next_at"), rows[0])) if rows else None

    def done(self, hook_id: str, event_id: str, now: float) -> None:
        with self.store.tx() as c:
            if c.execute("DELETE FROM webhook_events WHERE hook_id = %s AND id = %s", (hook_id, event_id)).rowcount:
                self._count(c, hook_id, "delivered", 1)
                c.execute("UPDATE webhook_status SET last_ok = %s, last_error = '' WHERE hook_id = %s", (now, hook_id))

    def retry(self, hook_id: str, event_id: str, next_at: float, error: str, now: float) -> None:
        with self.store.tx() as c:
            if c.execute("UPDATE webhook_events SET attempts = attempts + 1, next_at = %s WHERE hook_id = %s AND id = %s",
                         (next_at, hook_id, event_id)).rowcount:
                self._error(c, hook_id, error, now)

    def drop(self, hook_id: str, event_id: str, error: str, now: float) -> None:
        with self.store.tx() as c:
            if c.execute("DELETE FROM webhook_events WHERE hook_id = %s AND id = %s", (hook_id, event_id)).rowcount:
                self._count(c, hook_id, "dropped", 1)
                self._error(c, hook_id, error, now)

    @staticmethod
    def _error(c: Any, hook_id: str, error: str, now: float) -> None:
        c.execute("INSERT INTO webhook_status (hook_id, last_error, last_error_at) VALUES (%s, %s, %s) ON CONFLICT (hook_id) DO UPDATE SET "
                  "last_error = EXCLUDED.last_error, last_error_at = EXCLUDED.last_error_at", (hook_id, error, now))

    def status(self, hook_id: str) -> dict[str, Any]:
        rows = self.store.q("SELECT delivered, dropped, last_ok, last_error, last_error_at FROM webhook_status WHERE hook_id = %s", (hook_id,))
        queued = self.store.q("SELECT count(*) FROM webhook_events WHERE hook_id = %s", (hook_id,))[0][0]
        found = dict(zip(("delivered", "dropped", "last_ok", "last_error", "last_error_at"), rows[0])) if rows else {}
        return {**webhooks.NO_STATUS, **found, "queued": int(queued)}
