# Changelog

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. No functional change.

## 1.4.0 (release 1.2, 2026-11-22)
- Status mode: a capped value's PID detail goes to KV `SOURCE_DETAIL/<CR name>` (`BRIDGE_DETAIL_BUCKET`, "" = off), and the
  value points to it with `detail: {bucket, key, published_at = polled_at}`, the probe's contract. A failed detail write is
  counted (`bridge_detail_errors_total`) and never fails the pass.

## 1.3.0
- Migration cycle 10 (docs/design/cycle10-notification-service.md section 3). Two more releases of the same image; the alarms, scte35 and metrics releases are NOT upgraded by this cycle.
- Table spec `events` (`BRIDGE_TABLES=events`, release `legacy-bridge-events`): legacy `events` rows (host health: SERVICE_START, HIGH_CPU, DISK_LOW, ... and `*_OK`)
  become `si.v1.health.event` (`api/events/health.event.schema.json`, Nats-Msg-Id `legacy-core/events/<id>/<repr(ts)>`, source_id = the row's `source`). Live tail from the first
  start (no backfill), KV key `events`, no sync / anti-entropy. The generic tailer is unchanged.
- `status` mode (`BRIDGE_TABLES=status`, release `legacy-bridge-status`, new module `status.py`, no SQLite): polls legacy-core `GET /api/status` every 2 s and writes one entry per source
  to KV `SOURCE_STATE` (key = LiveSource CR name, `engine_hint: legacy`, `polled_at`, value capped at 64 KiB) and a heartbeat `{polled_at, ok, count, error}` to `SI_LEGACY_BRIDGE/status`
  on every poll, failed ones included. Sources whose CR has `streaminsight.io/record=probe` (with `engine=probe`) are skipped (their probe pod owns the key); nothing is written until
  the first successful LiveSource list (read-only Role, stdlib REST, no new dependency).

## 1.2.0
- Migration cycle 9: the `ts`-tail mode for `metrics`, `pid_metrics` and `srt_metrics` (`BRIDGE_TABLES=metrics,pid_metrics,srt_metrics`), run as a third
  Deployment/release `legacy-bridge-metrics`. These tables have no stable rowid, so each is tailed by `ts` per stream (`WHERE stream_id=? AND ts > cursor`,
  loose index scan for the stream list); one process, one read transaction per pass, one KV key per table (`metrics`, `pid_metrics`, `srt_metrics`) with
  its own CAS. New module `tstail.py`; the alarms/scte35 tailer, envelopes, KV keys and resync subjects are byte-for-byte unchanged.
- Publishes to TELEMETRY: `si.v1.telemetry.sample.<id>` (Msg-Id `legacy-core/metrics/<id>/<repr(ts)>`), `si.v1.telemetry.pid.<id>` (one message per
  (stream, ts)), `si.v1.telemetry.srt.<id>` (the whole row state on EVERY change of the open minute, Msg-Id `.../<ts>/<samples>`; this changes the cycle 7
  reservation of closed-minute-only publishing), `si.v1.telemetry.sync` (anti-entropy parts below 900 KB). Subject token `_` for ids with `.`, `*`, `>`
  or whitespace (the real id stays in `source_id`).
- Anti-entropy by `(stream, hour)` digests on `si.v1.legacy.bridge.resync.metrics` (request `resync.ts.request.schema.json`).
- No backfill: `window_start_ts` per table = the first start; the `srt_metrics` minute that contains it is published whole.
- New env `BRIDGE_TS_STREAM_LIMIT` (rows read per stream and pass, default 2000). Helm chart 0.3.0 (values only; the alarms and scte35 releases render
  identically except version labels and image).

## 1.1.1
- Cycle 8 fix F3: `lag_s` (status and `bridge_lag_seconds`) reflects the unpublished backlog. A failed publish keeps the pass's `legacy_max_id`/`cursor_id`
  visible and sets lag to the age of the oldest unpublished row; an unreachable legacy database or KV makes it the time since the last successful pass.
  After a successful pass it is the age of the newest published row, as before. Alarm path behaviour is unchanged otherwise.

## 1.1.0
- Migration cycle 8: the `scte35` table spec (`BRIDGE_TABLES=scte35`), run as a second Deployment/release `legacy-bridge-scte35`. Publishes `si.v1.scte35.event`
  (`Nats-Msg-Id` `legacy-core/scte35/<id>/<repr(ts)>`, `data.columns` with command/event_id/pts_time as SQLite returned them, `data.event` = the parsed row data,
  `data_text` for a non-JSON row) and answers `si.v1.legacy.bridge.resync.scte35` with `si.v1.scte35.sync` messages (rows carry the verbatim data text).
- KV key and the default resync subject now follow the table name (`alarms` unchanged: key `alarms`, `si.v1.legacy.bridge.resync.alarms`).
- The alarms envelopes are byte-for-byte unchanged (row-to-data mapping moved into the table spec). New metric `bridge_bad_rows_total`.
- Helm chart 1.1.0: `nameOverride` renders a second release with distinct object names; without it the objects render exactly as in 1.0.0.

## 1.0.0
- First release (migration cycle 7): tails legacy-core's SQLite (`alarms` only) strictly read-only (`file:...?mode=ro`, `PRAGMA query_only=1`, a fresh
  connection and one short read transaction per pass, never `immutable=1`) and publishes `si.v1.alarm.raised` (one message per row, `Nats-Msg-Id`
  `legacy-core/alarms/<id>/<repr(ts)>`) to the `EVENTS` stream.
- Tail key: rowid with a `ts` guard on the cursor row; a missing or different cursor row (clean-all, stream delete, rowid reuse) triggers a tail reset
  (rescan of the last 5 s by `ts`).
- State in NATS KV `SI_LEGACY_BRIDGE` (key `alarms`: `window_start_ts`, `cursor_id`, `cursor_ts`) with revision checks; a revision conflict (second bridge) exits 1.
  No backfill: the window starts at the first start.
- Anti-entropy: answers `si.v1.legacy.bridge.resync.alarms` (core request-reply) with `si.v1.alarm.sync` messages for mismatched id blocks.
- `/healthz`, `/readyz`, `/status`, `/metrics` on 8080. `BRIDGE_TEST_EXIT_AFTER_PUBLISH` is test-only fault injection.
