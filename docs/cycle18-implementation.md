# Cycle 18: Admin page, implementation notes (work streams A and C)

Design: `docs/cycle18-admin-page.md`. Answers: `docs/cycles18-23-open-questions.md` (all defaults accepted; Admin stays unprotected this
release, warning line only). Branch base: `main` a96b641. Work stream B (per-browser time zone) is **not** in this change: it merges after
the cycles that edit the time helpers (`clockOptions`, `toLocalInput`, `alarmRange`, `drawAlarmChart`, `healthTime`). No version was bumped
(pyproject, web-ui VERSION/CHANGELOG/chart, legacy-core chart and baselines are the main session's step at merge).

## What changed

| File | Change |
|---|---|
| `src/streamscope/static/index.html` | Header keeps only the live clock. Nav: the Notifications tab became `data-view="admin"` with the same `#nt-badge`. New `#admin-head` (eyebrow, `<h1>Admin</h1>`, the "Anyone who can open StreamInsight…" line, `<nav id="admin-nav" class="subnav">` with five `data-admin` buttons, and `#admin-nt-scope`) at the start of `<main>`. New views `#admin-display`, `#admin-inputs`, `#admin-maintenance`, `#admin-server` inserted after `#notifications` (whose block is byte-unchanged). Import/export inputs removed from the Overview toolbar and `#clean-database` from the TS Analyzer toolbar; they exist only in Admin, same ids. |
| `src/streamscope/static/app.js` | `ADMIN_VIEWS`, `ADMIN_LOADERS`, `adminSectionOf`, `adminStoredSection`, `showAdmin`; `show()` maps `admin` to the stored section, highlights the Admin tab for any admin view, toggles `#admin-head`, `aria-current` and `#admin-nt-scope`, writes `#admin/<section>` with `replaceState`, stores `streaminsight.adminSection`, and clears an `#admin…`/`#notifications` hash when a non-admin tab is opened. `openFromHash()` accepts `admin[/<section>]` and the alias `notifications`. New `loadAdminInputs()`, `loadAdminServer()`, `resetAlarmView()`, `#admin-reset-filters` and `#admin-server-refresh` handlers, and a `storage` listener for `streaminsight.clockFormat`. `refresh()`, the theme IIFE, the clock-format change handler and the import/export/clean-database handlers are unchanged. |
| `src/streamscope/static/styles.css` | `.clock-controls label/select` rules removed (unused). New block `/* Admin page (cycle 18) */` at the end: `.subnav`, `.scope-chip`, `.admin-grid`, `.admin-actions`, `.admin-kv`, `.kv-table`, narrow-screen rules. Variables only, no literal colours. |
| `src/streamscope/static/notifications-guide.html` | "Notifications tab/page" wording -> **Admin → Notifications** (5 places: intro, three "Add destination" steps, delivery log). |
| `theme-init.js` | unchanged (md5 `3d8fab6630792e5f88ef3f442ab7b957`, pinned by the cycle 18 test). |
| `tests/cycle18/` | `test_admin_page.py` (offline), `ui/run_local.py` (real monolith on 127.0.0.1:18018 with two disabled fake inputs), `shots/` (11 screenshots). |
| `tests/ui-theme/test_ui_theme.py` | `test_header_has_theme_switch` -> `test_admin_has_theme_switch` (select inside `#admin-display`, not in `<header>`); version pins dropped: the helm test reads `appVersion` from the chart, `test_versions_consistent` checks VERSION = chart appVersion and that the CHANGELOG starts with a version heading. |
| `docs/ui-theme.md` | "How to switch": Admin > This browser. |
| `tests/cycle1/02-tabs-load.sh` | Outside the design's file list, needed so the cluster regression keeps passing: the `admin` tab has no `<section id="admin">`, so the check maps it to `admin-display`. |

## Behaviour

- Routes: `#admin` opens the last used section (`localStorage streaminsight.adminSection`, default `display`); `#admin/<display|notifications|inputs|maintenance|server>`; unknown `#admin/<x>` -> `display`; `#notifications` (links in already-sent messages) -> `#admin/notifications`. `#alarms/<id>` and `#health` unchanged.
- Sub-nav clicks and admin views use `history.replaceState` (no history entry per section), as designed.
- Admin > Server is loaded on view entry and by its refresh button only (`/api/health?range=300` and `/api/status` through `Promise.allSettled`; either failing shows a message in `#admin-server-error` and "—" values). It is not polled by the 5 s `refresh()` loop.
- Admin > Inputs shows "N inputs configured." from a fresh `GET /api/status` on view entry.
- Reset saved view filters removes `streamscope.alarmFilters` and `streaminsight.adminSection`, resets the Alarms filter controls and `AF` state to the page defaults and toasts "Saved view filters cleared". Theme and clock format are kept.
- Clock format now follows other tabs (`storage` event), like the theme already did through `theme-init.js`.

## Deviations from the design

1. **Admin heading wrapper.** The design toggles `hidden` on `<nav id="admin-nav">`. The eyebrow, `<h1>` and warning line must hide with it, so the
   toggle is on a wrapper `<div id="admin-head" class="admin-head hidden">` that contains the nav; `#admin-nav` itself has no `hidden` class.
2. **Scope chip for Notifications.** The `#notifications` block is kept byte-identical, so its heading cannot carry a chip. A line
   `#admin-nt-scope` ("SERVER-WIDE Stored on the server; affects every user and every message sent.") in `#admin-head` is shown only while the
   Notifications section is active. The four new sections carry chips in their `<h2>`. Server has two chips: Server-wide and Read-only.
3. **`#notifications` scroll.** `<section id="notifications">` is a fragment target; once the Admin heading sits above it, the browser
   scrolled past the heading. `openFromHash()` scrolls to the top after the alias (immediately, next frame, and after `load` on a fresh page).
   Checked: same-document hash change and fresh load both end at `scrollY = 0`. (The built-in browser's own "navigate" call to a hash URL
   still showed the old scroll; a real `location.replace`/link click did not.)
4. **Guide wording.** The design names one occurrence (line 365); the guide had five "Notifications tab/page" references, all updated.
5. **Server facts shown.** Version, host, platform, host uptime, StreamInsight uptime (`/api/health`), history retention (`/api/status`), storage
   label + path. The restart-only table lists the keys of design section 1.2 with defaults; values other than retention and paths are not
   exposed by any API and are not shown.

## Adding an Admin sub-section

Cycles 20 (upload servers, remote sources) and 22 (report schedules) add sections. Four small steps, no change to `show()`:

1. `index.html`: add a button to `<nav id="admin-nav">`: `<button type="button" data-admin="<key>">Label</button>` (keep the `><button`
   whitespace style so no gaps appear between buttons).
2. `index.html`: add `<section id="admin-<key>" class="view admin-view">` after the last admin section (before `<section id="alarms">`), with
   `<div class="admin-section-head"><h2>Title <span class="scope-chip">Server-wide</span></h2><p class="muted-text">…</p></div>` (chip
   "This browser" for localStorage-only settings). Use `.admin-actions` rows, `.admin-grid` + `<label class="admin-field">` for forms and
   `.kv-table` for read-only tables. Every control needs a wrapping `<label>` or `aria-label`.
3. `app.js`: add `<key>: 'admin-<key>'` to `ADMIN_VIEWS`, and, if it loads data on entry, `'admin-<key>': () => loadAdmin<Key>()` to
   `ADMIN_LOADERS`. Define the loader near `loadAdminServer()`. Do not hook it into `refresh()` unless it really needs 5 s polling (then add
   `else if (view === 'admin-<key>') …` there). `#admin/<key>` deep links, tab highlighting, sub-nav state and the remembered section work
   automatically.
4. `tests/cycle18/test_admin_page.py`: extend `SECTIONS` (key -> view id, scope chips); the nav order, chip, label and routing tests then cover
   the new section. Add the section's own tests in its cycle's folder.

## Tests

- `python3 -m unittest discover -s tests/cycle18 -t tests` (offline, stdlib; `node --check` when node exists).
- Also green: `tests/ui-theme`, `tests/cycle17` (incl. `ui`), `tests/test_accessibility.py`, `tests/test_links.py`, `tests/test_notifications.py`.
  The web-ui byte-identity test (`ByteIdentical`) skips while `src/streamscope/static` is uncommitted and passes once committed (it compares
  `prepare-context.sh` with `BASELINE=HEAD`; the pinned baseline in `services/web-ui` is the main session's step).

## Browser verification (local, real monolith)

`PYTHONPATH=src python3 tests/cycle18/ui/run_local.py` (Python 3.14 venv with the project dependencies and the package metadata installed),
built-in browser at 1440x900 and 375x812, light and dark:

- Overview header has no selects; Admin tab active for every admin view; Overview click clears `#admin/...` from the URL.
- Theme changed in Admin applies at once; a second tab followed both the theme and the clock format (storage events); reload with Dark stored
  and the OS in light shows dark at first paint (shot 07).
- Clock format 24 h/12 h changes the header clock.
- `#notifications` -> `#admin/notifications` with the Admin tab and the Notifications sub-nav button active; `#admin` -> last section;
  `#admin/bogus` -> This browser; `#alarms/<id>` and `#health` unchanged.
- Import dialog opens from Admin > Inputs and closes; Clean database dialog opens from Admin > Maintenance (scope "analysis") and was closed
  without deleting. Export was not clicked (it is a download).
- Admin > Server shows version 0.15.0, host, uptimes, retention 30 days and the four storage paths.
- 375 px: no horizontal page scroll (`scrollWidth` = 375); the sub-nav wraps to two rows; long paths wrap. No console errors.

Shots: `tests/cycle18/shots/` 01 header+nav light/dark, 02 This browser light/dark, 03 Notifications via `#notifications` dark, 04 Inputs and
Maintenance light, 05 Server dark, 06 narrow light (Server) / dark (This browser), 07 reload in dark, no flash.

## Not verified here

- Lab monolith 192.0.2.159 and the Kubernetes web-ui/legacy-core images (design 7.4): need the version bump and deploy by the main session.
- Admin > Notifications with notification-service / health-service routes ON in the cluster (only the monolith endpoints were exercised).
- The "off"/"!" badge on the Admin tab with real destinations (same element and `ntBadge()` code as before; no destination was created).

## Correction (2026-11-22): Notifications stays a top-level tab

The user did not ask for Notifications to move (the move was one of the batch-accepted design defaults). Notifications is
again its own tab, right before Admin, and carries the `#nt-badge`; Admin's sub-nav no longer has a Notifications entry and
the `#admin-nt-scope` line is removed. `#notifications` opens the tab; `#admin/notifications` (links written while it sat under
Admin) opens it too. The guide and the Reports page point to the Notifications tab again. Theme, Clock, time zone, Inputs,
Maintenance, Server, Upload servers and File sources stay in Admin.
