# Cycle 27 W2: monolith static UI (implementation notes)

Design: docs/cycle27-file-visibility.md section 4 (W2). Files: `src/streamscope/static/app.js`, `index.html`, `styles.css`.

* `loadFiles` reads `GET /api/library?kind=all`. `state.files` = all library rows. `#analyze-file` lists rows with
  `kinds.ts`, grouped by `<optgroup label=root_label>` (no group header when only one root); the Inspector `.src-file`
  selects list every row. A 404 ("not found") falls back to `/api/files` (old catalog): flat, ungrouped, as before.
* Delete (`#delete-capture`): enabled when the row has `delete_api` (or legacy `deletable`); calls `file.delete_api`
  (`/api/capture` or `/api/library/file`), default `/api/capture`. Same confirm text; the backend enforces in-use.
* PQ library rows, PQ job rows: TS button always rendered (`pqTsButton`); disabled with a title when `pqTsOk` is false:
  inbox rows "Available once the file is picked up from the inbox"; every other row "Transport analysis needs an MPEG-TS file
  (a transport stream with 188- or 192-byte packets, whatever the file extension)". Only the library's `kinds.ts` (server-side
  content sniffing) decides; there is no extension list in the UI, and the legacy `/api/pq/files` fallback sets `ts:false`.
  The result-detail "Transport analysis" button is likewise disabled with the reason.
* `pqTransport` matches an existing analysis by exact path only (no file-name fallback; the UI has no inbox moved-map).
* `index.html`: `#analyze-file` aria-label "File to analyze". `styles.css`: optgroup label weight (colours inherit theme).

Compatibility: against today's backend pq/ `.ts` rows have `kinds.ts=false`, so they stay out of the TS Analyzer select
and their PQ TS button is disabled; once W1 ships they appear and the button enables, no UI change needed.

Tests: `python3 -m unittest tests.cycle27.ui.test_visibility_ui` (static checks plus node-executed `loadFiles` with stubbed
globals: grouping, filtering, Inspector all-rows, 404 fallback). Not run in a real browser; `tests/ui-theme/shots` not
refreshed (they need a running app with data).
