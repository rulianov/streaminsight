# Cycle 32 WP1: upload redesign UI (implementation)

Design: `docs/cycle32-upload-ux.md` (sections 3-7, 10-12; defaults of section 12 accepted). Scope: `src/streamscope/static/index.html`,
`app.js`, `styles.css` and `tests/cycle32/ui/`. No Python, service, deploy or release file was touched. The client works with the
old server (no `X-SI-Content-Check` header) and with the WP2 server (header `ts-head`).

## What changed

| Area | Result |
|---|---|
| `UploadKit` (`/* UploadKit:start/end */` in `app.js`) | Pure core, no DOM, no fetch: `sniffTs` (port of `tsdetect.sniff_bytes`), `check` (block / confirm per place and server mode), `rate` (EMA over about 10 s, null for 3 s), `eta`, `dur`, `view` (row view model for every state of 3.4), `announce`, `summary`, `parseTargets`, `savedKey`, `metaKey`, `limit`. `NON_MEDIA` and `LEGACY_NAMES` copy the server lists; a test keeps them equal |
| `UploadButton` (`/* UploadButton:start/end */`) | One helper for every file control: real `<button>` opens the hidden input with `input.click()`; start on selection; `add`, `start`, `open`, `setEnabled`; drop zone, overlay, role line hook; registry by target so resumed uploads find their next actions |
| Panel | `<section id="upload-queue">` with header (Uploads, summary, Clear finished, Hide/Show uploads), keyed `<li>` rows created once and patched (`UploadQueue.create/patch/sync`), progressbar with `aria-valuenow` and `aria-valuetext`, icon+label buttons, one `toggle` Pause/Resume button, Retry, Cancel (inline confirm above 1 GiB), Add details, Dismiss, next-action buttons, place chip, `#upload-live` (`role=status`, throttled to one write per 1.5 s, state changes only). The panel itself has no `aria-live` |
| Focus | Rows are patched, buttons rebuilt only when the set of actions changes (focus kept on the same `data-act`, else first button); a removed row moves focus to the next or previous row or the place's upload button; a choice line focuses its first button, Escape clicks the `data-safe` button |
| TS Analyzer | "Upload capture" button (multiple, no `accept`), help line with the limit from `X-SI-Targets`, whole `#analysis` view is a drop target with the "Drop to upload and analyze" overlay, client sniff of the first 2 KB (non-TS offers "Upload to Picture quality instead" / Skip), links "Open analysis #N" or "Show in TS Analyzer". The details dialog before upload is gone; "Add details" on the row (values go into the tus metadata when the upload is not created yet, else `PUT /api/library/meta` at the end, fallback `POST /api/capture/meta`) |
| Picture quality | Header: primary "Upload masters", secondary "Upload encodes", menu "More ways to add" (inbox upload, large-file advice; 2 menu items). Dashed drop zone at the top of the Library band with plain text (tap wording under `hover: none`), dropped files ask "Add N files as: Masters / Encodes / Inbox: decide later / Cancel". Empty state buttons call the same instances. Finish links "Compare against this master" (`pqOpenWith`) and "Show in library" |
| Import inputs | "Import inputs…" opens the file window; on selection the dialog opens and the preview runs ("Checking inputs.xlsx…"). Dialog: file line, "Choose another file", drop one file on the dialog. No native Choose File, no Preview button; Apply stays a checkbox plus "Apply import". The input keeps `.xls,.xlsx` accept |
| Interrupted uploads | `si.tus.<name>.<size>.<mtime>` unchanged (1.8.0 compatible), plus `si.tusmeta.<same>` JSON `{v, url, target, name, size, lastModified, title, place, started}`. At start-up at most 20 are checked with `HEAD`: 200 with offset < length gives an Interrupted row ("1.2 GiB of 4.0 GiB · kept until 14:05", expiry from `Upload-Expires`), 404/410 removes the keys. "Choose file to resume" (a one-off file window) accepts only the same name, size and lastModified, otherwise says which file; Discard sends `DELETE` |
| Large files | `largeFileHint(lead)` replaces `pqShowCopyHint` (kept as a wrapper): region `#upload-hint` with the enabled upload servers from `GET /api/upload-servers` (copy buttons), the server folders text (`pqRootHint`), File sources. Opened from the menu, the Faster ways button of a row, the empty state, a refused tus start. Hint size 20 GiB (`UploadKit.HINT_BYTES`); hard limit per target from `X-SI-Targets` (fallback `Tus-Max-Size`) |
| tus client | Logic unchanged (64 MiB, 2 parallel, 8 retries, 507 pause, `beforeunload`). Added: item fields (`place`, `ub`, `nextLinks`, `details`), `attempt`, `pausedBy`, 415 joins the "gone" codes, `tusAvailable()` reads `X-SI-Targets`, `Tus-Max-Size`, `X-SI-Content-Check`, the 8 s auto-removal of finished rows is replaced by "stay until dismissed" (rows without next actions go after 30 s), legacy `POST /api/upload` is a queue row (Cancel only) |
| Misc | `#toast` has `role="status"`; window-level drag guard ("Drop the file on an upload area") for file drags outside any zone; `.upload`, `.upload input`, `#upload-progress` removed from markup and CSS |

## Contract used (section 5)

* `OPTIONS /v1/uploads`: `X-SI-Content-Check: ts-head` present means the server checks content; absent means the old server:
  `UploadKit.check` then blocks names outside the legacy lists with "...This server accepts .ts, .mpg, ... for TS Analyzer; rename
  the file or update StreamInsight". Verified against the fake backend started with `--old-server`.
* A PATCH answering 415 `{error}` fails the row with that text and clears the saved URL.
* `X-SI-Targets` gives the per-target limits; larger files are blocked with the limit text and the Faster ways button.

## Tests

`tests/cycle32/ui/` (61 tests): `test_upload_kit.py` (node: sniff equals `tsdetect.sniff_bytes` on 9 heads, name lists equal the
server lists, check matrix, view model of every state incl. the exact progress text for fixed inputs, announce, rate, eta/dur),
`test_upload_static.py` (markup: hidden inputs with `tabindex=-1`/`aria-hidden`, exactly one controlling button each, no old
label/CSS, no `accept` on media inputs, regions, texts of section 4, CSS media rules, wiring), `test_upload_a11y.py` (toggle is
one action, safe answer first, progressbar values, announce only on state change, source rules that keep rows patched).
Manual/browser drivers (headless Brave over CDP, same helper as cycle 30): `fake_backend.py` (stateful tus server: throttling,
507 at 60 % for names containing "full", 415 for a non-TS head, `X-SI-Targets`, expiry, `--old-server`), `check_browser.mjs`
(27 checks at each of 1280 and 375 px, 54 of 54 ok, no console errors: keyboard reachability, start on selection, pause keeps focus, 507 reason and resume, MP4 confirm
line and Escape, blocked `.txt`, inline cancel confirmation, PQ buttons and role line, hint with the SFTP endpoint, interrupted
row after reload and Discard, import preview without a Preview button, no horizontal scroll), `check_old_server.mjs` (4 checks).
Screenshots: `tests/cycle32/ui/shots/`.

Adjusted existing tests (they asserted removed markup):
* `tests/cycle20/ui/test_pq_ui.py`: the add menu has 2 items not 4 (masters/encodes became buttons); the TS toolbar block now ends
  at the help line instead of `.upload-progress`; the needle `tusUpload(file, meta, target)` is now `PQ.uploadMasters = UploadButton(...)`.
* `tests/cycle18/test_admin_page.py`: `$('#import-inputs').onclick = ...` became `ImportUpload = UploadButton($('#import-inputs'), $('#import-file')`.

Pre-existing failures, not touched by this work (same on `965f25f`): `tests/cycle20/ui/test_pq_ui.py::test_names_tags_phases`
(its `grab` helper cannot find `mediaStem`), `tests/ui-theme::test_versions_consistent`, `tests/cycle31::test_version` (changelog
heading format), `tests/cycle21/test_framealign.py` crop subtest.

## Deviations from the design

1. Size and limit units follow the app's `fmtBytes` (GiB/MiB/TiB) instead of "GB": "up to 50 GiB each", "more than the 50 GiB browser limit".
2. The huge-file confirm line also has a "Skip" button (the safe answer Escape needs); the design lists two buttons.
3. The PQ drop zone holds text, help and the role line only; the Upload masters/encodes buttons stay in the page header right above
   (no duplicate buttons or inputs in the zone).
4. `Add details` appears for queued, uploading, paused and finished rows of the TS Analyzer and PQ buttons; it is not offered for legacy uploads.
5. The connection-lost pause text is "Paused: connection lost" (was "connection lost; press Resume to continue").
6. `#upload-hint` is a fixed panel at the top right (not inline in a view) so one element serves both places.

## Not done / for later cycles

* WP2 (server content check) and WP3 server tests are another coder's; without WP2 a non-TS body named `.ts` is only caught by the client sniff.
* Cancel-confirm threshold (1 GiB) is tested in the browser by setting `item.sent`; it was not run against a real 1 GiB transfer.
* Real touch devices and real file windows were not exercised (CDP cannot open the OS dialog; files were handed to `UploadButton.add`).

## Follow-up: browser pass fixes D1-D4

- D1: at 600 px and below `.analysis-toolbar` and `.toolbar-actions` get `min-width:0; max-width:100%` and `.file-select` is `width:100%` (styles.css, next to the cycle 30 rule). `check_browser.mjs` and cycle 30 `overflow375.mjs` now compare `scrollWidth` with the emulated width (375), not `innerWidth`.
- D2: a non-TS file in TS Analyzer shows "Not an MPEG-TS file." with `[Skip]` first and `[Add to Picture quality library]` second; the PQ button appears only when the extension is in the video list (`LEGACY_NAMES.pq`), otherwise only Skip. Focus lands on Skip (the safe choice); Escape still picks Skip.
- D3: the PQ help line next to Upload masters/encodes adds "Master = the original; encode = the version you want to score."
- D4: after Resume the row says "Resuming…" (queued and uploading) until a byte beyond the paused offset arrives (`item.resumeBase`).
- Tests: tests/cycle32/ui updated (kit, static, browser check) with new cases for Skip-only and Resuming.
