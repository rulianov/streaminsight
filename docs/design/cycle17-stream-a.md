# Cycle 17, stream A: email channel in the monolith (streamscope 0.15.0)

Implements `docs/design/email-notification-design.md` and the decisions at the end of `docs/design/email-notification-open-questions.md` (stdlib only, plain SMTP plus
Microsoft Graph, no EWS/XOAUTH2/IMAP, 60 s pacing for every severity, no link unless `public_url` is set, no custom footer).

## What changed

* `src/streamscope/notify.py`: email destinations (`type: "email"`), rendering (HTML + text), transports, `min_interval_s` pacing, `since` item field, test with
  "send to one address", `Notifier.preview()`.
* `src/streamscope/app.py`: `POST /api/notifications/preview {channel, sample: "single"|"burst"}` (same JSON-only guard as `/test`); `/test` accepts an optional
  top-level `test_to` and returns `{ok, detail}` for email.
* `src/streamscope/static/`: Email tile, transport switch, SMTP and Graph fields, recipient chips, D-9 placeholder logic, preview dialog, card target line,
  guide section 6 (sections 7-12 renumbered).
* `pyproject.toml` (repository root, not `src/streamscope/`): 0.14.1 -> 0.15.0. No new dependency.

## Names stream B must add to `tools/vendor_notify.py`

All are module level in `notify.py` and self-contained (an AST free-name check finds no reference to `Notifier` or `LOG`).

**CONSTANTS** (append, in this source order, after `MAX_TEXT`): `SECRET_FIELDS, EMAIL_TRANSPORTS, SMTP_SECURITY, SMTP_PORTS, SMTP_DEFAULT_PORT, EMAIL_ADDR,
MAIL_HOST, GUID, EMAIL_CTRL, MAX_RECIPIENTS, EMAIL_ROWS, MAX_CA_PEM, SMTP_TIMEOUT_S, GRAPH_LOGIN, GRAPH_API, GRAPH_SCOPE, EMAIL_TINT, EMAIL_WORD,
DEFAULT_SUBJECT_PREFIX, _GRAPH_TOKENS, _GRAPH_LOCK`. (`MAIL_HOST` and `EMAIL_CTRL` are additions to the design's list.) `TYPES` changed (adds `"email"`, same
position in the list). `LOG` (a logger) is used only by `Notifier` and is not vendored.

**FUNCTIONS** (new): `_header_text, _forbidden_ip, _addr, _addresses, _mail_host, _plain, _ca_pem, normalise_email, _is_server, _email_counts, _email_count_text,
_email_inputs, _email_worst, _email_subject, _email_duration, _email_code, _email_safe_link, _email_head, _email_summary, _email_zone, _email_test_rows,
_email_ordered, _email_text, _email_html, render_email, _sample_items, build_message, _scrub, _tls_context, _check_addr, _smtp_error, _smtp_login, _smtp_send,
_http_post, _retry_after, _graph_token, _graph_send, send_email`.
Already vendored but **changed**: `render`, `normalise_channel`, `public_channel`.

**CLASSES**: none new.

**Imports for HEADER**: `base64, hashlib, ipaddress, smtplib, socket, ssl, textwrap, threading`, `from email import policy as email_policy`,
`from email.headerregistry import Address`, `from email.message import EmailMessage`, `from email.utils import formatdate, make_msgid`,
`from urllib.parse import quote, urlencode, urlparse` (`json, re, html, platform, secrets, urllib.error, urllib.request` as before). The code calls
`time.time`, `time.localtime`, `time.strftime` (`%H:%M:%S`, `%Z`, `%z`) on the `time` hook, so tzclock must support `%z` and `time.time`.

`_agent` is used by the new `_http_post` (User-Agent): the existing service override applies.

## Contract points

* `render(channel_email, items, cfg)` returns `("", payload)`; `payload = {subject, text, html, preheader, count, severity, instance}` (`severity` and `instance`
  are additions to the design's keys: they feed the `X-StreamInsight-*` headers). `render_email(channel, items, cfg, test=None)`: `test` is an optional list of
  rows from `_email_test_rows(channel)` and makes it a test email.
* `send_email(channel, payload, timeout=SMTP_TIMEOUT_S, endpoints=None, smtp_override=None) -> str`. `endpoints={"login": base, "api": base + "/v1.0"}` and
  `smtp_override=(host, port)` redirect traffic for tests only (the certificate is still checked against `channel["host"]`). It raises only `DeliveryError`
  (secret-free; the caller must still `_scrub` it). A partially refused send returns a string starting `partial:`.
* `_scrub(text, channel)` replaces every secret (raw, URL-encoded, base64 of the AUTH PLAIN/LOGIN forms) with `<secret>`; the Telegram token keeps `<token>`.
* Channel fields (email): `transport smtp|graph`; smtp: `host, port, security, auth, username, password, tls_verify, ca_pem`; graph: `tenant_id, client_id,
  client_secret, sender`; common: `from_addr, from_name, reply_to, to, cc, bcc, subject_prefix, min_interval_s, format`. Secret fields: `password`, `client_secret`.
* D-9 is in `normalise_email(data, old, name)`; `old` is the previous channel of the same id and type (`normalise_channel` already passes `{}` otherwise).

## Notifier changes the engine port must mirror (not vendored)

* `__init__(..., send_email=send_email)`.
* `_flush`: for `type == "email"` hold the batch while `now - sent_times[-1] < min_interval_s`; trim `sent_times` at `max(60, interval)` and count only the
  entries younger than 60 s against `max_per_minute` (webhooks behave exactly as before). Flush-all ignores the interval.
* `_input_event`: item gets `"since": state["down_since"]`; `_digest`: `"since": ts - rule["repeat_window_s"]` where `ts = window["last"] or sample["ts"]`.
* `_deliver(..., result=None)`: calls `self.send_email(channel, payload)` for email (else `self.send(url, payload)`), stores the returned detail in `result`, logs a
  `partial:` detail as the log entry's `error` on a `sent` outcome, and scrubs errors with `_scrub(str(exc), channel)`.
* `test(data)`: pops `test_to`; for email renders with `test=_email_test_rows(channel)` and returns `{"ok": True, "detail": ...}`.
* `preview(body)`: new; fills blank secrets with a placeholder (nothing is sent, nothing secret is returned) and returns `{subject, text, html, bytes}`.
* `save()` logs a WARNING for an email destination with certificate verification off.

## Deviations from the design

1. The version lives in the repository-root `pyproject.toml`, not `src/streamscope/pyproject.toml` (which does not exist). `tests/ui-theme/test_ui_theme.py`
   `Versions.test_versions_consistent` still asserts 0.14.1 and fails until the main session updates it (shared file, not touched here).
2. Warning banner fill is `#a8650f`, not the app's `#c17a16`: the latter gives 3.5:1 with white text, not the 4.5:1 the design states. All other fills come from
   `STYLE`. A test checks 4.5:1 for every banner, tint and dark-mode pair.
3. Preview does not enforce D-9 (it sends nothing and returns no secret); a blank secret is replaced by a placeholder.
4. Bidi override/isolate characters (U+202A-202E, U+2066-2069) and controls are stripped from every rendered name and header, not only CR/LF.
5. The server certificate is verified against the system CAs plus the optional custom CA (the custom CA adds to, not replaces, the defaults).
6. Non-ASCII user names or passwords use AUTH PLAIN in UTF-8 (smtplib cannot encode them); other credentials use smtplib's `login()`.
7. Rendering still happens in `_flush` (dispatcher thread), as for the webhooks, not on the sender thread. The sender thread does the I/O.
8. The destination's `test_to` is a top-level key of the `/test` body (and is also accepted inside `channel`).

## Tests

* `tests/test_notifications.py` (existing tests unchanged, one new class).
* `tests/cycle17/test_email_settings.py` validation, D-9, redaction; `test_email_render.py` goldens in `tests/cycle17/golden/` (regenerate with
  `UPDATE_GOLDEN=1`), escaping, header injection, contrast; `test_email_transport.py` fake SMTP (STARTTLS, TLS, AUTH, retries, partial refusal, certificates,
  SSRF) and fake Graph; `test_email_engine.py` pacing, storm, test/preview, secret scrubbing, HTTP routes; `test_webhooks_unchanged.py` compares Teams, Slack and
  Telegram payloads with a golden made from the 0.14.1 code; `tests/cycle17/ui/test_ui_email.py` static UI checks.
* Run: `PYTHONPATH=src:tests python3 -m unittest discover -s tests/cycle17 -t tests` (needs `openssl` for the TLS tests, which skip without it).
* Browser run: `PYTHONPATH=src:tests python3 tests/cycle17/ui/run_local.py [workdir]` starts the real monolith on 127.0.0.1:18017 and a plain SMTP sink on
  127.0.0.1:1025 that writes `.eml` files. Screenshots (`tests/cycle17/ui/shots/`) were taken that way in the built-in browser in light and dark.
