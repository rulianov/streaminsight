# Cycle 30: multi-stream (companion) capture (design)

| | |
|---|---|
| Status | DESIGN, nothing implemented. Defaults in section 9 wait for the user's answer |
| Base | `main` at `ef7508d` (monolith 0.20.1; release 1.5 pins probe-worker 1.3.4, probe-gateway 1.3.0 on BASELINE `59a07b5` = 0.18.0, web-ui 1.7.0 on `c9f48f5`, media-catalog 1.3.1) |
| Inputs read | `src/streamscope/monitor.py` (StreamWorker recording/trigger/ring, MonitorManager capture methods), `receiver.py` (ProcessWorker), `app.py` (capture routes), `store.py` / `library.py` (capture_meta, origin), `static/index.html` + `app.js` (Capture dialog, cards, Inspector); `services/probe-worker` (commands, manager, store, clients, child, app, api/probe-cmd.schema.json), `services/probe-gateway/api.py`, `services/media-catalog` (store, identity pins), `services/health-service/selection.py`, `services/web-ui` (Dockerfile, prepare-context.sh, CHANGELOG); `docs/migration-plan.md`, `docs/design/cycle16-legacy-retirement.md`, `deploy/release/release-1.5.env`, `deploy/platform/nats/streams.yaml` |
| Production 192.0.2.159 | read-only `curl` of `/api/health`, `/index.html`, `/app.js`: runs **monolith 0.18.0**. Its Capture dialog markup and its capture submit code are identical to `./src` (0.20.1); `git diff 59a07b5 HEAD` shows no capture change in `monitor.py`/`receiver.py` since 0.18.0 |
| Web research | none needed (no new technology: core NATS subjects, existing Helm/HTTPRoute patterns) |

## 0. Summary (decisions in one screen)

1. **A group is N ordinary per-input recordings that share one start instant `t0`, one group id and one stop.** No new service, no new table, no new receiver. Each member is recorded by the receiver that already monitors that input (monolith child process / cluster probe pod), exactly like a single capture today. Companions must be **existing, enabled inputs**; ad hoc URLs are deferred (they would need a new receiver and count against the 10-receivers-per-source limit).
2. **Exact synchronized start without a synchronized command: "time cut from the ring".** The coordinator picks `t0 = now` when the request arrives. Every member starts its file with the ring packets whose receive stamp is `>= t0` (plus the pre-roll `t0 - pre` when "Prepend rolling buffer" is on), then continues live. Command latency (pipe RPC or NATS, normally < 50 ms) is absorbed by the ring (>= 10 s). The start skew is then limited by datagram spacing (about 1 ms) and, in a multi-node cluster, by NTP clock offset. **Stop** uses a cut in the near future (`t1 = now + 0.5 s`), so all members end on the same instant. Fixed durations end at `t0 + d` for everyone.
3. **One shared planner, two transports.** A new pure module `streamscope/capturegroup.py` validates the request, assigns the id, names, `t0`/`t1`, builds member specs, decides rollback and builds the response. The monolith calls it from `MonitorManager` (in process); probe-gateway imports the same module from the BASELINE and fans the member specs out over NATS to the probes, where the same `MonitorManager` member functions run (the ProbeManager binding pattern of cycle 12). Same error texts, same response shape, same file and meta layout in both deployments.
4. **Triggers:** one member (default: the main stream; option: any member) watches the conditions; the others are armed as **followers**. On fire at `T`, every member saves `[T - pre, T + post]` from its own ring. Fan-out is in-process in the monolith and a core NATS subject `si.v1.capture.group.<gid>.fired` probe-to-probe in the cluster.
5. **Failure policy:** a source that drops never stops a member (the file has a gap; the row shows "no data for N s"). If a member **ends early** (write error, disk too slow, size limit, low disk, probe restart, input disabled), the default is **stop all members** (files stay comparable, disk is protected); option "keep recording the others".
6. **Limits:** `max_capture_bytes` (50 GiB) and the 2 GiB floor stay **per file** (unchanged, checked by each member every 5 s); a **group pre-check** refuses a fixed-duration group whose estimated size does not fit above the floor, and the dialog shows "about X GB per hour". 24 h applies per member and therefore to the group. Max **4 members** (setting `capture_group_max_members`, 2..8). One recording per input stays the rule, so an input is in at most one running group.
7. **Files stay flat in the capture directory** with today's naming plus a group suffix: `la-20261125-101500-0500-rec-15m-g7f3a9c.ts` (every member has the same stamp and suffix). Group details go into the existing `capture_meta.origin` JSON column (`origin.kind = "capture"`, `origin.group {...}`), which `/api/files` and `/api/library` already return. Library scans, `tsdetect`, LibraryRoots, delete rules, and probe-gateway's `owner_of` keep working; pinned functions are not touched.
8. **API: additive.** `POST /api/capture` and `/api/capture/trigger` accept an optional `companions` list; without it nothing changes, byte for byte. `POST /api/capture/stop` and `DELETE /api/capture/trigger` accept `group_id`. New `GET /api/capture/capabilities` feature-detects groups (the UI hides the control when it is 404, so an old backend can never silently record only the main stream). Status keeps coming from `/api/status` (each member carries `recording.group` / `trigger.group`).
9. **UI:** an "Add companion stream" combobox under the dialog title, chips with a label (Source / Output / ...), a live summary line, one Start, a "Group captures" strip above the input cards with one row per group and a sub-row per member, one **Stop all** button. TS Analyzer and the Inspector pickers group sibling files and offer "Open both in Video Inspector".
10. **Rollout:** monolith 0.21.0 (src), BASELINE bump, probe-worker 1.4.0 (new verbs, NATS group subjects, origin meta), probe-gateway 1.4.0 (fan-out, capabilities route), media-catalog 1.4.0 (`origin` on `PUT /v1/files/meta`), web-ui 1.8.0. Not touched: health-service, ts-analysis, media-inspector, pq-service. Auto PQ/alignment job creation is **not** in this cycle; the one-click "Open both in Video Inspector" (then Auto-align) is.

## 1. Current capture: monolith vs microservices

### 1.1 How a capture works today (both deployments run the same member code)

| Step | Monolith (`./src`, prod 0.18.0) | Cluster (release 1.5, legacy-free) |
|---|---|---|
| HTTP entry | `app.py:508-541` `POST /api/capture` (mode `record` -> 202 / buffer -> 201), `/stop`, `/meta`, `/trigger`; `DELETE /api/capture`, `/trigger` (`:634-643`) | probe-gateway owns Exact `/api/capture`, `/stop`, `/trigger` (`api.py:36, 304-326, 358-365`); media-catalog owns `/download`, `/meta`, `DELETE /api/capture` |
| Control path | `MonitorManager.start_recording` (`monitor.py:2453`) -> `ProcessWorker._call` pipe RPC to the receiver child (`receiver.py:262`, 70 s) | gateway -> NATS request-reply `si.v1.probe.cmd.<id>.record_start` (`natscmd.py`) -> probe-worker `Commands` (`commands.py:122`) -> `ProbeManager.start_recording` = **the unmodified** `MonitorManager.start_recording` (`manager.py:22`) -> the same `ProcessWorker` pipe |
| Bytes | the input's own receiver: `ring.append((now, raw))` then `_record(raw)` in the receive loop (`monitor.py:1018-1021`); a `_Recorder` thread writes (256 MiB pending bound -> "disk too slow") | identical (baseline `StreamWorker` in the probe pod); optional `DiskRing` (`PROBE_RING_BUFFER=disk`, 4 s segments, same `(stamp, bytes)` iteration) |
| Extra receivers | none | none: the probe pod is the source's only receiver; capture reads its ring. The SRT/RIST 10-receiver limit is not touched by capture |
| Stop checks | `_check_recording` (`:1593`): manual stop, write error, duration, `max_record_bytes` (`max_capture_bytes`, default 50 GiB), disk floor 2 GiB every 5 s; 24 h max duration | identical code |
| Trigger | `arm_trigger` / `_maybe_trigger` (`:1808-1906`) in the child; `pre_s <= capture_seconds`; rearm + cooldown from the end of the previous capture | identical code |
| Meta | `Store.set_capture_meta` (SQLite, synchronous) with `source` text "Live recording of input ..." | `SafeMeta` -> `PUT media-catalog /v1/files/meta {path,title,reference,description,source}` (2 s); a failure is logged and counted, the capture still succeeds (`store.py:149-161`) |
| Analyze when finished | `on_recording_done` -> `analyze_async` (local job, SQLite id) | `POST ts-analysis /v1/analyses` (3 s); ids start at 1,000,000; ts-analysis down -> `analysis_id: null` |
| Status | `/api/status` from the workers' snapshots (`recording`, `last_recording`, `trigger`, `last_trigger`) | health-service composes `/api/status` from KV `SOURCE_STATE` (probe publishes on every status/recording/trigger change and on its interval; `INTERNAL_KEYS` filter does not touch `recording`/`trigger`) |
| Delete | `MonitorManager.delete_capture`: only files directly inside `capture_dir`, in-use check in process | media-catalog: same rules; in-use check via gateway `/v1/in-use`, which maps a file name to its source by `owner_of` (`<id>-YYYYmmdd-HHMMSS[+-hhmm]-` prefix) |
| Restart | service restart ends every recording and trigger | a probe pod restart ends that source's recording/trigger only |
| UI | `static/*` served by the monolith | web-ui nginx serves `src/streamscope/static` of the BASELINE commit byte-identically (sha256-checked at build) |

### 1.2 Differences that matter for groups

| # | Difference | Consequence for cycle 30 |
|---|---|---|
| D1 | Members of a group are child processes of one host (monolith) but separate pods, possibly on separate nodes (cluster) | the monolith shares one clock; the cluster depends on node NTP. Measure and record the offset per member (4.2) |
| D2 | Monolith coordinator can see all workers; probe-gateway is stateless (2+ replicas) and only does request-reply | start: the gateway knows the members from the request. Stop/disarm by `group_id`: scatter-gather on a group subject (5.4). Trigger fan-out and failure cascade: probe-to-probe on core NATS (5.5) |
| D3 | Meta write can fail in the cluster (SafeMeta) | group membership must also be recoverable **from the file name** (suffix `-g<id>`), not only from `origin` |
| D4 | Probe meta client sends only five fields | media-catalog `PUT /v1/files/meta` needs an optional `origin` (WP5) |
| D5 | Capture events: neither deployment logs capture start/stop events today | events are new in both; see 6.5 (deferred by default) |
| D6 | web-ui ships the static files of the BASELINE; a newer UI can run against an older gateway | feature detection via `GET /api/capture/capabilities` (6.3) |
| D7 | Production 192.0.2.159 runs 0.18.0; `./src` is 0.20.1. Capture code and dialog are identical between them | no discrepancy to resolve; production gets groups only when the user upgrades it (not part of this cycle) |

## 2. Group model

```
group  = { id: "g7f3a9c", name, reference, description,          # name/ID/description shared (Recording details)
           mode: record | manual | trigger | buffer,   # as reported in responses; "manual" = record without duration_s
           t0, t1?, duration_s?, include_buffer, pre_s?, post_s?,
           on_member_stop: "stop_all" | "continue",
           watch: "main" | "any"  (trigger only), analyze,
           members: [ { stream_id, label, index } ... ] }        # index 0 = main stream (the card the dialog was opened from)
member = one recording of one input, one file, own state, own analysis
```

- **Id**: `g` + 6 lowercase hex (random). Unique enough within one stamp second; it is also the NATS subject token.
- **Label**: per member, max 32 printable characters, default empty (the UI then shows the input name). Suggestions: Source, Output, Encoder in, Encoder out, Primary, Backup.
- **Title per file** = `"<name> · <label>"` when both are set, `<name>` when no label, empty when no name (cut at 120 characters). Reference and description are shared unchanged. So TS Analyzer and the Inspector, which show titles, distinguish members without code changes.
- **One recording per input** stays (StreamWorker refuses a second one). An input can therefore be in at most one running group; a member that is already recording makes the group start fail with a named error.
- **No group table.** A running group exists as the members' runtime state; a finished group exists as the members' `capture_meta.origin` plus their file names.

## 3. Timing model

### 3.1 Synchronized start: time cut from the ring

1. The coordinator reads `t0 = time.time()` when it accepts the request.
2. Each member, when its command arrives at `t_cmd`:
   - pre-roll cutoff `c = t0 - pre` (`pre` = the group pre-roll when "Prepend rolling buffer" is on, else 0),
   - writes every ring entry with `stamp >= c` (this includes the catch-up `[t0, t_cmd)`),
   - then records live as today, with `recording.started = t0`.
3. If `t_cmd - t0` exceeds the ring span (should never happen: ring >= 10 s, command timeout 70 s), the member starts with what it has and records `backfill_short_ms`.

**Group pre-roll** = `min(capture_seconds)` over the members, so every file begins at the same instant `t0 - pre`. The dialog shows that number.

### 3.2 Synchronized stop

- Fixed duration: every member stops when its packet stamp reaches `t0 + duration_s` (the existing duration check, measured from `started = t0`, plus a per-packet cut so no packet with `stamp >= t_end` is written).
- Stop button: `t1 = now + 0.5 s` (setting `capture_group_stop_margin_s`). Members record packets with `stamp < t1` and then finish. A member that receives the stop after `t1` stops at once and records `stop_late_ms`.
- 24 h, size limit and low disk: per member, as today, then the failure policy (3.4).

### 3.3 What is measured and stored per member (in `origin.group`, 4.3)

| Field | Meaning |
|---|---|
| `t0`, `t_end` | group start; this member's last packet stamp (wall clock, server UTC epoch seconds) |
| `first_packet_at` | stamp of the first packet at or after `t0` (not the pre-roll) |
| `start_skew_ms` | `first_packet_at - t0`; about 1 ms for a live stream; large when the source had no data at `t0` |
| `cmd_latency_ms` | `t_cmd - t0` (diagnostic, absorbed by the ring) |
| `clock_offset_ms` | cluster only: probe clock minus gateway clock, estimated NTP-style from the command round trip (`probe_time - (send + reply) / 2`); 0 in the monolith |
| `backfill_short_ms`, `stop_late_ms` | 0 normally; non-zero explains an imperfect cut |
| `pre_roll_s` | the pre-roll actually written |

Wall-clock alignment is **receive-time** alignment. Content alignment between a source and its encoder output (encoder latency, SRT latency) is still done by the Inspector's Auto-align; the stored stamps give it a starting point and let the UI tell "these files start at the same wall-clock instant".

### 3.4 Failure policy

| Event on one member | `stop_all` (default) | `continue` |
|---|---|---|
| Source drops / no packets | member keeps recording (gap); row shows "no data for N s" | same |
| Member ends early: write error, disk too slow, size limit, low disk, input disabled/deleted, receiver/probe restart | all other members stop at `now + margin` with reason `companion "<label or input>" stopped: <reason>` | others continue; group row shows the member as stopped with its reason |
| Member does not start (start failure) | whole start is refused and the members already started are stopped and their sub-second files deleted ("nothing was recorded") | same (a partial group is never started silently) |
| Manual stop of one member through the old API `{stream_id}` | only that member stops; never cascades (explicit user action) | same |

Low disk is shared by all members on the same volume, so with either policy the others reach the floor within one 5 s check anyway.

**Liveness (cluster and monolith alike):** each member of a running or armed group emits a heartbeat every 5 s. A member that has not heard from a sibling for 20 s treats it as "ended early: stopped responding" (covers a SIGKILLed probe pod or a crashed receiver child that never sent its "ended" message).

## 4. Files, meta and how the views show groups

### 4.1 Naming

| Mode | Single (unchanged) | Group member (new) |
|---|---|---|
| fixed duration | `<id>-<stamp>-rec-900s.ts` | `<id>-<stamp>-rec-900s-g7f3a9c.ts` |
| until stopped | `<id>-<stamp>-rec-manual.ts` | `<id>-<stamp>-rec-manual-g7f3a9c.ts` |
| trigger | `<id>-<stamp>-trigger-<reason slug>.ts` | `<id>-<stamp>-trigger-<reason slug>-g7f3a9c.ts` (followers use the leader's reason) |
| buffer only | `<id>-<stamp>-buffer.ts` | `<id>-<stamp>-buffer-g7f3a9c.ts` |

`<stamp>` = `capture_stamp(t0)` (trigger: `capture_stamp(T)`), so every member has the same stamp. Kept on purpose:

- flat in `capture_dir` (`delete_capture` only deletes files directly inside it; subfolders would make group files undeletable through the pinned code),
- prefix `<source id>-<stamp>-`, so probe-gateway `owner_of` and the media-catalog in-use check keep mapping files to their probe,
- `.ts` extension; `tsdetect` recognises content anyway.

`CAPTURE_NAME` (`monitor.py:102`) is widened to accept `buffer(-g[0-9a-f]{6})?` (it has no runtime user; the comment says so).

### 4.2 Why not a group folder or a group tag

| Option | Rejected because |
|---|---|
| `captures/<group>/...` | breaks pinned `delete_capture` (parent must be `capture_dir`), `owner_of`, and every existing "Captures" root assumption |
| automatic tag `group:g7f3a9c` | tags are user-owned (max 16, editable, bulk-removable); a removed tag would silently break the link. The UI derives the group chip from `origin` (and from the name suffix when `origin` is missing). A user can still tag freely |

### 4.3 `capture_meta.origin` of a member (existing JSON column, monolith SQLite and catalog PostgreSQL)

```json
{"kind": "capture", "v": 1,
 "group": {"id": "g7f3a9c", "name": "NHL feed after encoder swap", "mode": "manual",
           "index": 1, "label": "Output", "size": 2, "watch": null, "on_member_stop": "stop_all",
           "members": [{"index": 0, "stream_id": "la", "label": "Source", "name": "la-20261125-101500-0500-rec-manual-g7f3a9c.ts"},
                       {"index": 1, "stream_id": "la-out", "label": "Output", "name": "la-out-20261125-101500-0500-rec-manual-g7f3a9c.ts"}],
           "t0": 1795625700.000, "t_end": 1795626012.502, "pre_roll_s": 0,
           "first_packet_at": 1795625700.0009, "start_skew_ms": 0.9, "cmd_latency_ms": 14.2, "clock_offset_ms": 0.0,
           "backfill_short_ms": 0, "stop_late_ms": 0, "end_reason": "stopped manually", "trigger_reason": null}}
```

- Written twice: at start (everything known then) and at finish (`t_end`, `end_reason`, measured values). Members are listed by **file name** (not absolute path), so the link survives a different mount path in the cluster.
- `source` text stays as today plus the group: `Live recording of input LA (la), group "NHL feed..." 2 of 2`.
- Single captures write no `origin` (unchanged); existing rows keep `origin = {}`. Readers treat `origin.kind != "capture"` or a missing `group` as a single capture.

### 4.4 How each view shows group members

| View | Change (UI only; data already arrives via `/api/files` `meta.origin` and `/api/library` `meta.origin`) |
|---|---|
| TS Analyzer file list | a group header row: `Group · NHL feed after encoder swap · 25 Nov 10:15:00 · 2 files · 1.6 GB` with buttons **Open both in Video Inspector** and **Delete group…**; member rows indented with a label chip (`Source`, `Output`). A sibling that was deleted shows greyed "deleted". Sorting keeps a group together (by `t0`) |
| Analysis report header | "Part of group NHL feed... (Output, 2 of 2) · sibling: la-...ts [open report] [open both in Video Inspector]" |
| Video Inspector / Alignment pickers | option text `name · Output · group NHL feed...`; under a loaded group file the hint "Sibling: la-... (Source) · Load as B"; **Open both** sets A = member 0, B = member 1 (`Insp.open('a')`, `Insp.open('b')`), offsets 0, and offers the existing Auto-align |
| PQ file lists | the label chip and group name are shown; no automatic job (8.4) |
| Library (Admin / ingest) | same chip; no facet in this cycle (default 9, Q8) |

### 4.5 Delete

- `DELETE /api/capture {path}` is unchanged and deletes one member. The UI asks first when the file belongs to a group: **"This file is one of 3 in the group "NHL feed…". Delete only this file, or all 3 files?"** buttons: `Delete this file` / `Delete all 3 files` / `Cancel`.
- "Delete all" = the UI calls `DELETE /api/capture` once per member, in order, and reports per file (`2 deleted, 1 refused: wait for the running analysis…`). No new endpoint, so the pinned `delete_capture` and media-catalog's delete stay untouched, and both deployments behave the same.
- A running member cannot be deleted (existing in-use rule); "Delete group" is disabled while the group runs.

### 4.6 Backward compatibility

- Old files and meta rows: unchanged, shown as single captures.
- Old clients: requests without `companions`/`group_id` are handled by the existing code paths (the planner is not even called), so response bytes stay equal (parity test P1).
- New UI on an old backend: `/api/capture/capabilities` 404 -> the companion control is hidden.
- New gateway with an old probe: the new verbs answer 404 `unknown probe command`; the gateway maps it to 400 `<input name> runs an older probe that cannot record in a group; update probe-worker` and rolls back.

## 5. Coordination design

### 5.1 Shared planner `streamscope/capturegroup.py` (pure, no I/O)

| Function | Does |
|---|---|
| `plan(request, inputs, settings, now)` | validates (companions are known, enabled, running, distinct, not the main input; size <= max; pre_s <= min ring; trigger fields as `arm_trigger`; labels; estimate check 6.4), creates id, `t0`, per-member spec (`start_at`, `pre_s`, `name_suffix`, `group` dict, member meta with composed title) |
| `member_result(...)`, `group_response(...)` | the response document (6.2) from member replies |
| `rollback_needed(replies)` | which members to stop and delete after a partial start |
| `stop_plan(now, margin)` | `t1` |
| `follower_spec(leader_spec)`, `fire_window(T, pre, post)` | trigger follower arming and the window each member saves |
| `liveness(heartbeats, now)` | which siblings count as ended |

`inputs` is a list of `{id, name, enabled, status, capture_seconds, bitrate_bps, recording, trigger}`: the monolith builds it from `settings["streams"]` + worker snapshots; probe-gateway from its LiveSource informer cache + the probes' replies (status/recording are re-checked by each member at start, so a stale cache only changes which error text wins).

### 5.2 Member-level changes (in `./src`, used by both deployments)

| Where | Change |
|---|---|
| `StreamWorker.start_recording` | new optional kwargs `start_at`, `pre_cut` (absolute), `name_suffix`, `group`; preroll = ring entries with `stamp >= start_at - pre`; `started = start_at`; per-packet `stop_at` cut; `recording_state()` and `last_recording` carry `group` and the measured fields |
| `StreamWorker.stop_recording` | optional `stop_at` (future cut) and `reason` |
| `StreamWorker.capture` | optional `since`, `until`, `name_suffix` (window snapshot for groups) |
| `StreamWorker.arm_trigger` | optional `group` with `role: leader | follower`; follower needs no condition; `group_fire(T, reason, pre, post)` starts a member recording with `start_at = T`, `pre = pre`, duration `post`; busy follower records `last_error: missed fire at ... (already recording)` |
| `StreamWorker._finish_recording` / `_maybe_trigger` | emit child events `group_ended` and `group_fired` (through the existing telemetry pipe) when the recording/trigger has a `group` |
| `receiver.py` | `ProcessWorker.capture(**kw)` passes kwargs; new allowed child methods `group_fire`; `_event` handles `group_fired`, `group_ended`, `group_heartbeat` by calling `self.on_group_event(kind, info)` (default None); `_describe_trigger_recording` also writes `origin` for group triggers |
| `MonitorManager` | member functions `group_member_start`, `group_member_stop`, `group_member_buffer`, `group_member_arm`, `group_member_disarm`, `group_member_fire` (bound unchanged by ProbeManager, like `start_recording` today); coordinator functions `start_capture_group`, `stop_capture_group`, `capture_group_buffer`, `arm_group_trigger`, `disarm_group_trigger` (monolith only) and a 1 s group supervisor thread (liveness, cascade) |
| `Store` | origin write uses the existing `update_media_meta(path, {"origin": ...})` (not pinned); `set_capture_meta` (pinned) is not changed |

Hot-path cost: one float compare per packet while recording (`stop_at`). No change when nothing records.

### 5.3 Start sequence

```
browser --POST /api/capture {stream_id, companions, ...}-->  monolith MonitorManager | probe-gateway
   plan()  -> t0, gid, member specs
   parallel: member i <- group_member_start(spec_i)      # monolith: thread per member over the child pipe
                                                          # cluster:  NATS si.v1.probe.cmd.<id_i>.group_start (70 s)
   all ok  -> 202 {main member state..., group: {...}}
   any err -> group_member_stop(delete=true) on started members; 400 "<input>: <error>; nothing was recorded"
```

Parallel fan-out keeps the request time near one round trip; the time cut makes the order irrelevant.

### 5.4 Stop and disarm by group id

- Monolith: the coordinator knows the members (from worker states).
- Cluster: the gateway sends a **scatter-gather request** on core NATS `si.v1.capture.group.<gid>.stop` (`{t1}`); every member that belongs to the group (it subscribed when it started or armed) replies with its finished state and the group size. The gateway waits until `size` replies or 3 s, then answers; missing members are listed as `"state": "unreachable"`. Same for `.disarm`. No KV read and no state in the gateway.
- Subjects `si.v1.capture.group.>` are core NATS only; they must never be added to a JetStream stream (same rule as `si.v1.probe.cmd.>` in `deploy/platform/nats/streams.yaml`).

### 5.5 Trigger fan-out and failure cascade

| Message (core NATS, cluster) | Publisher | Subscribers | Monolith equivalent |
|---|---|---|---|
| `si.v1.capture.group.<gid>.fired {T, reason, pre_s, post_s, rearm, by}` | the watching member when it fires | followers (and, with `watch=any`, the other watchers) | `on_group_event("group_fired")` -> coordinator -> `group_member_fire` on the others |
| `...<gid>.ended {member, reason, early}` | a member when its recording ends | the other members (apply `on_member_stop`) | `group_ended` event -> coordinator |
| `...<gid>.alive {member, state}` every 5 s | each member while running or armed | the other members (liveness) | coordinator reads the worker snapshots |
| `...<gid>.stop` / `.disarm` (request) | probe-gateway | members (reply) | direct call |

With `watch=any`, the first fire wins: a member that is already recording (its own fire or an earlier message) ignores later fires for this window. Two near-simultaneous fires can produce windows a few milliseconds apart; the member keeps the first one it saw and stores `trigger_reason` and `T`.

Rearm and cooldown are the leader's (watch=main) or each watcher's (watch=any) as today; followers follow every fire message. When the leader's trigger ends (fired without rearm, disarmed, or restarted: no heartbeat for 20 s), followers disarm themselves with `last_error: main stream's trigger ended`.

## 6. API

### 6.1 Requests (additive; absent fields = today's behaviour)

`POST /api/capture`

```json
{"stream_id": "la", "mode": "record", "duration_s": 900, "include_buffer": false, "analyze": true,
 "meta": {"title": "NHL feed after encoder swap", "reference": "INC-12345", "description": "..."},
 "label": "Source",
 "companions": [{"stream_id": "la-out", "label": "Output"}],
 "group": {"on_member_stop": "stop_all"}}
```

- Request `mode` values are `buffer` (default), `record` (without `duration_s` = until stopped) and `trigger` (the trigger route). `manual` is not a request value: any other value behaves as `buffer`, as in the single-capture handler (kept unchanged on purpose). `group.mode` in responses may read `manual` for an until-stopped recording.
- `companions`: 1..(max-1) items; `stream_id` required, `label` optional (<= 32). An empty list = single capture.
- `mode: "buffer"` with companions saves one window snapshot per member (window `[t0 - min ring, t0]`); 201.

`POST /api/capture/trigger`: today's body plus `label`, `companions`, `group: {"watch": "main" | "any"}`.

`POST /api/capture/stop`: `{"stream_id": ...}` (unchanged: that member only) or `{"group_id": "g7f3a9c"}` (all members).

`DELETE /api/capture/trigger`: `{"stream_id": ...}` (unchanged) or `{"group_id": ...}`.

`GET /api/capture/capabilities` (new, both deployments):

```json
{"groups": true, "version": 1, "max_members": 4, "watch": ["main", "any"], "on_member_stop": ["stop_all", "continue"],
 "stop_margin_s": 0.5, "ad_hoc_urls": false}
```

### 6.2 Responses

Group record start, 202: the **main member's** existing `recording_state()` object (so a client that reads `name`, `duration_s` keeps working) plus

```json
"group": {"id": "g7f3a9c", "t0": 1795625700.0, "mode": "record", "on_member_stop": "stop_all",
          "members": [{"index": 0, "stream_id": "la", "label": "Source", "name": "...", "state": "recording", "cmd_latency_ms": 9.8, "clock_offset_ms": 0.0},
                      {"index": 1, "stream_id": "la-out", "label": "Output", "name": "...", "state": "recording", "cmd_latency_ms": 14.2, "clock_offset_ms": 0.3}]}
```

Group buffer, 201: `{"path", "analysis_id"}` of the main member plus `group.members[*].{path, analysis_id}`.
Group stop, 200: the main member's `last_recording` plus `group.members[*].{name, bytes, reason, analysis_id, state}`.
Group trigger arm, 201: the main member's `trigger_state()` plus `group` (role per member).

Runtime state in `/api/status`: `recording.group`, `last_recording.group`, `trigger.group` per member stream (`{id, index, size, label, role, t0, name, on_member_stop, siblings: [stream_id...]}`, below 1 KiB, well under the probe KV limit). health-service passes it through unchanged.

### 6.3 Errors (same text in both deployments; status 400 unless noted)

| Case | Text |
|---|---|
| unknown / disabled / not running companion | `<name>: input is not running` (or `unknown input`) |
| companion equals the main input or a duplicate | `each input can be in the group once` |
| too many | `a group can have at most 4 streams` |
| member busy | `<name> is already recording; stop it first` |
| pre-roll over a member's ring | `<name> keeps only 30 s of rolling buffer; "before" can be at most 30 s for this group` |
| estimated size does not fit | `this group needs about 54 GB; 41 GB are free above the 2 GiB reserve` |
| member failed to start | `<name>: <member error>; nothing was recorded` |
| old probe (cluster) | `<name> runs an older probe that cannot record in a group; update probe-worker` |
| unknown group id | `no running group g7f3a9c` (404) |
| NATS errors | the existing mapping (`receiver command timed out`, 503 `probe command bus is unavailable; try again`) |

### 6.4 Resource checks

- Estimate = sum of the members' current `bitrate_bps` (`metrics.bitrate_bps`) x duration (fixed mode only), plus pre-roll. Refused when it exceeds `free - 2 GiB` of the capture volume. Manual and trigger modes are not refused (unknown length); the dialog shows "about X GB per hour" and the free space.
- `capture_group_max_members` default 4, allowed 2..8.
- Optional cap `max_capture_write_bps` over all running recordings + the new group (default 0 = off): protects NFS on small clusters; refused with `capture write budget reached (X of Y Mb/s in use)`.
- The migration plan's "cluster-wide concurrent-recording quota in media-catalog" was never implemented; this cap replaces it at the planner (both deployments).

### 6.5 Events and notifications

Proposed codes (source `capture`): `CAPTURE_GROUP_STARTED` (info), `CAPTURE_GROUP_FINISHED` (info, with sizes and reasons), `CAPTURE_GROUP_MEMBER_STOPPED` (warning: a member ended early, says what the others did), `CAPTURE_GROUP_TRIGGER_FIRED` (info). Monolith: `Store.event`. Cluster: health-event envelope `si.health.event` on `si.v1.health.event`, published by the member probe that observes the event (index 0 for started/finished).

**Default: defer to a follow-up package (WP7).** Single captures produce no events today in either deployment; in the cluster it is not verified that health-service stores events published by other services (it publishes its own). Notifications: only `CAPTURE_GROUP_MEMBER_STOPPED` would be notification-eligible, through the existing rules; never e-mail on start/finish.

## 7. UI

### 7.1 Capture dialog (one dialog, single capture looks exactly as today until a companion is added)

```
Capture                                                           [x]
NEWS1 TS-over-HTTP · srt://198.51.100.70:34002

Streams
  [NEWS1 TS-over-HTTP  | Label: Source  v ]                      (main, not removable)
  [LA-SPORTS1-out          | Label: Output  v ]  [x]
  [+ Add companion stream]
     [ Search inputs by name or address...               ]
     LA-SPORTS1-out      udp://239.1.1.2:5000   12.3 Mb/s   running
     LA-SPORTS1-backup   srt://...              —           not running        (disabled, reason shown)
     NY-1             udp://...               8.0 Mb/s   recording now      (disabled)
     SF-2             rist://...              6.1 Mb/s   buffer 30 s: "before" limited to 30 s
  2 streams · about 9.2 GB per hour (20.4 Mb/s) · 412 GB free on Captures

( ) Record for a fixed duration   [15] [minutes]
( ) Record until I press Stop
( ) Rolling buffer with a stop trigger (save around an event)
     ...existing trigger fields...
     Watch for the trigger on:  (o) NEWS1 TS-over-HTTP (main stream)  ( ) any stream in the group
( ) Save rolling buffer only (last 30 s of every stream, instant)

If one stream stops early:  (o) Stop all streams   ( ) Keep recording the others
Recording details (optional, shown in TS Analyzer and Video Inspector)   ...unchanged...
[x] Prepend rolling buffer (start every file with the last 30 s already received)
[x] Analyze each file when finished
Recordings stop automatically below 2 GiB free disk, at the size limit per file ... (text unchanged)
All streams start at the same instant and stop together.        (shown only with companions)

                                          [Cancel]  [Start 2 recordings]
```

- Button texts: `Start` / `Start N recordings`, `Arm trigger` / `Arm trigger on N streams`, `Save snapshot` / `Save N snapshots`.
- Summary line updates live: fixed mode `2 streams · 15 min · about 2.3 GB in total`; with the estimate over the free space it turns red: `About 54 GB needed, 41 GB free: shorten the duration or remove a stream` and Start is disabled.
- Labels: a text input with a datalist (Source, Output, Encoder in, Encoder out, Primary, Backup); empty = the input name.
- Hidden when `GET /api/capture/capabilities` is not available or `groups` is false.
- Compatibility hints in the list (informational, never blocking unless stated): not running (blocking), recording now (blocking), shorter rolling buffer (limits "before"/prepend), MPTS vs SPTS or different video codec ("fine for side-by-side; the Inspector compares one program at a time"), no bitrate yet ("size estimate excludes this stream").

### 7.2 Running state

Overview, above the input cards, only while a group runs or is armed: **Group captures**

```
● REC  NHL feed after encoder swap (INC-12345) · 00:04:12 / 00:15:00 · 2 streams · 640 MB   [■ Stop all]
       Source  NEWS1 TS-over-HTTP   12.1 Mb/s   412 MB   recording
       Output  LA-SPORTS1-out            8.0 Mb/s   228 MB   no data for 6 s            (amber)
◌ ARMED  Group of 3 · watching NEWS1 for SCTE-35 splice_insert · fired 1x            [Disarm all]
       Source  NEWS1 …  watching        Output  LA-SPORTS1-out  follows        Backup  …  not armed (restarted)  (red)
```

- Failure texts: `stopped: disk too slow — the others were stopped too` / `stopped: size limit 50.0 GiB reached — the others keep recording`.
- The input cards keep their rec line, adding `· group NHL feed… (Output, 2 of 2)`; their Stop button becomes **■ Stop group (2)**. The details drawer offers `Stop only this stream` as a secondary action.
- After stop: toast `Group saved: 2 files (640 MB); analyses #1000123, #1000124 started` with action `Open both in Video Inspector`.

### 7.3 Accessibility and small screens

- Companion picker follows the ARIA 1.2 combobox pattern (`role=combobox`, `aria-expanded`, `aria-controls`, `aria-activedescendant`, listbox options with `aria-disabled` and the reason in the accessible name). Up/Down moves, Enter adds, Escape closes the list (not the dialog), Backspace on an empty search removes the last chip.
- Chips: label input has `aria-label="Label for LA-SPORTS1-out"`; remove button `aria-label="Remove companion LA-SPORTS1-out"`; focus returns to the search box.
- Summary line and group rows: `aria-live="polite"`; states are words, colour is secondary.
- At phone width (< 600 px) chips stack full width, the list is at most 40 vh with its own scroll, member sub-rows wrap to two lines (label + input on line one, numbers on line two). No horizontal scroll.

## 8. Resource limits, probe interaction, analysis

### 8.1 Probe interaction

- No extra receiver, no extra NATS data traffic, no change to the analyzer path. Capture work per member = one memory copy per packet into the recorder queue + a writer thread, as today.
- Group buffer snapshot and pre-roll read the ring under the worker lock, as today's `capture()` does (copy references, write outside the lock).
- The cut check adds one comparison per packet while recording.
- Group control messages are tiny (heartbeats every 5 s per member).
- Probe-worker rollout (new image) restarts every probe pod (a few seconds of monitoring gap per source; recordings in progress end). Schedule the probe-worker upgrade outside capture windows.

### 8.2 Budget

| Item | Per member | Group of 4 at 20 Mb/s |
|---|---|---|
| Disk write | stream bitrate | 80 Mb/s = 10 MB/s, 36 GB/h |
| Memory | ring (unchanged) + recorder queue up to 256 MiB worst case | unchanged ring; up to 1 GiB queue only when the disk stalls |
| CPU | about 1-3 % of a core (copy + write) | measured in gate G7 |

### 8.3 Analyze when finished

Each member is analyzed independently by the existing hook (monolith job / ts-analysis `POST /v1/analyses`, KEDA scales the worker). The group response and toast list all analysis ids.

### 8.4 Auto PQ job or alignment

Not in this cycle. A PQ job needs a reference and an encode of the same programme, usually decoded at the same frame rate; source vs output often differ (MPTS, codec, resolution), and a wrong automatic job costs minutes of CPU. The one-click **Open both in Video Inspector** (then Auto-align, already there) covers the main need. Later option: a "Compare in Picture quality" button on the group row that pre-fills the PQ form (member 0 = reference, member 1 = encode) and lets the user submit.

## 9. Open questions with recommended defaults (accept all in one answer)

| # | Question | Recommended default |
|---|---|---|
| Q1 | Companions: existing inputs only, or also ad hoc URLs? | **Existing enabled inputs only.** Ad hoc needs a temporary receiver (another SRT/RIST caller; probe pod in the cluster). Offer an "Add input…" link in the picker |
| Q2 | Default when a member ends early | **Stop all** (option: keep the others). Source drops never stop anyone |
| Q3 | Default trigger watcher | **Main stream** (option: any stream) |
| Q4 | Maximum members | **4** (setting 2..8) |
| Q5 | Size limit and disk floor | **Per file, unchanged** (50 GiB, 2 GiB), plus a group estimate check for fixed durations; global write cap `max_capture_write_bps` **off** |
| Q6 | Prepend / buffer-only span | **min(rolling buffer) of the members**, so every file starts at the same instant |
| Q7 | Title of member files | **"<Name> · <Label>"** |
| Q8 | Group tag or facet in the Library | **No automatic tag**; group shown from `origin`; no Library facet this cycle |
| Q9 | Partial start | **All or nothing**: roll back and delete the sub-second files of members already started |
| Q10 | Old-API stop `{stream_id}` on a member | **Stops that member only** (no cascade); the UI always sends `group_id` |
| Q11 | Delete group | **UI loops `DELETE /api/capture`** per file after one confirmation; no new endpoint |
| Q12 | Capture events / notifications | **Deferred to WP7** (designed in 6.5), no e-mail on start/finish |
| Q13 | Auto PQ job / auto alignment | **No**; "Open both in Video Inspector" now, PQ pre-fill later |
| Q14 | Stop margin | **0.5 s** (`capture_group_stop_margin_s`) |
| Q15 | Liveness timeout | heartbeat **5 s**, sibling considered gone after **20 s** |
| Q16 | Upgrade production 192.0.2.159 | **Not part of this cycle** (read-only); the monolith code ships in `./src` 0.21.0 only |

## 10. Work packages

Dependencies: WP1 and WP2 and WP5 can run in parallel (WP2 against the contract in section 6 with a fake backend; WP5 has no `./src` dependency). WP3 and WP4 need WP1 merged **and the BASELINE bump** (they import `streamscope.capturegroup` and the new member functions from the baseline). WP6 runs after WP3-WP5 are deployed. Each WP in its own worktree, touching only its own paths (CLAUDE.md rules); the BASELINE bump, release manifest and `docs/migration-plan.md` are main-session work.

| WP | Scope | Files | Version | Depends on |
|---|---|---|---|---|
| **WP1 monolith core** | planner, member functions, coordinator + supervisor thread, routes, capabilities, origin writes, `CAPTURE_NAME` | new `src/streamscope/capturegroup.py`; `monitor.py` (StreamWorker recording/capture/trigger kwargs, `_finish_recording`/`_maybe_trigger` events, MonitorManager group methods, settings `capture_group_max_members`, `capture_group_stop_margin_s`, `max_capture_write_bps`), `receiver.py` (kwargs passthrough, events, `on_group_event`), `app.py` (`companions`/`group_id` branches, `GET /api/capture/capabilities`), `pyproject.toml` 0.21.0; tests `tests/cycle30/test_capturegroup.py`, `test_group_recording.py` | monolith **0.21.0** | contract (this doc) |
| **WP2 UI (shared static)** | dialog, picker, chips, summary, Group captures strip, card changes, TS Analyzer grouping, report header sibling, Inspector picker + Open both, delete-group dialog, capability detection | `src/streamscope/static/app.js`, `index.html`, `styles.css`; `tests/cycle30/ui/` (DOM tests with a fake API) | part of 0.21.0; web-ui **1.8.0** after the bump | contract |
| **BASELINE bump** (main session) | merge WP1 + WP2, commit, run the four `services/*/tests/test_identity.py` + `probe-worker/tests` against the new baseline; read the diff of any pinned function and repin. Expected: **no repin** (no pinned function is edited: `clean_capture_meta`, `Store.set_capture_meta`, `delete_capture`, `set_capture_meta`, `list_media`, `resolve_media`, `Library`, `LibraryRoots` stay as they are). Any mismatch means WP1 strayed; fix WP1 rather than repin when possible | `prepare-context.sh` defaults of probe-worker, probe-gateway, web-ui; the next release manifest under `deploy/release/` | | WP1, WP2 |
| **WP3 probe-worker** | verbs `group_start`, `group_stop`, `group_buffer`, `group_arm`, `group_disarm`; core NATS subscriptions per active group (`.stop`, `.disarm`, `.fired`, `.ended`, `.alive`) and publishers from `on_group_event`; clock-offset reply field `probe_time`; origin via catalog; ProbeManager binds the new MonitorManager member functions unmodified | `services/probe-worker/src/probe_worker/{commands,manager,bus,app,store,clients}.py`, `api/probe-cmd.schema.json`, `tests/`, `VERSION`, `CHANGELOG.md` | **1.4.0** | bump |
| **WP4 probe-gateway** | group branches on the three Exact paths using `capturegroup.plan`, parallel fan-out, rollback, scatter-gather stop/disarm, old-probe mapping, `GET /api/capture/capabilities`; chart: add Exact route `/api/capture/capabilities` (GET) | `services/probe-gateway/src/probe_gateway/{api,natscmd}.py`, `api/openapi.yaml`, `tests/`; `deploy/probe-gateway/templates/httproute.yaml`, `values.yaml`, chart version | **1.4.0** | bump |
| **WP5 media-catalog** | `PUT /v1/files/meta` accepts optional `origin` (object, <= 16 KiB, `kind == "capture"`); written with the extended upsert, not through pinned `set_capture_meta` | `services/media-catalog/src/media_catalog/{api,store}.py`, `api/openapi.yaml`, tests, `VERSION` | **1.4.0** | none (deploy before WP3) |
| **WP6 tests** | parity and cluster gates (below) | `tests/cycle30/` | | WP3-WP5 deployed |
| WP7 (deferred) | capture events (6.5) | `monitor.py`, probe-worker, verify health-service ingestion | | Q12 |

Deploy order (each step keeps the app working): media-catalog 1.4.0 -> probe-worker 1.4.0 (all probes restart) -> probe-gateway 1.4.0 (capabilities appear) -> web-ui 1.8.0. Rollback in reverse; with the gateway rolled back the UI hides groups and single captures are unaffected.

### 10.1 Test plan

Unit (WP1, WP3, WP4, WP5):
- planner: every validation and error text of 6.3, id/name/stamp, composed titles, estimate, rollback selection, `fire_window`, liveness.
- StreamWorker with a synthetic ring: time cut includes exactly `stamp >= t0 - pre`; stop cut excludes `stamp >= t1`; fixed duration ends at `t0 + d`; window snapshot; follower fire; busy follower; `group` fields in state; single-capture code path unchanged (`start_recording` without new kwargs gives the same file bytes and state keys as 0.20.1).
- probe-worker verbs against a fake NATS (follow `services/probe-worker/tests` patterns); gateway fan-out with fake probes (partial failure, timeout, old probe 404, scatter-gather with a missing member).
- media-catalog origin validation (size, kind, non-object, round trip through `/api/files` and `/api/library`).

Parity (monolith vs cluster, same requests): P1 single-capture shapes unchanged (the cycle 11 G4 set: buffer, record + stop, trigger arm/disarm, missing `stream_id`): status and key sets equal before and after. P2 group shapes: start, buffer, trigger arm, stop by `group_id`, every error of 6.3: equal status, error text and key sets (ids, times and paths aside). P3 file and meta layout: names match the pattern, `origin` keys equal. The monolith side runs as a scratch pod or locally from the new BASELINE (legacy-core is no longer in the cluster).

Cluster gates (one cycle at a time on the quiet node):

| Gate | Pass |
|---|---|
| G1 start skew | two inputs fed by the same si-loadgen multicast, group record 60 s: both files start with the same TS packet (or within one datagram), `start_skew_ms` <= 20 for both, sizes within 0.5 % |
| G2 stop together | manual Stop all: last packet stamps within 20 ms; `stop_late_ms` 0 |
| G3 trigger | packet-loss or SCTE-35 trigger on the main stream: each follower file covers `[T - pre, T + post]` within 50 ms; `watch=any` fires once per window |
| G4 failure policy | `kubectl delete pod` of one member's probe: `stop_all` stops the others within 25 s with the companion reason; `continue` keeps them; a source outage (loadgen paused 10 s) stops no one |
| G5 regression | single capture, record, trigger, delete, download: the cycle 11 G4 checks pass unchanged |
| G6 rollout/rollback | upgrade order above under a status/capture loop: 0 non-2xx except the documented probe restart window; gateway rollback hides groups, single capture still works |
| G7 probe impact | 4-member group at about 20 Mb/s each for 10 min: no new `RECEIVER_DROPS`/`socket_drops`, `receive_loop_age_s` p99 < 1 s, probe CPU increase < 10 % of a core, KV state < 64 KiB |
| G8 UI | browser pass on desktop and 375 px width: add/remove companions with keyboard only, summary line, Group captures strip, Stop all, TS Analyzer grouping, Open both in Video Inspector, delete-group dialog |
| G9 mixed versions | new gateway + one old probe: group start refused with the old-probe text, nothing recorded |

### 10.2 Risks

| Risk | Mitigation |
|---|---|
| Multi-node clock offset makes "same instant" approximate | measured `clock_offset_ms` stored per member; NTP is a node prerequisite already (document); Auto-align handles content |
| probe-worker upgrade restarts every probe | schedule; announce in release notes; KV/status show `restarting` briefly |
| Burst of disk writes on NFS with large groups | estimate check, max 4 members, optional `max_capture_write_bps` |
| Meta write fails in the cluster | file-name suffix still groups the files; the UI falls back to the suffix + stamp |
| A stray core NATS subject captured by a future JetStream stream edit | comment in `streams.yaml` (main session) next to the existing request-reply warning |
| Pinned functions edited by accident | the BASELINE bump step runs all identity tests before any image build |
| Followers left armed after the leader vanished | heartbeat liveness disarms them within 20 s |
