# Changelog

## Unreleased (cycle 21 W5, planned 1.1.0; the main session sets VERSION and BASELINE)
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
