# Cycle 21: PQ and Video Inspector alignment, shared frame viewer, Inspector decoding speed and play freeze

Design only (architect, 2026-11-21). Covers user requests 3.3 (alignment precision), 3.4 (frames from the PQ graphs, shared
viewer) and 5 (Inspector decoding speed, JPEG/PNG and reduced/original complexity, first-play freeze). Both runtimes: the
monolith (`src/streamscope`, streamscope 0.15.0) and the containers (`legacy-core`, `web-ui`, `media-inspector`, `media-batch`,
`pq-service`; endpoint owners per `docs/migration-plan.md` Appendix A).

**Boundary with cycle 20** (`docs/design/cycle20-pq-library-ingest-reports.md`): cycle 20 rewrites the PQ page block of `app.js` and
does not touch `pq.align/track/refine`, `media.extract_frame` or the Inspector. Cycle 21 (a) keeps the PQ progress bands
(reference signatures 0-0.25, output 0.25-0.40, alignment 0.40-0.45, scoring 0.45-1.0) that cycle 20 derives its UI phases
from, (b) publishes `streamscope/pq_frames.py` `thumbnail_pair(...)` for cycle 20 reports (section 6.5), and (c) merges its PQ
UI work stream (W4) **after** cycle 20 W2, rebasing onto the rewritten `renderPqResults`/`drawPqChart`.

All numbers below were measured for this design. Bench scripts and synthetic media are in the session scratchpad
(`bench/gen.py`, `align_bench.py`, `pq_err.py`, `proto*.py`, `frame_bench.py`, `proxy_bench.py`, `single.py`); W1 moves the
generator and the scoring harness into `tests/cycle21/`.

---

## 0. Decisions at a glance

| # | Decision | Why (evidence) |
|---|---|---|
| D1 | One shared alignment module **`streamscope/framealign.py`** replaces `alignment.match_sequences` (Inspector) and `pq.global_offset/first_offset/track/refine` (PQ). Both callers keep their entry points and result fields; v2 fields are added | Two aligners today with different features, rules and failure modes (section 1) |
| D2 | New method: active-area crop, two features (normalised 32x18 luma + 16x9 temporal difference), windowed coarse search, optional crop/scale registration, **Viterbi over candidate lags** with a switch penalty, per-pair similarity and margin as confidence, anchors for manual override | Prototype on 12 synthetic cases: exact pairing 83.9 -> 99.9 % (1-frame drop), 69.9 -> 100 % (downscaled output), 95.1 -> 100 % (outage); crop/letterbox fixed except a pathological texture, which is flagged (section 2) |
| D3 | Rate conversion: integer ratios keep today's decimation with phase search; non-integer (25 <-> 29.97) becomes an **opt-in** "allow rate conversion" that pairs each output picture with the nearest-in-time reference picture | Prototype: 25 fps output vs 29.97 reference 100 % exact; today both aligners refuse |
| D4 | PQ results get absolute picture timestamps and field numbers per pair and a monotonic timeline across PTS resets | Measured: after a PTS reset the PQ x-axis (`frames.t`) goes negative and overlaps (section 1.3, F7) |
| D5 | **Shared frame viewer**: the Inspector stage (side by side / split / overlay / difference / butterfly, zoom, labels) becomes a reusable `FrameStage`; the PQ results card gets a viewer under the chart (click the graph, step pairs, jump to worst pictures, open the pair in the Inspector) | User request 3.4; no second rendering code path |
| D6 | One decode service: PQ viewer frames come from the existing frame API (`/api/media/frame`, owner media-inspector), extended with `t=` (timestamp selection), `field=` (bwdif field pictures as PQ scored them), non-TS containers (index v7) and PQ folders as allowed roots. pq-service does not decode frames | Avoids a second frame cache and decoder; numbering is mapped by timestamp, not by index (section 3) |
| D7 | **Play freeze root cause (definite bug)**: `playVideo` starts only from `resume()`, which needs `readyState >= 3` and 0.75 s buffered; with one source, `resume` is called once and then only from `oncanplay`, which does not fire again when `canplay` already fired during the seek. The player stays paused with the pause icon shown; the second press finds the buffer filled. Fix in `app.js` (section 4) | Code path in `app.js:4682-4795`; matches "freezes, stop, play again, plays" |
| D8 | Keep JPEG and PNG, drop the **Image** select: JPEG (original resolution) while moving, automatic lossless PNG of the visible frame after 350 ms idle, in Difference mode and at zoom >= 200 %. Navigation sends exactly today's requests, so speed is unchanged | PNG costs 2.2 MB/frame and +12 ms encode; WebP measured 113 ms (lossy) to 540 ms (lossless) per 1080 frame on the lab CPU: rejected |
| D9 | Keep the playback proxy sizes (they matter on slow links) but rename the select to **Playback quality** with **Original** as default and a stall-triggered suggestion to switch to 720p/540p | Measured link to the lab 18 Mbit/s per connection; 720p proxies of grainy 1080i are 11.5 Mbit/s, so two originals cannot stream remotely, but locally original is fastest (stream copy 0.8 s per 20 s) |
| D10 | Server speed: cache lookup before the decode semaphore; "first frame first" (return the asked frame as soon as it is encoded, finish the window in the background); one keyframe back for closed GOPs; a **persistent sequential decoder session** per (file, stream, deint, format) for forward stepping and frame playback | Measured: window refill 1.48 s per 24 frames on the lab (16 fps ceiling); decode+JPEG alone is 16 ms/frame (60 fps); cache hits already take 2-4 ms |
| D11 | Client speed: parallel prefetch in the direction of travel (up to 4 requests per side in flight, AbortController on direction change) | Measured remote: one JPEG 0.65 s serially, 8 in parallel 1.07 s in total (per-connection throughput bound, RTT 79 ms) |

---

## 1. Current alignment: how it works and how it fails

### 1.1 Inspector auto-align (`alignment.py`, job `align`, owner media-batch)

| Aspect | Behaviour |
|---|---|
| Pictures | Coded frames in display order from `-fps_mode passthrough`, no deinterlacing; count must equal the Inspector index count, else refused |
| Feature | 48x27 grey thumbnail of the central 90 % x 80 % (`crop`, `scale flags=area`), mean removed, unit norm; frames with norm <= 80 (flat/black) are invalid |
| Search | Exhaustive over lags `-max..+max`, `max = min(search_s * fps, shortest - 4 s)`, `search_s` 1-120 (default 60); first `MAX_FRAMES` = 18000 pictures only (10 min at 30 fps) |
| Score | Anchors every `fps/4` frames of A; mean of the top 90 % cosine similarities |
| Reliability | best >= 0.85, separation from the best lag more than 1 s away >= 0.025, at least 2 of 3 moving windows confirm within +-1 frame with similarity >= 0.8 |
| Rates | Must be equal within 0.01 fps, otherwise refused ("use manual offsets") |
| Output | One constant offset (`offset_frames`, `offset_seconds`) applied to A or B; no drops/dups, no per-frame map |
| PTS discontinuities | Uses index `t` (rebased per segment), but the offset is one constant |
| Audio | Not used |
| Cache | `cache/alignment/<file key>-fingerprint-v2.npy` |

### 1.2 PQ alignment (`pq.py`, owner pq-service)

| Aspect | Behaviour |
|---|---|
| Pictures | Decoded pictures after `bwdif=mode=send_field` when interlaced (field rate), `showinfo` timestamps |
| Feature | Same 48x27 crop thumbnail; 24x13 pooled version for the exhaustive search |
| Coarse | `first_offset`: first 10 s output window whose best lag over the whole reference reaches similarity >= 0.85 and separation >= 0.02 (`global_offset`, up to 2400 anchors) |
| Fine | `track`: 2 s windows every 0.5 s, candidates +-1 s around the current lag, switch when the current lag mismatches 3x more than the best; wide re-search when nothing nearby matches; `refine`: +-2 lags per constant segment |
| Rates | Lower rate is the grid; the other must be an integer multiple <= 4 (phase chosen by content); otherwise refused |
| Manual | `manual_offset_s` restricts the coarse search to +-1 s around it |
| Output | Per-picture pairs (`ref_frames`, `dis_frames`), events (missing/repeated), `offset_s`, similarity, separation |

### 1.3 Measured failure modes (synthetic, ground truth known)

Reference: 60 s, 29.97p, 1798 pictures, 640x360 (mandelbrot zoom 0-20 s, black 20-22 s, colour bars 22-26 s, cellular "life"
26-42 s, rule-110 scrolling automaton 42-60 s, light temporal grain). Outputs are re-encodes with an exact mapping
output picture -> reference picture. "Exact" = share of output pictures paired with the right reference picture. Times include
decoding on an 8-core Apple laptop (`DECODE_THREADS` 2).

| Case | Inspector (`alignment.py`) | PQ (`pq.align`) exact | PQ failure |
|---|---|---|---|
| off37: +37 frames, CRF 28 | -37, reliable | 100 % | - |
| dropdup: start +10, 5 dropped @300, 3 repeated @1200, 1 dropped @1500 | -13 (no single answer), refused | **83.9 %** | 1-frame drop at 1500 missed: 285 pictures off by one |
| fps25: 29.97 -> 25 conversion | refused (rates) | refused (not integer multiple) | no result |
| half15: every 2nd picture (14.985 fps) | refused (rates) | 100 % | - |
| res270: +12, downscaled to 480x270 | -10 (**wrong by 2**), refused | **69.9 %** | false "2 repeated" event at 1249, 536 pictures off by 2 |
| crop: +5, 10 % crop and upscale | -18 (wrong), refused | **67.4 %** | zoom content: first 576 pictures off by 18, false "9 repeated" events |
| letterbox: +5, 640x270 in 640x360 | -5 correct, refused | **0 %** (similarity 0.85 accepted) | constant 18-frame error, **scored silently** |
| colour: +20, brightness/contrast/saturation | -20, reliable | 100 % | - |
| crf40: +50, heavy compression | -50 correct, refused | 100 % | - |
| interlaced: +15, field-coded TFF | -15, reliable | 100 % | - |
| static: 7 s mostly black/bars | wrong, refused | 100 % | - |
| outage: 3 s missing + encoder restart (PTS reset) | -90 (majority) correct, refused | **95.1 %** | 83 pictures off by 24 after the gap, split into two events; event times and chart `t` negative after the reset |

Findings:

* **F1 (PQ, silent errors)**: letterbox (0 %), crop (67 %) and downscaled output (70 %) produce wrong pairs with no warning;
  VMAF on wrong pairs looks like a quality problem. Cause: the centre-crop thumbnail is not scale-invariant, and slow zooms
  make a scaled picture match a later frame.
* **F2 (PQ, 1-frame events)**: `track` needs 3x relative evidence inside 2 s windows; a single dropped picture on smooth or
  scrolling content is missed and the whole rest of the file is off by one.
* **F3 (PQ, false events)**: on aliased/downscaled content `track` switches lags without a cost for switching.
* **F4 (PQ, outages)**: re-synchronisation after a gap takes ~2.7 s and splits into two events.
* **F5 (Inspector, constant offset only)**: drops/dups and outages cannot be represented; the reliability gate is correct to
  refuse wrong answers but also refuses 4 of 7 correct ones (crf40, letterbox, outage, dropdup majority).
* **F6 (both, rates)**: any non-integer rate ratio is refused; the Inspector also refuses integer ratios.
* **F7 (PQ, timeline)**: `frames.t = times - times[0]` is not monotonic across a PTS reset (measured outage clip: PTS 31.39 s at
  picture 599, 2.80 s at picture 600), so the chart and CSV place the second part at negative times.
* **F8 (both, audio)**: audio is never used; black/static stretches can only inherit the neighbouring offset.
* **F9 (cost)**: each PQ job decodes the reference again for fingerprints (12 outputs = 12 reference decodes).

---

## 2. New shared alignment (`streamscope/framealign.py`)

### 2.1 Pipeline

1. **Signatures** (one decode per file, cached): grey 160x90 pictures with `showinfo` timestamps. Deinterlace policy is the
   caller's: PQ keeps `bwdif=mode=send_field` (field rate, as scored); the Inspector uses coded frames (its numbering). A
   **monotonic timeline** is built like the Inspector index: a new segment starts when the step is <= 0 or > 2 s, and each
   segment is rebased after the previous one (fixes F7). Cached as `cache/align/<file key>-sig-v3.npz` (file key includes
   size, mtime, decoder revision, deinterlace mode).
2. **Active area**: per file, rows/columns whose maximum luma over ~300 sampled pictures exceeds black + 24 are kept
   (removes letterbox/pillarbox bars on either side).
3. **Features** on the active area: spatial `S` = 32x18 area-scaled luma, mean removed, unit norm (gain/offset invariant);
   temporal `T` = 16x9 |difference to the previous picture|, unit norm (motion pattern, robust to colour and scale); pictures
   with luma energy below threshold are "flat". Pair similarity = 0.6 S + 0.4 T (T only where both sides move).
4. **Rate grid**: equal rates -> index grid; integer ratio <= 4 -> decimate the faster side with **phase search** (as today,
   phase chosen by mean similarity); other ratios only with `allow_rate_conversion`: the reference features are resampled to
   the output time grid (nearest picture) with a sub-frame phase search in 1/4-picture steps. Prototype: 25 fps output 100 %
   exact; the 14.985 fps case without phase search was 0 % exact / 100 % within one picture, which is why the phase search is
   kept.
5. **Coarse**: 10 s output windows with 50 % overlap. The first window (and any window after a loss of match) is searched over
   the whole reference: the 1-D activity signal (mean |difference|) is cross-correlated by FFT (O(N log N)) to pick the top 10
   candidate lags, each verified with `S` on anchors (as `global_offset`, max 2400 anchors). Other windows search
   +-60 s around the previous window's lag. Each window yields (lag, similarity, separation).
6. **Registration** (only when the best window similarity < 0.9): grid search of reference crop scale 0.70-1.00 (step 0.02)
   and centre shift (+-5 %) on 48x27 pictures at the coarse lag; features of the reference are recomputed inside that crop.
   Prototype: crop case pair similarity 0.26 -> 0.79, scale found 0.90 (true 0.90). Reported as
   `alignment.registration {scale, dx, dy, score}` and shown in the PQ details ("output is a 90 % crop of the reference").
   PQ scoring itself is not changed by registration (compare settings keep the DAR rule); the warning says pictures are
   compared uncropped.
7. **Fine (Viterbi)**: states = union of window lags +-6; cost per picture and lag = 1 - similarity (outside the reference:
   fixed 3.0); transition cost 1.5 + 0.02 |lag change|. The global optimum places drop/dup/jump points exactly and does not
   switch on short noise (fixes F2, F3, F4). Complexity O(N x L): 180 000 pictures (1 h at 50 fps) x ~40 states in about 2 s
   (numpy over states, Python loop over pictures; move the loop to `numpy` cumulative form if profiling demands).
8. **Confidence**: per pair the similarity and the margin to the best other lag; a pair is `ambiguous` when the margin is
   < 0.01 (flat, static, repeated content) and `low` when similarity < 0.8. Per segment: median similarity and ambiguous
   share. Global: `high` (median >= 0.9, coarse separation >= 0.05, low pairs <= 1 %), `medium`, `low`. PQ marks low pairs
   in the chart (grey band) and excludes nothing silently; the Inspector shows confidence before Apply.
9. **Multi-scale refinement**: segments with `low` confidence are re-scored with 64x36 features (second decode of only those
   ranges at 320x180). Not prototyped; the residual failure below is its target.
10. **Manual override**: `anchors: [{output_frame, reference_frame}]` (or the existing `manual_offset_s`). Anchors pin the
    Viterbi path (cost 0 at the anchored lag, +inf elsewhere at that picture); segments between anchors are re-aligned.
11. **Audio hint (phase 2, optional)**: if the coarse step has separation < 0.02 (static/black openings), RMS envelopes at
    100 Hz of the first audio stream of each programme (`-ac 1 -ar 8000`, numpy) are cross-correlated and their best lag is
    added as a candidate. Audio never decides alone (A/V sync of the output may differ); its lag is reported as
    `audio_offset_s`. Not measured (the synthetic set has no audio).

### 2.2 Prototype results (same 12 cases)

| Case | Today PQ exact | New exact | New: notes |
|---|---|---|---|
| off37 / colour / static | 100 / 100 / 100 | 100 / 100 / 100 | - |
| dropdup | 83.9 | **99.9** | 3 lag changes found at the true positions (2 pictures around the triple repeat differ, both visually identical repeats) |
| res270 | 69.9 | **100** | no false event |
| outage | 95.1 | **100** | one jump event at the true position |
| crf40 | 100 | 98.8 | 2 spurious changes in the scrolling segment; flagged `low` (similarity 0.87 median) |
| crop | 67.4 | 70.0 (100 % outside the scrolling segment) | registration 0.90 found; remaining error only in the 1-pixel scrolling automaton, similarity 0.56-0.67 -> `low`, not silent |
| letterbox | 0 | 70.7 (100 % outside the scrolling segment) | same residual, flagged `low` |
| interlaced | 100 | 69.9 (prototype used `send_frame`) | the design keeps PQ's field-rate + phase method, which scores 100 % |
| fps25 | refused | **100** | opt-in rate conversion |

Prototype runtime (features + alignment, excluding the cached reference): 0.3-1.4 s per 60 s output; today PQ 1.8-4.6 s,
Inspector 1.5-3 s. Acceptance for the implementation (W1): >= 99.5 % exact on off37, dropdup, res270, colour, crf40,
interlaced, static, outage, fps25 (opt-in), half15; crop and letterbox >= 99 % outside the scrolling segment and every wrong
pair of the scrolling segment flagged `low`; zero wrong pairs reported with `high` confidence in any case.

### 2.2a Fix after W1: clean periodic content one picture off before a drop

Symptom: ffmpeg `testsrc2` with one dropped picture: every pair before the drop one picture off (VMAF 30-50). Root cause:
similarity saturates on clean, regularly moving content (test patterns, moving bars, pans): the right lag scores 0.99999
and the neighbouring lag 0.9996, so the Viterbi cost `1 - similarity` differs by ~3e-4 per picture and 300 pictures
(0.1) never pay the 1.5 switch penalty; the "undo weak switches" rule also undid any switch whose mismatch was within
an absolute 2e-3, and could never correct the first segment. The pairs were only reported `ambiguous` (absolute margin
< 0.01), so the error looked like a content problem. Fix (`framealign._normalised_cost`, `_prune_weak_switches`):

* Viterbi cost = (1 - similarity) / (running median of the output's picture-to-picture mismatch + running median of the
  best lag's mismatch), capped at 3: a one-picture offset costs ~1 per picture on any moving content; static content
  (step ~ noise) stays equal for all lags. Phases and registration are still compared on the absolute mismatch.
* Weak-switch merge is relative on that cost (no absolute slack), weakest segment first, tests both neighbours (the
  first segment too); when two segments are mutually weak the lag with the lower total over both wins.
* Ambiguous = another lag within 1.2x + 0.02 of the chosen normalised cost at that picture, or within 1.3x + 0.05 on
  the +-7-picture mean inside the segment (weak, biased evidence such as a low-detail sub-pixel pan).
* Registration also tries the window nearest the median similarity (the crop case failed on some noise realisations
  of `gen_media.py` because only the best and the two poorest windows were tried).

New cases (`gen_media.generate_periodic`, 20 s 29.97p): testsrc2, testsrc, smptebars scrolling 1.3 px/picture, a 2 px/picture
pan over a mandelbrot still; variants drop1 (picture 300), dup1, multidrop (150/300/450), off7drop1. Exact pairs
before -> after: testsrc2 100/100/49.9/57.8 -> 100 all; testsrc 50.1/50.2/25.0/57.8 -> 100 all; bars 49.9/50.2/25.0/57.8
-> 100 all, events at the true positions; pan 49.8/50.3/25.0/57.7 -> 100/49.9/74.8/57.7 with every wrong pair flagged
ambiguous (0.1 px per picture in the 32x18 feature on a low-detail half: truly ambiguous) and no event at a wrong
position. The 12 original cases keep their accuracy (crop 0 -> 100 on the media set where registration had failed).

### 2.3 Module contract

```python
# streamscope/framealign.py
def signatures(path: Path, stream: int, *, mode: str,            # "pq" (bwdif send_field when interlaced) | "coded"
               scan: dict | None, max_seconds: float | None, cache_dir: Path | None,
               progress: Callable[[float], None]) -> Signatures
def align(ref: Signatures, out: Signatures, *, manual_offset_s: float | None = None,
          anchors: list[tuple[int, int]] | None = None, search_s: float | None = None,
          allow_rate_conversion: bool = False) -> Alignment       # dataclass, .to_json()
```

`Alignment` JSON (version 2) keeps every v1 key of `pq.align` (`rate, ref_step, dis_step, phase, lag, similarity,
separation, manual, offset_s, events, outside_reference, ref_frames, dis_frames`) and adds `version: 2, method,
confidence, registration, segments[{out_from, out_to, lag, kind, similarity, ambiguous_pct}], low_pairs,
rate_conversion, audio_offset_s`. Event kinds: `missing`, `repeated`, `jump` (outage), `discontinuity` (PTS reset, no lag
change), `unmatched` (output content not in the reference). PQ `frames` adds `similarity`, `ref_pts`, `out_pts` (absolute
`pts_time`), `ref_field`, `out_field` (0/1, null for progressive) and `t` becomes the monotonic timeline; CSV adds
`alignment_similarity`.

Inspector job result (`POST /api/media/align`) keeps `reliable, reason, offset_frames, offset_seconds, similarity, separation,
confirmations, overlap_frames, fps, a_frames, b_frames, a, b, as, bs` and adds `version: 2, confidence, segments, events,
map` (run-length `[[b_from, b_to, offset_frames], ...]`). New request fields: `allow_rate_conversion` (bool, default false),
`anchors` (optional). `reliable` becomes `confidence == "high"` for the dominant segment, so the existing UI keeps working.

---

## 3. Shared frame viewer and frame API (request 3.4)

### 3.1 UX

PQ results card (`#pq-result`), under the chart:

```
 [VMAF][VMAF NEG][PSNR-Y][SSIM][MS-SSIM]                         chart, click = select pair, vertical cursor
 ┌ Frame viewer ─────────────────────────────────────────────────────────────────────────────────┐
 │ Output: [encode-3500k.mp4 v]  [Side by side][Split][Overlay][Difference x4][Butterfly]  Zoom [Fit v] │
 │ ┌──────────── Reference #4512 (00:02:30.40) ───────┬────────── Output #4498 (00:02:30.40) ──────┐ │
 │ │                                                  │                                            │ │
 │ └──────────────────────────────────────────────────┴────────────────────────────────────────────┘ │
 │ ‹ prev pair  › next pair   VMAF 61.2 · PSNR-Y 33.1 dB · SSIM 0.941 · match 0.98 (high)            │
 │ Worst: [41.0 @ 01:12.3] [44.7 @ 02:30.4] [48.2 @ 03:01.0] ...      [Open in Video Inspector]       │
 └───────────────────────────────────────────────────────────────────────────────────────────────┘
```

* Click anywhere on the chart: nearest pair of the output under the pointer (or the output chosen in the viewer select when
  several are overlaid). Arrow keys step pairs while the viewer has focus; `[`/`]` previous/next worst.
* Worst list: local minima of the current metric, at least 1 s apart, 12 lowest; chips move the cursor.
* Pictures: **original resolution**, deinterlaced exactly as PQ scored them (field pictures for interlaced sources); the
  output is drawn scaled to the reference size by the canvas for the overlay modes (same as the Inspector today). The
  "As scored" view (bicubic to the compare size, limited range, matrix conversion) is phase 2 (question 4).
* Lossless policy as the Inspector (section 5.2): JPEG while stepping, PNG after 350 ms idle and in Difference mode.
* "Open in Video Inspector": loads A = reference, B = output, sets B's offset from the local pair (`out - ref` at the selected
  pair, in coded frames), selects the frame, keeps deinterlace off/auto as the source requires.
* Pairs with `low` alignment confidence show a grey band on the chart and a "low match" badge in the viewer.

Video Inspector keeps its layout; its stage code becomes `FrameStage` (section 3.3), and the alignment dialog shows the v2
result: confidence, a small lag-over-time chart with events, **Apply constant offset** (default) and **Follow per-frame map**
(the offset of B then follows `map` while stepping/playing frame by frame; proxy playback keeps the constant offset of the
current segment).

### 3.2 Frame API changes (owner media-inspector; same code in the monolith)

| Endpoint | Change | Compatibility |
|---|---|---|
| `GET /api/media/frame` | new optional `t=<pts_time s>` (alternative to `n`; nearest indexed picture within half a picture, else 400 `no picture at t`), `field=0|1` (with a deinterlacer: returns the first/second `send_field` output of that frame, i.e. the PQ field picture); `X-Frame-Info` adds `pts_time`, `field` | old queries unchanged; PNG pixel-identical for existing `n` queries (cycle 4 gate) |
| `GET /api/media/index` | index v7: works for MP4/MOV/MXF/MKV/Y4M (uses `pts_time`/`best_effort_timestamp_time`, records `time_base`; TS keeps the 90 kHz path and byte slices); non-TS decoding seeks with input `-ss` (container index) and selects by PTS | clients send `index=<version>` already; v6 caches are rebuilt on demand |
| `resolve_media` (monolith `monitor.py:2215`, media-inspector `Files`) | also accepts files under the PQ roots (`pq_dir/references`, `pq_dir/outputs`) with `pq_jobs.VIDEO_EXTENSIONS` for info/index/frame/metrics (read only) | containers: `MI_MEDIA_ROOTS` gains the PQ subPath of `si-media` (chart value) |

No pq-service endpoint decodes frames. The UI maps a PQ pair to frame requests by `path` + `stream` + `t=ref_pts|out_pts` +
`field` from the job result. Results from before cycle 21 (no `ref_pts`) use `t = index.t[0] + frames.ref_t` (nearest
picture, labelled "approximate (comparison made before v1.1)").

### 3.3 Front-end structure (`app.js`)

* `FrameStage` (new object, extracted from `Insp.render`, `divider`, `fit`, `setMode`, `renderBadges` and the split/zoom
  pointer handlers): constructed with a root element; draws two `ImageBitmap`/canvas/video sources in modes `a, b, sbs,
  split, overlay, diff, butterfly`; owns zoom, split, opacity, gain. Queries elements inside its root by class, so two
  instances do not collide on ids.
* `FrameSource` helpers: `fetchFrame(spec)` with an LRU bitmap cache (today's `Insp.fetchFrame/loadFrame`), lossless upgrade,
  directional parallel prefetch (section 5.3). Shared by Inspector and PQ viewer.
* `Insp` keeps sources, offsets, GOP maps, proxies and playback, and delegates drawing to `Insp.stage = new FrameStage(...)`.
* `PqViewer` (new): pair selection, worst list, chart cursor, uses its own `FrameStage` in `#pq-viewer`.

### 3.4 Why not alternatives

| Option | Rejected because |
|---|---|
| pq-service decodes frames itself (`/api/pq/jobs/{id}/frame`) | second decoder, cache and affinity logic; media-inspector already has both |
| Map PQ native picture numbers to Inspector index numbers | numbering differs (field rate, leading pictures, PTS segments); timestamps are unambiguous |
| Browser-side decoding (WebCodecs on remuxed GOPs) | no deinterlacer in the browser, codec support varies (MPEG-2 unsupported), large rework |

---

## 4. First-play freeze: root cause and fix

### 4.1 Mechanism (`app.js`, `Insp.play` 4548, `playVideo` 4682-4795)

1. `play()` awaits `ensureProxies()` (POST per side). If all proxies are complete it calls `playVideo()`.
2. `playVideo()` sets `src`, waits for `loadedmetadata`, seeks, waits for `seeked`, then calls `resume()` **once**.
3. `resume()` returns without playing unless every side has `readyState >= 3` **and** at least `min(0.75 s, rest)` buffered
   ahead.
4. Further attempts come only from `video.oncanplay = resume` (set after the seek) and, **in paired A+B mode only**, from the
   `requestAnimationFrame` loop. With one source the loop never calls `resume()`.
5. `canplay` fires when `readyState` rises to `HAVE_FUTURE_DATA`
   (https://html.spec.whatwg.org/multipage/media.html#ready-states; single source, well-known behaviour). After the seek it
   usually fired before the handler was attached, or it fired while less than 0.75 s was buffered; later buffering raises
   `readyState` to 4 and fires `canplaythrough`/`progress`, not `canplay`. Nothing calls `resume()` again: the button shows
   pause, the picture does not move.
6. Stop (`stop()`) pauses and re-seeks the frame view; the browser keeps the buffered data, so the second `play()` passes the
   0.75 s check at once and plays. This is exactly the reported behaviour.

Contributing (also fixed): (a) when proxies are not built yet, the first press silently plays **frame by frame**, measured at
~1.5 fps on the remote link (looks frozen) while the proxy builds; a later press finds the proxy and plays smoothly; (b) in A+B
mode on a slow link, `onwaiting` pauses both and the 700 ms re-sync loop re-seeks both, which restarts buffering; (c) the
decode semaphore is taken before the per-file lock (section 5.1), so prefetch of A can block B.

### 4.2 Fix

* `resume()` is also called from `progress`, `canplaythrough` and `loadeddata`, and from the rAF loop in single-source mode
  while `playing && paused`.
* Buffer rule: play when `readyState === 4` or buffered ahead >= 0.75 s (whichever first); a watchdog starts playback after
  3 s at `readyState >= 3` regardless; while waiting the stage shows "Buffering… 0.4 s of 0.75 s".
* Proxy not ready: the play button shows progress ("Preparing playback 37 %"), playback starts automatically when the proxy
  completes (unless stopped); a link "Play frame by frame now" keeps the old fallback. Frame-by-frame playback uses the
  parallel prefetch (5.3).
* A+B re-sync: only after 1.5 s without a matched pair while both are playing, and never while either side is below
  `readyState 3`.
* Unit test (offline, jsdom-free): extract the start/resume state machine into `PlayGate` (pure function of events and
  readyStates) and test the sequences "canplay before handler", "canplay with 0.3 s buffered then canplaythrough", "stall
  mid-play", "proxy completes during wait".

---

## 5. Inspector decoding speed (request 5)

### 5.1 Measured baseline

Server side, `media.extract_frame` called directly (local: 8-core Apple laptop, `DECODE_THREADS` 2,
`DECODE_CONCURRENCY` 2). Lab: 20 CPUs (`DECODE_THREADS` 5, `DECODE_CONCURRENCY` 4), `sourceHD05withoutFF.ts`
(1920x1080i29.97 H.264, ~50 Mbit/s, GOP 15), `deint=auto`, measured with `curl` on the lab host (GETs only).

| Measurement | Lab | Local 1080p H.264 (GOP 60) | Local 1080i MPEG-2 (GOP 12) |
|---|---|---|---|
| Cold frame, JPEG (window of 24 decoded) | **1.48 s** | 0.67 s p50 | 0.37 s |
| Cold frame, PNG (window of 12) | - | 0.73 s p50 | 0.38 s |
| Single frame without window (`cache_dir=None`), JPEG | - | 0.49-0.67 s | 0.16-0.19 s |
| Cache hit (server) | **2-4 ms** (JPEG and PNG) | 2.5-3.3 ms | 2.4-2.9 ms |
| Forward stepping throughput, JPEG (server) | ~16 fps (24 per 1.48 s) | 31 fps | 49 fps |
| Forward stepping throughput, PNG (server) | - | 15 fps | 26 fps |
| Backward stepping p95 | - | 0.69 s (JPEG) / 0.85 s (PNG) | 0.35 / 0.40 s |
| Bytes per frame JPEG q2 4:4:4 / PNG level 1 | 331 KB / 1.82 MB (remote run) | 519 KB / 2.95 MB | 372 KB / 2.39 MB |
| JPEG q2 4:4:4 fidelity vs PNG | - | PSNR 44.4 dB | 45.1 dB |

Cost split per 1080 picture (48 consecutive pictures, best of 2-3 runs):

| Stage | Lab 1080i H.264 + bwdif | Local 1080p H.264 | Local 1080i MPEG-2 |
|---|---|---|---|
| Decode (+bwdif on lab) | 10 ms | 5.0 ms | 2.0 ms |
| + RGB convert | - | 6.6 ms | 4.1 ms |
| + JPEG q2 4:4:4 (current) | 16 ms | 7.6 ms | 5.1 ms |
| + JPEG q3 4:2:0 | 12 ms (198 KB) | 5.4 ms | 3.1 ms |
| + PNG level 1 (current) | 22 ms | 17.1 ms | 12.9 ms |
| + PNG level 0 | - | 7.8 ms (~6 MB) | 6.1 ms |
| + WebP lossless (z0) | **540 ms** (1.37 MB) | n/a (no libwebp locally) | n/a |
| + WebP q90 | **113 ms** (194 KB) | n/a | n/a |

Remote client (this workstation to the lab, RTT 79 ms):

| Measurement | Value |
|---|---|
| Cached JPEG frame, one request | 0.59-0.68 s (TTFB 0.17 s, ~0.6 MB/s) |
| 60 consecutive JPEG frames (cold start) | p50 0.66 s, p95 1.16 s, 1.3 fps |
| 60 consecutive PNG frames | p50 1.02 s, p95 2.46 s, max 7.6 s, 0.8 fps |
| 8 cached JPEG frames in parallel | 1.07 s wall for all 8 (5x serial throughput) |
| One large transfer (30 MB Range) | 2.3 MB/s (18 Mbit/s) |
| Lab proxies (from cache metadata) | 720p of 1080i: 4.9-11.5 Mbit/s; original-dimension transcode: 16.8 Mbit/s |

Proxy build (local, 20 s clips): 1080p H.264 progressive original = **stream copy 0.8 s** (29.5 MB); 720p 3.7 s; 540p 2.8 s.
1080i MPEG-2 original = x264 CRF 16 10.6 s (80 MB); 720p 3.9 s (16.5 MB); 540p 2.3 s (8.7 MB).

Conclusions:

* Encoding is not the bottleneck: JPEG adds 2.6-6 ms per picture; the server cost is the **GOP prefix decoded for every
  window** (decoding starts two keyframes back) plus process start, slice copy and writing 24 files. The window refill
  (1.48 s on the lab) is paid every 24 pictures when moving forward.
* Remote, the **network** dominates: a cached frame takes 0.65 s, a PNG 1 s or more. One request at a time per side
  (today's prefetch awaits each step) wastes the link; parallel requests multiply throughput.
* The two selects are partly redundant: stepping is already original resolution (the "reduced" sizes are only the playback
  proxy). PNG is 5-6x larger than JPEG and twice as slow to encode; WebP is much slower on the lab CPU.
* Original-size proxies are the fastest to build for progressive H.264 (stream copy) but too large to stream two at once
  over the measured remote link; reduced proxies must stay available.

### 5.2 Image format: one automatic policy (UI)

* Remove the **Image** select (`#fmt`). Moving (step, scrub, frame playback): JPEG q2 4:4:4 at original resolution (today's
  default, identical requests). Settled on a frame for 350 ms, or Difference mode, or zoom >= 200 %: the visible frame(s)
  are re-requested as PNG and swapped in place; the request is aborted when the user moves. Info panel shows "JPEG" or
  "lossless". A setting "Lossless when paused" (default on) lives in the Labels/zoom row.
* Save A/B stays PNG; "Save view" unchanged; PSNR/SSIM unaffected (server side).
* PNG upgrade requests are single-frame (`win=1`, section 5.4) so they do not decode 12 pictures.

### 5.3 Client prefetch (UI)

* Direction-aware: after `go(n)`, keep up to 4 requests in flight per side for `n+1..n+8` (or `n-1..n-8` when stepping back),
  ordered nearest first; abort with `AbortController` when the direction or position changes by more than 8.
* Frame playback (`playFrames`) consumes from the prefetch queue and adapts its rate to the measured delivery (shows
  "frame playback 6.2 fps").
* Bitmap cache limit stays 80 frames / 96 MiB.
* Target: remote frame-by-frame >= 6 fps per side (measured parallel delivery 7.5 frames/s for one side).

### 5.4 Server (media.py, app.py)

1. **Cache before semaphore**: `_frame` looks up `media.cached_frame(...)` without `DECODE_SLOTS`; only misses take a slot,
   and the slot is taken **inside** the per-file lock, so waiting prefetches no longer hold all slots.
2. **First frame first**: the window decode streams `image2pipe` to stdout (JPEG split on SOI/EOI, PNG on IEND) and
   `showinfo` lines from stderr; the handler returns the asked picture as soon as it is complete, a background thread
   finishes the window into the cache. Optional `win=1` query for single-picture decode (PNG upgrades).
3. **One keyframe back** when the keyframe is a closed entry (`access` in IDR/BLA/I(closed)); two keyframes back otherwise
   (open GOPs need the previous GOP for leading pictures).
4. **Sequential session**: when a miss is at `last_returned + 1..+48` for the same (file, stream, deint, parity, format), the
   server keeps one ffmpeg process decoding forward from the current position into the cache and an in-memory ring of 64
   pictures; backpressure stops it 48 pictures ahead of the last request; idle sessions end after 20 s; at most
   `DECODE_CONCURRENCY` sessions. Same filter chain as the window decode, so output is pixel-identical (checked by
   `showinfo` checksums in tests). Media-inspector affinity already routes a (path, stream) to one replica, so sessions work
   in the cluster without changes to the gateway.
5. Proxy: unchanged keys and encoder settings (key compatibility with legacy-core and media-inspector 1.0.x).

### 5.5 Playback quality select

`#proxy-width` becomes "Playback quality": **Original** (default; stream copy where possible), **720p**, **540p for slow
links**. When playback buffers twice within 30 s, a toast offers the next smaller size with the measured delivery rate
("the link delivers 14 Mbit/s, original A+B needs 34"). The choice is remembered in `localStorage` (`si-insp-quality`).

### 5.6 Targets (before -> after)

| Metric | Before (measured) | Target |
|---|---|---|
| First press of Play with ready proxies | freezes until Stop/Play (single source) | starts within 1 s of 0.75 s buffered, 20/20 attempts |
| Lab cold frame, JPEG, 1080i GOP 15 | 1.48 s | <= 0.6 s |
| Local cold frame, 1080p GOP 60 | 0.67 s | <= 0.4 s |
| Lab forward stepping, server | ~16 fps | >= 50 fps |
| Remote frame-by-frame per side | 1.3-1.5 fps | >= 6 fps |
| Cache hit, server | 2-4 ms | unchanged (<= 5 ms) |
| PNG while moving | 0.8 fps remote | not requested while moving; lossless 1-2 s after stopping remotely |
| Pixel identity of `n` frames (cycle 4 gate) | identical | identical |

---

## 6. Work streams, file ownership, ordering

UI identifiers touched (for ordering with the Admin, Health, PQ library (cycle 20), live-stream reports and E2E audit designs):

* `index.html`: Inspector section toolbar (`#mode-bar`, `#split-ctl`, `#opacity-ctl`, `#gain-ctl`, `#zoom`, **`#fmt` removed**,
  `#proxy-width` relabelled, `#align-btn`), stage (`#stage-wrap`, `#stage`, `#stage-msg`, `#badge-a/b` get classes for
  `FrameStage`), `#align-dialog` content (lines ~1080-1262); PQ result section `#pq-result` (~1045-1062) gains `#pq-viewer`
  after `#pq-legend`.
* `app.js`: `const Insp` (3895-4870): `fetchFrame`, `loadFrame`, `go`, `render`, `divider`, `fit`, `setMode`, `renderBadges`,
  `renderInfo`, `play`, `ensureProxies`, `pollProxies`, `playVideo`, `playFrames`, `stop`; bindings 4872-5040 (`#fmt`
  removed, `#proxy-width`, `#align-run`, `#align-apply`, keyboard); new `FrameStage`, `FrameSource`, `PlayGate`, `PqViewer`;
  PQ block: `drawPqChart` (cursor, click, low-confidence bands), `renderPqResults` (viewer mount, alignment v2 text),
  `#pq-chart` listeners.
* `styles.css`: `.stage-wrap`, `.fbadge`, new `.frame-viewer`, `.pq-viewer`, `.worst-chips`, `.align-track`; dark tokens per
  `docs/ui-theme.md` (the stage stays an always-dark surface).

| Stream | Scope | Files | Depends on |
|---|---|---|---|
| **W1 alignment core** | `framealign.py`; PQ uses it (`fingerprints` -> `signatures`, `align` wrapper, `run` result v2, progress bands unchanged); Inspector job uses it (`alignment.align` wrapper); request validation | `src/streamscope/framealign.py` (new), `pq.py`, `alignment.py`, `pq_jobs.py` (`allow_rate_conversion`, `anchors`, CSV column), `app.py` (align POST fields), `tests/cycle21/test_framealign.py`, `tests/cycle21/gen_media.py` | - |
| **W2 frame API + speed** | index v7, `t`/`field`/`win`, PQ roots, cache-before-semaphore, first-frame-first, closed-GOP seek, sequential sessions; `pq_frames.py` `thumbnail_pair` for cycle 20 | `media.py`, `app.py` (`_frame`), `monitor.py` (`resolve_media` only), `src/streamscope/pq_frames.py` (new), `tests/cycle21/test_frames.py` | - |
| **W3 Inspector UI** | `FrameStage`, `FrameSource`, `PlayGate` + play fix, image policy, prefetch, playback quality, alignment dialog v2 | `index.html` (Inspector parts), `app.js` (Insp + bindings), `styles.css` | W2 API contract (works against old API with `t`/`field` unused) |
| **W4 PQ viewer UI** | `PqViewer`, chart click/cursor/worst, low-confidence bands, open-in-Inspector | `index.html` (`#pq-result`), `app.js` (PQ block), `styles.css` | W3 (`FrameStage`), W1 result fields (degrades for v1), **cycle 20 W2 merged** |
| **W5 containers** | new baseline commit for media-inspector, media-batch, pq-service; update media-inspector `test_identity.py` digests and copied `ProxyManager.request` check; `MI_MEDIA_ROOTS` + PQ subPath; web-ui and legacy-core images | `services/{media-inspector,media-batch,pq-service,web-ui,legacy-core}/*`, `deploy/{media-inspector,media-batch,pq-service,web-ui,legacy-core}/*` | W1-W4 merged |

W1 and W2 run in parallel (disjoint files except `app.py`: W1 only the `/api/media/align` branch, W2 only `_frame`; the main
session merges). W3 after W2's API is fixed; W4 after W3 and cycle 20 W2. `pq.py` is also edited by cycle 20 W8 (optional
`.yuv` input): W1 merges first.

### 6.1 Versions

| Component | From | To | Change |
|---|---|---|---|
| streamscope (monolith, `pyproject.toml`) | 0.15.0 | 0.16.0 | all of the above |
| legacy-core image | 0.15.0 | 0.16.0 | monolith 0.16.0 |
| web-ui | 1.2.0 | 1.3.0 | static files byte-identical to `src/streamscope/static` |
| media-inspector | 1.0.2 | 1.1.0 | baseline bump; frame API additions; sessions; roots (chart minor bump, `MI_MEDIA_ROOTS`) |
| media-batch | 1.0.1 | 1.1.0 | baseline bump; align v2 fields and request options |
| pq-service | 1.0.0 | 1.1.0 | baseline bump; result v2, override, rate conversion; same constraints pin as media-batch |

Compatibility rules: every v1 response key keeps its meaning; new request fields are optional; a 1.0.x UI against 1.1.0
services works (it ignores new fields); a 1.3.0 UI against 1.0.x services shows the viewer with approximate timestamps and
hides the per-frame map (feature-detects `alignment.version`). Proxy and frame-cache keys are unchanged; signature caches use
a new name (`sig-v3`), so old `fingerprint-v2` files are simply unused. Rollback = previous image tags; PQ results written
by 1.1.0 stay readable by 1.0.0 (extra keys ignored).

### 6.2 Cycle 20 interface

`streamscope/pq_frames.py`: `thumbnail_pair(job_doc, result, output_picture: int, width: int = 480) -> (bytes, bytes)`;
finds the pair by `frames.output_frame`, decodes both pictures by `ref_pts/out_pts` + field through `media.extract_frame`
(JPEG, scaled to `width`), approximate timestamps for v1 results. In containers it runs inside pq-service and calls
media-inspector's `/api/media/frame?…&t=…&field=…&w=480` (new optional `w` thumbnail width, JPEG only) over the cluster
Service, so pq-service still does not decode.

---

## 7. Test plan

**Offline unit tests** (`tests/cycle21/`, synthetic media generated by `gen_media.py` with ffmpeg, ~25 s on a laptop):

* `test_framealign.py`: the 12 cases of section 1.3 with exact ground truth; acceptance thresholds of section 2.2; anchors
  pin the path; PTS reset gives a monotonic `t`; progress bands 0-0.25/0.25-0.40/0.40-0.45 preserved; v1 keys present;
  determinism (same input twice = same pairs); runtime <= today's on the 60 s set.
* `test_frames.py`: index v7 on MP4/MOV/MXF/Y4M (t equals ffprobe `pts_time`); `t=` and `field=` select the same picture as
  PQ's `send_field` decode (pixel checksum); existing `n` frames byte-identical PNG to 0.15.0 on TS fixtures;
  first-frame-first returns before the window ends; session output checksums equal window output; cache hit does not take
  a decode slot (two threads, one slot); backward stepping unchanged.
* `test_playgate.py` (node, no browser): the `PlayGate` sequences of section 4.2.
* Existing suites: `tests/test_pq.py`, media-inspector/media-batch/pq-service unit tests (identity digests updated
  deliberately), `tests/ui-theme` (static byte identity, contrast, variables).

**UI screenshot tests** like `tests/ui-theme` (local monolith on the synthetic media, headless Chrome, 1440 px and 375 px,
both themes): `insp-split-{light,dark}`, `insp-diff-lossless`, `insp-align-dialog-v2`, `insp-buffering-message`,
`pq-viewer-sbs-{light,dark}`, `pq-viewer-split`, `pq-worst-chips`, `pq-low-confidence-band`. `contrast.py` on the new chips and
badges; `test_accessibility.py` extended (labels on new controls, keyboard focus in the viewer).

**Lab verification** (main session, after deploy; the lab host only via GETs and the browser):

1. Inspector, one source (`sourceHD05withoutFF.ts`), proxy ready: Play 20 times from different frames; every start within
   1 s of buffering, never stuck with the pause icon.
2. A+B (`sourceHD05withFF.ts` / `sourceHD05withoutFF.ts`) at Original and at 720p over the remote link; stall toast appears
   when expected.
3. `curl` timings on the lab host: cold frame <= 0.6 s, forward 72 frames >= 50 fps, cache hit <= 5 ms; remote frame-by-frame
   >= 6 fps per side in the browser (DevTools network timing).
4. PQ: a comparison with a known drop (encode a reference with one dropped picture) shows one `missing` event at the right
   picture; click on the chart shows the matching pair; Difference mode is black except coding noise; worst chips jump
   correctly; "Open in Video Inspector" lands on the same pair.
5. Old PQ results (before 1.1) open in the viewer with the "approximate" label.
6. Cluster: same checks through the Gateway; media-inspector session counters in `/internal/status`; pixel identity gate of
   cycle 4 re-run.

---

## 8. Trade-offs

| Decision | Benefit | Cost / risk |
|---|---|---|
| Viterbi with switch penalty | exact drop/dup positions, no false switches, globally consistent | a real 1-frame change inside a static stretch is placed at the stretch boundary (reported `ambiguous`) |
| Registration by crop-scale grid | fixes zoom ambiguity for cropped/letterboxed outputs | ~0.7 s extra when triggered; only uniform crop/scale, no rotation or anamorphic squeeze beyond the active-area crop |
| Temporal-difference feature | robust to colour/scale, strong at cuts | weak on static content (then spatial only) |
| Rate conversion opt-in | allows 25 <-> 29.97 comparisons | scores include judder of the nearest-picture pairing; off by default, warned |
| Timestamps instead of indices between services | unambiguous across field rate, PTS resets and leading pictures | old results only approximate |
| Auto lossless upgrade | users see lossless when they look; no select | ~1-2 s extra transfer remotely after stopping (cancelled when moving) |
| Sequential decoder sessions | removes the repeated GOP prefix; 3x forward throughput | long-lived processes (bounded by `DECODE_CONCURRENCY`, idle timeout), more code in `media.py` |
| Keeping three proxy sizes | remote A+B playback stays possible | one more control than the user wanted; mitigated by the Original default and the stall suggestion |
| WebP rejected | - | measured 113-540 ms per 1080 picture on the lab CPU |

---

## 9. Questions for the user (recommended default in brackets)

1. Playback default: **Original** with a suggestion to switch after stalls, or automatic switching to a smaller proxy? [Original + suggestion.]
2. Lossless view: upgrade the visible frame to PNG automatically after 350 ms idle (costs ~1-2 s per side on a remote link)? [Yes, on by default, setting to turn off.]
3. PQ across non-integer frame-rate conversions (25 <-> 29.97): allow as an opt-in with a warning, or keep refusing? [Opt-in checkbox, off by default.]
4. PQ viewer pictures: original resolution only now, "As scored" (scaled/converted exactly as libvmaf saw) in a later step? [Original now, As scored later.]
5. Manual alignment fix in PQ: re-score as a new comparison (keeps the original) or replace the result? [New comparison.]
6. Inspector auto-align: apply a constant offset by default with an optional "follow per-frame map", or follow the map by default? [Constant by default.]

## 10. Not determined

* The play freeze could not be reproduced in a browser against the lab (Play sends `POST /api/media/proxy`, not allowed on
  the lab); the cause is established from the code path and matches the report exactly. Verify with lab step 1.
* Browser-side decode time of 1080 PNG vs JPEG (`createImageBitmap`) was not measured.
* Audio-assisted alignment and the multi-scale refinement step were not prototyped.
* Whether the cluster `si-media` mount already exposes the PQ folders to media-inspector (`MI_MEDIA_ROOTS`) must be checked by W5.
* Real-content accuracy (beyond synthetic clips) needs a PQ reference/output pair with a known edit list from the user.
