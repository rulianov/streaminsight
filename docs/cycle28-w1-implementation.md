# Cycle 28 W1: PQ time estimate in the UI (implementation)

Design: `docs/cycle28-pq-eta.md` (sections 3 A-D and "Estimator"). Files: `src/streamscope/static/app.js` only (no CSS/HTML change),
`tests/cycle28/test_eta_replay.py`.

## What changed
- `pqEta` (linear extrapolation over the whole job) is removed. `PqEta` (between `/* PqEta:start */` and `/* PqEta:end */`) is a pure
  estimator: `create()`, `observe(state, job, now)` (called once per 2 s poll in `loadPqJobs`, state per job id in `PQ.eta`),
  `estimate(state, job, now)`, `text(estimate)`.
- No time estimate before Scoring: "estimating time left… · running X". In Scoring a number appears only after >= 60 s and >= 3
  distinct values.
- Rate: least-squares slope over the last 150 s of samples (smooths the 25-pair steps), compared with the cumulative rate; spread =
  8 % + step quantisation + disagreement of the two, clamped to 10-50 %. Range low/high = remaining / (rate (1 +- spread)), plus a 30 s
  finalize allowance, floor 1 min. Rounded to 1 min below 10 min, 5 min above; one number when the spread is < 2 min.
  Text: `Scoring 9% · about 55-70 min left · running 13 min`; hours shown as `2.5-3.0 h` above 120 min.
- Restart: state is dropped when `started` or `attempt` changes or `progress` decreases. `attempt > 1` adds ` · attempt N of 3`.
- Stage name: the new `stage` when present, else the old progress thresholds (`pqPhase` kept as a wrapper).

## Job fields used (design names exactly; all optional)
`stage` (`signatures_reference|signatures_output|align|score|finalize`), `stage_started` (epoch s), `frames_done`, `frames_total`,
`attempt` (1-based), `eta_hint` {samples, s_per_frame, pre_s, tail_s, seconds?} (history prior; ignored when samples < 2; `seconds` used only when s_per_frame is absent; `tail_s` replaces the 30 s allowance). `timings` is not read.
- New service: in `score` with frames, rate = `frames_done / (now - stage_started)` (works right after a page reload, no local
  history) refined by the local slope; the prior is blended in with weight `1 - min(1, scoring_s / 120)`.
- Old service (fields absent): the progress-sample method, units of progress. `finalize` shows "finishing up", no number.
- Old UI ignores the new keys (nothing else changed in the API).

## Not done
Estimates for queued jobs (design question 3: queue position only). Before Scoring no history estimate is shown (user decision).
