# Cycle 18: Admin page

Status: DESIGN (2026-11-21). Author: architect. Baseline: `main` 54ce6cf (release 1.1: monolith streamscope 0.15.0, web-ui 1.2.0,
legacy-core 0.15.0, notification-service 1.1.0).

User request: "make Admin page and move all settings like theme and clock to the admin page".

Scope in one sentence: a new **Admin** tab groups every configuration control of the UI into five sub-sections (This browser,
Notifications, Inputs, Maintenance, Server); operational controls (filters, ranges, per-input dialogs, capture, inspector view) stay where
they are. It is a **UI-only change**: no new API endpoint, no backend or service change, no Gateway route change. It works in both runtimes
because it only calls endpoints that both already serve.

Facts checked for this design (read-only):

- The lab monolith (192.0.2.159, streamscope 0.15.0) serves `index.html`, `app.js`, `styles.css`, `theme-init.js` byte-identical to
  `src/streamscope/static` at 54ce6cf (md5 compared). No src/deployed difference to report.
- Lab `/etc/streamscope/config.json` top-level keys (values not read except harmless scalars): `access_log, cache_dir, capture_dir, database,
  http_bind, http_port (80), max_upload_bytes, media_dirs, rcvbuf_bytes, retention_days (30), streams (16), upload_dir`. Host zone
  `America/New_York`.
- `GET /api/status` returns `retention_days` in both runtimes (monolith `app.py`; health-service `api.py` `_status_legacy`).
  `GET /api/health` returns `hostname, version, platform, uptime_s, disks[{label, path, total_bytes, free_bytes, used_percent}]` in both.

---

## 1. Inventory

### 1.1 UI controls today (index.html / app.js)

| Where | Control (id) | Kind | Stored | Decision |
|---|---|---|---|---|
| Header | Theme `#theme-select` | display preference | browser, `localStorage si-theme` (theme-init.js) | **move** to Admin > This browser |
| Header | Clock format `#clock-format` (auto / 24 h / 12 h) | display preference | browser, `localStorage streaminsight.clockFormat` | **move** to Admin > This browser |
| Header | live clock `#clock` | status display | none | **stays** in the header (it is a clock, not a setting) |
| Nav | `+ Add input` `#add-stream` | operational, frequent | server | stays |
| Nav | Notifications tab (`data-view="notifications"`, badge `#nt-badge`) | configuration page | server | **becomes** Admin > Notifications; badge moves to the Admin tab |
| Overview toolbar | `↑ Import inputs` `#import-inputs`, format `#export-format`, `↓ Export inputs` `#export-inputs` | bulk configuration | server (`config.json streams` / source-registry) | **move** to Admin > Inputs (Q3) |
| Overview | search, All/Attention/Disabled filter, sort, graph stream/range/custom range, net metric | view state | memory | stay |
| Alarms | range, unit, PID, layout/scale/colour, custom range | view state | `localStorage streamscope.alarmFilters` | stay; Admin > This browser offers "Reset saved view filters" |
| SCTE-35 | filters, custom range | view state | memory | stay |
| TS Analyzer | `Clean database` `#clean-database` | destructive maintenance | server | **move** to Admin > Maintenance (Q3); the stream-card "history" action (`cardAction(...,'history')` -> `openDatabaseDialog('stream', id)`) stays |
| TS Analyzer | file select, Delete capture, Upload TS, Re-analyze, PSI export | operational | server | stay |
| Video Inspector | gain, zoom, deinterlace, parity, format, playback width, align dialog | view state | memory | stay |
| Picture quality | reference/output/model/scan job fields | job parameters | per job | stay |
| Health | range, severity, refresh | view state | memory | stay |
| Notifications | master switch `#nt-enabled`, destinations `#nt-channels` + `#nt-channel-dialog`, rules `#nt-rules` + `#nt-rule-dialog`, "Delivery and storm control" form `#nt-general`, preview dialog, delivery log `#nt-log` | server-wide configuration (+ its diagnostics) | server (`notifications.json` / notification-service `notify.*`) | whole page goes under Admin unchanged (Q2) |
| Input dialog `#stream-dialog` | name, id, URL, interface `#interface-select`, link mode, SRT latency, RIST buffer, encryption, passphrase, expected Mb/s, bitrate tolerance, capture buffer s, DF limit, PCR jitter limit, PCR accuracy alarm, enabled | per-input configuration incl. alarm thresholds | server | **stays** (edited in the context of the input; there are no global alarm thresholds to move) |
| Capture dialog `#capture-dialog` | record mode/duration, triggers (SCTE-35, loss, alarm priority, codes, pre/post, re-arm, cooldown), metadata | operational per input | server (worker) | stays |
| Meta dialog, align dialog, SRT dialog, stream detail, event dialog | operational | | | stay |
| Import dialog `#import-dialog`, database dialog `#database-dialog` | dialogs | | | stay top-level `<dialog>` elements; only their openers move |

### 1.2 Backend configuration (monolith `config.json`, read once at start by `MonitorManager.__init__`/`main()`)

| Key | Default | Used by | Runtime-editable? | Kubernetes equivalent | Admin treatment |
|---|---|---|---|---|---|
| `streams` | `[]` | inputs | **yes** (UI/API rewrite the file via `_write_config`) | source-registry (`LiveSource` CRs) | Overview cards, input dialog, Admin > Inputs (import/export) |
| `http_bind`, `http_port` | `0.0.0.0`, 8098 (lab 80) | `main()` | restart | chart `containerPort`/Service | Server: listed as restart-only, value not shown (no API exposes it) |
| `access_log` | false | `ApiHandler` | restart | chart value | same |
| `database` | required | Store, defaults of cache/pq/notifications | restart | CNPG per service | Server: path shown via `/api/health` disk label "Database" |
| `capture_dir`, `upload_dir`, `cache_dir` | required, `capture_dir/uploads`, `<db dir>/cache` | everything media | restart | PVC `si-media` / StorageClass | Server: paths via `/api/health` disks "Captures", "Uploads", "Cache" |
| `media_dirs` | `[]` | media roots | restart | PVC mounts | listed as restart-only |
| `pq_dir`, `pq_threads` | `<db dir>/pq`, auto | PQ jobs | restart | pq-service values | listed |
| `retention_days` | 30 | `Store.prune` | restart | `HS_RETENTION_DAYS` and per-service values | Server: value shown from `/api/status.retention_days` (read-only) |
| `max_upload_bytes` | `MAX_UPLOAD_BYTES` | upload handler | restart (file read once) | media-catalog values | listed |
| `max_capture_bytes`, `rcvbuf_bytes`, `srt_receiver` | module defaults, `auto` | receivers (passed at worker start) | restart | probe-worker / source-controller values | listed |
| `notifications_file` | `<db dir>/notifications.json` | Notifier | restart | notification-service DB | listed |

`notifications.json` (fields `enabled, instance_name, public_url, input_down_after_s, group_window_s, max_per_minute, heartbeat_url,
heartbeat_interval_s, channels, rules`) is **runtime-editable** through `GET/POST /api/notifications` (notification-service in the
containerised runtime): it stays fully editable on Admin > Notifications.

Hard-coded, **not** settings today (listed so nobody looks for them): health thresholds `health.py THRESHOLDS` (CPU 90/80 %, memory 90/85 %,
swap 50/40 %) and `DISK_FREE_PERCENT` (10/12 %); notifier constants `SIGNAL_LOSS_S`, `RESTORE_AFTER_S`, `STARTUP_GRACE_S`. Making them
editable needs a server-side settings API in both runtimes; out of scope (section 8).

### 1.3 Browser-local preferences (localStorage)

| Key | Written by | Notes |
|---|---|---|
| `si-theme` | `theme-init.js` `siTheme.set` | `system` removes the key |
| `streaminsight.clockFormat` | `#clock-format` handler (app.js ~124) | `auto` / `24` / `12` |
| `streamscope.alarmFilters` | `saveAlarmPrefs()` (app.js ~1317) | alarm view filters |
| `streaminsight.adminSection` (new) | `showAdmin()` | last Admin sub-section |
| `streaminsight.timeZone` (new, work stream B) | Admin > This browser | `""` = browser zone |

---

## 2. Principles

1. **Settings vs operations.** A control moves to Admin when it changes how the system or the UI behaves for later work (configuration).
   A control stays where it is when it is used while operating a feed (filters, ranges, capture, per-input edit, inspector view).
2. **Two scopes, labelled.** Admin shows each section's scope as a chip in its heading: **This browser** (localStorage, affects only this
   browser, no server call) or **Server-wide** (stored on the server, affects every user and the notifications). Nothing is in both.
3. **No new backend.** Every Admin section uses an endpoint both runtimes already serve. Restart-only keys are shown read-only or listed,
   never edited from the browser.
4. **Keep element ids.** Moved controls keep their ids (`theme-select`, `clock-format`, `import-inputs`, `export-format`,
   `export-inputs`, `clean-database`, `nt-badge`, all `nt-*`), so existing handlers, `theme-init.js` and tests keep working.
5. **Deep links keep working.** `#notifications`, `#health`, `#alarms/<id>` are in already-sent messages (notify.py `_link`); they must
   keep opening the same content.

---

## 3. Navigation, route and layout

### 3.1 Nav

`Overview · Alarms · SCTE-35 · TS Analyzer · Video Inspector · Picture quality · Health · Admin [badge] · + Add input`

- The `Notifications` tab button is removed; a new `<button class="tab" data-view="admin">Admin <span id="nt-badge" class="badge hidden">off</span></button>`
  takes its place (same badge element, so `ntBadge()` is unchanged: "off" when notifications are off with destinations, "!" when failing).
- Header after the change: brand left, live clock right (`<div class="clock-controls"><div id="clock"></div></div>`; the two `<label>`s
  are removed). The narrow-screen header rule (`@media (max-width:560px) .clock-controls`) stays valid.

### 3.2 Admin sections and routes

Each sub-section is its own `.view` section (siblings of the other views), plus one shared sub-nav strip. The existing
`<section id="notifications" class="view">` **is not moved in the DOM** and keeps its id; it simply becomes one of the Admin views. This keeps
the diff of the 160-line notifications block at zero (it is the conflict hotspot with other parallel designs).

| Sub-section (button) | View id | Hash | Scope chip | Content |
|---|---|---|---|---|
| This browser | `admin-display` | `#admin/display` | This browser | Theme, Clock format, Time zone (work stream B), "Reset saved view filters" |
| Notifications | `notifications` (existing) | `#admin/notifications`, alias `#notifications` | Server-wide | unchanged page |
| Inputs | `admin-inputs` | `#admin/inputs` | Server-wide | Import inputs, export format + Export inputs, the existing credential warning text, count of configured inputs (from `state.streams`) |
| Maintenance | `admin-maintenance` | `#admin/maintenance` | Server-wide | Clean database button (opens the existing dialog) with its explanation; a note that per-input history deletion is on each input card |
| Server | `admin-server` | `#admin/server` | Server-wide, read-only | version, host, uptime (`/api/health`), retention days (`/api/status`), storage locations (disk label + path, from `/api/health.disks`, no usage numbers: link to Health for usage), and a static table of restart-only keys (section 1.2) saying "set in `/etc/streamscope/config.json` and restart (monolith) or in the Helm values (Kubernetes)" |

`#admin` alone opens the last used sub-section (`streaminsight.adminSection`, default `display`). Unknown `#admin/<x>` falls back to
`display`. The sub-nav is `<nav id="admin-nav" class="subnav hidden" aria-label="Admin sections">` placed inside `<main>` before the
views; its buttons carry `data-admin="display|notifications|inputs|maintenance|server"` and `aria-current="page"` on the active one.
Above the sub-nav: eyebrow `ADMINISTRATION`, `<h1>Admin</h1>`.

### 3.3 app.js changes (exact functions)

| Function / block (line at 54ce6cf) | Change |
|---|---|
| `show(view)` (156) | Add `const ADMIN_VIEWS = {display:'admin-display', notifications:'notifications', inputs:'admin-inputs', maintenance:'admin-maintenance', server:'admin-server'}`. If `view === 'admin'`, map to the stored/default section. Tab highlighting uses `tabFor(view)` = `'admin'` for any admin view id, else `view`. Toggle `#admin-nav` visibility and `aria-current`. When an admin view is shown, `history.replaceState(null, '', '#admin/' + section)` and store the section; when a non-admin tab is clicked while the hash starts with `#admin` or is `#notifications`, clear the hash with `replaceState` (so a reload does not jump back to Admin). Existing `if (view === 'notifications') loadNotifications()` stays; add `if (view === 'admin-server') loadAdminServer()`. |
| `$$('.tab').forEach(...)` (170) | unchanged (the Admin tab has `data-view="admin"`) |
| new `showAdmin(section)` | thin wrapper `show(ADMIN_VIEWS[section] ? section-view : 'admin-display')`; bound to `#admin-nav button` clicks |
| new `async loadAdminServer()` | `Promise.allSettled([api('/api/health'), api('/api/status')])`, renders `#admin-server-facts` and `#admin-storage` with `esc()`; errors into `#admin-server-error` (role=alert). Called on view entry and by its own refresh button only (not by the 5 s `refresh()` loop) |
| `openFromHash()` (6655) | accept `admin` (with optional section arg) and the alias `notifications` (-> admin view notifications); everything else unchanged |
| `refresh()` (around 5290) | unchanged: `view === 'notifications'` is still the id of the active view |
| theme IIFE (118) and `#clock-format` handler (124) | unchanged code; the elements now live in `#admin-display` |
| new: storage listener for `streaminsight.clockFormat` | on `storage` event with that key, update `clockFormat`, the select, and redraw like the change handler (cross-tab parity with the theme) |
| new: "Reset saved view filters" | removes `streamscope.alarmFilters` (and `streaminsight.adminSection`), calls the existing alarm-prefs loader so the Alarms view resets, toasts "Saved view filters cleared"; does not touch theme, clock or time zone |
| `#import-inputs`, `#export-inputs` handlers (5329-5350) | unchanged (ids kept) |
| `#clean-database` handler (2503), `openDatabaseDialog()` (2472) | unchanged |

No new static file: Admin code goes into `app.js` so the web-ui chart `route.exactPaths`, nginx config and the monolith `STATIC_TYPES`
list stay as they are.

### 3.4 styles.css

New rules only, all colours through existing variables (`--panel`, `--line`, `--ink`, `--muted`, `--chip-bg`, `--info-bg`, `--btn-bg`):
`.subnav` (segmented button strip, wraps on narrow screens), `.admin-grid` (two-column form grid, one column at <= 720 px),
`.scope-chip` (small chip "This browser" / "Server-wide"), `.kv-table` (read-only key/value rows). Rules from docs/ui-theme.md apply:
no literal colours, any new variable defined in light `:root` and both dark blocks. The header `.clock-controls label/select` rules become
unused; remove them in the same commit (the ui-theme test for undefined variables is unaffected).

### 3.5 theme-init.js: still works, no change

`theme-init.js` runs in `<head>` before first paint and applies `si-theme` from localStorage; it does not depend on where the select is.
Its `storage` listener does `document.getElementById('theme-select')` and sets `.value` if present; the id is kept, so cross-tab sync
keeps updating the Admin select (it is in the DOM even while the Admin view is hidden). The app.js IIFE binds the select by id too.
`notifications-guide.html` has no control and keeps following the stored theme. Result: **theme-init.js is byte-unchanged**; the cycle 18
test pins its hash (`3d8fab6630792e5f88ef3f442ab7b957`).

---

## 4. Time zone (work stream B)

The header Clock select today only sets 12/24-hour; all times use the **browser** zone. The user asked earlier (decision of 2026-11-07)
for a runtime-selectable zone: own IANA zone, server zone, or UTC. Server-side this exists only in notification-service
(`GET/POST /v1/notifications/settings`, route off by default; the monolith prints the host's local time). For the UI, cycle 18 adds a
**per-browser** display zone in Admin > This browser:

- Select `#time-zone`: `Browser (<resolved name>)` (default, value `""`), `UTC`, `Other…` with a text input + `<datalist>` from
  `Intl.supportedValuesOf('timeZone')` (feature-detected; free text validated with `new Intl.DateTimeFormat(undefined,{timeZone})`).
  Stored in `localStorage streaminsight.timeZone`.
- `displayZone()` returns `undefined` for browser, else the IANA name. Changes in app.js:
  - `clockOptions()` (112): add `timeZone: displayZone()` so `fmtClock`/`fmtTime` (header clock, tables, toasts) follow it.
  - `drawAlarmChart()` (1878, `d.toLocaleDateString()`), `healthTime()` (5453-5470, `toLocaleString`/`toLocaleTimeString`): pass the same
    `timeZone`.
  - `toLocalInput()` (1288) and every place that parses a `datetime-local` value with `Date.parse` (`alarmRange()` for `#af-from/#af-to`,
    graph `#graph-from/#graph-to`, SCTE `#sf-from/#sf-to`, SRT `#srt-from/#srt-to`): replace with `zonedInput(t)` / `parseZonedInput(v)`
    helpers that convert through the display zone (offset from `Intl.DateTimeFormat(...).formatToParts`), so a typed 10:00 means 10:00 in
    the zone shown.
  - The coder greps `new Date(`, `toLocale`, `getHours`, `Date.parse(` in app.js and lists any other wall-clock use in
    `archive/cycles-0-25:docs/cycle18-implementation.md`.
  - Header clock shows the zone abbreviation when the display zone differs from the browser zone (e.g. `14:03:07 UTC`).
- A "Server" option needs the server's IANA name from an API; neither runtime exposes it in `/api/health` today, so it is **not** offered in
  cycle 18 (Q4). Timestamps in all APIs stay UTC epoch seconds; only formatting changes.

Work stream B touches chart/time helpers that other parallel designs (Health page, live-stream reports, PQ viewing) may also touch; it is
therefore separable and can be merged after them (section 6).

---

## 5. Protection

The app has no login; every endpoint the Admin page uses (`/api/notifications`, `/api/inputs/*`, `DELETE /api/database`) is already
reachable by anyone who can reach the UI. An Admin page therefore adds **no new exposure**, and hiding it behind a client-side password
would be cosmetic only.

Recommendation for cycle 18: **no application login**. Add one line under the Admin heading: "Anyone who can open StreamInsight can change
these settings. Restrict network access to the server." Real protection is a separate cycle that must work in both runtimes, e.g. an
optional HTTP basic-auth or OIDC check in front of `POST`/`DELETE` and `/api/inputs/export` (monolith: a config key with a password hash;
Kubernetes: the same check in web-ui nginx or an auth filter on the Gateway route). That needs its own design and test plan (Q1).

Destructive actions keep their existing guards (Clean database: type DELETE; Export: credential warning confirm; Import: preview +
confirm checkbox).

---

## 6. Work streams, file ownership, ordering

| Stream | Files | Content | Depends on |
|---|---|---|---|
| A: Admin shell and moves | `src/streamscope/static/index.html` (header `.clock-controls`; `<nav>` Notifications button -> Admin button; new `#admin-nav`, `#admin-display`, `#admin-inputs`, `#admin-maintenance`, `#admin-server` sections inserted **after** `</section>` of `#notifications`; remove `.toolbar-actions` import/export group from the Overview `.fleet-toolbar`; remove `#clean-database` from the TS Analyzer toolbar), `app.js` (section 3.3), `styles.css` (section 3.4), `notifications-guide.html` (text "Notifications page" -> "Admin > Notifications"; one occurrence at line 365) | all of sections 3 and 5 | none |
| B: Display time zone | `app.js` (section 4 functions), `index.html` (`#time-zone` controls inside `#admin-display` only), `styles.css` (none expected) | section 4 | A merged |
| C: Tests, docs, packaging | `tests/cycle18/**`, `tests/ui-theme/test_ui_theme.py` (rename `test_header_has_theme_switch` -> `test_admin_has_theme_switch`, assert it sits inside `#admin-display`), `docs/ui-theme.md` ("How to switch": Admin > This browser), `archive/cycles-0-25:docs/cycle18-implementation.md`, `pyproject.toml`, `services/web-ui/{VERSION,CHANGELOG.md,prepare-context.sh baseline}`, `deploy/web-ui/Chart.yaml`, `services/legacy-core` baseline, `deploy/legacy-core/Chart.yaml` | section 7 | A (and B if included) |

One coder can do A then B then C in one branch; the three files are shared, so A and B must not run in parallel with each other.

Coordination with the other parallel UI designs (Health page, PQ data/ingest/reports, PQ+Inspector viewing, live-stream reports, E2E
audit), for the main session's ordering:

- Cycle 18 A touches: the `<header>` block, the `<nav>` block, the Overview `.fleet-toolbar .toolbar-actions`, the TS Analyzer toolbar
  `#clean-database` button, inserts new sections after `#notifications`, and in app.js only `show()`, `openFromHash()`, the new Admin
  functions and the clock storage listener. It does **not** edit inside `#health`, `#quality`, `#inspector`, `#analysis` (except one
  button), `#alarms`, `#scte35` or `#notifications`.
- If another design adds a nav tab or a header control, merge cycle 18 A first (it fixes where nav/header items go: settings go to Admin).
- If the Health design changes `refresh()` or `loadHealth()`: no overlap. If it also wants host facts, it can reuse `loadAdminServer()`'s
  data shape or vice versa; neither blocks.
- Cycle 18 B touches `clockOptions()`, `toLocalInput()`, `alarmRange()`, `drawAlarmChart()`, `healthTime()` and the custom-range parsers;
  merge it **after** any design that edits those functions (Health page, live-stream reports), then rebase.

### Versions

| Component | From | To | Why |
|---|---|---|---|
| monolith `streamscope` (`pyproject.toml`) | 0.15.0 | **0.16.0** | UI feature |
| web-ui image / chart | 1.2.0 / chart 0.2.0 | **1.3.0** / chart **0.2.1** (appVersion 1.3.0; values unchanged) | serves the new static files |
| legacy-core image / chart | 0.15.0 / chart 0.1.0 | **0.16.0** / chart **0.1.1** (appVersion 0.16.0) | it is the monolith; keeps its bundled static identical |
| notification-service, health-service, all others | unchanged | unchanged | no API change; the `#notifications` link they vendor still resolves |

---

## 7. Test plan

### 7.1 Offline unit tests (`tests/cycle18/test_admin_page.py`, stdlib `unittest`, same style as `tests/ui-theme` and `tests/cycle17/ui`)

Markup and wiring (parse `index.html` / `app.js` / `styles.css` as text):

1. `<header>` contains no `<select>` and still contains `#clock`.
2. `#theme-select` (exact markup regex of the ui-theme test: values system, light, dark) and `#clock-format` (auto, 24, 12) are inside
   `<section id="admin-display">`; `#time-zone` too when B is merged.
3. Nav: no `data-view="notifications"` button; one `data-view="admin"` button that contains `id="nt-badge"`; tab order as in 3.1.
4. Sections `admin-display`, `admin-inputs`, `admin-maintenance`, `admin-server` exist with class `view`; `#admin-nav` has exactly the five
   `data-admin` values; each section heading carries a `.scope-chip` with the scope in 3.2.
5. `#import-inputs`, `#export-format`, `#export-inputs` are inside `#admin-inputs` and nowhere else; `#clean-database` inside
   `#admin-maintenance` and nowhere else; every element id is unique; every `$('#x')` / `getElementById('x')` in app.js resolves to an id in
   index.html (guards the moves).
6. `openFromHash` accepts `admin`, `admin/<each section>` and `notifications`; `notifications` is not removed from the accepted list.
7. `theme-init.js` md5 equals `3d8fab6630792e5f88ef3f442ab7b957` (unchanged).
8. Every control in the new sections has a label (reuse `test_every_control_has_a_label` logic from cycle 17); `node --check app.js`
   when node is available (skip otherwise), like `test_js_parses`.
9. New CSS rules use no literal colours; every `var(--x)` used is defined in light and both dark blocks (reuse the cycle 17 helpers).
10. B only: a small pure-JS harness run with node (skip without node) loads the zone helpers extracted by regex and checks
    `parseZonedInput(zonedInput(t)) === t` for UTC, America/New_York across the 2026-11-01 DST change, Asia/Kolkata, and browser zone.
11. Existing suites stay green: `tests/ui-theme`, `tests/cycle17`, `tests/test_accessibility.py`, `tests/test_links.py`,
    `tests/test_notifications.py`; web-ui byte-identity check (the web-ui test that compares the image context with `src/streamscope/static`).

### 7.2 UI screenshot tests (both themes)

Run the real monolith locally with an empty database (copy `tests/cycle17/ui/run_local.py` to `tests/cycle18/ui/run_local.py`, port 18018,
two fake inputs in `streams`, no SMTP sink needed) and take screenshots with the built-in browser at 1440x900 and 375x812. Commit to
`tests/cycle18/shots/`:

| # | Shot | Themes |
|---|---|---|
| 1 | Overview header + nav (no selects in header, Admin tab with "off" badge) | light, dark |
| 2 | Admin > This browser (Theme, Clock format, Time zone, reset button, scope chip) | light, dark |
| 3 | Admin > Notifications reached via `#notifications` (Admin tab active, sub-nav on Notifications) | dark |
| 4 | Admin > Inputs and Maintenance | light |
| 5 | Admin > Server (paths, retention, restart-only table) | dark |
| 6 | Narrow 375 px: header and Admin sub-nav wrap without horizontal scroll | light, dark |
| 7 | Theme switched to Dark from Admin, then reload: no light flash (screenshot right after navigation) | dark |

A test asserts the shot files exist (as in cycle 17).

### 7.3 Manual browser checks (local, then lab)

- Change Theme in Admin: page switches immediately; a second tab follows (storage event); reload keeps the choice without a flash.
- Change Clock format: header clock and table times change; a second tab follows (new listener).
- Time zone UTC (B): header clock shows UTC; an alarm custom range typed as 10:00 queries 10:00 UTC (check the request `since`).
- `#notifications`, `#admin`, `#admin/server`, `#alarms/<id>`, `#health` deep links; back/forward; clicking Overview clears an Admin hash.
- Import dialog opens from Admin > Inputs; Export downloads (GET only); Clean database dialog opens from Admin > Maintenance and from an
  input card's history action; Cancel closes it.

### 7.4 Lab verification

Production monolith 192.0.2.159 is read-only for agents: installing 0.16.0 there is the user's (or main session's, with approval) step.
After that install: `curl -s http://192.0.2.159/ | grep -c 'id="admin-display"'` = 1; md5 of the four static files equals the commit;
in the browser run 7.3 with **no POST** (do not save notification settings, do not import, do not delete; Export is a GET but contains
credentials, so skip it on production or delete the file immediately).

Kubernetes (k3s, one cycle at a time): build web-ui 1.3.0 and legacy-core 0.16.0 with Kaniko, `helm upgrade web-ui` (chart 0.2.1);
through the Gateway compare `/`, `/app.js`, `/styles.css`, `/theme-init.js` checksums with the commit; with notification-service route ON
and OFF, Admin > Notifications loads (`GET /api/notifications` answered by either owner); Admin > Server renders with health-service route
ON and OFF (`/api/health`, `/api/status` from either owner); rollout and `helm rollback web-ui` with a GET loop: 0 non-2xx.

---

## 8. Trade-offs

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Notifications placement | Under Admin as a sub-section, DOM unchanged | Keep a top-level tab; move only "Delivery and storm control" | The page is configuration end to end; splitting it would put half of one feature on two pages. Cost: one extra click to see the delivery log; the Admin badge still signals off/failing |
| Sub-sections as separate views | yes, existing `#notifications` reused in place | one `#admin` section with inner panels and the notifications block moved into it | zero diff inside the notifications block, smallest merge conflict with parallel designs, ids unchanged |
| Server config | read-only from existing endpoints | editable settings API (retention, paths) | paths and retention are restart-only in the monolith and Helm values in Kubernetes; editing them from the browser needs a new API in two runtimes and a restart story. Shown read-only with where to change them |
| Time zone | per-browser preference | one server-wide display zone | works in both runtimes today with no backend change; a server-wide zone needs a shared settings owner (today only notification-service has one, route off) |
| Protection | none in cycle 18, warning text | client-side password | a client-side gate adds no security because all APIs stay open; real auth must sit in front of the APIs (own cycle) |
| Code location | inside app.js | new `admin.js` | no Gateway `exactPaths`, nginx or `STATIC_TYPES` change |
| Import/Export and Clean database | moved to Admin | keep in place, or duplicate | they are bulk configuration and destructive maintenance; duplicates confuse and double the test surface. Per-input history deletion stays on the card |

---

## 9. Questions for the user (each with the recommended default)

1. **Protection**: leave Admin unprotected in cycle 18 (warning text only) and design real authentication as its own cycle?
   Default: yes, no login now.
2. **Notifications**: move the whole Notifications page under Admin (top-level tab removed, badge on Admin)? Default: yes; the
   alternative is keeping the tab and moving nothing from it.
3. **Import/Export inputs and Clean database**: move them off Overview and TS Analyzer into Admin (no duplicates)? Default: yes.
4. **Time zone**: add a per-browser time zone (Browser / UTC / any IANA zone) in this cycle, and defer a server-wide zone (and a "Server"
   option) to a later settings cycle? Default: yes.
5. **Server settings**: show storage paths and retention read-only (change in config.json / Helm values + restart), not editable from the
   UI? Default: read-only.
6. **Default Admin landing section**: This browser (Theme/Clock) or Notifications? Default: This browser, then last used.
