# Cycle 28: a truthful time estimate for PQ comparisons (design)

Status: design only. No code, cluster or lab change was made. Evidence: `./src` and `services/pq-service` at
`0e3c55d`, `GET /api/pq/jobs` on the cluster (sampled every 30 s), `kubectl` read-only, lab `/app.js` (same `pqEta`).

## 1. How the estimate is made today

| What | Where | Behaviour |
|---|---|---|
| ETA formula | `src/streamscope/static/app.js:9296-9301` (`pqEta`) | `elapsed / progress * (1 - progress)`: one linear extrapolation over the **whole job**; hidden for the first 120 s or while `progress <= 0.05` |
| Card text | `app.js:9306-9310` (`pqRunText`) | `<phase> NN% · about X left`, else `estimating time left…` (< 120 s) or `running for X` |
| Phase label | `app.js:9293-9295` (`pqPhase`) | guessed from fixed thresholds of `progress`: < .25 Reading reference, < .40 Reading encode, < .45 Aligning, else Scoring |
| Poll | `app.js:9290-9291` | `GET /api/pq/jobs` every 2 s while a job runs |
| Stage weights | `src/streamscope/pq.py:362-363,370,399` | ref signatures 0 → .25, output signatures .25 → .40, align .40 → .45 (one step, no intermediate value), scoring .45 → 1.0 |
| Scoring progress | `pq.py:221-236` (`measure`) | `number / len(pairs)` every **25 pairs**, counted when a pair is pushed into the 6-deep FIFO queue in front of libvmaf, so it tracks frames scored |
| Tail | `pq.py:237-263,405-438` | wait for libvmaf, parse its JSON log, build the result; `progress(1)` at `pq.py:438` |
| Emit | `src/streamscope/worker.py:106-107` | stderr `PROGRESS 0.5315` (4 decimals); parsed by `pq_jobs.py:513-516` (`float(line.split()[1])`) |
| Monolith job | `pq_jobs.py:477` | `started` = claim time, `progress` reset to 0 on each (re)start (`pq_jobs.py:215,531`) |
| Containers | `services/pq-service/src/pq_service/worker.py:29-40`, `store.py:72-80` | the worker runs the unmodified `PqJobs._run` (`adapters.py:1-19`); a heartbeat thread every `PQ_HEARTBEAT_S`=2 s (`config.py:61`) writes only `progress` into `jobs.doc` (`HEARTBEAT_SQL`); `CLAIM_SQL` sets `started`; the reaper re-queue resets `progress` to 0 (`store.py:84-86`) |

So `progress` is a **fixed-weight pipeline** value, not time: 50 % means "about 9 % of the pairs scored"
((0.50 − 0.45) / 0.55), not half the work. The cluster UI and the lab UI run the same formula.

## 2. Why it is wrong: the observed curve

Job `1795588757-55bd9e40`: reference 1080p59.94 H.264 4:2:2 10-bit, output 1080p59.94 HEVC 8-bit, 103 s each
(≈ 6 190 pairs; the 600 s cap does not bind), model `4k` (both sides upscaled bicubic to 3840×2160,
`pq.py:5`), extended (VMAF + VMAF NEG + PSNR + SSIM + MS-SSIM, `pq.py:150-158`), 6 threads. Worker pod: request
6 CPU, no CPU limit, 16 Gi limit; it uses 6.5 cores and 8.9 Gi; the node (≈ 96 cores) is at 11 %, so this run
is CPU-bound in libvmaf, not starved by probes and not I/O-bound.

| elapsed s | progress | UI says | rate, progress/s |
|---|---|---|---|
| 616 | 0.5156 | about 9.6 min left | |
| 646 | 0.5202 | 9.4 min | 1.5e-4 |
| 676 | 0.5224 | 10.3 min | 0.7e-4 |
| 707 | 0.5270 | 10.6 min | 1.5e-4 |
| 737 | 0.5315 | 10.8 min | 1.5e-4 |
| 767 | 0.5337 | 11.2 min | 0.7e-4 |

Mean scoring rate 1.2e-4 progress/s = 2.2e-4 of the pairs per second ≈ **1.35 pictures/s**. Remaining at 767 s:
0.466 / 1.2e-4 ≈ **3 900 s ≈ 65 min**, i.e. the job will take ≈ 75-80 min in total, not ≈ 20. Back-extrapolating
the rate puts the start of scoring at 1-3 min. The failed earlier job of the same pair (`1795587928-b075a6bb`)
stopped at exactly 0.45 three times (three `pq-worker` Jobs reached `BackoffLimitExceeded`), i.e. at the start of
scoring; that crash is a separate issue (Q4), but it also reset `started` and `progress` each time.

Causes, in order of weight:
1. **Wrong stage weights.** Signatures + alignment are 45 % of `progress` but ≈ 3 % of the time here; scoring is
   55 % of `progress` and ≈ 97 % of the time. Linear extrapolation over the whole job assumes progress is
   proportional to time, so at 50 % it predicts "remaining = elapsed" ≈ 9-11 min. The ratio is not a constant:
   scoring cost per picture scales with the scoring size (4k model: 4× the pixels of 1080p), the extended features
   (≈ 5× per the comment at `pq.py:155`), the thread count and the CPU; signature cost scales with decode only.
2. **Cache dependence of the first stage.** A signature cache hit returns `progress(1)` immediately
   (`framealign.py:141-147`); then pre-scoring takes seconds and the linear ETA is even shorter. On the cluster the
   worker's signature cache is read-only (`cache.worker mode=read-only`, `pq_service/cache.py:22-31`), so a cold
   decode is the normal case there; in the monolith a re-run is usually a hit. The same weights cannot fit both.
3. **No time base per stage.** Only one `progress` number and `started` exist; neither the stage, nor its start,
   nor frame counts are published, so the UI cannot compute a per-stage rate even if it wanted to.
4. **Quantisation.** Progress moves every 25 pairs (≈ 18 s here, 0.0022 steps), so a 30 s window sees 1 or 2
   steps: raw rates vary 2× (table). Any rate needs ≥ 60-90 s of samples or an EWMA.
5. **Restarts.** A re-queue or a requeue-on-shutdown resets `progress` to 0 and a new claim resets `started`;
   the attempt number is not shown, so the card silently starts over.
6. Minor: the alignment stage has no intermediate progress (0.40 → 0.45 jump); the tail after the last pair
   (libvmaf flush, JSON parse, result build) has no progress either; host contention would change the rate
   mid-run (not observed here, but the node runs probes and other batch work).

## 3. Proposed improvements (ranked by value / effort)

| # | Change | Value | Effort | Where |
|---|---|---|---|---|
| A | **Stage-aware ETA in the UI**: no ETA before Scoring ("estimating…" + elapsed); in Scoring, rate from the UI's own samples of `progress` (ring buffer per job id across 2 s polls), smoothed (EWMA, half-life ≈ 60 s, or a least-squares slope over the last 3 min); ETA = (1 − p) / rate; shown only after ≥ 60 s and ≥ 3 distinct values in Scoring; shown as a range "about 55-70 min left" (rate ± spread of the window), rounded to 1 min below 10 min and 5 min above; never lower than a floor of 1 min while running; always show "running for X" | fixes the 6× error of this job | S | monolith `app.js` only |
| B | **Worker publishes stage and frames** (additive fields, below) so the UI uses exact frames and stage start instead of guessing from thresholds; survives page reloads (the rate needs no local history) | precise after reload, honest stage names, alignment and tail visible | M | monolith `pq.py`, `worker.py`, `pq_jobs.py`; pq-service `store.py`, `worker.py` |
| C | **Per-picture cost from history**: persist `timings` in the job doc at completion; before Scoring has enough samples (and for queued jobs) estimate `frames_total × median s/picture` of past jobs with the same key (model, extended, scoring W×H, threads), shown as "about 1 h (from 4 similar comparisons)" | useful estimate from the first minute, and for the queue | M | monolith `pq_jobs.py`; pq-service `store.py`/`api.py` (median query) |
| D | Progress every 2 s of time instead of every 25 pairs (`pq.py:235`); show "attempt N of 3" from `attempts` | smoother curve, explains resets | S | monolith `pq.py`; pq-service `store.py` (expose `attempts` in doc) |
| E | Re-weight `progress` itself from measured timings (e.g. scoring .45 → .10) | nicer bar | S | **not recommended**: breaks N-1 (old UI thresholds in `pqPhase` would mislabel stages) and is still wrong on a cache hit; B+C make it unnecessary |

### Data the worker publishes (B, C): additive, N-1 safe

New optional keys in each job doc (`GET /api/pq/jobs`, `GET /api/pq/jobs/{id}`); `progress`, `started` keep
their meaning and weights:

```
stage:          "signatures_reference" | "signatures_output" | "align" | "score" | "finalize"
stage_started:  epoch s of the current stage
frames_done, frames_total: pictures of the current stage (decode: expected pictures; score: pairs)
attempt:        1-based (pq-service: attempts + 1; monolith: 1)
timings (complete jobs only): {stage: seconds}, score_fps, frames, model, extended, width, height, threads, cpus, cache_hit
```

Transport: `worker.py` prints `PROGRESS 0.5315 score 3412 6190`; the existing parser reads `split()[1]` only,
so a new worker under an old `pq_jobs.py` still works, and a new parser accepts the 2-token old form. The
monolith `pq_jobs.py` stores the extra fields on the in-memory job (served as is). pq-service: `HEARTBEAT_SQL`
changes from `jsonb_set(doc,'{progress}',…)` to `doc || jsonb_build_object('progress',…,'stage',…,…)` with
NULL-stripping; `CLAIM_SQL` and both reaper statements also clear `stage*`/`frames*` (so a re-queued job does not
show the stale stage). No schema change (all in `doc`); no API version bump.

Compatibility matrix: old UI + new service: ignores unknown keys, same card as today. New UI + old service (or
old monolith): keys absent → falls back to A (UI-side samples, threshold phases). New UI + new service: uses
`stage`, `stage_started`, frames, and C's prior. Rollback of either side alone is safe.

### Estimator (one definition, used by A and B)

`score_rate` = EWMA of Δframes_done/Δt (or Δp/Δt in fallback) over samples ≥ 10 s apart; `eta = remaining /
rate`; `low/high` = remaining / (rate × (1 ± k·cv)), cv = coefficient of variation of the window, k = 1.5,
clamped to ±10 %..±50 %. Before Scoring: if a history prior exists, `eta = prior_s/picture × frames_total +
expected pre-scoring time`; else "estimating…". Blend prior → measured with weight min(1, scoring_s / 120).
Add a 30 s finalize allowance. Text: `Scoring 9% · about 55-70 min left · running 13 min`.

## 4. Workstreams (disjoint files)

| WS | Files | Content | Ships via |
|---|---|---|---|
| W1 UI | `src/streamscope/static/app.js` (`pqEta`, `pqPhase`, `pqRunText`, sample buffer) | A, plus use of B/C fields when present | web-ui rebuild with a new `BASELINE` (`services/web-ui/prepare-context.sh`), and the monolith |
| W2 worker (monolith) | `src/streamscope/pq.py`, `src/streamscope/worker.py`, `src/streamscope/pq_jobs.py` | stage/frames emission (B), time-based progress (D), `timings` at completion (C) | pq-service rebuild with a new `BASELINE` (`services/pq-service/prepare-context.sh`), and the monolith |
| W3 pq-service | `services/pq-service/src/pq_service/store.py`, `worker.py`, `api.py`, `VERSION`, `CHANGELOG.md` | heartbeat merges the new fields; claim/reap clear them; `attempt`; `GET /api/pq/estimate?model&extended&w&h&threads` or a `prior_s_per_frame` field on running/queued docs (C) | pq-service image |
| W4 tests | `tests/cycle28/*` | below | n/a |

W1 alone delivers the main fix and is source-only. W2 is source-only too but needs W3 for the fields to reach
the cluster UI (the heartbeat writes only `progress` today). W1 must not depend on W2/W3 (fallback path).

Tests:
- **Replay test** (`tests/cycle28/test_eta_replay.py`, node harness as in `tests/cycle21/test_playgate.py:51-58`):
  fixtures of recorded `(t, progress[, stage, frames])` series: this job (cold cache, 4k extended, to be completed
  by the cluster tester when it finishes), a cache-hit run, an HD non-extended run, a restart mid-run. Assert:
  no number before 60 s of Scoring; after that the true remaining time lies in [low, high] for ≥ 80 % of samples
  and the midpoint error is ≤ 25 % after 10 % of the pairs; today's `pqEta` must fail the same fixture (guard).
- W2 unit: `PROGRESS` line formats, old 2-token parsing, `timings` keys, progress emitted at ≤ 2 s spacing
  (fake clock). W3 unit (`services/pq-service/tests/test_worker.py`, `test_store_contract.py` with the memory
  store): heartbeat merges fields, reaper clears them, old doc without fields serialises unchanged.
- N-1: new UI against a stub returning the old doc; old `app.js` (baseline) against a doc with new keys.

Cluster verification (cluster tester, one cycle at a time, quiet node): roll pq-service, then web-ui; submit the
same pair (4k, extended) and an HD standard pair; sample `GET /api/pq/jobs` every 30 s; record the card text via
the UI; pass if the range contains the actual finish for ≥ 80 % of samples after 2 min of Scoring and no
estimate is shown before; kill the worker pod once (reaper re-queue) and check the card shows attempt 2 and
"estimating…"; roll back web-ui then pq-service to the previous digests and check the cards still render.

## 5. Open questions (recommended default first)

1. Show a range or a single number? **Range** ("55-70 min"), collapsing to one number when the spread < 2 min.
2. Use history priors (C) at all, and how far back? **Yes, last 20 completed jobs per key, median**; no prior
   when fewer than 2 matches.
3. Show an estimate on queued jobs (sum of priors of jobs ahead)? **Not in this cycle**; queue position only.
4. The 3 crashes at progress 0.45 of `1795587928-b075a6bb` (start of 4k extended scoring; memory limit 16 Gi):
   investigate in a separate cycle? **Yes, separately**; this cycle only makes the resets visible (attempt N).
