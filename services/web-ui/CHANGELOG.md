# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- Alarms page redesigned: one filter bar (channel, search, severity, type, PID) that applies to the graph and the list; one alarm list that changes only on click, not on pointing.

## 2.8.2

- Transport streams in the upload folder (FTP, SFTP, SMB; including `inbox/other`) are listed in TS Analyzer.

## 2.8.1

- The cause of an alarm counts only that alarm's own time; panel head, long chart messages and the menu fit the screen; FTP ports set by Kubernetes are read-only.

## 2.8.0

- Overview shows the input type (SRT, RIST, RTP, UDP) and has Active / Attention / Inactive views.
- Alarm timeline: a click freezes the panel, the panel stays on screen and scrolls, one alarm can be chosen, SRT/RIST link track and cause of CC errors.
- Reports: the channel choice is always visible, a Report button on each channel; no report when no channel is chosen.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- Incidents page with "I am on it", notes, mute and evidence; linked channels ("Main bad, backup good"); advertisement marker check settings; incident message switches.
- Warns when saved alarm limits are not yet in effect.

## 2.6.0
- Grouped menu (Watch, Investigate, Set up) with a Channels entry; old links still work.
- Webhooks, alarm-limit profiles and "Learn normal" forms; picture quality results also described in words.

## 2.5.0
- Simple view is the default (Expert is one click and remembered); wall and phone views; 24-hour history bar per channel.
- Admin > Channels manages the links of the read-only page.

## 2.4.0
- Expected picture and sound per channel: save, see differences, accept in one click.
- Black, frozen and silent checks (trial) switched on per channel; the processor cost is shown.

## 2.3.0
- Add channel asks for name, address and network interface, with Test and Advanced; first-steps checklist; recommended notification rule.
- Mute, planned work, "Save evidence" and contacts on the Channels page.

## 2.2.0
- Channel status cards, alarm episodes, help, "channel" wording; serves `static/ui/` under `/ui/` (upgrade without `--reuse-values`).
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.1.0
- One Timeline on Overview and Alarms replaces the alarm, bitrate and network graphs: shared time window, crosshair and pinned time with a readout of every value, zoom/pan by mouse, touch and keyboard, table view. The SRT/RIST charts use the same drawing code. New file `timeline.js` (in `route.exactPaths`; upgrade without `--reuse-values`).

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.11.1
- Input filter lists (Alarms and others): a long input name no longer squeezes its checkbox out of view; the name is shortened with an ellipsis (full name in the tooltip). Ships the monolith 0.24.2 static UI.

## 1.11.0 (cycle 36)
- Analysis Graphs tab: "Bitrate by component" (by kind stacked, by PID with log scale, by program for MPTS) with a Min/Avg/Max summary table; PID tab: Min/Avg/Max bitrate columns and a TS total row. Older analyses show "—" and a re-analyze hint. Ships the monolith 0.24.0 static UI.

## 1.10.0 (cycle 35)
- Picture quality results: a warning banner "A fixed overlay was found in the output at x, y, w x h" when the encode has a fixed area that differs from the reference on every picture (burned-in timecode, logo), with "Re-run without this area" (new comparison set, the first result is kept), "Show on frame" (outline on the frame viewer) and, on results that exclude an area, "Excluded: x,y,w x h" chips with a remove button that scores again with the area included. The comparison list marks "overlay" / "area excluded". Failed comparisons re-run with their own excluded areas. Ships the monolith 0.23.0 static UI; needs pq-service 1.5.0 for the new API field.

## 1.9.3
- Upload screens are back to the 1.8 pattern (revert of the cycle 32 UI redesign, user request): choose the file, then a details dialog (name, description, tags, role) opens, and the upload starts when you click Upload. Group capture, the overview preview rotation (1.9.2) and the server-side content check are kept. Ships the monolith 0.22.3 static UI.

## 1.9.2
- Overview previews: every eligible input card now gets its live frame (the refresh used to serve only the first four inputs in the list). Ships the monolith 0.22.2 static UI.

## 1.9.1
- Upload follow-up (cycle 32): TS Analyzer no longer scrolls sideways at 375 px, clearer "Not an MPEG-TS file" choice (Add to Picture quality only for video names), master/encode help line, "Resuming..." after Resume. Ships the monolith 0.22.1 static UI.

## 1.9.0
- Cycle 32. One clear "Upload ..." button per place that opens the file window and starts the upload on selection (TS Analyzer, Picture quality, Import inputs), drop zones, an accessible upload panel (one Pause/Resume button, Retry, Cancel, speed and time left, Open analysis link), interrupted uploads listed after a reload, large-file hints for FTP/SFTP/SMB, no extension filter on media uploads (the server checks the content). Also: group capture trigger toast and 375 px file list fixes (cycle 30). Ships the monolith 0.22.0 static UI.

## 1.8.0 (cycle 30)
- Cycle 30. Capture dialog: add companion streams (for example source and encoder output) recorded together with one Start and one Stop, group strip with member rows, TS Analyzer grouping, Open both in Video Inspector, delete group. Hidden until the probe gateway reports group support. Ships the monolith 0.21.0 static UI.

## 1.7.0 (cycle 28)
- Cycle 28. PQ job cards show a time-left range estimated from the scoring speed (no estimate before Scoring, attempt number, history hint); replaces the linear estimate that was about 6x too short on 4k extended jobs. Ships the monolith 0.20.0 static UI.

## 1.6.0 (cycle 27)
- Cycle 27. The TS Analyzer lists MPEG-TS files by content from every TS-capable root including PQ references and outputs; Inspector and Alignment list all video; the PQ TS button follows the library (any file extension); PQ report lookup matches by exact path. Ships the monolith 0.19.0 static UI.

## 1.5.0
- Static UI of monolith 0.18.0: PQ service/PID selectors for MPTS files (cycle 26) and the PES timing tab of the TS Analyzer report (cycle 25). Chart 0.2.5.

## 1.4.2
- Static UI of monolith 0.17.3: the status poll is paused by Video Inspector playback only while the Inspector is shown (a video left playing froze every other view, so an input card kept showing ARMED after Disarm); a second refresh 1 s after Disarm. Chart 0.2.4.

## 1.4.1
- Static UI of monolith 0.17.2. Video Inspector: while a file's frame index is built (first opening, about 10 s per 100 MiB) the stage shows "Indexing frames (A 12 s)…" centred (it sat at the bottom edge of a tall empty stage and looked like nothing happened); Auto-align and PSNR/SSIM say the side is still indexing instead of "load A and B".
- Capture: an input card recording a triggered capture shows "■ Stop & disarm" (the Disarm button was hidden while recording, so a re-arming trigger could not be stopped). Chart 0.2.3.

## 1.4.0
- Static UI of monolith 0.17.0: Admin > Maintenance "Media cache" card, Health cache row "Manage" link (cycle 24). Chart 0.2.2.

## 1.3.0
- Release 1.2 (2026-11-22). Static UI of monolith 0.16.2 (baseline 7a24218, 13 files): live-stream reports UI (`reports.js`, `reports-guide.html`, exact nginx routes), cycles 18-23 pages.
- Chart 0.2.1.

## 1.1.0
- UI theme and icon (monolith 0.14.1, see `docs/ui-theme.md`): the static UI follows the OS light/dark setting
  (`prefers-color-scheme`) and has a System / Light / Dark switch in the header (stored in `localStorage` key `si-theme`).
  New static files: `theme-init.js` (applies the theme before first paint), `favicon.svg`, `favicon.ico`,
  `apple-touch-icon.png`, `icon-192.png`, `icon-512.png`, `site.webmanifest`.
- nginx: `types{}` gains svg/ico/png/webmanifest; `theme-init.js` revalidates (`no-cache`), icons and the manifest are cached one day.
- Chart `0.2.0`: the HTTPRoute lists the seven new exact paths. The image is built from the baseline commit that contains
  the new static files (`BASELINE` for `prepare-context.sh`; there is no default pin any more).

## 1.0.0
- First extraction (migration cycle 1): the monolith's `src/streamscope/static/*` (baseline `1eab3b9`,
  v0.14.0) served byte-identically by an unprivileged nginx (port 8080). `app.js` is unchanged.
- `Cache-Control: no-cache` on `index.html`, `app.js` and `styles.css` (not fingerprinted); one hour for
  `notifications-guide.html`; gzip for text assets; `/healthz`; no directory listing; GET/HEAD only.
