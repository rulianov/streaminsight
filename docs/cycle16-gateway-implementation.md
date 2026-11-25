# Cycle 16a gateway: legacy-free mode (D7, G-c)

`config.legacyUrl=""` (env `PG_LEGACY_URL=""`) turns the legacy fallback off. `Context.legacy` is then `None`; no request is ever sent to an empty URL.

| Request | legacyUrl set (unchanged) | legacyUrl="" |
|---|---|---|
| thumbnail / pidstats / capture / capture stop / trigger (POST, DELETE), CR missing or engine=legacy | proxy to legacy-core | `400 {"error":"unknown input"}` (monitor.py:2429 text) |
| any other path/method | proxy to legacy-core | `404 {"error":"not found"}` (request body drained) |
| `/bitrates /srt /series` | `historyUrl`, else legacyUrl | `historyUrl`; if empty too, 404 |
| POST/DELETE/PUT/PATCH `/api/streams*` with `registryUrl` | registry | registry (unchanged) |
| `/v1/probe/*`, engine=probe sources | unchanged | unchanged |

Decisions: engine=legacy CRs are treated like a missing CR (400) because legacy no longer exists; a capture body without a string `stream_id` also gets 400 unknown input. Chart: `PG_LEGACY_URL` uses `quote` only (no `default`), so an empty value renders as `""`; default values render identically (only values.yaml comments changed).

Files: `services/probe-gateway/src/probe_gateway/api.py`, `tests/rigs.py` (`legacy_url=""` no longer falls back), `tests/test_legacy_free.py`, `tests/cycle16/gateway/test_chart.py`.
