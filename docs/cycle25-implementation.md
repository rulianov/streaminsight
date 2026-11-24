# Cycle 25 implementation note (PES timing table)

Implements `docs/cycle25-pts-dts-analysis.md` with the answers to its open questions: Q1 100 000 rows per PID, then problem rows only
(at most 20 000); Q2 the offline lead checks use the interpolated STC (`analyzer_version` 6); Q3 live inputs get only the three O(1)
checks and no table; Q4 the lab monolith is deployed by the main session; Q5 AC-4, MPEG-H and Opus show PTS and STC columns only.
The ATSC one-frame-per-PES checks (`PES_NO_PTS`, `MULTIPLE_AU_PER_PES`) stay P3.

## Files

| File | Change |
|---|---|
| `src/streamscope/timing.py` | 15 new `CHECKS` entries, `PES_ROW_CODES`, thresholds, `TimingDiagnostics.on_record` |
| `src/streamscope/analyzer.py` | `StcClock`/`build_clock`; PES header validation, coded-DTS tracking, `DTS_MISSING`, `PTS_PCR_TIMEBASE` in `_pes`; flags, header size and packet count in `pes_records`; PCRs per PID; `PCR_MISSING` in `finish()`; `au_log` and absolute ES offsets in the four video scanners; reorder depth parsing (H.264 VUI, HEVC SPS, MPEG-2 low_delay); `analyze_file` collects ES offsets and audio frame rows, calls `build_pes_table`, sets `analyzer_version` 6 |
| `src/streamscope/pesbuild.py` (new) | the post pass: lead checks on the interpolated STC for every PID, the row columns, display order, audio continuity, drift, frame rate and reorder checks, row cap, statistics, `av` block |
| `src/streamscope/pestable.py` (new) | `public_result`, `table`, blob encode/decode (zlib + base64 JSON columns) |
| `src/streamscope/bitstreams.py` | `audio_frames()` (AAC ADTS and LATM, MPEG audio, AC-3, E-AC-3), `ac3_frame_info()` (`Ac3Scanner._frame` uses it for the size), `PesAssembler` tap |
| `src/streamscope/app.py` | `_pes_table` route before the generic analysis route; `public_result` on the detail |
| `src/streamscope/static/app.js`, `styles.css` | the PES timing tab (one self-contained block after `REPORT_AFTER`, four small hooks in the PCR & timing tab and `renderReport`), CSS block |
| `services/ts-analysis` | `api.py` (`/pes-table` branch before the generic one, `public_result`), `api/openapi.yaml`, `CHANGELOG.md` (draft), identity pins, tests |
| `tests/cycle25b/` | synthetic TS builder `synth_pes.py` and `test_pes_table.py` (40 tests) |

## Differences from the design

- The builder is its own module (`pesbuild.py`). The tab is one block in `app.js` right after `REPORT_AFTER` (a separate static file would
  need an nginx location in `services/web-ui/nginx.conf` and an `exactPaths` entry in `deploy/web-ui/values.yaml`, which
  `tests/ui-theme` enforces; I kept both untouched). `app.js` gets that block plus four small edits (tab entry, "Row" button and
  "Table →" link in the PCR & timing tab, two click handlers); `index.html` is unchanged. The CSS block (`.pes-*`, `row-p1/p2/p3`) is
  inserted after the `.p3` rule of `styles.css`, not at the end of the file. `styles.css` was not in the stated scope; the alternative
  was inline styles. Cycle 26 edits the PQ sections of `app.js`: the hunks are far apart.
- `DTS_MISSING` is raised only for video, at the PES that has no DTS (the previous one when that is the implied one). Audio is PTS-only by
  design, so a decreasing audio PTS stays `DTS_NOT_MONOTONIC`.
- A PES whose header is rejected (`PES_HEADER_ERROR`) is not also reported as `PES_NO_PTS`.
- `_pes` still updates the `pes_timing` min/max DTS−PCR from the extrapolated PCR (so the "PES timing per PID" table is unchanged); only
  the threshold records move to the post pass in offline mode.
- The `stc` column is the 90 kHz base (floor of the 27 MHz value). The summary ranges (`dts_stc_ms`) use the exact 27 MHz value and equal
  the "Buffer delay" graph to 0.01 ms; a value recomputed from the columns differs by up to 0.011 ms.
- The video `sps` dict of `video_structure` gains `max_num_reorder_frames` (H.264) and HEVC `sps_info` gains `max_num_reorder_pics`: additive.
- `Mpeg2Scanner` now handles a start code that lies in the 12-byte overlap between two fed chunks once (it was counted twice before; this
  changes counts only when a header sits exactly at that position).
- `PCR_MISSING` is recorded in `finish()` with the PCR PID as pid and packet 0.
- The row-cap test patches `pesbuild.PES_TABLE_MAX_ROWS` (1000) instead of building 120 000 PES; the cap logic is the same code.

## Tests

- `tests/cycle25b/test_pes_table.py` (40): clean IBBP (types, decode and display numbers, flags, DTS−STC against the buffer-delay graph),
  33-bit wrap in PCR/PTS/DTS, a flagged PCR discontinuity with a matching timestamp jump (flag 8, one P3 code), a timestamp jump without a
  PCR jump, PTS 20 s from the PCR (offline and live), `PES_HEADER_ERROR` (flags `01`, marker bit, short header), `DTS_MISSING`,
  `DTS_NOT_MONOTONIC` kept, `PTS_DUPLICATE`, `PTS_WITHOUT_AU`, `PES_NO_PTS`, `MULTIPLE_AU_PER_PES` (H.264 and MPEG-2, and a field pair is one
  frame), audio gap, overlap and jitter for AAC, MP2, AC-3 and E-AC-3 (dependent substream not counted), 44.1 kHz rounding, several frames
  per PES, STC drift (50 ppm, 0 ppm, under 60 s), 3:2 pulldown, VUI rate mismatch, reorder depth, SPS reorder parsing (H.264, HEVC),
  `PCR_MISSING`, the row cap, `pestable`, the monolith endpoint (200, 400, 404, no blob in the detail), scanner `au_log` offsets with random
  chunking, `join_access_units`, the `Ac3Scanner` output against a golden produced by the pre-refactor scanner, `audio_frames`, the live
  checks without per-row bookkeeping, per-code counts of `timing_issues` equal to the table's `problems`, and a post-pass cost test.
- `services/ts-analysis/tests/test_pes_table.py` (own id route, legacy id forwarded, errors, blobs stripped, parity of the child-process
  analysis with `analyze_file`); `pes_synth.py` is a copy of `synth_pes.py` because that service's tests are a separate tree.
- Existing tests changed: `tests/test_features.py::GraphTests::test_analyze_file_contains_graphs_and_scan` expects `analyzer_version` 6.
  No other existing expectation changed (no BUFFER_* count in the existing suites moved). `services/ts-analysis/tests/test_identity.py`:
  the `do_GET` and `do_POST` digests are the 0.18 ones (reviewed: the 0.17 changes are cache routes and proxy serving), three new pins.

## Performance

- `build_pes_table` over 431 000 fabricated PES rows: about 8 µs per row (3.5 s); with 520 000 PES per hour of 50 fps video and two
  audio PIDs that is about 4 s per hour of content.
- `analyze_file` on a 61 MB synthetic stream (1 500 pictures, 2 800 audio PES): 0.70 s before and after (the per-packet cost is one
  counter add, one integer add for video ES offsets, and a `bytearray` extend for audio PIDs).
- Result size: about 95 KB of table for those 4 300 PES (blob only; the detail endpoint strips it).

## For the main session

- Version bumps (not done here): monolith `pyproject.toml` 0.17.3 → 0.18.0; legacy-core tag 0.18.0; web-ui 1.4.2 → 1.5.0 (static files from the new BASELINE, no new file); ts-analysis 1.3.1 → 1.4.0 (`pyproject.toml`, `VERSION`, chart
  `appVersion`/minor bump); probe-worker 1.3.3 → 1.3.4 (no code change, BASELINE only).
- BASELINE commit after the merge for legacy-core, web-ui, probe-worker and ts-analysis (ts-analysis jumps from d8d1c6d).
- After merging cycle 26, re-run `services/ts-analysis/tests/test_identity.py`: its `do_GET` digest is computed from the merged `app.py`.
- Run the ts-analysis suite on the new baseline (the container build copies `tests`), and the performance gates of the design (§8) on the node.
