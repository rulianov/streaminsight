# Cycle 34: PQ out-of-sync stretch on Studio "Title v5" (root cause)

Status: root cause proven offline, fix designed and prototyped in a scratch copy. Nothing changed in `src/`,
`services/`, the cluster or the lab unit.

## 1. Summary

The pairing was wrong for output pictures 2141-2151. The decoders, seeking, timestamps and the cache all worked
correctly. The cause is in the fine alignment stage, `streamscope/framealign.py`. On this content the 32x18 spatial
signature is a poor judge of lag. Over 11 pictures it scored the wrong lag (-98) slightly better than the true lag
(-95). The Viterbi path then put in a 3-picture "repeat" at output 2141 and a 3-picture "missing" at 2152.
`_prune_weak_switches` should merge back a segment like this, but it kept it by 3 %. Its weakness value was
1.034, and the threshold is 1.0. PQ then scored those 11 pairs 3 pictures off, and VMAF fell from about 75 to
16-50.

Change: `framealign._prune_weak_switches`, with `_solve` and `align` passing the picture rate through. A short
**excursion** is a segment whose two neighbours have the same lag (a repeat followed by an equal drop, or the
reverse). An excursion shorter than 2 s must now pass a stricter evidence test (`EXCURSION_RATIO = 2.0` in place
of `WEAK_RATIO = 1.3`) to survive. That is about 20 lines (section 6).

## 2. Data used (read-only)

| Item | Where | Notes |
|---|---|---|
| PQ result | cluster, `pq-api` pod (ns `streaminsight-ingest`), `/var/lib/pq-service/results/1795675099-8ef2e911.result.json` | Model HD, extended. Its segments match the report exactly: `(94-2140, -95)`, `(2141-2151, -98)`, `(2152-4546, -95)`. |
| Reference | `/var/lib/streamscope/pq/references/xgress_capture_127_0_0_1_25002 (2).ts` | H.264 High 4:2:2 10-bit, 1080p59.94 progressive, 4540 pictures; md5 `0b4dce4d952f1ed40d91800a075b6292` |
| Encode | `/var/lib/streamscope/pq/outputs/xgress_capture_127_0_0_1_26000 (2).ts` | HEVC Main 8-bit, 1080p59.94 progressive, 4547 pictures; md5 `fa161311b5ab3c31f86145222b085c0a` |

The lab unit (`/tsanalyser/lib/streamscope/pq`) has no v5 pair. It holds only the Studio v1/v2 files. I matched
"Title v5" to this result by its pair numbers (2141 to 2043, a delta of 98, ending at 2151 to 2053). That match
is exact. I did not check the media-catalog title. Only the two files and the result JSON were copied to the
scratchpad (about 740 MB, md5 verified). The cluster held no signature cache (`*.npz`), so the signatures were
decoded again. This also rules out a stale cache.

Index convention: `reference = output + lag`, so the true lag is -95. That is the user's "encoder 95 frames
behind".

## 3. Code identity (monolith and services)

`framealign.py` md5 is `bcc3152a823b8042f933a78080a0734c`, and `pq.py` md5 is `164202c0f2a310a152b39aa16d88c524`.
Both are identical in all of these:

* `./src/streamscope` (HEAD `02e5c4e`);
* the lab monolith, `/opt/streamscope/venv/.../streamscope/` on 192.0.2.159;
* `pq-service:1.4.0-c9f48f5` (pod `pq-api`);
* `media-inspector` (pod `media-inspector-api`).

The service images install the unmodified `streamscope` package from their baselines (`c9f48f5`, `75a61ce`,
`c60947d`). `git diff <baseline> HEAD -- framealign.py` is empty for all three. I found no difference between the
monolith and the services.

**Affected versions:** every build that contains `40a326c` (2026-11-22, the cycle 21 fix that added the normalised
cost and the symmetric weak-switch merge). That covers the monolith 0.22.x lab builds, pq-service 1.4.0 and
media-inspector. Older `track`/`refine` builds had a different failure mode (F3 in the cycle 21 design).

## 4. Reproduction and evidence

Scripts are in the scratchpad (`work/sigs.py`, `analyse.py`, `midres.py`, `variants.py`). They call the
unmodified `framealign.signatures` and `framealign.align`.

### 4.1 Exact reproduction

```
ref 4540 pictures 59.9197 fps, out 4547 pictures 59.9395 fps, no PTS discontinuities, active area full frame
segments [(0,93,-89), (94,2140,-95), (2141,2151,-98), (2152,4546,-95)]
events   [(0,unmatched,95), (94,repeated,6), (2141,repeated,3), (2152,missing,3)]
viterbi  cuts (94: -89->-95), (2141: -95->-98), (2152: -98->-95); _prune_weak_switches: unchanged
```

This is identical to the production result. The same happens on a 300-picture crop (output 2000-2299 against
reference 1900-2219), so the cause is local.

### 4.2 Content properties that make the evidence weak

* The material is 30p carried in 59.94p. Each source picture appears twice. In the output, picture-to-picture MAD
  alternates between about 3.0 and 0.4 (480x270 grey), and the reference does the same. So a 1-picture lag error
  ties on every other picture by construction.
* The motion is fine-detail motion, about 2 pixels per picture at 480x270. In the 16x9 temporal feature the mean
  `|diff|` is 0.1-1.9, below `MOVING_STD = 2.0`. So `moving` is False for every picture in 2120-2167, and only
  the 32x18 spatial feature S is used.
* The encode is heavy (PSNR about 26 dB at 480x270 against the true pair, VMAF about 75). At 32x18, coding
  distortion is about as large as the change between reference pictures 3 apart. Every lag scores 0.97-0.996
  similarity. In 2141-2151 the similarity of the true lag falls faster than that of lag -98.

### 4.3 Per-picture table (32x18 similarity and normalised cost, `framealign` internals)

| out | sim -95 | sim -98 | cost -95 | cost -98 | chosen |
|---|---|---|---|---|---|
| 2139 | 0.99617 | 0.99507 | 0.81 | 1.04 | -95 |
| 2140 | 0.99445 | 0.99315 | 1.04 | 1.28 | -95 |
| 2141 | 0.99280 | 0.99540 | 1.47 | 0.94 | **-98** |
| 2143 | 0.98952 | 0.99409 | 1.67 | 0.94 | **-98** |
| 2145 | 0.98504 | 0.99082 | 1.57 | 0.96 | **-98** |
| 2147 | 0.98055 | 0.98710 | 1.50 | 1.00 | **-98** |
| 2149 | 0.97629 | 0.98196 | 1.33 | 1.01 | **-98** |
| 2151 | 0.97180 | 0.97906 | 1.22 | 0.91 | **-98** |
| 2152 | 0.97074 | 0.96801 | 1.03 | 1.12 | -95 |
| 2153 | 0.97094 | 0.97243 | 1.03 | 0.98 | -95 |

Over 2141-2151:
* Mean normalised cost is 1.004 at -98 and 1.402 at -95, a ratio of 1.40.
* Summed advantage is 4.37 cost units, against two switch penalties of 2 x (1.5 + 0.06) = 3.12. Viterbi therefore
  took the excursion.
* Raw mismatch (`1 - sim`) is 0.0132 at -98 and 0.0175 at -95.

`_prune_weak_switches`: `weakness = alt / (WEAK_RATIO * mine + .05) = 1.402 / (1.3 * 1.004 + .05) = 1.034`. That
is greater than 1, so the segment was kept. The segment was reported `ambiguous_pct = 100`, but PQ scores
ambiguous pairs without a warning. Only similarity below 0.8 counts as "low".

### 4.4 Ground truth at higher resolution (480x270 grey, same `-copyts` passthrough decode)

PSNR of output picture j against reference j + lag:

| out | -98 | -97 | -96 | -95 | -94 | best |
|---|---|---|---|---|---|---|
| 2141 | 24.16 | 24.16 | 25.88 | **25.92** | 24.43 | -95 |
| 2143 | 24.12 | 24.34 | 25.76 | 25.69 | 24.49 | -96 (cadence tie) |
| 2145 | 24.41 | 24.51 | 25.39 | 25.22 | 24.10 | -96 (cadence tie) |
| 2147 | 24.23 | 24.22 | 24.90 | 24.66 | 23.32 | -96 (cadence tie) |
| 2150 | 21.85 | 23.03 | 22.83 | **23.78** | 23.34 | -95 |
| 2151 | 22.92 | 22.78 | 23.79 | 23.44 | 22.54 | -96 (cadence tie) |

At full detail, -95 (or its 30p twin, -96) is better than -98 by 1.5-2 dB on every picture. This matches the
user's Video Inspector check. The false lag exists only at 32x18. It also shows that the native picture indices of
the signatures match the decode PQ scores: same command, same order, same count (4540 and 4547).

### 4.5 Candidates ruled out

| Candidate | Verdict | Evidence |
|---|---|---|
| Decode order, PTS or index mapping (B-frames, open GOP, edit lists, start offset) | ruled out | Signatures and scorer use identical `-copyts ... -fps_mode passthrough` decodes. Counts equal the result. The 480x270 decode confirms -95 on the same indices. No discontinuities. |
| VFR, duplicated or dropped pictures in the files | ruled out | Constant 59.92/59.94 steps. The 95 offset holds visually on both sides of the stretch (user's check and section 4.4). |
| Seeking when extracting pictures for scoring | not involved | `pq.measure` decodes sequentially and has no seek. The pair list itself holds the wrong reference indices. |
| Signature decimation phase | not involved | Equal rates give `ref_step = dis_step = 1` and a single phase. |
| Stale cache key | ruled out | No cache on the cluster. A fresh decode gives the identical path. |
| Rate conversion or registration | not involved | Integer grid. Registration was not run (median window similarity at least 0.9). |
| Tracking or segment switch with weak evidence; `_prune_weak_switches` threshold | **root cause** | Sections 4.1-4.3 |
| Static or low-detail ambiguity | contributing | `moving` is False, so S is the only feature. 30p cadence ties. 75-88 % of pictures are ambiguous. |

## 5. Video Inspector

`alignment.align` calls the same `framealign.align` (mode `coded`, which is the same pictures for progressive
input, with `search_s = 60`). Run on the same signatures it gives `offset_frames = 95` (dominant, reliable).
However, its per-frame `map` contains `[2141, 2151, 98]`, and its events list the false repeat at 2141 and the
false missing at 2152. **The Inspector shares the flaw** in its map, segments and events. Its headline offset is
correct, which is why the user's manual check at 95 looked right. The fix in section 6 corrects both, because they
share the code.

## 6. Fix design

### 6.1 Smallest correct change (recommended for this cycle)

`src/streamscope/framealign.py`:

* New constants: `EXCURSION_RATIO = 2.0` and `EXCURSION_S = 2.0`.
* `_prune_weak_switches(path, cost, valid, pinned, max_excursion=0)`. A segment is an excursion when:
  * it is not the first or last segment;
  * it is at most `max_excursion` pictures long;
  * both neighbours have the same lag.

  An excursion is tested with `EXCURSION_RATIO` in place of `WEAK_RATIO`. All other segments behave as before.
* `_solve(..., rate=0.0)` passes `max_excursion = round(EXCURSION_S * rate)`. Both `_solve` calls in `align`, the
  main call and the registration retry, pass `rate`.

Rationale:
* An equal-and-opposite pair of switches within 2 s claims that the encoder repeated k pictures and then dropped k
  pictures. That is physically unusual, and Viterbi pays only 2 x 1.56 for it. So it must be backed by clear
  evidence, not a 1.3x edge on 32x18 signatures that coding noise can produce.
* On discriminative content a real wrong lag costs 20-50x more (cycle 21 measurement), so 2.0 keeps real events.
* The default `max_excursion = 0` keeps the function's behaviour for any other caller.

The prototype diff is in the scratchpad at `work/fix.diff`, applied to a scratch copy. Results:

| Case (real Title v5 signatures) | Unpatched events | Patched events |
|---|---|---|
| As captured | false repeat 3 at 2141 and missing 3 at 2152 | none (single -95 segment from 94 to 4546) |
| Injected real excursion, k=3, 11 pictures at 1000 (moving) | detected | detected (same positions) |
| Injected k=3, 11 pictures at 1900 (low motion, like 2141) | detected | detected |
| Injected k=2, 20 pictures at 1600 | detected | detected |
| Injected k=2, 120 pictures at 1000 | detected | detected |
| Injected k=1, 6 pictures at 1000; k=3 at 3000, 3600, 4200 (frozen still, MAD 0.07) | missed | missed (same; undetectable, harmless to scores) |

Cycle 21 suite (`tests/cycle21/test_framealign.py`, 16 tests, local FFmpeg 9.0.2): patched and unpatched give
identical results. 15 pass. `test_crop_and_letterbox[crop]` fails in both (confidence `high` where the test
expects otherwise). That failure already exists on this Mac and is unrelated to this change. Check it on the
container image.

### 6.2 Alternatives evaluated (not recommended as the first change)

| Option | Fixes v5? | Cost and risk |
|---|---|---|
| `MOVING_STD` 2.0 -> 0.5 (temporal feature on fine motion) | yes | Changes every result. T on near-static noise can add false evidence. Needs a full re-baseline. |
| S feature at 48x27 or 64x36 | yes | 2.25-4x more feature memory (1 h at 60 fps: about 0.8-1.6 GB) and einsum time. Changes every result. |
| `WEAK_RATIO` 1.3 -> 1.6 globally | yes | Also merges real long segments on noisy content (the cycle 21 periodic cases were tuned at 1.3). |
| Re-verify each excursion on the stored 64x36 signature (local, cheap) | expected yes | Good follow-up: it puts higher-resolution evidence exactly where the decision is marginal. More code. |

### 6.3 Optional hardening in `pq.run` (follow-up)

Add a warning when a reported event borders a segment with `ambiguous_pct >= 90`, for example: "Lag change at
output N rests on ambiguous evidence; check in the Inspector". Then a wrong excursion that slips through still
shows up instead of silently lowering VMAF.

## 7. Tests

1. **Unit test with a real-data fixture.** `tests/cycle34/test_excursion.py` with
   `tests/cycle34/fixtures/horizon_v5_sig_crop.npz` (800 KB). The file is prepared in the scratchpad at
   `work/horizon_v5_sig_crop.npz` and holds reference pictures 1900-2219 and output 2000-2299 as 64x36 grey with
   their pts.
   * Assert `framealign.align` returns a single segment with lag -95 (crop-relative: `ref - out = -95 + 100`) and
     no repeated/missing events.
   * Unpatched it reports repeated 3 at 141 and missing 3 at 152.
   * Decision for the main session: these are 64x36 thumbnails of third-party content. If that is not acceptable
     in git, keep only test 2.
2. **Synthetic unit test (no media).**
   * Build a cost matrix with 3 lags and a path `[A]*100 + [B]*11 + [A]*100`, where B's mean cost is 1.0 and A's
     cost on the excursion is 1.4. Assert `_prune_weak_switches(..., max_excursion=120)` merges it to A.
   * Same matrix with A's cost at 20 on the excursion: assert the excursion is kept.
   * With `max_excursion=0`, assert the old behaviour (kept at 1.4).
3. **Signature-level injection test.** Run on the fixture or on synthetic textured 30p-doubled frames with noise.
   Inject a real 3-picture repeat followed 11 pictures later by a 3-picture drop on moving content. Assert both
   events are reported at the exact positions.
4. **Regression.** The full `tests/cycle21/test_framealign.py` (periodic, synthetic, timeline) must give unchanged
   results, compared against an unpatched run on the same media (`C21_MEDIA`, `C21P_MEDIA`).

## 8. Re-run plan (after the fix ships, main session)

1. Build pq-service and media-inspector on the new baseline (both install the unmodified package), then deploy.
2. Bump the method string (for example `framealign-v2.1`) so old and new results can be told apart. Signatures
   need no invalidation: `SIG_VERSION` is unchanged and only the path stage changes.
3. Re-run PQ for result `1795675099-8ef2e911` with the same parameters (HD model, extended). Expected:
   * no events at 2141 and 2152;
   * pairs 2141-2151 at lag -95;
   * VMAF in that stretch about 75-86 instead of 16-50.
4. Re-check the Inspector A/B alignment on the same pair: the map should be a single 95 run after the leading
   unmatched pictures.
5. Re-run the other recent PQ results (`1795588757`, `1795593970`, `1795669262`) and compare segments and events.
   Any change must be an excursion removed, and must be justified.

## 9. Side observations (not part of this bug)

* Output pictures 0-93 are not in the reference: they are reported `unmatched` with lag -89 and similarity -0.17.
  The "6 repeated at 94" event is the boundary of that unmatched head, not a real repeat. 90 pictures are excluded
  from scoring. The remaining 4 low pairs are scored and flagged.
* Reference and output rates differ slightly (59.9197 and 59.9395 fps, measured from the median step). They are
  treated as an integer ratio of 1. This has no effect here.

## 9. Result after the fix (2026-11-27)

Deployed: monolith 0.22.5 (lab, wheel), pq-service 1.4.1, media-batch 1.2.4, media-inspector 1.3.2 (cluster, baseline eca1cd2),
Docker image `streaminsight/streamscope:0.22.5-5bdaa81`. Same files re-run on the cluster as job 1795749745-c2ebc15d (method `framealign-v2.1`):

| | before (1795675099-8ef2e911) | after |
|---|---|---|
| segments | -89 (0-93), -95 (94-2140), **-98 (2141-2151)**, -95 (2152-4546) | -89 (0-93), -95 (94-4546) |
| events | 4 (incl. false 3 repeated + 3 missing) | 2 (95 unmatched at start, 6 repeated at 94) |
| VMAF, 12 scored pictures 2050-2061 | mean 34.6 (16-78) | mean 84.7 (76-89) |
| VMAF mean / harmonic / p5 | 90.36 / 81.94 / 71.64 | 90.49 / 82.33 / 71.77 |
| PSNR-Y, SSIM | 26.392 dB, 0.9769 | 26.396 dB, 0.9770 |

All other scored pictures are unchanged. `vmaf_min` stays 0.0 in both runs (a different picture, not in this stretch).
