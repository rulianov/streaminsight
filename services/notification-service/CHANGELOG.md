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
- Optional incident messages (one per incident, updates, "cleared"), off by default.
- Webhooks to addresses inside the cluster are refused; connection errors name the allowed ports.

## 2.6.0
- Outgoing webhooks: signed JSON (HMAC-SHA256), retried with the same event id; `/api/webhooks`, database schema 5.

## Unreleased
- Outgoing webhooks: `/api/webhooks` (database schema 5; address and signing secret in the webhook Secret; new egress rule `webhookPorts`).

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- One message when a content fault or content change starts and one when it ends; mute and maintenance apply.

## 2.3.0
- Mute a channel for up to 7 days (`/api/mutes`, database schema 4); status and availability are unchanged.
- Maintenance windows also keep messages quiet; a fault still there afterwards is announced once.

## 2.2.0
- "Input down" uses the channel status (also no picture, no sound, heavy loss). Messages show a plain name, sentence, first step and whom to tell.
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit). The shared code moves from 0.16.0.

## 1.2.2 (chart 0.3.2)
- Packaging only: the image ships `tools/` (the in-image vendoring test runs the generator) and `api/openapi.yaml` states the image version.

## 1.2.1 (chart 0.3.1)
- Tests only: `test_runtime.SignalTests` (self-SIGTERM) skip when signals are refused (default AppArmor profile, `tests/sigprobe.py`).

## 1.2.0 (release 1.2, 2026-11-22)
- `POST /v1/notifications/deliver` (report-service only; 403 when it came through the Gateway): one report mail per email destination with
  attachments (base64, at most 4 MB decoded, body at most 6 MB), the monolith's `Notifier.send_report`: disabled / unknown destinations are
  errors, `to` = one test address, the destination's minimum interval is kept, every send is a delivery of kind `report`.
- `GET /v1/notifications/settings` also returns `instance_name`, `public_url` and `email_destinations` ([{id, name, enabled}], no secrets).
- `notify_vendored.py` regenerated from main c3edee3 (`build_message(..., attachments=())`); the AST identity test passes.

## 1.1.0
Email destinations (cycle 17, design `docs/design/email-notification-design.md`, monolith streamscope 0.15.0). Additive API, new channel type; every 1.0.x settings row and event is read unchanged.
- New destination type `email`: plain SMTP (STARTTLS, TLS or none; account sign-in or relay by address) or Microsoft 365 through Graph `sendMail` (application permission `Mail.Send`).
  HTML + text mails, a subject that names the worst severity and the inputs, one mail per grouped batch, no link unless `public_url` is set. Rendering and transports are the monolith's
  functions, vendored byte for byte (`tools/vendor_notify.py` now copies 97 definitions, baseline `d4a0425`); the replay-parity test compares email payloads with the monolith's `Notifier`.
- Pacing: `min_interval_s` per destination (default 60 s, 0-3600, every severity): a batch is held while the last mail is younger than the interval and everything meanwhile goes out in
  the next mail. `sent_times` is persisted, so a take-over keeps the pacing. Webhooks are unchanged. Items carry the `since` field (input down time, digest window start).
- Secrets: Secret `si-notify-webhooks` gains the keys `<id>.password` (SMTP) and `<id>.client_secret` (Graph); no key for relay without authentication; stale keys of any secret field are
  removed on save (removed destination, changed type or transport). PostgreSQL keeps only fingerprints. Secrets are never in an API response, a log line, a metric label, `deliveries.body`
  or `deliveries.snapshot` (leak test over every text column). D-9: a saved password or client secret is reused (save, test, preview) only while host, port, username, security, tls_verify
  (SMTP) or tenant_id, client_id (Graph) are unchanged, else 400 "enter the password again".
- Delivery: `send_email` on the sender thread with `NT_SMTP_TIMEOUT_S` (default 10). Retry classification is the vendored one (connect/timeout/4xx/Graph 429,503,504: retry; 5xx, 535, certificate,
  Graph 400/403/404, invalid_client: fail). Parity (3 attempts) and extended policies, dead letter and manual retry apply. A partially refused send (`partial: n of m recipients refused`) is `sent`,
  the note is the delivery log entry's error, and `notify_email_recipients_refused_total{channel}` counts the refusals. Errors are scrubbed of every form of the secret (raw, URL-encoded, base64).
- API: `POST /api/notifications/preview {channel, sample: single|burst}` (nothing is sent, no secret needed or returned), `POST /api/notifications/test` accepts `test_to` (one address) and answers
  `{ok, detail}` for email; at most 10 test emails per minute per replica (the monolith has no such limit). `api/openapi.yaml` gains the email schema.
- Config: `NT_SMTP_TIMEOUT_S`, `NT_TEST_SMTP_REDIRECT=host:port`, `NT_TEST_GRAPH_REDIRECT=http(s)://host`, both redirects refused unless `NT_TEST_MODE=true`; `NT_AGENT_VERSION` default 0.15.0.
- Chart 0.2.0: `networkPolicy.allowMail` (default true) and `mailPorts` [25, 465, 587] (second egress rule, same CIDR exceptions), `config.smtpTimeoutSeconds`, `testMode.smtpRedirect`,
  `testMode.graphRedirect`.
- **ROLLBACK RULE.** 1.0.x rejects an unknown destination type and `normalise()` is all-or-nothing: once an email destination exists, a 1.0.x release that loads the settings row switches ALL
  notifications off ("... is invalid ...; notifications are off until it is saved again"). Before rolling back to 1.0.3: delete the email destinations (UI or API), or restore the pre-upgrade
  settings row, and remove the `<id>.password` and `<id>.client_secret` keys from the Secret. Upgrading is always safe.

## 1.0.3
- **Blocking fix**: PostgreSQL connections are bounded. 1.0.2 opened one connection per thread and never closed it; the API's ThreadingHTTPServer (a thread per request: probes, API, polling) leaked
  about 84 connections in 14 minutes across 4 pods and exhausted si-pg `max_connections=100`, which every service shares. Now two small `psycopg_pool` pools per pod: `bg` (leader loop, senders,
  heartbeat, migrations) and `api` (every HTTP request thread, via `api_scope()`), so an API burst can never starve the dispatcher. Hard cap `NT_DB_POOL_MAX` (default 5; `NT_DB_POOL_API` default 2),
  wait timeout `NT_DB_POOL_TIMEOUT_S` (5 s; a request that cannot get a connection answers 503, the dispatcher backs off), idle connections closed after 120 s, recycled after 30 min.
  `application_name` is `notification-service-<pod>-bg|api`. Metrics: `pg_pool_in_use{pool}`, `pg_pool_size{pool}`, `pg_pool_max{pool}`, `pg_pool_waiting{pool}`, `pg_pool_wait_timeouts_total`.
- New dependency `psycopg-pool`. Chart values `database.poolMax`, `database.poolApi`, `database.poolTimeoutSeconds`.

## 1.0.2
- Failure visibility. `GET /v1/notifications/status` gains `status` (`ok` | `degraded` while dead letters exist | `failing` when every enabled destination that has a result failed its last terminal
  delivery), `status_message` and `delivery` {state, dead_letter {count, oldest_at}, channels{id: name, type, enabled, sent, failed, last_success_at, last_failure_at, last_error, consecutive_failures,
  last_success_age_s, dead_letter {count, oldest_at}}}; the same `delivery` object is in `GET /v1/notifications/settings`. New `GET /v1/notifications/dead-letter` (+ `POST .../{id}/retry`,
  `POST .../retry-all`). Errors are scrubbed of URLs and secrets. One ERROR log line (`delivery.dead_letter`, with alarm ids) per dead letter.
- Prometheus (computed from PostgreSQL at scrape time, so every replica agrees): `dead_letter_depth`, `dead_letter_oldest_age_seconds`, `notifications_degraded`, `notifications_failing`,
  `notifications_failed_total{channel}`, `notifications_consecutive_failures{channel}`, `last_success_age_seconds{channel}`.
- Fallback signal when ALL channels fail: status `failing`, and the heartbeat stops (Q3) so the external monitor notices.
- Migration step 3 (additive): `channel_stats.consecutive_failures`. `GET /api/notifications` is unchanged (monolith shape).

## 1.0.1
- Runtime timezone for notification text (user decision): persisted setting `runtime_settings.timezone` (modes `utc`, `server`, `zone:<IANA>`; default `server` = `NT_SERVER_TIMEZONE`, default
  America/New_York, parity with the monolith), changed with `POST /v1/notifications/settings` without a restart, applied from the next alert; the effective zone is in
  `GET /v1/notifications/settings` and `GET /v1/notifications/status`. The vendored `_when`/`render` stay byte-identical: `time` is the `tzclock` hook. `tzdata` is a pinned dependency.
- Migration step 2 (additive): table `runtime_settings`. `NT_DEFAULT_INSTANCE` defaults to `localhost.localdomain` (production parity). The process-level `TZ` no longer decides the text.

## 1.0.0
- First extraction (migration cycle 10) of the monolith's notifier (`src/streamscope/notify.py`, baseline `1eab3b9`, v0.14.0): rules, grouping window, rate limit,
  repeat windows with digests, input-down / restored watch, health events, heartbeat, test message, Teams / Slack / Telegram payloads.
- `render`, `normalise`, `normalise_channel`, `public_channel`, `instance`, `http_request` and the constants are **byte-for-byte copies** (`notify_vendored.py`,
  generated by `tools/vendor_notify.py`; `tests/test_vendored.py` compares the AST with the original). The engine (`engine.py`) is the monolith's `Notifier`
  ported line by line over an explicit `State`.
- State in PostgreSQL schema `notify` (settings without secrets, detector state, repeat windows, pending group buffer, rate-limit times, cursors, outbox, delivery
  log), written in one transaction per tick together with the JetStream cursor; migrations are additive.
- Two replicas, one active: Lease `notification-service` plus a PostgreSQL fencing epoch. SIGTERM finishes in-flight sends and releases the Lease.
- Inputs: ordered consumers on `si.v1.alarm.recorded` and `si.v1.health.event` (cursor in PostgreSQL, dedupe keys, alarms older than 1 h skipped), KV `SOURCE_STATE`
  per source by the LiveSource `record` annotation (probe entries, or bridge-fed legacy entries; frozen while the legacy feed is stale).
- Transactional outbox with idempotency keys; parity retries (3 attempts) then a visible dead letter with manual retry; in-doubt sends after a hard kill are resent
  (`NT_INDOUBT_POLICY`, default `resend`).
- Webhook URLs and the Telegram token live only in Secret `si-notify-webhooks` (get/update/patch by name); PostgreSQL keeps hints and fingerprints.
- API: `GET/POST /api/notifications`, `POST /api/notifications/test` (monolith shapes, status codes, error texts), additive `/v1/notifications/{status,deliveries,inputs}`.
