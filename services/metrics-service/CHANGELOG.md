# Changelog

## 1.0.0
- Migration cycle 9: first release. Serves `GET /api/streams/{id}/series`, `/bitrates`, `/srt` and `GET /api/metrics` of the monolith on PostgreSQL
  (database `metrics`), byte-identical JSON, and the additive `/v1/metrics/sources/{id}/series`, `/v1/metrics/stats`, `/v1/admin/{purge,resync}`.
- One image, five roles (`python -m metrics_service api | writer | rollup | partitions | migrate`): Deployments `metrics-service-api` (HPA 2..6, PDB) and
  `metrics-service-writer` (1 ordered consumer, no HPA, no KEDA), CronJobs `metrics-service-rollup` (*/5) and `metrics-service-partitions` (*/15),
  pre-install/pre-upgrade migrate Job.
- Parity by construction: the handler subclasses the unmodified baseline `ApiHandler` (streamscope 0.14.0, `1eab3b9`) and copies the four `do_GET` branches;
  `HistoryManager` is `MonitorManager.bitrate_history/_worker/srt_report` copied verbatim (tests compare their AST with the baseline's). Queries run in
  PostgreSQL behind a `StoreAdapter` that returns legacy keys, key order and Python types; order-sensitive aggregates use `ORDER BY ts`.
- Data: `samples_1s` (hourly partitions, raw 192 h), `samples_1m`, `pid_1m`, `srt_1m` (daily, 30 d). Windows below the raw floor are answered from the
  1-minute rollups with `X-SI-Approximate: rollup-1m`.
- Writer: one ordered JetStream consumer on `si.v1.telemetry.>`, cursor in PostgreSQL in the batch transaction, COPY into a temp table then
  `INSERT ... ON CONFLICT DO NOTHING`; skips `Si-Shadow`/`shadow` and inactive probes; handover overlap guard (0.5 s); SRT open minutes of probe sources are
  accumulated in Python exactly like `Store.srt_metric`; legacy `srt_metrics` rows are replaced (`samples` only grows). Anti-entropy by (stream, hour) digests.
- Live slices (last hour of `/bitrates`, live `/srt`) come from the record owner: legacy-core or probe-gateway. DB-down fallback to legacy-core
  (`X-SI-Upstream: legacy-core`).
- `python -m metrics_service.spike`: spikes S1/S2 (float and PID order against the baseline `Store`).
- Route (`route.enabled`, default false): `Exact /api/metrics`, `PathPrefix /v1/metrics`. The history paths are reached through probe-gateway `config.historyUrl`.
