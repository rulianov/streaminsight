# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Transport streams in the upload folder (FTP, SFTP, SMB; including `inbox/other`) are listed in TS Analyzer.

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
- No changes of its own; released with the product version.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.5.0 (cycle 32 WP2)
- Content decides for uploads (design docs/design/cycle32-upload-ux.md section 5, same rule as cycle 27 `tsdetect`). Creation: any plain file name is accepted; known non-media extensions (`.txt`, `.json`, `.csv`, ...) are refused with 400 "“x.txt” is not a video file". PATCH: when the first 2 KB (or the whole file when smaller, judged by extension then) have arrived, `streamscope.uploads.check_upload_head` decides: target `uploads` must be an MPEG transport stream (whatever the extension), the `pq-*` targets keep video extensions unchecked and need a transport stream for any other name. Otherwise 415 `{error}` + `Connection: close`, the upload is failed and the part file deleted.
- `OPTIONS /v1/uploads` adds `X-SI-Content-Check: ts-head` (additive; `X-SI-Targets`, `Tus-Max-Size`, 413, 507, 409 unchanged). No schema change.
- Needs a streamscope baseline that contains `check_upload_head` and `non_media_message` (monolith 0.22.0): move `BASELINE` in `prepare-context.sh` (done by the release step). Rollback to 1.4.0 is safe.

## 1.4.0 (cycle 30)
- `PUT /v1/files/meta`: an `origin` with `kind == "capture"` (member of a capture group, design docs/design/cycle30-multi-capture.md 4.3) may be up to 16 KiB serialized (other origins keep the 4096-byte limit) and, when it has a `group`, that must be an object. Written through the extended partial upsert (`update_media_meta`), never through the identity-pinned `set_capture_meta`; round trips through `GET /v1/files/meta`, `/api/files` and `/api/library`. The 1.1.0 body (no `origin`) is unchanged.

## 1.3.1 (cycle 27)
- Cycle 27. Baseline with `tsdetect` and the cycle 27 library rules (TS recognised by content, pq/references and pq/outputs are TS roots); identity pins follow.

## 1.3.0 (release 1.5)
- Cycle 16a. `config.legacyUrl: ""` now switches legacy off (chart renders it verbatim; an unset value keeps the default URL); with legacy off `DELETE /api/capture` unlinks the file itself after the same validation and in-use checks. Rebuilt on baseline 59a07b5 (monolith 0.18.0): the `_serve_file` identity pin follows the cycle 24 race fix.

## 1.2.0 (release 1.2, 2026-11-22)
- Needs a streamscope baseline that contains cycles 20-23 (`streamscope.library`, `streamscope.uploads`, `clean_media_meta`):
  move `BASELINE` in `prepare-context.sh` (and the Dockerfile label) to the merge commit; 1eab3b9 no longer imports.
- Schema v2 (expand only, `migrate` Job): `capture_meta` gains `role, tags, settings, raw, origin, sha256, sha256_size,
  sha256_mtime` (the monolith's columns, JSON ones as jsonb) and `uploads.target_id`. 1.1.0 names its columns: rollback is safe.
- `/api/library`, `/api/library/meta` (GET/PUT), `/api/library/meta/bulk`, `DELETE /api/library/file`: the monolith's
  `Library`/`LibraryRoots` reused unchanged on the duck-typed manager; deletes ask every `CAT_INUSE_URLS` checker (503 when
  one does not answer). `/api/files` rows carry the new keys (parity with legacy-core 0.16.0).
- `PUT /v1/files/meta`: a body with any extended key is a partial update (media-ingest, inbox, checksums); the 1.1.0 body is
  unchanged. `GET /v1/files/meta` answers the library row (all fields, `effective_role`, `sha256_verified`).
- Bridge: the importer copies the extended columns from legacy-core >= 0.16.0 (feature: `role` in its rows) and the
  write-through then uses `PUT /api/library/meta` with every editable field; with an older legacy-core nothing changes.
- tus: `Upload-Metadata` `target` (uploads | pq-references | pq-outputs | pq-inbox), `role`, `tags`, `settings`; the monolith's
  extension and collision rules (PQ targets never overwrite: 409), per-target `Tus-Max-Size` (`CAT_MAX_PQ_UPLOAD_BYTES`, 2 TiB),
  `X-SI-Targets`, free-space reserve (2 GiB) and `CAT_UPLOAD_QUOTAS` at creation and every GiB written (507), `origin` metadata,
  background SHA-256 (`CAT_CHECKSUMS`). Deliberate difference: a missing `filename` still means `capture.ts` for `uploads`
  (1.1.0 behaviour; the monolith refuses it).
- New env: `CAT_PQ_DIR`, `CAT_MAX_PQ_UPLOAD_BYTES`, `CAT_UPLOAD_QUOTAS`, `CAT_CHECKSUMS`. Chart: HTTPRoute `PathPrefix /api/library`,
  pq-service in `config.inUseUrls`, init container and `storage/si-media.yaml` create `pq/inbox/{references,encodes,other}`.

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
