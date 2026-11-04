# Changelog

## 1.1.0
- Additive (cycle 12): `PUT /v1/files/meta` accepts an optional `source` text (the "Live recording of input X" line legacy stores next to a capture,
  written by probe pods). Absent or empty keeps the stored value, a non-text value or one longer than 8192 characters is a 400.
  Everything else is unchanged: `POST /api/capture/meta`, the importer, the write-through to legacy-core and the parity tests are untouched.
- `GET /v1/in-use` of probe-gateway 1.1.0 can be added to `CAT_INUSE_URLS` (values only, no code change).

## 1.0.2
- Fix (found by the cycle 5 cluster tester): any upload larger than about 1 GiB OOM-killed the container (exit 137, anon RSS ~40 MiB) because
  the pages written to NFS stay dirty/unstable and are charged to the container's memory cgroup until a COMMIT (kernel cgroup writeback does
  not cover NFS; a client writes faster than NFS commits, so a background sync is not enough). tus PATCH and a `SyncedBody` request-body wrapper
  (for the unmodified legacy `_upload`) start an asynchronous fsync + cache drop every 128 MiB (`Flusher`, double-buffered: at most two windows
  dirty, the writer waits for the previous flush = back-pressure, receive and NFS COMMIT overlap). Measured on this share (1 GiB, one stream):
  window 16 MiB 5.8 MiB/s, 64 MiB 16.9, 128 MiB 24.8, 256 MiB 24.1; no sync at all gets killed at the 1 GiB memory limit. 128 MiB it is. New module `writeback.py`, tests in `tests/test_writeback.py`.

## 1.0.0
- First extraction (migration cycle 5) of the media library of the monolith (baseline `1eab3b9`, v0.14.0):
  `GET /api/files`, `GET /api/capture/download` (Range), `POST /api/capture/meta`, `DELETE /api/capture`, `POST /api/upload`
  (raw body, `X-Filename`, `X-Capture-*`, 50 GiB cap); same JSON shapes, status codes and error texts.
- Runs the **unmodified** `streamscope` code: the handler subclasses `streamscope.app.ApiHandler` and reuses `_upload`,
  `_serve_file`, `_send`, `_json`, `_query`; `MonitorManager.list_media / resolve_media / capture_download / set_capture_meta`,
  `clean_capture_meta` and `MEDIA_EXTENSIONS` unbound, on a duck-typed manager. Only the validation half of `delete_capture` is copied
  (`adapters.validate_deletable`); `tests/test_identity.py` pins every reused function and the copy by sha256 of the source.
- `capture_meta` lives in PostgreSQL (database `catalog`). Bridge until cycle 12: an importer polls legacy-core's `GET /api/files`
  (every `CAT_IMPORT_INTERVAL_S`, and on demand before a listing that shows a newer file), and catalog writes are written through to
  legacy-core's `POST /api/capture/meta` (retried 1/5/30 s).
- `DELETE /api/capture` validates as legacy does, asks the in-use checkers (`CAT_INUSE_URLS`, contract in `api/openapi.yaml`), then
  delegates the unlink to legacy-core and passes its answer through byte for byte; 503 `legacy-core is unavailable; try again` if it is down.
- Resumable uploads: tus 1.0.0 (core, creation, expiration, termination) on `/v1/uploads`. Partial data in `.staging/<uuid>.part` on
  the same NFS export as `uploads/`, session state in PostgreSQL with a PATCH lease (423 while another request writes), the offset is
  `fstat` of the part file, finishing is one atomic rename, the janitor completes anything a crash left behind.
- Upload analysis: `POST /api/analyze` through the gateway Service (`CAT_ANALYZE_URL`), so it follows whichever service owns the route.
- Additions: `/v1/files`, `/v1/files/meta`, `/v1/files/content`, `/v1/resolve` (internal), `X-Served-By: media-catalog`, `X-SI-Pod`,
  `/healthz`, `/readyz` (staging writable, roots readable, database), `/internal/status`.
- Deliberate differences from the monolith: a failed `POST /api/upload` closes the connection (an unread body must not corrupt a reused
  gateway connection); a database outage returns 503 `{"error":"database unavailable"}`.
