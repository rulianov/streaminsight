# Cycle 28 W3: pq-service implementation notes

Design: `docs/cycle28-pq-eta.md` section B/C. Files: `services/pq-service/src/pq_service/{store,worker,adapters}.py`, tests, CHANGELOG
(heading 1.4.0; VERSION, pyproject and Chart.yaml are left to the main session). `api.py` needed no change: it serves
`catalog.list()` / `catalog.get()`, which now add the keys.

## Data flow
1. Monolith worker (W2) prints `PROGRESS p stage done total`; `PqJobs._run` (unmodified, run through `RunAdapter`) stores
   `stage`, `stage_started`, `frames_done`, `frames_total` on the in-memory job.
2. `Heartbeat.live()` (worker.py) picks those four keys (type-checked; malformed or absent keys are dropped) and
   `PgStore.heartbeat(id, pod, progress, live)` merges them with `doc || jsonb_strip_nulls(jsonb_build_object(...))`.
   An old monolith sends nothing: the SQL then writes `progress` only, as in 1.3.0.
3. `JOB_CLAIM_SQL` removes the four keys and sets `attempt = attempts + 1`. `JOB_REAP_REQUEUE_SQL` and `release()` remove the four
   keys and `attempt` (a queued job shows no stale stage). `attempts` counts reaper re-queues only, so a SIGTERM release re-claims
   with the same attempt number. The report queue keeps the original `CLAIM_SQL` / `REAP_REQUEUE_SQL` (its docs are unchanged).
4. `Catalog._hint` (adapters.py) adds `eta_hint` to queued/running docs on list and get, computed by `adapters.eta_hint`, an
   equivalent of W2's `pq_jobs.eta_hint` (own copy so the service does not depend on the baseline having it): `PgStore.history(model,
   extended)` returns up to 200 newest complete jobs `{status, finished, created, timings}`; those whose `timings` match threads
   (`Catalog.threads` = cfg.threads, None = any) and have `score_fps > 0` are kept (last 20); fewer than 2: no key. Result
   `{samples, s_per_frame, pre_s, tail_s[, seconds]}`; `seconds = pre_s + s_per_frame * frames_total + tail_s` only in stage `score`
   with `frames_total`. One history query per distinct (model, extended) per list call. Completed docs are not touched.

## Contract with W2 and W1
- Relies on W2 writing `timings` (stage seconds, score_fps, model, extended, threads) into the completed job doc; it reaches the row
  through the worker's final save. Without it `eta_hint` never appears. Width/height are not matched (unknown for queued jobs).
- W2's `_run` needs no new attributes on `RunAdapter` (checked against aea218c).
- Keys: `stage` in {signatures_reference, signatures_output, align, score, finalize} is passed through unvalidated (any non-empty string).

## N-1
- Old worker + new service: heartbeat has no live fields, doc gains only `attempt`.
- New worker + old service: the old SQL ignores the extra argument path (not applicable: worker and API ship in one image).
- Old UI: ignores unknown keys. New UI + old service: keys absent.
- Rollback: the extra keys live in `doc` rows; the old image reads and rewrites them harmlessly (save_from_worker writes the whole job dict).

## Tests
`tests/test_store_contract.py` (memory and PostgreSQL): heartbeat merge and NULL handling, old worker adds no keys, claim/re-queue/release
clear and attempt counting, history ordering and filters. `tests/test_api.py`: `eta_hint` additive, needs 2 samples, absent on completed docs, `seconds`.
`tests/test_worker.py`: `Heartbeat.live()` and the beat passing the fields to the store.
