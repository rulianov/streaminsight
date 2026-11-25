# Cycle 32 WP2: server-side upload content check (implementation)

Design: `docs/cycle32-upload-ux.md` sections 5 and 8 (defaults of section 12 approved). Branch `worktree-agent-a1dc0b78c790c8e78`.

## What changed

| File | Change |
|---|---|
| `src/streamscope/uploads.py` | New module-level helpers `non_media_message(name)`, `check_upload_head(target, name, head)`, constants `CONTENT_CHECK = "ts-head"`, `HEAD_BYTES = 2048`, `PQ_NOT_VIDEO_MESSAGE`. New hook `TusUploads._head_check` (base returns None) called at the end of `_write`; a non-None text ends the upload (`_end(..., "failed", text)`, part deleted, hash dropped) and raises `TusError(415, text, close=True)`. New class `ContentCheckedUploads(TusUploads)`: opens the extension filter of every target (`extensions = ("",)`), refuses non-media names in `create` (400), adds `X-SI-Content-Check: ts-head` to OPTIONS, implements `_head_check`. |
| `src/streamscope/app.py` | `ApiHandler.tus = ContentCheckedUploads(...)` (import added). |
| `services/media-catalog/src/media_catalog/tus.py` | `TusService.create`: `non_media_message` (400) then `safe_name(..., ("",))`; `options` adds the header; `_write` runs the new `_head_check` (shared `check_upload_head`) before `commit_offset`, on 415 `set_failed` + part unlink; `Target.extensions` unchanged (still equal to the monolith's raw targets). |
| `services/media-catalog/api/openapi.yaml`, `CHANGELOG.md`, `VERSION`, `pyproject.toml` | 1.5.0 (the service `pyproject.toml` version string was the only other 1.4.0). |
| tests | `tests/cycle32/test_upload_content.py` (13 tests), `services/media-catalog/tests/test_tus.py` (+9, 5 adapted). |

## Rules (identical in both implementations)

* Creation: a name whose extension is in `library.NON_MEDIA_EXTENSIONS` gives 400 `“x.txt” is not a video file` (curly quotes, name reduced to its base name), for every target. Any other plain name is accepted (empty, hidden, `.part`/`.tmp`, over 255 bytes keep `safe_name`'s 400 `unsupported capture file name`).
* PATCH: when the stored size reaches `min(2048, Upload-Length)` and the PATCH started below that offset, the head is read from the part file. `uploads`: must be TS by `tsdetect.sniff_bytes` (188 or 192 spacing), else 415 `tsdetect.NOT_TS_MESSAGE`. `pq-*`: a `VIDEO_EXTENSIONS` name is never checked, any other name must be TS, else 415 `PQ_NOT_VIDEO_MESSAGE` (text of section 5). A head under 565 bytes (a tiny whole file) falls back to `TS_EXTENSIONS` (cycle 27 rule). Later PATCHes (offset past the head) are never re-checked.
* The 415 carries JSON `{error}` and `Connection: close`; the upload row becomes `failed` with the text as `error` (HEAD then gives 410 "upload failed: ...") and the part file is deleted.

## Identity pins

No pinned function was edited. `safe_name`, `TusUploads.__init__` and `TusUploads.create` are pinned in `services/media-catalog/tests/test_identity.py`; the monolith behaviour is added through the subclass `ContentCheckedUploads` (overrides `create`/`options`, wraps `__init__`) and the new hook `TusUploads._head_check` plus the call in `TusUploads._write`; `_write`, `options`, `_head_check` are not pinned. `test_tus_targets_equal_the_monolith` still compares media-catalog's targets with the raw `TusUploads` targets and passes. No repin needed. Consequence: code that instantiates the raw `TusUploads` (tests/test_uploads.py) keeps the old name rule and does no content check; only `app.py` uses the checked subclass (`BaseClassUnchangedTest` pins that).

## Adapted existing media-catalog tests

`a.mp4` to `uploads` is no longer a 400 (replaced by an `a.txt` case); four PATCH tests that sent random or `\x00`/`\x01` bytes as `.ts` now send TS-shaped bytes (`ts_data`), since a non-TS head is now refused.

## Tests run

PostgreSQL 17 scratch instance (`CAT_TEST_DB_URL`, port 54332, stopped/removable in the scratchpad), venv python, `PYTHONPATH` as instructed:

* `tests/cycle32` 13 pass; `services/media-catalog` full suite 124 pass (no skips); media-batch, media-inspector, ts-analysis identity suites pass.
* `tests/test_uploads.py`, `tests/cycle20-26`, `cycle27` (without `ui/test_visibility_ui.py`, a collection basename clash), `cycle30`, `cycle31`: 543 pass, 4 fail, none related: `cycle20/ui/test_pq_ui.py::test_names_tags_phases` (regex on app.js, static untouched), `cycle21 test_crop_and_letterbox`, `cycle31 test_version` (expects root pyproject 0.21.1, merge already has 0.21.2). Not run on a clean main for comparison.
* Whole-tree `pytest tests` does not collect (11 pre-existing module basename clashes); run per cycle folder.

## Notes for the release step (WP4)

media-catalog BASELINE must move to a commit containing `check_upload_head`/`non_media_message` (this branch's merge). Monolith root `pyproject.toml` (0.22.0) untouched here. UI should read the header from `OPTIONS /v1/uploads` (`x-si-content-check`); both servers emit it.
