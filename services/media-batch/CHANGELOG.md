# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- No changes of its own; released with the product version.

## 2.3.0
- Evidence packages (`/api/evidence`): the last 60 s of a channel as a zip with summary, report, picture, timeline, analysis and stream file; optional automatic saving (off by default).

## 2.2.0
- Fixed: measuring audio levels failed on a completely silent file.
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.1.0
- Fix: A/B registration could pick the wrong crop candidate.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.2.4 (cycle 34)
- Fix (cycle 34, `docs/design/cycle34-pq-sync-rootcause.md`): a short, weakly supported lag excursion that returns to the same lag (false 3-picture repeat + drop on 30p-doubled, fine-detail content) is pruned (`framealign._prune_weak_switches`, `EXCURSION_RATIO`). Alignment method string `framealign-v2.1`. Needs monolith baseline 0.22.4.

## 1.2.3 (cycle 29)
- Video Inspector auto-align: the picture rate is measured over windows of 120 pictures instead of the median of single 90 kHz tick intervals, which at 59.94 fps flipped between 59.92, 59.94 and 59.96 and made two 60000/1001 files look like different rates ("requires matching frame rates"). Same-rate files now agree to 1e-5; real rate differences still refuse.

## 1.2.2 (cycle 27)
- Cycle 27. Rebuilt on the baseline with TS-by-content `resolve_media` (identity pin follows). No behaviour change for existing file types.

## 1.2.1
- Baseline monolith 0.18.0 (cycle 26 probe changes). No service code change. Chart 0.3.1.

## 1.2.0
- Cycle 24: media-cache cleaning (monolith 0.17.0 baseline). Chart 0.3.0.
- Needs the cycle 24 baseline: move `BASELINE`. Older baselines: `/v1/cache/*` answers 501.
- Cache owner of `index/`, `audio/`, `align/` (catalog in the MB schema, `migrate` adds `cache_*`, one leader-elected cleaner in the API);
  alignment/caption job pods lease what they read (`cache_job` run_job parameter, not part of the job identity).
- `/v1/cache/results` and `/v1/cache/results/clean` (typed DELETE): alignment results whose source files are all gone; `media-jobs/` is
  never cleaned automatically. `PgStore.active_keys`.
- The handler binds the monolith's `_serve_handle`/`_serve_open` (`_serve_file` opens once). Identity pins re-reviewed
  (`MediaJobs.request/.status`, `MonitorManager.audio_levels`; keys unchanged).
- Chart: `cacheManagement.enabled`, `cacheManagement.defaults`.

## 1.1.1 (chart 0.2.1)
- In-image unit run (python as PID 1, default AppArmor profile, no PostgreSQL) had 3 failures, all environment-only: kill(2) is refused, so the
  self-SIGTERM of `test_sigterm_requeues_the_job_and_kills_descendants` and `test_sigterm_audio_keeps_running_doc` never arrived and
  run_job's timeout `killpg` in `ProcessGroupKillTest` could not stop the grandchild (it ran its full `sleep 300`). These tests now skip
  with the reason when a probe (`tests/sigprobe.py`) finds signals refused.
- Test race fixed: `test_late_completion_after_reap_does_not_overwrite` / `test_reaped_worker_kills_its_job_and_writes_nothing` (PostgreSQL)
  aged the heartbeat and reaped in two steps; the worker's 50 ms heartbeat could land in between, so nothing was reaped. They retry now.

## 1.1.0 (release 1.2, 2026-11-22)
- Needs a streamscope baseline with cycle 21 (framealign) and cycle 23: move `BASELINE` in prepare-context.sh.
- `POST /api/media/align`: the monolith's v2 request fields `allow_rate_conversion` (bool) and `anchors` (<= 50
  `{a_frame, b_frame}`), and `"method": "framealign-v2"` in the job params (new job keys; old cached results are not reused).
  Error texts as the monolith. The worker passes the params to the unmodified `run_job` (framealign).
- `MB_PQ_DIR` (default `/var/lib/streamscope/pq`, chart `pqDir`): PQ references/outputs are media, as in the monolith.
- The handler also takes `_send_json_bytes` / `_accepts_gzip` from ApiHandler (cycle 23 W3 `_json`); without them every
  JSON answer failed against the new baseline.

## 1.0.1
- Test-only fix (cycle 3 tester): `ProcessGroupKillTest.test_timeout_kills_grandchildren` treated a killed grandchild that
  is still a zombie as alive. With python as PID 1 (container entrypoint, no reaper) the orphaned, killed `sleep` stays a
  zombie (state Z) until the container ends and `os.kill(pid, 0)` succeeds on it, so the test failed in a one-shot pod
  although the process group was killed. The test now reads `/proc/<pid>/stat` and accepts `Z`. No runtime change: in a
  worker pod the same zombies exist after a kill but are harmless (verified by `tests/cycle3/02-unit-in-image.sh`).

## 1.0.0
- First extraction (migration cycle 3) of the batch media analysis of the monolith (baseline `1eab3b9`, v0.14.0):
  `POST /api/media/align`, `POST /api/media/captions`, `GET /api/media/jobs/{key}`,
  `GET /api/media/captions/{key}/{file}`, `GET|POST /api/audio`; same JSON shapes, status codes and error texts.
- Runs the **unmodified** `streamscope` code (`MediaJobs.status/artifact`, `MonitorManager.resolve_media`,
  `worker.run_job`, the alignment, caption and audio analysers, the `ApiHandler` HTTP helpers) through thin adapters.
  Only `MediaJobs.request` and `MonitorManager.audio_levels` could not be reused (each starts an in-process thread):
  their key derivation and branching are copied, pinned to the originals by `tests/test_identity.py`.
- Align/captions key identity uses `"version": 2` (legacy 1); the audio key is unchanged.
- Queue and job state in PostgreSQL (database `mediabatch`, table `jobs`, `FOR UPDATE SKIP LOCKED`); results and
  caches are files on an NFS volume with the legacy layout. Workers are one Kubernetes Job per claimed row
  (KEDA ScaledJobs: align+captions max 1, audio max 2).
- Worker crashes are re-queued by the API reaper after 90 s without heartbeat, at most 3 attempts, then `failed`
  (`the media worker stopped unexpectedly <n> times`; the monolith loses in-memory jobs on restart).
- Deliberate differences from the monolith: header `X-Served-By: media-batch`; a JSON body that is not an object
  returns 400 instead of dropping the connection; database outage returns 503 `{"error":"database unavailable"}`;
  `/healthz` and `/readyz`.
