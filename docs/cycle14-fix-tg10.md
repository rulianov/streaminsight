# Cycle 14 fix round: G8 writer lag and G10 connection caps (metrics-service 1.1.1, alarm-service 1.1.1)

Branch `c14-fix-tg10`. Code, tests and charts only; **nothing here was measured on the cluster**. Figures marked "local" come from a laptop (macOS, Python 3.15,
PostgreSQL 17 on the same machine, psycopg 3.2/3.3, psycopg-pool 3.2.6 = the pinned one); they show cost ratios and mechanisms, not cluster numbers.

Failures from the cycle 14 run (stage T and G10 on scratch releases of 1.1.0, pool cap 3 per pod):

| # | Gate | Measured on the cluster | Gate |
|---|------|-------------------------|------|
| 1 | G8 writer lag at 2,000 sources x 1 Hz, 35 min | p99 30.0 s (a histogram bucket bound), max 27.6 s, 0 rows lost | p99 and max < 5 s |
| 2 | G10 (a) metrics-service API, 1,000 requests at 40 concurrent | 652 x 503, **max 503 time 7.16 s** (alarm-service: 0.005 s) | 503 within pool timeout (5 s) + 1 s |
| 3 | G10 (b) metrics-service API after the burst | `idle_returns_to_min` false | pool back to `min_size` |
| 4 | G10 (b) alarm-service API after the burst | `idle_returns_to_min` false | same |

Honest summary first: #3/#4 are fully explained and reproduced (library semantics, section 3). #2 has one real defect fixed plus a strongly matching but **unreproduced**
explanation (section 2). #1 could **not** be reproduced: locally the 1.1.0 writer applies 8-14 k messages/s, so the cluster stall has to come from something that
blocks or starves the loop; section 1 lists what the code shows and what was changed, and the new metrics will say which it was if the gate still fails.

---

## 1. G8: writer lag p99 30 s at 2,000 sources x 1 Hz

### What the 1.1.0 writer already did (the brief assumed otherwise)

`ingest.Ingest` + `applier.Applier` already batch: one ordered JetStream consumer, `get_batch(batch_max=1000, batch_ms=100)`, then **one transaction per batch**: `SELECT ... FOR UPDATE`
on the cursor row, `COPY` into a session temp table, `INSERT ... SELECT ... ON CONFLICT (source_key, ts) DO NOTHING` (rows inserted vs offered gives `rows_noop_total`),
`UPDATE sources`, `UPDATE ingest_state SET last_seq`, commit. The consumer is `AckPolicy.NONE` (ordered): **there are no JetStream acks and no `max_ack_pending`**; the cursor
`ingest_state.last_seq` is committed in the same transaction as the rows and is the only commit record (a restart resubscribes from `last_seq + 1`, redelivery is skipped by
`seq <= last_seq` and by `ON CONFLICT`). Ordering is the stream order of the single consumer. So "batch, ack after commit, keep idempotency" is the existing design; it was kept as is.
Switching to a pull consumer with explicit acks would add redelivery state next to a cursor that already is the source of truth, and could not be verified here (no `nats-server`
available locally), so it was not done.

### What the measurements say

Local, 2,000 sources, probe-origin samples with the 18 network columns, batches of 200 (what 100 ms of 2,000 msg/s gives):

| | 1.1.0 | 1.1.1 |
|---|---|---|
| `Ingest.step` (decode + apply), wall | 8,400 msg/s | 10,600-11,800 msg/s |
| CPU per message | 66 us | 35-37 us |
| `Applier.apply_batch` alone, batch 200 / 1000 | 9,500 / 8,700 rows/s (p50 17 / 57 ms) | not re-run separately |
| `digest()` (anti-entropy, last 2 h) on 600 k rows | 0.13 s | unchanged |

So the loop has 4-7x headroom locally, and the NATS client thread and PostgreSQL round trips are the unknowns on the node. A lag of 10-27 s that fully drains without loss means the ingest
loop **stopped consuming for seconds, or got less CPU than it needs for seconds**, repeatedly. The code shows these places where the loop can stop:

1. **Housekeeping ran on the ingest thread, between two batches** (`Ingest.run_forever` called `housekeeping()` after every `step()`): `publish_status` (a JetStream `stream_info`
   with `subjects_filter` over 2,000 subjects, a `consumer_info`, several `set_meta` round trips), `antientropy.tick` (a `digest()` scan of the last 2 h of `samples_1s` for three
   tables every 60 s, plus a core NATS **request with a 5 s timeout** to a legacy bridge that does not exist in the bench NATS, plus one more such request per 10 s for the
   per-source sweep) and `partitions.ensure_ahead`. Any of them taking seconds is seconds of zero consumption. At 1 source none of this is visible (tiny tables); at 2,000 sources the
   digest scans millions of rows and the rest scales with the subject count.
2. **CPU starvation.** The writer requests 200m CPU and has no limit; on the busy single node the CFS share equals the request. The loop needs about 0.07 core locally (35 us x 2,000);
   a cluster core is slower and the NATS client thread and the HTTP server add to it.
3. **Round trips.** Per batch one `UPDATE` per touched source (about 200 per batch of 200 at 2,000 sources, `executemany`) was the largest CPU consumer of the Python side
   (it took 66 -> 35 us per message when replaced by one statement) and a per-source `INSERT` for every new source.
4. fsync latency of the commit (one per batch, about 10 per second).

I cannot say which of 1, 2 or 4 produced the 27 s on the cluster. All of them are addressed, and the writer now exports what is needed to tell.

### What changed (metrics-service 1.1.1)

* **Housekeeping thread** (`MS_HOUSEKEEPING_THREAD`, default true; chart `writer.housekeepingThread`): status publication, resync poll, partition maintenance and anti-entropy run in
  their own thread (`Ingest._housekeeping_loop`, tick 0.5 s). The ingest thread only does `get_batch -> decode -> apply`. An exception in housekeeping is logged, counted
  (`housekeeping_errors_total`), followed by a 5 s pause, and never stops ingest. `false` restores the inline behaviour. Partition DDL (`Partitions.create`) is serialised by a lock because
  two threads can now create partitions.
* **One statement instead of N**: the touched-sources update (`UPDATE sources ... FROM unnest(...)`) and the new-source insert (`INSERT ... SELECT FROM unnest(...)`).
* **`synchronous_commit = off` on the applier session only** (`MS_WRITER_SYNC_COMMIT`, default `off`; chart `writer.synchronousCommit`; allowed `off|local|on`). Safe because the cursor is in
  the same transaction as the rows: after a PostgreSQL crash that loses the last few commits, `last_seq` is rewound together with the rows, the writer resubscribes from there and
  replays (`ON CONFLICT DO NOTHING`, SRT guarded by `last_t`/`samples`, anti-entropy repairs legacy blocks). Other sessions (API, CronJobs, DDL) keep `on`; the setting dies with the
  session (`Applier.reset()` closes the connection and the pool discards closed ones; a test checks that a pool borrower still sees `on`).
* **Writer CPU request 200m -> 500m** (`writer.resources.requests.cpu`, no limit). If the bench namespace quota cannot admit it, revert to 200m; the other changes stand on their own.
* **Telemetry** (all under `/metrics` of the writer, prefix `metrics_writer_`): `batch_messages` (histogram, messages per DB batch), `apply_seconds` (histogram, DB time per batch),
  `housekeeping_seconds` (histogram), `queue_depth` (gauge, messages buffered locally), `housekeeping_errors_total`; `lag_seconds` keeps its name and gets buckets 15, 20, 60 (so p99 between 10
  and 30 s is no longer one bucket). `rows_noop_total` and every existing metric are unchanged.
* Batch size and max wait are unchanged and configurable: `MS_BATCH_MAX` (1000), `MS_BATCH_MS` (100). The get-batch already returns immediately with up to 1000 when a backlog exists.

### Connections (cap 3 per pod, not exceeded)

Applier session (1, never returned) + at most one transient borrower on the ingest thread (partition check, `windows()` every 5 s) + at most one in the housekeeping thread = 3. The HTTP
`/readyz` of the writer is a possible fourth borrower; `PgStore.ready()` already treats "all connections lent out" as ready (tested in 1.1.0), and anything that waits is bounded by the pool
timeout. The chart still refuses `writer.poolMax: 4`.

### Is more than one writer needed? No.

The writer is one Deployment, `replicaCount: 1`, no HPA, no KEDA (user decision Q4: one ordered consumer). Two pods exist only during a rollout (`maxSurge 1`) and are serialised by the row lock
on `ingest_state`. A second writer would not add throughput: both would apply the same stream in order under one lock. Real parallelism would need a stream partitioned by source hash with one
cursor per partition (schema change, per-source ordering preserved only within a partition); not justified while one writer has the headroom measured above. If the figures below still
fail with `apply_seconds` p99 > 0.5 s, the first levers are `MS_BATCH_MAX` 2000 and CPU, not replicas.

### Residual risk

* Root cause not proven (see the decision table in section 5). 
* The local buffer between the NATS callback and the ingest thread is an unbounded `queue.Queue` (`queue_depth` shows it). It drains into memory as fast as JetStream delivers, so the server
  never sees back-pressure; a long backlog (a writer down for 15 minutes at 2,000 msg/s is 1.8 M messages, about 3 GB of Python objects against a 1 Gi limit) would OOM the pod. Not touched
  because the fix (a bounded buffer with flow control, or a pull consumer) cannot be verified without a NATS server. Recommended before production sizing at 2,000 sources.
* `synchronous_commit off`: a PostgreSQL crash can lose up to about 3 x `wal_writer_delay` (default 600 ms) of commits, which are replayed from the stream (retained 15 min at 2,000 sources).

---

## 2. G10 (a): metrics-service 503 after 7.16 s

### Facts from the code

* Both services use the same design: `psycopg_pool.ConnectionPool(timeout=5)`, `store._conn()` -> `pool.connection(timeout=5)`, `PoolTimeout` -> 503 + `Retry-After: 1`, in-flight semaphore 32 that
  rejects at once. The paths used by `70-g10-pg-caps.sh` for metrics-service (`/readyz`, `/v1/metrics/stats`, `/api/metrics`) take **one** connection each, so the pool wait of a single request is
  bounded by 5 s (reproduced locally with a scaled timeout: 503 at 2.10 s for a 2 s timeout, `tests/test_fix_tg10.py`). A 7.16 s answer is therefore not the pool timeout of one `getconn`.
* Defect found (real, but not on the measured paths): psycopg_pool applies `timeout` to **each** `getconn`. Most metrics-service requests need several connections one after the other
  (`/series`: source key, raw floor, the query; `/bitrates`: up to five). Such a request could wait 5 s, work, and wait 5 s again, so its 503 could come after any multiple of 5 s.
* Both services serve with `ThreadingHTTPServer` whose `listen()` backlog is **5** (`socketserver.TCPServer.request_queue_size`). With 40 clients that reconnect after every response
  (urllib, no keep-alive) and an accept thread that needs the GIL while 32 handler threads run Python, completed handshakes overflow the backlog; Linux then drops the final ACK / SYN and
  the client retransmits at **1 s, 3 s, 7 s**. 7.16 s = 7 s ladder + 0.16 s of service. alarm-service's handlers finish in a millisecond so the queue never builds (0.005 s); metrics-service's
  `/api/metrics` (cross-join per source) and `/v1/metrics/stats` (catalog counts) are 100-1000x slower. I could **not reproduce** the 7 s step on macOS loopback (different TCP stack), so
  this is the best-matching hypothesis, not a measured cause. `pgcaps.fire` measures from before `urlopen`, i.e. it includes connect time and retransmits.

### What changed

* **Per-request wait budget** (`PgStore.begin_request/end_request`, metrics-service and alarm-service): the TOTAL time one request may wait for pool connections is `poolTimeoutSeconds`; working
  time on a borrowed connection does not count; a spent budget still takes an idle connection (10 ms minimum, because psycopg_pool refuses `timeout <= 0` even for an idle connection). Threads outside a
  request (writer, outbox, CronJobs) always get the full timeout. Tested with a fake pool (exact timeouts passed) and against PostgreSQL (a request behind a busy pool: 503 at about
  1.3 s with a 1 s timeout; the old per-getconn behaviour gives 1.9 s, verified by disabling the budget).
* **`MS_HTTP_BACKLOG` / `AL_HTTP_BACKLOG`** (128; chart `config.httpBacklog`): `make_server()` sets `request_queue_size` for the API (and the health servers of the writer/ingest). The kernel caps it at
  `net.core.somaxconn`.
* **`busy_503_seconds`** (timing: count, sum, max) in both APIs (`metrics_api_busy_503_seconds_max`, `alarms_api_busy_503_seconds_max`): the server-side time of every pool 503. If the
  gate's client-side max stays > 6 s while this max is <= 5.x s, the extra time is outside the handler (accept queue / network).

### Residual risk

If the 7 s was something other than the accept backlog the gate may still fail; the pair (client max, `busy_503_seconds_max`) separates "waited in the pod" from "waited before the pod". The in-flight limit
(32) still lets 29 handler threads wait for 3 connections for up to 5 s each by design; lowering `api.maxInflight` to, say, 8 would make most excess requests fail at once (G10 only needs <= 6 s).

---

## 2b. G10 (a), second round (1.1.1 on the cluster: client max 503 7.12 s, 658 x 503, pod counters: 29 busy 503s, `busy_503_seconds_max` 5.0004 s, sum 145 s)

### How the 7.12 s is measured (1.1.1 and earlier `pgcaps`)

`70-g10-pg-caps.sh` runs `si_loadgen pgcaps` inside the collector pod against `http://metrics-service-api.<ns>.svc:80` (one pod, through the Service) with paths `/readyz,/v1/metrics/stats,/api/metrics`
(alarm-service: `/api/alarms/facets,/v1/alarms/stats,/readyz,/api/alarms/summary`), 1,000 requests, 40 threads. `fire()` was `urllib.request.urlopen` per request: **a new DNS resolution
(cluster DNS, ndots:5, A+AAAA), a new TCP connection through kube-proxy and the whole response are inside the timed section**; no retry. So `max_503_s` = DNS + connect (+ any SYN
retransmit) + accept wait + thread start + handler + write. The two services are NOT equally heavy: alarm-service's paths are millisecond queries (the pool never runs dry: no pool wait at all, which is
why its 503s are all 0.008 s), metrics-service's `/api/metrics` (a `LATERAL` per source over `samples_1s`, up to 500 rows each, tens of thousands of dicts serialised to JSON in Python) and
`/v1/metrics/stats` are 100-1000x heavier.

### Every path that can return 503 in the metrics-service API (1.1.1) and its duration

| Path | Where | Counted in 1.1.1 | Duration |
|---|---|---|---|
| in-flight limit (`maxInflight` 32, non-blocking semaphore) | `_guard` | `http_rejected_inflight_total` only | immediate |
| pool wait exhausted (`PoolTimeout`) | `_guarded` | `db_pool_timeouts_total`, `busy_503_seconds` | up to the 5 s budget |
| live source unavailable (`Unavailable`) | `_guarded` | log line only | upstream timeouts |
| other `psycopg.Error` -> legacy fallback or `database unavailable` | `_db_down` | `db_errors_total` | query time |
| relayed upstream 503 (`UpstreamError`) | `_guarded` | none | upstream time |
| `/readyz` with the pool not at the cap (`PoolTimeout` after its 1 s wait, or a DB error) | `_get` | none | about 1 s |
| the kernel/Service before the handler | not in the pod | none | SYN retransmit 1 / 3 / 7 s, DNS timeouts 1-5 s |

### The 630 uncounted 503s (explained, reproduced) 

They are the **in-flight sheds**: 40 concurrent requests against `maxInflight` 32 means the 8 surplus ones are refused at once, and every time one of the 29 waiters times out the client immediately
sends the next one while 32 are still in flight. Those are counted by `http_rejected_inflight_total`, not by `busy_503_seconds`, which only timed the pool timeout. Reproduced locally
(`repro_503`: pool cap 3, 40 concurrent, 1,000 requests, slow queries): **29 pool timeouts and 663 x 503**, almost the cluster's 29 / 658 (29 = 32 admitted - 3 that hold a connection, the first wave), the
rest immediate, max 503 time 2.03 s for a 2 s pool timeout, no extra time. So the counts are explained by the code; the extra time is not reproducible on a laptop.

### The extra 2 s: what the evidence allows

The pod measured the pool timeout from the start of the handler (`started` in `_guarded`) to the exception: 5.0004 s for all 29, sum 145 s = 29 x 5.0. The client saw 7.12 s for some 503. The difference
is therefore outside the measured interval: before the handler started (DNS, connect, SYN retransmit, the accept thread getting the GIL, the handler thread being scheduled) or between the exception and the
bytes leaving (log line, `_send`). Two facts make a delay **before** the handler the best fit: (1) the pool wait is bounded and measured at 5.0004 s; (2) the same wave that produces the 29 pool timeouts is
the moment three threads are serialising big answers in Python (GIL held in long stretches) while 29 threads wake at once and the client opens the next 29-40 connections, so accept and thread start
are starved; a request whose handler starts 2 s late and then waits its full 5 s budget is a 7 s 503 that the pod itself times at 5.0 s. I cannot prove which of DNS / accept / thread start it was
from the logs I have; the ones that can be told apart are now measured (below).

### What changed (metrics-service 1.1.2, alarm-service 1.1.2, si-loadgen 0.1.13)

Real defects in the service, fixed:
* **Every 503 is counted and timed** (item 4): `http_503_total`, timing `http_503_seconds` (handler start -> response, count/sum/max), `http_503_by_reason_total{reason="inflight|pool|upstream|db|readyz"}`; the hook is
  `send_response(503)`, so a path added later is counted too. API prefix `metrics_api_` / `alarms_api_`.
* **The wait budget starts at accept()**, not at the handler: `make_server` stamps the accept time, the handler thread reports its start delay (`take_accept_delay`, charged to the first request
  of a connection only) and `begin_request(already_waited)` starts the budget from it. A handler that started 2 s late now waits at most 3 s, so the 503 comes at 5 s from accept instead of 7 s. A start more
  than the whole timeout late gets a 10 ms pool try and an immediate 503 when the pool is busy.
* **`sys.setswitchinterval(0.001)`** in the API (`MS_SWITCH_INTERVAL_S`; CPython default 5 ms), so threads waking from a pool wait and the accept thread get the GIL sooner while a few threads serialise big answers.
* **`/readyz`**: `borrowed` is raised only after a connection is handed over, so between two handoffs it read below the cap, a `/readyz` that had waited its 1 s got `PoolTimeout` and answered 503 for a busy pod
  (a third of the burst's requests are `/readyz`). Now "somebody holds a connection and none is free" counts as busy (`_pool_exhausted`), both services.
* **Observability**: every response has `X-SI-Handler-Ms` and `X-SI-Accept-Delay-Ms`.

Measurement defect, fixed in **si-loadgen 0.1.13 (separate commit)**: the timed section contained a DNS lookup per request and gave no breakdown. `pgcaps` now resolves the service once (requests go to the
IP with the original `Host` header; closes the DNS part of any such delay), times connect / first byte / total per request, and outputs `worst_503 {connect_s, ttfb_s, total_s, handler_ms, accept_delay_ms,
outside_handler_s}` and `status_counts`. `max_503_s` remains the total of the slowest 503 and the gate is unchanged. Not changed (not my files): the path list of `70-g10-pg-caps.sh`; if the heavy
`/api/metrics` keeps producing GIL storms, replacing it with `/v1/metrics/sources/<id>/series?...` or lowering `api.maxInflight` to 8 are the next options (G10 only asks for 503 <= pool timeout + 1 s).

### What the deployer should measure (one metrics-service API pod, directly, bypassing Service and DNS)

```
NS=<scratch ns>; KB="kubectl --kubeconfig=<k3s.yaml> -n $NS"
POD=$($KB get pod -l app.kubernetes.io/name=metrics-service-api -o name | head -1)
IP=$($KB get $POD -o jsonpath='{.status.podIP}')
# 1. idle baseline: connect / first byte / total of the three paths, one at a time (from the collector pod; reuse its shell)
FMT='%{http_code} dns=%{time_namelookup} connect=%{time_connect} ttfb=%{time_starttransfer} total=%{time_total}\n'
for p in /readyz /v1/metrics/stats /api/metrics; do $KB exec deploy/c14-collector -- curl -s -o /dev/null -D - -w "$p $FMT" http://$IP:8080$p | egrep -i "^(HTTP|x-si-|/)"; done
# 2. same through the Service name, to see the DNS + kube-proxy share
SVC=http://metrics-service-api.$NS.svc:80; for p in /readyz /v1/metrics/stats /api/metrics; do $KB exec deploy/c14-collector -- curl -s -o /dev/null -w "$p $FMT" $SVC$p; done
# 3. while the burst runs (start 70 first), sample a 503 against the pod every second and print the slowest few
$KB exec deploy/c14-collector -- sh -c 'for i in $(seq 1 120); do curl -s -o /dev/null -D /tmp/h -w "%{http_code} connect=%{time_connect} ttfb=%{time_starttransfer} total=%{time_total}\n" http://'$IP':8080/v1/metrics/stats; grep -i "x-si-" /tmp/h | tr "\r\n" "  "; echo; sleep 1; done' | paste - - | sort -t= -k4 -n -r | head
# 4. pod-side counters after the burst
$KB exec $POD -- python -c "import urllib.request;print(urllib.request.urlopen('http://127.0.0.1:8080/metrics').read().decode())" | egrep "http_503|busy_503|http_rejected|db_pool_timeouts|http_requests_total"
# 5. accept queue on the pod during the burst (listen backlog and overflows)
$KB exec $POD -- sh -c 'cat /proc/net/netstat | grep -i TcpExt | head -2; cat /proc/sys/net/core/somaxconn'
```
Reading: for every slow 503, `curl total - X-SI-Handler-Ms/1000` is the time outside the handler; `connect` large = SYN/accept queue (kernel, check `ListenOverflows` / `ListenDrops` in `TcpExt` of step 5);
`dns` large (step 2 vs 1) = cluster DNS; `X-SI-Accept-Delay-Ms` large = handler thread start / GIL; `http_503_seconds_max` ~5 with total ~7 = delay before the handler. Expected after 1.1.2/0.1.13: `worst_503.total_s`
<= 6, with `outside_handler_s` < 1; if not, the breakdown names the part.

---

## 3. G10 (b): connections do not fall back to `min_size` (both services)

### Evidence

`si_loadgen.pgcaps.run` samples `pg_stat_activity` (by `application_name`) **once, 150 s after the burst** and requires `max(count) <= min_size x pods` (= 1). Both services had `max_idle` 120 s, `min_size`
1, `check_connection` on and nothing else (`MS_DB_POOL_MAX_IDLE_S` default 120, not wired in the chart; alarm-service had it hard-coded).

psycopg_pool 3.2.6 (`pool.py` `_shrink_pool`, `ShrinkPool`): a task runs **every `max_idle` seconds**; on each run it closes **one** pooled connection, and only if the pool
had at least one unused connection during the whole preceding interval (`_nconns_min > 0`) and `_nconns > min_size`. `max_idle` is therefore not "close a connection after it was idle that long":
it is the tick of a one-connection-per-tick shrinker. After a burst that kept all 3 busy the first tick sees `_nconns_min == 0` and does nothing, the next closes one (3 -> 2), the next one
more (2 -> 1). Measured with the real library against PostgreSQL (`max_idle` 4 s, 12 threads for 5.2 s, server-side count): 3 -> 2 at **1.7 x max_idle**, 2 -> 1 at **2.7 x max_idle**, three times in a row.
With `max_idle` 120 s that is about 324 s (worst case 360 s) against a 150 s wait. So the **service configuration and the measurement assumption were both wrong together**: "back to
min after max_idle" is not what the library does; the gate (150 s) is only reachable with `max_idle` <= about 50 s. The service does shrink, just slowly; the pool is not leaking (the unit tests of 1.1.0 show
`in_use` returns to 0).

### What changed

* `max_idle` 120 -> **30 s** for the capped pools of both services (`MS_DB_POOL_MAX_IDLE_S` / new `AL_DB_POOL_MAX_IDLE_S`, chart `database.poolMaxIdleSeconds`, default 30; code defaults also 30 and
  tolerant of the empty string a `--reuse-values` upgrade renders). Worst case 3 -> 1 is now about 90 s (3 ticks) < 150 s. Cost: an idle pod reconnects (one PostgreSQL connection set-up) after at
  most 30 s of quiet; negligible. `max_lifetime` 1800 s, `min_size` 1, `check_connection` unchanged.
* Tests: `PoolShrink` in both services runs the real pool with `max_idle` 0.6 s against PostgreSQL and asserts the server-side count goes 3 -> 1 within 3.6 ticks.
* **si-loadgen 0.1.12 (separate commit)**: `pgcaps` polls the counts every 5 s up to 150 s instead of one sample at 150 s, and reports `idle_seconds_to_min`. Same pass criterion (`idle_returns_to_min`),
  but a slow pool is now distinguishable from one that never shrinks. The measurement was not the cause; this commit is optional for the gate to pass (the services alone make 150 s enough) and is what
  makes a fail diagnosable. It needs a rebuilt `si-loadgen` image because `pgcaps` runs inside the collector pod.

---

## 4. Files

(Round 1 file list) `services/metrics-service` (config, store, api, applier, ingest, metrics, partitions, nats_source, writer_app, new httpserver, tests/test_fix_tg10.py: 20 tests, CHANGELOG, VERSION, pyproject),
`services/alarm-service` (config, store, api, ingest_app, __main__, new httpserver, tests/test_fix_tg10.py: 8 tests, CHANGELOG, VERSION, pyproject),
`deploy/metrics-service`, `deploy/alarm-service` (values, deployment templates, Chart 0.2.1 / appVersion 1.1.1), `tests/cycle14-fix/test_charts.py` (helm render checks), `services/si-loadgen` (pgcaps,
0.1.12), this document. API, schema, routes and the existing 85 metrics-service and 93 alarm-service tests are unchanged and pass.

Local test commands (Python >= 3.11, psycopg 3, psycopg-pool, nats-py, numpy, srt, defusedxml, psutil, openpyxl, xlrd, xlwt, PyYAML, helm; a throwaway PostgreSQL):

```
export MS_TEST_DB_URL=postgresql://user@host:port/db AL_TEST_DB_URL=$MS_TEST_DB_URL
export PYTHONPATH=$PWD/services/legacy-bridge/src:$PWD/services/metrics-service/src:$PWD/services/alarm-service/src:$PWD/services/si-loadgen/src:$PWD/src
(cd services/metrics-service && python -m unittest discover -s tests -t .)      # 105 tests
(cd services/alarm-service   && python -m unittest discover -s tests -t .)      # 101 tests
(cd services/si-loadgen      && python -m unittest discover -s tests -t .)      # 133 tests
python -m unittest discover -s tests/cycle14-fix -p "test_*.py"                  # 6 tests (helm)
```

## 5. Deployer steps (the cluster is not touched by this branch)

1. Build and push (Kaniko, as for 1.1.0) `metrics-service:1.1.1-<sha7>`, `alarm-service:1.1.1-<sha7>` and `si-loadgen:0.1.12-<sha7>` (the last one for the polling `pgcaps`; the collector
   pod must be rolled with it: `05-setup.sh` / helm upgrade of the bench chart with the new `C14_TAG_LOADGEN`).
2. **G10 first** (shorter): `C14_TAG_ALARM=1.1.1-<sha7> C14_TAG_METRICS=1.1.1-<sha7> ... tests/cycle14/70-g10-pg-caps.sh`. Expected per release:
   `peak_per_pod <= 3`; `max_503_s <= 6.0` (typical: well under 5.5) and `hung == 0`; `idle_returns_to_min: true` with `idle_seconds_to_min` about 60-100 (never above 150); server total peak < 65;
   writer lag during the burst < 5 s. Before the load, in the collector pod, `curl` each API pod's `:8080/metrics` once after the run and record `*_busy_503_seconds_max`.
3. **G8**: `C14_TAG_METRICS=1.1.1-<sha7> ... tests/cycle14/60-t-telemetry.sh` (2,000 sources, 35 min). Expected: lag p99 and max < 5 s (the target is < 1 s: `apply_seconds` p99 below
   0.25 s and `queue_depth` near 0), rows stored = 4.2 M (0 lost), `rows_noop_total` 0 for a clean run. Then `kubectl exec` the writer and read `/metrics` once.
4. G11 figures are unaffected (the NATS bytes per message and rows are the same).

### If a gate still fails: what the new metrics say

| Observation | Meaning | Next lever |
|---|---|---|
| G8: `apply_seconds` p99 > 0.5 s, `batch_messages` mostly 1000, `queue_depth` grows | the database path is the limit | `MS_BATCH_MAX` 2000, check PostgreSQL I/O (`pg_stat_wal`, disk), `writer.synchronousCommit` already off |
| G8: `apply_seconds` small, `queue_depth` grows, writer pod CPU at its request | CPU starved | raise `writer.resources.requests.cpu`; look at the nats-loop thread (GIL) |
| G8: `apply_seconds` small, `queue_depth` small, lag still high | delay is before the writer (synthesizer ts vs. NATS delivery) | measure `ts` to publish-ack in `synth.py`; lag is `applied_at - row ts`, row ts is set before `js.publish` awaits its ack in batches of 500 |
| G8: `housekeeping_seconds` p99 in seconds | anti-entropy/status are slow but no longer on the loop | informational; `MS_ANTI_ENTROPY_S` / `MS_ANTI_ENTROPY_ALL_S` can be lengthened |
| G10 a: client max 503 > 6 s, `busy_503_seconds_max` <= 5.x | time spent before the handler (accept queue, network) | check `net.core.somaxconn`, `ss -ltn` Recv-Q on the pod, lower `api.maxInflight` |
| G10 a: `busy_503_seconds_max` > 6 | a wait outside the pool budget in the handler | read the pod log lines `http ... ms=` of the 503 requests |
| G10 b: `idle_seconds_to_min` null with `max_idle` 30 | something else holds a connection | `pg_stat_activity` state/`query_start` of the extra backend; check the writer `application_name` is not in `--app-like` |
