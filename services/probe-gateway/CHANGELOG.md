# Changelog

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- No changes of its own; released with the product version.

## 2.4.0
- No changes of its own; released with the product version.

## 2.3.0
- New route `/api/inputs/test`.

## 2.2.0
- One product version. Includes the shared code of 2.2.0: per-second classification, channel status, alarm texts (draft) and the PTS_error clock fix.

## 2.1.0
- `bitrate_history` `step` argument in the command schema; history requests forward `Accept-Encoding`.

## 2.0.0
- First release under the one product version. Built from the repository's current `src/` (no pinned commit).

## 1.4.1 (cycle 30 post-test fix)
- D1: group trigger arm returns the flat trigger state plus `group` (the probe nests it under `trigger`); the UI toast no longer shows NaN.

## 1.4.0 (cycle 30, multi-stream capture)
- Group capture on the three Exact capture paths, using the shared planner `streamscope.capturegroup` (baseline 1ba9971 = monolith 0.21.0):
  `POST /api/capture` and `/api/capture/trigger` with `companions` fan out one command per member in parallel (`group_start`, `group_buffer`,
  `group_arm` on `si.v1.probe.cmd.<id>`), all or nothing with rollback; `POST /api/capture/stop` and `DELETE /api/capture/trigger` with
  `group_id` are scatter-gather requests on core NATS `si.v1.capture.group.<gid>.stop|disarm` (3 s, missing members listed `unreachable`).
  Requests without `companions` / `group_id` take the unchanged code paths.
- An old probe (404 `unknown probe command` to a group verb) is refused with `<input> runs an older probe that cannot record in a group; update probe-worker`.
- New `GET /api/capture/capabilities` (chart: Exact GET route). Settings `PG_CAPTURE_GROUP_MAX_MEMBERS` (4), `PG_CAPTURE_GROUP_STOP_MARGIN_S` (0.5), `PG_MAX_CAPTURE_WRITE_BPS` (0).
- Verbs and subjects live in one table (`natscmd.GROUP_VERBS`, `GROUP_SCATTER`); the group verbs are not exposed by `/v1/probe/<id>/<verb>`.
- Limits: no free-space estimate (the gateway cannot see the capture volume); the write budget counts only the group's own members.

## 1.3.0 (release 1.5)
- Cycle 16a. Legacy-free mode: `config.legacyUrl: ""` never proxies. Missing CR or `engine=legacy` -> 400 `{"error":"unknown input"}`, other unknown paths -> 404, history from `config.historyUrl`. With a legacy URL the behaviour is unchanged. Rebuilt on baseline 59a07b5 (monolith 0.18.0).

## 1.2.0 (release 1.2, 2026-11-22)
- `GET /v1/in-use`: capture names with the UTC offset of cycle 23 U4d (`<id>-YYYYmmdd-HHMMSS[+-]hhmm-<kind>.ts`, also `+0000`
  and positive offsets) are attributed to their source; old names without an offset still are. Before, a name with `+hhmm`
  had no owner, so a probe's recording in progress was not reported in use.

## 1.1.0
- Fix F-G1 (cycle 11 gate G7): an unreachable bus now answers **503** `probe command bus is unavailable; try again` quickly, never 400
  `receiver command timed out`. A client that is not connected (closed, reconnecting, not yet connected) is refused at once (nats-py would
  buffer the publish until the request timeout); after a request timeout one `flush(1 s)` PING/PONG round trip decides: it fails -> 503, it
  succeeds -> the probe is slow -> 400 `receiver command timed out`. The connection is made (and retried) in the background with
  `ping_interval=10`, `max_outstanding_pings=2` (a blackholed connection is marked stale in about 30 s; nats-py default 120 s).
  `/readyz` still does not depend on NATS. Metric `gateway_nats_total{outcome="bus_down"}` counts both 503 paths.
- New `GET /v1/in-use?path=` (internal, not routed): the in-use checker of media-catalog for captures a probe pod is writing. The owner is the
  engine=probe source whose id is followed by `-YYYYmmdd-HHMMSS-` in the file name (longest id wins); no owner or no responders ->
  `{"in_use": false}`; timeout or bus down -> 503.
- Additive; N-1 safe (1.0.0 answers 404 for `/v1/in-use`: remove the URL from media-catalog's `CAT_INUSE_URLS` before rolling back).

## 1.0.0
- First extraction (migration cycle 11) of the per-source command routes of the monolith (baseline `1eab3b9`, v0.14.0):
  `GET|HEAD /api/streams/{id}/thumbnail|pidstats|bitrates|srt|series`, `POST /api/capture`, `POST /api/capture/stop`,
  `POST|DELETE /api/capture/trigger`. The handler subclasses the unmodified `ApiHandler`.
- Routing per request by the `streaminsight.io/engine` annotation of the source's `LiveSource` (informer, read-only RBAC):
  `legacy` (default, every source in this cycle) is a verbatim reverse proxy to legacy-core; `probe` is a NATS request-reply on
  `si.v1.probe.cmd.<id>.<verb>` whose answers are shaped exactly as legacy's (status codes and error texts), with single-flight plus a 1 s cache for
  thumbnails.
- `/bitrates`, `/srt`, `/series` are forwarded to `PG_HISTORY_URL` (default legacy-core; metrics-service after cycle 9).
- Internal `POST /v1/probe/{id}/{verb}` for metrics-service, media-catalog and the registry's history fan-out; 409 for sources run by legacy-core.
- `PG_REGISTRY_URL` implements the portability fallback `route.methodSplit=false`: POST/DELETE `/api/streams*` are handed to source-registry.
