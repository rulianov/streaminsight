# Cycle 30 WP4: probe-gateway 1.4.0 (implementation notes)

Contract: `docs/cycle30-multi-capture.md` sections 5, 6, 10; monolith reference `docs/cycle30-wp1-implementation.md` (`GroupApiHandler`, `MonitorManager` coordinator). BASELINE default of `prepare-context.sh` is `1ba9971` (monolith 0.21.0).

## What is where

| File | Change |
|---|---|
| `services/probe-gateway/src/probe_gateway/groups.py` (new) | `GroupOps`: plan, parallel fan-out, rollback, response documents, scatter-gather stop/disarm, capabilities. All group logic; `api.py` only routes |
| `.../api.py` | group branches: `/api/capture/stop` with `group_id`, `DELETE /api/capture/trigger` with `group_id`, `POST /api/capture` and `/trigger` with `companions` (only when the main `stream_id` is an engine=probe source), `GET /api/capture/capabilities`; `NoSuchGroup` -> 404 |
| `.../natscmd.py` | the verb/subject table (`GROUP_VERBS`, `GROUP_SUBJECT_PREFIX`, `GROUP_SCATTER`, old-probe constants), `scatter()`, `Bus.gather` + `NatsBus.gather` |
| `.../config.py`, `informer.py` | settings `PG_CAPTURE_GROUP_MAX_MEMBERS`, `PG_CAPTURE_GROUP_STOP_MARGIN_S`, `PG_MAX_CAPTURE_WRITE_BPS`; `SourceCache.spec_of` |
| `api/openapi.yaml`, `CHANGELOG.md`, `VERSION`, `pyproject.toml` | 1.4.0 |
| `deploy/probe-gateway/templates/httproute.yaml` | Exact `GET /api/capture/capabilities`; `values.yaml`: comment only (chart version not bumped) |
| `tests/test_groups.py` (new, 34 tests) | fake probes: success, partial failure + rollback, timeout, old probe 404, bus down, no responders, planner errors, buffer discard, trigger arm/rollback, scatter-gather with a missing member, bad group ids, capabilities, `NatsBus.gather` against a fake connection |

## Behaviour

- Request without `companions` / `group_id`: the unchanged code paths (single captures, `stream_id` of legacy sources still go to legacy-core).
- Planner input: for the requested ids that are engine=probe LiveSources, CR (`displayName`, `enabled`, `captureSeconds`) + the probe's `state` verb (status, `metrics.bitrate_bps`, `recording`, `trigger`), asked in parallel (2 s). A source that is not an engine=probe LiveSource is "unknown input"; a disabled one "input is not running" (not asked). NoResponders on `state` = "input is not running"; timeout/bus down propagate with the existing texts.
- Error texts are the planner's (6.3). A member failure: first failed member by index: `<input>: <error>; nothing was recorded` (400); a bus exception of that member (NoResponders 400, timeout 400, bus down 503) is raised with the existing mapping after the rollback; an old probe gives the design text.
- Rollback (record): `group_stop {delete: true}` to every member that answered ok **and to members that timed out** (they may have started). Buffer: `group_buffer {discard: path}`. Trigger: `group_disarm {group_id}`.
- Stop/disarm by group id: `group_id` must match `^g[0-9a-f]{6}$` (it becomes a NATS subject token), else 404. No reply within 3 s window = 404 `no running group <gid>`; otherwise rows for all `size` members, missing ones `unreachable`. Stop with no member in state `stopped` = 400 `no recording is running in this group`.
- `clock_offset_ms` per member in the start response = `(probe_time - (sent + received) / 2) * 1000`.

## Contract assumed toward probe-worker (WP3)

Single table: `natscmd.GROUP_VERBS`, `GROUP_SUBJECT_PREFIX`, `GROUP_SCATTER`. Envelope as for the existing verbs (`{"v":1,"args":{...}}`, reply `{"ok":true,"result":...}` / `{"ok":false,"status":..,"error":..}`).

| Subject | Args | Result |
|---|---|---|
| `si.v1.probe.cmd.<id>.group_start` (70 s) | `{"spec": <planner member spec>}` | the worker's recording state (needs `name`, `cmd_latency_ms`) plus `probe_time` (probe epoch seconds when it replied) |
| `...group_stop` (70 s) | `{"stop_at": float\|null, "reason": str\|null, "delete": bool}` | stop info (used for rollback only; result ignored) |
| `...group_buffer` (70 s) | `{"spec": <member spec with since/until>}` or `{"discard": "<path>"}` | `{"path","name","analysis_id"}` (the probe analyses when `spec.analyze`) / any |
| `...group_arm` (10 s) | `{"spec": <member spec with trigger, source_head, source_tail, input>}` | trigger state (or null) |
| `...group_disarm` (10 s) | `{"group_id": gid}` | any |
| core `si.v1.capture.group.<gid>.stop` (request, gather 3 s) | `{"t1": float, "reason": "stopped manually"}` | every member replies `{"ok":true,"result":{"index","stream_id","label","size","siblings":[ids by index],"labels":[...],"state":"stopped"\|"not recording","name","bytes","reason","analysis_id",...rest of the stop info}}`; flat, the gateway strips `index, stream_id, label, size, siblings, labels, state, group, measured` from the main member's info |
| core `...<gid>.disarm` (request) | `{}` | same envelope with `state: "disarmed"` |

An old probe answers `{"ok":false,"status":404,"error":"unknown probe command"}` to a group verb. No-responders on the gather (header `Status: 503`, empty body) counts as no reply. The `state` verb must keep returning the worker state (`status`, `metrics.bitrate_bps`, `recording`, `trigger`).

## Deviations and limits

- No free-space check (`free_bytes=None`): the gateway cannot see the capture volume. Probes still stop at their own low-disk floor. The write budget (`max_capture_write_bps`) counts the group's own members only.
- `clock_offset_ms` is returned in the response, not stored in `origin` (the gateway has no write path to the catalog; probe writes the origin).
- The settings are env-only (not templated into the Deployment, which is outside this WP's files).
- A `group_id` is never forwarded to legacy-core (no groups there); unknown id is 404 even in mixed mode.
- `api/openapi.yaml` line 15 (pre-existing flow mapping with braces in a description) is not valid YAML; left as is.

## Tests

`PYTHONPATH=src:../../src python -m unittest discover -s tests -t .` from `services/probe-gateway` (83 tests), plus `services/{media-batch,media-catalog,media-inspector,ts-analysis}/tests/test_identity.py` (no pinned function changed).
