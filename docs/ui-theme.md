# UI theme (light / dark / system) and application icon

Monolith 0.14.1, web-ui 1.1.0 (chart 0.2.0). Branch `ui-theme-icon`. No API behaviour changed.

## What changed

* **Icon.** Dark rounded square (`#181818`, the header colour) with a five-bar yellow (`#ffdb1c`) waveform. Same artwork in
  `favicon.svg` (readable on light and dark tab bars: the square carries a thin `#3a3a3a` edge, the glyph is yellow on near-black),
  `favicon.ico` (16/32/48, PNG-compressed), `apple-touch-icon.png` (180, full-bleed, iOS rounds it itself), `icon-192.png`,
  `icon-512.png` and `site.webmanifest` (name StreamInsight, theme/background `#181818`). Both pages (`index.html`,
  `notifications-guide.html`) link them and carry `theme-color` metas for light and dark plus `color-scheme: light dark`.
* **Theme.** The UI follows the OS (`prefers-color-scheme`) and has a **Theme** select (System / Light / Dark) in the header, left
  of the Clock select. The choice is stored in `localStorage` key `si-theme` (`system` removes the key). `System` leaves
  `<html data-theme>` unset so the CSS media query decides; `Light`/`Dark` set `data-theme` and win over the OS. The header stays
  dark in both themes. The light look is unchanged (all original values are kept as the `:root` defaults; a test pins them).
* **No flash.** `/theme-init.js` is a small blocking script in `<head>` (external, not inline, so a future CSP with
  `script-src 'self'` keeps working; neither server sends a CSP today). It applies the stored choice before first paint, exposes
  `window.siTheme {get,set,effective}`, listens to `matchMedia` and to `storage` (other tabs) and fires a `si-themechange` event.
* **Charts.** Canvas code cannot use CSS variables, so `app.js` reads them through `cssVar()` (axis `--chart-axis`, grid
  `--chart-grid`, labels `--chart-text`, hidden lanes `--chart-hidden`). Series colours keep their light values in the code and are
  mapped to lighter equivalents by `tc(color)` (table `DARK_SERIES`) when the dark theme is active. Legend swatches carry
  `data-c` so they follow a switch. On `si-themechange` the visible charts are redrawn (`Chart.render` for every spec, `drawCharts`,
  `drawAlarmChart`, `drawPqChart`); chart logic itself is untouched. Thumbnails, capture previews and the inspector stage are images or
  always-dark surfaces and are not themed.
* **Narrow screens.** At 560 px and below the header wraps (brand on the first row, Theme and Clock on the second) instead of clipping.

## Files

| Area | Files |
|---|---|
| UI (monolith + web-ui, byte-identical) | `src/streamscope/static/{index.html,notifications-guide.html,styles.css,app.js,theme-init.js,favicon.svg,favicon.ico,apple-touch-icon.png,icon-192.png,icon-512.png,site.webmanifest}` |
| Monolith server | `src/streamscope/app.py` (`STATIC_TYPES`, `STATIC_CACHED`: explicit Content-Type and `Cache-Control: public, max-age=86400` for icons and the manifest; code and pages stay `no-store` as before), `pyproject.toml` 0.14.0 -> 0.14.1 (package data is `static/*`, new files are picked up) |
| web-ui image | `services/web-ui/{nginx.conf,Dockerfile,prepare-context.sh,VERSION,CHANGELOG.md}` |
| legacy-core image | `services/legacy-core/{Dockerfile,prepare-context.sh}` (baseline parameterised, nothing else) |
| Chart | `deploy/web-ui/{values.yaml,Chart.yaml}` |
| Tests and tools (not shipped) | `tests/ui-theme/{test_ui_theme.py,contrast.py,make_icons.py,icon.svg,shots/}` |

Version bump safety: the monolith version appears only in `pyproject.toml` (`__version__` is `0.1.0` and unused, no test hard-codes
0.14.0). The other services build from baseline `1eab3b9` and keep installing 0.14.0 from there; their comments and the
`deploy/legacy-core` chart still say 0.14.0 (see "Shared files").

## How to switch

**Admin > This browser** (`#admin/display`), **Theme** select: System (default) / Light / Dark. Keyboard: Tab to it, arrow keys or type
the first letter. Moved there from the header in cycle 18 (same element id `theme-select`, `theme-init.js` unchanged); the header keeps
only the live clock. The notifications guide has no control but follows the stored choice and the OS. Reset: choose System (removes
`si-theme`).

## Adding colours safely

1. Never write a literal colour for a surface, border or text in `styles.css`. Use a variable. Neutral choices: `--panel`,
   `--paper`, `--ink`, `--muted`, `--line`, `--input-bg`, `--input-border`, `--btn-bg`, `--row-line`, `--th-bg`, `--chip-bg`.
   Status tints: `--good-bg`, `--warn-bg`, `--bad-bg`, `--info-bg`, `--off-bg`; status text: `--green`, `--red`, `--amber`, `--blue`,
   `--warn-ink`; filled badges with white text: `--red-fill`, `--amber-fill`, `--blue-fill`; text on the yellow brand fill: `--on-brand`.
2. A new variable needs a value in the light `:root` block **and** in both dark blocks (`:root[data-theme='dark']` and the
   `@media (prefers-color-scheme: dark)` copy; keep them identical). `tests/ui-theme` fails if the dark palette lacks a name, if the two
   dark copies differ, if a `var(--x)` is undefined, or if a literal light background / dark text appears outside the allow-list
   (`ALLOW_SELECTORS` in the test, each with its reason).
3. Canvas colours: use `chartAxis()/chartGrid()/chartText()/chartHidden()`; wrap series colours in `tc()`; give legend swatches
   `${swatch(hex)}` (adds `data-c`). Check contrast with `python3 tests/ui-theme/contrast.py`.
4. Surfaces that are dark by design in both themes (video inspector, GOP maps, frame info, thumbnails, code blocks) keep literal colours.

## Regenerating the icons

`python3 tests/ui-theme/make_icons.py` (pure Python, no dependencies, ~15 s) rewrites the six icon files and the manifest in
`src/streamscope/static/` and `tests/ui-theme/icon.svg`. Edit `BARS`, `BG`, `YELLOW` in the script to change the artwork.
Commit the outputs, then rebuild the images (they are static files, nothing is generated at build time).

## Build instructions (main session)

(History; since release 2.0.0 images are built from the working tree and `BASELINE` no longer exists.) The images were built from a git commit, never from the working tree. Both `prepare-context.sh` scripts now take `BASELINE`
(any commit-ish, default `HEAD`), resolve it to a 7-character sha, put it in the build copy of the Dockerfile (`ARG BASELINE`,
label `streaminsight.baseline`) and in `BASELINE` inside the context. The old pin `1eab3b9` has none of this UI.

```bash
# after merging ui-theme-icon (or on the branch tip): BASELINE must contain the new static files
export BASELINE=<merge-or-branch-commit>
BASELINE=$BASELINE services/web-ui/prepare-context.sh              # -> build-context/web-ui (static.sha256 verified by the Dockerfile)
deploy/kaniko/build.sh web-ui build-context/web-ui 1.1.0-${BASELINE:0:7}
BASELINE=$BASELINE services/legacy-core/prepare-context.sh         # -> build-context/legacy-core (monolith 0.14.1)
deploy/kaniko/build.sh legacy-core build-context/legacy-core 0.14.1-${BASELINE:0:7}
helm upgrade --install web-ui deploy/web-ui -n streaminsight-staging --reuse-values --set image.tag=1.1.0-${BASELINE:0:7} --wait
# chart 0.2.0 adds the new exact paths: use the chart from this branch (values.yaml changed), not only a new tag.
# If the release was installed with --reuse-values, exactPaths keeps the OLD list: pass the new list explicitly or
# upgrade without --reuse-values (values.yaml is the source of truth).
helm upgrade legacy-core deploy/legacy-core ... --set image.tag=0.14.1-${BASELINE:0:7}
```

Other services still build from `1eab3b9` and are unaffected.

## Route list (Gateway HTTPRoute `web-ui`, exact paths)

`/`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html`, **`/theme-init.js`, `/favicon.svg`, `/favicon.ico`,
`/apple-touch-icon.png`, `/icon-192.png`, `/icon-512.png`, `/site.webmanifest`**. Anything not listed falls through to legacy-core
(still correct, wrong owner). The legacy-core image contains the same files, so a rollback of web-ui keeps the UI working. Browsers also
request `/favicon.ico` on their own, which is why it is routed.

Caching (both servers): `index.html`, `app.js`, `styles.css`, `theme-init.js` revalidate (`no-cache` on nginx, `no-store` on the monolith as
before); icons and the manifest one day; the guide one hour on nginx.

## Verification done

See the report in the session summary and `tests/ui-theme/`: offline unit tests (`python3 -m unittest discover -s tests/ui-theme -v`),
contrast table (`python3 tests/ui-theme/contrast.py`), `helm lint`/`helm template deploy/web-ui`, and browser screenshots in
`tests/ui-theme/shots/` taken against the real monolith server run locally (Python 3.9 venv, no streams, API partly empty).

## Known gaps

* Cluster behaviour (nginx headers, Gateway paths, `tests/cycle1/*`) is not verified here; `tests/cycle1/common.sh` still lists only
  the original five `UI_PATHS` and baseline `1eab3b9`, so `01-byte-identical` and `05-routing-scope` need the new paths and the new
  `BASELINE` before they are re-run.
* Not exercised visually with live data: alarm timeline with alarms, SRT/RIST dialogs, SCTE-35 rows, TS analysis report tabs, picture-quality results, video
  inspector overlays. Their colours go through the same variables and `tc()` mapping, but small contrast issues in rarely seen
  states are possible. Bitrate, health and empty-state charts were checked in both themes.
* Always-dark areas stay as they were (video inspector, GOP maps, thumbnails, `pre` blocks); in dark mode they merge with the page rather than
  standing out as dark islands.
* Series colours in `DARK_SERIES` are hand-picked; a colour that is not in the table is used unchanged in dark mode.
* The apple-touch icon and the manifest icons are not "maskable"; the manifest uses `display: browser` (no install prompt behaviour is intended).
* The OS accent colour of native controls (checkbox, date picker) comes from the browser (`color-scheme` is set so they turn dark).
