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
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- No changes of its own; released with the product version.

## 2.3.0
- No changes of its own; released with the product version.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.5.0 (cycle 36)
- Analyses carry per-PID bitrate minimum and maximum over complete 1 s PCR windows (`pids[].bitrate_min_bps`/`bitrate_max_bps`, `ts_bitrate_min_bps`/`ts_bitrate_max_bps`) and `graphs.bitrate` (bitrate by kind, PID and program over time, at most 600 buckets); `analyzer_version` 7. Older stored analyses are unchanged and open with a re-analyze hint. Baseline moves to the cycle 36 commit.

## 1.4.2 (cycle 29)
- An analysis of a PQ reference or output now carries the title and description saved under Picture quality (`capture` from the library: `/api/files` does not list the pq/ roots). Captures and uploads keep the `/api/files` details unchanged; an old catalog without `/api/library` behaves as before.

## 1.4.1 (cycle 27)
- `POST /api/analyze` and `POST /v1/analyses` recognise MPEG-TS by content (`streamscope.tsdetect.is_mpegts` from the baseline), whatever
  the file extension, and refuse anything else with 400 `{"error": "Transport analysis needs an MPEG-TS file (a transport stream with
  188- or 192-byte packets, whatever the file extension)"}`, the same status and text as the monolith 0.19.0 `analyze_async`. Before, any
  video in the PQ folders (mxf, mov, mp4 ...) was queued and produced a noise report. The check runs after the unchanged
  `resolve_media`, so the other 400 texts are unchanged.
- Tests: TS content with odd extensions or none is accepted (202); mp4/mxf content, also when named .ts, is refused on both routes with
  nothing queued; parity text. `tests/__init__.py` installs a stand-in `streamscope.tsdetect` only while the baseline predates it.
  VERSION, pyproject and chart are bumped by the release step, not here.

## 1.4.0 (chart 0.4.0; BASELINE moves from d8d1c6d to monolith 0.18.0, so cluster analyses use analyzer_version 6)
- New `GET /api/analysis/{id}/pes-table?pid=N`: the PES timing table (PTS, DTS, STC, picture type or audio frames per PES) of one PID.
  Own ids run the inherited monolith method `_pes_table`; ids below the base are forwarded to legacy-core. The branch sits before the
  generic detail branch (otherwise `int("pes-table")` answers 400). Errors: 400 pid not an integer, 404 no table (older analysis), no
  such PID or no such analysis.
- `GET /api/analysis/{id}` strips the compressed row blobs (`pestable.public_result`); everything else is unchanged.
- The BASELINE moves from d8d1c6d (monolith 0.16.0) to the cycle 25 commit (monolith 0.18.0): analyses run by this service now use
  analyzer_version 6 (offline DTS-PCR lead checks on the interpolated STC, the new PES checks, the table), plus the 0.17.x fixes.
  Identity pins re-reviewed (`do_GET` and `do_POST` digests changed outside the analysis branches; new pins `_pes_table`,
  `pestable.public_result`, `pestable.table`). Counts of BUFFER_* issues in new analyses can differ slightly from old ones.
- OpenAPI: the new path, and the note on the stripped blobs. Tests: routes (own, legacy forwarded, errors), blob stripping, parity of the
  child-process analysis with the monolith's `analyze_file` (tables and timing issues equal).

## 1.3.1 (chart 0.3.1)
- Fix: `POST /api/analyze` (and `POST /v1/analyses`) answered 400 `{"error": "'database'"}` for every path outside the media roots. The
  monolith 0.16 `resolve_media` checks PQ folders for such paths and reads `settings["pq_dir"]`, falling back to `settings["database"]`,
  which the service's duck-typed manager did not have. `adapters.Files` now provides `settings["pq_dir"]` (`TA_PQ_DIR`, default
  `/var/lib/streamscope/pq`, chart `pqDir`) and `cache_dir` (`TA_CACHE_DIR`, default `/var/lib/streamscope/cache`), so the answers match
  the monolith again: video files in `<pq_dir>/references|outputs|inbox` are accepted, everything else outside the roots gets
  "path is outside the configured media directories".
- Parity with the monolith 0.16 gzip of JSON (`_send_json_bytes`): the `GET /api/analyses` relays of legacy bytes and the partial lists
  are gzipped like `_json` (over `GZIP_MIN_BYTES`, when accepted, `Vary: Accept-Encoding`); requests forwarded to legacy-core carry the
  client's `Accept-Encoding`, and `Content-Encoding`/`Vary` are relayed.
- Identity pins re-reviewed against the current baseline (`_json`, `_media`, `resolve_media`, `do_GET/do_POST/do_DELETE`; new pins for
  `_send_json_bytes`, `_accepts_gzip`); the analysis branches of the monolith handlers are unchanged. Tests no longer name a baseline
  commit. A worker test asserts that the child analysis runs the cycle 23 W1 TR 101 290 rules (40 ms PCR limit, video/audio-only PTS rule).
- Test race fixed: `test_row_taken_over_by_the_reaper_is_abandoned` ages and reaps until the row is re-queued (a 50 ms heartbeat could land
  between the two steps).

## 1.3.0 (release 1.2, 2026-11-22)
- No code change. Rebuilt on baseline d8d1c6d (monolith 0.16.0, cycles 18-23: TR 101 290 correctness, live PID_error, alarm codes).

## 1.2.0
- Cycle 15 (approved): additive `POST /v1/admin/purge {"confirmation":"DELETE","scope":"all","before_ts":<number, optional>}` (the history-owner contract
  of alarm-service, scte35-service and metrics-service). Deletes the service's OWN finished rows with `ts < before_ts` and answers
  `{"deleted":{"analyses":n}}`; 409 `{"error":"wait for running analyses to finish before clearing the database"}` while any own row is queued or
  running (nothing deleted); 400 for a wrong confirmation, scope or `before_ts` type. Used by health-service's clean-database fan-out. The interim
  `DELETE /api/database` facade is unchanged (kept for rollback). No schema change.

## 1.1.1
- Cycle 8 fix F1: ids are never reused. `migrate` restarts the identity of an empty table only while its next value is below `TA_ID_BASE` (the sequence
  is the persistent high-water mark; 1.1.0 restarted at the base whenever the table was empty). The scte35 event key (= Nats-Msg-Id = seed of the
  envelope id) now carries the creation time of the analyses row: `ts-analysis/<id>.<created_ms>/scte35/<i>`, stable across retries and reaper
  re-queues, unique even when an id repeats. Rows already stored keep their old-format keys. `claim()` returns `created_ms`. The done event key is unchanged.

## 1.1.0
- Migration cycle 8: `TA_DB_OWNERS` (JSON list of `{"name","url","table"}`, default `[]`). After legacy-core answered 200 for `DELETE /api/database` with
  `scope=all` (and after the service's own `DELETE FROM analyses`) the facade calls `POST <url>/v1/admin/purge` with
  `{"confirmation":"DELETE","scope":"all","before_ts":<request start>}` on every owner (10 s timeout) and adds the owner's count to `deleted.<table>`.
  Closes the "clean all leaves native SCTE-35 rows" gap of scte35-service. An owner failure answers 502
  `{"error":"<name> is unavailable; records were partly deleted, retry","deleted":{...}}`; the purge is idempotent. With the default `[]` the
  facade behaves exactly as 1.0.1.

## 1.0.1
- Fix (cycle 6 tester): `HEAD` on a forwarded id (`/api/analysis/<legacy id>[/psi.xml|psi.bin]`) answered `Content-Length: 0`; the monolith sends the
  size of the body it would send. The forward now relays the advertised `Content-Length` for HEAD (unit test `test_head_below_base_relays_the_advertised_length`).

## 1.0.0
- First extraction (migration cycle 6) of the transport-stream file analysis of the monolith (baseline `1eab3b9`, v0.14.0):
  `POST /api/analyze`, `GET /api/analyses`, `GET /api/analysis/{id}`, `GET /api/analysis/{id}/psi.xml|psi.bin` and the interim
  `DELETE /api/database` facade; same JSON shapes, status codes and error texts.
- Runs the **unmodified** `streamscope` code: `ApiHandler` is subclassed (`_psi_export`, `_send`, `_json`, `_request_json`,
  `_query`), `MonitorManager.resolve_media` is reused, and the worker calls `worker.run_job("analyze", ...)`. The report is stored as
  the `text` of `json.dumps(result)` (never `jsonb`), so key order is the legacy order.
- Analyses live in PostgreSQL database `analysis` (table `analyses`, also the queue; IDs start at 1,000,000 so they never collide with
  legacy-core's SQLite IDs). `GET /api/analyses` merges legacy-core's rows; detail, PSI and delete requests for IDs below the base are
  forwarded to legacy-core.
- Workers are one Kubernetes Job per claimed row (KEDA ScaledJob, max 4). Pod kill re-queues; a crashed worker is re-queued by the API reaper
  after 90 s without heartbeat, at most 3 attempts, then `failed` with the legacy text `Service restarted before analysis completed`.
- File SCTE-35 events and an `analysis.done` event are written to an outbox table in the same transaction as the report and published by the
  API pods to JetStream stream `EVENTS` (`si.v1.scte35.event`, `si.v1.analysis.done`) with `Nats-Msg-Id` deduplication.
- `/v1/analyses` subset for later cycles (`GET`, `GET /stats`, `POST`).
- Deliberate differences from the monolith: header `X-Served-By: ts-analysis` (and `X-SI-Upstream: legacy-core` on forwarded answers,
  `X-SI-Partial` on a degraded list); a `queued` row is shown as `running` with `progress` 0.0; database outage returns 503
  `{"error":"database unavailable"}`; `/healthz` and `/readyz`.
