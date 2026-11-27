# Cycle 7: legacy-bridge + alarm-service, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (the unmodified `streamscope` package). Parent plan: `docs/migration-plan.md`, cycle 7 and section 9.0. Patterns reused, with only the differences described here:
- `docs/design/cycle6-ts-analysis.md`: image recipe, `constraints.txt`, subclassing `ApiHandler`, outbox, `Nats-Msg-Id`, the `EVENTS` stream and `db-init.sh`.
- `docs/design/cycle4-media-inspector.md`: test harness, rollback script and Exact/PathPrefix precedence.

This cycle delivers **two independently deployable services**:
- **`legacy-bridge`**: tails legacy-core's SQLite read-only and publishes `si.v1.*` events. It has no database.
- **`alarm-service`**: owns PostgreSQL database `alarms`, consumes the events and serves every alarm URL.

Inputs checked for this design (2026-11-03, all read-only):
- `src/streamscope`:
  - `store.py`: 30-100 (schema, WAL), 100-172, 208-241, 313-352, 378-480 and 600-721.
  - `app.py`: 56-120, 150-235, 300-325, 436-500, 501-557, 736-748 and 780-795.
  - `monitor.py`: 1215-1233, 2035-2048 and 2195-2211.
  - `receiver.py`: 85-130 and 340-390.
  - `spreadsheets.py`: 120-161.
  - `static/app.js`: 438-450, 810-822, 1186-1262, 1540-1650, 2048-2072 and 5225-5262.
- Cluster: HTTPRoutes, pods and PVCs in `streaminsight-ingest` and `-data`, and the CNPG `Database` CRs.
- Staging gateway (GET only): `/api/alarms/facets`, `/api/alarms?limit=3`, `/api/alarms/summary`, `/api/status`.
- Production (192.0.2.159) was not touched. `chat.json` was not readable in this session, so the code is the only evidence of intent.

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| **Ack** | **There is no ack in the monolith.** The `alarms.acknowledged` column exists (`store.py:52`), but no code path writes it, no endpoint exists, and `app.js` has no ack control (grep of `src/`). alarm-service adds ack as a **new, service-only `/v1` API** and **does not write it through to legacy**. Legacy has no writer to keep consistent, and nothing reads ack state. Legacy responses keep the `acknowledged` field, filled from the service's own state (always 0 until someone uses `/v1`). | Writing through would mean writing to legacy-core's SQLite from a second process. That breaks the single-writer rule, the read-only mount and the "unmodified legacy" rule, and gains nothing, because legacy never reads the flag. The reverse direction (legacy to service) has nothing to carry. Section 4.5. |
| **xls/xlsx report** | **There is no xls/xlsx alarm report in the monolith.** `app.py:501` is `_alarm_report`, the JSON list/summary/timeline (the UI calls its summary table `#alarm-report`). `spreadsheets.py` only imports and exports *inputs* (`read_inputs`/`write_inputs`), which belongs to source-registry in cycle 11. The UI's "CSV" button builds a CSV in the browser from the list it already loaded (`app.js:2048-2072`). **Parity needs nothing.** An additive `GET /v1/alarms/report?format=xlsx\|xls\|csv` reuses the pinned `openpyxl`/`xlwt` in the `write_inputs` style. It is priority P2: built after the parity gates and not used by the UI. | Plan cycle 7 and the task brief assumed a report endpoint exists. It does not. Section 4.6. |
| How the bridge reads SQLite | **A separate pod on the same node mounts the `legacy-core-data` PVC `readOnly`** (the RWO local-path PV pins it to the legacy-core node). It opens `file:/var/lib/streamscope/streamscope.db?mode=ro` with a **fresh connection on every pass**, short read transactions and `PRAGMA query_only=1`. **`immutable=1` is never used.** A sidecar in legacy-core, `kubectl exec` and backup-API copies were rejected (section 2.1). | Since SQLite 3.22.0, a WAL database without write permission can be read "if the -shm and -wal files already exist and are readable" ([SQLite WAL, section 5](https://www.sqlite.org/wal.html)). In that mode the reader builds a "private heap-memory ersatz WAL-index" by recovery ([WAL file format, section 3](https://www.sqlite.org/walformat.html)). WAL readers must be on the same host ([SQLite WAL, section 1](https://www.sqlite.org/wal.html)), and same node, same kernel and same inode satisfy that. NFS is not involved. [single source: sqlite.org; behaviour under a live writer in this container setup is verified by spike T0 before coding] |
| Tail key | Tail by **`id` (= rowid, `INTEGER PRIMARY KEY`)** with a **`ts` guard**. The identity of a legacy row is **`(id, ts)`**. | Without AUTOINCREMENT, a new rowid is "one larger than the largest ROWID", and ids of deleted rows "might be reused" ([SQLite autoinc](https://www.sqlite.org/autoinc.html)). `clean_database(all)` (`store.py:378`) resets ids to 1. `delete_stream_history` can delete the current maximum. `ts` is `time.time()` at insert in the parent process (`store.py:218`; no caller passes `timestamp`), so `(id, ts)` tells a reused id apart. VACUUM keeps the ids of `alarms` and `scte35` (both have INTEGER PRIMARY KEY) but **may renumber `metrics`, `pid_metrics` and `srt_metrics`** ([SQLite VACUUM](https://www.sqlite.org/lang_vacuum.html)), and `clean_database` runs VACUUM even for `scope=analysis`. Section 6 lists the consequences for cycle 9. |
| Bridge state | NATS KV bucket **`SI_LEGACY_BRIDGE`**, key `alarms`: `{window_start_ts, cursor_id, cursor_ts}`, written with a revision check (CAS) after each pass's publish acks. | A pod restart resumes from the cursor. A crash between the PubAck and the KV write republishes the same `(id, ts)`, which is deduplicated by `Nats-Msg-Id` within 2 minutes and by the consumer's upsert in any case. |
| Deletions in legacy | **End-to-end anti-entropy**, driven by alarm-service. Every 60 s it sends its per-block digest (`count`, `sum(trunc(ts*1e6))` per 1,024 ids) to the bridge (NATS request-reply). The bridge compares it with SQLite and **publishes a `si.v1.alarm.sync` message per mismatched block** into the same stream, in order. The message carries the block's full current rows, and the service makes its rows in that block equal to it. | Legacy deletes alarms in `DELETE /api/database` with `scope=all` or `scope=stream`, both reachable through the cycle 6 facade or directly, and in `prune()` at shutdown (`app.py:795`). A rowid tail cannot see deletes. This covers every delete path, rowid reuse, and any message lost to a stream gap, with **no change to ts-analysis**. It costs nothing when nothing differs. Section 3.4. |
| Ordering and idempotency in alarm-service | **One ingest consumer** (Deployment `alarm-service-ingest`, 1 replica) reads `EVENTS` through a JetStream **ordered consumer from `last_seq + 1`**. `last_seq` is stored in PostgreSQL **in the same transaction** as the rows. Upsert `ON CONFLICT (id)`: same `ts` is a no-op (ack state kept); a different `ts` means legacy reused the id, so the row is replaced and its ack reset. | The DB-stored sequence gives effectively-once application and keeps `raised` and `sync` messages in stream order, which the sync semantics need. nats-py supports `ordered_consumer=True` with a `ConsumerConfig` carrying `opt_start_seq` ([nats.py `js/client.py`](https://github.com/nats-io/nats.py/blob/main/nats/src/nats/js/client.py)) [single source]. |
| Window | **No backfill.** At first start the bridge sets `window_start_ts = now` and `cursor = max(id)`. Only rows with `ts >= window_start_ts` are in scope, on both sides. | Plan 9.0 (user decision). The tester reads `window_start_ts` from `GET /status` on the bridge. |
| UI cutover | Deploy both services with the **route disabled** and run the gates. Enable the route only **after the 24 h soak passes**, so the UI's 24 h view has data. | Without a backfill, enabling the route at once would show an empty Alarms tab for older ranges. |
| Subjects | `si.v1.alarm.raised` (bridge now, probes from cycle 12), `si.v1.alarm.sync` (bridge only), `si.v1.alarm.recorded` and `si.v1.alarm.acked` (alarm-service). Resync is a core request-reply subject, **`si.v1.legacy.bridge.resync.alarms`, and is never in a stream**. The later tables (scte35, metrics, events) get their subjects and envelopes fixed now (section 6). The bridge tails **only `alarms` in cycle 7**. | One service per cycle. The tailer is generic (a table spec), so cycle 8 turns `scte35` on by values. |
| `EVENTS` stream | Add `si.v1.alarm.>`; `max_bytes` 256 MiB -> **768 MiB** (section 5). | Staging measured 2,166 P1 alarms in the last hour (about 0.6 alarms/s, about 52k/day), dominated by NO_SIGNAL (finding F1). |
| Database | Database **`alarms`**, role **`alarms`**, Secret `alarm-service-db` in `streaminsight-staging`. Text columns use `COLLATE "C"`. | Plan 6.1 names `alarms`. SQLite BINARY ordering (upper case before lower case: `NEWS1-...` before `apbio-...`, both present in staging) must be reproduced by facets and timeline ordering. |
| Namespaces | alarm-service (API and ingest) in **`streaminsight-staging`** (default AppArmor, no child processes, no PVC; plan 10.5). legacy-bridge in **`streaminsight-ingest`** (it needs the namespace-scoped `legacy-core-data` PVC), default AppArmor. | Plan 10.5. |

## 1. Scope: endpoints that move to alarm-service

General behaviour (as cycle 6 section 1):
- The handler **subclasses the baseline `ApiHandler`**. **`ApiHandler._alarm_report` is reused unbound and unchanged**: it only touches `self.manager.store.alarm_list/summary/timeline`. The facets and `/api/alarms` branches are copied verbatim.
- GET errors `KeyError/ValueError/OSError/JSONDecodeError/StopIteration` return 400 `{"error": str(exc)}`.
- HEAD behaves as GET.
- `X-Served-By: alarm-service` on every response.
- An unknown GET under `/api/alarms/` calls the baseline `self._static(path)`, so it returns the same `send_error(404)` HTML as legacy.
- POST and DELETE under `/api/alarms*` return 404 `{"error":"not found"}` (legacy `do_POST`/`do_DELETE` fall-through).
- A database error returns 503 `{"error":"database unavailable"}`, or, with `AL_LEGACY_FALLBACK=true` (default until cycle 16), the same request is forwarded to legacy-core and the response relayed with `X-SI-Upstream: legacy-core`.

| Method + path | Legacy code | UI caller | Parameters (legacy parsing, verbatim) |
|---|---|---|---|
| `GET /api/alarms/list` | `_alarm_report("list")`, `store.alarm_list` (`store.py:639`) | `app.js:1603` (`limit=2000&` + filters, every 5 s while live), `app.js:445` (detail: `stream_id`, `minutes=15`, `limit=50`) | `until` (float, default now), `since` (float, default `until - 60*minutes`, `minutes` default 15), `stream_id`, `stream_ids` (csv), `code`, `codes` (csv), `priority` (int), `priorities` (csv int), `pid` (int), `limit` = `min(int(limit or 2000), 10000)`; `since >= until` gives `time range is empty` |
| `GET /api/alarms/summary` | `store.alarm_summary` (`store.py:648`) | `app.js:1601` | same filters; returns `{"since","until","rows"}` |
| `GET /api/alarms/timeline` | `store.alarm_timeline` (`store.py:659`) | `app.js:1602` | same filters + `buckets` (int, default 120) -> `bucket_s` from the `nice` list; `{"since","until","bucket_s","rows"}` |
| `GET /api/alarms/facets[?since=]` | `store.alarm_facets` (`store.py:678`) | `app.js:1553` (every 5 s on the Alarms view), `app.js:816` (input editor code list) | `float(since) if since else None`, then `since or 0`; `p1_last_hour` uses `time.time() - 3600` |
| `GET /api/alarms[?stream_id=&since=&limit=]` | `store.rows("alarms")` (`store.py:446`) | not called by the UI; kept for parity (Appendix A) | `since = float(q["since"]) if "since" in q`; `if since:` falsy; `limit = min(int(limit or 500), 5000)`; `ORDER BY ts DESC` |

**Response shapes** (JSON compact, `separators=(",",":")`, `Cache-Control: no-store`):
- list and `/api/alarms` rows have keys in exactly this order: `id, ts, stream_id, priority, code, message, pid, value, acknowledged` (legacy `SELECT *`). `id` is the legacy rowid, which is why the service stores it as its primary key.
- summary rows: `stream_id, code, pid, priority, count, first_ts, last_ts, last_message`.
- timeline rows: `t, stream_id, code, priority, count`.
- facets: `{"codes":[{code,priority,count}],"streams":[{stream_id,count}],"pids":[{pid,count}],"p1_last_hour":n}`.

**UI expectations** (no change to `app.js`):
- The SPA calls `refresh()` every 5 s (`app.js:5257`). On the Alarms view it reloads facets + summary + timeline + list when "auto" is on and the range is "last"; otherwise only facets (`app.js:5238-5242`).
- So the UI shows a new alarm at most about 5 s after it is visible in the API. The **"< 3 s" acceptance is measured at the API**: from the legacy insert (`ts`) to the row being returned by alarm-service.
- The CSV export stays client-side.
- The 24 h summary costs about 0.7 s on legacy today (measured through the gateway). alarm-service must not be slower (section 8.10).

### 1.1 Query translation (load-bearing for "identical JSON")

The `_alarm_where` clauses and value types are copied (`store.py:616-637`). The differences between PostgreSQL and SQLite that the store must neutralise:

| Legacy SQLite | alarm-service PostgreSQL | Why |
|---|---|---|
| BINARY collation on `stream_id`, `code` | columns `text COLLATE "C"` | byte order: upper case before lower case |
| `CAST((ts-?)/? AS INTEGER)` | `trunc((ts - %s) / %s)::bigint` | PostgreSQL's `::integer` rounds; SQLite truncates. `ts >= since`, so the value is never negative |
| timeline `GROUP BY b, stream_id, code ORDER BY b` (in practice SQLite's sorter emits the groups in key order) | `ORDER BY b, stream_id, code` | PostgreSQL may hash-aggregate. **[inferred]** The tester's byte-equal check (8.3) confirms the legacy tie order; if it differs, the coder pins the observed order |
| summary `ORDER BY priority, count DESC` (alias of `MIN(priority)`) | `ORDER BY priority, count DESC, stream_id, code, pid NULLS FIRST` | stable ties, as above **[inferred]** |
| summary `last_message`: subquery `b.pid IS a.pid ORDER BY ts DESC LIMIT 1`, **not limited to the window or the filters** | the same correlated subquery with `IS NOT DISTINCT FROM` and no window | parity quirk: the last message of all time for that (stream, code, pid) |
| facets `ORDER BY priority, code` / `stream_id` / `pid` | the same, with C collation | |
| `LIMIT ?` with `-1` (no limit) | `LIMIT NULL` for a negative limit; `LIMIT 0` returns `[]` | as cycle 6 |
| `REAL` -> Python float, `INTEGER` -> int | `double precision`, `integer`; `count(*)` bigint -> int | `json.dumps` of the same doubles gives the same bytes. The bridge carries `ts` and `value` as JSON numbers (`repr` round-trips exactly) |
| `t = since + b*bucket` (Python) | computed in Python the same way | same float arithmetic |

`StoreAdapter` exposes `alarm_list`, `alarm_summary`, `alarm_timeline`, `alarm_facets` and `rows("alarms", ...)`, all returning legacy-shaped dicts. Tests that pin the copies:
- `test_handlers_match_legacy`: the baseline `ApiHandler` with a real baseline `Store` on a temporary SQLite, against the service handler on a PostgreSQL scratch schema (or a fake store running the same SQL) loaded with the same rows. The request matrix covers every parameter above, the errors, empty ranges, mixed-case stream ids, NULL pids, equal-count ties and `limit` -1/0/99999. Status and body must be equal.

## 2. legacy-bridge

### 2.1 How the pod reads the file: options

| Option | Verdict |
|---|---|
| **A. Separate pod, same node, PVC mounted `readOnly`, `mode=ro`** | **Chosen.** This is the pattern proven by cycles 3 and 6 (`legacy-core-data` mounted read-only). legacy-core's pod spec is not touched, so the bridge deploys and rolls back on its own. The kernel and the filesystem are the same as legacy-core's, so the -shm mmap and the POSIX locks behave as for two processes on one host. Safety comes from both the mount and `mode=ro`. |
| B. Sidecar in the legacy-core pod | Rejected: every bridge rollout would restart legacy-core (`Recreate`), dropping all 13 inputs. That breaks independent deployability. |
| C. `kubectl exec sqlite3` into legacy-core | Rejected: it needs `pods/exec` RBAC, the image has no `sqlite3` CLI, and it is fragile. |
| D. SQLite backup API copy, then read the copy | Rejected: the backup still has to open the live file (the same read-only question), and it copies the whole database (production 2.6 GB) to get a few rows per second. |
| E. Poll legacy HTTP `GET /api/alarms?since=&limit=5000` | **Fallback only.** It returns `id` and every column, and it is portable. But `ts>=?` has no ts-only index (`alarms_stream_ts` is `(stream_id, ts)`), so each poll scans the table **under legacy's global Python lock**, which also serialises metric inserts. Used only if spike T0 fails, with the same envelopes. |

Further fallback if T0 shows read-only `-shm` problems: the same pod with a read-write mount, running as uid 0, still with `mode=ro`. It is then an ordinary second WAL reader with a shared wal-index, the most common SQLite multi-process setup, but without the mount-level protection. That needs the user's approval because it is a weaker safety posture.

Rules (all in code and tested):
- Never `immutable=1`, never `PRAGMA journal_mode`, never a write.
- `busy_timeout=2000`.
- One read transaction per pass: the tail takes milliseconds; a resync digest takes about 0.3-0.5 s at staging size (section 3.4).
- The connection is closed after each pass, so the bridge never holds a SHARED lock between passes. That lets legacy's last close checkpoint and delete the WAL normally ([SQLite WAL, section 6](https://www.sqlite.org/wal.html)).
- **Long read transactions would starve legacy's checkpoints** ("the WAL file will grow without bound", same page). The pass-duration limit and the per-pass connection rule exist for that. The bridge exports `bridge_read_txn_seconds`.
- If legacy-core is stopped, its last close deletes `-wal` and `-shm`. A read-only reader then cannot open the file (the -shm and -wal files must exist, [SQLite WAL, section 5](https://www.sqlite.org/wal.html)). The bridge logs `legacy.db_unavailable`, retries every 2 s and stays alive. No alarms are generated while legacy is down.
- Side effect on legacy, accepted: `clean_database` runs `wal_checkpoint(TRUNCATE)` (`store.py:412`), which can return "deferred" if it lands inside a bridge pass. Legacy then answers with its existing warning text `records deleted; WAL truncation deferred because the database is busy`. Records are deleted either way.

**Spike T0 (tester, before the coder starts the bridge loop; read-only on legacy)**: see section 8.1.

### 2.2 Pass loop (every `BRIDGE_POLL_S` = 0.5 s)

```
state = kv.get("alarms") or first_start()      # first_start: window_start_ts=now, cursor=(max(id), its ts); kv.create (CAS)
loop:
  open ro connection; BEGIN
  guard  = SELECT ts FROM alarms WHERE id = :cursor_id          (skipped while cursor_id = 0)
  if guard missing or guard.ts != cursor_ts:                    # tail deleted / id reused (clean-all, stream delete)
      rows = SELECT <cols> FROM alarms WHERE ts >= :cursor_ts - 5 ORDER BY id      # rare full scan
      log bridge.tail_reset; metric bridge_tail_resets_total += 1
  else:
      rows = SELECT <cols> FROM alarms WHERE id > :cursor_id ORDER BY id LIMIT 1000   # repeated up to 5,000 rows per pass
  pending_resync = take_resync_request()                        # section 3.4 (at most one per pass)
  syncs = build_syncs(pending_resync) if pending_resync else []   # in the SAME read transaction
  COMMIT; close
  msgs = [raised(r) for r in rows if r.ts >= window_start_ts] + syncs
  publish msgs in order (async publish, then await every PubAck; one NATS connection)
  on any publish error: drop the pass (no KV write) and retry next pass from the old cursor
  new cursor = (max id in rows, its ts) if rows else unchanged; after a tail reset: (max(id) of the snapshot, its ts)
  kv.update("alarms", state, last=revision)     # CAS; a revision conflict means a second bridge: exit 1
```

`<cols>` = `id, ts, stream_id, priority, code, message, pid, value, acknowledged`.

- **Restart safety**: the cursor advances only after every message of the pass is acked.
  - A crash after the acks and before the KV write republishes the same rows with the same `Nats-Msg-Id` (deduplicated if within the 2 minute window, [NATS headers](https://docs.nats.io/reference/jetstream/api/headers)). Beyond the window, the consumer's `(id, ts)` upsert is a no-op.
  - A tail reset republishes up to 5 s of rows; they are no-ops for the same reason.
- **Catch-up**: after an outage the loop drains up to 5,000 rows per pass (10,000 rows/s), far above the staging rate of about 0.6/s.
- **Latency budget** (target well under 3 s): poll interval at most 0.5 s, SQLite read about 1 ms, PubAck a few ms, ordered-consumer push plus PostgreSQL commit about 5-20 ms, API query. Expected p99 under 1 s. The bridge stamps `data.bridged_at`, alarm-service stores `received_at`, and the tester measures both (8.5).
- A wall-clock step on the node can make `ts` non-monotonic. The tail does not depend on `ts` order (it uses `id`), only the reset rescan does (5 s margin), and anti-entropy covers the rest.

### 2.3 Configuration (env `BRIDGE_*`)

| Var | Default | Notes |
|---|---|---|
| `BRIDGE_DB` | `/var/lib/streamscope/streamscope.db` | opened as `file:<path>?mode=ro` |
| `BRIDGE_TABLES` | `alarms` | cycle 8 adds `scte35` (same machinery); metrics tables are handled differently (section 6) |
| `BRIDGE_NATS_URL` | `nats://nats.streaminsight-data.svc:4222` | |
| `BRIDGE_KV_BUCKET` | `SI_LEGACY_BRIDGE` | created by the platform bootstrap (section 5) |
| `BRIDGE_POLL_S` / `BRIDGE_BATCH` / `BRIDGE_MAX_ROWS_PER_PASS` | `0.5` / `1000` / `5000` | |
| `BRIDGE_START` | `latest` | `earliest` would publish legacy-core's whole staging table. **Not used**: plan 9.0 says no backfill; it needs the user's OK |
| `BRIDGE_BLOCK` | `1024` | ids per sync block; a block message is split in two when it exceeds 900 KB (NATS default `max_payload` is 1 MB) |
| `BRIDGE_VERSION` | from `VERSION` | `producer` field |
| `BRIDGE_TEST_EXIT_AFTER_PUBLISH` | unset | **test-only fault injection**: exit 137 after the PubAcks and before the KV write (proves the restart path, 8.6) |

HTTP on 8080:
- `GET /healthz`: the loop made progress within 30 s, even if the pass failed.
- `GET /readyz`: the last pass succeeded within 30 s. This is informational; no traffic depends on it.
- `GET /status`: `{window_start_ts, cursor_id, cursor_ts, legacy_max_id, lag_s, last_pass_at, published_total, sync_published_total, tail_resets_total, last_error}`.
- `GET /metrics`: Prometheus text format.

### 2.4 Envelopes (plan 4.4)

`si.v1.alarm.raised`: one message per legacy row.

```json
{"schema":"si.alarm.raised","v":1,
 "id":"<uuid5(NAMESPACE_URL,'legacy-core/alarms/<id>/<repr(ts)>')>","ts":<row ts>,"source_id":"<stream_id>",
 "producer":"legacy-bridge@1.0.0",
 "data":{"origin":"legacy","legacy_id":<id>,"priority":<int>,"code":"<code>","message":"<message>",
         "pid":<int|null>,"value":<float|null>,"acknowledged":<int>,"shadow":false,"bridged_at":<float>}}
```

- Header: `Nats-Msg-Id: legacy-core/alarms/<id>/<repr(ts)>`.
- The probe producer (cycle 12) uses the same schema without `legacy_id`. Its `id` is the probe's UUID, and alarm-service assigns a native id (section 4.2).

`si.v1.alarm.sync`: the bridge's answer to a resync, one message per mismatched id block.

```json
{"schema":"si.alarm.sync","v":1,"id":"<uuid4>","ts":<read time>,"source_id":"legacy-core","producer":"legacy-bridge@1.0.0",
 "data":{"origin":"legacy","request_id":"<from the request>","window_start_ts":<f>,"floor_ts":<f>,"upto_id":<int>,
         "from_id":<a>,"to_id":<b>,
         "rows":[[id,ts,stream_id,priority,code,message,pid,value,acknowledged], ...]}}
```

**Semantics**: after applying it, alarm-service's legacy rows with `from_id <= id <= min(to_id, upto_id)` and `ts >= floor_ts` are exactly `rows`. Rows that are missing or have a different `ts` are upserted, and rows that are absent are deleted. Contiguous empty blocks are merged into one message with `rows: []`. Header `Nats-Msg-Id: legacy-core/alarms/sync/<request_id>/<from_id>`.

Schemas: `services/legacy-bridge/api/events/alarm.raised.schema.json`, `alarm.sync.schema.json`, `resync.request.schema.json`.

## 3. alarm-service

### 3.1 Structure

```
services/alarm-service/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh (as ts-analysis), pyproject.toml
  constraints.txt            copy of services/ts-analysis/constraints.txt (legacy freeze + psycopg 3.2.13 + nats-py 2.16.0)
  src/alarm_service/
    __main__.py              python -m alarm_service api | ingest | migrate
    config.py store.py adapters.py api.py ingest.py antientropy.py outbox.py report.py legacy.py log.py
  api/openapi.yaml           legacy paths + /v1 (section 4)
  api/events/alarm.recorded.schema.json, alarm.acked.schema.json
  tests/
services/legacy-bridge/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, pyproject.toml, constraints.txt (nats-py 2.16.0 only)
  src/legacy_bridge/  __main__.py config.py tailer.py tables.py envelopes.py resync.py state.py http.py log.py
  api/events/*.schema.json   tests/
deploy/alarm-service/        Helm chart (api Deployment, ingest Deployment, HPA, PDB, Service, HTTPRoute, migrate hook Job) + db-init.sh
deploy/legacy-bridge/        Helm chart (Deployment, Service)
tests/cycle7/                tester scripts (section 8)
```

Images:
- Both images use the same `si-media-base@sha256:653a128d...` base as ts-analysis. It is already on the node, Python is 3.12.16, and no new base image has to be mirrored.
- alarm-service installs the baseline `streamscope` package (for `ApiHandler`); legacy-bridge needs only the stdlib `sqlite3` and `nats-py`.
- Both run as uid 10001 with `readOnlyRootFilesystem`. Tags `1.0.0-<sha7>`.
- The tester records `sqlite3.sqlite_version` in the bridge image; it must be at least 3.22.0.

### 3.2 Data (database `alarms`, owner role `alarms`)

```sql
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS alarms (
  id           bigint PRIMARY KEY,                  -- legacy rowid (origin legacy) or nextval('alarms_native_id') (origin probe, cycle 12)
  ts           double precision NOT NULL,
  stream_id    text COLLATE "C" NOT NULL,
  priority     integer NOT NULL,
  code         text COLLATE "C" NOT NULL,
  message      text NOT NULL,
  pid          integer,
  value        double precision,
  acknowledged integer NOT NULL DEFAULT 0,          -- legacy-shaped flag, service-owned
  acked_at     timestamptz, acked_by text,
  origin       text NOT NULL CHECK (origin IN ('legacy','probe')),
  event_id     uuid UNIQUE,                         -- envelope id (dedup for probe events)
  src_seq      bigint NOT NULL,                     -- EVENTS stream sequence that last wrote the row
  received_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE SEQUENCE IF NOT EXISTS alarms_native_id START 1000000000;   -- AL_ID_BASE; legacy ids stay far below (staging about 28k/day)
CREATE INDEX IF NOT EXISTS alarms_ts         ON alarms (ts);
CREATE INDEX IF NOT EXISTS alarms_stream_ts  ON alarms (stream_id, ts);
CREATE INDEX IF NOT EXISTS alarms_code_ts    ON alarms (code, ts);
CREATE INDEX IF NOT EXISTS alarms_prio_ts    ON alarms (priority, ts);
CREATE INDEX IF NOT EXISTS alarms_pid_ts     ON alarms (pid, ts) WHERE pid IS NOT NULL;
CREATE INDEX IF NOT EXISTS alarms_last_msg   ON alarms (stream_id, code, pid, ts DESC);   -- summary last_message subquery
CREATE TABLE IF NOT EXISTS ingest_state (stream text PRIMARY KEY, last_seq bigint NOT NULL, updated timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL);       -- window_start_ts, last digest result
CREATE TABLE IF NOT EXISTS outbox (id bigserial PRIMARY KEY, subject text NOT NULL, msg_id text NOT NULL UNIQUE,
  payload text NOT NULL, created timestamptz NOT NULL DEFAULT now(), attempts int NOT NULL DEFAULT 0);
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
```

- Size: staging about 52k rows/day × 30 days ≈ 1.6 M rows × about 250 B including indexes ≈ **400 MB**. That is about 7x plan 6.4's per-source estimate, because the 6 multicast inputs raise NO_SIGNAL every 10 s (F1). It fits the root-disk budget. Above about 10 M rows (hundreds of sources), switch to daily partitions with partition drops (expand step, cycle 12 or 14).
- Retention: hourly `DELETE FROM alarms WHERE ts < now_epoch - AL_RETENTION_DAYS*86400` under `pg_try_advisory_lock(hashtext('alarm-service:prune'))`. `AL_RETENTION_DAYS` = 30 = `/api/status.retention_days`. Legacy prunes only at shutdown, so rows older than 30 days may remain in legacy. They are outside every parity window, and anti-entropy uses the same floor.
- Ownership: alarm-service alone owns `alarms`. It never reads legacy's SQLite. It reads legacy only through bridge events, and over HTTP for the DB-down fallback.
- Migration at cutover: none (plan 6.2).

### 3.3 Ingest (`python -m alarm_service ingest`, Deployment `alarm-service-ingest`, 1 replica)

1. Startup:
   - Read `last_seq` (`ingest_state` row `EVENTS`, created as 0).
   - Read the stream state. If `last_seq > stream.last_seq` (the stream was recreated), log `ingest.stream_reset`, set `last_seq = first_seq - 1`, and trigger a resync (3.4).
   - Subscribe with an ordered consumer: `filter_subject = si.v1.alarm.>`, `deliver_policy = by_start_sequence`, `opt_start_seq = last_seq + 1`.
   - If the first delivered sequence is greater than `last_seq + 1` (messages were evicted by limits while the service was down), log `ingest.gap` and trigger a resync.
2. Batch: take up to 500 messages or 50 ms, whichever comes first. One transaction:
   - `SELECT last_seq FROM ingest_state WHERE stream='EVENTS' FOR UPDATE`. This serialises two ingest pods during a rolling update; the newer one waits.
   - Skip every message with `seq <= last_seq`.
   - Skip subjects `recorded` and `acked` (published by this service).
   - **raised, origin legacy**: skip if `ts < window/retention floor`; otherwise:
     ```sql
     INSERT INTO alarms (id, ts, stream_id, priority, code, message, pid, value, acknowledged, origin, event_id, src_seq)
     VALUES (...legacy_id..., 0, 'legacy', <id>, <seq>)
     ON CONFLICT (id) DO UPDATE SET ts=excluded.ts, stream_id=excluded.stream_id, priority=excluded.priority, code=excluded.code,
        message=excluded.message, pid=excluded.pid, value=excluded.value, event_id=excluded.event_id, src_seq=excluded.src_seq,
        acknowledged=0, acked_at=NULL, acked_by=NULL, received_at=clock_timestamp()
     WHERE alarms.ts IS DISTINCT FROM excluded.ts          -- same (id, ts): no-op, ack kept; different ts: legacy reused the id
     RETURNING id, (xmax = 0) AS inserted
     ```
   - **raised, origin probe** (cycle 12; implemented now and unit-tested only): `INSERT ... (id = nextval('alarms_native_id')) ON CONFLICT (event_id) DO NOTHING`. Shadow events (`data.shadow = true`) are counted in a metric and never stored (plan cycle 12).
   - **sync**: upsert each row as above, then `DELETE FROM alarms WHERE origin='legacy' AND id BETWEEN from_id AND least(to_id, upto_id) AND ts >= floor_ts AND id <> ALL(<ids in rows>)`. Record counts (`sync_upserted`, `sync_deleted`) in the log and metrics.
   - For each inserted or replaced row, when `AL_PUBLISH_RECORDED=true` (default **false** until cycle 10, which halves the stream volume now), add an outbox row `si.v1.alarm.recorded`.
   - `UPDATE ingest_state SET last_seq = <max seq of the batch>`; COMMIT.
3. On a DB error: roll back, close the subscription, back off up to 30 s, and resubscribe from the stored `last_seq + 1`. Nothing is acked to NATS (ordered consumers use `AckPolicy.NONE`), so the DB is the only cursor.
4. Metrics: `ingest_lag_messages` (stream `last_seq` for `si.v1.alarm.>` minus `last_seq`), `ingest_lag_seconds` (now minus the `ts` of the last applied message), `ingest_received_minus_ts_seconds` histogram, `sync_upserted_total`, `sync_deleted_total`.
5. `/healthz` checks loop progress within 30 s. `/readyz` checks the DB and the subscription.

Ordering is required because a `sync` describes legacy at its read time, which is after the `raised` messages before it in the stream. A single ordered consumer applies them in stream order, and the `last_seq` check makes redelivery and overlap harmless. Two ingest pods during a rolling update are serialised by the `FOR UPDATE` row lock, so `RollingUpdate maxSurge 1 / maxUnavailable 0` is safe.

### 3.4 Anti-entropy (end-to-end deletion and gap repair)

- Runs in the ingest pod every `AL_ANTI_ENTROPY_S` = 60 s, and immediately on `ingest.gap`, `ingest.stream_reset` or `POST /v1/admin/resync`. It runs only when `ingest_lag_messages` is below 100, so it never compares against a known backlog.
- **Service side** (one read query):
  ```sql
  SELECT id/1024 AS b, count(*), sum(trunc(ts*1000000)::bigint)
  FROM alarms
  WHERE origin='legacy' AND ts >= :floor
  GROUP BY b
  ```
  `floor = max(window_start_ts, now - retention)`. `upto_id = max(id)` over legacy rows. `applied_seq = last_seq`.
- **Request**: core NATS request `si.v1.legacy.bridge.resync.alarms` with `{request_id, floor_ts, upto_id, applied_seq, digest: {b: [count, sum]}}`. Staging at 30 days is about 1,600 blocks, about 50 KB. Timeout 5 s. The bridge replies `{"accepted": true, "window_start_ts": ...}` and queues the request for its next pass.
- **Bridge side**, in its next pass's read transaction:
  ```sql
  SELECT id/1024, count(*), sum(CAST(ts*1000000 AS INTEGER))
  FROM alarms
  WHERE ts >= :floor AND id <= :upto
  GROUP BY 1
  ```
  - SQLite `CAST(real AS INTEGER)` truncates and PostgreSQL `trunc()` truncates, so the digests match bit for bit. Partial sums stay below 2^63.
  - For every block that differs, including blocks present on only one side, it reads the block's rows and publishes a `sync` message (2.4) **after that pass's `raised` messages**.
- **False positives are harmless**: a row in flight (published after `applied_seq`, not yet applied) can make a block differ. The resulting `sync` reflects legacy at a later read, is applied after that row, and is correct. In steady state the digests match, because new rows have `id > upto_id`, so nothing is published.
- **Cost**: at staging size (up to 1.6 M rows), one grouped scan per minute on each side. That is about 0.3-0.5 s of SQLite read time (estimate; the T0 spike measures it, `bridge_read_txn_seconds`) and a similar PostgreSQL index scan. If T0 shows more than 1 s, raise the period to 300 s; deletions are then mirrored within about 5 minutes.
- **What it repairs**:
  - `DELETE /api/database` with `scope=all` or `scope=stream` (through ts-analysis's cycle 6 facade or directly on legacy-core);
  - legacy's shutdown `prune`;
  - rowid reuse below the cursor;
  - lost messages (stream gap or eviction).

  Convergence: at most about 2 × 60 s after the delete.
- **Gauge `antientropy_mismatched_blocks`**: 0 in steady state. The tester alarms on a value above 0 that persists for more than 3 periods.

The repair is driven by alarm-service: the bridge keeps no model of the service. That puts the check where the result has to be correct, and it covers the bridge, NATS and the ingest together.

## 4. `/v1` API (additive; `api/openapi.yaml`)

### 4.1 Read endpoints
- `GET /v1/alarms`: same filters as the legacy list, plus:
  - `acknowledged=0|1`;
  - `origin`;
  - `limit` (at most 10,000);
  - `before_id` (keyset paging).

  Returns `{"items":[...legacy row shape + "origin"], "next_before_id": n|null}`.
- `GET /v1/alarms/summary`, `/v1/alarms/timeline`, `/v1/alarms/facets`: the legacy shapes.
- `GET /v1/alarms/stats` returns `{rows, legacy_rows, window_start_ts, last_seq, stream_last_seq, ingest_lag_s, last_antientropy_at, mismatched_blocks}`. Used by the tester and by health-service (cycle 15).

### 4.2 IDs
Legacy rows keep the legacy rowid, so `GET /api/alarms/list` is byte-equal to legacy. Native (probe) rows start at `AL_ID_BASE` = 1,000,000,000. That is the cycle 6 ID-space pattern; staging legacy ids are at about 28k and grow about 50k/day.

### 4.3 Maintenance
- `POST /v1/admin/resync` triggers anti-entropy now.
- `POST /v1/admin/purge {scope: "all"|"stream", stream_id?, before_ts?}` deletes **native rows**. Legacy rows come back from anti-entropy unless legacy deleted them too: the bridge mirrors legacy. This is the health-service fan-out target from cycle 15 (plan 4.3).

### 4.4 Errors
Strict JSON validation; 400 `{"error": "..."}`.

### 4.5 Ack
- `POST /v1/alarms/ack`, body `{"ids":[...]}`, or `{"filter":{<list filters>}, "until": <float>}` (the filter must include `until`, so a bulk ack never touches alarms raised after the click). Optional `"by": "<text>"`; there is no authentication (plan 12.1).
- Sets `acknowledged=1, acked_at=now(), acked_by`. Returns `{"acknowledged": <count newly acked>}`.
- Publishes `si.v1.alarm.acked` `{ids or filter, by}` through the outbox (always on; rare).
- `POST /v1/alarms/unack` is the inverse.
- **Interaction with legacy, which keeps generating alarms**:
  - The bridge's upsert never touches the ack columns for an unchanged `(id, ts)`.
  - A reused id (new `ts`) resets ack, because it is a different alarm.
  - Nothing is written to legacy. The legacy UI cannot see ack (no control exists).
  - `acknowledged` in `/api/alarms*` responses is the service's value: 0 for every row until `/v1` is used. The parity gates run without acks; the tester's ack test runs after the parity windows (8.9).

### 4.6 Report (P2)
`GET /v1/alarms/report?format=xlsx|xls|csv&<list filters>&limit=`:
- Sheet `Alarms` has the UI CSV columns `time, priority, input, alarm, pid, message, value` (time as an ISO-8601 UTC string, as `app.js:2055`). Sheet `Summary` has the summary rows.
- xls is capped at 65,535 rows (`too many rows for xls; use xlsx`). xlsx and csv are capped at 200,000 rows.
- `Content-Disposition: attachment; filename="streaminsight-alarms-<since>-<until>.<ext>"`.
- Written with `openpyxl`/`xlwt` in the style of `spreadsheets.write_inputs` (frozen header, auto-filter).
- Unit test: read back with `openpyxl`/`xlrd`.

## 5. NATS and platform changes

Volume estimate:
- `raised`: about 0.6 alarms/s × about 600 B ≈ 31 MB/day.
- `recorded` (from cycle 10): about the same again.
- `sync`: near zero in steady state.
- At 7 days with `recorded` on: about 440 MB.

Hence `EVENTS` `max_bytes` 768 MiB. JetStream total: `TELEMETRY` 2 GiB + `EVENTS` 768 MiB + KV 16 MiB ≈ 2.77 GiB, below `maxSize: 3Gi` (`deploy/platform/nats/values.yaml`). The server rejects stream configurations whose limits exceed the store **[unverified; the tester checks that `stream edit` succeeds]**.

Subjects added to `EVENTS`: `si.v1.alarm.>` only. **Not** `si.v1.legacy.>`: the resync subject is request-reply, and a stream on it would answer with a PubAck (cycle 6 rule).

KV bucket `SI_LEGACY_BRIDGE`: history 1, file storage, 1 replica, 16 MiB. Its backing stream `KV_SI_LEGACY_BRIDGE` (subjects `$KV.SI_LEGACY_BRIDGE.>`) overlaps no other stream.

## 6. Subjects reserved for later tables (decided now; the bridge tails only `alarms` in cycle 7)

| Legacy table | Subject(s) | Stream | Cycle | Cursor / identity | Notes |
|---|---|---|---|---|---|
| `alarms` | `si.v1.alarm.raised`, `si.v1.alarm.sync` | EVENTS | **7** | `id` (INTEGER PK) + `ts` guard; anti-entropy | this document |
| `scte35` | `si.v1.scte35.event` (the same subject ts-analysis uses) + `si.v1.scte35.sync` | EVENTS (`si.v1.scte35.>` already present) | 8 | `id` (INTEGER PK) + `ts`, the same machinery; `Nats-Msg-Id: legacy-core/scte35/<id>/<repr(ts)>` | envelope `data = {"origin": "live" or "file" (stream_id starts with `file:`), "legacy_id", "analysis_id": null, "path": null, "event": json.loads(row.data)}`, `ts` = row `ts`, `source_id` = row `stream_id`. Cycle 8 derives `command/event_id/pts_time` from `event` as `Store.scte35` does. Legacy auto-analysis rows (`file:`) come only from the bridge; service analyses come only from ts-analysis, so there are no duplicates |
| `metrics` | `si.v1.telemetry.sample` (cycle 9 may add a partition token) | TELEMETRY | 9 | **`ts`-based, not rowid**: no INTEGER PK, and `clean_database` VACUUM renumbers rowids ([SQLite VACUUM](https://www.sqlite.org/lang_vacuum.html)). Natural key `(stream_id, ts)` | about 13 rows/s; `Nats-Msg-Id: legacy-core/metrics/<stream_id>/<repr(ts)>` |
| `pid_metrics` | `si.v1.telemetry.pid` | TELEMETRY | 9 | `ts`-based; one message per `(stream_id, ts)` with `{pid: bitrate}` | natural key `(stream_id, ts, pid)` |
| `srt_metrics` | `si.v1.telemetry.srt` | TELEMETRY | 9 | **closed minutes only** (`ts < floor(now/60)*60 - 60`): the current minute's row is updated in place (`ON CONFLICT ... DO UPDATE`, `store.py:157`) | key `(stream_id, ts)` |
| `events` (health) | `si.v1.health.event` | EVENTS (add `si.v1.health.>` in cycle 15) | 15 | `id` (INTEGER PK) + `ts` | |
| `/api/status` (not a table) | KV `SOURCE_STATE` | KV | 10 | HTTP poll every 2 s | plan cycle 10 |
| `analyses`, `capture_meta`, `host_metrics` | not bridged | | | | ts-analysis and media-catalog merge over HTTP; node-agent replaces the host sampler |

## 7. Placement, resources and routes

| Object | Namespace | Spec |
|---|---|---|
| Deployment `legacy-bridge` | `streaminsight-ingest` | replicas 1, **`strategy: Recreate`** (singleton; a second instance would only duplicate publishes, which are deduplicated, but its KV CAS conflict exits it anyway). Requests `50m/128Mi`, memory limit `512Mi` (a resync reads at most one block at a time). Volume `legacy-core-data` **`readOnly: true`** at `/var/lib/streamscope`; the RWO local-path PV's node affinity places the pod on the legacy-core node. uid 10001, drop ALL, read-only root filesystem, **default AppArmor**. Liveness `/healthz`, `terminationGracePeriodSeconds: 10` (SIGTERM finishes the current pass). No HPA: one tailer per legacy database is inherent |
| Service `legacy-bridge` | `streaminsight-ingest` | ClusterIP 80 -> 8080 (`/status`, `/metrics`; tester only; no route) |
| Deployment `alarm-service-api` | `streaminsight-staging` | 2 replicas, `maxUnavailable 0 / maxSurge 1`, preStop 5 s, grace 30 s. Requests `200m/256Mi`, memory limit `768Mi` (a 10,000-row list is about 2.5 MB of JSON plus the rows). PDB `minAvailable: 1` |
| HPA `alarm-service-api` | | min 2, max 6, CPU `averageUtilization: 70`. Load is UI polling: about 4 requests per 5 s per open Alarms tab, and each costs a DB query |
| Deployment `alarm-service-ingest` | `streaminsight-staging` | 1 replica, RollingUpdate `maxSurge 1 / maxUnavailable 0` (safe, 3.3). Requests `50m/128Mi`, limit `512Mi`. **Not autoscaled**: ordered application needs one consumer (scaling note below) |
| Job `alarm-service-migrate` | `streaminsight-staging` | pre-install/pre-upgrade hook, `python -m alarm_service migrate` (idempotent) |
| Service `alarm-service-api` | `streaminsight-staging` | ClusterIP 80 -> 8080 |
| Total requests | | about 0.5 CPU / 0.8 GiB, next to 7.8 CPU / 10.7 GiB already requested on 88 CPU / 61 GiB |

**Scaling past legacy (cycle 12 onwards, thousands of sources)**:
- One ingest consumer applying batched upserts handles thousands of alarms/s. Staging runs at 0.6/s; 1,000 sources at the staging per-source rate would be about 50/s.
- Past that, cycle 12 adds a partition token, `si.v1.alarm.raised.<p>` with `p = hash(source_id) % N`. Each of N ingest replicas runs an ordered consumer on its partition with its own `ingest_state` row.
- Legacy `sync` messages stay on one partition. Probe alarms need no cross-source order.
- KEDA is not used: the ingest's load is not bursty enough to need scale-from-zero. API scaling follows CPU.

### 7.1 Routes

Existing routes (cluster, 2026-11-03):

| Owner | Matches |
|---|---|
| legacy-core | `PathPrefix /` |
| media-batch | `Exact /api/media/align`, `PathPrefix /api/media/captions`, `PathPrefix /api/media/jobs`, `Exact /api/audio` |
| media-inspector | `Exact /api/media/{info,index,frame,metrics}`, `PathPrefix /api/media/proxy`, `PathPrefix /media/proxy` |
| pq-service | `PathPrefix /api/pq` |
| web-ui (staging) | `Exact /`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html` |

Designed, not yet on the cluster:
- ts-analysis: `Exact /api/analyze`, `Exact /api/analyses`, `PathPrefix /api/analysis`, `Exact /api/database`.
- media-catalog: `Exact /api/files`, `/api/upload`, `/api/capture/download`, `/api/capture/meta`, `Exact /api/capture` (DELETE), `PathPrefix /v1/files`, `/v1/uploads`.

New route, in `streaminsight-staging` next to its Service (no ReferenceGrant needed):

```yaml
# HTTPRoute alarm-service   (route.enabled, default false until the 24 h soak passes)
rules:
  - matches:
      - path: { type: Exact,      value: /api/alarms }
      - path: { type: PathPrefix, value: /api/alarms }   # /list, /summary, /timeline, /facets and unknown subpaths (legacy 404 HTML)
      - path: { type: PathPrefix, value: /v1/alarms }
    backendRefs: [{ name: alarm-service-api, port: 80 }]
```

- `PathPrefix` matches whole path elements, so `/api/alarmsX` is not matched ([Gateway API HTTPRouteRule](https://gateway-api.sigs.k8s.io/reference/spec/#httprouterule)); `Exact /api/alarms` is listed for clarity.
- Disjoint from every route above. Nobody claims `PathPrefix /v1` or `PathPrefix /api` (cycle 5 rule).
- No method matches (core features only).
- Precedence over legacy-core's `PathPrefix /` was confirmed on Traefik in cycles 2-4.
- **Rollback**: `route.enabled=false`.
  - Legacy-core never stopped storing alarms, so the UI immediately sees legacy's full history again.
  - The bridge and ingest keep running, so the service stays current for the next enable.

### 7.2 Rollout order (deployer)

1. Platform, serial and shared. The main session merges the snippets from the final report.
   - `EVENTS` edit and KV bucket: re-apply `deploy/platform/nats/streams.yaml`.
   - Role `alarms`: in `deploy/platform/cnpg/cluster.yaml`.
   - Run `DB=alarms ROLE=alarms APP_SECRET=alarm-service-db COMMENT=alarm-service ING_NS=streaminsight-staging deploy/alarm-service/db-init.sh`. The script is a copy of the ts-analysis one; `ING_NS` already exists as a variable there.
2. Spike T0 (8.1). Stop here if it fails.
3. `helm upgrade --install alarm-service deploy/alarm-service -n streaminsight-staging --set route.enabled=false ...`. The migrate hook runs, then the API and ingest start (stream empty for `si.v1.alarm.>`, `last_seq` 0).
4. `helm upgrade --install legacy-bridge deploy/legacy-bridge -n streaminsight-ingest ...`. This sets `window_start_ts`.
5. Gate A (8.3, 8.5-8.7), then the 24 h soak (8.4).
6. `--set route.enabled=true`; then 8.11 and 8.12.

ECR repositories: `streaminsight/alarm-service`, `streaminsight/legacy-bridge` (immutable tags).

## 8. Tester plan (`tests/cycle7/`, harness copied from `tests/cycle4/common.sh`)

Definitions:
- **L** = the legacy-core Service; **P** = the `alarm-service-api` Service; **G** = the gateway; **B** = the `legacy-bridge` Service.
- **SQL-L**: a one-shot pod on the legacy node mounting `legacy-core-data` read-only (the bridge image, `mode=ro`), used for direct counts in SQLite.
- **Closed window `[S, U]`**: `S >= window_start_ts` (from `B /status`), `U <= now - 10 s`, and before reading: `B /status.cursor_ts >= U` and `P /v1/alarms/stats.ingest_lag_s < 2`.
- "Identical" means equal status and equal raw body bytes. Lists keep key order. No volatile fields once `since` and `until` are explicit.

**8.1 Preconditions and spike T0**
- `EVENTS` subjects include `si.v1.alarm.>`, `max_bytes` 805306368. KV `SI_LEGACY_BRIDGE` exists.
- `sqlite3.sqlite_version` in the bridge image is at least 3.22.0.
- On SQL-L, `PRAGMA journal_mode` returns `wal`.
- `AL_RETENTION_DAYS` equals `/api/status.retention_days` (30).
- **T0 (before the coder builds the bridge loop; read-only on legacy)**:
  - (a) For 15 min, a pod with the bridge's access mode runs the tail query at 2 Hz and the grouped digest every 60 s against the **live** legacy database. Record errors (`SQLITE_BUSY`, `CANTOPEN`, `IOERR`), per-pass times, the maximum `-wal` size, and legacy `/api/health` p95 before and during the run (regression at most 10%). No `apparmor DENIED` lines may appear.
  - (b) Scratch stress, never on legacy's file. A writer runs the baseline `Store` on a scratch WAL database as uid 0, at 200 `alarm()`/s plus 50 `metric()`/s. Two read-only readers use the bridge's tail and reset logic. Run it twice:
    - run 1: one pod, the writer and both readers as containers sharing an `emptyDir`, with `readOnly: true` mounts on the readers;
    - run 2: a scratch 1Gi local-path PVC, the writer pod plus 2 reader pods on the same node, matching the production layout.

    Each run lasts 30 min and includes a writer restart, a `clean_database()` call and a `delete_stream_history()` call on the stream that owns the maximum id. Readers must record every committed row exactly once (checksum against the writer's log), and they must detect the `(id, ts)` reuse cases.
  - If (a) or (b) fails, use the fallback ladder in 2.1 and report to the main session.

**8.2 Unit tests in the images** (one-shot test pod):
- `test_handlers_match_legacy` (1.1);
- upsert semantics: same `(id, ts)` is a no-op and keeps ack; a new `ts` replaces the row and resets ack;
- sync apply (insert, replace, delete; bounded by `upto_id` and `floor`);
- ordered ingest skip `seq <= last_seq`;
- digest equality SQLite vs PostgreSQL on the same random rows (truncation, large ts);
- envelopes against the schemas;
- bridge tail reset on a scratch SQLite: delete the max-id row, then insert;
- the report round-trip.

**8.3 Gate A, 2 h window (exact)**
After about 2 h of the bridge and ingest running, take closed windows `[S, U]` of 2 h, 1 h, 15 min and 1 min:
1. **Counts** per `(stream_id, code, priority)`: `SELECT stream_id, code, priority, count(*) ... WHERE ts BETWEEN S AND U GROUP BY 1,2,3` on SQL-L equals the same query on P's database (read-only `psql` as role `alarms`) **and** equals the aggregation of `P /api/alarms/summary?since=S&until=U`. Also total count, `min/max(ts)`, and the set of `(id, ts)` (exact set equality).
2. **list / summary / timeline**: L and P answer the same request matrix byte-identically:
   - `since=S&until=U` with no filters;
   - each `stream_id`;
   - `stream_ids` of 2 and 3 inputs;
   - each `priority`;
   - `priorities=1,2`;
   - `codes` of 1 and 2 codes;
   - `pid` of 2 values;
   - a mixed `priorities=2&codes=NO_SIGNAL`;
   - `limit` 50, 2000, 10000, -1 and 0;
   - `buckets` 30, 120 and 500;
   - the detail-view shape `stream_id=X&minutes=15&limit=50` with explicit `until`.
3. **Errors** are identical: `since>=until` (`time range is empty`), `since=x`, `limit=x`, `priority=x`, `priorities=1,x`, `/api/alarms?since=x`, an unknown GET subpath (404 HTML status only), and POST and DELETE on `/api/alarms/list` (404 JSON).
4. **facets** (live, open-ended): the **sandwich method**. Request L, P, L back to back for `since=S` and for no `since`. Accept only rounds where L1 == L2 byte for byte, and require P == L1. Retry up to 20 rounds; at about 0.6 alarms/s most rounds are quiet. `p1_last_hour` is included. Fail if no quiet round is found.
5. `/api/alarms?since=S&limit=5000` and `/api/alarms?stream_id=X&since=S` are identical under the same sandwich rule.

"Proportional" means Gate A runs every check at full exactness on a smaller volume (about 1/12 of 24 h). Nothing is relaxed.

**8.4 24 h soak (documented, required before `route.enabled=true`)**
- A CronJob `cycle7-soak` (in `streaminsight-staging`, nats-box + psql + curl) runs hourly for 24 h. It records:
  - the previous closed hour's per-`(stream, code, priority)` counts on SQL-L and P;
  - `antientropy_mismatched_blocks`;
  - `ingest_lag_s`, bridge `lag_s`, `tail_resets_total`;
  - the p99 of `received_at - ts`;
  - EVENTS bytes.
- Results go to a ConfigMap `cycle7-soak-results`.
- At T0+24 h: run all of 8.3 on `[window_start_ts + 60 s, T0+24h - 10 s]`, then on 24 hourly sub-windows.
- Pass: every hour equal, final window equal, mismatched blocks 0 at the end.
- Planned faults during the soak (8.7) are logged with their times and must not break equality.

**8.5 Live latency (< 3 s)**
- (a) Server side: over the soak, `received_at - ts` for every row: p99 under 1 s, maximum under 3 s, outside the logged fault windows (bridge restarts, NATS or DB emulation).
- (b) End to end through P: a loop polls `P /api/alarms/list?minutes=1&limit=50` every 250 ms for 30 min. For each new `(id, ts)`, `first_seen - ts` must be under 3 s for 100% of the alarms, about 1,000 at the staging rate.
- (c) Through G after route enable: the same loop for 10 min, plus header `X-Served-By: alarm-service`.

**8.6 Idempotency, restarts and no duplicates**
- Kill the bridge 5 times during Gate A:
  - `kubectl delete pod` (SIGTERM);
  - 2 runs with `BRIDGE_TEST_EXIT_AFTER_PUBLISH=1` on a scratch revision (crash after the PubAcks, before the KV write: republish is certain).
- `rollout restart` of ingest (twice) and of the API.
- Afterwards:
  - natural-key duplicates in P equal those in L: `SELECT stream_id, ts, code, pid, count(*) ... HAVING count(*) > 1` gives the same result on both (expected empty);
  - the `(id, ts)` set is equal;
  - the stream holds at most one `raised` message per `Nats-Msg-Id` inside the 2 minute window (republish after the injected crash is deduplicated: the stream message count is unchanged), and P's row count does not change outside the window either.
- A KV revision conflict (start a second bridge scratch pod with the same bucket) makes the second one exit 1. Legacy and P are unaffected.

**8.7 Failure emulation** (scratch releases only; shared NATS and PostgreSQL are not touched, as in cycles 4 and 6):
- **Bridge NATS outage**: `natsUrl` set to a bad URL for 120 s, then restored. The backlog drains in under 10 s, with no loss and no duplicates.
- **Ingest DB outage**: a scratch ingest with a wrong DSN, or `--set ingest.replicas=0` for 300 s. Then lag recovers, counts are equal, and the API keeps serving (stale) data.
- **API DB outage** (scratch API release with a wrong DSN): with `AL_LEGACY_FALLBACK=true`, responses equal L's with `X-SI-Upstream: legacy-core`. With false, 503 `database unavailable`.
- **Stream gap**: on a scratch stream copy, if one is available; otherwise unit test only. `ingest.gap` triggers a resync and the counts reconcile.
- **Legacy-core restart**: only with the main session's OK, because it drops all 13 inputs for about 30 s. The bridge logs `db_unavailable` and resumes; there are no duplicates, and the RECEIVER/NO_SIGNAL alarms after the restart arrive within 3 s of the restart completing.

**8.8 Deletions (anti-entropy)**: needs the main session's OK, because it deletes staging legacy data.
- `DELETE /api/database {"confirmation":"DELETE","scope":"stream","stream_id":"RIST-TEST"}` on L (or through the ts-analysis facade). Within 150 s, P's counts for `RIST-TEST` equal L's, and `sync_deleted_total` grew by the number deleted.
- Rowid-reuse case: covered by 8.2 and T0(b) (cannot be forced on staging, where NO_SIGNAL streams own the max id).
- `scope=all` is run only in coordination with the cycle 6 tester (its 7.8). Afterwards P is empty except for rows inserted after the delete, and the bridge logs `tail_reset`.
- `antientropy_mismatched_blocks` returns to 0 within 2 periods.

**8.9 Ack and report** (after the parity windows):
- Ack 3 ids and one bulk filter with `until`; check `acknowledged=1` in P's `/api/alarms/list`.
- A newer legacy alarm of the same `(stream, code)` is not acked.
- Unack works.
- L is unchanged (its rows still have `acknowledged: 0`).
- `si.v1.alarm.acked` is in the stream.
- Report xlsx/xls/csv read back: the row count equals `/v1/alarms` for the same filters; xls over 65,535 rows gives the error.

**8.10 Resources and HPA**
- Record API CPU and memory during a 24 h summary and a 10,000-row list. p95 of `summary?minutes=1440` on P must be at most 1.2x L (L is about 0.7 s).
- Run 20 simulated UI clients (4 requests per 5 s each) for 10 min: HPA 2 -> at least 3 and back. Record the bridge's CPU, RSS and `bridge_read_txn_seconds` p99 (target under 0.5 s; digest pass under 1 s).

**8.11 Gateway and UI** (after `route.enabled=true`):
- `X-Served-By: alarm-service` on `/api/alarms`, `/list`, `/summary`, `/timeline`, `/facets` and `/v1/alarms`.
- `/api/analyses`, `/api/scte35`, `/api/status`, `/api/health` and `/api/media/*` keep their owners.
- Replay the Alarms-tab call sequence through G (`loadAlarms`: facets, then summary, timeline and list; plus the detail view and the input editor's facets). Use a browser pass if one is available.

**8.12 Rollback** (copy `tests/cycle4/12-rollback.sh`):
1. A request loop at 5 rps through G cycles through the UI's four requests and `/api/alarms/facets`, with explicit `until` where allowed. It counts non-2xx responses and connection errors.
2. **Route-disable trap**: `trap 'helm upgrade alarm-service ... --reset-then-reuse-values --set route.enabled=true' EXIT INT TERM`, then `--set route.enabled=false`.
   - Within 10 s, responses lack `X-Served-By`, and L serves its full history.
   - The bridge and ingest keep running (lag stays under 2 s).
   - Re-enable.
   - 0 non-2xx.
3. Rolling update (pod annotation) and `helm rollback alarm-service` under the loop: 0 non-2xx, no dropped requests.
4. `helm rollback legacy-bridge` (Recreate): a publish gap under 15 s. Then no loss and no duplicates (the 8.6 checks), and max latency recorded.
5. Schema: version 1 only (expand-only rule for later releases).

## 9. Risks

1. **The read-only WAL reader path is the least-used SQLite mode** (private heap wal-index per connection). T0 gates it, and there is a fallback ladder (2.1).
2. **Checkpoint interference**: bridge passes delay legacy's checkpoints only for their duration. Watched with `bridge_read_txn_seconds` and the `-wal` size. The worst case is `clean_database`'s existing "deferred" warning.
3. **No backfill**: the UI Alarms tab shows only alarms since `window_start_ts` until 30 days have passed. Mitigated by enabling the route after the 24 h soak. A 7-day or 30-day range shows less than legacy (accepted, plan 9.0).
4. **Staging rate**: dominated by NO_SIGNAL on the 6 multicast inputs (F1). Parity covers few codes until multicast returns. The tester notes the code mix.
5. **Ordering assumption**: ties in the timeline and summary order are reproduced by explicit ORDER BY. The legacy order is **[inferred]**; the byte-equal checks pin it.
6. **Anti-entropy cost** grows with the table: about 1.6 M rows at 30 days of staging. The period can be raised (300 s). The bridge goes away in cycle 16.
7. **EVENTS eviction**: if alarm-service is down longer than the stream retains (7 days or 768 MiB), `ingest.gap` triggers a resync, which repairs the in-scope window completely (sync carries full rows).
8. **Two owners of `acknowledged`**: the legacy column stays 0 forever; documented in the openapi file.

## 10. Not done in cycle 7

- Tailing `scte35` (cycle 8), metrics (cycle 9), `events` (cycle 15), `SOURCE_STATE` (cycle 10).
- `alarm.recorded` publishing is off by default (cycle 10 turns it on).
- Probe-origin alarm ingest is coded and unit-tested only (cycle 12).
- Subject partitioning, table partitioning, NetworkPolicy, multi-node.
- A UI ack control (the UI is unchanged).

## 11. Findings for the main session

- **F1**: all 6 staging multicast inputs (`sports1`, `hbo`, `tsn`, `SPORTS2`, `euronews`, `la`) show `bitrate_bps 0.0` and raise NO_SIGNAL every 10 s (about 358 per input per hour), so staging alarms run at about 52k/day against about 10k/day in production. Cycle 0 had all 6 groups joined, so multicast reception has stopped since then. Not investigated (no node or production access in this cycle).
- **F2**: the monolith has no alarm ack and no xls/xlsx alarm report (section 0); plan cycle 7 and Appendix A should be corrected (snippets in the final report).
- **F3**: the `metrics`, `pid_metrics` and `srt_metrics` rowids are not stable (VACUUM in `clean_database`, including for `scope=analysis`), and `srt_metrics` rows are updated in place. Cycle 9 must tail them by `ts` (section 6).
