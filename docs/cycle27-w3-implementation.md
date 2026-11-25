# Cycle 27 W3: ts-analysis non-TS refusal (by content)

`ts_analysis.api` `_submit` refuses a resolved file when `streamscope.tsdetect.is_mpegts(path)` (baseline, W1) is false, with
`ValueError(NOT_TS_REASON)`, answered 400 `{"error": ...}` on `POST /api/analyze` and `POST /v1/analyses`.
Text: "Transport analysis needs an MPEG-TS file (a transport stream with 188- or 192-byte packets, whatever the file extension)".
Runs after the unchanged `resolve_media`, so other 400 texts are unchanged. The extension does not matter; an mp4 named .ts is refused.
Tests: `tests/test_api.py` (pq parity test drops `clip.mxf`; `test_post_analyze_recognises_ts_by_content`). `tests/__init__.py` installs a
stand-in `streamscope.tsdetect` only when the baseline lacks the module; remove it once BASELINE contains W1.
Versions are bumped by the release step.
