# Cycle 32 browser pass (lab cluster, web-ui 1.9.0, media-catalog 1.5.0)

Driver: headless Brave over CDP (`tests/cycle30/cluster/cdp.mjs` helper; the mcp browser pane tools were not available in this session).
App: http://streaminsight.example.org. Real mouse clicks open the chooser (`Page.fileChooserOpened`), files handed over with
`DOM.setFileInputFiles` on the chooser's input. Viewports 1280x900 and 375x812. Scripts and screenshots are in the session scratchpad
(`.../scratchpad/drv/*.mjs`, `.../scratchpad/c32shots/`).

| # | Check | 1280 | 375 | Evidence |
|---|---|---|---|---|
| 1 | One primary "Upload capture" button, no bare Choose File, no disabled Upload; click opens chooser, upload starts on selection | pass | pass | chooser mode=selectMultiple; inputs display:none, tabindex -1 |
| 2a | si-c32-ui.ts end to end | pass | pass | progress, "162.5 KiB in 1 s", "Open analysis #1000009" (1280), #1000011 (375); analysis status complete |
| 2b | same bytes as si-c32-ui.bin | pass | pass | #1000010 (1280), #1000012 (375), status complete; analyzeUrl fix validated |
| 3 | random 100 KB si-c32-fake.ts | pass with deviation | same | client sniff shows "Needs your choice" with "Upload to Picture quality instead" / "Skip", not a failure with Retry/Remove; server probe: tus PATCH of random bytes returns 415 with clear text |
| 4 | 200 MB throttled (4 MiB/s): pause, resume, cancel | pass | pass* | pause stops progress, resume continues from server offset, cancel gives HEAD 410, key cleared, no file in library; *375 resume took more than 4 s to show new bytes once (passed with 9 s) |
| 5 | PQ: Upload masters/encodes, More ways menu (2 items), drop zone, role line | pass | pass | both buttons open chooser; menu in viewport; synthetic drop shows "Add 1 file as:", Escape cancels; no PQ job created |
| 6 | Import inputs | pass | pass | button opens chooser (selectSingle), dialog only after selection, preview "1 additions", Apply disabled, dialog closed, nothing applied |
| 7 | Keyboard | pass | pass | 5 Tab presses reach Upload; Enter and Space open chooser; Pause toggled by Enter keeps focus through progress updates; focus ring 2px solid |
| 8 | Horizontal overflow at 375 | FAIL (TS Analyzer) | | scrollWidth 629 vs 375, see D1 |

## Defects

D1 (medium, 375 px TS Analyzer): page is 629 px wide. `.toolbar-actions` and the capture `<select>` size to the longest option (617 px), so the
"Upload capture" button (stretched to 617 px) and the fixed upload panel (Pause/Cancel buttons) extend past the right edge of the screen.
Verified fix by injecting CSS (scrollWidth becomes 375, button full width):
`@media (max-width:600px){.analysis-toolbar,.toolbar-actions{min-width:0;max-width:100%}.file-select{width:100%}}`
Note: `tests/cycle32/ui/check_browser.mjs` and cycle 30 `overflow375.mjs` did not see it; compare `document.documentElement.scrollWidth` with the
width, not with `innerWidth` (it grows in mobile emulation).

D2 (low, wording): a non-TS file in TS Analyzer offers "Upload to Picture quality instead", which would add random bytes to the library; the
Picture quality path has no content check. Consider naming the consequence ("Add it to the Picture quality library") or checking video type.

D3 (low): "masters" and "encodes" are not explained next to the buttons; add "Master = original, encode = the version to score" to the help line.

D4 (low): resume after pause under throttling can take several seconds before the byte counter moves; show "Resuming..." in the label.
