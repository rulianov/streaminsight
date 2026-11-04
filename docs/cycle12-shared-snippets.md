# Cycle 12: snippets for the shared files (applied by the main session when merging)

Parallel agents must not edit these files. **Nothing below has been applied.** Design: `docs/cycle12-probe-worker.md` section 13 (this file follows it and
adds what the implementation taught); implementation notes: `docs/cycle12-implementation-notes.md`.

Order for the serial platform step (design 13.5): CRD fields, PriorityClass, KV bucket, then T0 (the 13 CRs keep their resourceVersion).

## 1. `deploy/platform/crds/livesources.streaminsight.io.yaml` (additive; `v1alpha1` unchanged)

Under `spec.versions[0].schema.openAPIV3Schema.properties.spec.properties`, next to `captureSeconds` / `position` (the draft is
`deploy/source-registry/platform/livesources-crd.yaml`, which the main session copied in cycle 11; edit the platform copy, not the draft).
There is **no schema default**, so existing CRs and the follower's server-side apply see no diff: absent means `memory` / `false`.

```yaml
                ringBuffer:       {type: string, enum: [memory, disk]}
                bindGroupAddress: {type: boolean}
```

`kubectl apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml`, then T0: `kubectl get livesources -o custom-columns=N:.metadata.name,RV:.metadata.resourceVersion`
before and after must be identical.

Who writes the fields: nobody in cycle 12 except by hand or the fixture. The follower and the registry do not know them and never remove them (server-side
apply only removes fields its own manager applied before); `crmap.to_spec` / `from_spec` ignore them (the probe reads them from the annotation copy of the spec).
`ringBuffer: disk` is refused by the fixture for every source except `c12-synth-srt` unless `--allow-disk-ring` is given.

## 2. `deploy/platform/nats/streams.yaml` (append to the bootstrap script, after the `SI_LEGACY_BRIDGE` block)

```sh
              # Cycle 12: probe state in shadow mode (latest value per CR name). SOURCE_STATE (primary) is added by cycle 10/13.
              if nats $S kv info SOURCE_STATE_SHADOW >/dev/null 2>&1; then echo "SOURCE_STATE_SHADOW exists"; else
                nats $S kv add SOURCE_STATE_SHADOW --history 1 --ttl 30s --storage file --replicas 1 \
                  --max-bucket-size 64MiB --max-value-size 65536
              fi
              nats $S stream info KV_SOURCE_STATE_SHADOW >/dev/null
```

Add this comment line above the `TELEMETRY` block (no stream change): `# probe samples ~1.25 KB/s/source (cycle 12): 2 GiB holds 2 h for about 229 sources; revisit in cycle 14`.

Facts the implementation relies on (the tester's T0 checks them):
- the probe writes a KV value by publishing to `$KV.SOURCE_STATE_SHADOW.<cr-name>` with `js.publish` (what `kv.put` does) and reads the previous pod's value with the
  stream message-get API (`$JS.API.STREAM.MSG.GET.KV_SOURCE_STATE_SHADOW`, `last_by_subj`), which works on a default bucket; the bucket needs no extra option;
- values are capped at 64 KiB by the probe (`--max-value-size 65536`); no message headers are used;
- **`--ttl 30s`**: a replaced pod only raises the `(pod replaced)` `RECEIVER_RESTART` when the previous entry is younger than 60 s, so with a 30 s TTL the effective window is
  30 s. A pod that is recreated more than 30 s after the old one died raises nothing from this path (a gap the fixture/operator creates by deleting first, then applying). If gate RS
  needs the longer window, use `--ttl 90s`; the consumer rule "KV entries never older than 6 s" (gate SH) is unaffected because the probe refreshes every 2 s.

## 3. `deploy/platform/priorityclasses.yaml` (new, cluster-scoped)

```yaml
apiVersion: scheduling.k8s.io/v1
kind: PriorityClass
metadata: {name: si-probe}
value: 100000
preemptionPolicy: PreemptLowerPriority
globalDefault: false
description: "StreamInsight live probe pods (one per source): above batch jobs, below system classes (plan 5.4, 10.3)"
```

The probe pods and the `probe-worker-node` DaemonSet use `priorityClassName: si-probe`: both fail admission until this object exists.

## 4. Node labels / node settings

None. `streaminsight.io/multicast=true` and `streaminsight.io/if-media=bond0` exist. The slot directory is created by the DaemonSet, not by node prep.

## 5. `deploy/README.md`: new section 5.10

````markdown
### 5.10 Cycle 12: probe-worker (one source per pod, shadow mode)

Design `docs/cycle12-probe-worker.md`, notes `docs/cycle12-implementation-notes.md`. Probe pods are created by the test fixture in this cycle (the operator comes in
cycle 13). legacy-core is not touched. probe-gateway 1.1.0 and media-catalog 1.1.0 are patch releases of earlier services (F-G1 fix, `GET /v1/in-use`, optional `source`).

```sh
# 1. platform (main session, serial): CRD additive fields, PriorityClass si-probe, KV SOURCE_STATE_SHADOW; then T0
kubectl apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml
kubectl apply -f deploy/platform/priorityclasses.yaml
kubectl -n streaminsight-data delete job nats-streams-bootstrap --ignore-not-found && kubectl apply -f deploy/platform/nats/streams.yaml
# 2. images (Kaniko, ECR repositories streaminsight/probe-worker, streaminsight/probe-gateway, streaminsight/media-catalog)
for s in probe-worker probe-gateway media-catalog; do
  services/$s/prepare-context.sh && deploy/kaniko/build.sh $s build-context/$s "$(cat services/$s/VERSION)-$(git rev-parse --short=7 HEAD)"
done
# 3. shared objects: ServiceAccount without token, settings ConfigMap, DaemonSet probe-worker-node (slot directory, image pre-pull)
helm upgrade --install probe-worker deploy/probe-worker -n streaminsight-ingest \
  --set image.repository=<account>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker --set image.tag=<tag> --set appArmorUnconfined=true
kubectl -n streaminsight-ingest rollout status ds/probe-worker-node
# 4. probe-gateway 1.1.0 (route unchanged), media-catalog 1.1.0 and its in-use checker list (values only)
helm upgrade probe-gateway deploy/probe-gateway -n streaminsight-staging --reuse-values --set image.tag=<1.1.0 tag>
helm upgrade media-catalog deploy/media-catalog -n streaminsight-ingest --reuse-values --set image.tag=<1.1.0 tag> \
  --set-json 'config.inUseUrls=["http://ts-analysis-api.streaminsight-ingest.svc.cluster.local","http://probe-gateway.streaminsight-staging.svc.cluster.local"]'
# 5. probes, in the SH0 order (multicast, one SRT, read-only check of production, other SRT one by one; RIST only after approval)
python tests/cycle12/fixture/fixture.py apply --image <account>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker:<tag> \
  --bitrate-from-legacy http://legacy-core.streaminsight-ingest.svc.cluster.local --only <cr-name>...
# Rollback: flip engines back, then delete the probe pods (legacy-core is unaffected throughout)
kubectl -n streaminsight-ingest annotate livesource <cr-name> streaminsight.io/engine=legacy --overwrite   # only CRs the tests flipped (la, SPORTS1-VVC)
python tests/cycle12/fixture/fixture.py delete      # = kubectl -n streaminsight-ingest delete pod -l streaminsight.io/fixture=cycle12
# Order matters when rolling probe-gateway back: remove the probe-gateway URL from config.inUseUrls first (1.0.0 answers 404 for /v1/in-use, media-catalog then answers 503)
```
````

Notes on the commands:
- `config.inUseUrls` is the media-catalog chart key behind `CAT_INUSE_URLS`; the live value on 2026-11-04 is `["http://ts-analysis-api.streaminsight-ingest.svc.cluster.local"]`, so the list keeps it and
  appends probe-gateway. The chart test `tests/cycle12/test_charts.py::test_media_catalog_in_use_urls_are_values_only` renders exactly this value.
- `fixture.py apply` has `--dry-run` (prints `create|keep|recreate|skip` per CR and the reason; touches nothing) and refuses listener inputs, unicast UDP and `ringBuffer: disk` on real sources.
- The fixture never reads the kubeconfig; it calls `kubectl` with the caller's `KUBECONFIG`.

## 6. `docs/migration-plan.md` edits

1. Cycle 12 status line: `**Status: CODED (2026-11-04), local tests pass; cluster tests pending.** Design docs/cycle12-probe-worker.md, notes docs/cycle12-implementation-notes.md. Dependencies: cycles 0, 5 (Step A), 6, 11 (hard); 7, 8, media-catalog 1.1.0 (soft); not 9/10. probe-gateway 1.1.0 (F-G1 fix, /v1/in-use) is part of this cycle.`
2. Section 4.2 row 4 (probe-worker), "Publishes": replace `si.v1.telemetry.*` with `si.v1.telemetry.sample.<id>, si.v1.telemetry.pid.<id>`; replace `KV SOURCE_STATE` with `KV SOURCE_STATE (primary) / SOURCE_STATE_SHADOW (shadow), key = CR name`; mark `si.v1.capture.created` as `(reserved, not published: no consumer)`.
3. Section 5.4: add the row `Memory, supervisor process | 40 MiB | | in-pod ProcessWorker (two Python processes per pod); measured in cycle 12 R2`, and update the 20 Mb/s total to about 305 MiB / 820 MiB (UDP: 290 MiB).
4. Section 5.6: "Liveness fails when the receive loop makes no progress for 15 s" becomes "the in-pod supervisor restarts the receiver after 15 s without progress (legacy); the container is restarted by an in-process watchdog (30 s) and an exec heartbeat backstop. There is no readiness probe: no Service selects probe pods."
5. Section 8.3 "Security" row: "probe pods drop all capabilities except `NET_RAW`" becomes "probe pods drop **all** capabilities (cycle 12 R1: kernel timestamps and drop counters need none)".
6. Section 10.3: "Probe liveness is receive-loop progress; probe readiness is process healthy" becomes the text of edit 4.
7. Cycle 0 "Deviations and findings": append "Re-sampled 2026-11-04 (cycle 12 design): receivers at 0.93x the CPU model, legacy-core pod 1.21x; the 2x was not reproduced in that sample; cycle 12 R2 measures over 24 h."
8. Cycle 9 scope: append "Probe telemetry contract: docs/cycle12-probe-worker.md 3.1 (insert `row`, aggregate `srt` like `Store.srt_metric`, skip `shadow`, dedupe by `(source_id, ts)` with `active`); schemas in services/probe-worker/api/events/."
9. Section 6.4 NATS table, TELEMETRY row: "about 1 KB/s per source" becomes "about 1.25 KB/s per source (row projection; the full sample is 3.4-7 KB and is not published)".
10. Appendix B: add [K8s pod lifecycle](https://kubernetes.io/docs/concepts/workloads/pods/pod-lifecycle/), [K8s downward API](https://kubernetes.io/docs/concepts/workloads/pods/downward-api/), [K8s projected volumes](https://kubernetes.io/docs/concepts/storage/projected-volumes/), [NATS KV](https://docs.nats.io/nats-concepts/jetstream/key-value-store), [NATS ADR-8](https://github.com/nats-io/nats-architecture-and-design/blob/main/adr/ADR-8.md).
11. (new) Cycle 11 "Findings": mark **F-G1 fixed in probe-gateway 1.1.0** (cycle 12): 503 `probe command bus is unavailable; try again` when the bus is down, 400 only for a slow probe. Re-run cycle 11 G7 with the NetworkPolicy blackhole (gate F1 does).
12. (new) Section 9.3 / 9.4 "Resource model": the design table lists 530 MiB for tsn; the formula `100 + 60 x 50 / 8 + 40` gives **515 MiB** for a UDP input (the 15 MiB tool allowance is for SRT/RIST only). The fixture implements the formula; the table value is a typo of the design. Limits are request + 512 MiB (1027 MiB for tsn).
13. (new) Cycle 12 criteria: the `RECEIVER_RESTART` after a pod replacement needs the previous KV entry (TTL 30 s, see section 2 above); gate RS case 4 must apply the new pod within 30 s of deleting the old one, or the bucket TTL goes to 90 s.

## 7. Items for other owners (not done here)

- **alarm-service** `api/events/alarm.raised.schema.json` documents `producer` as `^(legacy-bridge|probe)@`; the design (and scte35-service's consumer schema) use `probe-worker@<version>` for every probe message.
  The probe publishes `probe-worker@<version>` on all four subjects. alarm-service's ingest does not check the pattern (verified in code), so nothing breaks; the schema file should read `^(legacy-bridge|probe-worker)@`.
- **scte35-service** consumer schema: the probe shape in `scte35.event.consumer.schema.json` is satisfied as written (`origin: "live"`, `legacy_id`/`analysis_id` absent).
- **cycle 13** (operator): reuse `deploy/probe-worker/pod-template.yaml` + `pod-variants.yaml` verbatim; the fixture's `classify`, `choose_mbps` and `resources` are the reference implementation of design 6.1 and 9.3.
