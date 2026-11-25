# Cycle 30 WP1: monolith core (implementation notes)

Monolith 0.21.0. Contract: `docs/cycle30-multi-capture.md` sections 3, 4.3, 5, 6.

## What is where

| File | Change |
|---|---|
| `src/streamscope/capturegroup.py` (new) | pure planner: `plan`, error texts (6.3), ids, titles, member specs, `group_response`, `rollback_needed`, `start_failure`, `stop_plan`, `fire_window`, `follower_spec`, `liveness`, `is_early_end`, `cascade_reason`, `member_names`, `build_origin`, `capabilities`, `NoSuchGroup` |
| `monitor.py` `StreamWorker` | `start_recording(start_at, name_suffix, group)`, `stop_recording(stop_at, reason)`, `capture(since, until, name_suffix)`, `arm_trigger` (`group`, follower needs no condition), `_maybe_trigger` group fire, `group_fire`, `group_heartbeat_info`, events `group_ended` / `group_fired` through `store.emit` (a bare worker ignores them). Without the new kwargs the code path, file names and state keys are unchanged |
| `monitor.py` `MonitorManager` | member functions `group_member_start/stop/buffer/arm/disarm/fire` (transport independent, for ProbeManager), coordinator `start_capture_group`, `capture_group_buffer`, `arm_group_trigger`, `stop_capture_group`, `disarm_group_trigger`, `capture_capabilities`, registry `groups`, event handler, cascade, `supervise_groups` + 1 s thread. `CAPTURE_NAME` accepts `buffer-g<6 hex>` |
| `receiver.py` | kwargs passthrough (`capture`, `stop_recording`), child method `group_fire`, 5 s `group_heartbeat` event, `on_group_event(kind, info)`, `write_origin` (overridable), origin written on `group_ended` and for group trigger recordings |
| `app.py` | `GroupApiHandler(ApiHandler)` used by `main()` |
| `pyproject.toml` | 0.21.0 |

Settings (config.json, all optional): `capture_group_max_members` (4, clamped 2..8), `capture_group_stop_margin_s` (0.5), `max_capture_write_bps` (0 = off).

## Deviation: routes live in a subclass

`ApiHandler.do_GET/do_POST/do_DELETE` are source-hash pinned (ts-analysis identity test pins all three, DELETE is on the do-not-edit list). The group branches are therefore in `GroupApiHandler`, which handles `GET /api/capture/capabilities`, `POST /api/capture` / `/trigger` with `companions`, `POST /api/capture/stop` and `DELETE /api/capture/trigger` with `group_id`, and replays every other request (body re-fed through `BytesIO`) into the unchanged parent method. `ApiHandler` itself does not know groups; anything that serves `ApiHandler` directly must use `GroupApiHandler` to get them.

## Other deviations / choices

- Heartbeats exist (5 s, child to parent) and refresh `member["seen"]`, but the monolith liveness is decided from the worker snapshots (`supervise_groups`: no group recording/trigger and no `last_recording` for the group for more than 3 s means "receiver restarted"/"input disabled"). The 20 s `liveness()` helper is for the cluster (WP3).
- A rearm trigger group stays registered; one window ending does not end the member. Early end of a window still cascades (stops the other members' current windows, no disarm).
- Origin is written at start and again on `group_ended` (`Store.update_media_meta`, not the pinned `set_capture_meta`). `clock_offset_ms` is 0.0 in the monolith.
- `max_capture_write_bps` compares the sum of current `bitrate_bps` of recording inputs plus the group.
- A trigger member that is already armed is refused in a group (`<name> already has a trigger armed; disarm it first`); a single trigger still re-arms silently as before.
- No events/notifications (WP7 deferred).

## Contract details for the UI (coordinator request)

- `/api/status` per member: `recording.group`, `trigger.group`, `last_recording.group` = `{id, index, size, label, role, t0, name (group display name), reference, mode, watch, on_member_stop, siblings (stream ids by index), labels}`. `role` is `member` (record/manual), `leader` or `follower` (trigger; with `watch=any` every member is `leader`).
- `recording.no_data_s` (group recordings only): seconds since the last packet, present only when above 2 s. `recording.cmd_latency_ms` is also present for group recordings.
- `last_recording` of a group member also carries `measured` (the origin numbers).
- `GET /api/health` `disks[]` already has the capture disk with `label: "Captures"` (contains "capture"); unchanged.
- Request bodies: trigger sends `group: {watch, on_member_stop}`, record/manual `group: {on_member_stop}`, buffer no `group`; all accepted (`group` is validated as an object, unknown keys ignored).
- Errors: 400 with the texts of 6.3, 404 `no running group <id>` for stop/disarm by an unknown group id.

## Tests

`tests/cycle30/test_capturegroup.py` (planner), `tests/cycle30/test_group_recording.py` (StreamWorker cuts, coordinator with real workers fed in process, receiver events/origin, HTTP routes incl. single-capture unchanged, and real receiver processes over UDP with a killed receiver cascade). Run with `PYTHONPATH=src python -m unittest tests.cycle30.test_capturegroup tests.cycle30.test_group_recording`.
