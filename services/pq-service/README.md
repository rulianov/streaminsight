# pq-service

Picture-quality (VMAF/PSNR/SSIM) comparison service extracted from the streamscope monolith in migration
cycle 2. Design: [`docs/design/cycle2-pq-service.md`](../../docs/design/cycle2-pq-service.md). Chart: `deploy/pq-service/`.

## How it reuses the monolith

`streamscope` (git baseline `1eab3b9`, unmodified) is pip-installed in the image. `pq_service.adapters` supplies
the plain attributes `PqJobs` methods use, and calls the original functions unbound:

| Role | Adapter | Original calls |
|---|---|---|
| pq-api | `Catalog` | `PqJobs.resolve/files/probe/csv`; `PqJobs.submit(_Submission, body)` (per request, collects the job docs, then `store.insert_jobs`) |
| pq-worker | `RunAdapter` | `PqJobs._run` (subprocess `python -m streamscope.worker pq`, progress parsing, 12 h timeout, error mapping, re-queue on stop) and `PqJobs._kill` (`killpg`) |

## Processes (`python -m pq_service <role>`)

- `api` : HTTP on `PQ_HTTP_PORT` (8080), `/healthz`, `/readyz`, the 7 `/api/pq/*` routes, plus the reaper thread.
- `worker` : claim one queued job, heartbeat every `PQ_HEARTBEAT_S`, run, save, exit 0 (also when the comparison failed).
- `report-worker` : claim one queued PQ report, render it (HTML/CSV/XLSX, PDF when WeasyPrint/Pango load), write
  `PQ_RESULTS_DIR/reports/<id>/`, save, prune, exit 0 (cycle 20 W6; KEDA ScaledJob `pq-report`).
- `migrate` : create/upgrade the schema (idempotent, advisory lock). Helm runs it as a pre-install/pre-upgrade hook.

## Configuration (env)

`PQ_DB_URL` (required), `PQ_DB_SCHEMA` (public), `PQ_ROOTS` (JSON `[[label, path], ...]`, ordered),
`PQ_CACHE_EXCLUDE`, `PQ_RESULTS_DIR`, `PQ_WORK_DIR`, `PQ_THREADS` (6), `PQ_HTTP_PORT`, `PQ_HEARTBEAT_S` (2),
`PQ_STALE_S` (90), `PQ_REAP_INTERVAL_S` (30), `PQ_MAX_ATTEMPTS` (3), `PQ_AUTO_MIGRATE=1` (API migrates at start),
`POD_NAME`, `PQ_SIG_CACHE_DIR` (alignment signature cache of cycle 21; default `PQ_CACHE_EXCLUDE`, the read-only
shared cache: hits are reused, writes are skipped; empty = per-pod cache in `PQ_WORK_DIR`). Logs are JSON lines on stdout.

Reports (cycle 20 W6): `PQ_CATALOG_URL` (media-catalog, live metadata, 2 s), `PQ_INSPECTOR_URL` (media-inspector,
worst-segment thumbnails), `PQ_REPORTS_MAX_BYTES` (5 GiB), `PQ_MAX_REPORTS` (200), `PQ_REPORT_TZ` (UTC). API contract:
[`docs/design/cycle20-w6-report-api.md`](../../docs/design/cycle20-w6-report-api.md).

Comparison sets (cycle 20 W4): `PUT /api/pq/batches/{batch}` `{name}`, `DELETE /api/pq/batches/{batch}`, and the
internal in-use check `GET /v1/in-use?path=` -> `{in_use, reason, jobs}` (media-catalog `CAT_INUSE_URLS`).

MPTS (cycle 26, [`docs/design/cycle26-pq-mpts.md`](../../docs/design/cycle26-pq-mpts.md)): all logic is in the baseline (`streamscope.mpts`, `pq_jobs`), so the
routes are unchanged and only gain optional fields (additive; an unknown request key is ignored, as before):

| Route | Change |
|---|---|
| `GET /api/pq/probe?path=` | adds `streams[].pid/program`, `mpts`, `probe` (`default`/`deep`), `programs[]` (service_id, name, provider, pmt_pid, pcr_pid, video, audio), `audio[]` |
| `POST /api/pq/jobs` | each side (`reference`, `outputs[]`) accepts `program` (service_id), `video_pid`, `audio_pid` (label only) and an echoed `selection`; precedence video_pid > program > stream. An MPTS with several video services and no choice is refused (400, the message lists the services). SPTS and non-TS bodies behave as before |
| `GET /api/pq/jobs`, `/{id}` | a side carries `selection` (stored in the `doc` jsonb; no migration) only for MPTS files or when the client chose a service/PID; results add `selection`, `program_bitrate_kbps`, `video_bitrate_kbps`; `summary.service` |
| `GET /api/pq/jobs/{id}/csv` | file name gets `-s<service_id>` / `-pid<pid>` for MPTS sides |

## Tests (offline)

```bash
python -m venv .venv && . .venv/bin/activate
pip install "psycopg[binary]==3.2.13" numpy psutil pgserver      # pgserver is optional: a throwaway PostgreSQL
pip install ../../build-context/pq-service/baseline              # or PYTHONPATH=<git archive 1eab3b9 src>
PYTHONPATH=src python -m unittest discover -s tests -t .
```

The store contract suite runs against an in-memory fake always and against real PostgreSQL when `PQ_TEST_DB_URL`
is set or `pgserver` is installed (otherwise those classes are skipped). The baseline PQ tests
(`tests/test_pq.py`, needs ffmpeg) run in the image: `python -m unittest discover -s /opt/pq-service/baseline/tests -p test_pq.py`.

## Build

```bash
services/pq-service/prepare-context.sh        # build-context/pq-service from baseline 1eab3b9 + this directory
deploy/kaniko/build.sh pq-service build-context/pq-service 1.0.0-<sha7>
```
