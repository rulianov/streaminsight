# Cycle 27 W3: ts-analysis non-TS refusal

`ts_analysis.api` `_submit` refuses a resolved file whose suffix (lower-cased) is not in `TS_EXTENSIONS`
(`.ts .mpg .mpeg .m2ts .mts .trp`, service-local copy of the monolith `MEDIA_EXTENSIONS`) with `ValueError(NOT_TS_REASON)`,
which the existing guard answers as 400 `{"error": ...}` on `POST /api/analyze` and `POST /v1/analyses`.
Text: "Transport analysis needs an MPEG-TS file (.ts, .m2ts, .mts, .mpg, .mpeg, .trp)" (design section 2.2).
Runs after the unchanged `resolve_media`, so other 400 texts and pq/ `.ts` acceptance are unchanged.
Tests: `tests/test_api.py` (pq parity test drops `clip.mxf`; new `test_post_analyze_refuses_non_ts_files_with_the_monolith_text`).
Versions are bumped by the release step.
