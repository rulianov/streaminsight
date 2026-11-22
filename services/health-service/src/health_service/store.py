"""PostgreSQL access (psycopg 3) through TWO small bounded pools (design 4.1; the cycle 10 1.0.3 code, adapted):

* `bg`  : the Lease/leader loop, the tick transaction, the outbox publisher, retention, migrations. Never shared with request threads.
* `api` : every HTTP request thread (marked with `api_scope()`), one borrowed connection per statement or transaction.

`pool_max` is the hard cap per pod (api = `pool_api`, bg = the rest, at most 5 in total); connections are created lazily, recycled after
`max_lifetime_s`, closed after `max_idle_s`; a request that cannot get one within `timeout_s` fails with PoolTimeout (HTTP 503 `database unavailable`).
`application_name` is `<app_name>-bg|api` so pg_stat_activity shows who holds what."""
from __future__ import annotations

import contextlib
import threading
import time
import uuid
from typing import Any, Iterator

import psycopg
from psycopg.rows import dict_row
from psycopg.types.json import Jsonb

from . import schema as S


class FencedError(Exception):
    """The leader epoch in the database is not ours: another instance took over. The process must stop acting."""


class Busy(Exception):
    """A clean-database run is already in progress (advisory lock held)."""


def envelope_uuid(event_id: int) -> str:
    return str(uuid.uuid5(uuid.NAMESPACE_URL, msg_id(event_id)))


def msg_id(event_id: int) -> str:
    return f"health-service/events/{event_id}"


class PgStore:
    def __init__(self, url: str, schema: str = "public", pool_max: int = 5, pool_api: int = 2, timeout_s: float = 5.0, app_name: str = "health-service",
                 max_idle_s: float = 120.0, max_lifetime_s: float = 1800.0, clock: Any = time.time, tcp_user_timeout_ms: int = 6000) -> None:
        from psycopg_pool import ConnectionPool
        if pool_max < 2 or pool_max > 5 or not 1 <= pool_api < pool_max:
            raise ValueError("pool_max must be 2..5 and 1 <= pool_api < pool_max")
        self.url, self.schema, self.timeout_s, self.clock = url, schema, timeout_s, clock
        self.pool_max, self.pool_api = pool_max, pool_api
        self._local = threading.local()
        self.timeouts = 0
        # D-8: a SILENT network loss (packets dropped, no RST) leaves a pooled connection blocked inside libpq: the pool timeout only covers the checkout, so a request or the
        # tick would hang for the kernel's retransmission limit (about 15 minutes) instead of failing into the 503 / `X-SI-Partial: health-db` path. The kernel gives up
        # on unacknowledged data after `tcp_user_timeout` (Linux; ignored elsewhere) and keepalives find an idle dead connection; the pool then reconnects.
        self.net_kwargs = {"connect_timeout": 5, "keepalives": 1, "keepalives_idle": 10, "keepalives_interval": 3, "keepalives_count": 3,
                           "tcp_user_timeout": int(tcp_user_timeout_ms)}

        def configure(conn: psycopg.Connection) -> None:
            conn.execute(f'SET search_path TO "{schema}", public')

        def make(name: str, size: int) -> Any:
            pool = ConnectionPool(url, min_size=1, max_size=size, timeout=timeout_s, max_idle=max_idle_s, max_lifetime=max_lifetime_s, name=f"{app_name}-{name}",
                                  kwargs={"autocommit": True, **self.net_kwargs, "application_name": f"{app_name}-{name}"}, configure=configure,
                                  check=ConnectionPool.check_connection, open=False)
            pool.open(wait=False)
            return pool
        self.bg = make("bg", pool_max - pool_api)
        self.api = make("api", pool_api)

    # ------------------------------------------------------------------ pools
    @contextlib.contextmanager
    def api_scope(self) -> Iterator[None]:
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

    def qd(self, sql: str, params: Any = None) -> list[dict[str, Any]]:
        with self.conn() as c:
            cur = c.cursor(row_factory=dict_row)
            cur.execute(sql, params)
            return cur.fetchall()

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

    # ------------------------------------------------------------------ migrate (additive, idempotent)
    def migrate(self, initial_subject: str = "shadow") -> int:
        with self.tx() as c:
            c.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (f"health-service-migrate-{self.schema}",))
            if self.schema != "public":
                c.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            for step, sql in S.MIGRATIONS:
                c.execute(sql)
                c.execute("INSERT INTO schema_version (step) VALUES (%s) ON CONFLICT DO NOTHING", (step,))
            c.execute("INSERT INTO leader (id, epoch) VALUES (1, 0) ON CONFLICT DO NOTHING")
            c.execute("INSERT INTO runtime_settings (key, value, updated_at, updated_by) VALUES ('event_subject', %s, %s, 'migrate') ON CONFLICT DO NOTHING",
                      (Jsonb(initial_subject), self.clock()))
        return int(self.q("SELECT max(step) FROM schema_version")[0][0])

    def drop_schema(self) -> None:
        """Tests and the scratch pipeline only."""
        if self.schema in ("public", "health"):
            raise ValueError(f"refusing to drop {self.schema}")
        self.x(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')

    # ------------------------------------------------------------------ runtime settings
    def get_setting(self, key: str, default: Any = None) -> Any:
        r = self.q("SELECT value FROM runtime_settings WHERE key = %s", (key,))
        return r[0][0] if r else default

    def set_setting(self, key: str, value: Any, by: str = "") -> None:
        self.x("INSERT INTO runtime_settings (key, value, updated_at, updated_by) VALUES (%s, %s, %s, %s) ON CONFLICT (key) DO UPDATE SET "
               "value = EXCLUDED.value, updated_at = EXCLUDED.updated_at, updated_by = EXCLUDED.updated_by", (key, Jsonb(value), self.clock(), by))

    def settings(self) -> dict[str, Any]:
        return {k: v for k, v in self.q("SELECT key, value FROM runtime_settings")}

    # ------------------------------------------------------------------ leader
    def become_leader(self, holder: str) -> int:
        """Take over: bump the epoch (the row lock also waits for a tick transaction of the old leader, which holds FOR SHARE)."""
        return int(self.q("UPDATE leader SET epoch = epoch + 1, holder = %s, since = %s WHERE id = 1 RETURNING epoch", (holder, self.clock()))[0][0])

    def leader_info(self) -> dict[str, Any]:
        epoch, holder, since = self.q("SELECT epoch, holder, since FROM leader WHERE id = 1")[0]
        return {"epoch": int(epoch), "holder": holder, "since": since}

    def current_epoch(self) -> int:
        return int(self.q("SELECT epoch FROM leader WHERE id = 1")[0][0])

    # ------------------------------------------------------------------ rule state and nodes
    def load_nodes(self) -> dict[str, dict[str, Any]]:
        out: dict[str, dict[str, Any]] = {}
        for r in self.qd("SELECT COALESCE(n.node, r.node) AS node, n.first_seen, n.last_sample_ts, n.last_seq, n.boot_time, r.state "
                         "FROM nodes n FULL JOIN rule_state r ON r.node = n.node"):
            out[r["node"]] = r
        return out

    def load_node(self, node: str) -> dict[str, Any] | None:
        row = {"node": node, "first_seen": None, "last_sample_ts": None, "last_seq": None, "boot_time": None, "state": None}
        n = self.qd("SELECT first_seen, last_sample_ts, last_seq, boot_time FROM nodes WHERE node = %s", (node,))
        r = self.q("SELECT state FROM rule_state WHERE node = %s", (node,))
        if n:
            row.update(n[0])
        if r:
            row["state"] = r[0][0]
        return row if (n or r) else None

    def commit(self, epoch: int, node: str, events: list[dict[str, Any]], state: dict[str, Any], subject: str, boot_time: float | None = None,
               last_sample_ts: float | None = None, last_seq: int | None = None, host_row: dict[str, Any] | None = None) -> list[int]:
        """The tick transaction of one node (or `cluster`): epoch check, node row, host sample, events + outbox rows, rule state. All or nothing."""
        now = self.clock()
        with self.tx() as c:
            if int(c.execute("SELECT epoch FROM leader WHERE id = 1 FOR SHARE").fetchone()[0]) != epoch:
                raise FencedError("epoch changed")
            if last_sample_ts is not None:
                c.execute("INSERT INTO nodes (node, first_seen, last_sample_ts, last_seq, boot_time) VALUES (%s, %s, %s, %s, %s) ON CONFLICT (node) DO UPDATE SET "
                          "last_sample_ts = GREATEST(nodes.last_sample_ts, EXCLUDED.last_sample_ts), last_seq = EXCLUDED.last_seq, "
                          "boot_time = COALESCE(EXCLUDED.boot_time, nodes.boot_time)", (node, last_sample_ts, last_sample_ts, last_seq, boot_time))
            if host_row is not None:
                c.execute("INSERT INTO host_samples (node, ts, cpu, app_cpu, memory, app_memory, swap, load1) VALUES (%s, %s, %s, %s, %s, %s, %s, %s) "
                          "ON CONFLICT DO NOTHING", (node, host_row["t"], host_row["cpu"], host_row["app_cpu"], host_row["memory"], host_row["app_memory"],
                                                     host_row["swap"], host_row["load1"]))
            ids = []
            for e in events:
                eid = int(c.execute("INSERT INTO events (ts, node, severity, source, code, message) VALUES (%s, %s, %s, %s, %s, %s) RETURNING id",
                                    (e["ts"], e["node"], e["severity"], e["source"], e["code"], e["message"])).fetchone()[0])
                c.execute("UPDATE events SET envelope_id = %s WHERE id = %s", (envelope_uuid(eid), eid))
                c.execute("INSERT INTO outbox (event_id, subject) VALUES (%s, %s)", (eid, subject))
                ids.append(eid)
            c.execute("INSERT INTO rule_state (node, state, epoch, updated_at) VALUES (%s, %s, %s, %s) ON CONFLICT (node) DO UPDATE SET "
                      "state = EXCLUDED.state, epoch = EXCLUDED.epoch, updated_at = EXCLUDED.updated_at", (node, Jsonb(state), epoch, now))
        return ids

    # ------------------------------------------------------------------ outbox
    def outbox_pending(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.qd("SELECT o.event_id, o.subject, o.attempts, e.ts, e.node, e.severity, e.source, e.code, e.message, e.envelope_id::text AS envelope_id "
                       "FROM outbox o JOIN events e ON e.id = o.event_id WHERE o.published_at IS NULL ORDER BY o.event_id LIMIT %s", (limit,))

    def outbox_done(self, event_id: int, epoch: int) -> bool:
        """Mark published, only while the epoch is still ours (a fenced leader must not touch the outbox)."""
        return self.x("UPDATE outbox SET published_at = %s, last_error = NULL WHERE event_id = %s AND (SELECT epoch FROM leader WHERE id = 1) = %s",
                      (self.clock(), event_id, epoch)) == 1

    def outbox_failed(self, event_id: int, error: str) -> None:
        self.x("UPDATE outbox SET attempts = attempts + 1, last_error = %s WHERE event_id = %s", (error[:300], event_id))

    def outbox_counts(self) -> dict[str, Any]:
        r = self.q("SELECT count(*) FILTER (WHERE published_at IS NULL), count(*) FILTER (WHERE published_at IS NOT NULL), "
                   "min(e.ts) FILTER (WHERE o.published_at IS NULL) FROM outbox o JOIN events e ON e.id = o.event_id")[0]
        return {"pending": int(r[0]), "published": int(r[1]), "oldest_pending_ts": r[2]}

    # ------------------------------------------------------------------ reads for the API
    def host_series(self, node: str, since: float, bucket: float) -> list[dict[str, Any]]:
        """Parity with `Store.host_series` (store.py:262-271). `floor(...)::bigint`, NOT CAST AS INTEGER: SQLite truncates, PostgreSQL rounds to nearest,
        which would shift every bucket edge. Column order of the result = legacy key order."""
        return self.qd("SELECT MIN(ts) AS t, AVG(cpu) AS cpu, MAX(cpu) AS cpu_max, AVG(app_cpu) AS app_cpu, MAX(memory) AS memory, MAX(app_memory) AS app_memory, "
                       "MAX(swap) AS swap, AVG(load1) AS load1 FROM host_samples WHERE node = %s AND ts >= %s GROUP BY floor(ts / %s)::bigint ORDER BY t",
                       (node, since, float(bucket)))

    def node_events(self, node: str, since: float, limit: int = 500) -> list[dict[str, Any]]:
        """`SELECT ts,severity,source,code,message FROM events WHERE ts>=? ORDER BY ts DESC LIMIT ?` for this node and the cluster scope."""
        return self.qd("SELECT ts, severity, source, code, message FROM events WHERE ts >= %s AND node IN (%s, 'cluster') ORDER BY ts DESC, id DESC LIMIT %s",
                       (since, node, limit))

    def events(self, since: float | None, until: float | None, severity: str | None, node: str | list[str] | None, code: str | None,
               limit: int) -> list[dict[str, Any]]:
        sql, params = "SELECT id, ts, node, severity, source, code, message, origin FROM events WHERE true", []
        node_clause = ("node = ANY(%s)", list(node)) if isinstance(node, (list, tuple)) else ("node = %s", node)
        for clause, value in (("ts >= %s", since), ("ts <= %s", until), ("severity = %s", severity), node_clause, ("code = %s", code)):
            if value is not None:
                sql += f" AND {clause}"
                params.append(value)
        return self.qd(sql + " ORDER BY ts DESC, id DESC LIMIT %s", (*params, limit))

    def coverage(self, start: float, end: float, node: str | None = None, max_events: int = 20000) -> dict[str, Any]:
        """Cycle 22: monitoring health for live-stream reports (design 3.3 "Monitoring health"): events in [start, end) oldest first (the monolith
        reads its `events` table the same way) and host CPU p95/max and memory max over `host_samples`, all nodes and per node. p95 is
        percentile_disc(0.95): the value at index ceil(0.95 n) - 1 of the sorted samples, the monolith report's `_p95`."""
        where, args = ("ts >= %s AND ts < %s", [start, end])
        if node:
            where += " AND node = %s"
            args.append(node)
        events = self.qd(f"SELECT ts, severity, source, code, message, node FROM events WHERE {where} ORDER BY ts, id LIMIT %s",
                         (*args, max_events + 1))
        stats = "percentile_disc(0.95) WITHIN GROUP (ORDER BY cpu) AS cpu_p95, max(cpu) AS cpu_max, max(memory) AS memory_max, count(cpu) AS n"
        total = self.qd(f"SELECT {stats} FROM host_samples WHERE {where}", tuple(args))[0]
        nodes = self.qd(f"SELECT node, {stats} FROM host_samples WHERE {where} GROUP BY node ORDER BY node", tuple(args))
        return {"events": events[:max_events], "events_truncated": len(events) > max_events, "host": {**total, "n": int(total["n"] or 0)},
                "nodes": [{**n, "n": int(n["n"] or 0)} for n in nodes]}

    def last_sample_ts(self, node: str) -> float | None:
        r = self.q("SELECT last_sample_ts FROM nodes WHERE node = %s", (node,))
        return r[0][0] if r else None

    # ------------------------------------------------------------------ storage report (cycle 19)
    def storage_put(self, epoch: int, report_id: str, body: dict[str, Any]) -> None:
        """The leader's disk-usage report; written only while the epoch is ours (a fenced leader writes nothing)."""
        with self.tx() as c:
            if int(c.execute("SELECT epoch FROM leader WHERE id = 1 FOR SHARE").fetchone()[0]) != epoch:
                raise FencedError("epoch changed")
            c.execute("INSERT INTO storage_report (id, at, body, epoch) VALUES (%s, to_timestamp(%s), %s, %s) ON CONFLICT (id) DO UPDATE SET "
                      "at = EXCLUDED.at, body = EXCLUDED.body, epoch = EXCLUDED.epoch", (report_id, self.clock(), Jsonb(body), epoch))

    def storage_get(self, report_id: str) -> dict[str, Any] | None:
        r = self.qd("SELECT id, extract(epoch FROM at)::float8 AS at, body, epoch FROM storage_report WHERE id = %s", (report_id,))
        return r[0] if r else None

    # ------------------------------------------------------------------ dead letter
    def dead_letter_add(self, kind: str, key: str, error: str, raw: bytes) -> None:
        self.x("INSERT INTO dead_letter (at, kind, key, error, raw) VALUES (%s, %s, %s, %s, %s)", (self.clock(), kind, key, error[:300], raw[:65536]))

    def dead_letters(self, limit: int = 100) -> list[dict[str, Any]]:
        return self.qd("SELECT id, at, kind, key, error, length(raw) AS bytes, encode(substring(raw from 1 for 200), 'escape') AS head FROM dead_letter "
                       "ORDER BY id DESC LIMIT %s", (limit,))

    def dead_letter_count(self) -> int:
        return int(self.q("SELECT count(*) FROM dead_letter")[0][0])

    # ------------------------------------------------------------------ maintenance (clean-database audit)
    @contextlib.contextmanager
    def maintenance(self) -> Iterator["Maintenance"]:
        """One clean at a time, cluster wide: an advisory SESSION lock on ONE pooled connection that the audit writes of the run use as well (a clean that
        borrowed a second connection would take half of the api pool for minutes)."""
        with self.conn() as c:
            if not c.execute("SELECT pg_try_advisory_lock(hashtext('health-service:clean'))").fetchone()[0]:
                raise Busy("a database cleanup is already running")
            try:
                yield Maintenance(c, self.clock)
            finally:
                with contextlib.suppress(psycopg.Error):
                    c.execute("SELECT pg_advisory_unlock(hashtext('health-service:clean'))")

    def runs(self, limit: int = 50) -> list[dict[str, Any]]:
        return self.qd("SELECT id, started_at, finished_at, scope, request, status, result, owners FROM maintenance_runs ORDER BY id DESC LIMIT %s", (limit,))

    def run(self, run_id: int) -> dict[str, Any] | None:
        r = self.qd("SELECT id, started_at, finished_at, scope, request, status, result, owners FROM maintenance_runs WHERE id = %s", (run_id,))
        return r[0] if r else None

    # ------------------------------------------------------------------ retention
    def prune(self, retention_days: int, now: float) -> dict[str, int]:
        """Hourly, under an advisory lock (every replica may call it). host_samples and events by `retention_days` (legacy `Store.prune`); published
        outbox rows and dead letters after 7 days."""
        cutoff, week = now - retention_days * 86400, now - 7 * 86400
        out: dict[str, int] = {}
        with self.conn() as c:
            if not c.execute("SELECT pg_try_advisory_lock(hashtext('health-service:prune'))").fetchone()[0]:
                return out
            try:
                out["outbox"] = c.execute("DELETE FROM outbox WHERE published_at IS NOT NULL AND published_at < %s", (week,)).rowcount
                out["outbox"] += c.execute("DELETE FROM outbox WHERE event_id IN (SELECT id FROM events WHERE ts < %s)", (cutoff,)).rowcount
                out["events"] = c.execute("DELETE FROM events WHERE ts < %s", (cutoff,)).rowcount
                out["host_samples"] = c.execute("DELETE FROM host_samples WHERE ts < %s", (cutoff,)).rowcount
                out["dead_letter"] = c.execute("DELETE FROM dead_letter WHERE at < %s", (week,)).rowcount
            finally:
                c.execute("SELECT pg_advisory_unlock(hashtext('health-service:prune'))")
        return out


class Maintenance:
    def __init__(self, conn: psycopg.Connection, clock: Any) -> None:
        self.c, self.clock = conn, clock

    def start(self, scope: str, request: dict[str, Any]) -> int:
        return int(self.c.execute("INSERT INTO maintenance_runs (started_at, scope, request) VALUES (%s, %s, %s) RETURNING id",
                                  (self.clock(), scope, Jsonb(request))).fetchone()[0])

    def finish(self, run_id: int, status: int, result: dict[str, Any], owners: list[dict[str, Any]]) -> None:
        self.c.execute("UPDATE maintenance_runs SET finished_at = %s, status = %s, result = %s, owners = %s WHERE id = %s",
                       (self.clock(), status, Jsonb(result), Jsonb(owners), run_id))
