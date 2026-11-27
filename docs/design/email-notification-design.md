# Email notification channel: design

Status: **DESIGN, not implemented** (2026-11-18). Author: architect. Applies to both runtimes:

* the monolith `src/streamscope` (0.14.1 -> **0.15.0**), which also runs in the cluster as `legacy-core`, and is what the lab host
  192.0.2.159 runs (0.14.0 there, see 9);
* the containerised `services/notification-service` (1.0.3 -> **1.1.0**, chart 0.1.3 -> 0.2.0), which vendors the monolith's pure
  notifier code byte-for-byte.

Companion files: `docs/design/email-notification-open-questions.md` (questions for the user, with defaults) and
`docs/design/email-notification-mockup.html` (static mock-up of a grouped alert email, light mode, 720 px).

Decisions are marked **D-n**. Sources are listed with each decision and again in section 13. Where a decision rests on one source, it says so.

---

## 0. Findings that change the brief

1. **The filters belong to rules, not channels.** No existing channel has a severity or inputs filter. Rules choose the inputs,
   alarm priorities and codes, input down/restored, health severity, recovery messages and repeat windows, and then name the
   destinations they send to (`normalise()` rules block, `notify.py:349-397`). An email destination works the same way. It needs
   no filter of its own: "send P1 for inputs A,B to the NOC list" is a rule that targets the email destination. Section 10 has
   per-recipient routing as an option.
2. **The lab does not run what `./src` contains.** 192.0.2.159 runs **streamscope 0.14.0**, installed from
   `/tsanalyser/streaminsight-0140-release/streamscope-0.14.0-py3-none-any.whl`. `./src` is 0.14.1, which adds the light/dark
   theme and icons and has no notifier change. Deploying 0.15.0 to the lab therefore also ships the 0.14.1 UI change.
3. **The service's public route is OFF** (cycle 10 status in `docs/migration-plan.md`). In the cluster, `/api/notifications` is
   answered by `legacy-core`, which is the monolith. Until that route is switched, email in the cluster is the **legacy-core
   0.15.0** image. notification-service 1.1.0 must have email for parity and for the later route switch.
4. **Downgrade breaks notifications.** 0.14.0 and notification-service 1.0.3 reject an unknown channel type, and `normalise()` is
   all-or-nothing. If a 0.15.0 file or settings row that contains an email destination is loaded by the old version, **all**
   notifications are switched off ("…is invalid…; notifications are off until it is saved again"). Every rollback procedure here
   therefore restores the pre-upgrade settings or removes the email destinations first (sections 6.4 and 9).
5. **The UI has no login.** `GET/POST /api/notifications` answers anyone who can reach port 80 (checked on the lab: 200 from
   localhost; only the JSON-only CSRF guard exists). This makes "keep the saved password when the field is blank" dangerous for
   email (an attacker could point the host at their own server and harvest the password), so D-9 changes that rule for email.

---

## 1. Transports

### 1a. SMTP (D-1: include now, stdlib `smtplib` + `ssl`)

| Item | Supported |
|---|---|
| Security | `starttls` (default, port 587), `tls` = implicit TLS (port 465, `SMTP_SSL`), `none` (port 25, for an internal relay only) |
| Ports | allow-list **25, 465, 587, 2525, 1025** (1025 = mail catchers). Any other port is refused (SSRF guard, section 2.4) |
| Auth | `login` (smtplib's `login()` picks CRAM-MD5, PLAIN or LOGIN from the server's EHLO list) or `none` (anonymous relay restricted by source IP) |
| Auth over `none` security | **refused**: "Use STARTTLS or TLS when signing in". A password is never sent in clear text |
| TLS verification | on by default: `ssl.create_default_context()` checks the chain and the hostname, with TLS 1.2 as the minimum. An optional **custom CA** (PEM, up to 16 KB, not secret) is loaded with `cadata`, for internal PKI and on-prem Exchange |
| Insecure option | `tls_verify: false`, labelled **"Do not verify the server certificate (insecure)"**. It is off by default. The UI shows a red warning, saving logs a WARN, and the destination card shows "TLS not verified". With `none` there is no TLS at all |
| Client name | EHLO uses `local_hostname` = `instance_name` if it is a valid hostname, else the system's FQDN (some relays check it) |
| SMTPUTF8 / EAI | not supported: addresses must be ASCII (an IDN domain must be given in punycode). Display names and the subject may be any Unicode (RFC 2047 encoding by `email`) |
| Proxy | none. `smtplib` has no proxy support. Graph (443) honours `HTTPS_PROXY` like the webhooks do |
| Connection | one connection per message (D-6, section 4) |

Python compatibility: the lab venv is 3.11.13 and the images use 3.12. Use only `SMTP(host, port, local_hostname, timeout)`,
`SMTP_SSL(..., context=)` and `starttls(context=)`. Python 3.12 removed `keyfile`/`certfile`, so pass a context only.

### 1b. Microsoft Exchange (D-2)

| Variant | Decision | Why |
|---|---|---|
| **Exchange Online / Microsoft 365, Graph `sendMail`** with OAuth2 **client credentials** (app-only) | **Include now** (`transport: graph`) | Basic auth for SMTP AUTH is being turned off. Graph needs only HTTPS 443, which the service's NetworkPolicy already allows. It needs no tenant-wide SMTP AUTH setting. In MIME mode it takes the same MIME message we build for SMTP, base64-encoded with `Content-Type: text/plain`. It returns `202 Accepted` and saves a copy in Sent Items (which covers the "IMAP copy" wish, 1c). Permission: application `Mail.Send`, which should be scoped to the one sender mailbox with **RBAC for Applications** (it replaces Application Access Policies) |
| Exchange Online via **SMTP AUTH XOAUTH2** (app-only, `SMTP.SendAsApp`, scope `https://outlook.office365.com/.default`) | **Defer** (Q1) | It is technically easy with `smtplib.auth("XOAUTH2", …)` once the token code exists. But it needs SMTP AUTH enabled for the mailbox, an Exchange service principal and SendAs/FullAccess grants. Community threads report 535 5.7.3 failures from mixing the two permission models. Graph is simpler for the same account. Add it only if a site forbids Graph |
| Exchange Online SMTP AUTH **Basic** (user + password or app password, smtp.office365.com:587) | Works through `transport: smtp` while the tenant allows it. **Not recommended and not tested by us** | Microsoft's current timeline (January 27, 2026 update) leaves Basic SMTP AUTH unchanged **through December 2026**. After that it is **disabled by default for existing tenants**, an admin can re-enable it, and the final removal date will be announced in the second half of 2027. That leaves about six weeks from today. App passwords use Basic auth too. The UI help says this plainly |
| **On-prem Exchange (2016/2019/SE) via a receive connector** | **Include** (it is plain SMTP, 1a) | Either an anonymous relay connector that allows the StreamInsight source IP on port 25 (with STARTTLS where offered, custom CA for internal PKI), or authenticated client submission on 587 with AUTH LOGIN over TLS (the default "Client Frontend" connector) |
| On-prem Exchange **EWS** (exchangelib, NTLM/basic) | **Not supported** | It needs new dependencies (exchangelib pulls requests, requests-ntlm, cryptography, lxml, tzlocal…), cannot be vendored stdlib-only, and NTLM is in retirement. EWS in Exchange Online is being disabled (phased from October 1, 2026, retired April 1, 2027). On-prem EWS keeps working, but an on-prem receive connector does the same job with no dependency |
| Microsoft "High Volume Email" / Azure Communication Services | Not supported | Out of scope for alert volumes |

**Libraries (D-3): stdlib only.** `smtplib`, `ssl`, `email` (`EmailMessage`, `policy.SMTP`, `utils.formataddr/formatdate/make_msgid`),
`base64`, `ipaddress`, `urllib.request` (Graph token and sendMail, same style as `http_request`), `json`, `hashlib`. **No MSAL.** The
client-credentials token request is one form-encoded POST to `https://login.microsoftonline.com/<tenant>/oauth2/v2.0/token`
with `scope=https://graph.microsoft.com/.default`. The token is cached in memory until 5 minutes before `expires_in`. The
monolith's dependency list (`pyproject.toml`: xlrd, xlwt, openpyxl, defusedxml, psutil, numpy, srt) and the service's
`constraints.txt` stay unchanged, so the offline image build is unaffected. Only national clouds (GCC High, 21Vianet) would
need other hosts. They are not supported now; the two hosts are module constants, so adding them is a small change later.

Sources:
[SMTP AUTH Basic retirement (original post, superseded schedule)](https://techcommunity.microsoft.com/blog/exchange/exchange-online-to-retire-basic-auth-for-client-submission-smtp-auth/4114750),
[Updated SMTP AUTH Basic deprecation timeline (Jan 2026)](https://techcommunity.microsoft.com/blog/exchange/updated-exchange-online-smtp-auth-basic-authentication-deprecation-timeline/4489835)
(I could not open the updated post directly. Its content is confirmed through secondary copies of Message Center MC786329 such as
[mc.merill.net](https://mc.merill.net/message/MC786329?from=1&to=4). Treat the December 2026 date as resting on that one Microsoft announcement),
[Graph user: sendMail (MIME, 202, Sent Items, Mail.Send)](https://learn.microsoft.com/en-us/graph/api/user-sendmail?view=graph-rest-1.0),
[RBAC for Applications in Exchange Online](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac),
[Application Access Policies (legacy)](https://learn.microsoft.com/en-us/exchange/permissions-exo/application-access-policies),
[OAuth for IMAP/POP/SMTP (XOAUTH2, SMTP.SendAsApp)](https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth),
[EWS deprecation in Exchange Online](https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/deprecation-of-ews-exchange-online).

### 1c. IMAP (D-4: build nothing now, ask the user, Q2)

IMAP cannot send mail. It could do four things here:

| Use | Value | Recommendation |
|---|---|---|
| Copy each alert to the Sent folder (IMAP APPEND) | an audit trail in the mailbox | **Not needed for Graph** (sendMail saves to Sent Items). For SMTP, the StreamInsight delivery log already records each send. **Defer**, as an option "Save a copy via IMAP" with its own host, port and credentials |
| Login or connection test | none beyond the SMTP AUTH test | **No**: the Send test button already proves the SMTP login |
| **Ack by reply** (reply "ACK" to silence an input or rule for N minutes) | real NOC value | **Defer, needs a decision**: StreamInsight has no acknowledge or silence concept yet (`alarms.acknowledged` exists in `store.py:52` but has no API or UI). It needs a mailbox poller, sender allow-list, a signed token in the subject or Message-ID, and the silence feature itself. That is a separate cycle |
| Bounce or NDR detection | spot dead recipients | **Defer**: a refused recipient at RCPT time is already reported (section 4). Asynchronous NDRs need a mailbox poller |

If the user meant "servers that speak SMTP and IMAP" (that is, generic mail servers such as Postfix/Dovecot, Gmail or Zimbra), that is covered by 1a.

---

## 2. Data model

### 2.1 Channel object (`type: "email"`)

Stored in the monolith's `notifications.json` and in the service's `notify.settings` row (without secrets), next to the existing
channel fields `id`, `type`, `name`, `enabled`.

| Field | Type, default | Validation | Secret |
|---|---|---|---|
| `transport` | `smtp` \| `graph`, default `smtp` | enum | no |
| `host` | str | smtp only. Hostname (LDH labels, at most 253 chars) or an IPv4/IPv6 literal, with no scheme, path or port. Refused: 0.0.0.0, `::`, multicast, link-local 169.254/16 and fe80::/10 (cloud metadata). Loopback and RFC 1918 are **allowed** (2.4) | no |
| `port` | int, default by security (587/465/25) | allow-list {25, 465, 587, 2525, 1025} | no |
| `security` | `starttls` \| `tls` \| `none`, default `starttls` | enum | no |
| `auth` | `login` \| `none`, default `login` | `login` with `security: none` is refused | no |
| `username` | str, at most 256 | printable, no CR/LF | no |
| `password` | str, at most 512 | required when `auth: login` on create, or when D-9 asks for re-entry | **yes** |
| `tls_verify` | bool, default true | | no |
| `ca_pem` | str, default "", at most 16 KB | must parse with `ssl.create_default_context(cadata=…)`. Only `-----BEGIN CERTIFICATE-----` blocks are accepted (no private keys) | no |
| `tenant_id` | str | graph only. GUID or a verified domain (`contoso.onmicrosoft.com`) | no |
| `client_id` | str | graph only. GUID | no |
| `client_secret` | str, at most 512 | graph only, required on create | **yes** |
| `sender` | address | graph only. The mailbox UPN the app sends as (`/users/{sender}/sendMail`) | no |
| `from_addr` | address | required. Graph: defaults to `sender`, and anything else needs SendAs on that mailbox | no |
| `from_name` | str, at most 80, default "StreamInsight" | no CR/LF or control chars | no |
| `reply_to` | address or "" | | no |
| `to`, `cc`, `bcc` | lists of addresses | at least 1 in `to`+`cc`+`bcc`, **at most 50 in total**, duplicates removed (case-insensitive) | no (`bcc` is shown in the UI, being admin-visible, but not in mail headers) |
| `subject_prefix` | str, at most 40, default `[StreamInsight]` | no CR/LF | no |
| `min_interval_s` | int 0-3600, default **60** | pacing per destination (3.4) | no |
| `format` | `html` \| `text`, default `html` | `text` sends a single text/plain part (for pagers and ticket systems) | no |

Address rule: `local@domain`, ASCII, `local` 1-64 chars without spaces, `<>()[],;:"\` or controls, `domain` 1-253 chars of LDH labels
with at least one dot (or `localhost` for tests). Each address is parsed once with `email.headerregistry.Address` to confirm it
round-trips. The input may be a comma, semicolon or newline separated string, or a list. It is normalised to a list.

### 2.2 Limits

* At most 20 destinations in total and 50 rules (unchanged).
* An email destination is about 1 KB, plus up to 16 KB with a custom CA. `notifications.json` stays small.
* Rendered email: at most **50 table rows** per mail (`EMAIL_ROWS`). The rest show as "+N more events not shown", and the counts in
  the banner and summary always cover every item. The HTML is at most about 90 KB. Gmail clips messages whose HTML exceeds about
  102 KB, a figure from email-vendor documentation rather than Google
  ([SendGrid](https://support.sendgrid.com/hc/en-us/articles/9298249378075--Message-clipped-Emails-Sent-to-Gmail-Inboxes),
  [Email on Acid](https://www.emailonacid.com/blog/article/email-development/gmail-email-clipping/)). Item `text` stays capped at 280
  chars (`MAX_TEXT`).
* The Graph request body is the base64 MIME (under 150 KB), far below Graph limits.

### 2.3 Secrets (D-5)

| Runtime | Where | Rules |
|---|---|---|
| Monolith | `notifications.json` in the database directory (lab: `/tsanalyser/lib/streamscope/notifications.json`, mode 0600, owner `streamscope`), exactly like the Telegram token today | The file is written atomically with 0600 (`Notifier.save`). It is not encrypted at rest: a key on the same disk would add nothing. Note that the lab's backup directories (`/tsanalyser/backups/*`, root 0700) will hold copies |
| Service | Kubernetes Secret `si-notify-webhooks` (name kept, since renaming means a migration), keys **`<cid>.password`** and **`<cid>.client_secret`**. PostgreSQL keeps only the fingerprint, as for the existing keys | Same CAS update path (`WebhookSecrets.update`), same RBAC (get/update/patch on one name) |

A new module constant `SECRET_FIELDS = ("url", "bot_token", "password", "client_secret")` replaces the hard-coded `("url", "bot_token")`
tuples in `public_channel`, the service's `engine._flush` view, `service.test` and `service._store` cleanup. A forgotten tuple would
put a password into the `deliveries.snapshot` column. Tests enforce this (8.3).

**Redaction.** `public_channel()` drops all `SECRET_FIELDS`. For email, `hint` is `""` and is **never** derived from the password:
the current `_hint()` would print the text before the first `:` and the last 4 characters. `configured` is `auth == "none"` or a
secret is present. The UI builds the card's target line from non-secret fields.

### 2.4 Host rules and SSRF (D-8)

Webhook destinations are pinned to vendor host suffixes. Mail servers are usually internal, so private and loopback addresses
**must** be allowed. A loopback address is a local Postfix relay for the monolith, and meaningless but harmless in a pod. The
guards are:

1. a port allow-list (2.1), so the destination cannot reach arbitrary TCP services;
2. metadata, link-local, unspecified and multicast addresses are refused when saving **and** again after DNS resolution at
   connect time (`socket.getaddrinfo`, then `ipaddress` checks), so a hostname that resolves to 169.254.169.254 is refused;
3. server replies are reduced to the SMTP code plus at most 200 chars of the server text before they reach the log or UI, so a
   non-SMTP banner is not echoed whole;
4. in the cluster, the service's NetworkPolicy still excludes the pod and service CIDRs. SMTP ports are added for everything else
   (6.2). A mail catcher in a scratch namespace is reached only through `extraEgress`.

Graph hosts are fixed constants (`login.microsoftonline.com`, `graph.microsoft.com`), so there is no user-controlled URL.

### 2.5 Header injection (D-10)

Every value that goes into a header (subject parts, `from_name`, addresses, `subject_prefix`, the input names inside the subject)
goes through `_header_text()`, which removes CR, LF, NUL and other C0/C1 control characters, collapses whitespace and truncates.
Addresses are validated as in 2.1 and built with `email.headerregistry.Address`. The message uses `email.policy.SMTP`, which
refuses linefeeds in header values. Both of our Python versions contain the fix for CVE-2024-6923 (newlines not quoted when
serialising headers; fixed in 3.11.10 and 3.12.5; lab 3.11.13, image 3.12.16)
([Debian tracker](https://security-tracker.debian.org/tracker/CVE-2024-6923)). We do not rely on it: our own stripping comes first,
and a test feeds `"x\r\nBcc: evil@example.com"` through every field.

---

## 3. Content design (desktop-first, not a copy of the chat message)

See `docs/design/email-notification-mockup.html` for the target look.

### 3.1 Subject (D-11)

* Single item: `{prefix} {SEVERITY} · {subject} — {title} ({instance})`, for example
  `[StreamInsight] CRITICAL · Sports 1 HD — Input down (lab-ny-01)`.
* Grouped: `{prefix} {counts} · {n} inputs · {instance}`, for example
  `[StreamInsight] 3 critical, 2 warning, 2 recovered · 5 inputs · lab-ny-01`.
* Severity words: CRITICAL, WARNING, INFO, REPEATED, RESOLVED (for `ok`). **No emoji in subjects**, because some corporate filters and
  pagers mangle them. At most 200 chars after `_header_text`.

### 3.2 Headers

`From: "{from_name}" <{from_addr}>`, `To`/`Cc` (Bcc only in the envelope), `Reply-To` if set, `Date` (`formatdate`, UTC offset),
`Message-ID` (`make_msgid(domain=<from domain>)`), `MIME-Version`.

* **`Auto-Submitted: auto-generated`** (RFC 3834) and **`X-Auto-Response-Suppress: All`** (Exchange), so out-of-office replies do not
  answer or loop.
* `X-StreamInsight-Severity: critical|warning|info|repeat|ok`, `X-StreamInsight-Instance`, `X-StreamInsight-Count`, so users can
  route mail with Outlook or Gmail rules.
* No `List-Unsubscribe`: this is operational mail, and recipients are managed in the app (section 10).

### 3.3 Body

`multipart/alternative`: `text/plain` first, then `text/html`, both UTF-8, with the CTE chosen by `email`. No other parts (no
attachments, D-12).

HTML (`_email_html`), table-based with inline CSS and a 720 px container (`max-width:720px` plus an MSO conditional fixed-width
table for Outlook desktop). Web-safe font stack (Segoe UI, Helvetica, Arial). **No remote images, no web fonts, no JavaScript, no
forms, no CSS `url()`.**

1. Hidden **preheader**: a one-line summary that the inbox list shows.
2. **Brand bar**: `#181818` with the yellow `#ffdb1c` wordmark text, dark in both themes like the app header, with the instance name
   on the right.
3. **Severity banner**: the full-width colour of the worst item from the existing `STYLE` colours (critical `#c33d32`, warning
   `#c17a16`, info `#285ea8`, repeat `#7b4fb0`, ok `#167b5b`), with white text: severity word, headline ("Input down — Sports 1 HD"
   or "8 notifications from 5 inputs"), and time span plus instance. These mid-tone fills keep at least 4.5:1 contrast with white,
   and they survive the colour inversion that Gmail and Outlook apply.
4. **Summary block**: count chips per group, "Inputs down now: …" (from the items) and the server health line if there are
   health items.
5. **Grouped table**: columns Time · Input/source · Event (title in bold, `text` below in muted colour) · Code (`P1 · CC_error`,
   `INPUT_DOWN`, `HIGH_CPU`) · Duration. Groups follow `ORDER` (Critical, Warning, Repeated, Info, Recovered), each with a tinted
   header row and a 4 px left rule in the severity colour, sorted by time within the group. The input name links to the item's
   `link` when `public_url` is set. Health items show the instance with "(server)".
   * **Time**: `HH:MM:SS` in the configured zone. The banner shows the date and zone abbreviation via `_when()`, and the footer
     names the zone ("Times are America/New_York (EST)"). In the service this follows the runtime-selectable timezone because the
     vendored module's `time` is `tzclock`. In the monolith it is the process zone (the lab is EST). No new mechanism is needed.
   * **Duration**: input restored = restored − down since; a repeat digest = the window; an input still down = "ongoing";
     otherwise "–". This needs one additive item field, `since` (see 6.1), set by `_input_event` and `_digest`. PID details stay in
     the Details text from `meta`.
6. **Button**: "Open alarms in StreamInsight", a bulletproof link inside a coloured cell. It is shown only if `public_url` is set.
   The lab has none today, so Q7 asks.
7. **Footer**: time zone, instance, destination name, the reason for the mail ("matched your notification rules"), where to change
   it, and "replies are not read".

Dark mode: `<meta name="color-scheme" content="light dark">`, `supported-color-schemes`, and a small `<style>` with
`@media (prefers-color-scheme: dark)` overrides (body and panel backgrounds, text, table lines, tints) for the clients that honour
it (Apple Mail; some Outlook builds). Gmail and Outlook for Windows apply their own inversion, so the light design avoids large
pure-black text areas on near-white backgrounds that invert badly, puts the meaning in coloured fills with white text, and never
encodes meaning in colour alone (every group has a text label). Support matrix:
[caniemail prefers-color-scheme](https://www.caniemail.com/features/css-at-media-prefers-color-scheme/) (single source; last
tested 2023 and not fully conclusive for Gmail, so we verify in the real clients in 8.6).

Escaping: **every** interpolated string goes through `html.escape(…, quote=True)`, including input names, titles, texts, codes,
instance and destination names, `from_name` and the link `href` (the link is also limited to http(s) because it comes from
`public_url`, which `_url()` validates). Stream names are attacker-influenced (an input name can come from a spreadsheet import or
a source), so the golden tests include `<script>`, `"onmouseover=`, `&` and RTL-override characters.

Plain text (`_email_text`), at most 78 columns where possible:

```
CRITICAL · 8 notifications from 5 inputs
Nov 18 13:02:11 EST – 13:04:55 · lab-ny-01
3 critical, 2 warning, 1 repeated, 2 recovered

CRITICAL (3)
  13:02:11  Sports 1 HD     Input down            No packets for 15 s
  13:04:02  Movies East     Continuity errors     P1 CC_error · PID 256 (0x0100)
...
RECOVERED (2)
  13:03:05  Weather Now     Input restored        after 4 min

Open: http://streaminsight.example/#alarms
--
Times are America/New_York. StreamInsight lab-ny-01 · destination "NOC email".
```

### 3.4 Grouping, pacing, storm control (D-13)

* The existing pipeline is unchanged: rules, then repeat windows and digests, then the per-destination pending buffer, then
  `group_window_s`, then `max_per_minute`. **One email per flushed batch**, the same unit as one Teams card.
* **New per-destination `min_interval_s`** (email only, default 60 s, 0-3600). `_flush` holds the batch while
  `now - last_send < min_interval_s`, using the existing `sent_times` deque (no new state, and in the service it is already persisted
  in `State.sent_times`). The first event after a quiet period goes out at once, and a storm becomes at most one mail per minute per
  destination, each with everything since the last one. Nothing is dropped. The trade-off is that a critical event in a storm can
  wait up to 60 s. Q3 asks whether critical items should bypass the interval.
* Flapping inputs are already damped by the rule's repeat window ("Input unstable — N more outages in 15 min"). With the default
  rule from the UI's empty state (repeats once per 15 min), a flapping input gives one down mail, one digest per 15 min, and one
  restored mail.
* **Recovery mails**: no new logic. Restored and recovered items (`severity: ok`) go in the Recovered group, or form a whole mail
  with a green banner and a RESOLVED subject when they are the only items.
* Pending items per destination are not capped today. Email inherits that: the render shows 50 rows and counts all of them.

### 3.5 Test email and preview (D-14)

* **Send test email** uses the dialog draft, like the existing test. It renders the real template with a green "Test email" banner,
  a small table of the effective settings (transport, server:port, security, TLS verified yes/no, account, From, recipient count)
  and one sample row labelled **"Example — not a real alarm"**.
* An optional "Send test to" field (one address) lets the admin avoid mailing the whole list. If blank, the test goes to all
  recipients.
* The result line is specific: "Accepted by smtp.example.com:587 for 3 recipients", "Accepted by Microsoft 365 (202)" or
  "1 of 3 recipients refused: x@y (550 …)". On failure it shows the SMTP code and a hint, for example
  "535: the server rejected the user name or password", "530 5.7.57: the app needs Mail.Send" or
  "certificate not trusted: add the CA or check the host name".
* **Preview** (new, no send, no secrets needed): `POST /api/notifications/preview {channel, sample: "single"|"burst"}` returns
  `{subject, text, html, bytes}`. The dialog shows it in `<iframe sandbox srcdoc>` (no scripts, no same-origin), with a Text tab.
  Both runtimes need it, and the service's route already covers it (`PathPrefix /api/notifications`).

---

## 4. Delivery semantics

| Topic | Decision |
|---|---|
| Path | Unchanged. `Notifier.submit()` only queues. Rendering and sending happen on the per-destination sender thread (monolith `_submit_send`; service `Sender` worker per channel). A slow or dead mail server cannot block the alarm path or the other destinations |
| Attempts | Same as the other channels. Monolith `_deliver`: 3 attempts, wait `retry_after` or 2 × attempt seconds (at most 60). Service: `NT_RETRY=parity` (3 attempts, then dead letter, manual retry) or `extended` |
| Retry classification | Connect, timeout, TLS-handshake reset or `SMTPServerDisconnected`: **retry**. SMTP 4xx (421, 450, 451, 452): **retry**. 5xx (550, 553, 554), 535 (auth) or 530: **fail, no retry**. A TLS certificate failure (`ssl.SSLCertVerificationError`): **fail, no retry**, with a hint. Graph 429/503/504: **retry** with `Retry-After`. Graph 401: drop the cached token and retry once (counts as an attempt). Graph 400/403/404: fail with a hint (403: Mail.Send not granted or the mailbox is outside the RBAC scope; 404: sender mailbox unknown). Token endpoint 400 `invalid_client` (secret wrong or expired): fail, "client secret rejected or expired" |
| Partial recipients | `sendmail()` returns the refused dict. If at least one recipient was accepted, the outcome is **sent**, the log entry says "2 of 5 refused: …" and the service counts `notify_email_recipients_refused_total`. If all are refused (`SMTPRecipientsRefused`), it fails with no retry |
| Timeouts | `SMTP_TIMEOUT_S = 10` per socket operation (same as `http_request`). Graph requests 10 s. Service config `NT_SMTP_TIMEOUT_S` (default 10). The service drain (10 s) and grace (30 s) stay. A send cut by a hard kill is in doubt and is **resent** under `NT_INDOUBT_POLICY=resend`, which means at most one duplicate mail, accepted |
| Connection reuse (D-6) | **None**: connect, EHLO, STARTTLS, AUTH, send, QUIT per message. With pacing it is at most 1 mail per minute per destination, servers close idle sessions after 1-10 minutes, and reuse would add stale-connection handling for no measurable gain. The Graph token **is** reused (cached until 5 minutes before expiry, keyed by tenant + client + secret fingerprint) |
| SMTP down | Retries, then failed or dead letter. The destination card shows "✕ connection failed: … (3 attempts)", the badge turns red, and the service status goes `degraded`/`failing` with `consecutive_failures`. Other destinations are unaffected. A dead-lettered email can be retried from the service API |
| What the UI shows | Unchanged mechanism (`stats[cid]`: `sent`, `failed`, `last_ok`, `last_error`, `last_error_at`; the service adds `consecutive_failures`, `last_success_age_s`). The email card adds a target line (`smtp.corp.local:587 · STARTTLS · as alerts@corp · 4 recipients`) and a "TLS not verified" tag when applicable |
| Scrubbing | `_deliver` replaces every secret value of the channel, raw **and** its base64 forms (AUTH PLAIN/LOGIN payloads), with `<secret>`. The service runs `safe_error`. smtplib debug output is never enabled |

---

## 5. UI (Notifications settings and guide)

Destination dialog (`#nt-channel-dialog`):

* **Type picker**: a fourth tile, **Email** (`nt-type email`), after Telegram. The page intro becomes "…to Microsoft Teams, Slack,
  Telegram and email".
* With Email selected, a **transport switch** (segmented control): **SMTP server** | **Microsoft 365 (Graph)**.
* **SMTP fields**: Server (host), Security (STARTTLS 587 / TLS 465 / None 25; picking one sets the port unless the port was edited),
  Port, Sign-in (Account / None: relay by IP), User name, Password (type=password, `autocomplete="new-password"`), a collapsed
  "Advanced TLS" section with "Custom CA certificate (PEM)" (textarea) and the insecure checkbox with a red warning text.
* **Graph fields**: Directory (tenant) ID, Application (client) ID, Client secret (password field), Sender mailbox, plus a short
  checklist linking to the guide's "Microsoft 365" section.
* **Common fields**: From address (prefilled from user name or sender if it looks like an address), From name, Reply-to,
  **To / Cc / Bcc as recipient chips**: type or paste a comma/semicolon list, Enter or comma makes a chip, an invalid chip is red
  with a tooltip, Backspace removes, and "50 recipients max" counts down. Also Subject prefix, Minimum time between emails
  (select: immediate, 30 s, 1 min, 2 min, 5 min, 15 min), Format (HTML + text / Text only).
* **Secret fields**: on edit, the placeholder reads "Saved — leave blank to keep", exactly as the webhook URL does. **But**
  (D-9) if Server, Port or User name (SMTP) or Tenant or Client ID (Graph) changed, the placeholder switches to "Enter the password
  again: the server or account changed" and the field becomes required. The server enforces the same rule.
* **Buttons**: **Preview** (opens a wide preview dialog with an HTML/Text toggle and the subject line on top), **Send test email**
  (with the optional "Send test to" field shown inline), Cancel, Save destination.
* **Validation**: client-side for required fields, address syntax, port range and the 50-recipient cap. Server-side messages use the
  existing style, for example "NOC email: “bob@” is not a valid email address", "NOC email: use STARTTLS or TLS when signing in",
  "NOC email: port 8080 is not a mail port (25, 465, 587, 2525, 1025)" or "NOC email: enter the password again — the server or
  account changed".
* **Cards**: `nt-kind email` badge, the target line from section 4, recipient count with a tooltip listing the first 10, and status
  as today.
* **Layout and theme**: the dialog gets wider for email (`min(880px, 96vw)`) with a two-column field grid at laptop widths
  (1280-1440 px) and one column under 720 px. All new CSS uses the existing variables (`--panel`, `--ink`, `--muted`, `--line`,
  `--input-bg`, `--input-border`, `--chip-bg`, `--bad-bg`, `--red`, …). Any new variable (for example `--email` for the badge colour)
  gets a light value and an identical value in both dark blocks, as `docs/ui-theme.md` "Adding colours safely" requires, so
  `tests/ui-theme` keeps passing. The preview iframe has a fixed light paper behind it, because emails are mostly read light; the
  dark rendering is checked in tests (8.5).

`notifications-guide.html`: add section **"Email"** after Telegram, with these parts: choose a transport; SMTP relay vs account;
**Microsoft 365** (register an app in Entra ID, add the application permission Mail.Send, grant admin consent, restrict it to the
sender mailbox with RBAC for Applications, create a client secret and note its expiry, then enter tenant, client, secret and
sender); **on-prem Exchange** (receive connector allowing the StreamInsight IP, or 587 with an account; for Kubernetes, allow the
nodes' egress IPs); Gmail/Google Workspace (an app password requires 2-Step Verification, or use the Workspace SMTP relay);
**"Basic SMTP AUTH to Microsoft 365 is disabled by default from the end of December 2026"**; SPF/DKIM/DMARC are the mail
server's job; troubleshooting codes (535, 530 5.7.57, 550 5.7.1 relay denied, 5.7.60 SendAs denied, certificate errors). Update
"Network access" with ports 25/465/587 and 443 to login.microsoftonline.com and graph.microsoft.com, and "Security" to say that the
password or secret lives in `notifications.json` (0600) or the Kubernetes Secret.

---

## 6. Architecture per runtime

### 6.1 Monolith (stream A)

`src/streamscope/notify.py`: all email code goes here, so it is vendored by the existing mechanism and the vendored `time` (tzclock)
applies to the email text in the service without any new hook.

* **Constants** (new, module level): `SECRET_FIELDS`, `EMAIL_TRANSPORTS`, `SMTP_SECURITY`, `SMTP_PORTS`, `SMTP_DEFAULT_PORT`,
  `EMAIL_ADDR` (regex), `GUID` (regex), `MAX_RECIPIENTS = 50`, `EMAIL_ROWS = 50`, `MAX_CA_PEM = 16384`, `SMTP_TIMEOUT_S = 10`,
  `GRAPH_LOGIN`, `GRAPH_API`, `GRAPH_SCOPE`, `EMAIL_TINT` (per severity: light tint and text colour for group rows and chips),
  `EMAIL_WORD` (CRITICAL…RESOLVED), `DEFAULT_SUBJECT_PREFIX`, `_GRAPH_TOKENS` (dict cache) and `_GRAPH_LOCK`. `TYPES` gains
  `"email": "Email"`.
* **New pure functions**: `_header_text`, `_addr`, `_addresses`, `_mail_host`, `normalise_email(data, old, name)` (called by
  `normalise_channel` for `kind == "email"`, including D-9), `_email_counts`, `_email_subject`, `_email_text`, `_email_html`,
  `render_email(channel, items, cfg) -> dict` (keys `subject`, `text`, `html`, `preheader`, `count`), and `build_message(channel,
  payload) -> EmailMessage` (headers from the channel, body from the payload; Message-ID and Date at build time).
* **New transport functions** (I/O, vendored like `http_request`): `_tls_context(channel)`, `_check_addr(host, port)`
  (resolve + SSRF check), `_smtp_error(exc) -> DeliveryError`, `_smtp_send`, `_graph_token`, `_graph_send`, and
  `send_email(channel, payload, timeout=SMTP_TIMEOUT_S, endpoints=None, smtp_override=None) -> str` (returns the acceptance detail).
  `endpoints` and `smtp_override` exist only for test redirection.
* **Changed**:
  * `render()`: first line `if channel["type"] == "email": return "", render_email(channel, items, cfg)`. The webhook branches
    stay byte-identical, so the G3 parity for Teams/Slack/Telegram is unchanged.
  * `normalise_channel()`: accepts `email` (error text "destination type must be Microsoft Teams, Slack, Telegram or email").
  * `public_channel()`: `SECRET_FIELDS`, email `hint` = "".
  * `Notifier.__init__(…, send_email=send_email)`.
  * `_deliver`: if `channel["type"] == "email"` it calls `self.send_email(channel, payload)` instead of `self.send(url, payload)`,
    and scrubs all `SECRET_FIELDS`.
  * `_flush`: `min_interval_s`.
  * `_input_event` / `_digest`: add item field `since` (additive; the webhook renders ignore it).
  * `test()`: email path with `test_to` and the detail message.
  * New `preview(data)`.
* `app.py`: `POST /api/notifications/preview` in the same branch and with the same JSON-only guard as `/test` (`app.py:375`).
  Nothing else; the static file list is unchanged.
* `static/`: `index.html` (tile, fields, preview dialog), `app.js` (`NT_TYPES.email`, `NT_HELP.email`, `channelType()` per transport,
  chips, D-9 placeholder logic, preview, card target line), `styles.css` (dialog grid, chips, preview; variables only),
  `notifications-guide.html` (section 5).
* `pyproject.toml`: **0.15.0**, no new dependency. Python requirement stays `>=3.11`.

Config schema: no new top-level keys in `notifications.json` (an email destination is one more `channels[]` entry). The monolith
`config.json` is unchanged.

### 6.2 notification-service (stream B)

**Vendoring (byte-identical rule kept).** `tools/vendor_notify.py`:

* `FUNCTIONS +=` `_header_text, _addr, _addresses, _mail_host, normalise_email, _email_counts, _email_subject, _email_text,
  _email_html, render_email, build_message, _tls_context, _check_addr, _smtp_error, _smtp_send, _graph_token, _graph_send, send_email`.
* `CONSTANTS +=` `SECRET_FIELDS, EMAIL_TRANSPORTS, SMTP_SECURITY, SMTP_PORTS, SMTP_DEFAULT_PORT, EMAIL_ADDR, GUID, MAX_RECIPIENTS,
  EMAIL_ROWS, MAX_CA_PEM, SMTP_TIMEOUT_S, GRAPH_LOGIN, GRAPH_API, GRAPH_SCOPE, EMAIL_TINT, EMAIL_WORD, DEFAULT_SUBJECT_PREFIX,
  _GRAPH_TOKENS, _GRAPH_LOCK`. Keep source order: the generator copies `CONSTANTS` in list order, so list them in the order they
  appear in `notify.py`.
* `HEADER` gains the imports `base64`, `hashlib`, `ipaddress`, `smtplib`, `socket`, `ssl`, `threading`,
  `from email.headerregistry import Address`, `from email.message import EmailMessage`, `from email import policy as email_policy`,
  `from email.utils import formatdate, make_msgid`, `from urllib.parse import quote, urlencode` (whatever `notify.py` actually
  imports). The baseline text becomes the new commit, and `AGENT_VERSION = "0.15.0"`.
* `tests/test_vendored.py`: add the new names to `test_nothing_that_matters_is_missing`. The count threshold rises naturally.
* `prepare-context.sh` `BASELINE` and the Dockerfile label move from `1eab3b9` to the **merge commit of stream A**. The image installs
  monolith 0.15.0 from it, and the in-image identity test compares against that `notify.py`. The Dockerfile import check adds
  `import smtplib, ssl`.

**Service-owned code (not vendored).**

| File | Change |
|---|---|
| `secrets.py` | `secret_key(channel)` and `secret_value(channel)` from a type-to-field map (`teams/slack: url`, `telegram: bot_token`, `email: password` or `client_secret` by transport) |
| `service.py` | `_with_secrets` maps the key suffix to the field via `SECRET_FIELDS`. `_store` cleanup deletes stale keys of any `SECRET_FIELDS` suffix (today only `url`/`bot_token`, which would orphan email keys). `test()` has the email path. New `preview()`. Views strip `SECRET_FIELDS` |
| `engine.py` | Ported changes: `_flush` `min_interval_s`, item `since`, and `view` / render with **all** `SECRET_FIELDS` stripped or blanked |
| `sender.py` | `resolve_url` becomes `resolve(channel, secrets) -> (target, secret)`. For email, `attempt()` calls `self.send_email({**channel, field: secret}, payload, timeout=cfg.smtp_timeout_s, endpoints/smtp_override in test mode)`. The scrubbing covers base64 forms |
| `api.py`, `api/openapi.yaml` | `/api/notifications/preview`. The channel schema becomes `oneOf` teams/slack/telegram/**email**. Status and deliveries are unchanged (`type: email` appears) |
| `config.py` | `NT_SMTP_TIMEOUT_S` (10). `NT_TEST_SMTP_REDIRECT=host:port` and `NT_TEST_GRAPH_REDIRECT=http://mock`, both refused unless `NT_TEST_MODE`. `NT_AGENT_VERSION` default 0.15.0 |
| `metrics.py` | `notify_email_recipients_refused_total{channel}`. `notify_deliveries_total{type="email"}` comes for free |
| import Job (`migrate_config`) | email secrets go to the Secret through the generalised `secret_key` |
| `VERSION`, `pyproject.toml` | **1.1.0** (additive API, new channel type) |
| `CHANGELOG.md` | 1.1.0 entry |

**Chart `deploy/notification-service`** (0.1.3 -> **0.2.0**, appVersion 1.1.0):

* `networkPolicy.mailPorts: [25, 465, 587]`, a second egress rule to `0.0.0.0/0 except exceptCidrs` on those ports. It is enabled
  only when `networkPolicy.allowMail: true` (default **true**; false for sites without email).
* `config.smtpTimeoutSeconds: 10`, `testMode.smtpRedirect` and `testMode.graphRedirect` (scratch only; the chart `fail`s otherwise,
  like `redirect`).
* No route change: `PathPrefix /api/notifications` already covers `/preview`. No RBAC change: same Secret.

### 6.3 Images, tags, routes

| Image | Change | New tag (all from the same main-branch merge commit `<sha7>`) |
|---|---|---|
| `legacy-core` | monolith 0.15.0 (notify.py, app.py, static) via `BASELINE=<sha>` | `legacy-core:0.15.0-<sha7>`. Chart `deploy/legacy-core` 0.1.0 -> 0.1.1, appVersion 0.15.0 |
| `web-ui` | static files changed (index.html, app.js, styles.css, notifications-guide.html) | `web-ui:1.2.0-<sha7>`. Chart 0.2.0 -> 0.2.1, appVersion 1.2.0. **No new `exactPaths`** (no new static file) |
| `notification-service` | email transport, baseline moved | `notification-service:1.1.0-<sha7>` |

legacy-core has no NetworkPolicy, so its egress to the mail server is open. In a multi-node or restricted cluster, the mail server
or relay must accept the **node egress IPs** (pods are SNATed; on the lab cluster that is 192.0.2.105).

### 6.4 Compatibility rules

* Forward: 0.15.0 and 1.1.0 read every 0.14.x / 1.0.x settings file and row unchanged. The new fields exist only on email channels.
* Backward: **not compatible once an email destination exists** (finding 4). Rollback procedure: delete the email destinations in
  the UI, then downgrade; or restore the pre-upgrade `notifications.json` or settings row and remove the `<cid>.password` and
  `<cid>.client_secret` keys from the Secret. Documented in both CHANGELOGs and in 9.
* The service and monolith render byte-identical email payloads for the same inputs and zone (replay-parity test extended).

---

## 7. Security

* **Credentials at rest**: section 2.3. Never in values, git, chat, logs, API responses, `GET /api/notifications`, the service's
  PostgreSQL (`settings`, `deliveries.body`, `deliveries.snapshot`), metrics labels, or the import Job's output.
* **D-9, credential re-entry**: a saved password or client secret is reused only when the endpoint and identity fields
  (`host`, `port`, `username`, `security`, `tls_verify` for SMTP; `tenant_id`, `client_id` for Graph) are unchanged. This covers
  Save, Test and Preview. It closes the "point the host at my server and press Send test" credential leak on a UI without login.
  Turning `tls_verify` off also requires re-entry.
* **Logs**: `_deliver` scrubbing (raw + base64), the service's `redact()` registration of every secret read from the Secret (as
  today), smtplib `set_debuglevel` never used, and errors reduced to code + 200 chars.
* **TLS defaults**: STARTTLS on 587, verification on, TLS 1.2 minimum, no downgrade from STARTTLS to plain when the server does not
  offer it ("server does not offer STARTTLS" is an error, not a fallback).
* **Rate limits**: `min_interval_s` (60 s), `max_per_minute`, repeat windows, the 50-recipient cap and 20 destinations, so the
  worst case is bounded at about 60 mails per hour per destination. The test and preview endpoints use no per-client rate limit in
  the monolith (same as the existing test). The service could add 10 tests per minute per pod (cheap; include).
* **HTML safety**: `html.escape` everywhere (3.3), no remote content, `public_url` validated by `_url()`.
* **CRLF**: section 2.5.
* **SPF, DKIM, DMARC, ARC**: the **mail server's job**. StreamInsight submits to a server that signs and relays. The guide tells
  admins to send from a domain whose SPF and DKIM cover that server, or mail will land in spam.
* **From-address policy**: many relays (Exchange `5.7.60 SendAsDenied`, Microsoft 365, Gmail) require `From` to equal the
  authenticated account or a mailbox it may send as. The default `from_addr` is therefore the user name (SMTP) or `sender` (Graph).
  When they differ, the dialog shows "this server may require From to match the account", and the 5.7.60 / 550 5.7.1 errors map to
  that hint. We do **not** silently rewrite From.
* **Graph least privilege**: application `Mail.Send` scoped by RBAC for Applications to the sender mailbox, and the client secret
  expiry noted in the guide. The UI could show "secret expires …" only if the user types the date (optional field, deferred).

---

## 8. Test plan

### 8.1 Monolith, offline unit tests (stream A; `tests/test_notifications.py` extended plus `tests/cycle17/test_email_*.py`)

* **Fake SMTP server**: stdlib `socketserver.ThreadingTCPServer` in the test (aiosmtpd is not stdlib, and `smtpd` was removed in
  3.12). It speaks EHLO, STARTTLS, AUTH PLAIN/LOGIN, MAIL, RCPT, DATA and QUIT, with scripted replies (421, 450, 535, 550 per
  recipient, a disconnect after DATA, a slow reply beyond the timeout) and implicit TLS mode. TLS uses a **throwaway self-signed
  test certificate** generated at test time with `openssl req` if available (the test is skipped with a reason otherwise) and passed
  as `ca_pem`. A second certificate with the wrong host name tests verification.
* **Fake Graph**: `ThreadingHTTPServer` with `/tenant/oauth2/v2.0/token` (form check, `expires_in`, scripted `invalid_client`) and
  `/v1.0/users/{u}/sendMail` (checks Bearer, `Content-Type: text/plain`, base64 MIME that parses to our message; scripted
  202/401/403/429 + `Retry-After`), via `endpoints=`.
* **Validation**: every field rule in 2.1, D-9 re-entry, `security none + auth login` refused, ports, metadata IPs (literal and via
  a resolver stub), address parsing, the 50 cap, CA PEM with a private key refused.
* **Render goldens**: `tests/cycle17/golden/{single,burst,recovered,digest,test,text-only,60-items}.{html,txt,subject}` with a fixed
  clock and `TZ=America/New_York` (`time.tzset()`). Structural asserts: no `<script`, no `src=`/`url(` to http, no `<form`, every
  line under 998 octets, HTML under 100 KB at 60 items (50 rows + "+10 more"), multipart/alternative order, `Auto-Submitted`
  present, Bcc absent from headers but present in the envelope.
* **Escaping and injection**: input names with `<img onerror>`, `"`, `&`, U+202E and `\r\nBcc:` in every rendered field and header.
* **Engine**: `min_interval_s` holds and merges (no loss) and the first mail goes out immediately; recovery-only mail; a storm of
  500 events in 10 min gives at most 11 mails; the email channel does not delay a Teams channel in the same rule.
* **Secrets**: `public()`, the log, stats errors and test/preview responses never contain the password or client secret (raw or
  base64), including after a 535 failure and a Graph `invalid_client`.
* **Existing**: all current `tests/test_notifications.py` tests unchanged and green (webhook payload bytes identical).

### 8.2 Service, offline (stream B; `services/notification-service/tests/`)

* `test_vendored.py` (AST identity, generator reproduces the file, new names present).
* `test_email_sender.py`: retry classification under `parity` and `extended`, dead letter, manual retry, partial refusal metric,
  test-mode SMTP and Graph redirect refused outside test mode.
* `test_secrets` additions: `<cid>.password` and `<cid>.client_secret` written, rotated and removed; stale-key cleanup; D-9 on the
  service save path.
* **Leak test**: after save, test, preview, a send and a failure, `SELECT` every text column of every table in the schema and assert
  that no secret appears (raw or base64).
* `test_replay_parity.py` extended: the same event stream through the monolith Notifier and the service engine gives identical
  email payloads (subject, text, html) with the zone fixed.
* `test_migrate_config.py`: a 0.15.0 `notifications.json` with an email destination imports, and the secret lands in the Secret.
* `tests/cycle17/test_helm.py`: `helm template` with `allowMail` true and false, the scratch redirect guard, and NetworkPolicy ports.

### 8.3 Guard tests across both runtimes

* A grep-style test asserting that no `("url", "bot_token")` literal tuple is left in `notify.py`, `engine.py` or `service.py`
  (everything uses `SECRET_FIELDS`).

### 8.4 Contract

* `api/openapi.yaml` validated in `test_contracts.py`; `GET /api/notifications` shape for an email channel equals the monolith's.

### 8.5 UI (stream A; `tests/cycle17/ui/`, same method as `tests/ui-theme`: the real monolith run locally plus a headless browser)

* Screenshots in **light and dark** at 1366×768 and 1440×900: the dialog with SMTP, with Graph and with the insecure warning; chips
  with an invalid address; the D-9 re-entry state; the preview dialog (HTML and Text); the email card (OK and failing). The rendered
  email goldens are also screenshotted with `prefers-color-scheme` emulated light and dark.
* `tests/ui-theme/test_ui_theme.py` stays green (no undefined variables, no literal light backgrounds outside the allow-list). If an
  allow-list entry is truly needed, the main session edits that shared test.
* Accessibility: labels on every field, the chip input announces errors (`aria-live`), and keyboard-only flow (`tests/test_accessibility.py`
  style).

### 8.6 Cluster and lab verification (needs approvals, listed in the open questions)

1. **Mail catcher (APPROVAL)**: Mailpit (`axllent/mailpit`, mirrored to ECR) in a throwaway namespace `si-c17-scratch`, reached by
   a scratch notification-service release through `extraEgress` and `testMode.smtpRedirect`. Assertions use Mailpit's HTTP API
   (message count, headers, HTML size, no Bcc header). Gates: G3-email parity (legacy-core vs service payloads), G8-email
   (SMTP down, 4xx, 5xx, dead letter, retry), G6 leader kill during a send (at most one duplicate), G11 leak scan (PostgreSQL,
   logs, API) and a storm pacing check. Delete the namespace afterwards (**APPROVAL** for cleanup, as in cycle 10).
2. **Graph without a tenant**: the cycle-10 `mock-webhook` extended with token and sendMail endpoints (`testMode.graphRedirect`).
3. **legacy-core in the cluster**: an email destination pointed at the Mailpit service, plus legacy-core egress (no policy), and
   the test button.
4. **Lab 192.0.2.159 (APPROVAL; production)**: after the upgrade in section 9, add **one** email destination to a server the user
   names, press Send test, check rendering in Outlook desktop, Outlook web, Gmail web and Apple Mail if available (light and dark),
   and then (only if the user agrees) attach it to the existing rule for a 24 h soak. The lab has no local MTA and no internal relay
   is known: **the user must name the server**.
5. **Real Exchange / M365 (user-supplied, entered by the user in the UI, never in chat or files)**:
   * SMTP: host, port, security, account and password **or** a relay allow-listing of the lab IP 192.0.2.159 and the k3s node IP
     192.0.2.105, a permitted From address, the internal CA (PEM) if any, and a test mailbox.
   * Microsoft 365: tenant ID, client ID, client secret, sender mailbox UPN, admin consent for application Mail.Send, an RBAC for
     Applications scope (or legacy access policy) that includes the sender, and outbound 443 to login.microsoftonline.com and
     graph.microsoft.com (TCP reachable from the lab today).
   * On-prem Exchange: the receive connector settings above and a recipient mailbox.

---

## 9. Lab deployment of the monolith (root@192.0.2.159): observed, proposed, **not executed**

**Observed (read-only, 2026-11-18)**

| Item | Value |
|---|---|
| OS | Rocky Linux 9.8, host name `localhost.localdomain`, system zone EST (America/New_York) |
| Service | systemd `streamscope.service` (+ drop-in `50-graceful-stop.conf`: `KillMode=mixed`, `TimeoutStopSec=90`); `User=streamscope`, `ProtectSystem=strict`, `ReadWritePaths=/tsanalyser/lib/streamscope /etc/streamscope`, `CAP_NET_RAW`, `CAP_NET_BIND_SERVICE` |
| Runtime | venv `/opt/streamscope/venv`, **Python 3.11.13**, OpenSSL 3.5.5; `ExecStart=/opt/streamscope/venv/bin/streamscope --config /etc/streamscope/config.json` |
| Installed | **streamscope 0.14.0** from the wheel `/tsanalyser/streaminsight-0140-release/streamscope-0.14.0-py3-none-any.whl` (`direct_url.json`) |
| Static files | served by `app.py` from the package data (`static/*`), so they are replaced by the wheel |
| Config | `/etc/streamscope/config.json` (0640). Notifications: `/tsanalyser/lib/streamscope/notifications.json` (0600, enabled, **1 Telegram destination, 1 rule**, `public_url` empty, `instance_name` empty) |
| Backups convention | `/tsanalyser/backups/streamscope-before-<ver>-<UTC>/` with `notifications.json`, `configuration/`, `installed-packages.txt`, `effective-service.txt`, `runtime.tar.gz`, `manifest.json`, `SHA256SUMS`; release folders `/tsanalyser/streaminsight-<ver>-release/` |
| Disk | `/` 82% used (1.3 GB free); `/tsanalyser` 27 GB free, so backups and the wheel go there |
| Mail path | no local MTA (postfix, sendmail and exim inactive or absent), no proxy env, firewalld not running; **outbound TCP connects succeed** to smtp.office365.com:587 and :25, smtp.gmail.com:465, login.microsoftonline.com:443, graph.microsoft.com:443 (TCP handshake only, nothing sent). No internal relay is known |

**Proposed procedure (each step needs the user's go-ahead; production)**

1. Build `streamscope-0.15.0-py3-none-any.whl` from the release commit on the workstation (`python -m build --wheel` or
   `pip wheel --no-deps .`) and record the sha256.
2. Copy it to `/tsanalyser/streaminsight-0150-release/` (new directory, nothing overwritten).
3. Backup to `/tsanalyser/backups/streamscope-before-0.15.0-<UTC>/` following the existing layout: `notifications.json`,
   `/etc/streamscope/config.json`, `systemctl cat streamscope`, `pip freeze`, a tar of
   `venv/lib/python3.11/site-packages/streamscope*`, `SHA256SUMS`, `manifest.json`.
4. Install with no dependency changes: `/opt/streamscope/venv/bin/pip install --no-deps --no-index <wheel>`, then `pip check`.
5. Restart in an agreed window: `systemctl restart streamscope`. Monitoring stops for the restart (up to the 90 s stop timeout
   plus start). There is no alarm or notification coverage during it, and the notifier's 30 s startup grace suppresses input-down
   mails right after.
6. Health: `systemctl is-active`; journal without tracebacks since the restart; `curl -s http://127.0.0.1/api/notifications`
   gives `load_error` empty, `settings.enabled` true, 1 Telegram channel, 1 rule; `GET /` gives 200 and the page shows the version;
   input count and running states equal the pre-upgrade snapshot; `GET /notifications-guide.html` has the Email section.
7. Functional (separate approval): add the email destination (8.6 step 4) and send a test.
8. **Rollback**: first remove any email destination (or copy back the backed-up `notifications.json`, owner `streamscope`, 0600).
   Then `pip install --no-deps --no-index --force-reinstall /tsanalyser/streaminsight-0140-release/streamscope-0.14.0-py3-none-any.whl`,
   restart, and repeat the health checks. Skipping the first step leaves 0.14.0 with notifications **off** (finding 4).

---

## 10. What you may be missing (decisions)

| # | Item | Mark |
|---|---|---|
| 1 | Per-recipient routing by input or severity | **Include now, no code**: make one email destination per audience and one rule per audience, which the rule model already supports. Add a note in the guide |
| 2 | Scheduled daily or weekly digest email (alarm counts per input, worst inputs, uptime) | **Defer, user decision** (Q5): needs a scheduler and an alarm-history query (alarm-service in the cluster), so it is its own cycle |
| 3 | Email on recovery | **Include** (existing rule flag "Recovery messages") |
| 4 | Ack or silence by reply via IMAP | **Defer, user decision** (Q2): needs an acknowledge/silence feature first |
| 5 | Attachments (chart PNG, CSV of the burst) | **Defer**: size, Gmail clipping and spam scoring; links back to the app are better. Inline CID images are not used |
| 6 | Mail-server health alarm / cross-channel fallback ("email failing" sent to Teams or Telegram) | **Defer, user decision**: today the UI badge, the service `failing` status and the heartbeat stop already signal it |
| 7 | Test mode | **Include** (preview, "Send test to", service test redirects) |
| 8 | From-address policy | **Include** (defaults to the account, hint on mismatch, no rewrite) |
| 9 | Quiet hours / business-hours routing | **Defer, user decision**: alerts are 24/7 in a NOC; per-rule schedules would be a rule feature, not an email one |
| 10 | Template customisation (logo, colours, extra footer text) | **Defer**. Include only a free-text "footer note" field (at most 300 chars, escaped). **User decision** (Q6) |
| 11 | Unsubscribe link | **Not needed** (operational mail, admin-managed lists). The footer says where to change it |
| 12 | S/MIME or PGP signing | **Not needed** |
| 13 | HTML size limits | **Include** (50 rows, under about 100 KB) |
| 14 | Exchange Online licence and app registration | **Include in the guide**: the sender must be a licensed or shared mailbox, the app registration needs an Entra admin, admin consent and an RBAC scope, and the client secret expires (calendar reminder). Certificate credentials instead of a secret: **defer** |
| 15 | Threading (down and restored of one input in one conversation via `References`) | **Defer**: easy later; grouped mails make it less useful |
| 16 | Delivery receipts (DSN NOTIFY=FAILURE) | **Defer** (needs mailbox polling to be useful) |
| 17 | Relay allow-list in Kubernetes (node egress IPs; multi-node later) | **Include in the deployment guide** (main session) |
| 18 | SMTP XOAUTH2 for Microsoft 365 | **Defer, user decision** (Q1) |
| 19 | National clouds (GCC High, 21Vianet) for Graph | **Defer** |
| 20 | Email in other languages | **Not needed** (i18n out of scope) |

---

## 11. Work streams and file ownership

Proposed as **cycle 17 (email)**; the main session confirms the number. Paths follow the CLAUDE.md parallel-cycle rules.

**Stream A: monolith core + UI** (worktree `c17-email-monolith`)

* Owns: `src/streamscope/notify.py`, `src/streamscope/app.py`, `src/streamscope/static/{index.html,app.js,styles.css,notifications-guide.html}`,
  `pyproject.toml`, `tests/test_notifications.py`, `tests/cycle17/test_email_*.py`, `tests/cycle17/golden/`, `tests/cycle17/ui/`,
  `services/web-ui/{VERSION,CHANGELOG.md}` (legacy-core has no VERSION or CHANGELOG; its version is the monolith's), `deploy/web-ui/Chart.yaml`,
  `deploy/legacy-core/Chart.yaml`, `archive/cycles-0-25:docs/cycle17-email-monolith.md` (history).
* **A1** (first, short): the pure part of `notify.py` (constants, `normalise_email`, `render_email`, `build_message`, transport
  functions, `render`/`public_channel`/`normalise_channel` changes) plus its unit tests, then merge to main. **This freezes the
  contract** (names in 6.2, payload keys, `send_email` signature).
* **A2** (after A1, in parallel with B): the Notifier changes (`_deliver`, `_flush`, `since`, `test`, `preview`), `app.py`, the UI,
  the guide, UI tests and screenshots.

**Stream B: service + chart + vendoring** (worktree `c17-email-service`)

* Owns: `services/notification-service/**` (including `tools/vendor_notify.py`, `notify_vendored.py`, `api/openapi.yaml`, tests,
  `prepare-context.sh`, Dockerfile, VERSION, CHANGELOG), `deploy/notification-service/**`, `tests/cycle17/test_helm.py`,
  `tests/cycle17/cluster/`, `tests/cycle17/mock-mail/`, `archive/cycles-0-25:docs/cycle17-email-service.md` (history).
* It may start right away on `secrets.py`, `sender.py`, `config.py`, chart and helm tests against the frozen contract in this
  document. It **regenerates `notify_vendored.py` and moves `BASELINE` only after A1 has merged**, and again after A2 if `notify.py`
  changed (A2 should not touch the vendored functions; if it must, it says so in its notes).
* The engine port of the A2 Notifier changes (`min_interval_s`, `since`) is done by B from A2's diff. This is the one coupling
  point: B finishes after A2.

**Main session only**: `docs/migration-plan.md`, `deploy/README.md`, `deploy/platform/*`, `CLAUDE.md`, `docs/release-1.0.md`
(release 1.1 table rows for the three tags), `archive/cycles-0-25:docs/deployment-guide.md` (mail egress, relay allow-list of node IPs), `README.md`,
`tests/ui-theme/*` (only if an allow-list change is unavoidable), and all approvals (Mailpit, lab).

**Order**: A1 → (A2 ‖ B) → images from one merge commit → scratch cluster tests (Mailpit) → staging legacy-core / web-ui upgrade
→ lab upgrade (approval) → real-server test (user credentials).

---

## 12. Trade-offs of the major decisions

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| D-1/D-3 libraries | stdlib only | aiosmtplib, MSAL, exchangelib | No dependency drift in the lab venv or the offline image build, and it is vendorable. Cost: our own token request (small) and no NTLM |
| D-2 M365 | Graph app-only | SMTP XOAUTH2; Basic SMTP AUTH | Basic is off by default from end-2026. Graph needs only 443, saves Sent Items, and has one permission to scope. Cost: an Entra app registration |
| D-2 EWS | not supported | exchangelib | Heavy dependencies, EWS retiring in Exchange Online; on-prem is covered by SMTP |
| D-4 IMAP | nothing now | APPEND copy, ack by reply | No acknowledge feature exists yet; Graph already saves a copy |
| D-6 connections | one per mail | pooled SMTP | At most 1 mail/min per destination; avoids stale sessions |
| D-9 credential re-entry | required on host or account change | keep secret when blank (webhook behaviour) | A UI without login must not let anyone redirect a saved password |
| D-13 pacing | `min_interval_s` 60 s, batch merging | send every batch at once | A storm becomes 1 mail/min with everything; cost: up to 60 s extra latency for email |
| Code location | all email code in `notify.py` | a separate `mail.py` module | Reuses the byte-identical vendoring and the tzclock hook; cost: notify.py grows by about 450 lines |
| Secret name | keep `si-notify-webhooks` | rename to `si-notify-secrets` | A rename needs a migration and RBAC change for a cosmetic gain |
| Dark mode | light-first design that survives inversion + `prefers-color-scheme` where supported | a dark-only or image-based design | Client support is uneven; colour-filled banners with white text read in both |

---

## 13. Sources

* Microsoft Exchange Team, Exchange Online to retire Basic auth for Client Submission (SMTP AUTH), schedule superseded:
  https://techcommunity.microsoft.com/blog/exchange/exchange-online-to-retire-basic-auth-for-client-submission-smtp-auth/4114750
* Microsoft Exchange Team, Updated Exchange Online SMTP AUTH Basic Authentication Deprecation Timeline (Jan 27, 2026; seen via
  secondary copies, single source for the December 2026 date):
  https://techcommunity.microsoft.com/blog/exchange/updated-exchange-online-smtp-auth-basic-authentication-deprecation-timeline/4489835 ;
  Message Center copy: https://mc.merill.net/message/MC786329?from=1&to=4
* Microsoft Graph user: sendMail: https://learn.microsoft.com/en-us/graph/api/user-sendmail?view=graph-rest-1.0
* RBAC for Applications in Exchange Online: https://learn.microsoft.com/en-us/exchange/permissions-exo/application-rbac
* Application Access Policies (legacy): https://learn.microsoft.com/en-us/exchange/permissions-exo/application-access-policies
* OAuth for IMAP, POP and SMTP (XOAUTH2):
  https://learn.microsoft.com/en-us/exchange/client-developer/legacy-protocols/how-to-authenticate-an-imap-pop-smtp-application-by-using-oauth
* Deprecation of EWS in Exchange Online:
  https://learn.microsoft.com/en-us/exchange/clients-and-mobile-in-exchange-online/deprecation-of-ews-exchange-online
* Gmail clipping at about 102 KB (vendor documentation, not Google):
  https://support.sendgrid.com/hc/en-us/articles/9298249378075--Message-clipped-Emails-Sent-to-Gmail-Inboxes ,
  https://www.emailonacid.com/blog/article/email-development/gmail-email-clipping/
* caniemail, `@media (prefers-color-scheme)` (single source, tested 2023):
  https://www.caniemail.com/features/css-at-media-prefers-color-scheme/
* CVE-2024-6923 (email header newline quoting), Debian tracker: https://security-tracker.debian.org/tracker/CVE-2024-6923
* Local sources of truth: `src/streamscope/notify.py`, `src/streamscope/app.py`, `src/streamscope/static/*`, `docs/ui-theme.md`,
  `services/notification-service/{src,tools,tests}`, `deploy/notification-service`, `docs/release-1.0.md`, `docs/migration-plan.md`
  (cycle 10), the lab host (section 9).
