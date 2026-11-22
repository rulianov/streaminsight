# Changelog

## Unreleased (cycle 20 W4, planned 1.1.0 part 1; version and BASELINE are set by the main session)
- Re-baseline ready for the cycle 20/21 monolith code: `RunAdapter.cache_dir` (signature cache passed to `pq.run`),
  new env `PQ_SIG_CACHE_DIR`; worker tests pass against the new `PqJobs._run`.
- Comparison sets: `POST /api/pq/jobs` accepts `batch_name`, `batch` (append) and per-side `meta` snapshots (validation
  runs in the unmodified `PqJobs.submit`; `_Submission._batch_name` looks the set up in PostgreSQL). New
  `PUT /api/pq/batches/{batch}` (rename, `jsonb_set` on every job of the set) and `DELETE /api/pq/batches/{batch}`.
  A worker's final save keeps the row's `batch_name`, so a rename during a run is not reverted.
- `GET /v1/in-use?path=` for media-catalog library deletes (queued or running jobs using the file).
- CSV file name from the snapshot titles when present (`streamscope.pq_jobs.csv_name`).
- Image build pinned with `constraints.txt` (legacy-core freeze, same as media-batch).

## 1.0.0
- First extraction (migration cycle 2) of the picture-quality comparison feature of the monolith
  (baseline `1eab3b9`, v0.14.0): `GET /api/pq/files`, `GET /api/pq/probe`, `GET|POST /api/pq/jobs`,
  `GET|DELETE /api/pq/jobs/{id}`, `GET /api/pq/jobs/{id}/csv`, same JSON shapes, status codes and error texts.
- Runs the **unmodified** `streamscope.pq_jobs.PqJobs` code (validation, ffprobe, run loop, kill logic, CSV)
  through thin adapters; the baseline package is installed into the image from `git archive 1eab3b9`.
- Job queue and state in PostgreSQL (database `pq`, table `jobs`, `FOR UPDATE SKIP LOCKED`); result files on an
  NFS volume. Workers are one Kubernetes Job per comparison (KEDA ScaledJob, max 1 at a time).
- Cancel = delete the row; the worker kills the comparison process group at its next heartbeat (2 s).
- Worker crashes are re-queued by the API reaper after 90 s without heartbeat, at most 3 attempts, then `failed`
  (the monolith retries without limit).
- Deliberate differences from the monolith: header `X-Served-By: pq-service`; a JSON body that is not an object
  returns 400 instead of dropping the connection; database outage returns 503 `{"error":"database unavailable"}`;
  `/healthz` and `/readyz` endpoints.
