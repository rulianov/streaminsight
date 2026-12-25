# Timeline: one time axis for alarms, bitrate and network graphs

Status: design only, no code changed. Baseline: `main` at f8ab4d2 (2.0.0). Measured read-only on a one-node Kubernetes
install running 2.0.0 with 13 inputs, 8 of them running.

Request: rework "Alarm timeline" and "Bitrate — TS and PIDs", make them responsive, and let the user point at any time and
see the values of all graphs at that time.

## 1. Recommendation in short

* Replace the separate canvases with one component, the **Timeline**: stacked tracks (alarms, bitrate, network and clock,
  SCTE-35 markers) over **one time axis, one crosshair and one readout**.
* The two graphs are on **different pages** today (bitrate on Overview, alarms on Alarms). The same component is mounted on
  both, and both pages share the time window, the pinned time and the focused input.
* Hover shows every value at that time in a fixed readout. Click pins the time and loads exact 1-second values, alarm
  messages and nearby SCTE-35 events.
* Alarms are drawn as **bars from start to end**, one row per alarm type (or per input), not as stacked counts.
* Own canvas code in one new file, `timeline.js`. No library.
* Small additive API changes, plus four server fixes. Without the fixes a new UI would still wait 8 to 50 s on long ranges.

## 2. What exists today

| | Alarm timeline | Bitrate — TS and PIDs | Network & clock |
|---|---|---|---|
| Page | Alarms (`#alarm-chart`) | Overview (`#bitrate-chart`) | Overview (`#net-chart`) |
| Code (`app.js`) | `loadAlarms`, `drawAlarmChart`, own pointer handlers | `loadGraph`, `drawCharts`, `drawLines`, `bindHistoryPlot` | same as bitrate |
| API | `/api/alarms/facets`, then `summary` + `timeline` + `list` | `/api/streams/{id}/bitrates` | `/api/streams/{id}/series` |
| Kubernetes owner | alarm-service | metrics-service, through probe-gateway | metrics-service, through probe-gateway |
| Docker owner | `app.py` + SQLite | `app.py`, `monitor.py` + SQLite | same |
| Resolution | about 120 buckets (1 s to 1 day), aligned to `since` | 1 s for the last hour (in memory), else 60 s or coarser | up to about 900 buckets |
| Hover | browser `title` tooltip of the bucket | browser `title` tooltip with the **time only, no values** | same |

Retention (defaults):

| Data | Docker (SQLite) | Kubernetes (PostgreSQL) |
|---|---|---|
| TS total and network metrics, 1 s | 30 days | 8 days (`MS_RAW_RETENTION_HOURS=192`), then 1-minute roll-ups to 30 days |
| Bitrate per PID | 1 s for the last hour in memory; 1-minute **averages** for 30 days | same |
| Alarm events | 30 days | 30 days |

Alarm events carry no end. A continuing condition is stored at most every 10 s per code and PID (`ALARM_REPEAT_S`), so the
end must be derived (section 6.2).

### Other time graphs

| Graph | Decision |
|---|---|
| Network & clock (Overview) | Belongs: becomes a track |
| SCTE-35 events | Belongs: marker track, shown only when the window has events |
| RTT / packets in the SRT/RIST dialog | Same component inside the dialog, in the last step |
| Health CPU / memory, analysis report graphs, picture quality | Stay. Health is about the host; the other two use media time, not wall-clock time |

## 3. Why it feels unresponsive

Transfer size and total time, client on the same network:

| Request | 15 min | 24 h | 7 days | 30 days |
|---|---|---|---|---|
| `/bitrates` (8 lines) | 119 KB, 0.5 s | 121 KB, 1.4–1.7 s | 142 KB, **9.5–10.4 s** | 152 KB, **12–13 s** |
| `/bitrates` (21 lines) | 273 KB, 0.9 s | 244 KB, 1.4 s | 284 KB, 9.7 s | not measured |
| `/series` | 413 KB, 0.6–0.7 s | 426 KB, 0.8–1.4 s | 422 KB, **6.3–7.6 s** | 419 KB, **8–11 s** |
| `/alarms/timeline` | 2 KB, 0.2 s | 30 KB, 0.5 s | 3 KB gzip, 0.8 s | 7 KB gzip, 1.1 s |
| `/alarms/summary` | 1 KB, 0.2 s | 2 KB, 0.7 s | 17 KB, **2.4–8.1 s** | 12 KB gzip, **48–50 s** |

Causes, largest first:

1. **The alarm graph waits for the slowest table.** `loadAlarms` awaits `facets`, then `Promise.all` of summary, timeline and
   list. A 30-day graph whose data is ready in 1.1 s is drawn after about 50 s.
2. **Slow summary query.** `alarm_summary` in alarm-service runs one sub-query per row with `b.pid IS NOT DISTINCT FROM a.pid`.
   That form probably cannot use the `pid` part of the `alarms_last_msg` index. The run returned 337 rows over 872,000 alarms.
   Confirm with `EXPLAIN` before fixing.
3. **Long ranges read raw 1-second rows.** metrics-service uses the 1-minute table only below the 8-day raw limit, so a 7-day
   window aggregates about 600,000 rows, twice. The same shape of query on SQLite took 0.7 s (`series`) and 0.2 s (`bitrates`)
   in a local synthetic test of one input, so this is mainly a Kubernetes problem.
4. **Gzip is lost.** metrics-service can compress, but `FORWARDED_REQUEST_HEADERS` in probe-gateway's `proxy.py` drops
   `Accept-Encoding`. The 15-minute `/series` answer is 413 KB instead of 53 KB.
5. **Everything is fetched again every 5 s.** `refresh()` calls `loadGraph` even for a fixed custom window: about 530 KB per
   5 s per open Overview page. `/series` returns 18 metrics; the graph draws one (15 KB, 4 KB gzip).
6. **Pointer moves redraw everything.** Dragging on the alarm chart re-aggregates all rows, rebuilds the legend HTML and
   repaints on every event. The bitrate chart copies the whole canvas with `getImageData`/`putImageData`.
7. **The "1 hour" preset has 60 points.** The request arrives a few milliseconds after the browser computed `since`, so
   `since >= now - 3600` is false and the answer falls to 60 s buckets.
8. **Misleading drawing.** Per-PID lines use a 5-sample moving average, which hides spikes. Alarm buckets start at `since`, so
   bars change shape on each live refresh. Colours follow the PID's position, so a new PID repaints the others.

## 4. Layout

Wide (1100 px and up). The readout is also the legend, so each name, colour, on/off switch and value appears once.

```text
+--------------------------------------------------------------------------------------------------------+
| Timeline   Input [ Input A v ]    [5m][15m][1h][6h][24h][7d][30d] [Custom...]   [-][+]  [<][>]  (o) Live |
| 14:00:00 -> 14:15:00 EST · 15 min · 1 s steps                               [Back]  Tracks v   Table    |
+----------------------------------------------------------------------------+---------------------------+
| ALARMS                              |                                      |  14:07:23 EST   PINNED x  |
| P1 Continuity    ===      ==========|====                                  |  4 min 12 s ago           |
| P2 PCR interval        ====         |                                      |  [< alarm]  [alarm >]     |
| P3 Unreferenced  ===================|================================       +---------------------------+
|-------------------------------------|--------------------------------------|  ALARMS AT THIS TIME (2)  |
| BITRATE   Mb/s            [0-based | Fit | Log]                            |  P1 Continuity  PID 256   |
| 20 |------------.   .---------------o--------------------------------------|     since 14:06:51        |
| 15 |             \_/  band = min-max|                                      |  P3 Unreferenced PID 300  |
| 10 |--------------------------------o--------------------------------------+---------------------------+
|  0 |________________________________|______________________________________|  BITRATE        1 s       |
|-------------------------------------|--------------------------------------|  [x] TS total   19.98 Mb/s|
| NETWORK & CLOCK  [ MDI delay factor v ]                                    |  [x] - 256 Video 17.20    |
| 50 |- - - - - - - - - limit - - - - | - - - - - - - - - - - - - - - - - - -|  [x] - 257 Audio  0.25    |
|  0 |___.___.__/\__._________________o__.____.___._________________________|  [ ] - 300 Data   0.02    |
|-------------------------------------|--------------------------------------+---------------------------+
| SCTE-35          v         v        |                                      |  NETWORK & CLOCK          |
|                                  [14:07:23]                                |  Delay factor   3.1 ms    |
| 14:00        14:03        14:06     |  14:09        14:12       14:15 EST  +---------------------------+
| [ whole-range overview strip: TS total and alarm marks, with the window as a draggable frame ]          |
+--------------------------------------------------------------------------------------------------------+
```

Narrow (below 1100 px, and phones): the readout goes under the tracks. The time and TS total stay in a one-line bar that
sticks to the top of the Timeline while the user scrubs. Below 560 px, presets become a select, lane labels move above
their bars and the overview strip is hidden.

| Page | Alarms track | Other tracks |
|---|---|---|
| Overview (replaces both graphs) | Rows = alarm types of the chosen input | Bitrate, network and SCTE-35 of that input |
| Alarms (replaces the alarm timeline; filters stay above) | One input: rows = types. Several or all: rows = inputs, each expandable to its types | The **focused input**: click a row label to change it. Its name is in each track title |

* The Alarms page's own time controls are replaced by the Timeline toolbar, which also drives the tables below it.
* Heights: alarms 22 px per row, up to 12 rows, then "Show all n". Bitrate 220 px, network 130 px, SCTE-35 24 px, strip 36 px.
  A track can be collapsed; the choice is kept in `localStorage`.
* The page must not jump while loading: the old drawing stays, slightly faded, until the new data arrives.

## 5. Interaction

### 5.1 Pointing at a time

| Action | Result |
|---|---|
| Move the pointer over any track | Crosshair across all tracks, time flag on the axis, readout follows |
| Click or tap | **Pins** the time. The crosshair becomes solid and the readout stays when the pointer leaves |
| Click elsewhere | Moves the pin |
| `Esc` or the x | Removes the pin |
| `<` / `>` alarm buttons | Pin the start of the previous or next alarm among the visible rows |
| Time field in the readout | Type a time to pin it; the window moves there if needed |

Rules for the values:

* One lookup function serves drawing, hover, pin and table, so they cannot disagree.
* The value is the bucket that **contains** the time. If there is none, the readout says "no data"; it never borrows a
  neighbour across a gap.
* Each group states its resolution: "1 s", or "average of 14:07–14:08, min 18.9, max 20.1".
* A pin loads exact values with `/series` for 30 s either side, which returns 1 s rows wherever raw data is kept (measured
  28 KB, 0.4 s). Older data shows the 1-minute value and says so. **Per-PID values older than one hour are always 1-minute
  averages**; that detail was never stored.
* A pin also loads alarm messages (`/api/alarms/list`, 15 s either side) and SCTE-35 events (30 s either side).
* Alarm state is worded as "reported around this time", because the end is accurate only to about 10 s.

### 5.2 Moving through time

| Action | Mouse / trackpad | Touch | Keyboard (Timeline focused) |
|---|---|---|---|
| Zoom to a range | Drag across a track (as today) | Two-finger pinch | - |
| Zoom at the pointer | `Ctrl`/`Cmd` + wheel, trackpad pinch | Pinch | `+` / `-` (around the pin, else the centre) |
| Pan | `Shift` + drag, drag the time axis, horizontal wheel | Two-finger drag, or drag the axis | `PageUp` / `PageDown` |
| Move the crosshair | Move | One-finger horizontal drag | `Left` / `Right` one step, with `Shift` ten; `Home` / `End` |
| Pin | Click | Tap | `Enter` |
| Next / previous alarm | Buttons | Buttons | `N` / `P` |
| Back to the previous window | Double-click, or Back | Back | `Backspace` |
| Live | Live switch | Live switch | `L` |

* The plain vertical wheel always scrolls the page. The first time a user scrolls over a graph, a short hint shows the zoom key.
* `touch-action: pan-y` keeps vertical page scrolling on phones.
* A drag under 6 px is a click. A double-click restores the pin that existed before its first click.
* Limits: 10 s to 30 days, no future. Every gesture has a visible button, so none has to be discovered.

### 5.3 Live

* Presets start in Live: the window ends at "now" and moves every 5 s.
* Pan, zoom to the past, a custom range or a **pin** pauses it. The switch then shows "Paused · 2 min behind"; one click
  resumes. Hover does not pause.
* Fixed windows are not polled.

## 6. Data and API

All changes are optional parameters or a new path. Without the new parameters the answers stay **byte-identical**, so older
UIs, scripts and the parity tests keep working.

### 6.1 Metrics

`GET /api/streams/{id}/bitrates?since&until&step=<s>&format=columns`

```json
{"v": 2, "since": 0, "until": 900,
 "ts":   {"t0": 0, "step": 1, "avg": [], "min": null, "max": null},
 "pids": {"t0": 0, "step": 1, "source": "live",
          "series": [{"pid": 256, "name": "H.264 video", "avg": [], "min": null, "max": null}]}}
```

* Index `i` is the bucket starting at `t0 + i * step`; `null` is a gap. `min`/`max` are present when a bucket holds more than
  one stored sample.
* `ts` and `pids` may have different steps, because the stored data differs.
* `source` is `live` (from the 1 s memory) or `minute` (1-minute averages).
* If the live memory covers only part of the window, the PID part uses `minute` for all of it. This also removes the 1-hour
  preset problem (cause 7), together with 60 s of slack on the comparison.

`GET /api/streams/{id}/series?...&step=<s>&fields=df_ms&format=columns` returns
`{"v": 2, "t0", "step", "fields": {"df_ms": {"avg", "min", "max"}}}`. It has the same names as the existing
`/v1/metrics/sources/{id}/series`, which Docker does not have.

**Steps.** 1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200 s. The UI picks the smallest step that gives at most
one bucket per CSS pixel and at most 1,000. The server rounds up to a listed step, enforces at most 2,000 buckets and returns
the step it used. Buckets are aligned to the epoch, so live refreshes never reshape old data.

**Downsampling.** Aggregation is on the server as avg + min + max. The minimum is therefore exact at every zoom level, and a
1 s dropout is visible on a 30-day graph. When buckets are narrower than a pixel, the client merges them by min of min, max
of max. LTTB and similar "representative point" methods were rejected because they can drop a short outage.
Per PID, beyond the live hour, min/max can only be over 1-minute averages; the readout labels it so.

**Live refresh.** Every 5 s, request only the buckets from the last known one onward and merge.

Server work:

1. metrics-service: when `step >= 60`, read `samples_1m` up to the roll-up watermark and raw rows only after it. The listed
   steps are whole minutes, so avg, min and max stay exact. Apply only to `format=columns`, so old answers do not change.
2. probe-gateway: forward `Accept-Encoding` for the history paths and relay `Content-Encoding` (it already relays response headers).
3. probe-worker: optional `step` in the `bitrate_history` command, so it condenses before replying. An hour of 1 s samples with
   21 lines is about 1.1 MB at the measured 303 bytes per sample, above the default NATS message limit of 1 MiB. An older probe
   ignores `step`; metrics-service then condenses, and falls back to `minute` when the reply fails.
4. The column builder is one pure function in `src/streamscope/history.py`, used by Docker and metrics-service. The verbatim-copied
   `bitrate_history` stays untouched; the new code is a separate method.

### 6.2 Alarms

`GET /api/alarms/spans?<same filters as timeline>&since&until&step=<s>`

```json
{"v": 1, "since": 0, "until": 900, "gap_s": 25, "bucket_s": 1,
 "rows": [{"stream_id": "a", "code": "CC", "pid": 256, "priority": 1,
           "start": 12.4, "end": 232.4, "count": 23, "active_s": 220}]}
```

* Events with the same input, code and PID, at most **25 s** apart, form one span: two 10 s repeats plus tolerance. `end` is the
  last event + 10 s.
* Checked on real data: the newest 2,000 alarms became **13 spans**, and the 10th to 90th percentile spacing was 10.0 s.
* On long windows, spans closer than 2 steps are merged. `count` and `active_s` are kept, so the bar opacity shows how much of
  the time was in alarm. Above 5,000 rows the merge distance doubles until the answer fits; nothing is cut off.
* The first step is one SQL window query (`lag`), valid in SQLite and PostgreSQL. The merge is shared Python.
* Docker: `app.py` and `store.py`. Kubernetes: alarm-service. Its route already covers `/api/alarms/*`, so no route change.

Fix `alarm_summary`: find the last message with separate branches for `pid = x` and `pid IS NULL`, so both can use the index.
Same answer. If `EXPLAIN` shows another cause, fix that one; the target in section 9 is the requirement.

### 6.3 Loading in the browser

* Each track loads and draws on its own. The Alarms tables load separately and never delay the Timeline.
* On zoom, stretch the data already in memory at once, then request the finer step after 150 ms without movement.
* A new window cancels older requests (`AbortController`). The last 20 answers are kept for Back.
* A failed track shows its error and Retry in its own area; the others keep working.

### 6.4 Mixed versions

Services are upgraded one at a time, so the UI must accept older servers:

| Server does not know | UI does |
|---|---|
| `format=columns` (answer has no `v`) | Converts the old answer in one adapter function |
| `/api/alarms/spans` (404) | Uses `/api/alarms/timeline`; bars are whole buckets, "approximate" is shown |

Remove the adapters after two product releases. New fields may be added to `v` 1 and 2; renaming or removing needs a new `v`.

## 7. Visual style

* Use the existing look: `--panel`, `--line`, `--muted`, Manrope for text, the mono font with tabular figures for times and
  values. Thin horizontal grid lines only. Brand yellow for the selected preset and the pin flag.
* TS total: 2 px line in the text colour, with a min–max band. PIDs: 1.5 px lines.
* Crosshair: 1 px dashed on hover, solid when pinned, with a dot on each visible line.
* One unit per track, never two y-axes. Round tick values (1, 2, 5 steps). Time ticks on round times, in the time zone and
  clock format chosen in Admin, with the date at midnight. A tick is dropped rather than overlapped.
* No animation except a 120 ms fade, and none with `prefers-reduced-motion`.

**Series colours** (add as `--tl-s1..7` in the light block and both dark blocks):

| Slot | 1 | 2 | 3 | 4 | 5 | 6 | 7 |
|---|---|---|---|---|---|---|---|
| Light | `#257de0` | `#f47230` | `#00b894` | `#f2a600` | `#ee7fac` | `#008a17` | `#6a4ce2` |
| Dark | `#338ced` | `#e76624` | `#00a888` | `#d28e05` | `#e24d8b` | `#0aac23` | `#9887ef` |

Checked with a palette validator on `#ffffff` and `#1a1d21`. Neighbouring slots pass for colour-blind vision: worst difference
11.8 light and 10.1 dark, target 8. Light slots 2 to 5 are below 3:1 contrast, so colour is never the only key: the readout names
each line, and hovering a row highlights its line and dims the rest. Red is left out because it means P1.

**Alarm colours**: priority only, with the existing P1/P2/P3 red, amber and blue. The `P1` text is always in the row label.

**Many PIDs**

* On first load, show TS total and the 7 largest PIDs by average. The rest are in the readout, unticked, under "n more PIDs",
  with a search field above 20.
* A colour belongs to a PID for as long as the page is open and does not change with sorting or hiding. Beyond 7 visible, extra
  lines are grey until highlighted. Colours are never repeated.
* `Log` makes video and a small data PID readable together. `Fit` shows small changes in a constant-rate stream and marks the
  axis "not from 0".

**Gaps**

* A line breaks when a bucket is missing. The gap gets light diagonal hatching across the bitrate and network tracks, labelled
  "no data" when wide enough.
* A measured 0 b/s is a line at zero, not a gap. A PID absent from a sample that has a TS total counts as 0.
* Outside retention or before the first sample: hatching with "no recorded data before ...".
* Alarm rows show no hatching, because an empty row can mean "no alarms". No alarms at all: "No alarms in this window".

**Accessibility**

* The Timeline is one focusable element (`role="group"`, described by its hint). The readout is real HTML. Keyboard moves
  announce time, TS total and number of alarms through a polite live region, at most twice a second.
* **Table** shows the current window as a table, one row per bucket.
* `forced-colors`: system colours, and dash patterns to tell lines apart.

## 8. Rendering: own canvas code

| | Own `timeline.js` (chosen) | uPlot (best library candidate) |
|---|---|---|
| Size | about 1,100 lines, estimated 12 KB gzip | about 50 KB minified, plus our own code |
| Licence | the project's | MIT |
| Lines, bands, gaps, axes | to write; similar code exists in `drawLines` | included |
| Alarm bars, markers, strip, hatching | to write | still to write as plugins |
| One crosshair over all tracks | one overlay canvas | one chart per track, synchronised |
| Pan, wheel, touch | to write | not built in; the project points to plugin demos |

uPlot is fast, but it would save only the line and axis code; most of this design would still be ours. After server-side
downsampling a window has at most about 1,000 buckets per line, which plain canvas handles. Revisit if a graph must draw more
than 100,000 points. SVG was rejected: thousands of nodes per redraw. Source for the uPlot column:
<https://github.com/leeoniya/uPlot> (project README, single source; its benchmark is from 2023).

Structure:

* **Two stacked canvases** over all tracks: data below, crosshair and selection above. Pointer moves repaint only the upper one,
  at most once per animation frame. MDN recommends layering for this case:
  <https://developer.mozilla.org/en-US/docs/Web/API/Canvas_API/Tutorial/Optimizing_canvas>.
* Lookup is an array index, not a search. Readout cells are created once; only their text changes.
* Names from streams are inserted with `textContent`.
* Pure functions (steps, ticks, lookup, merge, span layout, reducer for gestures) sit at the top, without DOM access, so
  `node` can test them.
* The state is one object: `{since, until, live, pin, input, scale, hidden}`. Both mounts read it; only the visible one draws.

`timeline.js` is a new static file, so it must be added to `services/web-ui/nginx.conf` **and** `route.exactPaths` in
`deploy/web-ui/values.yaml`. An upgrade with `--reuse-values` keeps the old list and the file would not be served by web-ui. The UI
should show a clear message if it is missing. Docker needs nothing; the package includes all of `static/`.

## 9. Performance targets

Reference: 8 running inputs, 21 PID lines, 1400 px wide, mid-range laptop, same network.

| Target | Today | Goal |
|---|---|---|
| Crosshair and readout per pointer move | no values shown | <= 4 ms script, 60 fps |
| Full redraw | not measured | <= 12 ms |
| First response to zoom or pan | after the server | <= 50 ms from memory |
| Graphs drawn, 15 min | 0.7–1.1 s (slowest request) | <= 0.6 s |
| Graphs drawn, 24 h | 1.4–1.7 s | <= 0.8 s |
| Graphs drawn, 7 and 30 days | 10 s and 13 s; Alarms 8 s and 50 s | <= 1.5 s |
| Alarm summary table, 30 days | 48–50 s | <= 2 s |
| Transfer, first load (21 lines, bitrate + one metric) | about 690 KB | <= 40 KB |
| Transfer, live refresh | about 530 KB every 5 s (8 lines) | <= 5 KB every 5 s |

Transfer check with real data: the 21-line, 15-minute window in the column format is 26 KB gzip, plus 4 KB for one metric.

## 10. Tests

| Level | What |
|---|---|
| Shared (`tests/timeline/`) | Column builder and span merge: gaps, min/max kept at every step, 0 versus missing, a PID that appears midway, epoch alignment, the 1-hour boundary, 25 s rule, `active_s`, row limit |
| Compatibility | Without new parameters the bytes equal the current ones (existing parity and golden tests stay green) |
| Docker = Kubernetes | Same samples in SQLite and PostgreSQL give the same `columns` and `spans`; roll-up equals raw for steps >= 60, including the watermark edge |
| Services | probe-gateway passes gzip; probe reply stays below the message limit for 60 min and 60 PIDs; old probe and old alarm-service fallbacks |
| UI logic (`node`) | Steps, ticks across both daylight-saving changes, lookup, zoom around the pointer, limits, gestures, stable colours, live merge, adapters |
| UI static | Element ids, theme variables in all three blocks, `timeline.js` in nginx and route lists. Update tests that name the old functions: `tests/ui-theme`, `tests/cycle18`, `tests/cycle20/ui`, `tests/cycle23` |
| Browser | Pin on Overview, open Alarms: same time. Mouse, touch and keyboard for every row of 5.2. Light, dark, 360 px, 200 % zoom, forced colours. Values in the readout equal the API's |
| Performance | 1,000 buckets x 21 lines + 500 spans: frame times. API timing on a 30-day data set |

Failure cases: input disabled, deleted or restarted, no data, one service down, clock difference between browser and server
(use the server's `until` for "now").

## 11. Implementation order

Size: S = up to 150 changed lines, M = up to 500, L = more; tests included. Every step can be released alone.

| # | Step | Where | Size | Depends on |
|---|---|---|---|---|
| 1 | Quick fixes: load alarm tables separately from the graph; no polling of fixed windows; 1-hour preset; gzip through probe-gateway | `app.js`, `monitor.py` and its copy in metrics-service, probe-gateway | S | - |
| 2 | Alarm summary query (`EXPLAIN` first) | alarm-service | S | - |
| 3 | Column format, `step`, `fields`; roll-up reads; probe `step` | `history.py`, `app.py`, `monitor.py`, metrics-service, probe-worker | L | - |
| 4 | Alarm spans | `app.py`, `store.py`, alarm-service | M | - |
| 5 | `timeline.js` core: state, axis, two canvases, line and alarm tracks, crosshair, readout, themes; adapters; route and nginx | static files, web-ui | L | 3 and 4 for full quality; works with adapters |
| 6 | Overview mount; remove the two old canvases | `index.html`, `app.js`, `styles.css` | M | 5 |
| 7 | Alarms mount: input rows, focused input, shared window, filters; remove `drawAlarmChart` | same | M | 5, 6 |
| 8 | Pin details, alarm stepping, gestures, keyboard, touch, overview strip, SCTE-35 track, table view | `timeline.js` | L | 6 |
| 9 | SRT/RIST dialog on the same component; remove `drawLines` and `bindHistoryPlot` | `app.js` | S | 5 |
| 10 | User guide, changelogs, browser and performance checks | docs, tests | M | all |

Steps 1 to 4 can be done in parallel. Step 1 changes `bitrate_history` in the copied and digest-pinned code, so update the copy
and its test together; if that proves awkward, leave the 1-hour fix to step 3. Deploy servers before web-ui to avoid the
approximate mode, though either order works. No database migration is needed. Rollback: `helm rollback` per service, or the
previous Docker image.

## 12. Trade-offs

* Bars instead of counts show when and how long, but not how many events. The count is in the readout, the summary table and
  the bar opacity.
* Own chart code must be maintained here. In return the page keeps no dependencies, and three hand-written drawing paths
  become one. Health and report charts keep `Chart`.
* Alarm bar ends are accurate to about 10 s. Exact ends would need a stored "cleared" event, which is a separate change.
* Per-PID detail stays at one minute beyond the last hour. Storing 1 s per PID would multiply storage and is not proposed.

## 13. Decisions for the user

| # | Question | Options and effect | Default if nobody decides |
|---|---|---|---|
| 1 | The alarm graph now shows stacked bars with the **number** of alarms per time slot, coloured by type, priority or input. Replace it with bars showing **when each alarm was present**? | Replace: easier to read and to match with bitrate; "Colour by", "Layout" and "Y scale" disappear and counts move to the readout and tables. Keep both: a switch, and more code to maintain. | Replace |
| 2 | Should Overview and Alarms **share** the time window and the pinned time? | Share: a time pinned on one page is still pinned on the other. Separate: each page keeps its own range, as today. | Share |
