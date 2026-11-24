# Cycle 25: PES timing table (PTS / DTS / STC per PES and access unit) for the TS Analyzer

Status: design (architect). Code, tests and deployment are done by the coder, tester and deployer cycles that follow.
Scope: one feature for the offline TS Analyzer (file and capture analyses), plus three O(1) checks that also run in the
live analyzer. It covers the monolith (`src/streamscope`) and the containers (legacy-core, web-ui, ts-analysis,
probe-worker).

User request (summary): a per-PES PTS/DTS table like the tsduck/tsreadex "PTS/DTS statistics for PID x" output, plus
video frame and picture type columns. Show all problem areas, avoid redundant features, and change both the monolith
and the containers.

---

## 0. What already exists (read from the code at 063cff6), and what this cycle reuses

| Existing piece | Where | What it already does | How this cycle uses it |
|---|---|---|---|
| `TsAnalyzer._pes` | analyzer.py ~665 | Parses PTS/DTS from each PES header (PUSI + `00 00 01`). It records `DTS_NOT_MONOTONIC`, `TIMESTAMP_DISCONTINUITY` (\|ΔDTS\| > 1 s), `PTS_BEFORE_DTS`, TR 101 290 `PTS_error` (> 700 ms, video and audio only) and DTS−PCR lead checks (`BUFFER_UNDERFLOW` < 0, `LOW_BUFFER_MARGIN` < 10 ms, `BUFFER_OVERFLOW_RISK` / `BUFFER_DELAY_HIGH` above 1 s or 10 s). The PCR is extrapolated from the last PCR (`current_pcr()`). **A lead with \|lead\| > 10 s returns silently: a PTS that is not locked to the PCR is not reported today.** | Kept. Three cheap checks are added (§3). In offline mode the lead checks move to the post-pass, which interpolates the STC (§2.3). |
| `self.pes[pid]` stats → `snapshot()["pes_timing"]` | analyzer.py ~315, ~820 | Per PID: count, most common PTS step, DTS non-increasing count, min/max DTS−PCR, max PTS gap. Shown as "PES timing per PID" in the *PCR & timing* tab. | Unchanged (live, probe-worker and old UIs depend on it). The new table is a separate key. |
| `pes_records[pid]` (offline, `keep_history=True`) | analyzer.py `_pes_bytes` | **Already one record per PES:** `[first_packet, last_packet, ts_payload_bytes, pts, dts]`. | Extended in place with a few slots. It is the row source of the new table, so no second per-PES store is added. |
| `pcr_samples`, `_pcr_segments`, `_segment_clock`, `_interp` | analyzer.py ~797-1060 | Piecewise PCR time base per continuous segment (splits on a backward step or a step > 1 s). | The STC at any packet comes from the same clock (§2.2). The table's DTS−STC equals the existing "Buffer delay" graph value for the same PES. |
| `_buffer_series` / `graphs()["buffers"]` | analyzer.py ~986 | Byte-accurate EB model. `delay_ms` = DTS − arrival of the first PES byte (interpolated) **is the screenshot's DTS−STC**. Records `EB_UNDERFLOW`. | Reused unchanged. No new graph (§5.4). |
| `video_steps` + `finish()` | analyzer.py ~735 | `TIMESTAMP_IRREGULAR`: a video DTS step that is not one of the "frequent" steps (≥ 10 % share). Handles 3:2 pulldown cadences automatically. | Reused as **the** video cadence / missing-frame check. No new video cadence check is added. |
| `H264Scanner` / `HevcScanner` / `VvcScanner` / `Mpeg2Scanner` | analyzer.py 1277-1900 | Find access-unit boundaries and picture types (H.264 I/P/B/IDR, HEVC I/P/B/IDR/CRA/BLA, VVC IDR/CRA/GDR/I/"P/B", MPEG-2 I/P/B/D plus picture structure, TFF, RFF). They feed `video_structure` histograms. | Each gets an optional `au_log` (§2.4) so every PES row carries the **same** picture type as the existing histogram. No second classifier. |
| `media._picture_type` / Inspector frame index | media.py 565, 755 | The Inspector decodes frames with ffprobe (`pict_type`, pts) and opens at a byte offset (`Insp.openAtByte`). | Not duplicated. Each table row gets an "Inspect" button (byte = packet × 188), the same button the timing cards use. |
| `Ac3Scanner._frame` | bitstreams.py 471 | AC-3/E-AC-3 frame sizes. | The size and sample computation is moved into a pure helper that both the scanner and the new audio frame counter use. |
| `TimingDiagnostics` + `timing.CHECKS` | timing.py | Code → priority, unit, limit, explanation. Up to 25 locations plus the worst one. Rendered as cards in *PCR & timing* and in Summary findings. | New checks are **new entries in `CHECKS`**, so they appear in the existing cards and findings with no UI work. Table rows are highlighted with the same codes. |
| `ApiHandler._psi_export` pattern | app.py 932, ts-analysis api.py 140 | Detail export read from the stored result. ts-analysis inherits the method and forwards legacy ids. | The new detail endpoint follows the same pattern (§4.3). |

Divergence to report: **ts-analysis builds from BASELINE d8d1c6d (monolith 0.16.0), while legacy-core, web-ui and
probe-worker build from c21a3af (0.17.3).** Analyses run in the cluster therefore use an older analyzer than the
monolith. This cycle moves ts-analysis to the new baseline (§7). Without that, cluster analyses would not get the
table.

---

## 1. Timing model: how the checks relate PTS, DTS, PCR and STC

- **STC** is the decoder's 27 MHz system time clock, rebuilt from the PCRs on the program's `PCR_PID`
  (PCR = base × 300 + ext, base in 90 kHz, 33 bits; the full value wraps at 2^33 × 300).
- **Arrival time of a packet** (ISO/IEC 13818-1 §2.4.2.2, byte arrival by linear interpolation between PCRs) is computed
  for packet index *i* inside one continuous PCR segment:
  `STC(i) = PCR_k + (i − i_k)·(PCR_{k+1} − PCR_k)/(i_{k+1} − i_k)` for `i_k ≤ i ≤ i_{k+1}`, with all differences taken
  mod 2^33·300. Packet granularity is used (one 188-byte packet at 10 Mb/s is 150 µs). After the last PCR of a segment,
  the STC is extrapolated with the segment's mean rate for at most 100 ms, and is null beyond that. Before the first
  PCR it is null. The live analyzer can only extrapolate forward (`current_pcr()`), so it keeps doing that.
- **Segments** split where `_pcr_segments` splits: a step of 0, a backward step, or a step > 1 s, whether or not
  `discontinuity_indicator` is set. Unflagged 100 ms-1 s jumps stay inside a segment (still `PCR_DISCONTINUITY`). The
  interpolated STC is still the true decoder clock there, because the decoder slews to the PCR values it receives.
- **DTS** is the time the access unit (AU) is removed from the elementary-stream buffer EB and decoded. When
  `PTS_DTS_flags='10'`, DTS = PTS (allowed only when they are equal: non-reordered pictures and audio). **PTS** is the
  presentation time of the *first AU that starts in this PES* (§2.4.3.7). A PES in which no AU starts must not carry a
  PTS.
- **Decode lead** `DTS − STC(first packet of the PES)` is how long the first byte of the AU waits in EB. It is the
  screenshot's "DTS-STC" and the existing graph's "Buffer delay". It must be > 0 (otherwise the AU is late and EB
  underflows). It is limited by the buffer residence rule: 1 s for MPEG-2 video and audio, 10 s for AVC/HEVC/VVC (the
  constants already in `timing.py`). Typical values are 0.3-1.0 s for broadcast video (≈ `vbv_delay` /
  `initial_cpb_removal_delay` + mux delay), 0.1-0.3 s for low delay, and 50-300 ms for audio. A positive lead at the
  first byte does **not** prove the last byte arrived in time. That is `EB_UNDERFLOW` (existing byte model), which the
  table also marks.
- **Presentation lead** `PTS − STC` = decode lead + reorder delay (PTS − DTS). It is shown and not checked separately:
  every failure it could show is already covered by the decode lead or `PTS_BEFORE_DTS`.
- **Reorder delay** `PTS − DTS` is 0 for pictures without reordering. With B pictures it is a whole number of frame
  (or field) periods; the maximum equals `max_num_reorder_frames × frame period` for tightly stamped streams.
- **33-bit wrap**: every difference between timestamps, or between a timestamp and the PCR base, is taken with
  `_signed33` (PTS/DTS) or mod `PCR_WRAP` (signed at half range). For display order, PTS is unwrapped by accumulating
  signed deltas. A wrap is never an error (tests in §8).
- **A/V sync**: the TS can show only the *timestamp* relationship. Real lip sync (content offset) cannot be measured
  from PTS. What timestamps can show, and the table shows:
  - start offset: first audio PTS − first video PTS of the same program;
  - delivery skew: median audio lead − median video lead (latency and channel change, not lip sync);
  - drift: audio PTS not locked to the STC (`TIMESTAMP_STC_DRIFT`).

  If audio and video are both locked to the STC, A/V cannot drift inside the TS.

---

## 2. Data recorded per PES and per access unit

### 2.1 Row = one PES packet with `PUSI=1` on a video or audio PID (`TIMED_KINDS`). Decode order, as in the screenshot.

Stored columns (columnar arrays, one entry per row; JSON key in **bold**):

| Key | Type | Meaning | Source |
|---|---|---|---|
| **packet** | int | TS packet index of the PUSI packet (screenshot "PTS_Packet"). Byte = packet × 188. | `pes_records[0]` |
| **pkts** | int | TS packets of this PES on the PID | `last − first + 1` is approximate: count packets in `_pes_bytes` (new slot) |
| **bytes** | int | PES payload bytes, without the PES header. For one AU per PES this is the frame size. | `ts_payload_bytes − header_len` |
| **pts** | int\|null | 33-bit PTS (90 kHz) | existing |
| **dts** | int\|null | 33-bit DTS **when coded**. null when `PTS_DTS_flags='10'` (the UI shows the implied DTS = PTS in italics). | changed: the record keeps "coded or not" |
| **stc** | int\|null | STC base (90 kHz) at `packet`, interpolated (§1). Screenshot "STC_(90kHz_ticks)". | post-pass |
| **t** | float\|null | stream time in s on the same axis as `graphs` x (segment offset + time in segment), 4 decimals | post-pass |
| **f** | int | flags: 1 = random_access_indicator, 2 = discontinuity_indicator (AF of PUSI packet), 4 = data_alignment_indicator, 8 = PCR segment boundary between the previous row of this PID and this one, 16 = PES_packet_length = 0 | `feed_packet` / `_pes` |
| video **type** | str | Picture type of the first AU that starts in this PES: `IDR`, `I`, `P`, `B`, `CRA`, `BLA`, `GDR`, `P/B` (VVC), `D`, `?`, or `""` when no AU starts in the PES (continuation PES) | `au_log` (§2.4) |
| video **st** | str\|null | picture structure: `F` frame, `T` top field, `B` bottom field, `M` MBAFF frame (H.264); MPEG-2 also `F+rff` → `R` (repeat_first_field set). null for HEVC/VVC. | `au_log` |
| video **aus** | int | number of AUs starting in this PES (a complementary field pair counts as 2 AUs; see `MULTIPLE_AU_PER_PES`) | `au_log` |
| video **dec** | int\|null | decode-order frame number (AU ordinal, starts at 0) of the first AU in the PES | `au_log` |
| video **disp** | int\|null | display-order number: rank of the unwrapped PTS within the timestamp segment, plus the segment base | post-pass sort |
| audio **frames** | int\|null | audio frames that start in this PES | audio frame counter (§2.5) |
| audio **samples** | int\|null | samples of those frames (frames × samples_per_frame; E-AC-3 counts blocks × 256 of independent substream 0 only) | idem |

Derived **client-side** (in JS and in the CSV; not stored, so the stored blob stays small and the formulas live in one
place, `pesDerive()` in app.js):

- `pts_delta` = pts − previous row's pts (decode order, as in the screenshot), signed33;
- `pts_disp_delta` = pts − pts of the row with `disp − 1` (display cadence: should be one frame or field period);
- `dts_eff` = dts ?? pts; `dts_delta` = dts_eff − previous dts_eff;
- `pts_dts` = pts − dts_eff (reorder delay, in ms and in frame periods);
- `dts_stc` = dts_eff − stc (signed33, ms: screenshot "DTS-STC" and "time(ms)");
- `pts_stc` = pts − stc (ms);
- `missing_frames` (video) = round(dts_delta / frame_ticks) − 1 when ≥ 1;
- `duration` (audio) = samples / sample_rate in ms; `expected_next_pts` = pts + samples × 90000 / rate;
  `audio_err` = next row's pts − expected_next_pts (ticks).

Left out on purpose:
- per-row PCR value (only the 1 in N rows whose packet carries a PCR would have it; `stc` is the useful value);
- POC / temporal_reference (needs deeper slice parsing for H.264/HEVC; `disp` from PTS gives display order directly);
- per-row A/V offset (meaningless per row, see §1).

### 2.2 STC helper (one implementation, used by both the table and the buffer graph)

Factor out of `graphs()` (no behavior change):

```python
class StcClock:
    """Piecewise PCR clock of one PCR PID: packet index -> (STC 27 MHz value, stream time s) or None."""
    def __init__(self, samples: list[tuple[int, int]]) -> None  # built from _pcr_segments(samples)
    def at(self, index: int) -> tuple[int, float] | None        # interpolate; extrapolate <= 100 ms after a segment end
    def segment_of(self, index: int) -> int | None
```

`TsAnalyzer._segment_clock()` and `graphs()` use `StcClock`. `_buffer_series` keeps its maths and gets the arrival via
`StcClock.at`. Offline mode also keeps PCR samples **per PCR PID**: a new `self.pcr_samples_by_pid: dict[int, list]`,
filled when `keep_history`. Rows of a program whose PCR_PID is not the main one get their own clock. The existing
`pcr_samples` (main) stays as it is.

### 2.3 Offline lead checks move to the post-pass

In `_pes`, when `keep_history` is True, skip the DTS−PCR block. `TsAnalyzer.build_pes_table()` (§4.1) then runs the
same thresholds on the interpolated STC and records the same codes. The live path (`keep_history=False`) is unchanged.
Reason: the table and the "Timing diagnosis" counts must match row for row, and interpolation is the correct arrival
model (extrapolation is off by PCR jitter / VBR). Counts in new analyses can differ by a few occurrences from old ones;
`analyzer_version` goes from 5 to 6, and Re-analyze explains the change.

### 2.4 Video: per-AU log from the existing scanners

Add `au_log: list[tuple[int, str, str | None]] | None = None` to `H264Scanner`, `HevcScanner`, `VvcScanner` and
`Mpeg2Scanner`. It is None by default, so other users of the scanners pay nothing. When it is a list, each finished AU
appends `(es_offset, type, structure)`:

- `es_offset` = absolute byte offset, in the PID's concatenated TS payload stream, of the NAL or start code that opened
  the AU: AUD, or the first slice when there is no AUD; for MPEG-2 the first of sequence/GOP/picture header since the
  previous picture. The scanners keep a running `self.base` (bytes removed from `self.buffer` by
  `del self.buffer[:starts[-1][0]]` and by the 2 MB trim). Mpeg2Scanner keeps `self.fed` (total bytes fed) and computes
  `fed_before_chunk − len(tail) + pos`.
- `type` is exactly the string the scanner adds to `picture_types` (consistent with `video_structure`).
- `structure`: H.264 `_structure` additionally reads `bottom_field_flag` (one more bit) and returns `T`/`B`/`F`/`M`.
  MPEG-2 updates the last entry from the picture coding extension (`T`/`B`/`F`, `R` when repeat_first_field=1). HEVC
  and VVC: None.
- Also record per scanner: H.264 VUI `bitstream_restriction` → `max_num_reorder_frames` (parse in `parse_sps` after
  `pic_struct_present`: 1 flag, 1 bit, 4 ue, then max_num_reorder_frames, max_dec_frame_buffering); HEVC
  `sps_max_num_reorder_pics[HighestTid]` (in `HevcScanner._sps` after bit_depth: bit_depth_chroma,
  log2_max_pic_order_cnt_lsb, sub_layer_ordering_info_present_flag, then per sub-layer 3 ue); MPEG-2 `low_delay` from
  the sequence extension (B pictures present → reorder 1). VVC: not parsed (null).

Join in `analyze_file`: for each video PID, store `pes_es_offsets[pid]` = list of `(pusi_packet_index,
es_offset_at_pusi)`, where `es_offset_at_pusi` is the running count of payload bytes fed for that PID before this
packet. This count is the same one used to fill `pending[pid]`, so offsets match the scanner exactly. After the pass,
each AU is assigned to the PES whose `[es_offset_at_pusi, next_es_offset)` range contains `es_offset` (bisect). The
`type`/`st`/`dec` columns come from the PES's first AU, and `aus` counts them.

### 2.5 Audio: frames per PES

New pure function in `bitstreams.py`:

```python
def audio_frames(codec: str, payload: bytes) -> tuple[int, int, int] | None
    # (frames_starting_in_payload, samples, sample_rate) or None if not parseable
```

Supported codecs and parsing:
- `aac` (ADTS): sync 0xFFF, 13-bit frame_length, sampling index; samples = 1024 × (raw_data_blocks + 1).
- `aac-latm` (LOAS AudioSyncStream): sync 0x2B7, 13-bit length; 1024 samples. The sample rate comes from
  StreamMuxConfig when it is present in-band; otherwise None, and the row gets frames only.
- `mpeg-audio`: header sync 11 bits, version, layer, bitrate, rate, padding → frame length; samples 384 (Layer I),
  1152 (Layer II, and Layer III MPEG-1), 576 (Layer III MPEG-2/2.5).
- `ac3`: 1536 samples.
- `eac3`: blocks × 256, counting only independent substream 0 frames.

Frames are walked by length from the first sync word, so a frame that continues from the previous PES is skipped
correctly. The AC-3/E-AC-3 size maths is moved from `Ac3Scanner._frame` into `ac3_frame_info(frame) -> (size, samples,
rate, kind, substream)`, which `_frame` then calls (the scanner's output stays byte-identical; a test asserts that).
AC-4, MPEG-H and Opus return None: rows have no frame count, and audio continuity checks are skipped for those PIDs
(see §9).

In `analyze_file`, audio PIDs with a supported codec get a small collector: a `PesAssembler` subclass, or the same
logic inline, keyed by the PUSI packet index. On flush it appends `(pusi_index, frames, samples, rate)` to
`audio_rows[pid]`. The AC-3/E-AC-3 PIDs that already have `pes_scanners` reuse that assembler with an extra callback,
so the payload is not assembled twice.

---

## 3. Problem checks

Priority uses the existing scale and UI classes: **P1 = error (red row), P2 = warning (amber row), P3 = info (yellow
left border)**. Every code is an entry in `timing.CHECKS` with its explanation, so it also appears in the existing
"Timing diagnosis" cards and Summary findings. "Where" says which path computes it: L = live `_pes` (and offline),
O = offline post-pass only. Thresholds are constants in `timing.py`. **None are user-configurable** (no need found; the
PCR limit is the only per-input option, as today).

### 3.1 Reused unchanged: not redone, only highlighted in the table

| Code | P | Definition (existing) | Table use |
|---|---|---|---|
| `PTS_REPETITION` (TR 101 290 `PTS_error`) | 2 | > 700 ms between PTS on a video or audio PID | row after the gap |
| `TIMESTAMP_DISCONTINUITY` | 3 | \|ΔDTS\| > 1 s | row; flag 8 shows whether a PCR segment boundary is between the two rows (expected at a splice) |
| `TIMESTAMP_IRREGULAR` | 3 | video DTS step not among the frequent steps (pulldown-safe) | row; `missing_frames` column quantifies drops |
| `DTS_NOT_MONOTONIC` | 2 | ΔDTS ≤ 0 (and \|Δ\| ≤ 1 s) where both DTS are coded | row |
| `PTS_BEFORE_DTS` | 2 | PTS − DTS < 0 | row |
| `BUFFER_UNDERFLOW` / `LOW_BUFFER_MARGIN` / `BUFFER_OVERFLOW_RISK` / `BUFFER_DELAY_HIGH` | 1/3/2/3 | DTS − STC < 0 / < 10 ms / > 1 s (MPEG-2 video, audio) or > 10 s (AVC/HEVC/VVC) / > 1 s (AVC/HEVC/VVC) | row. Offline now uses the interpolated STC (§2.3). |
| `EB_UNDERFLOW` | 1 | AU incomplete at its DTS (byte model) | row |

### 3.2 New checks

| Code | P | Where | Exact definition | Value / unit |
|---|---|---|---|---|
| `PES_HEADER_ERROR` | 2 | L | On a PES start with `00 00 01`: `PTS_DTS_flags == '01'` (forbidden); or PES_header_data_length too short for the flags (5 bytes for PTS, 10 for PTS+DTS); or a timestamp prefix nibble ≠ `0010` (PTS only), `0011`/`0001` (PTS/DTS); or any of the 3 marker bits of a PTS/DTS field = 0. The timestamp is then **not used** (today it is used blindly). | 0 (count) |
| `DTS_MISSING` | 2 | L | ΔDTS ≤ 0 where one of the two PES involved has `PTS_DTS_flags='10'`, so its DTS was implied as PTS. Recorded **instead of** `DTS_NOT_MONOTONIC`, at the PES with the implied DTS. Cause: I/P pictures of a reordered stream sent without DTS. | ΔDTS ms |
| `PTS_PCR_TIMEBASE` | 1 | L | \|DTS − STC\| > 10 s. PTS/DTS and PCR are not on the same clock (wrong PCR PID, re-stamped PCR without PTS, or splice without a PCR discontinuity). Replaces today's silent `return`. Offline: per row. The summary also flags a segment whose median lead is outside [0, 10 s] (as `_buffer_series.reliable` does). | lead ms |
| `PCR_MISSING` | 2 | O (`finish`) | A program's `PCR_PID` ≠ 0x1FFF carried no PCR, while a video/audio PID of that program has PTS spanning ≥ 0.5 s. No STC can be built: every `stc` is null and the UI says why. | PTS span ms |
| `PTS_DUPLICATE` | 2 | O | Video: two consecutive PES of the PID that **both start an AU** carry the same PTS (two pictures, one presentation time). | 0 |
| `PTS_WITHOUT_AU` | 3 | O | Video PES with a PTS but no AU starting in it (for example, slices split over several PES that all repeat the frame's PTS). ISO/IEC 13818-1 ties the PTS to the first AU starting in the PES. Most decoders tolerate it. Splicers and re-muxers may count frames wrongly. | 0 |
| `PES_NO_PTS` | 3 | O | Video PES in which an AU starts, without PTS. Allowed by ISO (the decoder interpolates), but broadcast profiles expect a PTS on every picture: ATSC A/53-3 requires a PTS in the video PES header and at most one coded frame per PES ([ATSC A/53 Part 3 Amend. 1](https://www.atsc.org/wp-content/uploads/2023/02/A53-Part-3-2013-Amend-1.pdf); single source, seen as a search snippet only: the PDF answered 403, so this stays P3). | 0 |
| `MULTIPLE_AU_PER_PES` | 3 | O | More than one **frame** starts in one video PES. A complementary field pair (T+B, or two MPEG-2 field pictures) counts as one frame. Same source and caveat as above. | AUs |
| `AUDIO_PTS_GAP` | 2 | O | Audio, codec parsed: `err = pts[n+1] − (pts[n] + samples[n]·90000/rate)`, computed signed33. Flagged when err ≥ ½ frame duration and \|err\| < 1 s (larger steps are `TIMESTAMP_DISCONTINUITY`). The decoder inserts silence or mutes. | err ms |
| `AUDIO_PTS_OVERLAP` | 2 | O | Same, with err ≤ −½ frame duration (includes equal PTS on consecutive PES). The decoder drops samples. | err ms |
| `AUDIO_PTS_JITTER` | 3 | O | 2 ticks < \|err\| < ½ frame (±1-tick rounding at 44.1 kHz is normal). Typical cause: audio stamped on arrival instead of from the sample count. Drift risk. | err ms |
| `TIMESTAMP_STC_DRIFT` | 2 | O | Audio PIDs (CBR, so the lead is stable): least-squares slope of (PTS − STC) against STC within one PCR segment that spans ≥ 60 s. Flagged when \|slope\| > 10 ppm. With a locked encoder the slope is 0; 10 ppm is 36 ms/h and is well above the regression noise (about 1 ppm for 60 s of AAC). Video is reported as an info value in the summary only (VBR lead is content-dependent). One record per PID and segment, located at the segment's last row. | ppm |
| `FRAME_RATE_MISMATCH` | 3 | O | Video: none of the frequent DTS steps (the set `TIMESTAMP_IRREGULAR` uses) equals, within ±1 tick, the frame period, the field period (when field-coded or interlaced), or 1.5 × the frame period (pulldown), all from `video_scan[pid].frame_rate`. Skipped when the frame rate is unknown. | common step ms (expected = frame ms) |
| `REORDER_DEPTH` | 3 | O | Video with a declared reorder depth R (H.264 VUI max_num_reorder_frames, HEVC sps_max_num_reorder_pics, MPEG-2: 1 with B pictures, 0 with low_delay): max(PTS − DTS) > (R + 1) × frame period + 1 tick. Extra end-to-end latency, or the declared value is wrong. Located at the row with the maximum. | max PTS−DTS in frames (expected R) |

Not added as separate checks, because existing checks cover them:
- "PTS delta ≠ frame duration" on video: decode-order PTS deltas are irregular by design with B frames, and
  display-order cadence and drops are `TIMESTAMP_IRREGULAR` plus the `missing_frames` column.
- "PTS/DTS jump vs flagged PCR discontinuity": an unmatched jump on either side moves the lead out of range, which
  `BUFFER_*` / `PTS_PCR_TIMEBASE` report. Flag 8 shows matched (expected) jumps.
- "PTS − STC" range: implied by the lead plus `PTS_BEFORE_DTS`.
- "Missing PTS > 700 ms": TR 101 290 `PTS_error`.

### 3.3 Row → code attachment

`TimingDiagnostics` gets an optional `on_record: Callable[[str, int | None, int], None]`. When `keep_history` is True,
TsAnalyzer sets it to collect `row_codes[(pid, packet)] -> list[str]` for codes in `PES_ROW_CODES` (all codes in §3.1
and §3.2 except `PCR_MISSING`). This leaves out PCR codes that also land on a video PUSI packet. Every check records at
the PUSI packet index of the PES it concerns (all existing PES checks already do), so the table build joins by
`(pid, record[0])`. The count of recorded occurrences is unbounded, like the counters. Memory is bounded by the number
of PES.

---

## 4. Data model, JSON and API

### 4.1 Computation (single pass, then a post-pass)

- **Pass** (`analyze_file`, `feed_packet`): extend `pes_records` slots to
  `[first, last, ts_bytes, pts, dts_or_None, flags, header_len, pkts]`. `_buffer_series` keeps reading 0-4 and treats
  `dts is None` as `pts`. Also collect `pes_es_offsets`, `audio_rows`, `au_log` and `pcr_samples_by_pid`. Per packet,
  the hot path gains only: `pkts += 1` in `_pes_bytes`, one integer add for the ES offset of video PIDs (the payload
  length is already computed), and a `bytearray` extend for audio PIDs (2-5 % of packets).
- **Post-pass**: `TsAnalyzer.build_pes_table(au_logs, audio_rows, video_scan, reorder) -> dict`, called in
  `analyze_file` after `graphs()` (so `EB_UNDERFLOW` is known) and before `timing.report()`. Per PID it computes the
  STC, the lead checks (§2.3), display order, audio continuity, drift, reorder, frame rate and duplicates. It then
  builds columns and statistics over **all** rows, and stores rows with caps:
  - `PES_TABLE_MAX_ROWS = 100_000` per PID: the first 100 000 rows in decode order. At 50 fps one PES per frame this is
    about 33 min; AAC 48 kHz one frame per PES is about 35 min.
  - After that, only rows with a code, plus one neighbour row before and after for deltas, up to
    `PES_TABLE_MAX_PROBLEM_ROWS = 20_000` per PID.
  - `rows_total`, `rows_stored` and `truncated` tell the UI. Rows carry their original ordinal `n`, so gaps are visible.
- Memory estimate (offline worker): `pes_records` already costs about 200 B per PES; this adds about 40 B. The AU log
  adds about 100 B per AU, and the row columns are built only up to the cap. For 1 h of 50 fps video plus 2 AAC PIDs
  (about 520 k PES) that is roughly +80 MB on top of today's 200-400 MB/h. The ts-analysis worker limit (4 Gi, about
  10 h) drops to about 8 h of content. This is noted in the chart comment; the limit is not changed.

### 4.2 JSON in the analysis result (additive, `analyzer_version: 6`)

```jsonc
"pes_table": {
  "version": 1,
  "max_rows_per_pid": 100000,
  "pids": {
    "256": {
      "pid": 256, "kind": "video", "codec": "H.264", "program_number": 1, "pcr_pid": 256,
      "stc_source": "interpolated" | "none",            // none: PCR_MISSING or no PCR segment
      "frame_rate": 25.0, "frame_ticks": 3600, "field_coded": false,
      "reorder_declared": 2, "reorder_max_frames": 2,
      "rows_total": 45012, "rows_stored": 45012, "truncated": false,
      "pts_coded": 45012, "dts_coded": 30008, "aus": 45000,
      "types": {"IDR": 900, "P": 14100, "B": 30000},
      "dts_stc_ms": {"min": 412.1, "median": 640.3, "max": 801.9},
      "pts_stc_ms": {"min": 452.0, "median": 700.2, "max": 921.8},
      "pts_dts_ms": {"min": 0, "max": 120.0},
      "drift_ppm": 0.3,                                   // info for video
      "problems": {"TIMESTAMP_IRREGULAR": 3, "PES_NO_PTS": 0},   // codes with count > 0 only
      "first_problems": [{"n": 1203, "packet": 551203, "code": "TIMESTAMP_IRREGULAR", "p": 3}],  // <= 200, decode order
      "data": {"encoding": "zlib+base64/json-columns", "raw_bytes": 3400000, "blob": "<base64>"}
    },
    "257": {"pid": 257, "kind": "audio", "codec": "AAC", "sample_rate": 48000, "samples_per_frame": 1024,
            "frames_per_pes": {"1": 4500}, "drift_ppm": 0.4, "...": "same common fields; no video keys"}
  },
  "av": [{"program_number": 1, "video_pid": 256, "audio_pid": 257,
          "start_offset_ms": -12.0, "lead_skew_ms": -420.5, "audio_drift_ppm": 0.4}]
}
```

`data.blob` = base64(zlib(json.dumps({"n": [...], "packet": [...], "pkts": [...], "bytes": [...], "pts": [...],
"dts": [...], "stc": [...], "t": [...], "f": [...], video/audio keys..., "codes": {"<row position>": ["CODE", ...]}},
separators=(",", ":")))). Compressed, 100 k rows come to about 1.5-2 MB of base64 per PID, so the stored result stays
small and parsing the report stays fast.

Backward compatibility:
- All keys are new.
- `pes_timing`, `timing_issues` and `graphs` keep their shapes. `timing_issues` gains new codes, and the old web-ui
  1.4.2 renders unknown codes generically.
- Old analyses have no `pes_table`: the UI says "Re-analyze to build the PES timing table" (the PSI-export precedent).

### 4.3 Endpoints

New pure module `src/streamscope/pestable.py`:

```python
def public_result(result: dict | None) -> dict | None   # copy with pes_table.pids[*].data replaced by {"encoding", "raw_bytes"}
def table(result: dict, pid: int) -> dict               # decoded columns + meta for one PID; KeyError/ValueError -> 404/400
```

| Method and path | Answer |
|---|---|
| `GET /api/analysis/{id}` (changed) | Same as today, with `result = pestable.public_result(result)`: the blobs are stripped. Additive for clients, which never saw them. |
| `GET /api/analysis/{id}/pes-table?pid=<int>` (new) | 200 `{"pid", "kind", "meta": <pids[pid] without data>, "columns": {...}, "codes": {...}}`. Gzipped by the existing `_send_json_bytes` (100 k rows ≈ 7 MB JSON ≈ 1.2 MB gzip). 404 `{"error": "no PES table for this analysis; re-analyze the file"}` when there is no `pes_table` or the PID is absent. 400 when the pid is not an integer. `Cache-Control: no-store` (as today). |

Paging, filtering and CSV are done **client-side** on this one response: one contract, no server query language, and
the same derivations for screen and CSV.

Monolith: `ApiHandler._pes_table(path, query)` (a method like `_psi_export`, reading `self.manager.store.analysis`),
routed in `do_GET` **before** the generic `/api/analysis/` branch. ts-analysis: in `api.py._get`, add a
`path.endswith("/pes-table")` branch before the generic branch. Own ids call the inherited `self._pes_table`; legacy
ids call `self._forward()`. **Without this branch the new path raises ValueError (`int("pes-table")`) and returns
400.** The generic own-id branch wraps `adapter.analysis()` with `pestable.public_result`. OpenAPI: add the path and
note the stripped `data` in `/api/analysis/{id}`. The Gateway HTTPRoute already sends `PathPrefix /api/analysis` to
ts-analysis, so no route change is needed.

---

## 5. UI (TS Analyzer report, `static/app.js` + `index.html`)

### 5.1 Placement
- A new report tab **"PES timing"** (`['pes', 'PES timing']`) after `['timing', 'PCR & timing']` in `REPORT_TABS`.
- In *PCR & timing*: the existing "PES timing per PID" table gets a "Table →" link per PID that opens the new tab on
  that PID.
- Each location in a timing diagnosis card gets a "Row" button next to "Inspect" when the code is in
  `PES_ROW_CODES`. It opens the tab on that PID at that packet.

### 5.2 Layout of the tab (top to bottom)
1. **PID selector**: buttons, one per `pes_table.pids` entry, labelled "PID 256 H.264 video" and "PID 257 AAC audio",
   with a red/amber badge for the P1/P2 problem count. The default is the first video PID.
2. **KPI strip** from the meta: rows (total/stored, plus a "truncated: first 100 000 rows + problem rows" notice);
   frame rate and frame period; DTS−STC min/median/max; PTS−DTS max (frames) vs declared reorder; picture type counts
   (video) or frames per PES and sample rate (audio); drift ppm; the A/V block for the program (start offset, lead
   skew, audio drift) with one sentence explaining that lip sync cannot be measured from timestamps. When
   `stc_source = none`: an amber banner "No PCR on PCR PID x: STC columns are empty" (or the `PTS_PCR_TIMEBASE`
   banner).
3. **Problem summary**: one line per code with count > 0, sorted by priority. Each line has a priority pill, the code,
   the parameter text and explanation (taken from `timing_issues` of the same report, so text is not duplicated in JS),
   the count, and "First ▸" / "Next ▸" buttons that jump to and flash the matching rows.
4. **Filters**: "Problems only", code select, picture type select (video), time range from/to in stream seconds (`t`),
   "Go to packet", and a deltas unit toggle (90 kHz ticks / ms; values are always ticks, with a tooltip giving
   hh:mm:ss.mmm).
5. **Table**: 500 rows per page, pager, sticky header, `table-wrap` style. Rows have a P1 red background
   (`row-p1`), a P2 amber background (`row-p2`) and a P3 left border (`row-p3`). Each row's problems cell has pills
   with a tooltip.
   - Video columns: `#` (n) · Packet · Time s · Type · Struct · AUs · Dec# · Disp# · Bytes · Pkts · RAI · PTS ·
     ΔPTS (decode) · ΔPTS (display) · DTS (italic when implied) · ΔDTS · PTS−DTS (ms / frames) · STC (90 kHz) ·
     DTS−STC ms · PTS−STC ms · Problems · Inspect.
   - Audio columns: `#` · Packet · Time · Frames · Duration ms · Bytes · Pkts · PTS · ΔPTS · Expected ΔPTS ·
     Error (ticks) · STC · PTS−STC ms · Problems · Inspect.
   - Continuation PES (type `""`) are shown greyed.
   - A row with flag 8 gets a "splice / PCR discontinuity" marker above it.
6. **Downloads**: "CSV (filtered)" and "CSV (all stored rows)", built in the browser from the same `pesDerive()`
   output. Header row = the visible column names in ticks plus ms; file name `<capture>_pid<pid>_pes.csv`.

The data is fetched once per PID with `api('/api/analysis/' + id + '/pes-table?pid=' + pid)` and cached in a `Map`
keyed by `id|pid` (like `reportVideoMetadata`). The tab shows "Loading…" until it arrives. Narrow/mobile layout: not
required (horizontal scroll inside `table-wrap`).

### 5.3 Inspect
The Inspect button uses the existing `data-goto` handler (`Insp.openAtByte(path, packet*188)`). No new frame viewer.

### 5.4 Graphs: none added
- "Buffer delay, PID x" already plots DTS − arrival of the first byte: the decode lead over time.
- "Decoder buffer fullness" covers EB.
- A PTS-vs-time line is a straight ramp that shows nothing a table filter and the problem list do not show better.
- Adding the table's own lead graph would duplicate "Buffer delay". Instead, the table's time column uses the graphs'
  x axis, so values can be cross-read. A later cycle could add a click from a graph point to the row (not this cycle).

---

## 6. Live inputs

- **Live gets no table** (no per-PES rows in memory or in snapshots). The probe-worker detail document is limited to
  `DETAIL_MAX_BYTES` = 900 KiB and already drops `pes_timing` when it is over. Per-PES rows on thousands of sources is
  the wrong cost model. For a per-PES view of a live input, the existing workflow is enough: Record (with pre-roll from
  the rolling buffer), and the capture is analyzed automatically.
- **Live gets the three O(1) checks in `_pes`**: `PES_HEADER_ERROR`, `DTS_MISSING`, `PTS_PCR_TIMEBASE`. They cost a
  few comparisons per PES, add at most 3 keys to `timing_issue_counts` in the snapshot, and change no alarms (no
  consumer maps timing codes to alarms; checked with grep over src and services).

---

## 7. Containers, versions, baseline

| Service | Change | Version (main session bumps; coders do not) |
|---|---|---|
| monolith `pyproject.toml` | feature | 0.17.3 → **0.18.0** |
| legacy-core (image of the monolith) | rebuilt on the new BASELINE | tag 0.18.0 |
| web-ui | static files from the new BASELINE | 1.4.2 → **1.5.0** |
| ts-analysis | BASELINE d8d1c6d → new; `/pes-table` route + `public_result` in api.py; openapi.yaml; identity pins re-reviewed (`do_GET` digest changes; new pins `ApiHandler._pes_table`, `pestable.public_result`, `pestable.table`); CHANGELOG; chart `appVersion` | 1.3.1 → **1.4.0** (additive API), chart minor bump |
| probe-worker | BASELINE moves for the live `_pes` checks (parity with the monolith live analyzer); no code change | 1.3.3 → **1.3.4** |

`analyzer_version` 5 → 6 is a code constant in `analyze_file` (the coder sets it).

BASELINE: after the cycle's code merges to main at commit C, the main session sets the default `BASELINE=C` in
`services/{legacy-core,web-ui,probe-worker,ts-analysis}/prepare-context.sh` in one "BASELINE C" commit (the existing
practice; see c7a9cbc). The ts-analysis jump also brings in the 0.16 → 0.17.x changes (cycle 24). Its full test suite
and identity review must pass on that baseline.

Deployment order: legacy-core → ts-analysis → web-ui → probe-worker. The backend must serve `/pes-table` before the UI
calls it. Under the old backend the UI shows the 404 "re-analyze" message, so the order is safe either way.

Lab system: CLAUDE.md marks 192.0.2.159 as **read-only**. Deploying the monolith there is a write. The main session
must get the user's explicit go-ahead and procedure before touching it (see Q4).

---

## 8. Tests

Synthetic streams: `tests/cycle25/synth_pes.py`, building on `tests/cycle23/synth.py` `Mux`. Add PES with PTS+DTS,
configurable AU payloads (H.264 AUD + SPS/PPS + slice NALs with chosen slice_type; MPEG-2 picture headers with picture
coding extension; ADTS/MP2/AC-3 frames), PCR jumps with and without the flag, and start values near 2^33.

Unit tests (`tests/cycle25/test_pes_table.py`), one per item:
1. Clean H.264 IBBP 25 fps with reorder 1 → no new codes. Types/dec/disp correct (disp is the PTS rank). DTS−STC equals
   `graphs.buffers[].delay_ms` at the same rows (±0.01 ms).
2. PTS and DTS cross 2^33 mid-stream → no codes; deltas correct; disp continuous.
3. PCR discontinuity **with** a matching PTS jump (flag set) → only `TIMESTAMP_DISCONTINUITY` (P3); flag 8 on the row;
   STC from the new segment.
4. PTS jump without a PCR jump → `BUFFER_*` / `PTS_PCR_TIMEBASE` on the following rows.
5. PTS 20 s away from PCR → `PTS_PCR_TIMEBASE` (live analyzer too: `keep_history=False`).
6. `PTS_DTS_flags='01'`, a bad marker bit, a short header → `PES_HEADER_ERROR`, and the timestamp is ignored.
7. Reordered stream where I/P carry PTS only → `DTS_MISSING` at the implied row, and no `DTS_NOT_MONOTONIC` for that
   pair.
8. Two pictures with equal PTS → `PTS_DUPLICATE`. Slices split into 3 PES that repeat the PTS → `PTS_WITHOUT_AU`
   ×2/frame, not `PTS_DUPLICATE`.
9. Video PES without PTS → `PES_NO_PTS`. Two frames in one PES → `MULTIPLE_AU_PER_PES`. One MPEG-2 field pair in one
   PES → no code.
10. AAC 48 kHz: one PES with +960 ticks → `AUDIO_PTS_GAP`; −960 → `AUDIO_PTS_OVERLAP`; +5 ticks → `AUDIO_PTS_JITTER`.
    44.1 kHz with ±1-tick rounding → nothing. Repeat for MP2 (1152) and AC-3 (1536), and for E-AC-3 with a dependent
    substream (not counted).
11. Audio PTS advancing 50 ppm faster than the PCR over 90 s → `TIMESTAMP_STC_DRIFT` ≈ 50 ppm; 0 ppm stream → none;
    60 s requirement respected.
12. MPEG-2 3:2 pulldown (RFF) at 29.97 → no `TIMESTAMP_IRREGULAR`, no `FRAME_RATE_MISMATCH`. VUI rate 50 with a step
    of 3600 (25 fps) and a progressive SPS → `FRAME_RATE_MISMATCH`.
13. SPS max_num_reorder_frames=1 with PTS−DTS of 3 frames → `REORDER_DEPTH`; also check `parse_sps` and HEVC `_sps`
    reorder parsing.
14. A program whose PCR PID carries no PCR → `PCR_MISSING`; `stc_source: "none"`; STC columns null.
15. Caps: 120 k rows with problems at rows 110 k and 115 k → `rows_stored` = 100 000 + 6, `truncated`, codes kept;
    statistics over all rows.
16. `pestable.public_result` strips the blobs and leaves everything else equal. `table()` round-trips the columns.
    Endpoint 404/400 cases, on the monolith `ApiHandler` (in-process server, as in existing app tests).
17. `Ac3Scanner.finish()` output is byte-identical before and after the `ac3_frame_info` refactor (golden from
    `tests/goldens` or a synthetic stream).
18. Scanner `au_log` offsets: random 1 MB batch boundaries (feed in random chunk sizes) give the same `au_log`.
19. Regression: `analyze_file` on existing golden captures. All existing keys are unchanged except `analyzer_version`,
    `timing_issues` (new codes) and offline `BUFFER_*` counts (shown and reviewed in the test output).

ts-analysis (`services/ts-analysis/tests`):
- route test for `/api/analysis/{own}/pes-table` (inherited) and `{legacy}` (forwarded);
- `GET /api/analysis/{own}` strips blobs;
- identity pins;
- parity: the same synthetic file analyzed by the monolith `run_job("analyze")` and by the worker path gives equal
  `pes_table` (blob decoded) and `timing_issues`.

Performance gates (tester, on the node, quiet):
- `analyze_file` on a 10-minute 1080i H.264 capture with 2 audio PIDs: wall time ≤ +10 % and peak RSS ≤ +20 % vs
  0.17.3.
- probe-worker live CPU per source (cycle 14 benchmark harness): ≤ +2 %.
- `GET /api/analysis/{id}` latency on that report: no regression (the blob is stripped).
- `/pes-table` for 100 k rows < 1.5 s.

Cluster tests (tests/cycle25, tester): analyze a lab capture through the Gateway (ts-analysis), open the tab in the
browser, check the KPIs, problem jump, filter and CSV, and check a forwarded legacy id.

---

## 9. NOT doing (redundant or not worth it now)

- No new PTS-interval check: TR 101 290 `PTS_error` / `PTS_REPETITION` exists.
- No second picture-type classifier: the scanners' `au_log` is reused; `media._picture_type` stays for the Inspector.
- No new graph: "Buffer delay" already plots DTS−STC, and "Decoder buffer fullness" plots EB.
- No per-row PCR column (sparse); no POC/temporal_reference parsing; no per-row A/V offset (meaningless). Lip sync is
  out of scope (needs content analysis).
- No live table or live per-PES storage; no change to `pes_timing` snapshot fields.
- No server-side paging, filtering or CSV endpoint: the client does it from one response.
- No user-configurable thresholds.
- Deferred to a later cycle if asked:
  - frame counting for AC-4, MPEG-H and Opus (Opus is not even detected by `codec_of` today);
  - MPEG-2 `vbv_delay` and H.264 `initial_cpb_removal_delay` vs lead cross-check;
  - T-STD transport buffer (TB/MB leak) modelling;
  - full-file CSV beyond the stored cap (would need a re-scan job).

## 10. Open questions (recommended default in bold)

1. Row cap for long files: **100 000 rows per PID, then problem rows only (≤ 20 000)**. The alternative is a re-scan
   export of the whole file (deferred).
2. Offline lead checks switch to the interpolated STC, so counts may change slightly vs old analyses: **yes**.
3. Live inputs: **only the 3 O(1) checks, no live table**. Use Record → analysis for per-PES detail.
4. "Deploy to the lab system": the cluster deployment follows the normal cycle. Updating the monolith on 192.0.2.159
   is a write to a server CLAUDE.md marks read-only: **ask the user for explicit approval and the update procedure
   before doing it**.
5. Audio codecs without frame counting (AC-4, MPEG-H, Opus): **show PTS/STC columns only, no continuity checks, this
   cycle**.

## 11. Ordered task list (one cycle)

### Monolith (`src/streamscope`): coder
1. `timing.py`: add the 13 new `CHECKS` entries (§3.2) with explanations, thresholds as constants, `PES_ROW_CODES`, and
   `TimingDiagnostics.on_record`.
2. `analyzer.py`:
   - add `StcClock`; refactor `_segment_clock`/`graphs`/`_buffer_series` to use it (no output change; test 1 checks it);
   - add `pcr_samples_by_pid`;
   - extend `pes_records` slots and `_pes_bytes` (pkts, flags);
   - in `_pes`: header validation, coded-DTS tracking, `DTS_MISSING`, `PTS_PCR_TIMEBASE`, and the offline skip of the
     lead block;
   - add `PCR_MISSING` in `finish()`.
3. Scanners: `au_log`, absolute offsets (`base`/`fed`), H.264 field parity, MPEG-2 extension update, reorder fields
   (`parse_sps`, `HevcScanner._sps`, `Mpeg2Scanner` low_delay).
4. `bitstreams.py`: `audio_frames()`, `ac3_frame_info()`, and `Ac3Scanner._frame` refactored onto it.
5. `analyzer.py`: `build_pes_table()` (joins, STC, display order, all O checks, caps, statistics, `av` block, zlib
   blob). In `analyze_file`: collect `pes_es_offsets` and `audio_rows`, call `build_pes_table` after `graphs()`, add
   `"pes_table"`, set `analyzer_version` 6.
6. `pestable.py` (`public_result`, `table`); `app.py`: `_pes_table` route before the generic one, and `public_result`
   in the generic route.
7. Unit tests 1-19.

### UI (`static/app.js`, `index.html`): coder
8. `REPORT_TABS` entry, `REPORT_RENDER.pes` / `REPORT_AFTER.pes`, fetch and cache, `pesDerive()`, KPIs, problem
   summary with jump, filters, pager, row classes `row-p1/p2/p3` (CSS in index.html with the existing theme tokens),
   CSV export, and the links from the *PCR & timing* tab.
9. Old-analysis and 404 messages; check that the old report JSON (version 5) renders all other tabs unchanged.

### Containers: coder (code), main session (versions, BASELINE)
10. ts-analysis: api.py branches, openapi.yaml, tests (routes, strip, parity), identity pins, CHANGELOG draft.
11. Main session: version bumps (§7), BASELINE commit, chart bump; then deployer → tester (cluster).

## 12. Acceptance criteria
- For a lab capture: the PES timing tab shows video rows with types and display numbers matching ffprobe `pict_type`
  order. DTS−STC matches the "Buffer delay" graph. Audio rows show frames and duration.
- Each synthetic fault in §8 produces exactly its code, at the right row, with the right priority. Clean streams,
  33-bit wraps and flagged splices produce none.
- `timing_issues` counts equal the per-code counts in `pes_table.pids[*].problems` for the same PID (for `PES_ROW_CODES`).
- `GET /api/analysis/{id}` contains no `blob`. `/pes-table` works for monolith ids and ts-analysis ids, and forwards
  legacy ids through ts-analysis.
- Performance gates in §8 pass. Old analyses and the old web-ui keep working.

Sources: [ATSC A/53 Part 3 (2013) Amendment 1, AVC video transport](https://www.atsc.org/wp-content/uploads/2023/02/A53-Part-3-2013-Amend-1.pdf).
It is used only for the P3 profile notes on `PES_NO_PTS` and `MULTIPLE_AU_PER_PES`, rests on a single source, and was
read as a search snippet because the PDF fetch returned 403. All other rules come from ISO/IEC 13818-1 semantics that
the existing analyzer constants already encode, and from the code at 063cff6.
