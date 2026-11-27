# Cycle 16a, catalog workstream: legacy off

- Chart `deploy/media-catalog`: `mc.legacyUrl` renders `config.legacyUrl` verbatim. The default is now an unset key
  (null), which renders `http://legacy-core.<release namespace>.svc.cluster.local` exactly as before (`helm template`
  with default values is byte-identical before/after). An explicit `config.legacyUrl: ""` renders `CAT_LEGACY_URL=""`
  = legacy off. Note: an existing values file that sets `legacyUrl: ""` explicitly used to mean "default"; it now means off.
- `DELETE /api/capture` and `DELETE /v1/files` with legacy off: after `validate_deletable` and the in-use checkers the catalog
  stats and unlinks the file, deletes the `capture_meta` row and answers `{"deleted":true,"path":...,"bytes":N}` (compact
  JSON, 200), the same shape legacy returns. Validation errors, in-use refusals (400) and checker outages (503) are unchanged.
  A file that vanishes between validation and unlink gives the 400 "capture file does not exist or is not a transport stream".
  Not replicated: legacy's in-process recorder-worker and running-analysis checks; the in-use checkers (ts-analysis,
  probe-gateway) cover them.
- Importer and write-through were already inert on an empty URL (`LegacyClient.enabled`); tests pin that.
- Tests: `services/media-catalog/tests/test_legacy_off.py` (8 tests).
