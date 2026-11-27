# Cycle 35: low VMAF on Studio "Title v5", output 1258-1507 (root cause)

Status: root cause proven offline. Nothing changed in `src/`, `services/`, the cluster or the lab unit. No new PQ
job was submitted; all scoring was re-run locally with the same FFmpeg (9.0.2) and libvmaf model.

## 1. Summary

**Verdict: none of the suspected algorithm errors. The encode carries a burned-in timecode box that the reference
does not have, and the metrics measure it correctly.** The output file has an opaque black box with white digits
(`06:09:11.966`, changing every picture) at x 720-1199, y 920-987 (480x68 pixels, lower centre). It is in the
decoded HEVC bitstream, in every output picture. The reference has picture content there.

* Outside the box the encode is near-transparent: PSNR-Y 47-48 dB, SSIM 0.999.
* Inside the box PSNR-Y is 9-10 dB. The box alone accounts for 94-99 % of the luma squared error of a picture.
  This is why PSNR-Y is about 26 dB on **every** scored picture of the whole clip (max 28.7), not only in the low
  range. The cycle 34 note "heavy encode, PSNR about 26 dB" was this box, not coding loss.
* VMAF falls only where the box covers **sharp, high-contrast detail**: in 1233-1511 (the user's range) it hides the
  "LeBron James / OLDEST PLAYER IN SPORTS2 HISTORY ..." lower-third text. ADM2 (detail loss) drops from 0.99 to 0.927
  and VIF from 0.975 to 0.943 on all scales. Where it covers a smooth jersey or floor, the same box costs only 0-5
  VMAF points.
* With the box neutralised (encode box replaced by the reference pixels) the user's range scores **VMAF 98.6**
  (production 76.1) and PSNR-Y 47.1 dB (production 26.0). Every other scoring variant (bit depth, scaler,
  explicit matrix tags) gives 76.1 again, so the pipeline is not the cause.

In category terms: (a) a real pixel difference, not obvious when the viewer ignores the timecode; it is not a
quality loss of the encoder, and it is not (b) a pipeline mistake or (c) a VMAF misbehaviour. A product
improvement is still worth it (section 6): PQ should detect a fixed-position overlay and allow excluding it.

## 2. Data used (read-only)

| Item | Where | Notes |
|---|---|---|
| PQ result | `pq-api` pod (ns `streaminsight-ingest`), `/var/lib/pq-service/results/1795749745-c2ebc15d.result.json` | pq-service `1.4.1-eca1cd2`, model `hd` (vmaf_v0.6.1), extended (NEG + MS-SSIM), framealign-v2.1. Segments `(0-93, -89)`, `(94-4546, -95)`; no excursion (cycle 34 fix active). |
| Reference | `/var/lib/streamscope/pq/references/xgress_capture_127_0_0_1_25002 (2).ts` | H.264 High 4:2:2, yuv422p10le, bt709/tv, 1080p59.94 progressive, 4540 pictures, md5 `0b4dce4d952f1ed40d91800a075b6292` |
| Encode | `/var/lib/streamscope/pq/outputs/xgress_capture_127_0_0_1_26000 (2).ts` | HEVC Main, yuv420p, bt709/tv, 1080p59.94 progressive, 4547 pictures, md5 `fa161311b5ab3c31f86145222b085c0a` |

The scratchpad copies from cycle 34 were re-verified by md5 against the cluster files (identical), so no media was
copied again. `pq.py` (md5 `164202c0...`) and `pq_jobs.py` (md5 `85eee904...`) in the pod are identical to
`./src/streamscope`.

## 3. Index mapping (task 1)

The user's numbers are the PQ native picture numbers, and they match the result exactly:

* `frames.output_frame[k]` and `frames.reference_frame[k]` are 0-based decoded picture numbers (the `-copyts ...
  -fps_mode passthrough` decode, the same as the signatures). `reference = output - 95` from output 94 on.
* The scored arrays start at **output 89 / reference 0** (`k = 0`). Outputs 0-88 are outside the reference
  (warning "90 output picture(s) lie outside the reference"), and 89-93 are the short `-89` lead-in segment.
* So **array index k = output - 90** for output >= 94. The user's range is k = 1168 (output 1258, reference 1163)
  to k = 1417 (output 1507, reference 1412). Array index 1258 would be output 1348, which is not what the user
  means; the UI chart uses `output_frame`, so it is consistent.
* Re-scoring output 1200-1559 locally with the scorer's exact chain reproduced the production values to
  |dVMAF| <= 0.0007 and |dPSNR| <= 5e-6 after a 10-picture warm-up (the motion feature needs previous pictures).
  This also proves the pairing is the same.

## 4. Evidence

### 4.1 Per-picture production values (from the result JSON)

| output | reference | k | VMAF | NEG | PSNR-Y | SSIM | MS-SSIM | align sim |
|---|---|---|---|---|---|---|---|---|
| 1250 | 1155 | 1160 | 75.70 | 71.85 | 25.99 | 0.9800 | 0.9749 | 0.995 |
| 1258 | 1163 | 1168 | 76.01 | 72.00 | 25.90 | 0.9799 | 0.9746 | 0.996 |
| 1300 | 1205 | 1210 | 76.20 | 71.92 | 26.02 | 0.9798 | 0.9744 | 0.995 |
| 1380 | 1285 | 1290 | 75.82 | 71.87 | 25.91 | 0.9796 | 0.9738 | 0.995 |
| 1460 | 1365 | 1370 | 76.85 | 72.49 | 26.01 | 0.9800 | 0.9744 | 0.996 |
| 1507 | 1412 | 1417 | 76.39 | 72.08 | 25.98 | 0.9798 | 0.9739 | 0.996 |
| 1515 | 1420 | 1425 | 89.02 | 84.77 | 27.12 | 0.9774 | 0.9701 | 0.994 |
| 1540 | 1445 | 1450 | 93.20 | 90.13 | 26.85 | 0.9769 | 0.9676 | 0.991 |

Means per 125-picture block over the clip: VMAF 71-99, but PSNR-Y 25.1-28.4 and SSIM 0.969-0.983 in every block.
The three sustained low-VMAF runs (VMAF < 80 for at least 30 pictures) are output **123-409** (mean 71.3),
**1233-1511** (76.1) and **1862-2141** (75.3). Each one is exactly a lower-third graphic on screen in the reference
(Giannis Antetokounmpo "MIA: 3rd loss...", LeBron James "OLDEST PLAYER...", Tyrese Maxey "FIRST 30+ POINT
GAME..."), checked on reference pictures 155, 1135, 1420 and 1905. The user's range starts and ends with the
lower-third fade-in and fade-out.

### 4.2 libvmaf features (local re-run, scorer chain)

| Range (output) | VMAF | ADM2 | VIF s0 | VIF s1 | VIF s2 | VIF s3 | motion2 |
|---|---|---|---|---|---|---|---|
| 1210-1257 (lower third fading in) | 83.27 | 0.955 | 0.842 | 0.952 | 0.960 | 0.964 | 0.29 |
| **1258-1507** | **76.13** | **0.927** | 0.836 | 0.943 | 0.952 | 0.956 | 0.22 |
| 1508-1559 (lower third gone) | 91.44 | 0.986 | 0.856 | 0.966 | 0.972 | 0.975 | 0.29 |

ADM2 and every VIF scale fall together. That is the signature of a localised structural difference, not of
noise, blur, a level shift or a temporal effect. motion2 is about 0.2 everywhere (the material is 30p carried in
59.94p, so `min(SAD prev, SAD next)` is always the near-zero duplicate). This lowers VMAF for the whole clip a
little, but it is the same inside and outside the range, so it is not the cause.

### 4.3 Picture analysis (pairs from the scorer chain, 1920x1080 yuv420p10le)

| output / reference | PSNR-Y | PSNR-Y outside box | PSNR-Y inside box | box share of SSE | mean Y diff | gain fit | best shift | PSNR U / V |
|---|---|---|---|---|---|---|---|---|
| 1380 / 1285 (low range) | 25.91 | 47.79 | 8.91 | 98.6 % | -3.0 codes | 0.967 (box-driven) | (0,0) | 41.0 / 41.6 |
| 1540 / 1445 (after range) | 26.85 | 47.47 | 9.85 | 99.1 % | -4.5 | 0.991 | (0,0) | 44.0 / 38.6 |
| 3900 / 3805 (studio, VMAF 99.8) | 28.27 | 47.97 | 27.92 | 94.3 % | -2.7 | 1.003 | (0,0) | 45.7 / 46.7 |

* No spatial shift (best integer shift in +-2 px is (0,0)), no level/gain error outside the box, no range or
  matrix error, chroma PSNR 38-46 dB.
* Block map (60x60 blocks, MSE): the only blocks above 1000 are the 8x2 blocks covering x 720-1199,
  y 900-1019, on every picture checked. The median block MSE is 11-12 (10-bit codes), about 48 dB.

Images in the scratchpad (`c35/img/`, not committed): `o1380.png` and `r1285.png` (full frames: identical except the
timecode box over the lower-third text), `o1380_box.png` / `r1285_box.png` (crop: "06:09:11.966" versus
"OLDEST PLAYER IN SPORTS2 HISTORY WITH..."), `diff1380.png` (|diff| x 8: faint coding noise on edges, box saturated
white), `o1540.png` (box over the dark jersey), `o3900.png` (box over the studio floor), `lower_stack.png` (the
three lower-thirds).

### 4.4 Alternative scoring setups (output 1258-1507, VMAF mean)

| Setup (both sides unless stated) | VMAF | ADM2 | PSNR-Y |
|---|---|---|---|
| Production chain: `scale=bicubic, in/out_range=limited, format=yuv420p10le` | 76.13 | 0.927 | 26.01 |
| 8-bit compare (`format=yuv420p`) | 76.13 | 0.927 | 25.99 |
| `lanczos+accurate_rnd+full_chroma_int` | 76.14 | 0.927 | 26.02 |
| Explicit `in/out_color_matrix=bt709`, `accurate_rnd` | 76.14 | 0.927 | 26.02 |
| Deliberately wrong range (encode read as full) | 46.42 | 0.822 | 25.63 |
| **Box neutralised: encode box replaced by reference pixels** | **98.60** | 1.007 | 47.13 |
| Box neutralised: black box drawn on both sides | 99.17 | 1.009 | 47.13 |

The pipeline is stable to +-0.01 VMAF across correct setups, and a real range mistake would look very different
(VMAF 46). Scaling is a no-op here (1080p to 1080p), the 4:2:2 to 4:2:0 conversion of the reference only affects
chroma (which VMAF does not use), and both files are progressive SDR bt709 limited range, so deinterlacing, HDR and
matrix conversion are not involved.

### 4.5 Whole clip with the box neutralised (output 101-4546, 4446 pictures, patch method)

| | Production | Box neutralised |
|---|---|---|
| VMAF mean / p5 / min / harmonic | 90.59 / 71.83 / 69.88 / 89.61 | 97.53 / 90.07 / 77.08 / 97.42 |
| VMAF NEG mean | 87.33 | 94.95 |
| PSNR-Y mean | 26.42 | 43.63 |
| SSIM mean | 0.978 | 0.997 |
| Output 123-409 | 71.31 | 99.03 |
| Output 1233-1511 | 76.11 | 98.58 |
| Output 1862-2141 | 75.32 | 97.96 |
| Output 500-1100 | 92.21 | 94.64 |
| Output 2600-3500 | 95.43 | 99.21 |

All three dips disappear; one picture (output 2315) stays below 80 once the box is removed.

### 4.6 Candidates ruled out

| Candidate | Verdict | Evidence |
|---|---|---|
| Alignment / frame pairing | ruled out | Single -95 segment; local re-score reproduces production to 1e-3; no shift; PSNR outside the box 47-48 dB on the paired pictures. |
| Decoding (HEVC RPS errors at stream start, PPS errors) | ruled out | Only before the first IRAP, identical in scorer and signatures; counts 4540/4547. |
| Scaling, pixel format, 4:2:2 10-bit vs 4:2:0 8-bit | ruled out | Section 4.4. |
| Colour range / matrix / transfer, HDR | ruled out | Both bt709 tv SDR; no level/gain error outside the box; wrong-range test gives 46, not 76. |
| Interlace / fields | ruled out | Both progressive by picture flags and idet (500/500, 501/501). |
| Model choice `hd` | not the cause | NEG model shows the same dip (72.0 vs 87 clip mean). |
| Scene cut, fade, flash, dark or noisy content | ruled out | Range is a static press-conference shot; neighbouring pictures of the same shot score 91-94 once the lower third is gone. |
| Static / low-motion VMAF behaviour | contributing for the whole clip, not the cause | motion2 about 0.2 everywhere (30p in 59.94p); same in and out of the range. |
| **Burned-in timecode in the encode, over sharp lower-third text** | **root cause** | Sections 4.2-4.5. |

### 4.7 Side note for cycle 34

The box lies partly inside the alignment signature crop (`crop=iw*.9:ih*.8:iw*.05:ih*.1`, rows 108-971): about 53 of
its 68 rows, roughly 1.7 % of the signature area, with digits that change on every picture. This adds per-picture
noise to the 32x18 signature, which plausibly contributed to the weak evidence cycle 34 analysed (its "coding
distortion" at 32x18). I did not quantify this; the cycle 34 fix stands on its own.

## 5. Why the user sees "identical" pictures

Away from the box the two pictures are within 47-48 dB (invisible coding noise). The timecode is a test or
monitoring overlay that a viewer ignores, so the pictures "look identical". VMAF sees a 480x68 area where
high-contrast text is replaced by other high-contrast text. In a low-detail, near-static shot this area carries a
large share of the picture's ADM/VIF detail energy, so the score falls by 20 points. On a detailed studio shot the
same box costs under 1 point (3850-4100: 99.70 to 99.81).

## 6. Proposed fix design (product improvement, not a bug fix)

The scorer is correct. The gap is that PQ silently includes an overlay that one side has and the other does not,
and the user has no way to exclude it.

### 6.1 Overlay detection warning (recommended, small)

`src/streamscope/pq.py`, new helper `_overlay_regions(...)` called from `run()` after `measure()`, or better during
`measure()` on a sample of pairs (for example every 50th pair, at most 60 pairs, using the raw frames it already
holds):

* Compute luma squared error per 60x60 block (at the compare size) for each sampled pair.
* A block is "persistent" when its MSE is above 50x the picture's median block MSE in at least 90 % of samples.
* If the persistent blocks form one or a few rectangles holding more than 50 % of the total SSE, add a warning:
  "The output differs from the reference in a fixed area (x, y, w, h) on 9x % of pictures, for example a
  burned-in timecode, logo or watermark. It accounts for N % of the error; exclude it to score the encode alone."
  Store the rectangles in `result["overlay_regions"]` so the UI can offer the exclusion in one click.
* Cost: about 60 block reductions on 1080p frames, negligible next to libvmaf.

### 6.2 Optional exclusion regions (recommended, medium)

* `pq_jobs.JobManager.submit`: new optional `exclude_regions`, a list of at most 4 rectangles
  `{x, y, w, h}` in reference picture coordinates; validate bounds and a maximum total area (for example 25 % of the
  picture). Store it in the job and in the result.
* `pq.compare_settings`: scale the rectangles to the compare size (even-aligned for 4:2:0).
* `pq._filters` (compare branch): append `drawbox=x=..:y=..:w=..:h=..:color=black:t=fill` for each rectangle,
  **on both sides**, after `format`/`setsar`. This keeps the chain pure FFmpeg, and the `filters` string in the result
  documents exactly what was excluded. Measured effect here: 99.17 (black on both) versus 98.60 (patch from the
  reference); the small upward bias of a perfectly matching black area is acceptable and documented.
  Alternative: in `measure()`, copy the region's bytes from the reference frame into the output frame before
  `put("output", ...)` (exact "score the region as identical", no bias, about 15 lines of numpy on the raw planes).
* Signatures (optional): apply the same box to the signature chain (`_filters(side, None)`), scaled to each side's
  native size, to remove overlay noise from alignment (section 4.7). This changes signature cache keys, so it should
  follow the cache-key rules of `framealign.signatures`.
* The Inspector and media-batch install the same package; only pq-service needs the API and UI change.

### 6.3 What not to do

* Do not change the model, scaler, range or pixel-format handling: section 4.4 shows they are correct and stable.
* Do not crop automatically without telling the user: an overlay could be a real defect (for example a wrong
  graphic inserted by the encoder), so the default stays "score what was delivered" with a clear warning.

## 7. Risk

| Item | Risk |
|---|---|
| Detection warning | Low. Text only; false positives possible on content with a static logo present on one side, which is also worth flagging. Thresholds to be tuned on the cycle 21 media set. |
| Exclusion regions | Medium. New API field and UI; results with exclusions are not comparable with results without them, so the summary must show the excluded area. Black-fill raises VMAF by about 0.5 in low-detail shots versus the patch method. |
| No change | The user keeps seeing 20-point dips wherever the timecode covers graphics; PSNR is about 26 dB on every picture and is meaningless for this pair. |

## 8. Reproduction (scratchpad, not committed)

`c35/bin/vmafwin.sh` (scorer chain over a window, both sides `trim` by picture number then `setpts=N`),
`c35/bin/vmafmask.sh` (same, with the box patched or blacked), `c35/bin/feat.py`, `cmp.py`, `ana.py`, `blk.py`,
`grab.sh`. Logs: `c35/std_1200.json`, `patch_1200.json`, `black_1200.json`, `alt/*.json`, `patch_full.json`.

## 9. Implemented (cycle 35, monolith 0.23.0 draft, pq-service 1.5.0 draft, web-ui 1.10.0 draft)

User decision: warn and store the rectangle (6.1), and let the user re-run without it (6.2). Default stays "score what was delivered".

* **Detection** (`pq.OverlayProbe`, called from `pq.measure` on up to 60 evenly spread aligned pairs, luma only, no effect on any score).
  Blocks of height/18 (60 px at 1080p) are persistent when their MSE is above max(25 x the picture's median block MSE, 16 in 8-bit code
  values) in at least 90 % of the sampled pairs; the persistent blocks must hold at least 50 % of the squared error; each connected
  group is refined to pixels from the summed error map (rows/columns above 2 % of the peak profile, plus 2 px) and kept when it holds at
  least 5 % of the error; at most 4, and none when together they cover more than 25 % of the picture or fewer than 8 pairs were sampled.
  Result key `overlay_regions` (reference pixels: `x, y, w, h, share_of_error, coverage_pct` = share of sampled pictures, `area_pct`,
  `samples`) and one warning per rectangle ("A fixed overlay was found in the output at ..."), counted in `summary.warnings`.
  Thresholds are my choice (ratio 25 instead of the 50 of 6.1, so a box over dark content still counts); not tuned on the cycle 21 set.
  Real Title v5 snippet (20 s): found x=718, y=918, 484x72 (true box 720,920,480x68), 98 % of the error, 100 % of the pictures.
* **Exclusion** (`exclude_regions` on the job, `pq_jobs.exclude_regions` validates, `pq.run` re-checks against the real frame): measured on a
  14 s snippet of the same pair, VMAF 86.05 to 98.09 and PSNR-Y 25.80 to 44.79 with the rectangle excluded (the patch method of 4.4/4.5).
  Chosen method: the "patch" alternative of 6.2. `pq.mask_output` copies the area from the reference picture into the output picture
  (all planes, compare resolution, even-aligned, rounded outwards) just before both go to libvmaf, so there is no black-fill bias.
  The `filters` strings of the result do not show it; the result records `excluded_regions` (reference pixels), `compare_excluded`
  (compare pixels) and the warning "Scores exclude the area ...".
* **Alignment is unchanged**, signatures and their cache keys are not touched (6.2 lists the signature crop as optional). The box noise
  in the 32x18 signature (4.7) remains; revisit only if a case shows an alignment problem.
* **Not done**: reports (PDF/CSV) do not mention the overlay or exclusion beyond the warnings list they already print.
* Tests: `tests/cycle35/` (detection, masking, validation, job field, real FFmpeg round trip, UI), pq-service `tests/test_api.py` (field pass-through).
