# Cycle 8: deploy notes (deployer, 2026-11-04)

Images (ECR 123456789012, us-east-1), all built with Kaniko from HEAD dd0a9a2:
- streaminsight/scte35-service:1.0.0-dd0a9a2 @ sha256:e33fe110f795ff5eb566c0b7f8f574adb39c1a680b460a5c2c2bb58974d47761 (new IMMUTABLE repo)
- streaminsight/legacy-bridge:1.1.0-dd0a9a2 @ sha256:fa82993a4daa327210d10af983571d10a299df11489236211533aab601c9e2f8
- streaminsight/ts-analysis:1.1.0-dd0a9a2 @ sha256:875ac4019a8aceaf2735010f534e3b8781514e660e91fe37457f4dabdb7184ae

Helm: scte35-service rev 1 (staging, route OFF); legacy-bridge-scte35 rev 1 (ingest); ts-analysis rev 24 (1.1.0, config.dbOwners -> scte35-service).
The alarm `legacy-bridge` (rev 5) and `alarm-service` (rev 13) were not touched.

Findings:
- `deploy/scte35-service/db-init.sh` required `KUBECONFIG`; it now falls back to kubectl's default config when unset.
- `deploy/kaniko/build.sh` still requires the `KUBECONFIG` env var (path only); it was set to the default path for the build.
- The ingest replayed retained EVENTS from seq 1; 2 old messages (seq 2037, 2038, `si.v1.scte35.event`) are not JSON and were skipped (`ingest.bad_event`), cursor not stalled.
- The first anti-entropy request failed (`no responders`) because the bridge was not installed yet; the next one (60 s later) succeeded with 0 mismatched blocks.
- `helm --wait` returned before the HPA's second API pod; it was Ready about 15 s later.
