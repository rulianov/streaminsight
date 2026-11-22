# Cycle 23 W3 + W4 implementation notes (SCTE-35 API, Overview truthfulness)

Design: docs/cycle23-e2e-audit.md sections 2 and 5 (defaults accepted, docs/cycles18-23-open-questions.md). No version was bumped.

## W3: store and SCTE-35 API

| Item | Change |
|---|---|
| U5 index | `store.py` `__init__`: `scte35_ts (ts DESC, id)`, `scte35_stream_ts (stream_id, ts DESC, id)`, `scte35_command_ts (command, ts DESC, id)`, own statements after the schema script. The list orders `ts DESC, id ASC` explicitly (the same order as scte35-service), so the plan is an index search with no sort. |
| U5 summary | `GET /api/scte35?fields=summary`: flat rows from `psi.scte35_brief` (id, ts, stream_id, command, pid, event_id, out, out_source, immediate, pts_s, pts, preroll_s, duration_s, auto_return, segmentation, stream_time_s, packet, crc_ok; null keys left out). Other `fields` values are a 400. `GET /api/scte35/<id>` returns one full row (Decode). |
| U5 incremental | No new parameter: the client sends `since = max(range start, newest shown - 30 s)` (inclusive) and merges by id; full reload when the filters change and every 60 s. |
| U5 gzip | `ApiHandler._json` -> `_send_json_bytes`: bodies over 32 KiB are gzipped (level 5) when `Accept-Encoding` allows gzip (q > 0); `Vary: Accept-Encoding` on those bodies. |
| U6 | Facets count PIDs and segmentation types over every row (was: newest 5 000). JSON1 extracts `pid`/`descriptors` in SQLite, the counting is the old Python loop (falls back to full parsing for odd rows); cached until `count/max(id)/min(id)/max(ts)` changes. Equal counts: `stream_id`/`command` DESC (explicit now). |
| U7 | `X-SI-Truncated: 1` when post filters scanned the 50 000 newest candidates without filling `limit`; the label says so. |
| A12 | `psi.scte35_direction`: splice_insert flag, else the first segmentation start (0x10 0x20 0x22 0x30 0x32 0x34 0x36 0x38 0x3A 0x40 0x44 0x46 = out) or end (type + 1 = in). Used by the summary, the `out_of_network` filter (time_signal starts now match "Out = yes") and `scte35_summary` (`out_of_network`, `out_source`) for new events. MID UPIDs (0x0D) are expanded one level (`mid`). |
| scte35-service | Same `fields=summary`, `/api/scte35/{id}`, truncation header, direction filter, all-rows facets and gzip. `brief_vendored.py` is generated from the psi block by `tools/vendor_brief.py` (checked by `tests/test_brief_vendored.py` and `tests/cycle23/test_scte35_api.py`), so it works on the pinned BASELINE. No schema migration: schema v1 already has the three equivalent indexes. `/v1` keeps `out_of_network` = the splice flag. |

Measured locally (synthetic 21 178 events, Apple laptop, other agents running; lab rows are about 1.8x larger):

| Request | Before (main be31c9a) | After |
|---|---|---|
| `/api/scte35?limit=2000` (what the tab fetched every 5 s) | 2.65 MB, 377 ms median, full scan + temp B-tree sort | same body 52 ms (index); with gzip 133 kB |
| SCTE-35 tab first load (`fields=summary`, gzip) | — | 565 kB raw, 55 kB transferred, 51 ms |
| SCTE-35 tab refresh every 5 s (incremental) | 2.65 MB | about 0.6 kB, 2-7 ms |
| `/api/scte35/facets` | 374 ms (5 000 rows for PIDs/segmentation) | 286 ms over all 21 178 rows, then cached until the table changes |

## W4: Overview truthfulness

| Item | Change |
|---|---|
| P5 / server | `MonitorManager.status(lite)` serves `/api/status`: per input `telemetry_drops_recent`, `telemetry_drops_last_at`, `cc_errors_15m`, `sync_errors_15m` (`Store.error_windows`: deltas of the stored 1 s totals, a decrease is a receiver restart and counts in full; cached 4 s); top-level `server_time`, `telemetry_window_s`, `error_window_s`, `lite`. `?lite=1` drops `metrics.pid_packets/pes_timing/error_pids` and `pid_names` and adds `metrics.pid_active`. The Overview polls lite; Details fetches the full status first. |
| U1 | One predicate pair in app.js: `inputProblems` (failed/reconnecting/restarting, signal loss, loss/s, kernel drops, active P1) makes an input Degraded; `monitoringProblems` (unresponsive, recent telemetry loss, telemetry error, lag > 500 ms) only Attention. The lifetime `telemetry_drops` no longer counts. Cards and Details show the reason lines; the Degraded KPI notes the monitoring-only count. |
| U2 | `api()` deadline (AbortController): GET 15 s, 60 s for analysis/history endpoints, none for other methods unless `timeout`. `refresh()` awaits only `/api/status`; view loaders run beside it, one at a time each. Signal loss is judged at the snapshot's `server_time`; after 15 s without a good status a stale banner (with the last error) appears and the wall dims. Thumbnails: at most 4 in flight, 15 s deadline. |
| U3 / 23.4 | Cards: "CC errors · 15 min" (total since start in the tooltip, red only when > 0). Details: continuity and sync errors · 15 min. Network table RTP row says "since receiver start". Without the fields (cluster, older server) the old since-start counters show. |
| A10 display | `active_alarms` as chips on cards (3 + "more") and a list in Details. |
| U9 | SRT/RIST: cards show "n/a" with an explanation for MDI DF, PCR jitter, IAT jitter; the network table starts with an explanation row; the chart label explains an empty IP metric; picking a link input switches the metric to "Lost TS packets". |
| A13 | Chart limit = the input's `df_limit_ms`/`pcr_jitter_limit_ms`; drift draws ±30 ppm; sign note in label and table text. |
| C1/C2 | health-service `selection.compose`: `snapshot_age_s` = legacy age + time since the bridge poll (probe: since `published_at`); a frozen legacy entry older than 5 s with status running is served as `unresponsive` with the monolith's message. The UI widens the signal-loss threshold by `snapshot_age_s` (capped at 5 s). |

Tests: `tests/cycle23/test_scte35_api.py` (21), `tests/cycle23/test_overview_status.py` (19, node runs the real app.js functions),
scte35-service parity additions in `tests/test_handlers_match_legacy.py` (summary, incremental since, by id, gzip, truncation) and
`tests/test_brief_vendored.py`, health-service `tests/test_selection.py`. Updated stale assertions: `tests/test_features.py` (A12 out filter),
`tests/cycle18/test_admin_page.py` (refresh loop uses `background`). Local UI run: `tests/cycle23/ui/run_local.py`.

## Merge notes

* `app.js` W5 (`scteRow`, `loadScteFacets`, CSV) builds on the new row shape: `scteRow(brief, source, i)`; full events go through `scteSummary`.
* health-service `/api/status` does not yet send `cc_errors_15m`, `telemetry_drops_recent`, `server_time` or `lite`; the UI falls back
  (since-start counter, no telemetry rule, client clock). Bring them in with W6.
* After merging cycle 20/21 changes to `psi.py`, re-run `python services/scte35-service/tools/vendor_brief.py` only if the brief block changed.

## Not verified

Lab payload sizes and timings (not measured on 192.0.2.159), the real lab `/api/status` lite saving (synthetic inputs have few PIDs: 22.1 kB ->
19.7 kB), the cluster (no deployment), SQLite JSON1 on the lab host (a missing JSON1 falls back to full parsing), and the original U2
trigger (the frozen refresh was simulated by a hanging `fetch`).
