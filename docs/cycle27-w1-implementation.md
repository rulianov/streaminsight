# Cycle 27 W1: monolith backend (implementation)

* `src/streamscope/tsdetect.py` (new): `is_mpegts(path)` detects MPEG-TS by content (4 sync bytes at +188, or +192 for
  m2ts, within the first 2 KB, leading junk allowed); files under 753 bytes fall back to `TS_EXTENSIONS`; empty or
  unreadable is False; cached by (path, size, mtime_ns), LRU of 20000. Public: `is_mpegts`, `sniff_bytes`,
  `clear_cache`, `TS_EXTENSIONS`, `NOT_TS_MESSAGE`, `SNIFF_BYTES`, `MIN_PACKETS`.
* `library.py`: pq-references and pq-outputs are TS roots (pq-inbox stays out); `kinds.ts` = TS root and `is_mpegts`
  for every file. Files with an extension outside `LIBRARY_EXTENSIONS` are listed only when they are TS by content, in a
  TS root, and not a known non-media extension (`NON_MEDIA_EXTENSIONS`). `Library.delete` accepts them too.
* `monitor.py`: `resolve_media` accepts a TS-by-content file in pq roots whatever its extension; `analyze_async`
  refuses non-TS content with `NON_TS_ANALYZE_MESSAGE` (400).
* `app.py`: `DELETE /api/capture` runs the library in-use checks (PQ queue) first.
* Unchanged: `/api/files`, `/v1/files`, `/api/pq/files`, upload name filters (tus targets, inbox watcher,
  `PqJobs.resolve`), which still gate by extension.
* Tests: `tests/cycle27/test_tsdetect.py`, `tests/cycle27/test_visibility.py`, `tests/test_library.py`.
