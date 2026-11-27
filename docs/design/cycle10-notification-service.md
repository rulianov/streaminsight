# Cycle 10: notification-service, implementation design

**Status: DESIGN (2026-11-06).** Design only; nothing is coded, deployed or applied. Shared-file edits are proposed in
`archive/cycles-0-25:docs/cycle10-shared-snippets.md`.

Parent plan: `docs/migration-plan.md` 4.2 row 8, 4.3 ("alarm -> notification"), cycle 10. Patterns reused: cycle 7 (bridge, ordered consumer with
the cursor in PostgreSQL, outbox, `ApiHandler` subclass), cycle 9 (one more bridge release built from the same image), cycle 11 (Secret RBAC), cycle 13
(Lease leader `leader.py`, KV watch `natshub.py`/`kvcache.py`, the `record` annotation).

Inputs checked (read-only, 2026-11-06):
- `src/streamscope/notify.py` (876 lines), `tests/test_notifications.py` (9 tests; it lives in `./tests`, not `./src`), `store.py:215-295` (listeners),
  `monitor.py:1726-1790` (wiring, `streams()`), `app.py:123-134, 365-373`, `health.py:75-131`, `static/app.js:5599-5640`.
- `services/alarm-service` (the `recorded_event` envelope, `AL_PUBLISH_RECORDED`), `services/legacy-bridge/src/legacy_bridge/tables.py` (one table per
  process), `services/source-controller/src/source_controller/{leader,kvcache,natshub}.py`, `deploy/platform/nats/streams.yaml` (the `SOURCE_STATE`
  bucket exists, TTL 90 s).
- Production `GET /api/notifications` only (summarised, no secret printed): **enabled, 1 Telegram channel, 1 rule** (P1 alarms + input state + health,
  resolved, `repeat_window_s` 900 with digest, 1 input `APBIO-vDCM-PATCH-TEST`), `group_window_s` 5, `max_per_minute` 10, no heartbeat,
  no `public_url`, `instance_name` empty, so payloads show **`localhost.localdomain`** (`default_instance`). 22 sent, 0 failed.
- Staging legacy-core `GET /api/notifications`: **disabled, 0 channels, 0 rules**; `default_instance` `tsanalyzer`. Staging therefore sends nothing today.
- Not checked: production timezone. `ssh` to production was refused by this session's permission policy (open question Q5).
- `chat.json` (grep only) confirms the intent: one notification per burst, a digest per window while a storm lasts, input flaps folded into the digest,
  and recovery sent only if its "down" was sent.

## 0. Decisions at a glance

| Topic | Decision | Why |
|---|---|---|
| Code reuse | Vendor `notify.py`'s pure parts **verbatim**: `render`, `normalise`, `normalise_channel`, `public_channel`, `instance`, `http_request`, `_when`, `_duration`, `_short`, `_hint`, all constants. An AST identity test against `src/streamscope/notify.py` guards them. Port the `Notifier` engine (`_alarm`, `_health`, `_gate`, `_route`, `_watch_inputs`, `_reason`, `_input_event`, `_expire`, `_digest`, `_flush`) line by line into `engine.py`. The state moves out of instance attributes into a `State` object that is persisted. | Byte-equal payloads come from running the same `render` and `json.dumps(payload)`. Cycles 7, 11 and 12 used the same pattern. |
| Shape | One Deployment, **2 replicas**. Every replica serves the HTTP API, which is stateless and reads PostgreSQL. **Only the Lease holder runs the dispatcher** (ingest, input watch, windows, flush, senders, heartbeat). | The plan says 1 active + 1 standby. Rules, grouping, rate limits and windows are global state, so a single writer is simplest. |
| Leader | Lease `notification-service` in `streaminsight-staging`, 15 s duration, 10 s renew, 2 s retry. A copy of source-controller's `leader.py`. A lost Lease makes the process exit at once. **Plus a PostgreSQL fencing epoch**: on takeover the new leader runs `UPDATE leader SET epoch=epoch+1`. Every dispatcher transaction checks the epoch and aborts on a mismatch. | A Lease alone does not fence a paused old leader. The epoch makes its late commits fail. The approach is portable, and cycles 11 and 13 already use it. |
| Alarm input | JetStream **ordered consumer** on `EVENTS`, filter `si.v1.alarm.recorded`, starting at `last_seq + 1`. `last_seq` is stored **in the same PostgreSQL transaction** as the state changes and outbox rows the batch produced. A dedupe table is keyed by the recorded `Nats-Msg-Id` (`alarm-service/alarms/<id>/<repr(ts)>/recorded`) and kept 24 h. | The cycle 7 pattern gives effectively-once processing. The dedupe table catches a republish by alarm-service outside the 2-minute dupe window. Deviation from plan 4.3, which says "durable consumer": with the cursor in the DB, a durable adds nothing. |
| Health input | A second ordered consumer, filter `si.v1.health.event`, with its own cursor. Until cycle 15 the publisher is a **new bridge release `legacy-bridge-events`** that tails legacy's `events` table (reserved in cycle 7, section 6). | The production rule has `health: true`, so health notifications must keep working before cycle 15. |
| Input-state input | KV `SOURCE_STATE`, key = CR name. **Per source, the feed follows the CR's `streaminsight.io/record` annotation**: `probe` (with `engine=probe`) uses the probe's entries (`engine_hint=probe`, `active=true`, `shadow=false`). Anything else uses the **legacy entry written by a new bridge release `legacy-bridge-status`**, which polls legacy-core `GET /api/status` every 2 s and writes one entry per source (`engine_hint=legacy`). | Cycle 13's `kvcache.py` already expects bridge-fed legacy entries in `SOURCE_STATE` under the CR name, without `engine_hint == probe`. Following `record` keeps the watch fed from legacy until a source flips (the brief). `/api/status` is exactly the list the monolith's watch reads (`app.py:123`, `monitor.py:1775`). |
| Key collision | `legacy-bridge-status` **skips sources whose CR has `record=probe`**. It lists LiveSources every 10 s with a read-only Role. Consumers also filter by `engine_hint`, so the window of up to 10 s around a flip is harmless. | Probe and bridge would otherwise write the same key in turn. |
| Digests and state | Persisted in PostgreSQL database/role **`notify`**: repeat windows (the digests), `active` (recovery gating), `pending` (group buffer), `sent_times` (rate limit), input detector state, cursors, outbox and delivery log. They are written in **one transaction per tick** (0.5 s, as the monolith). | A leader kill then loses neither a digest count nor a "down" state, and does not repeat them. |
| Delivery | Transactional **outbox** `deliveries`: the rendered body (without URL), an idempotency key, the item keys and a state. One serial sender per channel, as the monolith's per-channel thread. The default retry is **parity**: 3 attempts, wait `Retry-After` or `2 x attempt` s (at most 60 s), then state `dead`, visible and retryable through `/v1`. | Same behaviour and log as legacy. A dead letter makes failures visible and replayable instead of silently lost. |
| Exactly-once-ish | Processing is effectively-once (cursor + state + outbox in one transaction). Sending is at-least-once **only for a request in flight at a hard kill** ("in doubt"). Policy `NT_INDOUBT_POLICY=resend` (default) or `drop`. A graceful stop finishes in-flight sends before releasing the Lease. | Slack, Teams and Telegram webhooks take no idempotency key, so a send interrupted after the platform accepted it cannot be detected. The window is one HTTP round trip. |
| Webhooks | Secret **`si-notify-webhooks`**, one key per channel (`<cid>.url` or `<cid>.bot_token`). It is created empty at install, never in git or values files, with `helm.sh/resource-policy: keep`. The Role allows `get`, `update` and `patch` on **that `resourceName` only**: no list, watch or create. PostgreSQL holds only `hint` and a SHA-256 fingerprint. | RBAC can scope get/update/patch by name but not create, list or watch ([K8s RBAC, "Referring to resources"](https://kubernetes.io/docs/reference/access-authn-authz/rbac/)). This is the cycle 11 approach without a VAP, because one fixed name is enough. |
| Never real webhooks in tests | Test mode (`NT_TEST_REDIRECT`, refused unless `NT_TEST_MODE=true`) rewrites every outgoing scheme and host to the in-cluster mock and keeps path and query. On top of that, only fake secrets are used, and the scratch release's NetworkPolicy denies internet egress. | Three independent guards (section 10). |

## 1. What the monolith notifies, and when

`Store.alarm` and `Store.event` call `Notifier.submit` (`store.py:233, 292`). `submit` drops events when settings are disabled, or when the
10,000-entry queue is full (`dropped`). The `notifier` thread runs `tick()` every 0.5 s:

| Kind | Trigger | Item (`subject` / `title` / `text` / `meta`) | Rule filter and gating |
|---|---|---|---|
| Alarm | each stored alarm | stream name (from the watch, else the id) / `ALARMS[code][1]` (else the code) / `message` shortened to 280 chars / `["P<p> · <code>", "PID n (0xNNNN)"?, when(ts), instance]`; severity from priority 1/2/3 = critical/warning/info | `alarms` on, input in `inputs` (empty = all), priority in `priorities` **or** code in `codes`. Codes NO_SIGNAL, INPUT_RECONNECT and INPUT_FAILED are skipped when the rule watches input state and the code is not listed explicitly. `_gate` uses the repeat window per `(rule, "alarm", sid, code)` |
| Health | each `events` row | instance / `HEALTH[base]` (+ ` — recovered` for `_OK`) / message / `[code, when(ts)]`; severity from the event, `ok` for `_OK` | `health` on and severity >= `health_min_severity`. `_OK` is sent only if `resolved` is on and the stateful key (HIGH_CPU, HIGH_MEMORY, SWAP_IN_USE, DISK_LOW, NIC_DOWN) is in `active` |
| Input down | watch every 2 s (section 4) | name / `Input down` / `_reason()` / `["since <when(down_since)>", instance]`, critical | `input_state` on and the input matches; `_gate` per `(rule, "input", sid)`; adds to `active` |
| Input restored | watch | name / `Input restored` / `Receiving again after <dur>` / `["down <when> – HH:MM:SS", instance]`, ok | only if `resolved` is on and the down key is in `active` |
| Digest | `_expire`, when a window with `count > 0` ends and `repeat_digest` is on | `<label> repeated N× in <span>` with `Last: <text>`, or `Input unstable — N more outage(s) in <span>` with `Currently down/receiving`; severity `repeat` | the window reopens while the storm lasts; it is deleted when `count == 0` |
| Heartbeat | every `heartbeat_interval_s` | `GET heartbeat_url`, no body | – |
| Test | `POST /api/notifications/test` | instance / `Test notification` / fixed text; sent synchronously, 1 attempt | – |

Flush (`_flush`): per channel, a batch is sent when its oldest item is at least `group_window_s` old, and at most `max_per_minute` batches per channel
go out in a sliding 60 s. One item gives a single card. Several items give a group card: `"<n> notifications · <k> sources"`, 8 lines plus `+N more`,
and the most severe severity in `ORDER`. Sending uses `http_request`: `json.dumps(payload).encode()`, `Content-Type: application/json`,
`User-Agent: StreamInsight/<ver>`, no redirects, 10 s timeout. 429 and 5xx responses and connection errors can be retried. The log keeps 200 entries,
and the Telegram token is redacted from errors.

**Byte-equality requirements** (all are configuration, not code changes):
- `json.dumps` with default separators and `ensure_ascii=True`.
- `_when` uses `time.localtime` and `%Z`, so the pod's `TZ` must equal legacy's (Q5).
- `instance()` falls back to `platform.node()`, which would be the pod name. The service uses `NT_DEFAULT_INSTANCE` instead: staging `tsanalyzer`,
  production `localhost.localdomain` (Q4).
- `User-Agent` is a header, not the payload: `StreamInsight/<NT_AGENT_VERSION>`, default `0.14.0` (the legacy-core image version).

## 2. Service structure (`services/notification-service/`)

```
src/notification_service/
  notify_vendored.py   # verbatim pure functions + constants (AST identity test)
  engine.py            # ported Notifier logic over State; no I/O; clock injected (ported tests run here)
  state.py             # State dataclasses + PgStateStore (load on takeover, diff-write per tick) + MemoryStateStore (unit tests)
  dispatcher.py        # leader loop: drain consumers -> engine -> watch -> expire -> flush -> one PG txn (state + cursors + outbox + epoch check)
  sender.py            # per-channel asyncio workers over the outbox; heartbeat
  feeds.py             # CR informer (LiveSource, read-only), KV SOURCE_STATE watch, SI_LEGACY_BRIDGE/status; builds streams() for the engine
  secrets.py           # get/update Secret si-notify-webhooks (resourceVersion CAS)
  leader.py            # copy of source-controller leader.py + PG epoch
  api.py               # ApiHandler subclass: GET/POST /api/notifications, /test; /v1/*; /healthz /readyz /metrics
  config.py log.py metrics.py
api/openapi.yaml, api/events/ (consumed schemas copied: alarm.recorded, health.event, state.kv), tests/, Dockerfile, VERSION 1.0.0, CHANGELOG.md
```

The process starts the API and the Lease loop. On becoming leader it loads the state from PostgreSQL, bumps the epoch, starts the consumers, the KV
watch and the senders, then runs the 0.5 s tick. On SIGTERM (leader): stop consuming, run a last tick commit, let in-flight sends finish (at most
10 s), release the Lease (clear `holderIdentity`), exit. **No `flush_all`**: the monolith flushes on shutdown only because its state is in memory.
Here the pending items are persisted and the next leader sends them under normal rate limits.

### 2.1 Configuration (env `NT_*`)

| Var | Default | Notes |
|---|---|---|
| `NT_NATS_URL` | `nats://nats.streaminsight-data.svc:4222` | |
| `NT_DB_DSN` / `NT_DB_SCHEMA` | Secret `notify-db-credentials` / `notify` | the scratch release uses schema `c10scratch` |
| `NT_LEASE_NAME` | release name | |
| `NT_SECRET_NAME` | `si-notify-webhooks` | |
| `NT_DEFAULT_INSTANCE` | `tsanalyzer` (staging) | replaces `platform.node()` |
| `TZ` | legacy-core's | Q5 |
| `NT_AGENT_VERSION` | `0.14.0` | User-Agent |
| `NT_MAX_ALARM_AGE_S` | `3600` | recorded alarms older than this at processing time are skipped and counted (after long outages, or anti-entropy repairs of old rows) |
| `NT_FEED_STALE_S` / `NT_PROBE_STALE_S` | `10` / `10` | section 4 |
| `NT_INDOUBT_POLICY` | `resend` | Q2 |
| `NT_RETRY` | `parity` | `parity` = 3 attempts; `extended` = 2,4,8... up to 300 s for at most 1 h (Q1) |
| `NT_TEST_MODE` / `NT_TEST_REDIRECT` | `false` / unset | redirect is refused unless test mode is on; values files for the main release cannot set it (chart `fail` check) |
| `HTTPS_PROXY` | unset | `urllib` honours it, as legacy does (Q10) |

## 3. Event inputs and contracts

| Input | Subject / key | Producer now | Producer later | Used fields |
|---|---|---|---|---|
| Alarms | `si.v1.alarm.recorded` (EVENTS) | alarm-service 1.0.0 with **`publishRecorded: true`** (Helm value; implemented and unit-tested in cycle 7, off until now). This covers legacy rows (bridge -> alarm-service) and probe rows (`record=probe` pods -> alarm-service). Shadow alarms are never stored, so they never reach notifications | same | `ts`, `source_id`, `data.{alarm_id, priority, code, message, pid}` -> the monolith record `{ts, stream_id, priority, code, message, pid}` |
| Health | `si.v1.health.event` (EVENTS, add `si.v1.health.>`) | **legacy-bridge 1.3.0**, release `legacy-bridge-events`, table spec `events` (`id` INTEGER PK + `ts`, `Nats-Msg-Id legacy-core/events/<id>/<repr(ts)>`); no sync or anti-entropy | node-agent / health-service (cycle 15), same schema with another `origin` | `ts`, `data.{severity, source, code, message}` |
| Source state | KV `SOURCE_STATE` key `<cr-name>` | probe-worker 1.1.0 (`record=probe` pods) and **legacy-bridge 1.3.0 release `legacy-bridge-status`** (legacy sources) | probes only (cycle 16) | `id, name, enabled, status, last_packet_at, error`, plus `published_at` (probe) or `polled_at` (bridge), `engine_hint`, `active`, `shadow` |
| Feed heartbeat | KV `SI_LEGACY_BRIDGE` key `status` | `legacy-bridge-status`: `{polled_at, ok, count, error}` every poll, also on failure | removed at cycle 16 | staleness of the legacy feed |
| Source list | `LiveSource` CRs (informer, `get/list/watch` in `streaminsight-ingest`) | source-registry / follower | same | `spec.sourceId`, `spec.name`, `spec.enabled`, annotations `engine`, `record` |

`si.health.event` v1 (new schema, `services/legacy-bridge/api/events/health.event.schema.json`):
`{"schema":"si.health.event","v":1,"id":"<uuid5 of msg id>","ts":<row ts>,"source_id":"<row source>","producer":"legacy-bridge@1.3.0","data":{"origin":"legacy","legacy_id":<id>,"severity":"...","source":"...","code":"...","message":"...","bridged_at":<f>}}`.

Bridge-fed state value: the legacy `/api/status` item (it already excludes passphrases through `public_config`) plus
`{"origin":"legacy","engine_hint":"legacy","polled_at":<f>,"producer":"legacy-bridge@1.3.0"}`. It is capped at 64 KiB like the probe's value
(`metrics.pid_packets`, `pes_timing` and `pid_names` are dropped, and `truncated:true` is set). The key is `cr_name(id)`, a copy of
`source_registry.crmap.cr_name`, and a unit test asserts it equals the original. The status poll uses
`http://legacy-core.streaminsight-ingest.svc:80/api/status` with a 3 s timeout. The response is about 66 KB every 2 s, the same load as one open UI tab.

Compatibility: tolerant reader (unknown fields are ignored). Envelope `v` 1. Every input is consumed by subject major `si.v1.*`.

## 4. Input-down detector and debounce

The engine's `_watch_inputs` is the monolith's, unchanged, running every 2 s. It is fed by `feeds.streams()`, which builds the list the monolith's
`self.streams()` returned:

```
for cr in LiveSource informer:                     # source universe = CRs (the follower mirrors legacy's config into them)
  if record(cr) == "probe" and engine(cr) == "probe":
      e = newest SOURCE_STATE[cr] with engine_hint=probe, active, not shadow
      if e is None or now - e.published_at > NT_PROBE_STALE_S:     # pod dead or replaced; the KV TTL of 90 s also removes it
          item = {id, name, enabled: spec.enabled, status: "restarting", last_packet_at: last known, snapshot_at: now}   # = legacy "worker missing"
      else: item = e (snapshot_at = e.published_at)
  else:                                              # legacy is the record
      if legacy feed stale (SI_LEGACY_BRIDGE/status older than NT_FEED_STALE_S, or ok=false): skip this source this tick (state frozen)
      e = SOURCE_STATE[cr] with engine_hint=legacy; if missing: skip (frozen)
      item = e (snapshot_at = e.polled_at)
  yield item
```

Debounce, unchanged from `notify.py`:
- A source is good when `status == "running"`, `last_packet_at` is set and **`snapshot_at - last_packet_at <= 3.0` s** (`SIGNAL_LOSS_S`).
- **Down** when not good for `input_down_after_s` (5-3600 s, default 15), counted from `bad_since` = the last packet if it was under 1 h ago, else now.
- **Restored** after `RESTORE_AFTER_S` = 5 s of continuous good.
- `STARTUP_GRACE_S` = 30 s, which **applies only on a cold start** (no persisted detector state). A takeover loads `inputs` from PostgreSQL and
  resumes without grace, so a failover neither repeats "Input down" nor misses one.
- Disabled sources and sources without a CR are dropped from the state, as in the monolith.

Deviations, deliberate and tested:
1. Freshness is measured against the snapshot time, not the service clock. Feed latency is up to 2 s for the bridge poll plus KV delivery, and
   measuring against the service clock would flap the 3 s rule.
2. A stale legacy feed freezes legacy-record sources instead of declaring them down. This is parity: the monolith skips the watch when
   `streams()` fails (`notify.py:671`), and a dead legacy-core notifies nothing either. Metric `notify_feed_stale{feed}`.
3. A stale or missing probe entry becomes `status: "restarting"`, which is legacy's state for a configured input without a worker.
   `_reason` then says "Receiver restarting".
4. Detection latency is up to 4 s later than legacy (2 s poll + 2 s watch). "No packets for N s" can read up to 2 s higher. Live comparisons
   allow ±2 s; the replay gates are exact.

The flip from `record=legacy` to `probe` keeps the detector state, which is keyed by source id. Cycle 16 order: flip `record=probe` first, then disable
the input in legacy. Otherwise legacy's `disabled` would drop the state.

## 5. Data (database `notify`, owner role `notify`)

```sql
settings(id int PK CHECK (id=1), cfg jsonb NOT NULL /* normalised, url/bot_token removed */, revision text NOT NULL,
         secret_rv text, updated_at timestamptz, updated_by text)
leader(id int PK CHECK (id=1), epoch bigint NOT NULL, holder text, since timestamptz)
ingest_state(consumer text PK /* 'alarm' | 'health' */, last_seq bigint NOT NULL)
seen(key text PK, at timestamptz NOT NULL)                                      -- dedupe, pruned after 24 h
inputs(source_id text PK, down bool, bad_since float8, good_since float8, down_since float8)
names(source_id text PK, name text)
windows(rule_id text, key text[], until float8, count int, first float8, last float8, sample jsonb, PRIMARY KEY (rule_id, key))   -- digests
active(rule_id text, key text[], PRIMARY KEY (rule_id, key))
pending(id bigserial PK, channel_id text, item jsonb, queued float8, item_key text)
sent_times(channel_id text, ts float8)
deliveries(id bigserial PK, kind text /* notify|test|heartbeat */, channel_id text, idem_key text UNIQUE, body jsonb, title text, subject text,
           count int, item_keys text[], cfg_snapshot jsonb /* render inputs minus secrets */, state text /* queued|sending|sent|failed|dead */,
           attempts int, next_at float8, epoch bigint, created_at float8, finished_at float8, last_error text)
channel_stats(channel_id text PK, sent bigint, failed bigint, last_ok float8, last_error text, last_error_at float8)
heartbeat(id int PK CHECK (id=1), ok bool, at float8, error text, last_beat float8)
```

- Item keys: alarm `a:<alarm_id>:<repr ts>`, health `h:<envelope id>`, input `i:<sid>:<down|up>:<repr down_since>`, digest
  `d:<rule>:<key>:<repr window_until>`.
- `idem_key` = SHA-256 of `channel_id` plus the sorted item keys.
- `public()` reads: `log` = the last 200 finished deliveries, newest first, in the legacy entry shape; `stats` from `channel_stats`; `heartbeat`;
  `inputs_down`; `dropped` = poison and over-age skips.
- `path` returns `"postgresql:notify.settings"`. This is a known difference: the UI does not read `path` (`app.js` grep).
- Retention: `deliveries` and `seen` 7 days, by a pruning step in the leader every 10 minutes.
- Migrations run as a Helm pre-upgrade Job, expand/contract (plan 4.4 rule 7).

**Tick transaction** (leader):
1. `SELECT epoch FROM leader FOR SHARE`; abort and exit if the epoch is not ours.
2. Apply the drained messages: skip seq <= `last_seq` and seen keys; skip and count over-age alarms; run the engine.
3. Watch (every 2 s), expire, flush. Each flushed batch becomes a `deliveries` row (`queued`) and its `pending` rows are deleted.
4. Write the state diff, `last_seq` and the `seen` rows; COMMIT.
5. Only then hand the new deliveries to the senders.

**Sender**:
1. `UPDATE deliveries SET state='sending', epoch=:e, attempts=attempts+1 WHERE id=:id AND state='queued' AND (SELECT epoch FROM leader)=:e`
2. POST, with the URL resolved from the Secret cache.
3. Mark `sent`, or schedule a retry, or `dead`; update `channel_stats` in the same transaction.

A takeover finds `sending` rows with an older epoch (in doubt): `resend` sets them back to `queued` and counts them in `notify_indoubt_total`;
`drop` marks them `dead` with the error "in doubt after leader change".

**Settings save** (any replica, `POST /api/notifications`):
1. `normalise(data, previous_with_secrets)`. The previous secrets come from the Secret.
2. CAS on `revision`, with the monolith's message `notification settings were changed elsewhere; reload the page`.
3. **Update the Secret first** (new and changed keys, resourceVersion CAS). Then the PostgreSQL row, with `secret_rv`. Stale Secret keys are removed at
   the next save.
4. `revision` = `sha1(json.dumps(cfg_with_secrets, indent=2)+"\n")[:12]`, as legacy computes it. An imported legacy file therefore keeps its revision.
5. The leader polls `settings.revision` every 1 s and reloads the Secret when `secret_rv` changes. A delivery whose channel key is missing fails with
   `destination is not configured`.

## 6. API

| Endpoint | Behaviour |
|---|---|
| `GET /api/notifications` | the `public()` shape and keys of the monolith (values differ only in `path`) |
| `POST /api/notifications` | JSON-only check (`send settings as application/json`, 400), `normalise` errors as 400 with legacy's texts, revision CAS |
| `POST /api/notifications/test` | `normalise_channel` against stored secrets, render, one attempt, logged in the deliveries table. Runs on the API replica that took the request, not via the leader |
| `GET /v1/notifications/status` | `{leader, epoch, lag:{alarm,health}, feeds:{legacy_age_s, probe_sources}, outbox:{queued,sending,dead}}` |
| `GET /v1/notifications/deliveries?state=&channel=&after=&limit=` | keyset paging, no bodies for Telegram tokens (bodies never contain secrets anyway) |
| `POST /v1/notifications/deliveries/{id}/retry` | `dead` -> `queued` (leader sends it) |
| `GET /v1/notifications/inputs` | detector state per source |

Routes: HTTPRoute for the three legacy paths, **`route.enabled=false` until the gates pass**, then the main session decides (as in cycles 7 and 8).

## 7. Failure modes

| Failure | Behaviour | Loss / duplicates |
|---|---|---|
| Webhook 5xx or connection refused | parity retry (3 attempts, 2 s / 4 s), then `dead`, failed log entry and stats; the per-channel worker moves on; other channels unaffected | visible dead letter, retry by API |
| Webhook 429 | honours `Retry-After` or Telegram `parameters.retry_after`, capped at 60 s ([Telegram ResponseParameters](https://core.telegram.org/bots/api#responseparameters)) | none |
| Webhook hangs | 10 s timeout, then treated as a connection error | none |
| Leader SIGKILL | standby takes the Lease within 17 s, bumps the epoch, loads state, resumes at `last_seq + 1`, re-queues in-doubt sends | 0 loss; at most 1 duplicate per channel, and only if the kill hit an HTTP round trip |
| Leader SIGTERM (rollout) | finishes sends, releases the Lease; gap about 2-4 s | none |
| Leader cut off from the API server | cannot renew, exits at 15 s; a late PostgreSQL write is rejected by the epoch | none |
| NATS down | consumers and KV watch stop. **Input watch frozen** (no down/restore decisions). Alarms wait in JetStream or at their producers. Heartbeat paused after 30 s (Q3). On reconnect: resume from the cursor, KV refresh | late, not lost; outages that start and end inside the NATS outage are not notified (legacy would have) |
| PostgreSQL down | the leader stops committing and stops claiming sends; API GET/POST answer 503 | late, not lost |
| alarm-service down | no `recorded`; it catches up and recorded alarms arrive late; alarms older than 1 h are skipped and counted | bounded by `NT_MAX_ALARM_AGE_S` |
| Legacy feed stale (bridge or legacy-core down) | legacy-record sources frozen (parity) | none |
| Probe pod gone | entry stale after 10 s -> `restarting` -> "Input down" after `input_down_after_s` | none |
| EVENTS gap (eviction) | `ingest.gap` logged and counted; alarm-service's anti-entropy re-emits `recorded` for repaired rows | gap events within 1 h still notify |
| Secret missing or unreadable | affected deliveries `dead` ("destination is not configured"), `notify_secret_errors_total` | visible |
| Poison message | skipped, counted in `dropped` | – |

## 8. Security

- **Secret handling**: the Secret is created empty by Helm (`lookup`, only if absent, `resource-policy: keep`) and filled only through the API or the
  import Job. The Role allows `secrets` `get/update/patch` with `resourceNames: [si-notify-webhooks]`, `livesources` `get/list/watch` (read-only),
  `leases` `get/update/create` (create cannot be scoped by name, as in source-controller).
- **No secret** in PostgreSQL, logs, NATS, `/metrics`, Events or API responses (`public_channel` hint only). Errors are redacted as in the monolith
  (the token is replaced with `<token>`).
- At rest the Secret is unencrypted in k3s (cycle 11 open question 1), the same as today's 0600 file.
- Pod: non-root, read-only rootfs, drop ALL, seccomp RuntimeDefault, no ServiceAccount token beyond the Role above.
- **Egress NetworkPolicy**: DNS, NATS, PostgreSQL, kube-apiserver, and `0.0.0.0/0:443/80` **except** the pod and service CIDRs. This blocks SSRF to
  in-cluster services through `heartbeat_url`, which may be any http(s) URL. Private LAN monitors stay reachable.
  k3s enforces NetworkPolicy through its embedded kube-router controller ([k3s networking](https://docs.k3s.io/networking/networking-services)); the
  tester proves it with a negative probe. Portable clusters need a CNI that enforces NetworkPolicy; without one the policy is a no-op (documented).
- Destination validation is unchanged: Teams and Slack hosts are allow-listed, https only, no redirects.
- The API keeps the JSON-only CSRF guard (`app.py:367`).

## 9. Observability and sizing

Metrics:
- `notify_leader`, `notify_leader_epoch`, `notify_leader_transitions_total`
- `notify_ingest_lag_messages{consumer}`, `notify_ingest_lag_seconds{consumer}`
- `notify_events_total{kind,outcome=matched|unmatched|disabled|dup|stale|poison}`
- `notify_feed_age_seconds{feed}`, `notify_feed_stale{feed}`
- `notify_inputs_down`, `notify_input_transitions_total{to}`
- `notify_pending_items{channel}`, `notify_outbox{state}`
- `notify_deliveries_total{type,outcome=sent|failed|dead}`, `notify_indoubt_total`, `notify_delivery_seconds`
- `notify_end_to_end_seconds` (alarm `ts` -> sent)
- `notify_rate_limited_total{channel}`, `notify_heartbeat_ok`, `notify_secret_errors_total`, `notify_tick_seconds`

Other observability: JSON logs, secret-redacted. `/healthz` = the tick (leader) or API loop made progress within 30 s. `/readyz` = PostgreSQL reachable.

| Item | Request / limit | Basis |
|---|---|---|
| notification-service (x2) | 50m / 500m CPU, 128 / 384 MiB | event rates are tiny: staging about 0.6 alarms/s, storms about 36/min. Outbound volume is bounded by design: at most 20 channels x 60/min |
| at 5,000 probe sources | about +0.3-0.5 core on the leader [estimate; cycle 14 measures] | the KV watch decodes 5,000 x 0.5 puts/s x 5-9 KB of JSON. If over 1 core: a compact liveness projection (trade-off T4) |
| legacy-bridge-status, -events | 20m / 200m, 64 / 128 MiB each | one HTTP poll every 2 s; one rowid tail |
| PostgreSQL `notify` | < 50 MB at 7 days | tens of deliveries per day in production |
| EVENTS | `recorded` adds about 31 MB/day at the staging rate (cycle 7, section 5) | gate G0 checks the headroom |

Scaling signal: **none**. The service is a fixed 1 active + 1 standby by design: ordering, windows and rate limits are global. API load is negligible.
PDB `minAvailable: 1`.

## 10. Test plan (`tests/cycle10/`): never sends to real webhooks

Guards, all asserted by `00-preconditions.sh` before any injection:
1. Only the fake constants from `tests/test_notifications.py` (TEAMS, SLACK, TOKEN) and generated canaries are ever written into a Secret. The script
   compares the Secret's fingerprints with that list.
2. Every test channel lives in the **scratch release** `notification-service-c10` (namespace `si-c10-scratch`, schema `c10scratch`, Lease of its own)
   with `NT_TEST_MODE=true` and `NT_TEST_REDIRECT=http://mock-webhook.si-c10-scratch.svc:8080`.
3. The scratch NetworkPolicy allows egress only to DNS, NATS, PostgreSQL, the API server and the mock. A negative probe to a public 443 must fail.
4. The main staging release stays `enabled=false` with 0 channels (imported from staging legacy, which is empty), and its route stays OFF.
5. Production gets GET requests only; staging legacy's notification settings are never changed.

Mock webhook (`tests/cycle10/mock-webhook/`, in-cluster):
- It records method, path, query, headers, raw body and `received_at` to JSONL and serves them at `GET /requests`.
- Scripted replies: 200 (Telegram style `{"ok":true}`), 5xx n times, 429 with `Retry-After`, hang, close.

Synthetic alarms are `si.v1.alarm.recorded` envelopes that the test driver publishes into EVENTS, with sources `c10-*` and alarm ids from 9e15 up.
alarm-service ignores `recorded`, and the main release is disabled, so both drop them. Synthetic source state goes to a scratch bucket
`SOURCE_STATE_C10` and a scratch `SI_LEGACY_BRIDGE_C10` (`NT_KV_*` overrides).

## 11. Acceptance gates

| Gate | Pass criterion |
|---|---|
| G0 preconditions | EVENTS free bytes >= 40 % with `recorded` on (else stop and ask, Q9); alarm-service `publishRecorded` true; `SOURCE_STATE` exists; the guards in section 10 hold |
| G1 unit | **Ported `tests/test_notifications.py`: all 9 tests pass** against the service engine. A `Harness` adapter keeps the same API (`submit`, `tick`, `save`, `public`, `test`), with an in-memory store and with a real PostgreSQL. AST identity of the vendored functions. New tests: persistence round trip mid-window, epoch fencing, in-doubt policies, feed merge (record flip, stale legacy feed frozen, stale probe -> restarting), over-age skip, dedupe by key, `cr_name` equality, Secret-first save ordering |
| G2 replay parity (offline, deterministic) | 20 scripted scenarios (every code and priority, health with recovery, input down/up/flap, grouping, rate limit, digest, disabled, Telegram thread, `public_url` on/off, Unicode names) on the **unmodified monolith `Notifier`** (`threaded=False`, fake clock) and on the service engine with a fake clock: the sequence of `(url, json.dumps(body))` is **identical**, 0 differences |
| G3 mock-webhook parity (in cluster) | for every request the mock receives: body bytes == `json.dumps(render(channel, items, cfg)[1])` computed with **`src/streamscope/notify.render`** over the delivery's stored items and `cfg_snapshot`; path and query equal `render`'s URL with the host swapped; 3 channel types; at least 200 deliveries; 0 differences |
| G4 input-down (legacy feed) | (a) scripted scratch feed: down after `input_down_after_s` + <= 4 s, restored after 5 s good, frozen while the feed is stale, no grace on takeover. (b) **24 h shadow on the real staging feed**: transitions equal an offline replay of the monolith `_watch_inputs` over the recorded snapshots (same set, ±2 s) |
| G5 input-down (probe feed) [needs cycle 13 pass] | cycle 13 fixture source with `record=probe`: stop its in-cluster generator -> "Input down"; start -> "Input restored"; delete the probe pod -> `restarting` -> down if not back within the delay; flip `record` both ways without a spurious transition |
| **G6 leader kill, 50 alarms** | 50 synthetic alarms, 1 every 1.2 s, distinct sources `c10-kill-01..50`, rule P1, `group_window_s` 0, `max_per_minute` 60. Force-delete the leader at about alarm 15, and the new leader at about alarm 35. Pass: **0 duplicate bodies at the mock**, the sum of item counts (1, or the group header's N) = **50**, each subject exactly once across single and group lines (backlog groups are <= 8 lines by construction), ledger `item_keys` = the 50 keys, `notify_indoubt_total` = 0. Run 5 times at random kill moments. A run with an in-doubt resend is reported and rerun, and more than 1 such run in 5 fails the gate. Same test with `helm upgrade` and with `helm rollback` |
| G7 state across kill | repeat window 300 s, 5 alarms, kill mid-window -> exactly one digest `... repeated 4× in 5 min`; input down -> kill -> no second "Input down", exactly one "Input restored" |
| G8 delivery failures | 500,500,200 -> sent with `attempts` 3; 3 x 500 -> `dead` + failed log + stats, other channel unaffected, `/retry` sends exactly once; 429 `Retry-After: 3` honoured ±0.5 s; hang -> timeout and retry; Telegram error with the token -> redacted in log, API and stdout |
| G9 outages (scratch only, by NetworkPolicy on the scratch pods) | NATS blocked 60 s: alarms of the window delivered afterwards, 0 lost, no false input transitions; PostgreSQL blocked 60 s: same, API 503 during it |
| G10 API parity | 20 invalid settings payloads and the JSON-only check: status and error text equal legacy staging (POSTs are sent to legacy only through a **scratch legacy-core** started from the same image with an empty data dir, never to staging legacy-core); GET shape (keys and types) equal |
| G11 security | canary leak scan (API, logs, `pg_dump` of `notify`, NATS `>` capture, Events, ConfigMaps, `/metrics`): 0 hits; `kubectl auth can-i` list secrets = no, get other secrets = no; egress negative probe blocked |
| G12 resources and latency | leader at 50 alarms/s and 2,000 scratch KV keys at 0.5 Hz: CPU < 0.5 core, RSS < 256 MiB; real staging P1 alarms through a scratch rule: `ts` -> mock p99 < 5 s |

## 12. Dependencies and what can be coded now

| Part | Depends on | Code now? | Deploy / cluster-test |
|---|---|---|---|
| notification-service (engine, state, API, leader, sender, feeds, Secret, chart) | cycle 7 (done) | **yes**, completely | after cycle 13's cluster test passes (deploy queue); G5 needs cycle 13 **pass** |
| probe-feed branch of `feeds.py` | cycle 13: `record` annotation and probe KV fields (`active`, `shadow`, `engine_hint`, `published_at`) as documented in cycles 12 and 13 and `state.kv.schema.json` | yes, against the schema with fakes | G5 only after cycle 13 passes; any contract change in cycle 13's fixes must be re-checked |
| legacy-bridge 1.3.0 (`status` mode, `events` table spec, `health.event` schema) | **cycle 9**: built on legacy-bridge 1.2.0 code (merged, not yet cluster-tested) | yes, on top of main | the new releases `legacy-bridge-status` / `-events` run 1.3.0. The existing `legacy-bridge`, `-scte35` and cycle 9's `-metrics` releases are **not** upgraded to 1.3.0 by this cycle. If cycle 9's cluster test changes shared tailer code, rebase 1.3.0 first |
| alarm-service `publishRecorded: true` | cycle 7 | values only | with G0 |
| Platform (main session): EVENTS `si.v1.health.>`, CNPG role `notify`, NATS user permissions | – | snippets | before deploy |
| Health from cycle 15, legacy retirement in cycle 16 | – | – | later; at cutover, disable legacy's notifier in the same step that enables the service (else duplicates) |

## 13. Rollout order (deployer)

1. Platform snippets (main session).
2. Images: notification-service 1.0.0 and legacy-bridge 1.3.0 (Kaniko, ECR `streaminsight/notification-service`, `streaminsight/legacy-bridge`).
3. `db-init.sh` (role `notify`).
4. `legacy-bridge-events`, `legacy-bridge-status`; check the KV keys and the `status` heartbeat.
5. alarm-service `publishRecorded=true`.
6. The main release with `enabled=false` (import Job from staging legacy's `notifications.json` mounted read-only: empty today).
7. The scratch release and the mock. Gates.
8. Route ON only with the user's OK.

Rollback:
- `helm rollback` of each release (the schema is additive).
- `publishRecorded=false` stops the input stream.
- Deleting the two bridge releases leaves the other bridges untouched.

## 14. Trade-offs

| # | Choice | Alternative | Why this one |
|---|---|---|---|
| T1 | Lease + PostgreSQL epoch, single active dispatcher | sharding by channel across replicas; PostgreSQL advisory lock as the only lock | global windows and rate limits need one writer; the load does not justify sharding. An advisory lock dies with its connection and needs no Lease, but the plan and cycles 11/13 standardise on Lease, and the epoch adds fencing either way |
| T2 | Ordered consumer + DB cursor | durable pull consumer with ack | effectively-once with the state in one transaction; already proven in cycle 7 |
| T3 | Persist all engine state per tick | persist only digests; rebuild the rest | a partial rebuild resends "down" and loses grouping and rate state at failover, which breaks the 0-duplicate gate |
| T4 | Watch full KV values | probes publish a compact liveness subject | no probe change now; revisit if cycle 14 shows more than 1 core at density |
| T5 | Legacy feed through the bridge into `SOURCE_STATE` | notification-service polls legacy `/api/status` itself | the shared feed serves cycle 13 (legacy bitrate) and cycle 15 too, and keeps legacy coupling in one place |
| T6 | Parity retries + dead letter | long retries by default | legacy behaviour; late "Input down" after an hour is often noise; Q1 |
| T7 | `resend` in-doubt | `drop` | for alarms a rare duplicate beats a silent loss; Q2 |
| T8 | Health via a 4th bridge release now | wait for cycle 15 | the production rule uses health; without it the service is not a drop-in |

## 15. Open questions for the user

1. **Q1 Retry policy**: keep parity (3 attempts over about 6 s, then a visible dead letter with manual retry), or extended backoff up to 1 h?
2. **Q2 In-doubt sends after a hard leader kill**: resend (rare duplicate, default) or drop (rare loss)?
3. **Q3 Heartbeat meaning**: legacy pings while the process is alive. Proposed: ping only while the pipeline is healthy (NATS and PostgreSQL connected,
   feeds fresh), so the external monitor also catches a blind notifier. OK?
4. **Q4 Instance name**: production payloads say `localhost.localdomain` (empty `instance_name`). Keep that for parity (`NT_DEFAULT_INSTANCE`), or set a
   real name at cutover?
5. **Q5 Production timezone**: `_when` prints the local zone. I could not read it (production ssh was denied by the session policy). Please confirm
   the production TZ, or allow a read-only `date +%Z` on 192.0.2.159.
6. **Q6 Late alarms**: deliver alarms up to 1 h late after an outage and skip older ones?
7. **Q7 Production settings migration (cycle 16)**: the Telegram bot token must move from production's `notifications.json` into the Secret. Who copies
   it, and when? The import Job can read a file you place; no token will ever be read from production by an agent.
8. **Q8 Health before cycle 15**: OK to add the `legacy-bridge-events` release (health of the staging node via legacy-core's sampler)?
9. **Q9 EVENTS size**: `recorded` doubles the alarm volume. If G0 shows less than 40 % headroom, may EVENTS grow to 1 GiB (JetStream `maxSize` 3 Gi)?
10. **Q10 Egress**: does the production cluster reach `api.telegram.org:443` directly, or through a proxy (`HTTPS_PROXY`)?

## Sources

- [Kubernetes RBAC, referring to resources](https://kubernetes.io/docs/reference/access-authn-authz/rbac/): `resourceNames` cannot restrict
  `create`/`deletecollection` (fetched 2026-11-06; single source, consistent with cycle 11).
- [k3s networking services](https://docs.k3s.io/networking/networking-services): embedded kube-router network policy controller, disabled only by
  `--disable-network-policy` (single source; the tester verifies with a negative probe).
- [Telegram Bot API ResponseParameters](https://core.telegram.org/bots/api#responseparameters): `retry_after` (already handled by `http_request`).
- NATS KV TTL: not relied on. Staleness uses `published_at`/`polled_at`, not expiry notifications.
