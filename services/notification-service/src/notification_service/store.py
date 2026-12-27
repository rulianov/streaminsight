"""PostgreSQL access (psycopg 3, one connection per thread). Everything the dispatcher persists in ONE transaction per tick lives in `TickTxn`:
epoch check, cursors, dedupe keys, the state diff and the new outbox rows (design 5, "Tick transaction")."""
from __future__ import annotations

import contextlib
import json
import threading
import time
from typing import Any, Iterator

import psycopg
from psycopg.types.json import Json, Jsonb
from streamscope import incident_messages

from . import schema as S
from .engine import Delivery, State
from .log import log

# table -> (primary key columns, value columns, jsonb columns, array columns)
TABLE_SPECS: dict[str, tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...], tuple[str, ...]]] = {
    "inputs": (("source_id",), ("down", "bad_since", "good_since", "down_since"), (), ()),
    "names": (("source_id",), ("name",), (), ()),
    "windows": (("rule_id", "key"), ("until", "count", "first", "last", "sample"), ("sample",), ("key",)),
    "active": (("rule_id", "key"), (), (), ("key",)),
    "pending": (("id",), ("channel_id", "item", "queued", "item_key"), ("item",), ()),
    "sent_times": (("channel_id", "ts"), (), (), ()),
    "incident_sent": (("destination", "incident"), ("doc",), ("doc",), ()),
}
LOAD_SQL = {
    "inputs": "SELECT source_id, down, bad_since, good_since, down_since FROM inputs",
    "names": "SELECT source_id, name FROM names",
    "windows": "SELECT rule_id, key, until, count, first, last, sample FROM windows",
    "active": "SELECT rule_id, key FROM active",
    "pending": "SELECT id, channel_id, item, queued, item_key FROM pending ORDER BY id",
    "sent_times": "SELECT channel_id, ts FROM sent_times ORDER BY ts",
    "incident_sent": "SELECT destination, incident, doc FROM incident_sent",
}


class FencedError(Exception):
    """The leader epoch in the database is not ours: another instance took over. The process must stop acting (design 1, leader)."""


class SettingsConflict(ValueError):
    pass


def _col_ident(name: str) -> str:
    return f'"{name}"' if name in ("key", "count", "first", "last", "until", "at") else name


class PgStore:
    """PostgreSQL access through TWO small bounded pools (1.0.3; 1.0.2 kept one connection per thread forever and the API's ThreadingHTTPServer exhausted si-pg):

    * `bg`  : the leader loop, the senders, the heartbeat and migrations. Never shared with request threads, so an API burst cannot starve the dispatcher.
    * `api` : every HTTP request thread (marked with `api_scope()`); a request borrows a connection for one statement or transaction and returns it.

    `pool_max` is the hard cap per pod (api = `pool_api`, bg = the rest); connections are created lazily (min 1 each), recycled after `max_lifetime_s`, closed after
    `max_idle_s`, and a request that cannot get one within `timeout_s` fails with PoolTimeout (an OperationalError: HTTP 503, the dispatcher backs off). application_name
    is `<app_name>-bg` / `<app_name>-api` so pg_stat_activity shows who holds what."""

    def __init__(self, url: str, schema: str = "notify", clock: Any = time.time, pool_max: int = 5, pool_api: int = 2, timeout_s: float = 5.0,
                 app_name: str = "notification-service", max_idle_s: float = 120.0, max_lifetime_s: float = 1800.0) -> None:
        from psycopg_pool import ConnectionPool
        if pool_max < 2 or not 1 <= pool_api < pool_max:
            raise ValueError("pool_max must be >= 2 and 1 <= pool_api < pool_max")
        self.url, self.schema, self.clock, self.timeout_s = url, schema, clock, timeout_s
        self.pool_max, self.pool_api = pool_max, pool_api
        self._local = threading.local()
        self.timeouts = 0

        def configure(conn: psycopg.Connection) -> None:
            conn.execute(f'SET search_path TO "{schema}", public')

        def make(name: str, size: int) -> Any:
            pool = ConnectionPool(url, min_size=1, max_size=size, timeout=timeout_s, max_idle=max_idle_s, max_lifetime=max_lifetime_s, name=f"{app_name}-{name}",
                                  kwargs={"autocommit": True, "connect_timeout": 5, "application_name": f"{app_name}-{name}"}, configure=configure,
                                  check=ConnectionPool.check_connection, open=False)
            pool.open(wait=False)
            return pool
        self.bg = make("bg", pool_max - pool_api)
        self.api = make("api", pool_api)

    # ------------------------------------------------------------------ pools
    @contextlib.contextmanager
    def api_scope(self) -> Iterator[None]:
        """HTTP request threads run inside this: their statements borrow from the api pool (bounded, separate from the leader's)."""
        prev = getattr(self._local, "api", False)
        self._local.api = True
        try:
            yield
        finally:
            self._local.api = prev

    def _pool(self) -> Any:
        return self.api if getattr(self._local, "api", False) else self.bg

    @contextlib.contextmanager
    def conn(self) -> Iterator[psycopg.Connection]:
        from psycopg_pool import PoolTimeout
        try:
            with self._pool().connection(timeout=self.timeout_s) as c:
                yield c
        except PoolTimeout:
            self.timeouts += 1
            raise

    @contextlib.contextmanager
    def tx(self) -> Iterator[psycopg.Connection]:
        with self.conn() as c:
            with c.transaction():
                yield c

    def q(self, sql: str, params: Any = None) -> list[tuple]:
        with self.conn() as c:
            return c.execute(sql, params).fetchall()

    def x(self, sql: str, params: Any = None) -> int:
        with self.conn() as c:
            return c.execute(sql, params).rowcount

    def pool_stats(self) -> dict[str, dict[str, int]]:
        out = {}
        for name, pool in (("bg", self.bg), ("api", self.api)):
            s = pool.get_stats()
            size, avail = int(s.get("pool_size", 0)), int(s.get("pool_available", 0))
            out[name] = {"size": size, "in_use": max(0, size - avail), "max": int(s.get("pool_max", 0)), "waiting": int(s.get("requests_waiting", 0))}
        return out

    def close(self) -> None:
        for pool in (self.bg, self.api):
            with contextlib.suppress(Exception):
                pool.close(timeout=5)

    def ping(self) -> None:
        self.q("SELECT 1")

    # ------------------------------------------------------------------ migrate (additive, idempotent; see schema.py)
    def migrate(self) -> int:
        with self.tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"notification-service-migrate-{self.schema}",))
            c.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')              # inside the lock: CREATE SCHEMA IF NOT EXISTS itself is racy
            for version, sql in S.MIGRATIONS:
                c.execute(sql)
                c.execute("INSERT INTO schema_version (v) VALUES (%s) ON CONFLICT DO NOTHING", (version,))
            sql, params = S.default_settings_sql()
            c.execute(sql, params)
        return int(self.q("SELECT max(v) FROM schema_version")[0][0])

    def drop_schema(self) -> None:
        """Tests and the scratch pipeline only."""
        if self.schema in ("public", "notify"):
            raise ValueError(f"refusing to drop {self.schema}")
        self.x(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    # ------------------------------------------------------------------ settings
    def get_settings(self) -> dict[str, Any]:
        cfg, revision, secret_rv, fp, updated, by = self.q(
            "SELECT cfg, revision, secret_rv, secret_fp, extract(epoch FROM updated_at), updated_by FROM settings WHERE id = 1")[0]
        return {"cfg": cfg, "revision": revision, "secret_rv": secret_rv, "secret_fp": fp, "updated_at": updated, "updated_by": by}

    def settings_stamp(self) -> tuple[str, str | None]:
        r = self.q("SELECT revision, secret_rv FROM settings WHERE id = 1")[0]
        return r[0], r[1]

    def save_settings(self, cfg: dict[str, Any], revision: str, expected: str | None, secret_rv: str | None, fingerprints: dict[str, str],
                      by: str = "") -> None:
        """Compare-and-swap on `revision` (None = no check, as the monolith's `revision=None`)."""
        sql = ("UPDATE settings SET cfg = %s, revision = %s, secret_rv = %s, secret_fp = %s, updated_at = now(), updated_by = %s WHERE id = 1"
               + ("" if expected is None else " AND revision = %s"))
        params: list[Any] = [Json(cfg), revision, secret_rv, Jsonb(fingerprints), by]
        if expected is not None:
            params.append(expected)
        if self.x(sql, params) != 1:
            raise SettingsConflict("notification settings were changed elsewhere; reload the page")

    # ------------------------------------------------------------------ runtime settings (timezone)
    def get_runtime(self, key: str, default: str) -> str:
        r = self.q("SELECT value FROM runtime_settings WHERE key = %s", (key,))
        return r[0][0] if r else default

    def set_runtime(self, key: str, value: str, by: str = "") -> None:
        self.x("INSERT INTO runtime_settings (key, value, updated_by) VALUES (%s, %s, %s) ON CONFLICT (key) DO UPDATE SET value = EXCLUDED.value, updated_at = now(), "
               "updated_by = EXCLUDED.updated_by", (key, value, by))

    # ------------------------------------------------------------------ mutes (2.3.0; streamscope.mutes: the store of /api/mutes)
    # ------------------------------------------------------------------ incident messages (2.7.0): their own document
    def get_incident_settings(self) -> dict[str, Any]:
        rows = self.q("SELECT doc FROM incident_settings WHERE id = 1")
        return rows[0][0] if rows else dict(incident_messages.EMPTY)

    def save_incident_settings(self, doc: dict[str, Any]) -> None:
        self.x("INSERT INTO incident_settings (id, doc) VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET doc = EXCLUDED.doc", (Jsonb(doc),))

    def list_mutes(self, now: float) -> list[dict[str, Any]]:
        rows = self.q('SELECT id, source_id, start, "end", reason FROM mutes WHERE "end" > %s ORDER BY start, source_id', (now,))
        return [{"id": i, "stream_id": sid, "start": start, "end": end, "reason": reason} for i, sid, start, end, reason in rows]

    def add_mute(self, mute: dict[str, Any], now: float) -> None:
        with self.tx() as c:                                       # one per channel; ended ones leave here
            c.execute('DELETE FROM mutes WHERE "end" <= %s', (now,))
            c.execute('INSERT INTO mutes (source_id, id, start, "end", reason) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (source_id) DO UPDATE SET '
                      'id = EXCLUDED.id, start = EXCLUDED.start, "end" = EXCLUDED."end", reason = EXCLUDED.reason',
                      (mute["stream_id"], mute["id"], mute["start"], mute["end"], mute["reason"]))

    def delete_mute(self, mute_id: str, now: float) -> bool:
        return self.x('DELETE FROM mutes WHERE id = %s AND "end" > %s', (mute_id, now)) > 0

    # ------------------------------------------------------------------ leader
    def become_leader(self, holder: str) -> int:
        """Take over: bump the epoch (the row lock also waits for a tick transaction of the old leader). Every later tick checks it."""
        return int(self.q("UPDATE leader SET epoch = epoch + 1, holder = %s, since = now() WHERE id = 1 RETURNING epoch", (holder,))[0][0])

    def leader_info(self) -> dict[str, Any]:
        epoch, holder, since = self.q("SELECT epoch, holder, extract(epoch FROM since) FROM leader WHERE id = 1")[0]
        return {"epoch": int(epoch), "holder": holder, "since": since}

    def current_epoch(self) -> int:
        return int(self.q("SELECT epoch FROM leader WHERE id = 1")[0][0])

    def indoubt(self, epoch: int, policy: str, now: float) -> int:
        """After a take-over: rows left in `sending` by an older epoch were in flight at the kill (design 5)."""
        if policy == "resend":
            return self.x("UPDATE deliveries SET state = 'queued', next_at = 0 WHERE state = 'sending' AND epoch < %s", (epoch,))
        with self.tx() as c:
            rows = c.execute("UPDATE deliveries SET state = 'dead', finished_at = %s, last_error = 'in doubt after leader change' "
                             "WHERE state = 'sending' AND epoch < %s RETURNING channel_id", (now, epoch)).fetchall()
            for (cid,) in rows:
                self._stat(c, cid, ok=False, error="in doubt after leader change", now=now)
        return len(rows)

    # ------------------------------------------------------------------ state
    def load_state(self) -> State:
        rows = {name: [tuple(r) for r in self.q(sql)] for name, sql in LOAD_SQL.items()}
        last = self.q("SELECT last_beat FROM heartbeat WHERE id = 1")[0][0]
        state = State.from_tables(rows)
        state.last_heartbeat = float(last or 0.0)
        return state

    def cursors(self) -> dict[str, int]:
        return {c: int(s) for c, s in self.q("SELECT consumer, last_seq FROM ingest_state")}

    def set_cursor(self, consumer: str, seq: int) -> None:
        self.x("UPDATE ingest_state SET last_seq = %s, updated = now() WHERE consumer = %s", (seq, consumer))

    def tick(self, epoch: int) -> "TickTxn":
        return TickTxn(self, epoch)

    # ------------------------------------------------------------------ outbox (senders)
    def queued_channels(self) -> list[str]:
        return [r[0] for r in self.q("SELECT DISTINCT channel_id FROM deliveries WHERE state = 'queued'")]

    def claim(self, channel_id: str, epoch: int, now: float) -> tuple[dict[str, Any] | None, float]:
        """Oldest queued delivery of the channel. Returns (row | None, seconds to wait). Serial per channel, as the monolith's per-channel thread:
        a delivery that waits for its retry blocks the ones behind it."""
        with self.tx() as c:
            r = c.execute("SELECT id, body, title, subject, count, cfg_snapshot, attempts, next_at, created_at, kind FROM deliveries "
                          "WHERE channel_id = %s AND state = 'queued' ORDER BY id LIMIT 1 FOR UPDATE SKIP LOCKED", (channel_id,)).fetchone()
            if r is None:
                return None, 1.0
            if r[7] > now:
                return None, r[7] - now
            n = c.execute("UPDATE deliveries SET state = 'sending', epoch = %s, attempts = attempts + 1 WHERE id = %s AND state = 'queued' "
                          "AND (SELECT epoch FROM leader WHERE id = 1) = %s", (epoch, r[0], epoch)).rowcount
            if n != 1:
                raise FencedError("epoch changed while claiming")
        return {"id": r[0], "body": r[1], "title": r[2], "subject": r[3], "count": r[4], "snapshot": r[5], "attempts": r[6] + 1,
                "created_at": r[8], "kind": r[9], "channel_id": channel_id}, 0.0

    def _stat(self, c: psycopg.Connection, cid: str, ok: bool, error: str, now: float) -> None:
        if ok:
            c.execute("INSERT INTO channel_stats (channel_id, sent, last_ok, last_error) VALUES (%s, 1, %s, '') ON CONFLICT (channel_id) DO UPDATE "
                      "SET sent = channel_stats.sent + 1, last_ok = EXCLUDED.last_ok, last_error = '', consecutive_failures = 0", (cid, now))
        else:
            c.execute("INSERT INTO channel_stats (channel_id, failed, last_error, last_error_at, consecutive_failures) VALUES (%s, 1, %s, %s, 1) ON CONFLICT (channel_id) "
                      "DO UPDATE SET failed = channel_stats.failed + 1, last_error = EXCLUDED.last_error, last_error_at = EXCLUDED.last_error_at, "
                      "consecutive_failures = channel_stats.consecutive_failures + 1",
                      (cid, error, now))

    def mark_sent(self, row: dict[str, Any], epoch: int, now: float, note: str | None = None) -> bool:
        """`note`: an email `partial:` text (some recipients refused); shown in the delivery log as the entry's error, the outcome stays `sent`."""
        with self.tx() as c:
            n = c.execute("UPDATE deliveries SET state = 'sent', finished_at = %s, last_error = %s WHERE id = %s AND state = 'sending' AND epoch = %s",
                          (now, note, row["id"], epoch)).rowcount
            if n:
                self._stat(c, row["channel_id"], True, "", now)
        return bool(n)

    def mark_retry(self, row: dict[str, Any], epoch: int, next_at: float, error: str) -> bool:
        return self.x("UPDATE deliveries SET state = 'queued', next_at = %s, last_error = %s WHERE id = %s AND state = 'sending' AND epoch = %s",
                      (next_at, error, row["id"], epoch)) == 1

    def mark_failed(self, row: dict[str, Any], epoch: int, now: float, error: str, state: str) -> bool:
        with self.tx() as c:
            n = c.execute("UPDATE deliveries SET state = %s, finished_at = %s, last_error = %s WHERE id = %s AND state = 'sending' AND epoch = %s",
                          (state, now, error, row["id"], epoch)).rowcount
            if n:
                self._stat(c, row["channel_id"], False, error, now)
        return bool(n)

    def insert_direct(self, d: Delivery, kind: str, state: str, now: float, error: str | None, attempts: int = 1) -> int:
        """A test message: sent synchronously by the API replica, logged as a finished delivery (never claimed by the leader)."""
        with self.tx() as c:
            did = c.execute(
                "INSERT INTO deliveries (kind, channel_id, channel_name, idem_key, body, title, subject, count, item_keys, cfg_snapshot, state, attempts, "
                "created_at, finished_at, last_error) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
                (kind, d.channel_id, d.channel_name, d.idem_key, d.body, d.title, d.subject, d.count, d.item_keys, Jsonb(d.snapshot), state, attempts,
                 d.created_at, now, error)).fetchone()[0]
            self._stat(c, d.channel_id, state == "sent", error or "", now)
        return int(did)

    def last_sent(self, channel_id: str) -> float | None:
        """Cycle 22: when this destination last sent anything (alarm, test or report mail): the minimum interval of a report mail."""
        r = self.q("SELECT max(finished_at) FROM deliveries WHERE channel_id = %s AND state = 'sent'", (channel_id,))
        return float(r[0][0]) if r and r[0][0] is not None else None

    def retry_delivery(self, did: int) -> bool:
        """dead|failed -> queued (the leader sends it again; attempts start over)."""
        return self.x("UPDATE deliveries SET state = 'queued', attempts = 0, next_at = 0, finished_at = NULL, last_error = NULL "
                      "WHERE id = %s AND state IN ('dead', 'failed')", (did,)) == 1

    def retry_all(self, channel: str | None = None) -> int:
        """Every dead or failed delivery (of one channel) back to queued; the leader sends them with fresh attempts."""
        sql = "UPDATE deliveries SET state = 'queued', attempts = 0, next_at = 0, finished_at = NULL, last_error = NULL WHERE state IN ('dead', 'failed')"
        return self.x(sql + (" AND channel_id = %s" if channel else ""), (channel,) if channel else None)

    def dead_letter(self, channel: str | None, after: int | None, limit: int) -> list[dict[str, Any]]:
        where, params = ["state IN ('dead', 'failed')"], []
        if channel:
            where.append("channel_id = %s")
            params.append(channel)
        if after is not None:
            where.append("id < %s")
            params.append(after)
        rows = self.q("SELECT id, channel_id, channel_name, state, attempts, last_error, created_at, finished_at, item_keys, title, subject, count FROM deliveries "
                      f"WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT %s", (*params, limit))
        return [{"id": r[0], "channel_id": r[1], "channel": r[2], "state": r[3], "attempts": r[4], "error": r[5], "created_at": r[6], "failed_at": r[7],
                 "item_keys": r[8], "title": r[9], "subject": r[10], "count": r[11]} for r in rows]

    # ------------------------------------------------------------------ heartbeat
    def last_beat(self, ok: bool, now: float, error: str | None) -> None:
        self.x("UPDATE heartbeat SET ok = %s, at = %s, error = %s WHERE id = 1", (ok, now, error))

    # ------------------------------------------------------------------ reads for the API
    def log_entries(self, limit: int = 200) -> list[dict[str, Any]]:
        rows = self.q("SELECT finished_at, channel_id, channel_name, state, title, subject, count, last_error, attempts FROM deliveries "
                      "WHERE state IN ('sent', 'failed', 'dead') ORDER BY finished_at DESC, id DESC LIMIT %s", (limit,))
        return [{"ts": ts, "channel_id": cid, "channel": name, "status": "sent" if state == "sent" else "failed",
                 "title": f"{subject} — {title}" if subject else title, "count": count, "error": err or "", "attempts": attempts}
                for ts, cid, name, state, title, subject, count, err, attempts in rows]

    def stats(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for cid, sent, failed, last_ok, last_error, last_error_at in self.q(
                "SELECT channel_id, sent, failed, last_ok, last_error, last_error_at FROM channel_stats"):
            entry: dict[str, Any] = {"sent": int(sent), "failed": int(failed)}
            if last_ok is not None:
                entry["last_ok"] = last_ok
            if last_error is not None:
                entry["last_error"] = last_error
            if last_error_at is not None:
                entry["last_error_at"] = last_error_at
            out[cid] = entry
        return out

    def heartbeat(self) -> dict[str, Any]:
        ok, at, error = self.q("SELECT ok, at, error FROM heartbeat WHERE id = 1")[0]
        if ok is None:
            return {}
        return {"ok": ok, "at": at} if ok else {"ok": False, "at": at, "error": error}

    def inputs_down(self) -> list[str]:
        return sorted(r[0] for r in self.q("SELECT source_id FROM inputs WHERE down"))

    def input_rows(self) -> list[dict[str, Any]]:
        return [{"source_id": sid, "name": name, "down": down, "bad_since": bad, "good_since": good, "down_since": since}
                for sid, name, down, bad, good, since in self.q(
                    "SELECT i.source_id, n.name, i.down, i.bad_since, i.good_since, i.down_since FROM inputs i "
                    "LEFT JOIN names n USING (source_id) ORDER BY i.source_id")]

    def counter(self, key: str) -> int:
        r = self.q("SELECT value FROM meta WHERE key = %s", (key,))
        return int(r[0][0]) if r else 0

    def outbox_counts(self) -> dict[str, int]:
        out = {"queued": 0, "sending": 0, "dead": 0}
        for state, n in self.q("SELECT state, count(*) FROM deliveries WHERE state IN ('queued', 'sending', 'dead') GROUP BY state"):
            out[state] = int(n)
        return out

    def deliveries(self, state: str | None, channel: str | None, after: int | None, limit: int) -> list[dict[str, Any]]:
        where, params = ["TRUE"], []
        if state:
            where.append("state = %s")
            params.append(state)
        if channel:
            where.append("channel_id = %s")
            params.append(channel)
        if after is not None:
            where.append("id < %s")
            params.append(after)
        rows = self.q("SELECT id, kind, channel_id, channel_name, state, attempts, title, subject, count, item_keys, created_at, finished_at, last_error "
                      f"FROM deliveries WHERE {' AND '.join(where)} ORDER BY id DESC LIMIT %s", (*params, limit))
        return [{"id": r[0], "kind": r[1], "channel_id": r[2], "channel": r[3], "state": r[4], "attempts": r[5], "title": r[6], "subject": r[7],
                 "count": r[8], "item_keys": r[9], "created_at": r[10], "finished_at": r[11], "error": r[12]} for r in rows]

    def put_status(self, doc: dict[str, Any], now: float) -> None:
        self.x("INSERT INTO runtime_status (id, doc, updated) VALUES (1, %s, %s) ON CONFLICT (id) DO UPDATE SET doc = EXCLUDED.doc, updated = EXCLUDED.updated",
               (Jsonb(doc), now))

    def get_status(self) -> tuple[dict[str, Any], float] | None:
        r = self.q("SELECT doc, updated FROM runtime_status WHERE id = 1")
        return (r[0][0], r[0][1]) if r else None

    # ------------------------------------------------------------------ housekeeping
    def prune(self, now: float, delivery_days: float = 7.0, seen_hours: float = 24.0) -> dict[str, int]:
        out = {"deliveries": self.x("DELETE FROM deliveries WHERE finished_at IS NOT NULL AND finished_at < %s AND state IN ('sent', 'failed', 'dead')",
                                    (now - delivery_days * 86400,)),
               "seen": self.x("DELETE FROM seen WHERE at < now() - make_interval(secs => %s)", (seen_hours * 3600,)),
               "dead_letter": self.x("DELETE FROM dead_letter WHERE parked_at < now() - make_interval(days => %s)", (int(delivery_days),))}
        return out


class TickTxn:
    """`with store.tick(epoch) as t:` One transaction. The first statement is the epoch check (FOR SHARE: a concurrent take-over waits for us, and a
    late commit of a paused old leader sees the new epoch and aborts)."""

    def __init__(self, store: PgStore, epoch: int) -> None:
        self.store, self.epoch = store, epoch
        self._cm: Any = None
        self.c: psycopg.Connection | None = None

    def __enter__(self) -> "TickTxn":
        self._cm = self.store.tx()
        self.c = self._cm.__enter__()
        current = self.c.execute("SELECT epoch FROM leader WHERE id = 1 FOR SHARE").fetchone()[0]
        if int(current) != self.epoch:
            self._cm.__exit__(FencedError, FencedError("epoch"), None)
            raise FencedError(f"epoch {self.epoch} is not the current epoch {current}")
        return self

    def __exit__(self, *exc: Any) -> Any:
        return self._cm.__exit__(*exc)

    def seen_among(self, keys: list[str]) -> set[str]:
        if not keys:
            return set()
        return {r[0] for r in self.c.execute("SELECT key FROM seen WHERE key = ANY(%s)", (keys,)).fetchall()}

    def add_seen(self, keys: list[str]) -> None:
        if keys:
            self.c.cursor().executemany("INSERT INTO seen (key) VALUES (%s) ON CONFLICT DO NOTHING", [(k,) for k in keys])

    def set_cursor(self, consumer: str, seq: int) -> None:
        self.c.execute("UPDATE ingest_state SET last_seq = GREATEST(last_seq, %s), updated = now() WHERE consumer = %s", (seq, consumer))

    def bump(self, key: str, n: int) -> None:
        if n:
            self.c.execute("INSERT INTO meta (key, value) VALUES (%s, %s) ON CONFLICT (key) DO UPDATE SET value = meta.value + EXCLUDED.value", (key, n))

    def dead_letter(self, consumer: str, seq: int, subject: str, error: str, payload: bytes) -> None:
        self.c.execute("INSERT INTO dead_letter (consumer, seq, subject, error, payload) VALUES (%s,%s,%s,%s,%s)",
                       (consumer, seq, subject, error[:500], payload[:65536].decode(errors="replace")))

    def heartbeat_mark(self, now: float) -> None:
        self.c.execute("UPDATE heartbeat SET last_beat = %s WHERE id = 1", (now,))

    def write_state(self, before: dict[str, dict[tuple, tuple]], after: dict[str, dict[tuple, tuple]]) -> None:
        """Write the difference between two `State.tables()` images (deletes first, so a reused primary key never collides)."""
        c = self.c
        for table, (pk, vals, jsonb, arrays) in TABLE_SPECS.items():
            old, new = before.get(table, {}), after.get(table, {})
            gone = [k for k in old if k not in new]
            changed = [(k, v) for k, v in new.items() if old.get(k) != v]
            if not gone and not changed:
                continue
            cols = pk + vals
            where = " AND ".join(f"{_col_ident(p)} = %s" for p in pk)
            cur = c.cursor()
            if gone:
                cur.executemany(f"DELETE FROM {table} WHERE {where}", [self._params(table, pk, k) for k in gone])
            if changed:
                names = ", ".join(_col_ident(x) for x in cols)
                marks = ", ".join("%s" for _ in cols)
                conflict = ", ".join(_col_ident(p) for p in pk)
                if vals:
                    sets = ", ".join(f"{_col_ident(v)} = EXCLUDED.{_col_ident(v)}" for v in vals)
                    sql = f"INSERT INTO {table} ({names}) VALUES ({marks}) ON CONFLICT ({conflict}) DO UPDATE SET {sets}"
                else:
                    sql = f"INSERT INTO {table} ({names}) VALUES ({marks}) ON CONFLICT DO NOTHING"
                cur.executemany(sql, [self._params(table, pk, k, v) for k, v in changed])

    @staticmethod
    def _params(table: str, pk: tuple[str, ...], key: tuple, value: tuple = ()) -> list[Any]:
        _, vals, jsonb, arrays = TABLE_SPECS[table]
        out = []
        for name, v in list(zip(pk, key)) + list(zip(vals, value)):
            if name in jsonb:
                v = Jsonb(v)
            elif name in arrays:
                v = list(v)
            out.append(v)
        return out

    def insert_deliveries(self, items: list[Delivery]) -> list[int]:
        ids = []
        for d in items:
            r = self.c.execute(
                "INSERT INTO deliveries (kind, channel_id, channel_name, idem_key, body, title, subject, count, item_keys, cfg_snapshot, state, created_at) "
                "VALUES ('notify', %s,%s,%s,%s,%s,%s,%s,%s,%s,'queued',%s) ON CONFLICT (idem_key) DO NOTHING RETURNING id",
                (d.channel_id, d.channel_name, d.idem_key, d.body, d.title, d.subject, d.count, d.item_keys, Jsonb(d.snapshot), d.created_at)).fetchone()
            if r:
                ids.append(int(r[0]))
        return ids
