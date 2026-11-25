# Cycle 30 WP3: probe-worker 1.4.0 (implementation notes)

Contract: `docs/cycle30-multi-capture.md` sections 3, 5, 10; monolith reference `docs/cycle30-wp1-implementation.md`. BASELINE default of `prepare-context.sh` and the Dockerfile label: `1ba9971` (monolith 0.21.0). The unmodified `MonitorManager.group_member_*` functions are bound in `ProbeManager`; no `GroupApiHandler`.

## What is where

| File | Change |
|---|---|
| `manager.py` | binds `group_member_start/stop/buffer/arm/disarm/fire`, `_worker_for`, `_write_origin`; `capture_dir`; own `delete_capture` (only for `group_member_stop(delete=True)` / buffer discard) |
| `commands.py` | verbs `group_start`, `group_stop`, `group_buffer`, `group_arm`, `group_disarm`; every group reply carries `probe_time` |
| `groups.py` (new) | `Groups`: per-group core NATS subscription and the cluster equivalent of the monolith coordinator (fire fan-out, failure policy, liveness, follower disarm) |
| `bus.py` | `subscribe_group`, `unsubscribe_group`, `publish_core` (fire-and-forget), group handler pool |
| `store.py`, `clients.py` | `ProbeStore.update_media_meta` (origin via `PUT /v1/files/meta {path, origin}`, never raises, logs `origin.write_failed`, counts `origin_failures`, skips a file that no longer exists); `CatalogClient.put_origin`, `delete_file` |
| `app.py` | wires `Groups`, `worker.on_group_event`, `groups.tick()` in the state loop, `close()` on stop / stand-down |
| `api/probe-cmd.schema.json` | new verbs and `$defs.group_subjects` |

`tests/test_groups.py` (32 tests: verbs, origin failure, rollback delete, two probes on a fake NATS: scatter-gather stop/disarm, fire fan-out, cascade, continue policy, 20 s liveness, receiver restart, linger, watch main/any).

## Contract for probe-gateway (conforms to the WP4 table)

Envelope as for the existing verbs. Group verb replies are `{"ok":true,"result":{...}}` where a dict result is returned flat plus `probe_time` (probe epoch seconds when the command finished); `group_arm` / `group_disarm` return `{"trigger": <state|null>, "probe_time"}`.

| Verb (`si.v1.probe.cmd.<id>.<verb>`) | Timeout | Args | Result |
|---|---|---|---|
| `group_start` | 70 s | `{"spec": member spec}` | worker recording state (`name`, `path`, `cmd_latency_ms`, `group` ...) + `probe_time` |
| `group_stop` | 70 s | `{"stop_at"?, "reason"?, "delete"?, "group_id"?}` | worker stop result + `probe_time`; stops this member only. `group_id` given and not this member's recording = 404 `no running group <gid>`. `delete: true` unlinks the file and removes the catalog row (rollback) |
| `group_buffer` | 70 s | `{"spec": member spec with since/until}` or `{"discard": "<path>"}` | `{"path","name","analysis_id","probe_time"}` (analysis when `spec.analyze`, default true, null without ts-analysis); discard deletes that file |
| `group_arm` | 10 s | `{"spec": member spec incl. trigger, source_tail, group}` | `{"trigger","probe_time"}` |
| `group_disarm` | 10 s | `{"group_id"?}` | `{"trigger","probe_time"}` (another group's trigger is left alone) |

Old probe: group verbs answer 404 `unknown probe command`.

Core NATS (never JetStream), subscribed as `si.v1.capture.group.<gid>.*` by each member from a successful `group_start` / `group_arm` until 60 s after it ended:

| Subject | Kind | Payload | Reply |
|---|---|---|---|
| `.stop` | request (gateway) | `{"t1": epoch s, "reason"?: "stopped manually"}`; `margin_s` instead of `t1` = seconds from receipt | one `{"ok":true,"result":row}` per member |
| `.disarm` | request (gateway) | `{}` | same, state `disarmed` |
| `.fired` | publish (member) | `{member, index, by, T, reason, pre_s, post_s, rearm}` | none |
| `.ended` | publish (member) | `{member, index, reason, early, final}` | none |
| `.alive` | publish (member, every 5 s) | `{member, index, state}` | none |

`row` is flat: `index, stream_id, label, size, siblings, labels, state, name, bytes, reason, analysis_id, path ..., probe_time` (the stop info; `group` and `measured` removed). `state`: `stopped` (stop), `disarmed` (disarm), `not recording` (stop, nothing of this group recording; `name`... of the last recording when known, `error` when the stop refused), `not armed` (disarm). A probe that is not in the group does not answer (the gateway sees the server's 503 no-responders with an empty body).

Behaviour: a sibling's `.ended` with `early: true` and `on_member_stop: stop_all` stops this member at `now + stop margin` with reason `companion "<label or input>" stopped: <reason>`; no `.alive` for 20 s counts as `stopped responding` (early). Leader's non-rearm `.ended` (or silence) in a `watch: main` trigger group disarms the followers. A member whose recording vanished with a changed `receiver_restarts` publishes `.ended` early `receiver restarted`.

## Deviations and open points

- **`clock_offset_ms` in the origin is not written by the probe.** The probe cannot know its offset to the gateway (the gateway computes it from `probe_time`, and WP4 does not store it). The origin carries `cmd_latency_ms` (probe receipt minus `t0`, which includes offset plus latency) and `clock_offset_ms: 0.0` as the baseline `build_origin` writes. To store the real value the gateway must send it (e.g. in a later `group_stop` / `.stop` payload or an extra verb) or write it to media-catalog itself; not done.
- Follower `last_error: main stream's trigger ended` (design 5.5) is not set: `ProcessWorker` exposes no way to set it; the follower is disarmed and a log line `group.follower_disarmed` is written.
- Rollback `delete` removes the catalog row best effort (`DELETE /v1/files?path=`; an answer of 400 for a file already gone is logged `rollback.catalog_failed`); the origin write of the rolled-back file's late `group_ended` event is skipped because the file is gone.
- `api/probe-cmd.schema.json` must be a byte copy in `services/probe-gateway/api/`: `tests/test_commands.py::test_the_schema_is_a_byte_copy_of_probe_gateways` fails on this branch until the main session copies the file (`cp services/probe-worker/api/probe-cmd.schema.json services/probe-gateway/api/`). Not done here (outside this WP's files).
- `origin_failures` is a counter and a log line only (not added to the state KV schema).

## Tests run

`PYTHONPATH=src:../../src python -m unittest discover -s tests -t .` in `services/probe-worker`: 185 tests, 184 pass, 1 expected failure (the byte-copy test above). `services/{media-batch,media-catalog,media-inspector,ts-analysis}/tests/test_identity.py`: all pass against baseline source `1ba9971` tree.
