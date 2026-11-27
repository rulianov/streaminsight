# Cycle 17, stream B: email in notification-service 1.1.0 (chart 0.2.0)

Implements section 6.2 to 6.4 of `docs/design/email-notification-design.md` against the frozen contract of `docs/design/cycle17-stream-a.md` (monolith 0.15.0). Nothing was built, pushed or
deployed; everything here was verified offline.

## What changed

* `tools/vendor_notify.py`, `src/notification_service/notify_vendored.py` (regenerated, 97 definitions): the 21 constants and 38 functions of stream A (list in
  `cycle17-stream-a.md`), the new header imports, `AGENT_VERSION = "0.15.0"`. `render`, `normalise_channel`, `public_channel` come from 0.15.0. The AST identity test passes and
  a new test proves the generated module has no free names. Baseline in the generator, `prepare-context.sh` (`BASELINE`) and the Dockerfile label: `d4a0425` (the commit this branch
  starts from; **move it to the merge commit of stream A and run `tools/vendor_notify.py` again if `notify.py` changed since**).
* `tzclock.py`: no change needed. `time.time` falls through to the real module; `localtime` and `strftime` (`%H:%M:%S`, `%Z`, `%z`) are datetime-backed under a runtime zone. A test
  checks `_email_zone` for EST/EDT, IST and UTC.
* `engine.py`: `_flush` pacing (`min_interval_s`, `sent_times` trimmed at `max(60, interval)`, only entries younger than 60 s count against `max_per_minute`, flush-all ignores the
  interval), item field `since` (input events: `down_since`; digest: `ts - repeat_window_s`), the rendered view strips and blanks every `SECRET_FIELDS` entry.
* `secrets.py`: `secret_field/secret_key/secret_value` from a type map (teams, slack: `url`; telegram: `bot_token`; email: `password` for SMTP, `client_secret` for Graph).
* `service.py`: `_with_secrets` and `_store` use the key suffix and `SECRET_FIELDS` (stale keys of any secret field are removed; an empty secret, i.e. relay without authentication,
  writes no key); `test()` with `test_to`, email path with `render_email(..., test=_email_test_rows(channel))`, `{ok, detail}`, errors scrubbed, a per-pod brake of 10 test emails per
  minute; new `preview()`; D-9 is inside the vendored `normalise_channel` and therefore covers save, test and import.
* `sender.py`: `resolve(channel, secrets) -> (target, secret)` (`resolve_url` kept as an alias), `attempt()` calls `send_email({**channel, field: secret}, payload, timeout=cfg.smtp_timeout_s)`,
  `partial:` -> outcome `sent` with the note stored (`store.mark_sent(..., note)`, shown as the log entry's error) and `notify_email_recipients_refused_total{channel}`; errors pass through
  `_scrub` (raw, URL-encoded, base64) and `safe_error`. `email_kwargs(cfg)` adds the test-mode redirects.
* `config.py`: `NT_SMTP_TIMEOUT_S` (10, 1-60), `NT_TEST_SMTP_REDIRECT=host:port`, `NT_TEST_GRAPH_REDIRECT=http(s)://host`, both refused unless `NT_TEST_MODE=true`; `NT_AGENT_VERSION` default 0.15.0.
* `api.py`, `api/openapi.yaml`: `POST /api/notifications/preview` (same JSON-only guard), `/test` takes the top-level `test_to`; the OpenAPI file gets the `Channel` `oneOf`
  (teams/slack, telegram, email) and became valid YAML (two unquoted flow scalars fixed).
* `runtime.py`: optional `send_email` injection (tests). `store.py`: `mark_sent(..., note=None)`.
* `VERSION`, `pyproject.toml`: 1.1.0. `CHANGELOG.md`: 1.1.0 entry with the rollback rule. Dockerfile: import check adds `smtplib, ssl`; label and baseline `d4a0425`.
* Import Job: unchanged code path (`SettingsService.import_file`), now writes email secrets under the generalised keys (tested).
* Chart `deploy/notification-service` 0.1.3 -> 0.2.0, appVersion 1.1.0 (see below).

## Helm values (new)

| Value | Default | Meaning |
|---|---|---|
| `networkPolicy.allowMail` | `true` | second egress rule `0.0.0.0/0 except exceptCidrs` on `mailPorts`; set `false` for sites without email. **Not rendered for a scratch release** (it reaches the mail catcher through `extraEgress`) |
| `networkPolicy.mailPorts` | `[25, 465, 587]` | add 2525 or 1025 if a relay listens there (the application accepts 25, 465, 587, 2525, 1025) |
| `config.smtpTimeoutSeconds` | `10` | `NT_SMTP_TIMEOUT_S` |
| `config.agentVersion` | `"0.15.0"` | User-Agent |
| `testMode.smtpRedirect` | `""` | `NT_TEST_SMTP_REDIRECT`, e.g. `mailpit.si-c17-scratch.svc:1025` |
| `testMode.graphRedirect` | `""` | `NT_TEST_GRAPH_REDIRECT`, e.g. `http://mock-graph.si-c17-scratch.svc:8080` |

Guards (chart `fail`): `smtpRedirect` or `graphRedirect` without `testMode.enabled`; `testMode.enabled` outside a scratch release (as before); `testMode.enabled` without any of the three
redirects. Microsoft Graph (443) is already covered by `networkPolicy.internetPorts`. No route change (`PathPrefix /api/notifications` covers `/preview`). No RBAC change.

## Secret keys

Secret `si-notify-webhooks` (name unchanged, created empty by the chart, `helm.sh/resource-policy: keep`): `<id>.url`, `<id>.bot_token` (unchanged) and new `<id>.password` (SMTP) and
`<id>.client_secret` (Graph). A relay without authentication has no key. Credentials are typed into the UI by the user, never into values, git or chat.

## What the deployer must know

* Mail egress: the pods are SNATed to the node address; the mail server or relay must accept **192.0.2.105** (lab cluster) on 25/587/465. The k3s node must be able to reach it
  (the NetworkPolicy rule excludes only the pod and service CIDRs).
* Image: `prepare-context.sh` with `BASELINE=<merge commit of stream A on main>`, then Kaniko as usual; tag `1.1.0-<sha7>`. The in-image tests (`NT_BASELINE_NOTIFY`) compare the vendored
  functions with that baseline's `notify.py`: if the baseline differs from the one used here (`d4a0425`), regenerate `notify_vendored.py` first (`python services/notification-service/tools/vendor_notify.py`).
* Upgrade is safe (no schema change: migration step 3 is still the last one). The chart default for `config.agentVersion` is 0.15.0.
* Scratch release for the Mailpit tests: `scratch=true`, own `database.schema` and `secrets.webhooksName`, `allowInternet=false`, `testMode.enabled=true`,
  `testMode.smtpRedirect=<mailpit service>:1025`, plus an `extraEgress` rule to the Mailpit pod. The destination host in the settings is still validated (a name that resolves is not needed
  in test mode: the connection goes to the redirect, the certificate check uses the configured host, so use `security: none` with `auth: none` or give Mailpit a certificate).
* `deploy/notification-service/db-init.sh`, `import-job.yaml`, `migrate-job.yaml`: unchanged.

## Rollback rule (design 6.4, repeated in the CHANGELOG)

Forward: 1.1.0 reads every 1.0.x row and file. Backward: **not compatible once an email destination exists**. 1.0.3 rejects an unknown channel type and `normalise()` is all-or-nothing, so it
would switch ALL notifications off. Before a downgrade: delete the email destinations in the UI (or `POST /api/notifications`), or restore the pre-upgrade settings row, and remove the
`<id>.password` and `<id>.client_secret` keys from the Secret. `helm rollback` alone is not enough.

## How to test (offline)

```
python3.15 -m venv .venv && .venv/bin/pip install "psycopg[binary]" psycopg-pool nats-py kubernetes pyyaml numpy srt defusedxml psutil openpyxl xlwt xlrd tzdata
cd services/notification-service
NT_TEST_DB_URL=postgresql://user@127.0.0.1:5432/db PYTHONPATH=src:../../src ../../.venv/bin/python -W ignore -m unittest discover -s tests -t .
cd ../.. && .venv/bin/python -m unittest tests.cycle17.test_helm tests.cycle10.test_helm      # needs helm
```

New service test files: `test_email_parity.py` (monolith `Notifier` vs `Engine`, 14 scenarios, TZ fixed, plus the `tzclock` zone hook), `test_email_service.py` (Secret keys, rotate,
transport change, stale keys, D-9 on save/test, pacing, `since`, retry classification parity and extended, dead letter and manual retry, partial refusal and metric, scrubbing, test with
`test_to` and the 10 per minute brake, preview, HTTP routes, the **leak test** over every text column of every table plus API responses, `/metrics` and stdout, import of a 0.15.0 file,
the grep guard for the two-element secret tuple), `test_email_transport.py` (the real vendored `send_email` against a plain SMTP sink and a Graph stand-in through the test-mode redirects,
config guards), helpers `mailfakes.py`. Extended: `test_vendored.py`, `test_timezone.py`, `test_contracts.py` (OpenAPI), `helpers.py`. The 22 original replay-parity scenarios and all other
1.0.3 tests are unchanged and pass. `tests/cycle17/test_helm.py` (chart); `tests/cycle10/test_helm.py` was adapted in one assertion (the network policy now has two wide rules, see Deviations).

Not covered offline: STARTTLS/TLS and certificate behaviour against the service (the vendored functions are identical and tested by the monolith's `tests/cycle17`), a real mail
server, Mailpit, a real Microsoft 365 tenant, and the Kaniko build (cluster stages, deployer).

## Deviations

1. `tests/cycle10/test_helm.py::test_network_policy_blocks_pod_and_service_cidrs` asserted exactly one `0.0.0.0/0` rule on ports 443 and 80; design 6.2 requires a second rule for mail, so the
   assertion now selects the webhook rule by its ports and expects two wide rules. Nothing else in that file changed.
2. The mail egress rule is not rendered for a scratch release (the existing scratch guard and `tests/cycle10/scratch-values.yaml` stay valid; adding a "scratch must set allowMail=false"
   guard would have broken them).
3. `testMode.enabled` is accepted with only an email redirect (`smtpRedirect` or `graphRedirect`); `NT_TEST_REDIRECT` is then not set. The old error text is kept for "none of the three".
4. A per-pod brake of 10 test emails per minute (design 7 said "include"); the monolith has none.
5. `mark_sent` gained an optional `note` so a `partial:` detail is kept on a sent row (the log shows it as the error, as in the monolith); no schema change.
6. `api/openapi.yaml` was not valid YAML before (two unquoted scalars); fixed while adding the schemas.
7. Python 3.11 was not available: tests ran on Python 3.15.2 (psycopg 3.3.9, PostgreSQL 17.11 scratch instance on 127.0.0.1). The image is Python 3.12; the first Kaniko build remains the
   first check of `constraints.txt` (unchanged by this stream: no new dependency).
