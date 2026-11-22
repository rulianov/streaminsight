"""PostgreSQL schema of the `health` database (design 5). ADDITIVE and idempotent: every step is `CREATE ... IF NOT EXISTS` (a test fails on any
destructive keyword), applied under an advisory lock, so a rollback to an older release never meets a missing table and two pods can migrate at once.
Metric columns are `double precision` (legacy SQLite REAL is an 8-byte double; a 4-byte `real` would change the JSON floats in the last digits)."""
from __future__ import annotations

MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE IF NOT EXISTS schema_version (step int PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS leader (id int PRIMARY KEY CHECK (id = 1), epoch bigint NOT NULL, holder text, since double precision);
CREATE TABLE IF NOT EXISTS runtime_settings (key text PRIMARY KEY, value jsonb NOT NULL, updated_at double precision, updated_by text);
CREATE TABLE IF NOT EXISTS nodes (node text PRIMARY KEY, first_seen double precision, last_sample_ts double precision, last_seq bigint, boot_time double precision);
CREATE TABLE IF NOT EXISTS host_samples (node text NOT NULL, ts double precision NOT NULL, cpu double precision, app_cpu double precision,
    memory double precision, app_memory double precision, swap double precision, load1 double precision, PRIMARY KEY (node, ts));
CREATE TABLE IF NOT EXISTS events (id bigserial PRIMARY KEY, ts double precision NOT NULL, node text NOT NULL, severity text NOT NULL, source text NOT NULL,
    code text NOT NULL, message text NOT NULL, origin text NOT NULL DEFAULT 'health-service', envelope_id uuid UNIQUE);
CREATE INDEX IF NOT EXISTS events_ts ON events (ts);
CREATE INDEX IF NOT EXISTS events_node_ts ON events (node, ts);
CREATE TABLE IF NOT EXISTS rule_state (node text PRIMARY KEY, state jsonb NOT NULL, epoch bigint NOT NULL, updated_at double precision);
CREATE TABLE IF NOT EXISTS outbox (event_id bigint PRIMARY KEY REFERENCES events (id), subject text NOT NULL, attempts int NOT NULL DEFAULT 0,
    published_at double precision, last_error text);
CREATE INDEX IF NOT EXISTS outbox_pending ON outbox (event_id) WHERE published_at IS NULL;
CREATE TABLE IF NOT EXISTS dead_letter (id bigserial PRIMARY KEY, at double precision, kind text, key text, error text, raw bytea);
CREATE TABLE IF NOT EXISTS maintenance_runs (id bigserial PRIMARY KEY, started_at double precision, finished_at double precision, scope text,
    request jsonb, status int, result jsonb, owners jsonb);
"""),
    (2, """
CREATE TABLE IF NOT EXISTS storage_report (id text PRIMARY KEY, at timestamptz NOT NULL, body jsonb NOT NULL, epoch bigint NOT NULL DEFAULT 0);
"""),
]

DESTRUCTIVE = ("DROP ", "DELETE ", "TRUNCATE", "RENAME", " DROP", "ALTER COLUMN", "SET NOT NULL")
