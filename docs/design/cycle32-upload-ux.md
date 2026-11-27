# Cycle 32: one upload pattern for every file control (design)

Status: design only. No production code, no shared files, no server changes. Author: architect, 2026-11-25.

## 0. Summary

The user expects one thing from an upload control: press **Upload**, the system file window opens, pick the file, press
OK, the upload starts. The screenshot they sent (an installer form with a native "Choose File" control, a disabled blue
"Upload" button, "Pause" and "612.4 MB of 2.62 GB") is **not from this repository** (no "installer", "vdcm" or
"Vendor" string exists in `src/` or `services/`); the pattern below is written for StreamInsight and is framework
free, so the owner of that other app can apply section 6 as is.

StreamInsight has three native file inputs and they behave in three different ways:

* **TS Analyzer "Upload TS"** is a `<label>` styled as a button around a `display:none` input. It is **not reachable
  with the keyboard** (a label is not focusable and the input is removed from the focus order), it filters the file
  window to six TS extensions, and after the pick it opens a details dialog that must be confirmed before anything
  uploads.
* **Picture quality** hides upload in an "Add files ▾" menu; one file opens the details dialog, several files start at
  once. The large-file advice is a fourth menu item.
* **Import inputs** opens a dialog with a native "Choose File" control plus a "Preview" submit button: exactly the
  pattern the user found confusing.

The shared tus queue (cycle 20 W3) is solid (resume, retry, 507 pause) but its UI loses focus on every state change,
announces itself noisily (`aria-live` on a container that is rebuilt with `innerHTML`), removes finished rows after
8 s with no next step, has no Retry, and resumes after a reload only if the user happens to choose the same file again.
There is no drag and drop anywhere.

Proposal: one `UploadButton` helper inside `app.js` (pure, node-testable core `UploadKit` + thin DOM part) used by all
three places. A primary button "Upload …" opens the file window immediately; the upload starts on selection (a one-line
inline confirmation only for huge files, files over the limit, or files whose **content** does not match the place);
drop zones with plain text; a keyed upload panel with name, size, speed, time left, percent and real icon+label
buttons (Pause, Resume, Cancel, Retry); finished rows with "Open analysis #N" or "Compare against this master";
interrupted uploads listed after a reload with "Choose file to resume"; large-file advice built from the live upload
servers (SFTP / FTPS / SMB endpoints). File types follow cycle 27: extensions are hints, content decides; the file
window is no longer filtered for media, and the server checks the first 2 KB (WP2).

Versions: monolith 0.22.0, web-ui 1.9.0 (static from the BASELINE commit), media-catalog 1.5.0 only if WP2 ships (the
recommended default). One coder, four work packages, about 1 400 changed lines including tests.

## 1. Sources and verification

* Code: `src/streamscope/static/index.html`, `app.js`, `styles.css` (main, commit e979314); `src/streamscope/uploads.py`,
  `tsdetect.py`, `library.py`; `services/media-catalog/src/media_catalog/tus.py`; `services/web-ui/nginx.conf`,
  `prepare-context.sh`; `deploy/media-catalog/templates/httproute.yaml`, `deploy/media-ingest/templates/httproute.yaml`.
* Prior decisions: `docs/design/cycle27-file-visibility.md`, `archive/cycles-0-25:docs/cycle27-w1-implementation.md` (content detection),
  `docs/migration-plan.md` (media-catalog owns `/v1/uploads`; media-ingest owns `/api/upload-servers`, `/api/inbox`).
* Running monolith (read-only GET/OPTIONS only): the tus client block of the served `app.js` (from "uploads: tus 1.0.0
  client" to "video inspector") is **byte-identical** to `src`; the served `index.html` has the same three file inputs
  with the same attributes (line numbers 5 lower: the deployed build predates the cycle 30 markup). `OPTIONS
  /v1/uploads` answers 204, `Tus-Version: 1.0.0`, `Tus-Extension: creation,expiration,termination`, `Tus-Max-Size:
  2199023255552` and `X-SI-Targets: uploads=53687091200,pq-references=…=2199023255552` (50 GiB for TS uploads, 2 TiB
  for PQ). No difference relevant to this design.
* Notification settings (`index.html` 2300-2530, `notifications-guide.html`): **no file control**; nothing to change.

## 2. Inventory

| # | Control | Where | Current behaviour | Proposed |
|---|---|---|---|---|
| 1 | "Upload TS" | `index.html:1272-1277`; `app.js:5431-5441`; `styles.css:359-389, 1351` | `<label class="upload">Upload TS<input id="upload-file" type="file" accept=".ts,.mpg,.mpeg,.m2ts,.mts,.trp">`, input `display:none`. Mouse only (no Tab stop; `.upload:focus-within` can never match). Single file. Pick opens `#meta-dialog` "Upload capture" (Name, Reference, Description; button "Upload and analyze"); closing the dialog silently drops the pick. tus target `uploads` (auto-analyse), or legacy `POST /api/upload` with the 3 px `#upload-progress` bar when tus is absent | Primary button **"Upload capture"** (icon arrow-up), opens the file window at once, `multiple`, no `accept` filter. Starts immediately with title = file stem; details are optional later ("Add details" on the row). Whole TS Analyzer view is a drop target. Client sniff of the first 2 KB: non-TS content offers "Upload to Picture quality instead" |
| 2 | "Add files ▾" menu | `index.html:1306-1340`; `app.js:9452-9516` | Menu items "Upload masters (references)…", "Upload encodes…", "Upload to the inbox…", "Copy large files to the server…"; one hidden `#pq-upload-file` (`multiple`, `accept` = 22 extensions of `VIDEO_EXTENSIONS`). 1 file → details dialog with role/tags; n files → start at once + toast. Different behaviour for 1 vs n | Two visible buttons in the PQ header: primary **"Upload masters"**, secondary **"Upload encodes"**; both start on selection. The menu becomes **"More ways to add ▾"** with "Upload to the inbox (role from subfolder)…" and "Copy large files to the server…". Library band gets a permanent drop zone |
| 3 | PQ empty-state buttons | `app.js:9239, 9284` | "Upload a master…" (primary), "Upload encodes…", "Copy large files to the server…" call the same menu targets | Same `UploadButton` instances (`open()`), texts "Upload masters", "Upload encodes", "Faster ways to copy large files" |
| 4 | Large-file hint `#pq-copy-hint` | `index.html:1350`; `app.js:9178-9196` | Static text: server paths, `scp`/`rsync`, "suit files up to tens of GB". Only from the menu; does not name the enabled SFTP / FTPS / SMB upload servers or Admin › File sources; never shown because of a file's size | Shared `largeFileHint()` panel, opened from every upload place and automatically for files above the hint size or over the target limit; lists enabled upload-server endpoints from `GET /api/upload-servers` (copy buttons), the PQ folders and File sources |
| 5 | Import inputs | button `index.html:604-610`; dialog `index.html:1886-1922`; `app.js:7855-7930` | "↑ Import inputs" opens a dialog containing label "Excel workbook" + native `<input id="import-file" type="file" accept=".xls,.xlsx" required>`, then submit "Preview", then checkbox "Apply these changes…" + "Apply import". Client check: extension and 2 MiB | Button **"Import inputs…"** opens the file window directly; on selection the dialog opens and the preview runs at once ("Checking inputs.xlsx…"). Dialog shows the file line and a secondary "Choose another file" button; drop accepted on the dialog. The "Preview" button disappears. Apply stays a deliberate step (checkbox + "Apply import"), because it changes live inputs |
| 6 | Upload queue `#upload-queue` | `index.html:1853`; `app.js:5136-5398`; `styles.css:1360-1438` | tus 1.0.0, 64 MiB PATCH, 2 parallel, 8 retries with back-off, 507 pauses, `beforeunload` guard. UI: whole list rebuilt with `innerHTML` on every state change (focus on Pause is lost), container `aria-live="polite"` (rebuilds are announced), `role="progressbar"` without `aria-valuenow`, text-only buttons, states lowercase ("waiting", "reconnecting…"), finished rows removed after 8 s, failed rows have only Dismiss, rate = average since start | Keyed panel with header ("Uploads", summary, "Clear finished", minimise), per-row view model, progress text "612.4 MB of 2.62 GB · 23 % · 41.2 MB/s · 49 s left", icon+label buttons, Retry on failure, next-action links on finish, separate `sr-only` live region for state changes only, smoothed rate |
| 7 | Resume after reload | `app.js:5136-5141` (`si.tus.<name>.<size>.<lastModified>` → upload URL) | Works only if the user re-selects the same file in the same place; nothing tells them | On load, saved uploads are checked with `HEAD` and shown as **Interrupted** rows: "1.2 GB of 4.0 GB uploaded · kept until 14:05" + "Choose file to resume" / "Discard" |
| 8 | Legacy upload | `app.js:5399-5430` | Raw `POST /api/upload`, 3 px bar, toast on end | Same queue row (no Pause, Cancel only), used only when `OPTIONS /v1/uploads` is not tus |
| 9 | Drag and drop | none (`dragover`/`drop` not used anywhere) | Dropping a file anywhere makes the browser open it and leave the app | Drop zones in TS Analyzer, PQ library and the import dialog; a window-level guard stops accidental navigation and says "Drop the file on an upload area" |
| 10 | Admin › Upload servers | `index.html:785-830`; `app.js:11604-11800` | SFTP / FTPS / SMB / NFS endpoints and upload-only accounts; files land in the PQ inbox | Unchanged; read by `largeFileHint()` |
| 11 | Admin › File sources | `index.html:840-870` | Pull imports from SFTP / FTP / SMB, resumable, SHA-256 checked | Unchanged; linked from `largeFileHint()` |
| 12 | `#toast` | `index.html:3071` | No `role`; upload done/failed toasts are not announced | `role="status"` (the upload panel no longer depends on toasts) |
| 13 | Server name filter | `uploads.py:68-77, 264-270, 437-439`; `tus.py:115-119, 245` | Target `uploads`: name must end in `MEDIA_EXTENSIONS` (6), error text "unsupported capture file name"; PQ targets: `VIDEO_EXTENSIONS` (22). Content is not checked on upload; a non-TS file named `.ts` is stored and its analysis fails afterwards | WP2: refuse only known non-media names at creation (clear text), check content when the first 2 KB arrive (section 5) |

## 3. The pattern (behaviour)

### 3.1 Start

1. One prominent button per place, text "Upload …" naming the kind ("Upload capture", "Upload masters"). It is a real
   `<button>`; the `<input type="file">` is hidden and opened with `input.click()` inside the click handler (user
   activation is preserved; the PQ menu already does this in production).
2. No separate "Choose File" control, no disabled Upload button, no submit step.
3. On selection each file is checked locally (size, limit, first 2 KB) and then starts. The checks take < 50 ms per
   file (one 2 KB `slice().arrayBuffer()`).
4. A **confirmation line** appears inside the upload panel row (not a modal) only when:
   * the file is above the hint size (default 20 GiB) → "Upload anyway" / "Faster ways to copy large files";
   * the content does not match the place (TS Analyzer and the first 2 KB are not TS) → "Upload to Picture quality
     instead" / "Skip";
   * in import: never (preview is harmless).
   A file **over the target limit** (from `X-SI-Targets`) or with a known non-media extension is blocked at once with
   the reason and the large-file link; no request is sent.
5. Metadata: the upload starts with the title = file stem (`mediaStem`). The row has "Add details" which opens the
   existing `#meta-dialog`; values saved before the end are kept on the item and written with `PUT /api/library/meta`
   when the upload finishes (immediately when already finished). Today's tus metadata at creation is unchanged (title
   is still sent).

### 3.2 Drag and drop

* TS Analyzer: the whole `#analyze` view; an overlay appears during a file drag: "Drop to upload and analyze".
* Picture quality: a permanent dashed zone at the top of the Library band (section 7.1). Dropped files ask the role in
  one line: "Add 3 files as: [Masters] [Encodes] [Inbox: decide later] [Cancel]".
* Import dialog: the dialog body; one file only ("Drop one .xls or .xlsx file").
* Only drags that carry files (`dataTransfer.types` includes `Files`) react. A window-level `dragover`/`drop` guard
  calls `preventDefault()` for file drags outside any zone and shows "Drop the file on an upload area".
* Touch devices (`@media (hover: none)`): zone text becomes "Tap Upload masters or Upload encodes to choose files".

### 3.3 Multiple files

| Place | `multiple` | Notes |
|---|---|---|
| TS Analyzer | yes | Each finished file starts its own analysis (server behaviour unchanged); analyses queue as today |
| PQ masters / encodes / inbox | yes | Same as today for n files, now also for 1 file (no dialog) |
| Import inputs | no | One workbook per preview |

At most 2 uploads run at a time (unchanged `Uploads.max`); the rest show "Waiting".

### 3.4 States

| State | Row label | Progress text | Buttons | Announced (live region) |
|---|---|---|---|---|
| confirm | "Needs your choice" | reason line | per 3.1.4 | "name needs a choice: reason" |
| blocked | "Not uploaded" | reason | "Faster ways to copy large files" (when size), Dismiss | "name not uploaded: reason" |
| queued | "Waiting" | "2.62 GB" | Pause, Cancel | — |
| uploading | "Uploading" | "612.4 MB of 2.62 GB · 23 % · 41.2 MB/s · 49 s left" | Pause, Cancel | "Upload started: name" (first time only) |
| retrying | "Reconnecting (attempt 3 of 8)" | bytes, no speed | Pause, Cancel | — |
| paused (user) | "Paused" | "612.4 MB of 2.62 GB · 23 %" | Resume, Cancel | "Upload paused: name, 23 percent" |
| paused (server) | "Paused: not enough free space" / "Paused: connection lost" | same | Resume, Cancel | "Upload paused: name. reason" |
| finished | "Finished" | "2.62 GB in 1 min 04 s" | next action(s), Dismiss | "Upload finished: name. Analysis 123 started." |
| failed | "Failed: reason" | bytes so far | Retry, Dismiss | "Upload failed: name. reason" |
| interrupted (after reload) | "Interrupted" | "1.2 GB of 4.0 GB · kept until 14:05" | Choose file to resume, Discard | — (one summary: "2 interrupted uploads can be resumed") |

Rules:
* Speed: exponentially smoothed over about 10 s of samples; "—" for the first 3 s; time left only while uploading.
  Units from the existing `fmtBytes`; percent integer, one decimal below 1 %.
* Cancel when more than 1 GiB is already on the server asks inline: "Stop and delete the 3.1 GB uploaded so far?
  [Delete upload] [Keep uploading]". Below 1 GiB it cancels at once.
* Finished rows stay until dismissed or "Clear finished"; the panel can be minimised to its header ("Uploads · 1
  running · 2 finished"). Rows without a next action (none today) disappear after 30 s.
* Retry re-runs the same file through the same `UploadButton` (a new tus item; if the server still has the upload,
  `runUpload` resumes from its offset through the saved URL).
* Leaving the page while anything is queued, uploading or retrying keeps the existing `beforeunload` prompt.

### 3.5 Next actions on finish

| Target | Link(s) |
|---|---|
| `uploads` with `analysis_id` | "Open analysis #123" (`openReport(id)` in the TS Analyzer view) |
| `uploads` without id (analysis refused) | "Show in TS Analyzer" (selects the file) + the server error text |
| `pq-references` | "Compare against this master" (`pqOpenWith(path)`), "Show in library" |
| `pq-outputs` | "Show in library" |
| `pq-inbox` | "Show in library (inbox)" |

### 3.6 Resume after reload

Browsers cannot reopen a `File` after a reload, so resume needs one pick. Storage: keep `si.tus.<name>.<size>.<mtime>`
= upload URL exactly as today (old and new UIs stay compatible both ways) and add `si.tusmeta.<same>` = JSON
`{v:1, url, target, name, size, lastModified, title, place, started}`. At start-up (after `tusAvailable()`), at most 20
entries are checked with `HEAD`; 200 with offset < length → Interrupted row; 404/410 → both keys removed. "Choose file
to resume" opens a one-off file window; the picked file must match name, size and lastModified, else: "This is a
different file. Choose name (4.0 GB, modified 24 Nov 18:02)." Discard sends `DELETE` (tus termination) and removes the
keys. Expiry comes from `Upload-Expires` (24 h server default).

### 3.7 Large files

* Hint size: 20 GiB (constant `UploadKit.HINT_BYTES`; open question Q2).
* Hard limit: per target from `X-SI-Targets` (50 GiB TS, 2 TiB PQ on the lab server); fallback `Tus-Max-Size`.
* `largeFileHint(lead)` replaces `pqShowCopyHint` and renders into a shared `#upload-hint` panel (role region,
  closable, focus moves to it):
  1. "Upload servers": each enabled server from `GET /api/upload-servers` (`servers[p].enabled`, `endpoint.url`) with a
     copy button: "SFTP sftp://…:2222: files go to the inbox and appear in Picture quality (and TS Analyzer when they
     are MPEG-TS) once picked up." If none is enabled: "An administrator can enable SFTP, FTPS or SMB upload in Admin ›
     Upload servers."
  2. "Copy to the server folders": today's `pqRootHint()` text (paths, `scp`, `rsync`).
  3. "Pull from another server": "Admin › File sources copies from SFTP, FTP or SMB and resumes after a drop."
  If `/api/upload-servers` fails (old server, route missing), parts 2 and 3 only.

## 4. Wording per place

| Place | Element | Text |
|---|---|---|
| TS Analyzer | button | "Upload capture" |
| | help line | "MPEG-TS files up to 50 GB each; analysis starts when the upload ends. You can also drop files here." (limit from the server) |
| | drop overlay | "Drop to upload and analyze" |
| | not TS (client sniff) | "“clip.mp4” is not an MPEG transport stream, so TS Analyzer cannot read it." [Upload to Picture quality instead] [Skip] |
| | huge | "“feed.ts” is 48.2 GB. A browser upload this large can take hours and pauses if this tab closes." [Upload anyway] [Faster ways to copy large files] |
| | over limit | "“feed.ts” is 72.0 GB, more than the 50 GB browser limit for TS Analyzer." [Faster ways to copy large files] |
| Picture quality | buttons | "Upload masters" (primary), "Upload encodes" |
| | menu | "More ways to add ▾": "Upload to the inbox (role from subfolder)…", "Copy large files to the server…" |
| | zone | "Drop video files here to add them to the library" / help "Any video file (MXF, MOV, MP4, MKV, TS, raw H.264, HEVC, VVC…) up to 2 TB each." |
| | drop role line | "Add 3 files as:" [Masters] [Encodes] [Inbox: decide later] [Cancel] |
| | non-video name | "“notes.txt” is not a video file." |
| Import inputs | button | "Import inputs…" |
| | dialog file line | "inputs.xlsx · 18 KB" + [Choose another file] |
| | checking | "Checking inputs.xlsx…" |
| | wrong file | "“inputs.csv” is not an Excel workbook. Choose an .xls or .xlsx file up to 2 MB." |
| | drop | "Drop one .xls or .xlsx file" |
| Panel | header | "Uploads", summary "1 uploading · 1 waiting · 2 finished", [Clear finished], minimise "Hide uploads" / "Show uploads" |
| | buttons | "Pause", "Resume", "Cancel", "Retry", "Dismiss", "Add details", "Choose file to resume", "Discard" |
| | place chip | "TS Analyzer", "Masters", "Encodes", "Inbox" (replaces "Uploads", "PQ references", …) |
| Global | stray drop | "Drop the file on an upload area" |

## 5. File types: current and proposed

Current: the file window is filtered (`accept`) to 6 TS extensions (TS Analyzer) and 22 video extensions (PQ). On
macOS the other files are greyed out, so `.tp`, `.m2t`, `.mp2t` or an extension-less recorder dump cannot even be
picked, while a non-TS file named `.ts` uploads fully and fails only in analysis. The server checks names only
(`safe_name`), with the unhelpful text "unsupported capture file name" for TS uploads.

Cycle 27 already decided that content decides (`tsdetect.sniff_bytes`: 4 sync bytes at 188 or 192 spacing in the first
2 KB; library lists unknown extensions in TS roots when TS by content; `NON_MEDIA_EXTENSIONS` are never media). This
design applies the same rule to uploads.

| Place | `accept` (client) | Client check (advisory) | Server rule (authoritative, WP2) |
|---|---|---|---|
| TS Analyzer (`uploads`) | none | `UploadKit.sniffTs(head)` (port of `sniff_bytes`); non-TS → confirm line offering PQ | Creation: refuse `NON_MEDIA_EXTENSIONS` (400 "“x.txt” is not a video file"); any other name accepted. First 2 KB received (or the whole file when shorter, with the existing extension fallback): not TS → 415 `NOT_TS_MESSAGE`, upload terminated, part deleted |
| PQ masters / encodes / inbox | none | non-media extension → blocked; else start | Creation: refuse `NON_MEDIA_EXTENSIONS`; extension in `VIDEO_EXTENSIONS` → unchanged; any other extension → must be TS by content at 2 KB, else 415 "Picture quality needs a video file (MXF, MOV, MP4, MKV, AVI, Y4M, WebM, IVF, OBU, raw H.264/HEVC/VVC) or an MPEG transport stream" |
| Import inputs | `.xls,.xlsx,application/vnd.ms-excel,application/vnd.openxmlformats-officedocument.spreadsheetml.sheet` | extension + 2 MiB (unchanged) | unchanged (`/api/inputs/import` parses) |

Contract changes (additive, WP2):
* `OPTIONS /v1/uploads` adds `X-SI-Content-Check: ts-head` so a new UI knows the server checks content. With an old
  server (header absent) the UI keeps today's name lists as a **blocking** check with the text "This server accepts
  .ts, .mpg, .mpeg, .m2ts, .mts and .trp for TS Analyzer; rename the file or update StreamInsight", so nothing uploads
  just to be refused.
* PATCH may answer 415 with JSON `{error}` and `Connection: close`; the client treats 415 as final and adds it to the
  "gone" set (clears the saved URL). 415 is already handled as a failure by the existing `r.status < 500` branch.
* `X-SI-Targets`, `Tus-Max-Size`, 413, 507, 409 name clash: unchanged.
* Same behaviour and texts in the monolith (`uploads.py`) and media-catalog (`tus.py`); a shared helper
  `check_upload_head(target, name, head) -> str | None` in `streamscope/uploads.py` (imported by media-catalog from
  the BASELINE, as it already imports `safe_name`).

## 6. Component spec

### 6.1 HTML (static parts)

```html
<!-- one per place; ids below are for TS Analyzer -->
<div class="upl" id="ts-upload">
  <button type="button" class="primary upl-btn" id="ts-upload-btn"
          aria-controls="upload-file" aria-describedby="ts-upload-help">
    <svg class="btn-ico" aria-hidden="true" focusable="false"><use href="#i-upload"/></svg>
    <span>Upload capture</span>
  </button>
  <input type="file" id="upload-file" class="upl-input" multiple hidden tabindex="-1" aria-hidden="true">
  <p class="upl-help" id="ts-upload-help"></p>          <!-- filled from the server limits -->
</div>

<!-- PQ library band -->
<div class="upl-zone" id="pq-drop" data-zone="pq">
  <p class="upl-zone-text"><b>Drop video files here to add them to the library</b></p>
  <div class="upl-zone-actions"><!-- the two UploadButton buttons are mounted here --></div>
  <p class="upl-help" id="pq-upload-help"></p>
</div>

<!-- once, end of <main>, replacing today's #upload-queue -->
<section id="upload-queue" class="upload-queue" aria-labelledby="upq-title" hidden>
  <header class="upq-head">
    <h2 id="upq-title">Uploads</h2><span class="upq-sum"></span>
    <button type="button" class="upq-clear">Clear finished</button>
    <button type="button" class="icon upq-min" aria-expanded="true" aria-controls="upq-list">
      <span class="sr-only">Hide uploads</span>–</button>
  </header>
  <ul class="upq-list" id="upq-list"></ul>
</section>
<div id="upload-live" class="sr-only" role="status" aria-live="polite"></div>
<section id="upload-hint" class="upl-hint" role="region" aria-labelledby="upl-hint-title" tabindex="-1" hidden></section>
<svg hidden><symbol id="i-upload" viewBox="0 0 16 16">…</symbol><symbol id="i-pause">…</symbol>
  <symbol id="i-play">…</symbol><symbol id="i-x">…</symbol><symbol id="i-retry">…</symbol></svg>
```

Row (created once per item, then patched):

```html
<li class="upload-item" data-upload="7" data-state="uploading">
  <div class="upload-item-head">
    <span class="upload-item-name" title="full name">name</span>
    <span class="upload-item-state"><span class="upl-chip">TS Analyzer</span> Uploading</span>
  </div>
  <div class="upload-item-bar" role="progressbar" aria-label="Upload of name"
       aria-valuemin="0" aria-valuemax="100" aria-valuenow="23"
       aria-valuetext="612.4 MB of 2.62 GB, 23 percent"><span style="width:23%"></span></div>
  <div class="upload-item-foot">
    <span class="upload-item-progress">612.4 MB of 2.62 GB · 23 % · 41.2 MB/s · 49 s left</span>
    <span class="actions"><button type="button" data-act="toggle"><svg class="btn-ico">…</svg><span>Pause</span></button>
      <button type="button" data-act="cancel"><svg class="btn-ico">…</svg><span>Cancel</span></button></span>
  </div>
  <p class="upload-item-msg" hidden></p>       <!-- reason, confirm line with its buttons -->
  <p class="upload-item-next" hidden></p>      <!-- next-action links -->
</li>
```

Pause and Resume are **one button** (`data-act="toggle"`) whose icon and label change, so focus stays on it. Buttons
that appear (Retry) receive focus only when the button that caused the change disappeared (Cancel confirm, Dismiss:
focus goes to the next row or to the place's upload button).

Removed: `.upload` label class and its rule, `.upload input {display:none}`, `#upload-progress` (legacy uploads use the
panel), the "Preview" submit and the visible `#import-file` label in the import dialog (the input stays, hidden, same
id, so existing code paths that read `$('#import-file').files[0]` are replaced by the helper's file).

### 6.2 CSS classes

| Class | Purpose |
|---|---|
| `.upl`, `.upl-btn`, `.btn-ico` | button + 16 px `currentColor` icon, gap 6 px; inherits `.primary` |
| `.upl-input` | the hidden input (also `hidden` attribute) |
| `.upl-help` | muted 12 px help line under a button or zone |
| `.upl-zone`, `.upl-zone.is-over` | dashed 2 px `var(--line)` border, 16 px padding; `is-over` = `var(--brand-border)` border and tinted background |
| `.upl-overlay` | fixed overlay inside `#analyze` during a file drag, text centred, `pointer-events:none` |
| `.upq-head`, `.upq-sum`, `.upq-list`, `.upq-clear`, `.upq-min` | panel header and list |
| `.upload-item[data-state=…]` | state colours: failed/blocked red text, paused muted, finished green check |
| `.upload-item-msg`, `.upload-item-next`, `.upl-chip` | reason / confirm line, next actions, place chip |
| `.upl-hint` | large-file panel, reuses `.pq-hint` look (`.pq-hint` stays as an alias for one release) |

Responsive and input type:
* `@media (max-width: 480px)`: `.upload-queue` left and right 16 px, width auto, `max-height: 60vh`; `.upl-btn` full
  width when it is the only action; zone actions stack; next-action links wrap.
* `@media (pointer: coarse)`: buttons in rows `min-height: 44px; min-width: 44px`.
* `@media (hover: none)`: zone text swaps to the tap wording (both texts in the markup, one hidden by CSS).
* `@media (prefers-reduced-motion: reduce)`: no width transition on the bar.
* Theme: only existing tokens (`--brand`, `--brand-border`, `--line`, `--muted`, `--red`, `--panel`, `--meter-bg`).

### 6.3 JS API

Two delimited blocks in `app.js` (same pattern as `/* PlayGate:start */`, so tests can extract them; no new static file,
because `services/web-ui/nginx.conf` serves only a fixed list of files).

```js
/* UploadKit:start  pure: no DOM, no fetch */
const UploadKit = {
  HINT_BYTES: 20 * 2 ** 30,
  CANCEL_CONFIRM_BYTES: 2 ** 30,
  NON_MEDIA: ['.txt', '.json', …],            // copy of library.NON_MEDIA_EXTENSIONS (test keeps them equal)
  LEGACY_NAMES: {uploads: [...6], pq: [...22]}, // used only when the server lacks X-SI-Content-Check
  sniffTs(u8) {},                             // port of tsdetect.sniff_bytes: 188 or 192, 4 packets, junk allowed
  check(file, head, rules) {},                // -> {block: text|null, confirm: {text, actions}|null}
  // rules: {place, target, expect: 'ts'|'video'|'spreadsheet', maxBytes, hintBytes, contentCheck: bool, maxCount}
  rate(samples, now) {}, eta(seconds) {},     // smoothed bytes/s; '49 s' | '12 min' | '1.4 h'
  view(item, now) {},                         // -> {state, label, progress, aria:{now, text}, buttons:[{act,label,icon}],
                                              //     msg, next:[{label, act}]}
  announce(prev, item) {},                    // -> text for #upload-live on a state transition, else null
  parseTargets(header) {},                    // 'uploads=…,pq-references=…' -> {uploads: n, …}
  savedKey(file), metaKey(file),              // 'si.tus.<name>.<size>.<mtime>', 'si.tusmeta.…'
};
/* UploadKit:end */

/* UploadButton:start */
function UploadButton(button, input, opts) -> {open(), add(files), setEnabled(on, reason), place}
// opts: {
//   place: 'TS Analyzer',          // chip and messages
//   target: 'uploads' | 'pq-references' | 'pq-outputs' | 'pq-inbox' | null,  // null = custom (import)
//   expect: 'ts' | 'video' | 'spreadsheet',
//   multiple: true, accept: '',
//   drop: Element | null, dropText: '…', overlay: true,
//   meta: (file) => ({title: mediaStem(file.name)}),
//   next: (result, item) => [{label, run}],
//   onFiles: (files) => void,       // custom path (import): no tus, no queue
//   alternative: () => UploadButton // TS Analyzer -> PQ masters, for "Upload to Picture quality instead"
// }
/* UploadButton:end */
```

Wiring to the existing code (kept, not rewritten):
* `tusUpload`, `pumpUploads`, `runUpload`, `tusHead`, `tusPause`, `tusRequest`, `tusB64`, `tusSaved` keep their logic.
  Changes: the item carries `place`, `next`, `details`, `restart`; `runUpload` also writes the `si.tusmeta.*` record
  and removes it with the URL; 415 joins the "gone" codes; `tusAvailable()` also stores `parseTargets(X-SI-Targets)`
  and the `X-SI-Content-Check` flag on `Uploads`.
* `renderUploadQueue()` becomes `UploadQueue.sync()`: create missing rows, patch existing rows from `UploadKit.view`,
  remove dropped rows; `updateUploadItem` patches text and `aria-valuenow/valuetext` only.
* `uploadAction` gains `toggle`, `retry` (`dropUpload(item); item.restart()`), `details`, `resume-pick`, `discard`,
  `confirm-yes`, `confirm-alt`, `confirm-no`; `cancel` asks inline above `CANCEL_CONFIRM_BYTES`.
* `uploadCapture` / `pqUpload` become the `opts.next` and `opts.meta` of their buttons; `uploadCaptureLegacy` posts as
  today but renders through a queue item (state uploading → finished/failed; buttons: Cancel).
* Instances: `UploadButton($('#ts-upload-btn'), $('#upload-file'), {place:'TS Analyzer', target:'uploads', expect:'ts',
  drop: $('#analyze'), alternative: () => PQ.uploadMasters})`; `PQ.uploadMasters` / `PQ.uploadEncodes` (`pq-references`,
  `pq-outputs`, drop `#pq-drop` with the role line), `PQ.uploadInbox` (menu item `open()`), `ImportUpload`
  (`expect:'spreadsheet'`, `multiple:false`, `onFiles` = open dialog + run preview).
* `largeFileHint(lead)` replaces `pqShowCopyHint` (old name kept as a one-line wrapper for the menu handler).

## 7. Accessibility and mobile

* The hidden input is never in the tab order (`hidden`, `tabindex="-1"`, `aria-hidden="true"`); the button is the
  only focus target and carries `aria-controls` and `aria-describedby` (help line with formats and the limit).
  Enter and Space on the button open the file window (native button behaviour).
* Status: `#upload-live` (`role="status"`, polite) receives only `UploadKit.announce` texts (state changes, never
  percent ticks). The panel itself has no `aria-live`. `#toast` gets `role="status"`.
* Progress bars expose `aria-valuenow` and a spoken `aria-valuetext`.
* Confirm lines are inside the row; their first button receives focus when the line appears and Escape chooses the
  safe answer (Skip / Keep uploading). The drop role line works the same way.
* Drop zones are not the only way: every zone contains the buttons; zones have no `tabindex` of their own.
* Large-file panel: `role="region"`, labelled, focus moves to its heading when opened, close button returns focus to
  the control that opened it.
* Contrast: only existing tokens, already checked for light and dark in `docs/ui-theme.md`.
* 375 px: the PQ header wraps to two rows (buttons full width), the panel becomes a bottom sheet with 16 px gutters,
  file names ellipsise with the full name in `title` and in the progress bar label, no horizontal scroll (checked in
  the browser pane at 375 × 812 during WP3).

## 8. Tests plan

New folder `tests/cycle32/ui/` (pattern of `tests/cycle30/ui/test_group_capture_ui.py`: blocks extracted from `app.js`
and run with `node -e` against stubs; skipped when node is missing).

`test_upload_kit.py` (node):
* `sniffTs` equals `tsdetect.sniff_bytes` on generated heads: plain 188, BDAV 192, 37 bytes of junk + TS, 3 packets
  only, MP4 `ftyp`, MXF key, zeros, random bytes.
* `check` matrix: TS head to TS Analyzer → start; MP4 head → confirm with the PQ alternative; `.txt` → block; 72 GB →
  block with the limit text; 48 GB → confirm; old server (`contentCheck:false`) with `.tp` → block with the rename
  text; spreadsheet: `.csv` → block, 3 MB → block, `.xlsx` 18 KB → start.
* `view`: every state of 3.4 gives the documented label, buttons (`toggle` label Pause/Resume), aria values and next
  actions; progress text exactly "612.4 MB of 2.62 GB · 23 % · 41.2 MB/s · 49 s left" for fixed inputs; "—" speed in the
  first 3 s.
* `announce`: uploading→paused, →finished with analysis id, →failed; no text for progress-only updates.
* `parseTargets`, `eta` boundaries (59 s, 60 s, 3599 s, 3600 s), `savedKey` equals the old `tusKey`.

`test_upload_static.py` (no node needed):
* No `<label class="upload">` and no `.upload input` rule remain; every `input[type=file]` has `hidden`,
  `tabindex="-1"`, `aria-hidden="true"` and exactly one button with `aria-controls` pointing at it.
* `#upload-queue` has no `aria-live`; `#upload-live` exists with `role="status"`; `#toast` has `role="status"`.
* Media inputs have no `accept`; `#import-file` keeps the spreadsheet `accept`; texts of section 4 present.
* CSS: rules for `max-width: 480px`, `pointer: coarse` 44 px, `hover: none`, `prefers-reduced-motion`.
* `UploadKit.NON_MEDIA` equals `library.NON_MEDIA_EXTENSIONS`; `LEGACY_NAMES` equal `MEDIA_EXTENSIONS` and
  `VIDEO_EXTENSIONS`.
* `node --check app.js`.

`test_upload_a11y.py`: keyboard model on the view model and the handler table (toggle keeps the same element id,
Escape picks the safe answer, Dismiss focus target), live-region texts, progress `aria-valuetext`. The requested
`tests/test_accessibility.py` today holds alignment, caption and HDR tests (no accessibility checks despite its name);
see Q12 for where the new class goes.

`fake_backend.py` (manual and browser-pane run, like cycle 30): serves the static UI plus a fake tus server with
throttling, 507 at 60 %, 415 for non-TS heads, `X-SI-Targets`, expiry; `--old-server` drops `X-SI-Content-Check`.
Browser checklist at 1280 px and 375 px: keyboard-only upload, pause/resume keeps focus, reload → Interrupted row →
resume, drop on TS Analyzer, drop MP4 → PQ offer, PQ drop role line, import without the Preview button.

Backend (WP2): `tests/cycle32/test_upload_content.py` against the monolith tus (`.txt` → 400 text; MP4 bytes named
`.ts` → 415 after the first PATCH, part removed, row failed; TS bytes named `.bin` → stored and analysed; PQ `.mxf`
unchanged; PQ `.bin` TS → accepted; PQ `.bin` non-TS → 415; files shorter than 2 KB use the extension fallback;
OPTIONS has `X-SI-Content-Check`). `services/media-catalog/tests/test_tus.py`: same cases plus a parity test with the
monolith texts. Existing suites must stay green: `tests/test_uploads.py`, `tests/cycle27`, `tests/cycle30/ui`,
`services/media-catalog/tests`.

Cluster test (tester): web-ui 1.9.0 and media-catalog 1.5.0 rolled out; upload a 300 MB TS through the Gateway with
the browser pane, pause/resume, reload and resume, MP4 to TS Analyzer refused with 415 text, PQ master upload and
"Compare against this master"; rollback of web-ui to 1.8.0 keeps uploads working (saved URL keys unchanged).

## 9. Work packages (one coder)

| WP | Files | Content |
|---|---|---|
| WP1 UI | `src/streamscope/static/index.html`, `app.js`, `styles.css` | Sections 3, 4, 6, 7: `UploadKit`, `UploadButton`, panel, drop zones, hint panel, import flow, PQ header, toast role |
| WP2 server content check | `src/streamscope/uploads.py` (helper `check_upload_head`, creation and PATCH), `services/media-catalog/src/media_catalog/tus.py`, `services/media-catalog/api/openapi.yaml`, `services/media-catalog/CHANGELOG.md`, `services/media-catalog/VERSION` | Section 5 |
| WP3 tests | `tests/cycle32/ui/*.py`, `tests/cycle32/ui/fake_backend.py`, `tests/cycle32/test_upload_content.py`, `services/media-catalog/tests/test_tus.py` | Section 8 |
| WP4 release (main session, shared files) | `pyproject.toml` 0.22.0 + changelog, `services/web-ui/VERSION` 1.9.0 + `CHANGELOG.md` + `prepare-context.sh` BASELINE default, media-catalog `prepare-context.sh` BASELINE, `deploy/web-ui`, `deploy/media-catalog` chart versions, `deploy/README.md`, `docs/migration-plan.md` | Versions, BASELINE, rollout |

Dependencies: none on waiting cycles (cycle 31 touched the Docker packaging, not the static UI or tus). WP1 does not need
WP2 (it falls back to name checks when `X-SI-Content-Check` is absent). The cycle touches only `src/streamscope/static`,
`src/streamscope/uploads.py`, `services/media-catalog/`, `tests/cycle32/` and this doc; `services/web-ui/nginx.conf`
is unchanged.

## 10. Versions, BASELINE, rollout

* Monolith **0.21.1 → 0.22.0** (minor: new UI behaviour, additive tus header and 415).
* web-ui **1.8.0 → 1.9.0**: no code of its own; it installs `src/streamscope/static` from the BASELINE commit, so its
  `prepare-context.sh` default BASELINE (today `d9634f7`) moves to the cycle 32 merge commit. nginx config unchanged.
* media-catalog **1.4.0 → 1.5.0** (WP2): service change in `tus.py` and BASELINE bump (it imports `safe_name` and the
  new `check_upload_head` from `streamscope.uploads`). No schema change (failed rows use existing status and error).
* Order: media-catalog → web-ui. Any order is safe: new UI + old catalog uses blocking name checks; old UI + new
  catalog only sees an earlier, clearer 415 for wrong content. Rollbacks are independent; localStorage keys are
  compatible both ways (`si.tus.*` unchanged, `si.tusmeta.*` ignored by 1.8.0).
* Other services: no rebuild (media-ingest, pq-service, ts-analysis unaffected).

## 11. Trade-offs

| Decision | Chosen | Alternative | Why |
|---|---|---|---|
| Start on selection | auto-start, details later | keep the details dialog first | The user's mental model; the dialog was the second hidden step. Cost: one extra `PUT /api/library/meta` when details are added |
| No `accept` for media | content check | keep the extension filter | Cycle 27 rule; greyed-out files cannot be picked at all. Cost: a wrong file is caught by a 2 KB sniff instead of the OS dialog |
| Helper inside `app.js` | delimited blocks | new `upload.js` | No nginx or web-ui change, same test pattern as PlayGate; cost: `app.js` grows ~450 lines |
| Server sniff at 2 KB | WP2 | client only | Client checks can be bypassed and old UIs exist; fails a 50 GB mistake after 64 MiB, not at the end |
| Interrupted list | localStorage + HEAD | server list of open uploads | No new API; cost: per browser only, which matches tus (the file must be re-picked anyway) |
| One toggle button | Pause↔Resume in place | two buttons | Keeps keyboard focus; matches the user's screenshot expectation of a single Pause control |

## 12. Open questions (with recommended defaults)

| # | Question | Default |
|---|---|---|
| Q1 | Drop the details dialog before upload (title/reference/description, PQ role and tags)? | Yes: start at once, "Add details" on the row, values written after the end |
| Q2 | Hint size for the large-file advice | 20 GiB constant; no setting this cycle |
| Q3 | Multiple files in TS Analyzer (one analysis each) | Yes |
| Q4 | Remove `accept` from media inputs | Yes; keep it for the spreadsheet import |
| Q5 | Ship WP2 (server content check, media-catalog 1.5.0) in this cycle | Yes; WP1 works without it |
| Q6 | Finished rows | Stay until Dismiss / Clear finished; panel can be minimised |
| Q7 | Cancel confirmation threshold | 1 GiB already uploaded |
| Q8 | Announce percent milestones to screen readers | No, state changes only |
| Q9 | PQ drop asks the role every time | Yes, one line; no remembered choice |
| Q10 | Interrupted uploads remembered | Up to 20, until the server's `Upload-Expires` (24 h) |
| Q11 | The installer form in the screenshot (other app) | Out of scope here; section 3 and 6 are framework free and can be handed to that app's owner |
| Q12 | Where the accessibility tests go | `tests/cycle32/ui/test_upload_a11y.py` (cycle-local, worktree rule); optionally a small `UploadAccessibility` class in `tests/test_accessibility.py` added by the main session when merging |
| Q13 | Show upload-server endpoints to every user in the hint | Yes: URLs are not secret, accounts and passwords are never shown |
| Q14 | Icons | Inline SVG symbols (`currentColor`), not Unicode ⏸/▶, which render as emoji on iOS |
| Q15 | Legacy `POST /api/upload` path | Keep as a fallback through the same panel (Cancel only); remove in a later major |
