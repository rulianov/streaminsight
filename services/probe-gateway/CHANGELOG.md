# Changelog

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
