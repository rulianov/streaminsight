"""PostgreSQL schema of database/role `notify` (design 5). Migrations are ADDITIVE and idempotent (cycle 9 lesson, metrics-service 1.0.1):

* a migration step only ever adds (CREATE ... IF NOT EXISTS, ADD COLUMN IF NOT EXISTS, INSERT ... ON CONFLICT DO NOTHING); it never drops, renames or
  rewrites, so the previous release keeps working after `helm rollback` (expand/contract, plan 4.4 rule 7);
* the version table is bookkeeping, NOT a guard: every step is re-run on every `migrate` (under an advisory lock), so a database that a newer release
  stamped but an older step never completed (a failed hook, a manual restore) is repaired, and a step added later is applied exactly like the first.
"""
from __future__ import annotations

import json

from .notify_vendored import DEFAULTS

MIGRATIONS: list[tuple[int, str]] = [
    (1, """
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY, applied_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS settings (
  id int PRIMARY KEY CHECK (id = 1), cfg json NOT NULL, revision text NOT NULL, secret_rv text, secret_fp jsonb NOT NULL DEFAULT '{}'::jsonb,
  updated_at timestamptz NOT NULL DEFAULT now(), updated_by text);
CREATE TABLE IF NOT EXISTS leader (id int PRIMARY KEY CHECK (id = 1), epoch bigint NOT NULL, holder text, since timestamptz);
CREATE TABLE IF NOT EXISTS ingest_state (consumer text PRIMARY KEY, last_seq bigint NOT NULL, updated timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS seen (key text PRIMARY KEY, at timestamptz NOT NULL DEFAULT now());
CREATE INDEX IF NOT EXISTS seen_at ON seen (at);
CREATE TABLE IF NOT EXISTS inputs (source_id text PRIMARY KEY, down boolean NOT NULL, bad_since float8, good_since float8, down_since float8);
CREATE TABLE IF NOT EXISTS names (source_id text PRIMARY KEY, name text NOT NULL);
CREATE TABLE IF NOT EXISTS windows (rule_id text NOT NULL, key text[] NOT NULL, until float8 NOT NULL, count int NOT NULL, first float8, last float8,
  sample jsonb NOT NULL, PRIMARY KEY (rule_id, key));
CREATE TABLE IF NOT EXISTS active (rule_id text NOT NULL, key text[] NOT NULL, PRIMARY KEY (rule_id, key));
CREATE TABLE IF NOT EXISTS pending (id bigint PRIMARY KEY, channel_id text NOT NULL, item jsonb NOT NULL, queued float8 NOT NULL, item_key text);
CREATE TABLE IF NOT EXISTS sent_times (channel_id text NOT NULL, ts float8 NOT NULL, PRIMARY KEY (channel_id, ts));
CREATE TABLE IF NOT EXISTS deliveries (
  id bigserial PRIMARY KEY, kind text NOT NULL, channel_id text NOT NULL, channel_name text NOT NULL DEFAULT '', idem_key text NOT NULL UNIQUE,
  body text NOT NULL, title text NOT NULL, subject text NOT NULL DEFAULT '', count int NOT NULL, item_keys text[] NOT NULL,
  cfg_snapshot jsonb NOT NULL DEFAULT '{}'::jsonb, state text NOT NULL, attempts int NOT NULL DEFAULT 0, next_at float8 NOT NULL DEFAULT 0,
  epoch bigint, created_at float8 NOT NULL, finished_at float8, last_error text);
CREATE INDEX IF NOT EXISTS deliveries_work ON deliveries (channel_id, state, id);
CREATE INDEX IF NOT EXISTS deliveries_done ON deliveries (finished_at) WHERE finished_at IS NOT NULL;
CREATE TABLE IF NOT EXISTS channel_stats (channel_id text PRIMARY KEY, sent bigint NOT NULL DEFAULT 0, failed bigint NOT NULL DEFAULT 0, last_ok float8,
  last_error text, last_error_at float8);
CREATE TABLE IF NOT EXISTS heartbeat (id int PRIMARY KEY CHECK (id = 1), ok boolean, at float8, error text, last_beat float8);
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value bigint NOT NULL DEFAULT 0);
CREATE TABLE IF NOT EXISTS dead_letter (id bigserial PRIMARY KEY, consumer text NOT NULL, seq bigint NOT NULL, subject text, error text NOT NULL,
  payload text, parked_at timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS runtime_status (id int PRIMARY KEY CHECK (id = 1), doc jsonb NOT NULL, updated float8 NOT NULL);
INSERT INTO ingest_state (consumer, last_seq) VALUES ('alarm', 0), ('health', 0) ON CONFLICT DO NOTHING;
INSERT INTO leader (id, epoch) VALUES (1, 0) ON CONFLICT DO NOTHING;
INSERT INTO heartbeat (id) VALUES (1) ON CONFLICT DO NOTHING;
"""),
]
MIGRATIONS.append((2, """
CREATE TABLE IF NOT EXISTS runtime_settings (key text PRIMARY KEY, value text NOT NULL, updated_at timestamptz NOT NULL DEFAULT now(), updated_by text);
"""))
MIGRATIONS.append((3, """
ALTER TABLE channel_stats ADD COLUMN IF NOT EXISTS consecutive_failures int NOT NULL DEFAULT 0;
CREATE INDEX IF NOT EXISTS deliveries_dead ON deliveries (channel_id) WHERE state IN ('dead', 'failed');
"""))
MIGRATIONS.append((4, """
CREATE TABLE IF NOT EXISTS mutes (source_id text PRIMARY KEY, id text NOT NULL, start float8 NOT NULL, "end" float8 NOT NULL, reason text NOT NULL DEFAULT '');
"""))
MIGRATIONS.append((5, """
CREATE TABLE IF NOT EXISTS webhooks (id text PRIMARY KEY, doc jsonb NOT NULL, stamp text NOT NULL, created float8 NOT NULL);
CREATE TABLE IF NOT EXISTS webhook_trackers (hook_id text NOT NULL, source_id text NOT NULL, doc jsonb NOT NULL, PRIMARY KEY (hook_id, source_id));
CREATE TABLE IF NOT EXISTS webhook_events (seq bigserial PRIMARY KEY, hook_id text NOT NULL, id text NOT NULL, body text NOT NULL,
  created float8 NOT NULL, attempts int NOT NULL DEFAULT 0, next_at float8 NOT NULL DEFAULT 0);
CREATE INDEX IF NOT EXISTS webhook_events_hook ON webhook_events (hook_id, seq);
CREATE TABLE IF NOT EXISTS webhook_status (hook_id text PRIMARY KEY, delivered bigint NOT NULL DEFAULT 0, dropped bigint NOT NULL DEFAULT 0,
  last_ok float8, last_error text NOT NULL DEFAULT '', last_error_at float8);
"""))
MIGRATIONS.append((6, """
CREATE TABLE IF NOT EXISTS incident_settings (id int PRIMARY KEY CHECK (id = 1), doc jsonb NOT NULL);
CREATE TABLE IF NOT EXISTS incident_sent (destination text NOT NULL, incident text NOT NULL, doc jsonb NOT NULL, PRIMARY KEY (destination, incident));
"""))
SCHEMA_VERSION = MIGRATIONS[-1][0]


def default_settings_sql() -> tuple[str, tuple]:
    """The settings row of a fresh database: the monolith's DEFAULTS with revision "" (a missing notifications.json)."""
    return ("INSERT INTO settings (id, cfg, revision) VALUES (1, %s::json, '') ON CONFLICT DO NOTHING", (json.dumps(DEFAULTS),))
