# Cycle 8: scte35-service, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (the unmodified `streamscope` package). Parent plan: `docs/migration-plan.md`, cycle 8, sections 4.4, 6.2 and 9.0. Patterns reused, with only the differences described here:
- `docs/design/cycle7-bridge-alarms.md` and `archive/cycles-0-25:docs/cycle7-implementation-notes.md`: read-only SQLite tailer, KV state, `sync` + anti-entropy, ordered ingest with the cursor in PostgreSQL, `ApiHandler` subclass, DB-down fallback, `/v1` stats/resync/purge, Helm layout, tester harness (`tests/cycle7/common.sh`, `scratch.sh`).
- `docs/design/cycle6-ts-analysis.md`: the `EVENTS` stream, the `si.v1.scte35.event` envelope for file analyses, `Nats-Msg-Id`, the outbox, the `DELETE /api/database` facade.
- `docs/design/cycle11-source-registry.md` 3.3: the history fan-out contract (`POST <owner>/v1/admin/purge`).

This cycle delivers **one new service and one release of an existing one**:
- **`scte35-service`** (new, 1.0.0): owns PostgreSQL database `scte35`, consumes `si.v1.scte35.>` from `EVENTS` and serves `GET /api/scte35` and `GET /api/scte35/facets` byte-identically, plus an additive `/v1/scte35` API.
- **`legacy-bridge` 1.1.0**: the generic tailer gets the `scte35` table spec and runs as a **second Deployment** `legacy-bridge-scte35`. The cycle 7 alarm bridge Deployment stays on image 1.0.0 and is not touched while its 24 h soak runs.

Inputs checked for this design (2026-11-04, all read-only):
- `src/streamscope`:
  - `store.py`: 30-75 (schema), 338-352 (`Store.scte35`), 378-444 (`clean_database`, `delete_stream_history`), 446-476 (`rows`), 510-596 (`_scte_labels`, `scte35_list`, `scte35_facets`), 704-721 (`prune`).
  - `app.py`: 105-110 (`_query`), 120-235 (`do_GET`), 314-325 (`_static` fall-through, error tuple, `do_HEAD = do_GET`), 446, 450-497 (`do_DELETE`, `/api/database`), 736-748 (`_static`).
  - `monitor.py`: 971-977 (live events), 2358-2359 (file events); `receiver.py`: 65-67; `analyzer.py`: 533-541.
  - `static/app.js`: 2076-2262 (SCTE-35 tab: `scteQuery`, `loadScteFacets`, `loadScte`), 5227-5262 (5 s refresh loop); `static/index.html`: 734-812 (filter controls; the default range is **All time**).
- `services/legacy-bridge/` 1.0.0 (`tables.py`, `envelopes.py`, `config.py`, `__main__.py`, `tailer.py`), `services/alarm-service/src/alarm_service/api.py` (purge, fallback), `services/ts-analysis/api/events/scte35.event.schema.json`, `deploy/legacy-bridge/`.
- Cluster: HTTPRoutes in all namespaces; pods; `nats stream info EVENTS` and `stream subjects EVENTS` (through the existing `nats-box`); SQLite behaviour probes run **in memory** with legacy-core's own Python (`kubectl exec ... python3 -I -`, no file access).
- Staging gateway (GET only): `/api/scte35/facets`, `/api/scte35?limit=10000`. Production 192.0.2.159 (GET only): `/api/scte35/facets`. Nothing was written anywhere; `chat.json` was not read (the code is the source of truth).
- Web: no new technology is introduced. Each decision cites the official page it rests on (SQLite, PostgreSQL, NATS, Gateway API, Kubernetes docs); where a behaviour was measured locally instead, the doc says so.

Measured facts used below:
- Staging `scte35` table: **638 rows**, ids 1..2262 (older rows were deleted by earlier tests), oldest `ts` 2026-11-02 18:33 UTC, one live source (`hallmark`), commands `time_signal` 488 / `splice_insert` 150, PIDs 1010/1011, **about 408 events/day (17/h)**, 0 rows with `crc_ok: false`, 0 equal-`ts` pairs, `event_id` and `pts_time` always integers, `data` 2.3 KB on average (max 4.0 KB), all ASCII, and `json.dumps(json.loads(data)) == data` for every row.
- Production (GET only): 7,952 rows (`hallmark` 6,697, `hallmark-161` 778, `file:SCTE35_cdl.ts` 474, `file:BackToBack.ts` 3), commands `time_signal`, `splice_insert`, `splice_null`.
- `EVENTS` (2026-11-04 08:05 UTC): subjects `si.v1.scte35.>`, `si.v1.analysis.>`, `si.v1.alarm.>`; `max_bytes` 805306368; 6,247 messages / 8.8 MB, `first_seq` 1 (stream created 2026-11-03 16:48 UTC); **4,849 `si.v1.scte35.event`** (ts-analysis file events from the cycle 6 tests), 203 `si.v1.analysis.done`, 1,188 `si.v1.alarm.raised`.
- legacy-core's SQLite is **3.40.1**. On it (and on 3.43.2 locally), over 300 random trials: `ORDER BY ts DESC [LIMIT n]` on the unindexed table returns equal-`ts` rows in **id ascending** order, also with a `stream_id` filter; `GROUP BY x ORDER BY count DESC` returns equal counts in **x descending** (BINARY) order; a bound NaN is stored and compared as **NULL**; `LIKE` folds ASCII case only.

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| Endpoints | Only **two** legacy endpoints exist: `GET /api/scte35` (filtered list) and `GET /api/scte35/facets`. The generic `store.rows("scte35")` branch (`app.py:210-224`) is **unreachable**, because the earlier `elif path == "/api/scte35"` (`app.py:169`) matches first. There is no SCTE-35 export endpoint: the UI's CSV is built in the browser (`app.js:2264-2298`) | `app.py:167-224`. Correction for Appendix A is not needed (it already lists the two); the unreachable branch is recorded as finding F1 |
| Parity technique | The handler **subclasses the baseline `ApiHandler`** and copies the two `do_GET` branches verbatim. `StoreAdapter.scte35_list` runs the SQL part in PostgreSQL and then the **verbatim Python post-filter loop** of `Store.scte35_list`; `scte35_facets` uses the verbatim Python `Counter` code over rows read in legacy order | The post-filters (`pid`, `immediate`, `out_of_network`, `segmentation`, `crc_bad`) and their quirks (the 50,000-candidate cap, `int(pid)` evaluated only when a row exists, `limit <= 0` returning one row in post mode) are Python semantics. Copying them is the only way to be byte-identical (section 1.2) |
| Database | Database **`scte35`**, role **`scte35`**, Secret `scte35-service-db` (key `uri`) in `streaminsight-staging`, credentials Secret `scte35-db-credentials`. Text columns `COLLATE "C"`. `data` is stored as the **exact legacy text** (`text`, not `jsonb`) | Plan 6.1 names `scte35`; the cycle 6/7 convention `<role>-db-credentials`. `jsonb` reorders keys and rejects NaN ([PostgreSQL JSON types](https://www.postgresql.org/docs/current/datatype-json.html)); the `q` filter is a `LIKE` on the stored text, so the text must be legacy's |
| Live events | `legacy-bridge` 1.1.0 tails `scte35` exactly as `alarms`: **rowid cursor + `ts` guard, identity `(id, ts)`**, `Nats-Msg-Id: legacy-core/scte35/<id>/<repr(ts)>`, KV key `scte35` in the existing bucket `SI_LEGACY_BRIDGE`, anti-entropy over `si.v1.legacy.bridge.resync.scte35` with `si.v1.scte35.sync` answers | Reserved in cycle 7 section 6. `scte35.id` is `INTEGER PRIMARY KEY`, so ids survive VACUUM and are reused only as described in [SQLite autoinc](https://www.sqlite.org/autoinc.html) |
| Subject | **One subject for every SCTE-35 event: `si.v1.scte35.event`** (ts-analysis file events today, bridge rows now, probe events in cycle 12). The store-origin is told apart by `data.legacy_id` (bridge only) and checked against `producer`. **Sync is `si.v1.scte35.sync`**. Both are already covered by `EVENTS` (`si.v1.scte35.>`) | Same rule as alarms (bridge and probes share `si.v1.alarm.raised`), so cycle 12 swaps the producer without touching consumers. The ts-analysis schema stays as it is (it describes its own messages); scte35-service publishes the **consumer** schema as a `oneOf` of the three producer shapes (section 3.2) |
| Bridge deployment | **A second Deployment `legacy-bridge-scte35`** (same image, `BRIDGE_TABLES=scte35`), not a multi-table process | The alarm bridge is in its 24 h soak; a multi-table bridge would restart it and couple two tables' rollouts. A second pod costs about 26m CPU / 21 MiB (cycle 7 measurement). RWO allows several pods on the same node ([K8s access modes](https://kubernetes.io/docs/concepts/storage/persistent-volumes/#access-modes)). Consolidation is open question 5 |
| Native rows | ts-analysis file events (and probe events from cycle 12) are **native** rows: id from sequence `scte35_native_id` **starting at 1,000,000,000** (`SC_ID_BASE`), dedupe on the envelope `id` (`UNIQUE event_uuid`). Legacy rows keep the legacy rowid | Same ID-space pattern as alarm-service (`AL_ID_BASE`). Legacy staging ids are at 2,262 and grow about 400/day; production has fewer than 8k rows |
| Closing the cycle-6 gap | On first start the ingest reads `EVENTS` **from the first retained sequence**, so the ts-analysis file events published since 2026-11-03 17:00 (4,849 now) become rows. After the route is enabled, file events of service-run analyses appear in the SCTE-35 tab, as they would in the monolith (`monitor.py:2358`) | The monolith stores every analysis's events in `scte35`. Events older than the stream's retention (7 days) are not recoverable from NATS; they stay in the ts-analysis reports (open question 4) |
| Window | Legacy rows: **no backfill**, `window_start_ts` set by the bridge's first start (plan 9.0, user decision). Native rows: everything still in the stream, then retention | As cycle 7. The SCTE-35 tab defaults to **All time** (`index.html:737`), so the window is visible at once in the default view: see open question 1 (a scte35-only backfill of a few thousand rows, only with the user's approval) |
| Parity reference | The tester's reference **R** is the baseline `ApiHandler` + `Store` on a scratch SQLite loaded with exactly the in-scope rows (legacy rows with `ts >= window_start_ts`, verbatim, plus the native rows with their ids). **P must equal R for every query**; P must also equal L for closed-window queries that cannot match native rows | L alone cannot be the reference: it has older history and lacks the native rows. R is "the monolith, had it stored exactly these rows", which is the requirement (section 10) |
| Deletes in legacy | Mirrored by **anti-entropy** (the cycle 7 machinery, unchanged). Native rows: `POST /v1/admin/purge` (the cycle 11 owner contract) for `scope=stream`, and a **ts-analysis 1.1.0 change** that calls it for `scope=all` | Legacy `scope=all` and `scope=stream` delete `scte35` rows (`store.py:387,430`); `scope=analysis` does not. Without the ts-analysis call, "clean all" would leave service-analysis events visible (section 6) |
| DB down | GET `/api/scte35*` is forwarded to legacy-core with `X-SI-Upstream: legacy-core` and **`X-SI-Partial: scte35-native`** while `SC_LEGACY_FALLBACK=true` (default until cycle 16), else 503 `{"error":"database unavailable"}`. `/v1` never falls back | As alarm-service; the extra header says the fallback answer lacks native rows and has pre-window history |
| Routes | `Exact /api/scte35`, `PathPrefix /api/scte35`, `PathPrefix /v1/scte35`; `route.enabled=false` until the gates and the 24 h soak pass | Disjoint from every existing route (section 9.2) |
| `EVENTS` | **No change.** `si.v1.scte35.>` is already a subject; staging SCTE-35 volume is about 1 MB/day | Section 8 |
| Scaling | API: HPA on CPU, 2..6. Ingest: 1 replica (ordered), partition token from cycle 12/14. No KEDA | As alarm-service; the load is UI polling, not bursty jobs |

## 1. Scope and API parity

### 1.1 Endpoints that move to scte35-service

General behaviour (as cycle 7 section 1):
- The handler subclasses the baseline `ApiHandler`; the two branches below are copied verbatim (`app.py:167-191`).
- GET errors `KeyError/ValueError/OSError/JSONDecodeError/StopIteration` return 400 `{"error": str(exc)}` (`app.py:315-323`). Other exceptions propagate exactly as in legacy (the connection is closed without a response; see 1.3).
- `do_HEAD = do_GET` (`app.py:325`), inherited.
- An unknown GET under `/api/scte35/` (for example `/api/scte35/x`, `/api/scte35/`) calls the baseline `self._static(path)` with `static_root` pointing at an empty directory, so it returns the same `send_error(404)` HTML as legacy.
- POST and DELETE under `/api/scte35*` return 404 `{"error":"not found"}` (the legacy `do_POST`/`do_DELETE` fall-through, `app.py:446,496`). Other methods keep `BaseHTTPRequestHandler`'s 501.
- `X-Served-By: scte35-service` on every response. JSON is the baseline `_json` (compact, `Cache-Control: no-store`).

| Method + path | Legacy code | UI caller | Parameters (legacy parsing, verbatim) |
|---|---|---|---|
| `GET /api/scte35` | `store.scte35_list` (`store.py:519`) | `loadScte` (`app.js:2243`): on opening the tab, on Apply/Enter/Reset, and **every 5 s** while the tab is visible (`app.js:5243`); query from `scteQuery` (`app.js:2131`) | `since`, `until`: `float(q[k]) if q.get(k) else None`; then `since or 0`, `until or time.time()+60`. `stream_id`, `command`: string equality when not `None`/`""`. `event_id`: `int(...) if q.get("event_id") else None`, equality. `q`: `data LIKE %q% ESCAPE '\'` after escaping `\ % _`. Post-filters: `pid` (`event.get("pid") != int(pid)`), `immediate`/`out_of_network` (`"1"`/`"0"` compare `bool(detail.get(...))`; any other non-empty value only switches on post mode), `segmentation` (case-insensitive substring of any label), `crc_bad` (`q.get("crc_bad") == "1"`: keep rows with `crc_ok is False`). `limit = min(int(q.get("limit", 2000)), 10000)` |
| `GET /api/scte35/facets` | `store.scte35_facets` (`store.py:574`) | `loadScteFacets` (`app.js:2147`): on Apply and at most every 30 s while the tab polls | none (all-time, every query parameter ignored) |

The UI always sends `limit=2000`; presets send `since = now - range` and no `until`; "Custom" sends both; "All time" (the **default**) sends neither.

**Response shapes**:
- list rows: keys in exactly this order: `id, ts, stream_id, command, event_id, pts_time, data` (legacy `SELECT *` into `dict(row)`), with `data` the parsed event object.
- facets: `{"streams":[{stream_id,count}],"commands":[{command,count}],"pids":[{pid,count}],"segmentation_types":[{label,count}]}`.

### 1.2 Query translation (load-bearing for "identical JSON")

`StoreAdapter.scte35_list(f, limit)`:
1. `post = any(f.get(k) not in (None, "") for k in ("pid","immediate","out_of_network","segmentation")) or f.get("crc_bad")` (verbatim).
2. SQL (PostgreSQL) with the same clauses and `LIMIT (50000 if post else limit)`:

```sql
SELECT id, ts, stream_id, command, event_id, pts_time, data FROM scte35
WHERE ts >= %(since)s AND ts <= %(until)s
  [AND stream_id = %s] [AND command = %s] [AND event_id = %s]
  [AND translate(data, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz')
       LIKE translate(%(pattern)s, 'ABCDEFGHIJKLMNOPQRSTUVWXYZ', 'abcdefghijklmnopqrstuvwxyz') ESCAPE '\']
ORDER BY ts DESC, id ASC
LIMIT %(n)s          -- NULL (no limit) when n < 0
```

3. The verbatim post-filter loop of `Store.scte35_list` (`store.py:547-571`) over the rows in that order, including `if len(result) >= limit: break`.

| Legacy SQLite | scte35-service PostgreSQL | Why |
|---|---|---|
| BINARY collation on `stream_id`, `command` | `text COLLATE "C"` | byte order and byte equality ([PostgreSQL collation](https://www.postgresql.org/docs/current/collation.html)) |
| `ORDER BY ts DESC LIMIT ?` (no index; ties come out id ascending, measured on 3.40.1) | `ORDER BY ts DESC, id ASC` | explicit tie order. Native ids are above every legacy id, so on equal `ts` legacy rows come first, as they would in a monolith that inserted the native row later |
| `LIMIT -1` means no limit | `LIMIT NULL` for a negative value; `LIMIT 0` gives no rows on both | PostgreSQL rejects a negative LIMIT; NULL means `LIMIT ALL` ([SELECT, LIMIT clause](https://www.postgresql.org/docs/current/sql-select.html#SQL-LIMIT)) |
| `LIKE` folds ASCII letters only (`case_sensitive_like` off, [SQLite LIKE](https://www.sqlite.org/lang_expr.html#like)), escape `\` | `translate()` both sides to ASCII lower case, then `LIKE ... ESCAPE '\'` | `ILIKE`/`lower()` fold more than ASCII depending on the collation; `translate` is exact. `data` is always ASCII (`json.dumps` default `ensure_ascii=True`, [Python json](https://docs.python.org/3/library/json.html)), so a non-ASCII `q` matches nothing on both sides (measured: `é` 0 rows, `K` (Kelvin sign) 0 rows; `é` matches `é`) |
| a bound NaN becomes NULL, so `ts >= NaN` / `ts <= NaN` match nothing | if `since` or `until` is NaN, skip the SQL and return `[]` (after the parameter parsing, which already ran in the handler) | PostgreSQL orders NaN above every number ([numeric types](https://www.postgresql.org/docs/current/datatype-numeric.html)), so `ts <= 'NaN'` would match all rows. Measured: SQLite `SELECT ? IS NULL` with NaN is 1 |
| `±inf` compare normally | the same | |
| `event_id = ?` with a Python int beyond 64 bits raises `OverflowError` (not in the caught tuple: the connection drops) | the adapter raises the same `OverflowError` before the query for `event_id` outside `[-2^63, 2^63)` | identical behaviour; cycle 6 found the same class of crash for analysis ids |
| a string parameter containing NUL binds and matches nothing | if `stream_id`, `command` or `q` contains `\x00`, return `[]` without querying | PostgreSQL `text` cannot hold NUL and would raise. The `q` case is **[inferred]**; the unit test against the baseline pins it |
| `REAL` -> float, `INTEGER` -> int | `double precision`, `bigint` | `json.dumps` of the same values gives the same bytes |

`StoreAdapter.scte35_facets()`:
- `SELECT stream_id, count(*) AS count FROM scte35 GROUP BY stream_id ORDER BY count DESC, stream_id DESC`, and the same for `command`. The secondary key **descending** reproduces SQLite's tie order (measured on 3.40.1 over 300 random trials, finding F2).
- `SELECT pid, seg_labels, derived_exact, data FROM scte35 ORDER BY ts DESC, id ASC LIMIT 5000`, then the verbatim `Counter` code: `pids[event["pid"]] += 1` when not None, `labels.update(_scte_labels(event))`, `sorted(pids.items())`, `labels.most_common()`. For rows with `derived_exact = true` the adapter uses the stored `pid` and `seg_labels` (computed at ingest by the same `_scte_labels` function, label order kept) instead of parsing `data`; other rows parse `data`. The output is identical either way; the columns only save parsing 5,000 events of about 2.3 KB every 30 s per open tab.

Tests that pin the copies (`test_handlers_match_legacy`, as cycle 7): the baseline `ApiHandler` + `Store` on a temporary SQLite against the service handler on a PostgreSQL scratch schema, loaded with the same rows (the 638 staging rows as a fixture, plus synthetic rows). Matrix: every parameter alone and in combination, NaN/inf/negative/empty values, `limit` -1/0/1/2000/10000/99999 in plain and post mode, equal-`ts` ties, mixed-case stream ids and commands, `q` with `%`, `_`, `\`, upper case, non-ASCII and NUL, `segmentation` with mixed case and spaces, `pid=x` with and without matching rows, `event_id` 0 / negative / 2^63, `crc_bad=1` with `crc_ok` false/true/missing. Status and body bytes must be equal, or both connections must drop.

### 1.3 Parity quirks kept on purpose (documented in `api/openapi.yaml`)

- `pid=abc` returns 400 `invalid literal for int()...` **only if** at least one candidate row exists; otherwise `[]`.
- Post mode with `limit <= 0` returns **one** row (the loop appends before it checks the limit).
- Post mode looks at the newest **50,000** candidates only; older matches are not returned even if `limit` is not reached.
- `immediate=x` (not `"1"`/`"0"`) filters nothing but turns on post mode.
- `until` defaults to `now + 60`, so open-ended queries include rows up to a minute in the future (clock skew between receiver and parent is tolerated).
- Facets are all-time and ignore `since`; `pids` and `segmentation_types` count only the newest 5,000 events.

## 2. Data (database `scte35`, owner role `scte35`)

```sql
CREATE TABLE IF NOT EXISTS schema_version (v int PRIMARY KEY);
CREATE TABLE IF NOT EXISTS scte35 (
  id           bigint PRIMARY KEY,                -- legacy rowid (origin legacy) or nextval('scte35_native_id')
  ts           double precision NOT NULL,         -- legacy: the row's ts; native: event.timestamp, else envelope ts
  stream_id    text COLLATE "C" NOT NULL,         -- input id, or file:<basename>
  command      text COLLATE "C" NOT NULL,
  event_id     bigint,
  pts_time     bigint,
  data         text NOT NULL,                     -- exact legacy text: json.dumps(event) with default arguments
  -- derived at ingest with the verbatim legacy functions; used by facets and /v1, never by the legacy list filters
  pid          integer,
  crc_ok       boolean,
  splice_immediate boolean,
  out_of_network   boolean,
  seg_labels   text[] COLLATE "C" NOT NULL DEFAULT '{}',
  derived_exact boolean NOT NULL,                 -- false if pid is not a plain int (bool/float/str) or descriptors are odd
  origin       text NOT NULL CHECK (origin IN ('legacy','analysis','probe')),
  kind         text NOT NULL CHECK (kind IN ('live','file')),   -- stream_id LIKE 'file:%'
  analysis_id  bigint,                            -- ts-analysis id for origin 'analysis'
  path         text,
  event_uuid   uuid UNIQUE,                       -- envelope id (dedupe for native events; uuid5 for legacy rows)
  src_seq      bigint NOT NULL,                   -- EVENTS sequence that last wrote the row
  received_at  timestamptz NOT NULL DEFAULT clock_timestamp()
);
CREATE SEQUENCE IF NOT EXISTS scte35_native_id START 1000000000;     -- SC_ID_BASE; never lower it after go-live
CREATE INDEX IF NOT EXISTS scte35_ts         ON scte35 (ts DESC, id);
CREATE INDEX IF NOT EXISTS scte35_stream_ts  ON scte35 (stream_id, ts DESC, id);
CREATE INDEX IF NOT EXISTS scte35_command_ts ON scte35 (command, ts DESC, id);
CREATE INDEX IF NOT EXISTS scte35_legacy_id  ON scte35 (id) WHERE origin = 'legacy';      -- anti-entropy digest
CREATE INDEX IF NOT EXISTS scte35_analysis   ON scte35 (analysis_id) WHERE analysis_id IS NOT NULL;
CREATE TABLE IF NOT EXISTS ingest_state (stream text PRIMARY KEY, last_seq bigint NOT NULL, updated timestamptz NOT NULL DEFAULT now());
CREATE TABLE IF NOT EXISTS meta (key text PRIMARY KEY, value text NOT NULL);   -- window_start_ts, ingest_status, resync_requested
INSERT INTO schema_version VALUES (1) ON CONFLICT DO NOTHING;
```

- **Legacy row columns are copied, never recomputed**: the bridge carries `command`, `event_id` and `pts_time` as SQLite returned them (section 3.1).
- **Native row columns** follow `Store.scte35` (`store.py:338-352`) plus SQLite's column affinity ([SQLite datatypes](https://www.sqlite.org/datatype3.html)): `ts = float(event.get("timestamp", envelope.ts))`; `command = str(event.get("command", "unknown"))`; `event_id`/`pts_time` from `event["summary"]` with INTEGER affinity (int stays int, `bool` -> 0/1, an integral float -> int; anything else is stored NULL with log `ingest.affinity_mismatch`, never seen in practice); `data = json.dumps(event)`.
- `data` round-trips: `json.dumps(json.loads(t)) == t` for any text `json.dumps` produced, and it held for all 638 staging rows. The tester also compares `sha256(data)` per id between SQLite and PostgreSQL (10.3).
- **No `jsonb`**: it reorders keys and rejects NaN ([PostgreSQL JSON types](https://www.postgresql.org/docs/current/datatype-json.html)). TOAST compresses `data` values above about 2 KB transparently ([TOAST](https://www.postgresql.org/docs/current/storage-toast.html)).
- **Size**: staging about 400 rows/day x 30 days = 12k rows x about 3 KB with indexes = about 36 MB, plus native rows (about 5k from the cycle 6 tests). Production has 8k rows in total. At thousands of sources (section 9.1) partition by day.
- **Retention**: hourly `DELETE FROM scte35 WHERE ts < now_epoch - SC_RETENTION_DAYS*86400` under `pg_try_advisory_lock(hashtext('scte35-service:prune'))`, `SC_RETENTION_DAYS` = 30 = `/api/status.retention_days`. Legacy prunes only at shutdown (`app.py:795`, `store.py:704`); rows older than 30 days may stay in legacy, outside every parity window. Anti-entropy uses the same floor.
- **Ownership**: scte35-service alone owns `scte35`. It never reads legacy's SQLite; it reads legacy only through bridge events, and over HTTP for the DB-down fallback.
- Migration at cutover: none (plan 6.2).

## 3. How events arrive

```
legacy-core SQLite scte35 --(read-only tail, 0.5 s)--> legacy-bridge-scte35 --si.v1.scte35.event (legacy_id)--+
ts-analysis outbox (file analyses, cycle 6) ---------------------------------si.v1.scte35.event (analysis_id)--+--> EVENTS --> scte35-service-ingest --> PostgreSQL scte35
probe-worker (cycle 12) -------------------------------------------------------si.v1.scte35.event (live, uuid)--+       (ordered consumer on si.v1.scte35.>)
legacy-bridge-scte35 <--si.v1.legacy.bridge.resync.scte35 (core request-reply)-- scte35-service-ingest (anti-entropy)
legacy-bridge-scte35 --si.v1.scte35.sync (per mismatched id block, in stream order)--> EVENTS
```

### 3.1 Envelopes

`si.v1.scte35.event`, **bridge** (new in legacy-bridge 1.1.0), one message per legacy row:

```json
{"schema":"si.scte35.event","v":1,
 "id":"<uuid5(NAMESPACE_URL,'legacy-core/scte35/<id>/<repr(ts)>')>","ts":<row ts>,"source_id":"<stream_id>",
 "producer":"legacy-bridge@1.1.0",
 "data":{"origin":"live"|"file","legacy_id":<id>,"analysis_id":null,"path":null,
         "columns":{"command":"<command>","event_id":<int|null>,"pts_time":<int|null>},
         "event":<json.loads(row.data)>,"shadow":false,"bridged_at":<float>}}
```
- Header `Nats-Msg-Id: legacy-core/scte35/<id>/<repr(ts)>`. `origin` is `file` when `stream_id` starts with `file:` (legacy auto-analysis of recordings and uploads), else `live`.
- `columns` is additive to the cycle 7 reservation: the consumer stores legacy's own column values instead of re-deriving them.

`si.v1.scte35.event`, **ts-analysis** (unchanged since cycle 6): `data = {"origin":"file","analysis_id","path","event"}`, `Nats-Msg-Id: ts-analysis/<analysis_id>/scte35/<i>`, `ts = event.timestamp`.

`si.v1.scte35.event`, **probe** (cycle 12, reserved now): `data = {"origin":"live","event","shadow":bool}`, envelope `id` = a UUID chosen by the probe, `Nats-Msg-Id` = that UUID. Shadow events are counted and never stored (plan cycle 12).

`si.v1.scte35.sync` (bridge only), the answer to a resync, one message per mismatched id block (split recursively below 900 KB, `tailer._split`; a full 1,024-row block of 2.3-4 KB rows becomes 3-5 messages):

```json
{"schema":"si.scte35.sync","v":1,"id":"<uuid4>","ts":<read time>,"source_id":"legacy-core","producer":"legacy-bridge@1.1.0",
 "data":{"origin":"legacy","request_id":"...","window_start_ts":<f>,"floor_ts":<f>,"upto_id":<int>,"from_id":<a>,"to_id":<b>,
         "rows":[[id,ts,stream_id,command,event_id,pts_time,"<data text, verbatim>"], ...]}}
```
Semantics as `si.alarm.sync`: after applying it, the service's **legacy** rows with `from_id <= id <= min(to_id, upto_id)` and `ts >= floor_ts` are exactly `rows`. Header `Nats-Msg-Id: legacy-core/scte35/sync/<request_id>/<from_id>`.

Schemas:
- `services/legacy-bridge/api/events/scte35.event.schema.json` (bridge shape), `scte35.sync.schema.json`; `resync.request.schema.json` is reused unchanged.
- `services/scte35-service/api/events/scte35.event.consumer.schema.json`: `oneOf` the bridge shape (`legacy_id` integer, `producer` `^legacy-bridge@`), the ts-analysis shape (`analysis_id` integer, `producer` `^ts-analysis@`, the existing schema), and the probe shape (no `legacy_id`/`analysis_id`, `producer` `^probe-worker@`). Tolerant reader for unknown fields (plan 4.4 rule 4).
- `services/ts-analysis/api/events/scte35.event.schema.json` stays as it is: it describes ts-analysis's messages only. Testers validate each message against the schema of its producer.

### 3.2 Classification, dedupe and ID space

| Producer (by `data.legacy_id` / `data.analysis_id`, cross-checked with `producer`) | `origin` column | Row `id` | Dedupe | Same `(id, ts)` again | Different `ts` for the same id |
|---|---|---|---|---|---|
| bridge (`legacy_id` present) | `legacy` | `legacy_id` | `Nats-Msg-Id` within 2 min, then the upsert | no-op | legacy reused the id: replace the row |
| ts-analysis (`analysis_id` present) | `analysis` | `nextval('scte35_native_id')` | `Nats-Msg-Id` within 2 min, then `ON CONFLICT (event_uuid) DO NOTHING` | no-op | n/a |
| probe (neither) | `probe` | `nextval(...)` | as ts-analysis | no-op | n/a |

- A message that has both or neither key with a mismatching `producer`, malformed JSON, or a schema violation is a **poison message**: logged, counted (`scte35_events_rejected_total`) and skipped; the cursor advances (cycle 7 refinement 9).
- **No cross-producer duplicates**: legacy auto-analyses (`file:` rows from legacy recordings/uploads) reach the service only through the bridge; ts-analysis analyses only through ts-analysis (cycle 6: they are separate analyses with separate ids). Two analyses of the same file produce two sets of rows, as in the monolith.
- **ID merge**: legacy ids (staging 1..2,262, production below 10k) and native ids (from 1,000,000,000) never collide. The ts-analysis **analysis** ids (from 1,000,000) are a different space: they live in the `analysis_id` column and are not row ids. The UI never uses the row `id` (it indexes the array, `app.js:2201`).
- `ts` ordering on equal values: legacy rows first (lower ids), then native rows in id order (section 1.2).

### 3.3 Ordering

One ingest consumer applies `si.v1.scte35.>` in stream order (JetStream ordered consumer from `last_seq + 1`, cursor in PostgreSQL in the same transaction as the rows; cycle 7 section 3.3 and refinements 2-3). That keeps a `sync` after the `event` messages it describes. Native events need no order beyond dedupe.

**Timing difference from alarms**: an SCTE-35 row's `ts` is the analyzer's wall clock (`analyzer.py:533`, kept by `receiver.py:67`), not the insert time. Live rows are inserted within a fraction of a second. **File rows are inserted when the analysis ends** (`monitor.py:2358`), with `ts` values up to the analysis duration in the past (minutes). Consequences:
- the bridge still tails by id, so nothing is missed;
- a tail reset rescans only `ts >= cursor_ts - 5`, so a file row inserted around a reset may be missed by the tail and is repaired by anti-entropy (at most about 2 x 60 s);
- parity windows must be closed only when no analysis is running on legacy or ts-analysis (10, "closed window").

## 4. legacy-bridge 1.1.0

Changes (expand-only; the alarms behaviour and envelopes are byte-for-byte unchanged, pinned by the existing 45 tests):
1. `tables.py`: `SCTE35 = TableSpec(name="scte35", columns=("id","ts","stream_id","command","event_id","pts_time","data"), raised_subject="si.v1.scte35.event", sync_subject="si.v1.scte35.sync", schema_raised="si.scte35.event", schema_sync="si.scte35.sync", msg_prefix="legacy-core/scte35")`; `TABLES = {"alarms": ALARMS, "scte35": SCTE35}`.
2. `envelopes.py`: the row-to-`data` mapping moves into the table spec (`spec.build_data(row)`); `raised()` becomes generic. scte35's `build_data` does `json.loads(data)` and fills `origin`, `legacy_id`, `columns`, `event`. A row whose `data` is not valid JSON is published with `event: null` and `data_text` (verbatim), counted in `bridge_bad_rows_total`; the consumer stores it as legacy did (never seen in practice).
3. `config.py`: `kv_key` = the table name (was hard-coded `alarms`); `BRIDGE_RESYNC_SUBJECT` default `si.v1.legacy.bridge.resync.<table>`. Still exactly one table per process (`__main__.py` message updated). `BRIDGE_START` stays `latest` only, `BRIDGE_BLOCK` stays 1024.
4. Chart `deploy/legacy-bridge` 1.1.0: object names from `{{ .Values.nameOverride | default "legacy-bridge" }}` so a second release does not collide; the alarm release renders **exactly** the same objects as today (same names, same selector `name + instance`; Deployment selectors are immutable, [K8s Deployment](https://kubernetes.io/docs/concepts/workloads/controllers/deployment/#label-selector-updates)). The tester diffs `helm template` of the alarm release between 1.0.0 and 1.1.0 (only `app.kubernetes.io/version` and the image may differ, and the alarm release is **not** upgraded during the soak).

Release `legacy-bridge-scte35` (namespace `streaminsight-ingest`): `nameOverride=legacy-bridge-scte35`, `config.tables=scte35`, `config.resyncSubject=si.v1.legacy.bridge.resync.scte35`, everything else as the alarm release (PVC `legacy-core-data` `readOnly`, `mode=ro`, a fresh connection per pass, `Recreate`, default AppArmor, uid 10001).

Cost on legacy: one more read-only reader, a tail query every 0.5 s on a table with no index other than the rowid (`WHERE id > ?` uses the rowid), and a grouped digest every 60 s over at most about 12k rows. Expected well under 10 ms per pass; `bridge_read_txn_seconds` is recorded.

## 5. scte35-service ingest and anti-entropy

Deployment `scte35-service-ingest`, 1 replica, the cycle 7 ingest unchanged in structure (`python -m scte35_service ingest`):
1. Startup: read `last_seq` (row `EVENTS`, created as 0). Ordered consumer, `filter_subject = si.v1.scte35.>`, `deliver_policy = by_start_sequence`, `opt_start_seq = last_seq + 1`. With `last_seq = 0` the server starts at the first retained message, which is how the retained ts-analysis file events are picked up (open question 4 offers `SC_INGEST_START=new` to skip them). Stream reset and gap detection as cycle 7 refinement 2.
2. Batches of up to 500 messages or 50 ms, one transaction with `SELECT ... FOR UPDATE` on `ingest_state`:
   - skip `seq <= last_seq`;
   - **event, legacy**: skip if `ts < max(window_start_ts, now - retention)`, else
     ```sql
     INSERT INTO scte35 (id, ts, stream_id, command, event_id, pts_time, data, pid, crc_ok, splice_immediate, out_of_network,
                         seg_labels, derived_exact, origin, kind, event_uuid, src_seq)
     VALUES (...legacy_id..., 'legacy', <kind>, <uuid5>, <seq>)
     ON CONFLICT (id) DO UPDATE SET ts=excluded.ts, stream_id=excluded.stream_id, command=excluded.command, event_id=excluded.event_id,
        pts_time=excluded.pts_time, data=excluded.data, pid=excluded.pid, crc_ok=excluded.crc_ok, splice_immediate=excluded.splice_immediate,
        out_of_network=excluded.out_of_network, seg_labels=excluded.seg_labels, derived_exact=excluded.derived_exact, kind=excluded.kind,
        event_uuid=excluded.event_uuid, src_seq=excluded.src_seq, received_at=clock_timestamp()
     WHERE scte35.ts IS DISTINCT FROM excluded.ts
     ```
   - **event, analysis/probe**: skip if `ts < now - retention` or `shadow`; else `INSERT ... (id = nextval('scte35_native_id')) ON CONFLICT (event_uuid) DO NOTHING`.
   - **sync**: upsert each row as above (data text verbatim), then `DELETE FROM scte35 WHERE origin='legacy' AND id BETWEEN from_id AND least(to_id, upto_id) AND ts >= floor_ts AND id <> ALL(<ids>)`; store `window_start_ts` in `meta`.
   - `UPDATE ingest_state SET last_seq = <max seq>`; COMMIT.
3. DB error: roll back, back off up to 30 s, resubscribe from the stored `last_seq + 1`.
4. Metrics (prefix `scte35_`): `ingest_lag_messages`, `ingest_lag_seconds`, `ingest_received_minus_ts_seconds` (legacy live rows only; file rows are late by design), `rows_total{origin}`, `sync_upserted_total`, `sync_deleted_total`, `events_rejected_total`, `shadow_skipped_total`, `antientropy_mismatched_blocks`. `ingest_status` goes to `meta` every 5 s for `GET /v1/scte35/stats`.

**Anti-entropy** (cycle 7 section 3.4, same code with the table name as a parameter): every `SC_ANTI_ENTROPY_S` = 60 s while `ingest_lag_messages < 100`, and at once on gap, stream reset or `POST /v1/admin/resync`. Digest over **legacy rows only** (`origin='legacy'`), `id/1024`, `count(*)`, `sum(trunc(ts*1e6)::bigint)`, floor `max(window_start_ts, now - retention)`; request to `si.v1.legacy.bridge.resync.scte35`. Native rows are never part of the digest. Rows are never updated in legacy (no `UPDATE scte35` in `src/`), so `(count, ts sum)` per block detects every insert, delete and id reuse.

**Gap repair for native rows**: if messages were evicted (`ingest.gap`), legacy rows are repaired by anti-entropy; native rows inside the gap are **lost** and logged with the sequence range (`ingest.native_gap`, metric `native_gap_messages_total`). At the staging rate the stream holds 7 days, far longer than any planned outage. A repair from ts-analysis reports is open question 4.

## 6. Stream, labels and facets semantics; deletes

- **Stream** (`stream_id`): the live input id for live rows; `file:<basename>` for file rows (legacy auto-analysis and ts-analysis, `monitor.py:2359` and the cycle 6 envelope). `kind` is derived from the prefix. The UI's "All sources" list is the facets' `streams` (file entries included, as in production).
- **Labels**: `_scte_labels(event)` = for each descriptor with `tag == 2`, `f"{segmentation_type_hex} {segmentation_type}".strip()` (`store.py:512`), stored in `seg_labels` in order. `segmentation=` is a case-insensitive substring match on any label (Python `str.lower`). Facets count labels over the newest 5,000 rows with `Counter.most_common()` (ties in first-seen order, which depends on the `ts DESC, id ASC` row order).
- **Facets**: all-time over the service's rows. That is legacy-origin rows since `window_start_ts` plus native rows. They differ from L by construction (history and native rows) and equal R (10.4).

| Delete path in legacy | Effect on legacy `scte35` | How scte35-service follows |
|---|---|---|
| `DELETE /api/database scope=all` (through the ts-analysis facade, or direct) | all rows; ids restart at 1 | legacy rows: bridge tail reset + anti-entropy (`sync` with `rows: []`), within about 2 x 60 s. **Native rows: ts-analysis 1.1.0** calls `POST scte35-service/v1/admin/purge {"confirmation":"DELETE","scope":"all"}` after legacy's 200 and adds the count to `deleted.scte35` (section 6.1) |
| `scope=stream` (facade or cycle 11 fan-out) | rows of that `stream_id` | legacy rows: anti-entropy. Native rows (probe rows from cycle 12): the cycle 11 fan-out calls `/v1/admin/purge {"scope":"stream","stream_id"}`; add scte35-service to `REG_HISTORY_OWNERS` |
| `scope=analysis` | **none** (only the `analyses` row) | none. Deleting an analysis keeps its SCTE-35 events, in legacy and here |
| `DELETE /api/streams/{id}` | none (the input only) | none |
| `prune()` at legacy shutdown | rows older than 30 days | the service prunes by itself with the same floor |

Tail resets after `scope=all` are detected by the `ts` guard; ids restart at 1 and are new `(id, ts)` identities.

### 6.1 Required change outside this service: ts-analysis 1.1.0 (small)

- New setting `TA_DB_OWNERS` (JSON `[{"name","url","table"}]`, default `[]`). After a 200 from legacy for `scope=all`, and after its own `DELETE FROM analyses`, the facade calls each owner's `POST <url>/v1/admin/purge {"confirmation":"DELETE","scope":"all","before_ts":<request start>}` (timeout 10 s) and adds `deleted.<table>` to the response. An owner failure gives 502 `{"error":"<name> is unavailable; records were partly deleted, retry","deleted":{...}}`, the cycle 11 wording; a retry is idempotent.
- Staging value: `[{"name":"scte35-service","url":"http://scte35-service-api.streaminsight-staging.svc","table":"scte35"}]`. alarm-service may be added the same way (its native rows exist only from cycle 12).
- N-1: ts-analysis 1.0.x simply does not call; scte35-service works without it. Health-service (cycle 15) takes this fan-out over.
- This touches `services/ts-analysis/` and `deploy/ts-analysis/`. No cycle in flight touches them (cycle 6 is done), but the parallel-cycle rule limits a cycle to its own directories, so **the main session decides** whether the cycle 8 coder makes it or the main session schedules it (open question 3). Until it ships, "clean all" leaves native SCTE-35 rows visible; the route stays off until then or the user accepts that deviation.

## 7. `/v1` API (additive; `api/openapi.yaml`)

- `GET /v1/scte35/events`: legacy filters (`since`, `until`, `stream_id`, `command`, `event_id`, `pid`, `immediate`, `out_of_network`, `segmentation`, `q`, `crc_bad`) with **strict validation** (400 on any non-numeric number, unknown `immediate` values, NaN), plus `origin`, `kind`, `analysis_id`, `limit` (1..10,000, default 500), `before` (opaque keyset cursor over `(ts DESC, id ASC)`). Filters are pushed into SQL on the derived columns; no 50,000-candidate cap. Returns `{"items":[legacy row shape + "origin","kind","analysis_id"],"next":"<cursor>"|null}`.
- `GET /v1/scte35/events/{id}`: one row or 404.
- `GET /v1/scte35/facets?since=&until=`: the legacy shape over a time window (legacy has no windowed facets).
- `GET /v1/scte35/stats`: `{rows, legacy_rows, native_rows, window_start_ts, last_seq, stream_last_seq, ingest_lag_s, last_antientropy_at, mismatched_blocks, native_gap_messages}`.
- `POST /v1/admin/resync`: sets `meta.resync_requested` (the ingest polls it every 5 s).
- `POST /v1/admin/purge` `{"confirmation":"DELETE","scope":"all"|"stream"|"analysis","stream_id"?,"analysis_id"?,"before_ts"?}`: deletes **native** rows only and returns `{"deleted":{"scte35":n},"note":"only native rows are deleted; legacy rows mirror legacy-core"}` (the alarm-service contract, plus `scope=analysis` for a future "delete analysis and its events" feature; the legacy facade never sends it).
- Errors: 400 `{"error":"..."}`; 503 `{"error":"database unavailable"}`.

## 8. NATS and platform

- **`EVENTS`: no change.** Volume: bridge about 400 events/day x about 3 KB = 1.2 MB/day; ts-analysis bursts (the cycle 6 tests published 4,849 events, about 10 MB, in one day); sync messages: near zero in steady state, at most the whole window once after a gap (about 36 MB at 30 days of staging). Together with the alarm estimate (about 220 MB per 7 days with `recorded` off) this stays far below 768 MiB. The tester asserts the subjects and `max_bytes` (10.1).
- NATS `max_payload` default 1 MB ([NATS server configuration](https://docs.nats.io/running-a-nats-service/configuration)): the largest event is about 4 KB plus envelope; sync messages split below 900 KB.
- **KV**: key `scte35` in the existing bucket `SI_LEGACY_BRIDGE` (history 1, 16 MiB); no bucket change.
- **Resync subject** `si.v1.legacy.bridge.resync.scte35` is core request-reply and is **not** in any stream (`EVENTS` has no `si.v1.legacy.>`; cycle 6 rule).
- **CNPG**: managed role `scte35` (snippet in section 14.1), then `deploy/scte35-service/db-init.sh` (copy of the alarm-service script).

## 9. Placement, resources, scaling and routes

| Object | Namespace | Spec |
|---|---|---|
| Deployment `scte35-service-api` | `streaminsight-staging` | 2 replicas, `maxUnavailable 0 / maxSurge 1`, preStop 5 s, grace 30 s. Requests `200m/256Mi`, limit `768Mi` (a 2,000-row answer is about 4.7 MB of JSON; a post-mode scan parses up to 50,000 events). PDB `minAvailable: 1`. No PVC, default AppArmor, uid 10001, read-only root |
| HPA `scte35-service-api` | | min 2, max 6, CPU `averageUtilization: 70` ([HPA](https://kubernetes.io/docs/tasks/run-application/horizontal-pod-autoscale/)). Load: one list every 5 s and facets every 30 s per open SCTE-35 tab |
| Deployment `scte35-service-ingest` | `streaminsight-staging` | 1 replica, RollingUpdate `maxSurge 1 / maxUnavailable 0` (serialised by the `FOR UPDATE` row lock). Requests `50m/128Mi`, limit `512Mi`. Not autoscaled |
| Job `scte35-service-migrate` | `streaminsight-staging` | pre-install/pre-upgrade hook, idempotent, expand-only |
| Service `scte35-service-api` | `streaminsight-staging` | ClusterIP 80 -> 8080 |
| Deployment `legacy-bridge-scte35` + Service | `streaminsight-ingest` | as the alarm bridge (cycle 7 section 7): 1 replica, `Recreate`, `50m/128Mi`, limit `512Mi`, PVC read-only |
| Total requests | | about 0.55 CPU / 0.9 GiB |

### 9.1 Scaling signals and the path to thousands of sources

- API: CPU (JSON parse and serialise of `data` dominates). If one tab's 5 s poll of 2,000 rows becomes the cost driver, a later minor version may cache rendered rows by `(id)` in memory; the answer stays exact because rows are immutable.
- Ingest: `ingest_lag_messages`. One consumer applying batched upserts handles thousands of events/s. Estimate at 2,000 sources x 30 events/h = about 17 events/s. Past that, the cycle 12/14 partition token `si.v1.scte35.event.<p>` (`p = hash(source_id) % N`, one ordered consumer and one `ingest_state` row per partition; `sync` stays on one partition), as planned for alarms.
- Storage at that scale: about 1.4 M rows/day x about 3 KB (TOAST-compressed `data`) means daily partitions and partition drops for retention; facets' `GROUP BY` over all rows becomes a maintained `scte35_counts(stream_id, command)` table updated in the ingest transaction. Both are expand-only changes for cycle 14; not needed at staging size.
- No KEDA: no queue-shaped, scale-from-zero load.

### 9.2 Routes

Existing routes (cluster, 2026-11-04):

| Owner | Namespace | Matches |
|---|---|---|
| legacy-core | ingest | `PathPrefix /` |
| media-batch | ingest | `Exact /api/media/align`, `PathPrefix /api/media/captions`, `PathPrefix /api/media/jobs`, `Exact /api/audio` |
| media-catalog | ingest | `Exact /api/files`, `/api/upload`, `/api/capture/download`, `/api/capture/meta`, `Exact /api/capture` (DELETE), `PathPrefix /v1/files`, `/v1/uploads` |
| media-inspector | ingest | `Exact /api/media/{info,index,frame,metrics}`, `PathPrefix /api/media/proxy`, `PathPrefix /media/proxy` |
| pq-service | ingest | `PathPrefix /api/pq` |
| ts-analysis | ingest | `Exact /api/analyze`, `Exact /api/analyses`, `PathPrefix /api/analysis` |
| ts-analysis-db | ingest | `Exact /api/database` |
| web-ui | staging | `Exact /`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html` |

Designed, not on the cluster: alarm-service (`Exact /api/alarms`, `PathPrefix /api/alarms`, `PathPrefix /v1/alarms`, disabled until its soak passes); source-registry and probe-gateway (cycle 11: `PathPrefix /api/streams` split by method, `Exact /api/inputs/*`, `Exact /api/capture` POST, `/api/capture/stop|trigger`, `PathPrefix /v1/sources`, `/v1/probe`).

New route, in `streaminsight-staging` next to its Service:

```yaml
# HTTPRoute scte35-service   (route.enabled, default false)
rules:
  - matches:
      - path: { type: Exact,      value: /api/scte35 }
      - path: { type: PathPrefix, value: /api/scte35 }   # /facets and unknown subpaths (legacy 404 HTML)
      - path: { type: PathPrefix, value: /v1/scte35 }
    backendRefs: [{ name: scte35-service-api, port: 80 }]
```

- `PathPrefix` matches whole path elements, so `/api/scte35x` is not matched ([Gateway API HTTPRouteRule](https://gateway-api.sigs.k8s.io/reference/spec/#httprouterule)). More specific matches beat legacy-core's `PathPrefix /` (confirmed on Traefik since cycle 2).
- **Must not claim**: `PathPrefix /api` or `/v1`; `/api/analyze`, `/api/analyses`, `/api/analysis*` (ts-analysis owns every analysis URL, including the report's `scte35` array); `/api/database` (ts-analysis-db, health-service later); `/api/alarms*`; `/api/capture*` and `/api/streams*` (SCTE-35 triggers belong to probes); `/api/status`, `/api/health`, `/api/metrics`.
- No method matches. Rollback: `route.enabled=false`; legacy-core never stopped storing SCTE-35 events.

### 9.3 Rollout order (deployer)

1. Platform (main session, serial): role `scte35` in `deploy/platform/cnpg/cluster.yaml`; then `DB=scte35 ROLE=scte35 APP_SECRET=scte35-service-db COMMENT=scte35-service ING_NS=streaminsight-staging deploy/scte35-service/db-init.sh`. No NATS change.
2. Wait until the cycle 7 soak's final evaluation has run (2026-11-04 20:30 PST or later), so cycle 8 load and HPA tests do not disturb it (CLAUDE.md: one cycle at a time on the cluster).
3. Build `scte35-service` 1.0.0 and `legacy-bridge` 1.1.0 with Kaniko (ECR repository `streaminsight/scte35-service` is new; `streaminsight/legacy-bridge` exists).
4. `helm upgrade --install scte35-service deploy/scte35-service -n streaminsight-staging --set route.enabled=false ...`. The ingest starts and replays the retained ts-analysis events.
5. `helm upgrade --install legacy-bridge-scte35 deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-scte35 --set config.tables=scte35 --set config.resyncSubject=si.v1.legacy.bridge.resync.scte35 --set image.tag=1.1.0-<sha7> ...`. This sets the scte35 `window_start_ts`. **Do not upgrade the `legacy-bridge` (alarms) release in this cycle.**
6. Gate A (10.3-10.9), then the 24 h soak (10.4), then ts-analysis 1.1.0 if approved (6.1), then `route.enabled=true` and 10.10-10.12.

## 10. Tester plan (`tests/cycle8/`, harness from `tests/cycle7/common.sh` and `scratch.sh`)

Definitions:
- **L** = legacy-core Service; **P** = `scte35-service-api` Service; **G** = gateway; **B** = `legacy-bridge-scte35` Service; **SQL-L** = one-shot pod on the legacy node mounting `legacy-core-data` read-only (bridge image, `mode=ro`).
- **R** (reference): a one-shot pod running the baseline `ApiHandler` + `Store` on a scratch SQLite created from (a) SQL-L rows with `ts >= window_start_ts`, inserted verbatim with their ids, and (b) P's native rows (`GET /v1/scte35/events?origin=analysis`, all pages) inserted verbatim with their ids. R is rebuilt for each window.
- **Closed window `[S, U]`**: `S >= window_start_ts`, `U <= now - 10 s`, `B /status.cursor_ts >= U`, `P /v1/scte35/stats.ingest_lag_s < 2`, and **no analysis running** on L (`/api/analyses`, legacy rows) or on ts-analysis (status `queued`/`running`), checked before and after the reads.
- "Identical" = equal status and raw body bytes (lists keep key order).

**10.1 Preconditions**
- `EVENTS` subjects include `si.v1.scte35.>`, `max_bytes` 805306368; KV `SI_LEGACY_BRIDGE` has keys `alarms` and `scte35`; the alarm bridge's `/status.window_start_ts` and image are unchanged.
- `sqlite3.sqlite_version` in the bridge image is at least 3.22.0; `SC_RETENTION_DAYS` = `/api/status.retention_days`.
- `helm template` of the alarm release with chart 1.1.0 equals 1.0.0 except version labels.

**10.2 Unit tests in the images**: `test_handlers_match_legacy` (1.2 matrix), the facets tie order, upsert/replace/sync/native dedupe, affinity emulation, `data` round trip over the staging fixture, consumer schema `oneOf` (each producer shape accepted, mixed shapes rejected), bridge scte35 envelopes and split, the alarm envelopes unchanged.

**10.3 Gate A: counts and identity** (window of at least 6 h after the bridge start; about 100 live rows at staging rate, plus the native rows)
- Counts per `(stream_id, command)` on SQL-L (`ts BETWEEN S AND U`) equal P's legacy rows; total, `min/max(ts)`; exact `(id, ts)` set equality; `sha256(data)` equal per id; `(command, event_id, pts_time)` equal per id.
- Native rows: for every ts-analysis analysis with SCTE-35 (from `GET /api/analyses` and `/api/analysis/<id>`), P's row count for that `analysis_id` equals `len(result.scte35)` (if its events are still in `EVENTS`), and each row's `data` equals `json.dumps(result.scte35[i])`.

**10.4 Gate A: the 20 recorded filter queries**, each issued to P, R and (where marked) L. The queries are the UI's `scteQuery()` shapes (`app.js:2131`) with explicit windows; `F` = a native `file:` stream from 10.3, `X` = an `event_id` present in the window.

| # | Query (`limit=2000` unless given) | Compared |
|---|---|---|
| Q1 | `since=S&until=U` | P = R = L |
| Q2 | none (UI default "All time") | P = R (sandwich vs ingest, below) |
| Q3 | `since=U-3600&until=U` | P = R = L |
| Q4 | `stream_id=hallmark&since=S&until=U` | P = R = L |
| Q5 | `stream_id=F` | P = R |
| Q6 | `command=time_signal&since=S&until=U` | P = R = L |
| Q7 | `command=splice_insert&since=S&until=U` | P = R = L |
| Q8 | `pid=1010&since=S&until=U` (post mode) | P = R = L |
| Q9 | `pid=1011&command=splice_insert&since=S&until=U` | P = R = L |
| Q10 | `event_id=X&since=S&until=U` | P = R = L |
| Q11 | `segmentation=0x34&since=S&until=U` | P = R = L |
| Q12 | `segmentation=chapter%20end&since=S&until=U` | P = R = L |
| Q13 | `out_of_network=1&since=S&until=U` | P = R = L |
| Q14 | `out_of_network=0&immediate=0&since=S&until=U` | P = R = L |
| Q15 | `immediate=1&since=S&until=U` | P = R = L |
| Q16 | `q=CUEI&since=S&until=U` | P = R = L |
| Q17 | `q=provider%20placement&since=S&until=U` (ASCII case folding) | P = R = L |
| Q18 | `q=%25_%5C&since=S&until=U` and `q=_&since=S&until=U` (escapes) | P = R = L |
| Q19 | `crc_bad=1&since=S&until=U` and `stream_id=hallmark&command=time_signal&pid=1010&segmentation=end&out_of_network=0&since=S&until=U&limit=50` | P = R = L |
| Q20 | `since=S&until=U` with `limit=50`, `10000`, `0`, `-1`, and `pid=1010&limit=0` (post quirk: one row) | P = R = L |

- "P = R = L" queries are closed and can only match legacy rows (they name `hallmark`-only values or a window without native rows; the tester asserts R's native subset of the answer is empty, otherwise the L comparison is skipped and recorded).
- **Facets** and Q2/Q5 are open-ended: request P, R-rebuild-check, P again; accept a round only when the two P answers are equal and P's `last_seq` did not move; require P = R. Up to 20 rounds (at 17 events/h most rounds are quiet).
- **Errors** identical on P, R and L: `since=x`, `until=x`, `event_id=x`, `limit=x`, `pid=x` with and without matching rows, `since=nan`, `event_id=99999999999999999999` (both drop the connection), unknown GET subpath (404 HTML status), POST and DELETE `/api/scte35` (404 JSON), HEAD `/api/scte35/facets`.
- The same 20 queries are also run on the **scratch pipeline** (`tests/cycle7/scratch.sh` pattern: a writer with the baseline `Store` on a scratch WAL database at about 5 SCTE-35 events/s from the staging fixture with randomised stream ids (mixed case), commands, ties, NaN-free odd values, `crc_ok:false` rows and `file:` rows; a scratch bridge; a scratch NATS; P on schema `scscratch`) for P = L exactly.

**10.5 24 h soak (required before `route.enabled=true`)**: CronJob `cycle8-soak` (hourly; ConfigMap `cycle8-soak-results`): previous closed hour's per-`(stream_id, command)` counts on SQL-L and P, `(id, ts)` set equality, `antientropy_mismatched_blocks`, ingest and bridge lag, `received_at - ts` p99 for live rows, EVENTS bytes. At T0+24 h: 10.3 and 10.4 on the whole window and on 24 hourly sub-windows. Pass: every hour equal, mismatched blocks 0 at the end.

**10.6 Latency**: live rows, server side `received_at - ts` p99 under 1 s, max under 3 s outside logged faults. End to end: poll `P /api/scte35?since=<now-120>&limit=50` every 250 ms for 2 h (about 34 events): `first_seen - ts` under 3 s for 100%. Native: run one ts-analysis analysis of the cycle 6 S1 test file through `POST /api/analyze` (creates data, deletes nothing): its 4 events visible in P within 5 s of `analysis.done`.

**10.7 Performance and HPA**: p95 of Q2 and of facets on P at most 1.2x L (record both; L holds more history, so also record P vs R timing). 20 simulated SCTE-35 tabs (list every 5 s with `limit=2000`, facets every 30 s) for 10 min: HPA 2 -> at least 3 and back. Record API CPU/RSS, ingest and bridge CPU/RSS, `bridge_read_txn_seconds` p99 for **both** bridges, and legacy `/api/health` p95 with the scte35 bridge up vs down (regression at most 10%).

**10.8 Restarts and idempotency**: `kubectl delete pod` of `legacy-bridge-scte35` 3 times and `kill -9` once during Gate A; 2 scratch runs with `BRIDGE_TEST_EXIT_AFTER_PUBLISH=1`; `rollout restart` of the ingest twice and of the API once. Afterwards: `(id, ts)` sets equal, no natural-key duplicates (`stream_id, ts, data` grouped), at most one message per `Nats-Msg-Id` inside the 2 minute window. Native dedupe: on the scratch stream, re-publish ts-analysis messages with the same `Nats-Msg-Id` after more than 2 minutes: row count unchanged (`event_uuid`). A second scratch bridge on the `scte35` KV key exits 1. The alarm bridge's `/status` and counters are unaffected throughout.

**10.9 Failure emulation (scratch releases only)**: bridge NATS outage 120 s; ingest DB outage 300 s; API DB down with `SC_LEGACY_FALLBACK=true` (responses equal L, headers `X-SI-Upstream: legacy-core` and `X-SI-Partial: scte35-native`) and false (503); stream gap (`ingest.gap` -> resync, legacy rows reconcile, `native_gap_messages_total` counts the lost native messages); poison messages (both keys, neither key with a ts-analysis producer, malformed JSON) skipped and counted. Deletes on the scratch writer: `delete_stream_history` on the max-id stream, `clean_database()` (ids restart at 1), a prune look-alike, rowid reuse: P converges within 150 s; ts-analysis 1.1.0 purge fan-out against a scratch scte35-service (if built): native rows gone, `deleted.scte35` = legacy + native.

**10.10 Gateway and UI** (after `route.enabled=true`): `X-Served-By: scte35-service` on `/api/scte35`, `/api/scte35/facets`, `/api/scte35/x` (404) and `/v1/scte35/stats`; `/api/analyses`, `/api/analysis/<id>`, `/api/database` (DELETE with a validation error only), `/api/alarms*`, `/api/status`, `/api/capture/trigger` (GET -> legacy 404 path), `/api/media/*`, `/api/pq/*` keep their owners. Browser pass of the SCTE-35 tab: default view, each filter control, Apply, pagination, Decode, CSV.

**10.11 Rollback**: 5 rps loop through G over Q1, Q2 and facets; route-disable trap (as cycle 7 8.12): 0 non-2xx, `X-Served-By` gone within 10 s; rolling update and `helm rollback scte35-service` under the loop: 0 non-2xx; `helm rollback legacy-bridge-scte35` and `helm uninstall legacy-bridge-scte35` (state kept in KV): the alarm bridge unaffected, no loss or duplicates after reinstall. Schema version 1 only.

**10.12 Forbidden without the user's approval** (from CLAUDE.md and cycle 7): restarting or upgrading legacy-core; any delete on staging legacy-core (`DELETE /api/database` any valid scope, `DELETE /api/streams/*`, `DELETE /api/capture`); `POST /v1/admin/purge` on the real scte35-service (native rows cannot be recovered after the stream window); `BRIDGE_START=earliest` or any backfill; a read-write mount of `legacy-core-data`; editing `EVENTS` or the KV bucket; upgrading, restarting or rolling back the cycle 7 alarm bridge or alarm-service before its soak result is in; anything on 192.0.2.159 other than GET. Deletes are tested on the scratch pipeline only.

## 11. Rollback

- Traffic: `helm upgrade scte35-service ... --reset-then-reuse-values --set route.enabled=false`. Legacy-core still holds every live and legacy-file event (and older history); the only loss for UI users is the native file events, which were not visible before cycle 8 either.
- Service: `helm rollback scte35-service` (schema 1 only; later releases are expand-only).
- Bridge: `helm rollback legacy-bridge-scte35` or `helm uninstall` (the KV key stays; a reinstall resumes from it). The alarm bridge release is separate and unaffected. Code rollback of legacy-bridge to 1.0.0 is safe for alarms (same envelopes).
- ts-analysis 1.1.0 -> 1.0.x: the purge call disappears; nothing else changes.
- Data: nothing to restore; the service's tables can be dropped and rebuilt (legacy rows from the bridge window via a resync, native rows from the stream while retained).

## 12. Risks

1. **No backfill with an "All time" default view**: after route enable the default SCTE-35 view shows only events since `window_start_ts` (plus native rows). At staging rate the soak window has about 400 rows against legacy's 638 (37 h of history). Open question 1.
2. **Facet tie order is a SQLite implementation detail** (measured on 3.40.1 and 3.43.2). A different SQLite in the production monolith could order ties differently; production is not a parity target, and staging's legacy-core image is pinned.
3. **Post-mode cost**: like legacy, a post-filter query parses up to 50,000 events (about 115 MB of JSON at the cap). At staging size it is about 12k rows; at scale the `/v1` API pushes filters into SQL, and the legacy path is retired with the UI's move to `/v1`.
4. **Native events beyond stream retention** are lost to the service (they remain in reports). Mitigated by the 7-day stream and open question 4.
5. **Two read-only bridges** on legacy's SQLite double the (small) read load. Gated by 10.7 (legacy `/api/health` regression at most 10%, `bridge_read_txn_seconds`).
6. **One subject, three producers**: a producer bug (for example a probe sending `legacy_id`) would be classified wrongly; the cross-check with `producer` turns it into a counted poison message.
7. **Late file rows** (`ts` minutes before insert) complicate closed windows; the "no running analysis" precondition handles it.
8. **"Clean all" leaves native rows** until ts-analysis 1.1.0 ships (6.1).

## 13. Dependencies

| Depends on | State | Why |
|---|---|---|
| Cycle 0 (CNPG, NATS, Traefik, namespaces) | done | platform |
| Cycle 6 ts-analysis (publisher of `si.v1.scte35.event`, stream `EVENTS`, `DELETE /api/database` facade) | TESTED | native events; the facade forwards deletes to legacy |
| Cycle 7 legacy-bridge 1.0.0 code, KV `SI_LEGACY_BRIDGE`, `EVENTS` 768 MiB, the anti-entropy protocol | TESTED (soak open) | cycle 8 extends the bridge code to 1.1.0 and reuses the protocol |
| Cycle 7 24 h soak result | due 2026-11-04 20:30 PST | cluster work of cycle 8 queues behind it (one cycle at a time); the alarm bridge release must not change before it |
| ts-analysis 1.1.0 purge fan-out (6.1) | not started | needed before `route.enabled=true` unless the user accepts the "clean all" deviation |

Not needed: cycles 9, 10, 11 (cycle 11 only gains a configuration entry: scte35-service in `REG_HISTORY_OWNERS`). **Blocks**: cycle 9 also changes `services/legacy-bridge` (metrics tables, ts-based cursor); it must start from cycle 8's merged 1.1.0, so cycles 8 and 9 must not change the bridge in parallel. Cycle 12 probe events use the shape reserved in 3.1 (coded and unit-tested only now). Cycle 15 health-service takes over the `scope=all` fan-out.

## 14. Snippets for the main session (shared files; not applied by this cycle)

### 14.1 `deploy/platform/cnpg/cluster.yaml`: managed role `scte35`

```yaml
      - name: scte35             # cycle 8; password Secret created by deploy/scte35-service/db-init.sh
        ensure: present
        login: true
        passwordSecret:
          name: scte35-db-credentials
```

### 14.2 `deploy/platform/nats/streams.yaml`

No change: `si.v1.scte35.>` is already an `EVENTS` subject and `max_bytes` 768 MiB covers the added volume. The KV key `scte35` is created by the bridge (CAS create) in the existing bucket.

### 14.3 `deploy/README.md`: new section `### 5.9 Cycle 8: scte35-service` (after 5.8)

````markdown
### 5.9 Cycle 8: scte35-service

**scte35-service** (`streaminsight-staging`: `scte35-service-api` 2..6 pods with HPA and PDB, `scte35-service-ingest` 1 pod) owns PostgreSQL database `scte35` and serves `GET /api/scte35` and
`GET /api/scte35/facets` (byte-identical JSON to the monolith) plus the additive `/v1/scte35` API. It consumes `si.v1.scte35.>` from `EVENTS`: legacy rows from a second bridge release
**legacy-bridge-scte35** (`streaminsight-ingest`, image legacy-bridge 1.1.0, read-only SQLite tail of table `scte35`) and file-analysis events from ts-analysis. Legacy window: **no backfill**
(the scte35 bridge's first start); native events: everything still retained in `EVENTS`. Design: `docs/design/cycle8-scte35-service.md`.

```bash
aws ecr create-repository --repository-name streaminsight/scte35-service --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session): role `scte35` in deploy/platform/cnpg/cluster.yaml (no NATS change)
DB=scte35 ROLE=scte35 APP_SECRET=scte35-service-db COMMENT=scte35-service ING_NS=streaminsight-staging deploy/scte35-service/db-init.sh
# 2. images
services/scte35-service/prepare-context.sh && deploy/kaniko/build.sh scte35-service build-context/scte35-service 1.0.0-<sha7>
services/legacy-bridge/prepare-context.sh  && deploy/kaniko/build.sh legacy-bridge  build-context/legacy-bridge  1.1.0-<sha7>
# 3. service first (route OFF), then the scte35 bridge. Do NOT upgrade the `legacy-bridge` (alarms) release here.
helm upgrade --install scte35-service deploy/scte35-service -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/scte35-service --set image.tag=1.0.0-<sha7> --wait
helm upgrade --install legacy-bridge-scte35 deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-scte35 \
  --set config.tables=scte35 --set config.resyncSubject=si.v1.legacy.bridge.resync.scte35 \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/legacy-bridge --set image.tag=1.1.0-<sha7> --wait
# 4. gate A, 24 h soak, (ts-analysis 1.1.0 purge fan-out), then:
helm upgrade scte35-service deploy/scte35-service -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- Route: Exact `/api/scte35`, PathPrefix `/api/scte35`, PathPrefix `/v1/scte35`. `route.enabled` defaults to false; rollback of traffic is `--set route.enabled=false`.
- **`config.idBase` (1000000000) must never be lowered after go-live** (native row ids; legacy rowids stay far below).
- Deletes in legacy (`scope=all|stream`, shutdown prune) are mirrored by anti-entropy within about 2 x 60 s. Native rows are deleted only through `POST /v1/admin/purge` (cycle 11 fan-out,
  ts-analysis 1.1.0 for `scope=all`). `scope=analysis` deletes no SCTE-35 events, as in the monolith.
- **DB down**: with `config.legacyFallback` true, GET `/api/scte35*` is answered by legacy-core (`X-SI-Upstream: legacy-core`, `X-SI-Partial: scte35-native`); otherwise 503.
- Two bridge releases now read legacy's SQLite (`legacy-bridge` for alarms, `legacy-bridge-scte35`); both are read-only, Recreate, one KV key each in `SI_LEGACY_BRIDGE`.
````

Also in README section 5 "Deployment order": item 8 stays "scte35-service"; add "(with the `legacy-bridge-scte35` release)".

### 14.4 `docs/migration-plan.md`

- Cycle 8 block: add `**Status: DESIGNED (2026-11-04).** Design docs/design/cycle8-scte35-service.md.` and the decisions: second bridge release (legacy-bridge 1.1.0, KV key `scte35`, `si.v1.scte35.event` + `si.v1.scte35.sync`, resync `si.v1.legacy.bridge.resync.scte35`); database/role `scte35`; native ids from 1,000,000,000; ingest replays the retained ts-analysis events (closes the cycle-6 gap); reference-model parity (R); no `EVENTS` change; route off until the gates, the soak and the ts-analysis purge fan-out.
- Cycle 8 acceptance: "20 recorded filter queries (design 10.4) over a closed staging window are byte-identical to the reference model R, and to legacy-core where only legacy rows can match; per-(stream_id, command) counts equal SQLite's; live events visible within 3 s".
- Cycle 6 block: the "accepted gap" is closed by cycle 8 once its route is enabled.
- Section 2 service table row 7: subjects consumed `si.v1.scte35.event`, `si.v1.scte35.sync`.
- Findings F1-F3 below.

### 14.5 Configuration of other services (main session, when both are deployed)

- source-registry (cycle 11) `REG_HISTORY_OWNERS`: add `{"name":"scte35-service","url":"http://scte35-service-api.streaminsight-staging.svc"}`. Note: the alarm-service/scte35-service purge requires `"confirmation":"DELETE"` in the body; cycle 11's fan-out text (3.3 step 3) omits it and must send it.
- ts-analysis 1.1.0 `TA_DB_OWNERS` (section 6.1), if approved.

## 15. Open questions

1. **scte35-only backfill** (needs the user's decision; plan 9.0 says no backfill): the SCTE-35 tab defaults to "All time", so the window shows immediately. The table is tiny (staging 638 rows / 1.5 MB, production 7,952 rows). A per-table `BRIDGE_START=earliest` (with an explicit `BRIDGE_BACKFILL_APPROVED=scte35` guard) would give full parity of the default view and the facets with no new machinery (`window_start_ts = 0`, anti-entropy covers it). Default in this design: no backfill.
2. **Route enable timing**: after the 24 h soak (as alarms) with window-only history, or keep the route off until cycle 16. Recommendation: after the soak, because it is the only way the UI shows service-analysis SCTE-35 events.
3. **ts-analysis 1.1.0** (6.1): may the cycle 8 coder change `services/ts-analysis`, or does the main session schedule it? Alternatively accept the "clean all" deviation until cycle 15.
4. **Native history**: replay the retained ts-analysis events on first start (default, closes the gap; includes the cycle 6 test analyses) or start at deploy time (`SC_INGEST_START=new`). Optional P2 repair: `POST /v1/admin/import-analyses` that walks ts-analysis's analyses and inserts missing native rows from their reports, idempotent by the same uuid5.
5. **Bridge consolidation**: one multi-table bridge process (fewer pods, one SQLite connection per pass) once the alarm soak is closed, probably together with cycle 9.

## 16. Findings for the main session

- **F1**: `store.rows("scte35")` (`app.py:210-224`) is unreachable for `/api/scte35`, because the filtered branch at `app.py:169` matches first. Nothing calls it; nothing to migrate.
- **F2**: SQLite 3.40.1 (legacy-core image) and 3.43.2 order `GROUP BY x ORDER BY count DESC` ties by **x descending** (300 random trials, 0 exceptions). scte35-service pins `ORDER BY count DESC, x DESC`. alarm-service facets are not affected (they use explicit orderings).
- **F3**: staging `scte35` holds 638 rows with ids up to 2,262 (older rows deleted by earlier tests, oldest 2026-11-02 18:33 UTC); `EVENTS` already holds 4,849 ts-analysis `scte35.event` messages from the cycle 6 tests, which this cycle will ingest by default (open question 4).
- **F4**: the cycle 11 history fan-out sends `/v1/admin/purge` without `"confirmation":"DELETE"`, which alarm-service (and scte35-service) require (14.5).
