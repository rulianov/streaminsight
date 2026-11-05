# Cycle 12 deploy notes (2026-11-05)

Source: main a55ad0d. No chart or code changes were needed. No probe pods were created (the cluster tester creates them in the SH0 order).

## Images (ECR 123456789012, us-east-1, IMMUTABLE)
- streaminsight/probe-worker:1.0.0-a55ad0d  sha256:2faa5f432cf45c3681087120456a7010bf7f12cd387f8175b1b18c9d88d4faac (repository created)
- streaminsight/probe-gateway:1.1.0-a55ad0d sha256:eedcbe44cc6ec32a3df5c1ee43191f9a0e6e5917d189a894298cd4d39dfba8ef
- streaminsight/media-catalog:1.1.0-a55ad0d sha256:801b35b21ad5a7634dcc06d33be80cadf59833d945ab8c22ba073035bad497f5

## Platform step
KV SOURCE_STATE_SHADOW created with a one-off nats-box pod in streaminsight-data (history 1, ttl 90s, file, 1 replica, max bucket 64 MiB, max value 64 KiB), guarded by `kv info` (idempotent).
Existing streams and buckets were not touched. The CRD (ringBuffer, bindGroupAddress) and PriorityClass si-probe were applied beforehand by the user.

## Helm
- probe-worker (streaminsight-ingest): revision 1, appArmorUnconfined=true; DaemonSet probe-worker-node 1/1.
- probe-gateway (streaminsight-staging): revision 13 -> 14, `--reset-then-reuse-values`, route.enabled stays false.
- media-catalog (streaminsight-ingest): revision 9 -> 10, `--reset-then-reuse-values`, values key `config.inUseUrls` = ts-analysis-api and probe-gateway Service URLs.

## Rollback
Remove the probe-gateway URL from config.inUseUrls first, then `helm rollback media-catalog 9 -n streaminsight-ingest` and `helm rollback probe-gateway 13 -n streaminsight-staging`; `helm uninstall probe-worker -n streaminsight-ingest`.
Note: `--reuse-values` is not enough for these upgrades, `--reset-then-reuse-values` was used as in earlier cycles.
