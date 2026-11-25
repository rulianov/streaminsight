# Cycle 28 W2: monolith PQ worker side (implementation)

Files: `src/streamscope/pq.py`, `worker.py`, `pq_jobs.py`; tests `tests/cycle28/test_pq_progress.py`.

## Wire format (worker stderr)

`PROGRESS <p>` (old) or `PROGRESS <p> <stage> <done> <total>` (new). `p` keeps its old weights (0-.25 reference
signatures, .25-.40 output, .40-.45 align, .45-1 scoring). Old parsers read `split()[1]` only. Stage values:
`signatures_reference`, `signatures_output`, `align`, `score`, `finalize`. `total` 0 = unknown (align: always 0).
A line is also printed at each stage start (done 0), so the stage start is seen at once.
Parser: `pq_jobs.parse_progress(line)`; a malformed extension is ignored and the progress token still counts.

## Job fields (additive, absent when unknown)

While running: `stage`, `stage_started` (epoch s, set when the stage is first seen by `_run`), `frames_done`,
`frames_total` (omitted when total unknown), `attempt` (monolith: 1; set by the claim loop, not by `_run`),
`eta_hint` (only when history exists). All are removed when the run ends (complete, failed, cancelled, re-queued)
and on reload after a restart. `progress`, `started` and every other key are unchanged.

On a complete job: `timings` = `{signatures_reference, signatures_output, align, score, finalize (seconds),
score_fps, frames, model, extended, width, height, threads, cpus, cache_hit}`; `cache_hit` is true when both
signature stages took under 1 s. Stored in the job meta, not in the result file.

## History estimate

`pq_jobs.eta_hint(jobs, model, extended, threads, frames=None, width=None, height=None)`: last 20 complete jobs
(newest `finished`) with `timings` and the same model, extended, threads (and width/height when given), None
below 2. Returns `{samples, s_per_frame (median 1/score_fps), pre_s (median of the 3 stages before scoring),
tail_s (median finalize), seconds (pre_s + s_per_frame*frames + tail_s, only with frames)}`. `PqJobs._loop`
publishes it as `eta_hint` on the running job (without `seconds`; `seconds` is added when the score stage
reports its `total`). Queued jobs get none.

## Time-based progress (D)

`measure` reports at pair 0 and then at most every `pq.PROGRESS_INTERVAL_S` = 2 s (was every 25 pairs).

## For the pq-service coder

`RunAdapter` uses the unbound `PqJobs._run` with a stand-in `self`: the new code in `_run` uses only module
functions (`parse_progress`, `_note_stage`, `_job_timings`) and writes `stage*`, `frames_*` (cleared in `finally`)
and `timings` on the job dict; it does not touch `attempt`/`eta_hint` (the claim loop in the monolith owns those;
the service sets `attempt` itself). `job["timings"]` reaches the service only through the final doc save.

## Verification limits

Python 3.14 only, and numpy was not installed on this machine, so the existing PQ tests (`tests/test_pq.py`,
`test_pq_report.py`, cycle21 framealign) could not be run; the new tests use a numpy stand-in when numpy is
missing. The real `pq.run`/`measure` emission was not run against ffmpeg/libvmaf.
