# Cycle 9: proposed edits to shared files (main session applies; nothing here has been applied)

Design: `docs/cycle9-metrics-service.md`. Cycle 9 agents touch only `services/metrics-service/`, `services/legacy-bridge/` (1.2.0, expand-only), `deploy/metrics-service/`, `deploy/legacy-bridge/` (values for the third release), `tests/cycle9/`, `docs/cycle9-*.md`.

## 1. `deploy/platform/cnpg/cluster.yaml`: managed role `metrics`

```yaml
      - name: metrics            # cycle 9; password Secret created by deploy/metrics-service/db-init.sh
        ensure: present
        login: true
        passwordSecret:
          name: metrics-db-credentials
```

Then: `DB=metrics ROLE=metrics APP_SECRET=metrics-service-db COMMENT=metrics-service ING_NS=streaminsight-staging deploy/metrics-service/db-init.sh` (copy of the scte35 script).

No PostgreSQL parameter change in this cycle. The PVC size (8Gi, `local-path`, no quota) is nominal; staging needs about 4 GB at 8-day raw retention (design 2.2). Revisit `shared_buffers` (256MB) only if G9 shows PG as the bottleneck.

## 2. `deploy/platform/nats/streams.yaml`

**No change.** TELEMETRY (`si.v1.telemetry.>`, 2 h, 2 GiB) already covers `sample`, `pid`, `srt`, `sync`; the bridge adds about 85 MB per 2 h. KV keys `metrics`, `pid_metrics`, `srt_metrics` are created by the bridge (CAS create) in `SI_LEGACY_BRIDGE` (16 MiB, values under 2 KB). The resync subject `si.v1.legacy.bridge.resync.metrics` is core request-reply and must **not** be added to any stream.

Note for cycle 14 (not now): the writer partition step would add a `subject_transform` to TELEMETRY (design 5).

## 3. `deploy/README.md`: new section `### 5.11 Cycle 9: metrics-service` (after 5.10)

````markdown
### 5.11 Cycle 9: metrics-service

**metrics-service** (`streaminsight-staging`: `metrics-service-api` 2..6 pods with HPA and PDB, `metrics-service-writer` 1 pod, CronJobs `metrics-service-rollup` (*/5) and
`metrics-service-partitions` (*/15)) owns PostgreSQL database `metrics` (`samples_1s` hourly partitions, raw 8 days; `samples_1m`, `pid_1m`, `srt_1m` daily, 30 days). It serves
`GET /api/streams/{id}/bitrates|srt|series` (through probe-gateway `config.historyUrl`) and `GET /api/metrics` byte-identically to the monolith, plus `/v1/metrics/*`.
It consumes TELEMETRY: legacy rows from a third bridge release **legacy-bridge-metrics** (`streaminsight-ingest`, legacy-bridge 1.2.0, `ts`-tail of `metrics`, `pid_metrics`,
`srt_metrics`) and probe samples (shadow and inactive ones are skipped). **No backfill.** Design: `docs/cycle9-metrics-service.md`.

```bash
aws ecr create-repository --repository-name streaminsight/metrics-service --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session): role `metrics` in deploy/platform/cnpg/cluster.yaml (no NATS change)
DB=metrics ROLE=metrics APP_SECRET=metrics-service-db COMMENT=metrics-service ING_NS=streaminsight-staging deploy/metrics-service/db-init.sh
# 2. images
services/metrics-service/prepare-context.sh && deploy/kaniko/build.sh metrics-service build-context/metrics-service 1.0.0-<sha7>
services/legacy-bridge/prepare-context.sh  && deploy/kaniko/build.sh legacy-bridge  build-context/legacy-bridge  1.2.0-<sha7>
# 3. service first (route OFF, historyUrl unchanged), then the metrics bridge. Do NOT upgrade the alarm or scte35 bridge releases here.
helm upgrade --install metrics-service deploy/metrics-service -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/metrics-service --set image.tag=1.0.0-<sha7> --wait
helm upgrade --install legacy-bridge-metrics deploy/legacy-bridge -n streaminsight-ingest --set nameOverride=legacy-bridge-metrics \
  --set config.tables=metrics\,pid_metrics\,srt_metrics --set config.resyncSubject=si.v1.legacy.bridge.resync.metrics \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/legacy-bridge --set image.tag=1.2.0-<sha7> --wait
# 4. gates, 24 h soak, then (user OK):
helm upgrade probe-gateway deploy/probe-gateway -n streaminsight-staging --reset-then-reuse-values \
  --set config.historyUrl=http://metrics-service-api.streaminsight-staging.svc
helm upgrade metrics-service deploy/metrics-service -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- The history paths reach the browser only while the **probe-gateway route** is enabled (cycle 11); `historyUrl` alone affects only traffic through probe-gateway.
- Rollback: `--set config.historyUrl=""` on probe-gateway and `route.enabled=false`; legacy-core never stopped storing.
- Responses that used 1-minute rollups (windows older than raw retention) carry `X-SI-Approximate: rollup-1m`.
- DB down: with `config.legacyFallback` true the legacy paths are answered by legacy-core (`X-SI-Upstream: legacy-core`), else 503.
- Three bridge releases now read legacy's SQLite read-only (alarms, scte35, metrics), one KV key set each in `SI_LEGACY_BRIDGE`.
````

In README section 5 "Deployment order", item 9 becomes "metrics-service (with the `legacy-bridge-metrics` release)".

## 4. `docs/migration-plan.md`

1. **Cycle 9 block**: add `**Status: DESIGNED (2026-11-07).** Design docs/cycle9-metrics-service.md.` and the decisions: verbatim handler/manager copy over a PostgreSQL `StoreAdapter` and live adapters (legacy-core or probe, by record owner); `samples_1s` hourly partitions (raw 8 d), `samples_1m`/`pid_1m`/`srt_1m` daily (30 d); one ordered writer with the cursor in PostgreSQL, no KEDA; legacy-bridge 1.2.0 `ts`-tail as release `legacy-bridge-metrics`; anti-entropy by (stream, hour); routes via probe-gateway `historyUrl` plus `Exact /api/metrics` and `PathPrefix /v1/metrics`; no backfill.
2. **Cycle 9 acceptance**: replace with "closed 15 min, 1 h, 6 h, 24 h windows inside the staging window: `/series`, `/bitrates`, `/srt` and `/api/metrics` byte-identical to legacy-core and to the reference model R; live windows equal except the newest 2 s / open minute; windows spanning a receiver restart (historical and synthetic) equal R; ingest row sets equal SQLite's per (stream, hour); writer lag p99 and max under 5 s at 13 sources (24 h) and with a synthetic 2,000 sources x 1 Hz for 30 min with 0 lost rows; expired partitions dropped and older windows served from rollups".
3. **Section 4.2 row 5** (metrics-service): API `/v1/metrics/*` (not `/v1/sources/{id}/series`: source-registry owns `PathPrefix /v1/sources`); consumes `si.v1.telemetry.{sample,pid,srt,sync}`; scaling signal "writer: 1 ordered consumer (lag alert 5 s; partition token when one writer passes 70 % of a core); query: HPA CPU"; kind "2 deployments + 2 CronJobs, 1 image".
4. **Section 4.3** communication table, row "probe -> metrics/alarms/scte35": metrics idempotency key is `(source_id, ts)` with the `active` flag; add row "metrics-service -> legacy-core / probe-gateway | sync | HTTP | live last-hour slice of `/bitrates` and the live `/srt` report".
5. **Section 6.3**: raw 1 s retention is a setting (staging 8 d, 1,000+ sources 6 h); `/series` buckets are `window/900` seconds, so exact answers need raw rows, and windows older than raw are approximated from 1-minute rollups (`X-SI-Approximate`).
6. **Section 6.4**: root disk is now 107 GB with 87 GB free (2026-11-07); recompute the PVC budget; per-source sizes are measured by cycle 9 G13.
7. **Cycle 7 section 6 note** (in the cycle 7 block or a footnote): `srt_metrics` open minutes are published as state upserts (`si.v1.telemetry.srt`, Msg-Id `legacy-core/srt/<id>/<ts>/<samples>`), not closed minutes only; subjects carry the stream id token.
8. **Appendix A**: unchanged (owners already match); add "(via probe-gateway `historyUrl`)" to the `/bitrates`, `/srt`, `/series` row.
9. **Section 12.3 (pending with the user)**: add the six cycle 9 open questions (design section 11).
10. **Findings** F1-F3 (design 12) under section 3 or 12.4: legacy prunes only at shutdown; the "1 hour" graph preset never uses live samples; root-disk size changed.

## 5. Configuration of other services (main session, when metrics-service is deployed)

- source-registry `REG_HISTORY_OWNERS` (history fan-out for `DELETE /v1/sources/{id}/history`): add `{"name":"metrics-service","url":"http://metrics-service-api.streaminsight-staging.svc"}`; the body must include `"confirmation":"DELETE"` (cycle 8 F4).
- ts-analysis `TA_DB_OWNERS` (`DELETE /api/database` scope=all fan-out, cycle 8 6.1): add metrics-service.
- probe-gateway `config.historyUrl` (section 3, step 4) only after the soak and the user's OK.

## 6. `CLAUDE.md`

No change.
