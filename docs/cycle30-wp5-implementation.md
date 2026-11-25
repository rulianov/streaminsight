# Cycle 30 WP5: media-catalog 1.4.0 (origin on PUT /v1/files/meta)

Design: docs/cycle30-multi-capture.md 4.3 and 10 (WP5).

## What changed (services/media-catalog only)
- `api.py` `clean_v1_meta`: `origin` limit is 16384 bytes serialized when `origin.kind == "capture"`, 4096 for every other origin (existing writers: inbox, upload, media-ingest are unchanged). If a capture origin has `group`, it must be an object. Errors keep the existing style: `origin must be an object of at most <N> bytes`, `origin.group must be an object`.
- No store or adapter change: a body with `origin` already takes the extended path (`update_media_meta`, partial upsert of exactly the given columns, with write-through for editable fields). `set_capture_meta` (pinned) is not touched; `tests/test_identity.py` is unchanged and passes.
- The probe's five 1.1.0 keys plus `origin` therefore work in one call; a later 1.1.0-style body without `origin` keeps the stored origin.
- Round trip: `GET /v1/files/meta`, `/api/files` (`files[].meta.origin`) and `/api/library` (`files[].meta.origin`) return the stored object, as the monolith (full row under `meta`).
- `api/openapi.yaml`, `CHANGELOG.md`, `VERSION` and `pyproject.toml` = 1.4.0. Chart versions are the main session's.

## Tests
`tests/test_library.py::test_v1_put_capture_origin_round_trip_and_limits` (round trip through the three views, replace on second write, kept when absent, 10 KB capture origin accepted, 17 KB refused, 5 KB non-capture refused, non-object group, non-object origin). Whole suite with a local PostgreSQL 17: 115 passed.

## Deviations / notes
- "Only for kind == capture" is read as `origin.kind`: other origin kinds stay accepted (inbox/upload writers need them) with the old 4 KiB cap rather than being refused.
- Old (pre-1.4.0) catalogs accept origin up to 4 KiB, so a group origin with many members may be refused there: deploy WP5 before WP3, as designed.
