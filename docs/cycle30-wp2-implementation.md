# Cycle 30 WP2: shared web UI for multi-stream capture (implementation)

Design: `docs/cycle30-multi-capture.md` sections 4.4, 4.5, 6, 7 (all 16 defaults accepted). Code: `src/streamscope/static/{app.js,index.html,styles.css}` only. Tests: `tests/cycle30/ui/`.

## What was built

| Design item | Implementation |
|---|---|
| Capability detection (6.1) | `loadCaptureCaps()` calls `GET /api/capture/capabilities` each time the Capture dialog opens; any error (404 on an old server) or `groups !== true` leaves `#capture-streams` hidden, so the dialog is exactly the old one. `max_members` (clamped 2..8) drives the picker limit |
| Dialog 7.1 | `#capture-streams`: only a "+ Add companion stream" button until a companion exists; then the chips (main row with Label, companion rows with Label and Remove), summary line, "If one stream stops early" radios (not in buffer mode), "Watch for the trigger on" radios (trigger mode), the "start at the same instant" note. Button texts `Start N recordings`, `Arm trigger on N streams`, `Save N snapshots` |
| Picker | ARIA 1.2 combobox (`#cs-search`) + listbox (`#cs-list`): `aria-expanded/controls/activedescendant`, options with `aria-disabled` and an accessible name that carries address, bitrate, state, reason and notes. Up/Down skip disabled rows, Enter adds, Escape closes the picker (not the dialog), Backspace on an empty search removes the last chip. Blocking: not running, recording now, already added, group full. Informational: shorter rolling buffer, MPTS vs SPTS, no bitrate yet, armed trigger |
| Summary / estimate | sum of `metrics.bitrate_bps` x (duration + prepend span when "Prepend rolling buffer" is on); free space from `/api/health` (`disks[]` whose label contains "capture"), minus the 2 GiB reserve. Over budget: red text `About X needed, Y free: shorten the duration or remove a stream` and Start disabled. Manual/trigger: per hour figure, never blocks. "Before"/prepend limits follow the shortest member buffer (`t_pre.max`) |
| Request (6.1) | `captureGroupFields(mode, grp)`: `{}` without companions (single-capture bodies are byte-identical to before), else `label`, `companions[{stream_id,label?}]`, `group:{on_member_stop}` (record/manual), `group:{watch,on_member_stop}` (trigger), none of `group` for buffer |
| Group captures strip (7.2) | `<section id="group-captures">` above the input cards, built by `groupStripModel()` from `recording.group` / `trigger.group` / `last_recording.group` in `/api/status`. One **Stop all** (`POST /api/capture/stop {group_id}`) or **Disarm all** (`DELETE /api/capture/trigger {group_id}`), member sub-rows (label, input, rate, bytes, word state), failure words (`no data for N s`, `stopped: <reason> - the others ...`, `not armed (restarted)`). A polite live region announces only state changes |
| Cards | rec line gains ` · group NAME (Output, 2 of 2)`; Stop becomes `Stop group (N)`; armed: `Disarm group (N)`, `Stop & disarm group`; the details drawer shows `Stop group (N)` plus `Stop only this stream` (the old `{stream_id}` stop, which affects that member only) |
| After stop | toast `Group saved: 2 files (640 MB); analyses #a, #b started` with a button `Open both in Video Inspector` (`toastAction`) |
| TS Analyzer (4.4) | the select keeps a group together at the position of its first file with a disabled header option `Group · name · time · 2 files · size`; a bar under the toolbar (`#analyze-group`) for the selected member: **Open both in Video Inspector**, **Delete group...** (disabled while the group records, "Open both" disabled if the sibling was deleted) |
| Report header | `Part of group NAME (Output, 2 of 2) · sibling: <file> [open report] [open both in Video Inspector]`; deleted siblings are named "deleted" |
| Inspector / Alignment | picker options carry the label and `group NAME`; under each loaded member a hint `Sibling: <file> (Source) · Load as B`; **Open both** sets A = member 0, B = member 1, offsets 0 and clears the offset map, then tells the user to use Alignment |
| Delete (4.5) | one confirmation dialog (`#group-delete-dialog`): `Delete this file` / `Delete all N files` / `Cancel` for the Delete capture button on a member, `Delete all N files` for the bar. The UI loops `DELETE /api/capture` (or the row's `delete_api`) per file in order and reports `2 deleted, 1 refused: <server text>` |
| Accessibility / 375 px (7.3) | labels via `aria-label`, remove buttons named, summary and strip live regions, state in words. `@media (max-width: 600px)`: chips stack, option rows two lines, picker list `max-height: 40vh` with its own scroll, member sub-rows wrap, toast full width; no horizontal scroll at 375 px (checked in a browser) |

## Code layout (for the next reader)

- `fileGroup`, `groupSiblings`, `orderForGroups`, `fileOptions(files, grouped, headers)` live next to `fileOptionLabel` (inside the block `tests/cycle27/ui` extracts, so they use only globals that stub provides).
- `/* C30-MODEL:BEGIN */ ... /* C30-MODEL:END */` in app.js (before `#close-capture`): pure functions, no DOM. `tests/cycle30/ui` runs them with node. DOM glue (`renderCaptureGroup`, picker handlers, strip, dialogs) follows the block and stays thin.
- `escA()` escapes double quotes for attribute values (the app's `esc()` only fills text nodes).

## Tests

`tests/cycle30/ui/test_group_capture_ui.py` (48 tests, node): capabilities/404, picker rows and keyboard model, summary/estimate/over-budget, request shapes (single request unchanged), strip model/HTML including early stop and armed roles, file grouping/ordering, report line, Inspector hint, delete loop with a fake API, markup (hidden by default, ARIA), CSS (mobile rule, theme variables only) and wiring. `tests/cycle30/ui/fake_backend.py` is a stateful fake server (`--no-groups` simulates an old backend) used to drive the dialog, the strip, the delete flow and the 375 px layout in a real browser; run it by hand, it is not a unit test.

Run: `PYTHONPATH=src python -m unittest discover -s tests/cycle30/ui -t .`. Existing `tests/cycle26/ui`, `tests/cycle27/ui`, `tests/test_accessibility.py` still pass.
Pre-existing failures not caused by this change: `tests/cycle20/ui` `test_names_tags_phases` (looks for `pqEta`, removed in cycle 28) and `tests/ui-theme` `test_versions_consistent` (web-ui CHANGELOG heading format).

## Deviations and assumptions

1. **TS Analyzer "group header row"**: the file list is a `<select>`, which cannot hold buttons. The header is a disabled option and the buttons live in a bar under the toolbar for the selected file.
2. **Status fields not in the contract**: the strip reads `group.name` (group name; falls back to `Group of N`), `group.reference` (optional), `recording.no_data_s` (optional; otherwise a member shows a word only when its input is not `running`), and any `group.role` containing "follow" means follower. WP1 should send these in `recording.group` / `trigger.group` or the strip degrades to the shorter text.
3. **Free space** comes from `/api/health` `disks[]` (label containing "capture"); without it the over-budget check is skipped (the server still refuses).
4. **Codec mismatch hint** is not shown (no codec field in `/api/status`); MPTS vs SPTS uses `thumbnail.reason`.
5. A companion with an armed trigger is selectable (note only); the server decides.
6. For triggers `group` carries both `watch` and `on_member_stop`; for record/manual only `on_member_stop`; for buffer no `group`.
7. Group trigger arm toast counts `group.members` when present, else the number chosen.
8. Open both uses `Insp.open` twice and tells the user to press Alignment; it does not start Auto-align by itself.
