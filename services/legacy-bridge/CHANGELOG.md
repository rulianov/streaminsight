# Changelog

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
