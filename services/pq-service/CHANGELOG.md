# Changelog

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
