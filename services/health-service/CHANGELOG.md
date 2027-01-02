# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- Episode counts of a re-added channel no longer include the deleted one.

## 2.6.0
- `GET /metrics/channels`: channel status in Prometheus format, no addresses.

## 2.5.0
- Status items carry the channel instance, so a re-created channel never appears on old share links.

## 2.4.0
- Differences from the saved expected content are shown in the channel status.

## 2.3.0
- Channel status shows planned maintenance.

## 2.2.0
- `/api/status` and `/v1/status`: every input has a `channel` status (OK, Degraded, Down, Not monitored) with a sentence. Older probes give an estimate (`basis: fallback`).
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit). `/api/health` gains `deployment` ("kubernetes") and `image`, as the monolith reports them since 0.21; vendored `diskusage.py` updated (filesystem label).

## 1.2.0
- Cycle 24: media-cache cleaning (monolith 0.17.0 baseline). Chart 0.3.0.
- `/api/cache`, `/api/cache/{plan,clean,pins,results,results/clean}`, `PUT /api/cache/settings`: the monolith's Admin > Maintenance
  "Media cache" API over `HS_CACHE_OWNERS` (usage merged, stateless plan ids, one clean at a time under the clean-database advisory lock,
  `maintenance_runs` audit row scope `cache` / `cache-results` before anything is removed); `/api/health` gains the `cache` block.
- `CACHE_LABELS` as the monolith's (signatures, old alignment files, results, trash, catalog).
- Chart: `config.cacheOwners`; HTTPRoute `PathPrefix /api/cache`.

## 1.1.1 (chart 0.2.1)
- Tests only: `test_misc.Signals` (raise_signal SIGTERM) skips when signals are refused (default AppArmor profile, `tests/sigprobe.py`).
- Test fix: `test_store.NetworkLoss.test_a_dropped_path_fails_fast_and_recovers_in_the_same_process` (PostgreSQL) was flaky: the proxy closed
  sockets another thread was blocked on without `shutdown()`, so the pooled connection sometimes survived the drop.

## 1.1.0 (release 1.2, 2026-11-22)
- Containers C3: `/api/status` merges KV `SOURCE_DETAIL/<CR name>` back into an over-size state (`pid_names`, `metrics.pid_packets`,
  `metrics.pes_timing`) while its `published_at` equals the state's `detail.published_at`; `truncated` is no longer stripped: it stays visible
  when the detail could not be merged (missing, expired, other publish) or was itself cut. HS_KV_SOURCE_DETAIL (default SOURCE_DETAIL, "" off);
  a missing bucket never stops the other KV watches.
- `/api/status` has the monolith's cycle 23 W4 fields: per input `telemetry_drops_recent`, `telemetry_drops_last_at`, `cc_errors_15m`,
  `sync_errors_15m` (from the KV values this replica saw: after a restart the window covers the time since the start); top level `server_time`,
  `telemetry_window_s`, `error_window_s`, `lite` (`?lite=1` drops per-PID detail and adds `metrics.pid_active`); additive `server_time_zone`.
  `/api/health` carries `server_time_zone` (cycle 23 U4a) after `range_s`, as the monolith.
- `GET /v1/health/coverage?from=&to=[&node=]`: events of the period (oldest first, at most 20,000) and host CPU p95 / max and memory max
  (all nodes and per node) for the "Monitoring health" section of live-stream reports. Read only, no schema change.

### also in 1.1.0: cycle 19; version assigned at merge
- Receiver rows carry `telemetry_drops_recent` / `telemetry_drops_last_at`, `/api/health` has `telemetry_window_s` (HS_TELEMETRY_RECENT_S, 600 s); the leader
  emits `TELEMETRY_LOSS:<input>` (node `cluster`, 60 s coalescing) like the monolith.
- `storage` block (disk usage per category): leader-only bounded walk of the PVC folders every 15 min (vendored `diskusage`), PostgreSQL database sizes,
  JetStream account usage; stored in `storage_report` (migration step 2), served by every replica (30 s cache).
- Chart: each PVC mounted once, read-only, at its root (`volumes`); `storage` values; `disks` labels and logical paths unchanged.

## 1.0.1
- D-4: the Lease was NOT released on SIGTERM. Cause: `renewTime` of the release was epoch 0 exactly; the `kubernetes` client re-serialises the datetime with `isoformat()`, which drops a zero fraction
  (`1970-01-01T00:00:00+00:00`), the API server rejects a MicroTime without six fraction digits (422) and `release()` swallowed the `KubeError`. `_stamp` never emits a zero fraction, `acquireTime` is
  normalised the same way, a 409 is retried with a fresh read, and every outcome is logged (`lease.released`, `lease.release_failed` with the status). Test through the real client against a validating fake API server.
- D-5: SIGTERM -> `/readyz` 503, `Connection: close` on every answer, the listener stays open `HS_HTTP_GRACE_S` (6 s), then waits at most `HS_HTTP_INFLIGHT_S` (10 s) for the requests being handled.
- D-6: `/api/status` keeps `rcvbuf_bytes` per stream, as legacy returns it (UI "Receive buffer" row).
- D-8: PostgreSQL connections carry libpq keepalives and `tcp_user_timeout` (`HS_DB_TCP_USER_TIMEOUT_MS`, 6 s): a silent network loss fails the request into the 503 / `X-SI-Partial: health-db` path instead of blocking for the kernel retransmission limit.
- D-2/D-3 packaging: no `api/` COPY (the directory was empty and not in git), `tools/` is copied into the image so the vendoring-identity tests run there.

## 1.0.0
- Cycle 15: first release. Rule engine of the monolith's `HealthSampler` (vendored, ported over a persisted per-node `State`), host history,
  events with a transactional outbox to `si.v1.health.shadow.event` (shadow) or `si.v1.health.event` (live, runtime setting), `/api/health`,
  `/api/interfaces`, `/api/status`, `DELETE /api/database` fan-out and `/v1/*`. Lease `health-service` + PostgreSQL epoch, bounded pools (5 per pod).
  See archive/cycles-0-25:docs/cycle15-implementation.md.
