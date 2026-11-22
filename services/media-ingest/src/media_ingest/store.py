"""PostgreSQL state of media-ingest (database `ingest` on the shared CNPG cluster, design 6.7).

sources(id, doc jsonb WITHOUT secrets, secret_fp), transfers(id, doc jsonb, owner, lease_until) and upload_state (the
desired state of the upload servers, one row). Transfer claims use FOR UPDATE SKIP LOCKED plus a lease (90 s takeover,
like pq-service's reaper), so two replicas never copy the same file and a killed pod's transfer resumes elsewhere."""
from __future__ import annotations

import json
import time
from typing import Any, Protocol

SCHEMA_VERSION = 1
MIGRATIONS = [
    """CREATE TABLE IF NOT EXISTS sources (id text PRIMARY KEY, doc jsonb NOT NULL, secret_fp text NOT NULL DEFAULT '',
                                         updated double precision NOT NULL DEFAULT 0)""",
    """CREATE TABLE IF NOT EXISTS transfers (id text PRIMARY KEY, doc jsonb NOT NULL, owner text,
                                           lease_until double precision, created double precision NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS transfers_status ON transfers ((doc->>'status'))",
    "CREATE TABLE IF NOT EXISTS upload_state (id int PRIMARY KEY DEFAULT 1, doc jsonb NOT NULL)",
    "CREATE TABLE IF NOT EXISTS schema_version (version int PRIMARY KEY)",
]
CLAIM_SQL = """
UPDATE transfers SET owner = %(owner)s, lease_until = %(lease)s,
       doc = jsonb_set(doc, '{status}', '"running"')
 WHERE id = (SELECT id FROM transfers
              WHERE doc->>'status' IN ('queued', 'waiting') AND COALESCE((doc->>'next_try')::float, 0) <= %(now)s
                AND doc->>'source_id' = ANY(%(sources)s)
              ORDER BY created FOR UPDATE SKIP LOCKED LIMIT 1)
RETURNING doc"""
REAP_SQL = """
UPDATE transfers SET owner = NULL, lease_until = NULL, doc = jsonb_set(doc, '{status}', '"queued"')
 WHERE doc->>'status' = 'running' AND lease_until < %(now)s RETURNING id"""


class Store(Protocol):
    def load_sources(self) -> dict[str, dict[str, Any]]: ...
    def save_sources(self, sources: dict[str, dict[str, Any]]) -> None: ...
    def load_transfers(self) -> dict[str, dict[str, Any]]: ...
    def save_transfer(self, doc: dict[str, Any], owner: str | None = None, lease_s: float = 0) -> None: ...
    def delete_transfer(self, transfer_id: str) -> None: ...
    def claim(self, owner: str, lease_s: float, sources: list[str], now: float) -> dict[str, Any] | None: ...
    def heartbeat(self, owner: str, ids: list[str], lease_s: float) -> dict[str, str]: ...
    def reap(self, now: float) -> list[str]: ...
    def load_upload_state(self) -> dict[str, Any] | None: ...
    def save_upload_state(self, doc: dict[str, Any]) -> None: ...


class PgStore:
    def __init__(self, url: str, schema: str = "ingest") -> None:
        import psycopg
        self.psycopg = psycopg
        self.url, self.schema = url, schema

    def _conn(self) -> Any:
        conn = self.psycopg.connect(self.url, autocommit=False, options=f"-c search_path={self.schema}")
        return conn

    def migrate(self) -> int:
        with self.psycopg.connect(self.url, autocommit=True) as conn:
            conn.execute("SELECT pg_advisory_lock(hashtext('media-ingest-migrate'))")
            conn.execute(f'CREATE SCHEMA IF NOT EXISTS "{self.schema}"')
            conn.execute(f'SET search_path TO "{self.schema}"')
            for sql in MIGRATIONS:
                conn.execute(sql)
            conn.execute("INSERT INTO schema_version(version) VALUES (%s) ON CONFLICT DO NOTHING", (SCHEMA_VERSION,))
            conn.execute("SELECT pg_advisory_unlock(hashtext('media-ingest-migrate'))")
        return SCHEMA_VERSION

    def ping(self) -> bool:
        with self._conn() as conn:
            conn.execute("SELECT 1")
        return True

    def try_lock(self, name: str) -> Any | None:
        """A session advisory lock held by a dedicated connection (leader of the inbox watcher); None if taken."""
        conn = self.psycopg.connect(self.url, autocommit=True)
        if conn.execute("SELECT pg_try_advisory_lock(hashtext(%s))", (name,)).fetchone()[0]:
            return conn
        conn.close()
        return None

    def load_sources(self) -> dict[str, dict[str, Any]]:
        with self._conn() as conn:
            return {row[0]: row[1] for row in conn.execute("SELECT id, doc FROM sources ORDER BY id")}

    def save_sources(self, sources: dict[str, dict[str, Any]]) -> None:
        with self._conn() as conn:
            for sid, doc in sources.items():
                conn.execute("INSERT INTO sources(id, doc, secret_fp, updated) VALUES (%s, %s, %s, %s) "
                             "ON CONFLICT (id) DO UPDATE SET doc = excluded.doc, secret_fp = excluded.secret_fp, "
                             "updated = excluded.updated",
                             (sid, json.dumps(doc), doc.get("_secret_fp", ""), time.time()))
            conn.execute("DELETE FROM sources WHERE NOT (id = ANY(%s))", (list(sources),))

    def load_transfers(self) -> dict[str, dict[str, Any]]:
        with self._conn() as conn:
            return {row[0]: row[1] for row in conn.execute(
                "SELECT id, doc FROM transfers ORDER BY created DESC LIMIT 2000")}

    def save_transfer(self, doc: dict[str, Any], owner: str | None = None, lease_s: float = 0) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO transfers(id, doc, created) VALUES (%s, %s, %s) "
                         "ON CONFLICT (id) DO UPDATE SET doc = excluded.doc",
                         (doc["id"], json.dumps(doc), doc.get("created") or time.time()))

    def delete_transfer(self, transfer_id: str) -> None:
        with self._conn() as conn:
            conn.execute("DELETE FROM transfers WHERE id = %s", (transfer_id,))

    def claim(self, owner: str, lease_s: float, sources: list[str], now: float) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute(CLAIM_SQL, {"owner": owner, "lease": now + lease_s, "now": now,
                                           "sources": sources}).fetchone()
            return row[0] if row else None

    def heartbeat(self, owner: str, ids: list[str], lease_s: float) -> dict[str, str]:
        """Renew the lease of this pod's running transfers; return their current status (pause/cancel elsewhere)."""
        if not ids:
            return {}
        with self._conn() as conn:
            conn.execute("UPDATE transfers SET lease_until = %s WHERE owner = %s AND id = ANY(%s)",
                         (time.time() + lease_s, owner, ids))
            return {row[0]: row[1] for row in conn.execute(
                "SELECT id, doc->>'status' FROM transfers WHERE id = ANY(%s)", (ids,))}

    def reap(self, now: float) -> list[str]:
        with self._conn() as conn:
            return [row[0] for row in conn.execute(REAP_SQL, {"now": now})]

    def load_upload_state(self) -> dict[str, Any] | None:
        with self._conn() as conn:
            row = conn.execute("SELECT doc FROM upload_state WHERE id = 1").fetchone()
            return row[0] if row else None

    def save_upload_state(self, doc: dict[str, Any]) -> None:
        with self._conn() as conn:
            conn.execute("INSERT INTO upload_state(id, doc) VALUES (1, %s) ON CONFLICT (id) DO UPDATE SET doc = "
                         "excluded.doc", (json.dumps(doc),))


class MemoryStore:
    """The same contract in memory (unit tests, and a local run without PostgreSQL)."""

    def __init__(self) -> None:
        self.sources: dict[str, dict[str, Any]] = {}
        self.transfers: dict[str, dict[str, Any]] = {}
        self.leases: dict[str, tuple[str, float]] = {}
        self.upload: dict[str, Any] | None = None

    def migrate(self) -> int:
        return SCHEMA_VERSION

    def ping(self) -> bool:
        return True

    def try_lock(self, name: str) -> Any | None:
        return object()

    def load_sources(self) -> dict[str, dict[str, Any]]:
        return json.loads(json.dumps(self.sources))

    def save_sources(self, sources: dict[str, dict[str, Any]]) -> None:
        self.sources = json.loads(json.dumps(sources))

    def load_transfers(self) -> dict[str, dict[str, Any]]:
        return json.loads(json.dumps(self.transfers))

    def save_transfer(self, doc: dict[str, Any], owner: str | None = None, lease_s: float = 0) -> None:
        self.transfers[doc["id"]] = json.loads(json.dumps(doc))

    def delete_transfer(self, transfer_id: str) -> None:
        self.transfers.pop(transfer_id, None)
        self.leases.pop(transfer_id, None)

    def claim(self, owner: str, lease_s: float, sources: list[str], now: float) -> dict[str, Any] | None:
        for doc in sorted(self.transfers.values(), key=lambda d: d["created"]):
            if doc["status"] in ("queued", "waiting") and float(doc.get("next_try") or 0) <= now \
                    and doc["source_id"] in sources:
                doc["status"] = "running"
                self.leases[doc["id"]] = (owner, now + lease_s)
                return json.loads(json.dumps(doc))
        return None

    def heartbeat(self, owner: str, ids: list[str], lease_s: float) -> dict[str, str]:
        for tid in ids:
            if self.leases.get(tid, ("", 0))[0] == owner:
                self.leases[tid] = (owner, time.time() + lease_s)
        return {tid: self.transfers[tid]["status"] for tid in ids if tid in self.transfers}

    def reap(self, now: float) -> list[str]:
        out = []
        for tid, (owner, until) in list(self.leases.items()):
            doc = self.transfers.get(tid)
            if doc and doc["status"] == "running" and until < now:
                doc["status"] = "queued"
                del self.leases[tid]
                out.append(tid)
        return out

    def load_upload_state(self) -> dict[str, Any] | None:
        return json.loads(json.dumps(self.upload)) if self.upload else None

    def save_upload_state(self, doc: dict[str, Any]) -> None:
        self.upload = json.loads(json.dumps(doc))
