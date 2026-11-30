# Cycle 36: component bitrates in the TS analysis graphs, Min/Avg/Max in the PID tab

Status: design only. Nothing changed in `src/`, `services/`, `deploy/`, the cluster or the lab unit.

User request (verbatim): "build under TS analyzer graph with component bitrates. PID tab should have min and max bitrate as
well and average."

Baseline read for this design: `main` at e3ec18c (monolith 0.23.0, ts-analysis 1.4.2, web-ui 1.10.0). The lab unit
(`/api/health`) reports 0.23.0 native, which matches `./src`. No web research was needed: every decision rests on the local
code and the running app.

## 1. What exists today

| Place | What it shows | Source |
|---|---|---|
| Capture analysis report, tab **Graphs** (`REPORT_TABS` `graphs`, `app.js` `graphs(r)` ~l.4268 and `REPORT_AFTER.graphs` ~l.4381) | PCR accuracy, PCR interval, per-PID decoder buffer fullness and buffer delay. No bitrate graph at all. | `result.graphs` from `TsAnalyzer.graphs()` (`analyzer.py` ~l.1015), x = stream time from the PCR clock (`build_clock`), each series decimated to <= 1200 buckets by `_decimate` (min/max per bucket) |
| Capture analysis report, tab **PIDs** (`pids(r)` ~l.4011) | One `Bitrate` column per PID | `result.pids[]` from `TsAnalyzer.pid_table()`: `bitrate_bps = packets * 1504 / duration_s`, duration = first to last PCR of the main PCR PID |
| Live input detail, "Bitrate per PID" (~l.909) | Now/Min/Avg/Max over the last 15 min of 1 s samples | `/api/streams/<id>/pidstats` (`monitor.py` `pid_stats`), min/max over 1 s samples, a PID absent in a sample counts 0 |
| Live bitrate graph (`loadGraph`/`drawCharts`) | TS total + one line per PID, "Other PIDs" (pid < 0) | `/api/streams/<id>/bitrates` |

Observed on the lab (analysis 51, read-only GET): 51 s capture, 373 MB, 10 PIDs, `analyzer_version` 6, result JSON
305 KB of which `graphs` is 275 KB (the buffer series). The PID tab has no export; the whole result is exported only by
the report's "Download JSON" button and the Raw JSON tab. No report table in the app is sortable.

"TS analyzer graph" therefore means the **Graphs tab of the capture analysis report** (the TS analyzer's result screen). The
live input already has a per-PID bitrate graph; the analysis report is the only place without one.

## 2. Decisions

### D1. Screen and chart

A new first section of the Graphs tab, above "PCR accuracy": **"Bitrate by component"**.

* One chart card (existing `Chart.card`/`Chart.draw`, same x axis = PCR stream time, same zoom/hover/legend behaviour as the
  other graphs on the tab), with a segmented control above it: **By kind** (default) | **By PID** | **By program** (the
  third button only when the PAT lists 2 or more programs).
* **By kind** (default): stacked areas that add up to the TS total. Components, in stacking order from the bottom:
  Video, Audio, Data / subtitles (PMT kind `data`, teletext, DVB subtitles), SCTE-35, PSI/SI (PAT, CAT, NIT, SDT/BAT, EIT,
  TDT, PMTs), PCR-only PIDs (a program's PCR_PID that carries no elementary stream), Null (stuffing, 0x1FFF), Unreferenced
  (PIDs no PSI references). Empty components are not drawn. A thin TS total line is drawn on top. Rationale: the question
  users ask of a capture is "where do the bits go" (how much is video, how much stuffing); a stack answers that at a glance
  and stays readable for any number of PIDs because there are at most 8 components.
* **By PID**: one line per PID (no stacking) for the top 16 PIDs by packet count, plus one "Other PIDs" line for the rest
  (same name and grey colour as the live graph). When a plotted bucket spans more than one 1 s window, each line gets the
  min to max band of its windows (the existing `lo`/`hi` band rendering). The 8 largest are shown, the others start
  unchecked in the legend. A **Log scale** checkbox (By PID only) makes a 50 Mb/s video and a 30 b/s SCTE-35 PID readable
  on one chart.
* **By program** (MPTS only): stacked per program (all PIDs listed in that program's PMT, plus its PMT PID and a PCR-only
  PID), plus "Shared" (PAT/SI/null/unreferenced). Same rendering as By kind.
* Hover tooltip: time, each visible component's own value (not the cumulative stack height) and the total of the visible
  components.
* Under the chart, a compact table for the selected view: Component | PIDs | Min | Avg | Max | Share of TS. Min/Max are over
  1 s windows, Avg as defined in D2. The table is for the whole capture, not the zoomed range (stated in the caption).
* Caption: "1 s windows on the PCR clock of PID N; a component absent in a window counts 0. The first packets before the
  first PCR and after the last are not in any window."

Chart helper changes (generic, small): `spec.stacked` (cumulative fill between the previous and the current visible series,
recomputed at render so unchecking a legend entry restacks), tooltip value from the series' own `y`, and `spec.log`
(log10 transform of y with labels in the original unit; values <= 0 drawn at the axis floor). No new library.

Older results (no `graphs.bitrate`): the section shows one line, "This analysis predates component bitrates. Press
Re-analyze to build them." (the header's existing Re-analyze button). The rest of the Graphs tab is unchanged.

### D2. Data: what is computed and how

**Time base.** The main PCR PID (`self.pcr_pid`, the same clock as `ts_bitrate_bps`, `duration_s` and every other graph). A
TS file has no wall clock (188-byte files carry no arrival time; pcap arrival time is not kept for analysis), and the PCR is
the multiplexer's own time line, so it is the right reference for "the mux allotted X b/s to this component".

**Windows (bins).** 1 s windows delimited by main-PCR packets, built during the packet pass at no per-packet cost:

* In `TsAnalyzer._pcr` (offline only, `keep_history=True`), on a main PCR, when the PCR elapsed since the current window's
  opening PCR is >= 27 000 000 ticks (1 s), close the window: record a mark `(packet index, pcr, snapshot of the cumulative
  per-PID packet counts)`. The window is then 1.00 to 1.04 s long (PCR spacing <= 40 ms); its exact length is the PCR
  difference, so rates are exact, not assumed 1 s.
* `pid_packets[pid]` is already incremented before `_pcr` runs for that packet, so a window holds the packets
  `(previous mark index, this mark index]`: the PCR packet closes its window.
* A main-PCR step that `_pcr_segments` treats as a segment break (step 0, or > 1 s, i.e. splice/loop/discontinuity) closes
  the current window as **partial** and opens a new one at that PCR. Windows never span a break.
* Storage: one `array('Q')` of cumulative counts per PID, indexed by mark (a PID first seen later is back-filled with 0),
  plus the mark's packet index and PCR. 10 h at 20 PIDs is about 36 000 marks x 20 x 8 B = 6 MB; a 1 h capture about 0.6 MB.
  Per-window counts are differences of consecutive snapshots. The only added work is one snapshot per second of stream time.

**Per-PID / per-group statistics.**

* `min` and `max`: over **complete** windows (closed by the 1 s rule) of the per-window rate `packets * 1504 / window
  seconds`; a PID with no packet in a window counts 0 there (the same rule as the live pidstats table, so the two screens
  agree). Partial windows (segment ends, the tail of the capture) are excluded from min/max. No complete window (capture
  < 1 s of PCR, or no PCR): min/max are `null`.
* `avg` (the PID tab's Avg): **the existing `bitrate_bps` unchanged** = all packets of the PID x 1504 / `duration_s`
  (= total bits / duration). Keeping it means no stored or exported value changes meaning. Group averages are the sum of the
  member PIDs' `bitrate_bps` (exact, same duration). Known edge: for a perfectly constant PID in a capture of a few seconds,
  Avg can exceed Max by a packet's worth because packets before the first PCR count in Avg but in no window; no clamping.
* Group series (kind, program, Other) are computed from summed per-window counts, so their min/max are exact for the group,
  not a sum of member mins.

**Plotting series.** The per-window rates are reduced to at most **600 buckets** (the chart is about 1100 px wide; 600 keeps
the worst case small): bucket = `step` consecutive windows, `step = ceil(windows / 600)`. Each bucket has `mean` (bits /
seconds of its windows), and, only when `step > 1`, `min` and `max` of its windows. Values are integers in b/s.

**Where.** In the monolith analyzer (`src/streamscope/analyzer.py`): marks in `_pcr`, the series and statistics in a new
`TsAnalyzer.bitrate_series()` called from `graphs()`, and the per-PID min/max added in `pid_table()`. ts-analysis gets it by
moving its BASELINE (it runs the baseline `streamscope.worker` `analyze` task in a child process and adds nothing to the
result), so the lab monolith and the cluster produce byte-identical structures. Doing it inside the single packet pass is the
only cheap option: a post-pass over the file would cost a second full read.

**Result JSON additions** (additive only; `analyzer_version` 6 -> 7):

```json
"ts_bitrate_min_bps": 51870000, "ts_bitrate_max_bps": 52930000,
"pids": [ { "...existing keys unchanged...", "bitrate_bps": 52698719,
            "bitrate_min_bps": 50112000, "bitrate_max_bps": 55380000 } ],
"graphs": { "...existing keys unchanged...",
  "bitrate": {
    "window_s": 1.0, "windows": 50, "partial_windows": 1, "covered_s": 50.62, "pcr_pid": 100,
    "step": 1, "x": [0.0, 1.01, "..."],
    "ts":       {"mean": [], "min_bps": 0, "avg_bps": 0, "max_bps": 0},
    "kinds":    [{"key": "video", "label": "Video", "pids": [100], "mean": [], "min_bps": 0, "avg_bps": 0, "max_bps": 0}],
    "programs": [{"key": "p1", "program_number": 1, "label": "Program 1", "pids": [], "mean": [], "...": "stats"}],
    "pids":     [{"pid": 100, "name": "HEVC video", "kind": "video", "mean": [], "min_bps": 0, "avg_bps": 0, "max_bps": 0}],
    "other":    {"pids": [8191], "mean": [], "...": "stats"}
  }
}
```

`min`/`max` arrays appear next to `mean` only when `step > 1`. `programs` is `[]` for an SPTS; `other` is `null` when there
are 16 PIDs or fewer. `graphs.bitrate` is absent when `graphs` is empty (no continuous PCR), exactly like the other graphs.

**Size.** Worst case (>= 600 windows, 1 TS + 8 kinds + 16 PIDs + Other + a few programs, 3 arrays each when decimated): about
28 x 600 x 3 values x ~9 B = 450 KB raw, about 120 KB gzipped (the API gzips JSON). A typical 1 min capture: 60 windows,
1 array each, about 15 KB. The 51 s lab capture already carries 275 KB of buffer graphs, so this does not change the order of
magnitude; `analyses.result` is `text` with no size limit.

**Cost.** One dict snapshot (about 20 integers) per second of stream time plus an O(windows x PIDs) pass at the end; the
per-packet loop is untouched. Expected well under 1 % of analysis time. Gate for the tester: analysis time of a >= 300 MB
capture within +3 % of 0.23.0 on the same host, peak RSS within +5 %.

**Backward compatibility.**

* Stored results (`analyzer_version` <= 6, in the lab DB, in ts-analysis and behind legacy-core) are not migrated or
  back-filled. The UI degrades: Graphs shows the re-analyze line (D1), the PID tab shows "—" in Min/Max with a title
  "Re-analyze to compute 1 s minimum and maximum" and one hint line above the table. Avg always has a value (it is the old
  `bitrate_bps`).
* No existing key changes name, type or value. A 1.10.0 web-ui (or any older client) shows a version 7 result exactly as
  before, so ts-analysis and web-ui can be rolled out or back in either order.
* No API path changes; OpenAPI only documents the new result keys.

### D3. PID tab

* Columns: PID | Hex | Content | Kind | Program | Packets | % | **Min** | **Avg** | **Max** | CC errors | Scrambled | PCR. The
  three replace the single "Bitrate" column under a grouped header "Bitrate (1 s windows)" (two header rows); Avg is bold, as in
  the live table.
* A first row **TS total** (Min/Avg/Max = `ts_bitrate_min_bps` / `ts_bitrate_bps` / `ts_bitrate_max_bps`, Packets = all,
  % = 100), matching the live "Bitrate per PID" table.
* Units: `fmtRate` (b/s, kb/s, Mb/s, auto per cell), as everywhere else. `null` shows "—".
* An advertised PID with no packets keeps its pill; its Min/Avg/Max are 0 / 0 / 0 when the capture has windows.
* Sorting: none (no table in the app is sortable; PID order stays). Not added in this cycle.
* Export: the tab has none. The new fields ride along in "Download JSON" and the Raw JSON tab automatically. No CSV/XML
  export added (not requested; revisit only if the user asks).

### D4. Components, versions, deployment

| Component | Change | Version |
|---|---|---|
| Monolith `src/streamscope/analyzer.py` | marks in `_pcr`, `bitrate_series()`, `graphs()["bitrate"]`, `pid_table()` min/max, `ts_bitrate_min/max_bps`, `analyzer_version` 7 | `pyproject.toml` 0.23.0 -> **0.24.0** (new result data) |
| Monolith `src/streamscope/static/app.js` (+ `styles.css` for the segmented control and stacked legend, theme tokens only) | Graphs section (D1), Chart `stacked`/`log`, PID tab columns and TS row (D3), old-result fallbacks | same 0.24.0 |
| `services/ts-analysis` | BASELINE `75a61ce` -> the cycle 36 monolith commit; identity pins re-reviewed (`analyzer.py`, `pesbuild.py`, `psi.py` are unchanged from 75a61ce to e3ec18c, but `app.py` and `worker.py` changed since, so the `do_GET`/`do_POST` digests will move and must be read, not just re-pinned); OpenAPI note on the new keys; CHANGELOG | 1.4.2 -> **1.5.0** (minor: additive result contract, analyzer_version 7), chart minor bump |
| `services/web-ui` | BASELINE `6b1f827` -> the cycle 36 commit; CHANGELOG | 1.10.0 -> **1.11.0**, chart minor bump |
| legacy-core, media-*, pq-service, report-service, gateway, others | none (nothing else reads `pids`/`graphs`/`analyzer_version`; checked with grep over `services/*/src`) | unchanged |
| Monolith Docker image (cycle 31) / release bundle | rebuilt by the release step from 0.24.0 | release step |

Files the cycle touches: `src/streamscope/analyzer.py`, `src/streamscope/static/app.js`, `src/streamscope/static/styles.css`,
`pyproject.toml`, `services/ts-analysis/{prepare-context.sh,VERSION,pyproject.toml,CHANGELOG.md,api/openapi.yaml,tests/test_identity.py}`,
`services/web-ui/{prepare-context.sh,VERSION,CHANGELOG.md}`, `deploy/ts-analysis/Chart.yaml`, `deploy/web-ui/Chart.yaml`,
`tests/cycle36/*`, `docs/cycle36-*.md`. One existing assertion outside the cycle's folder must change:
`tests/cycle25b/test_pes_table.py:96` asserts `analyzer_version == 6` (main session edits it at merge, or the assertion becomes
`>= 6`).

**Tests** (`tests/cycle36/`):

* `test_bitrate_windows.py` (synthetic TS built like `tests/test_features.py`): constant-rate PID gives min ~ avg ~ max
  (within one packet per window); a PID with a burst in seconds 3 to 4 gives the expected max and min 0; PCR discontinuity:
  no window spans it, the partial windows are counted in `partial_windows` and excluded from min/max; capture < 1 s:
  min/max `null`, no crash; no PCR: no `graphs.bitrate`, PID min/max `null`; window boundary attribution (the PCR packet
  closes its window); MPTS with 2 programs: `programs` present and each program's sum equals its PIDs; 20 PIDs: 16 + `other`,
  `other` equals the sum of the rest; group min/max are of the summed series (not summed mins); decimation (feed marks for
  3600 windows directly): `step` 6, 600 buckets, `min`/`max` arrays present, bucket mean = bits/seconds; JSON size bound
  for that case < 500 KB; existing keys (`bitrate_bps`, `ts_bitrate_bps`, `graphs.pcr_*`, `buffers`) identical to 0.23.0 on
  the same fixture; `analyzer_version` 7.
* `test_bitrate_ui.py` (static checks + node for pure helpers, style of `tests/cycle35/test_overlay_ui.py`): view buttons and
  the By program condition; stacking order; Chart `stacked` restacks when a series is hidden and the tooltip shows own values;
  log transform; PID tab header and TS row; "—" and hint for version 6 results; theme tokens only, contrast via
  `tests/ui-theme/contrast`.
* ts-analysis `tests/test_handlers_match_legacy.py` parity case already compares the child-process result with the monolith
  `analyze_file`; extend it to assert `graphs.bitrate` and the new `pids` keys are present and equal.
* Cluster tester: re-analyze one real capture through the gateway; the Graphs tab renders the stacked chart, the PID tab shows
  Min/Avg/Max; an old (version 6) analysis still opens with the fallbacks; the performance gate of D2 on one >= 300 MB capture.

**Deployment order.**

1. Monolith commit (0.24.0) on main = the new BASELINE.
2. ts-analysis 1.5.0 (Kaniko, ECR, helm upgrade; rolling). Producer first: the old UI ignores the new keys.
3. web-ui 1.11.0. Consumer second; it also handles version 6 results, so it is safe even if step 2 is rolled back.
4. Cluster test (one cycle at a time, per CLAUDE.md).
5. Lab monolith 0.24.0: **gated**. CLAUDE.md makes the lab server read-only; upgrading the systemd unit needs the user's
   explicit go-ahead (see open questions). Until then the lab keeps 0.23.0 and its results stay version 6.

Rollback: web-ui back to 1.10.0 shows version 7 results as before (extra keys ignored). ts-analysis back to 1.4.2 produces
version 6 results again; 1.11.0 shows them with the fallbacks.

## 3. Trade-offs

| Decision | Chosen | Rejected and why |
|---|---|---|
| Time base | Main PCR (same as all other graphs, exact window length) | Packet-index windows (assume CBR; wrong for VBR/no-null streams); per-program PCR (axes would differ per program, MPTS rare) |
| Window | 1 s, closed on a PCR, exact length | 100 ms (10x data, PCR jitter dominates); "nominal 1 s" (rates off by up to 4 % at 40 ms PCR spacing) |
| Avg definition | existing `bitrate_bps` (total bits / duration) | mean of window rates (excludes edge packets, changes a stored value's meaning) |
| Min/Max scope | complete 1 s windows of the whole capture, absent = 0 | per zoomed range (would need full-res data in the browser); excluding zero windows (hides a PID that goes silent, disagrees with live pidstats) |
| Default view | stacked by kind | per-PID lines (unreadable beyond ~10 PIDs; does not show composition) |
| Many PIDs | top 16 + Other per PID, exact group series server side | all PIDs (an MPTS with 200 PIDs = MBs of JSON) |
| Computation place | inside the analyzer's packet pass, shipped to ts-analysis by BASELINE | separate post-pass (second full file read); computed in ts-analysis only (lab and cluster would diverge) |
| Old results | degrade + on-demand Re-analyze | bulk re-analysis (CPU on the shared node, files may be gone; not asked) |
| Chart | extend the in-house `Chart` (stacked, log) | add a chart library (new dependency in two images for one view) |

## 4. Open questions for the user

1. Lab monolith: may 0.24.0 be installed on the lab unit after the cluster test passes? (Read-only by CLAUDE.md until you say so.)
2. Only if the reading in section 1 is wrong: "TS analyzer graph" is taken to be the capture analysis report's Graphs tab, not
   the live input's bitrate graph (which already shows per-PID lines).
