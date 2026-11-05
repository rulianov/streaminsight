# Changelog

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
