# Cycle 13: snippets for shared files (main session; NOTHING applied)

The cycle 13 coder touched only `services/source-controller/`, `deploy/source-controller/`, `tests/cycle13/`, `docs/cycle13-*.md` and `services/probe-worker/`. Everything below belongs
to shared files and is applied serially by the main session, in this order (section numbers = order of application).

## 1. CRD `deploy/platform/crds/livesources.streaminsight.io.yaml`: status additions

Under `spec.versions[0].schema.openAPIV3Schema.properties.status.properties` add (all optional, no defaults; `v1alpha1` unchanged; T0 check: the 13 CRs keep their resourceVersion):

```yaml
                sizing:                      # written only by source-controller: what the running pod is sized for
                  type: object
                  properties:
                    bitrateBps:      {type: integer, format: int64}
                    basis:           {type: string, enum: [spec, measured, legacy, default]}
                    cpu:             {type: string}
                    memoryRequest:   {type: string}
                    memoryLimit:     {type: string}
                    applied:         {type: boolean}
                    lastResizeTime:  {type: string, format: date-time}
                    lastResizeReason: {type: string}          # model-grow | safety-grow | oom | shrink | refit | pin
                    modelVersion:    {type: string}
                measured:                    # quantized (rewritten only when the 5 Mb/s bucket of the bitrate or the peak changes), never live telemetry
                  type: object
                  properties:
                    bitrateBps:      {type: integer, format: int64}
                    peakBitrateBps:  {type: integer, format: int64}
                    workingSetBytes: {type: integer, format: int64}
                    observedTime:    {type: string, format: date-time}
                restarts:                    # container restarts of the CURRENT pod as the kubelet reports them
                  type: object
                  properties:
                    count:      {type: integer}
                    lastReason: {type: string}
                    lastTime:   {type: string, format: date-time}
```

and two printer columns (design 2 names them `Mbps` / `Mem`; a printer column cannot divide, so the bitrate column shows bits per second and is named `Bitrate`):

```yaml
        - {name: Bitrate,  type: integer, jsonPath: .status.sizing.bitrateBps, priority: 1}
        - {name: MemLimit, type: string,  jsonPath: .status.sizing.memoryLimit, priority: 1}
```

`status.conditions` (list-map by `type`) already exists; the operator writes the types `Scheduled`, `Resized`, `MemoryHeadroom`, `ConfigValid` with the reasons listed in `docs/cycle13-implementation-notes.md` section 6.

## 2. New CRD `deploy/platform/crds/proberollouts.streaminsight.io.yaml`

```yaml
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: proberollouts.streaminsight.io
  annotations: {streaminsight.io/owner-cycle: "13"}
spec:
  group: streaminsight.io
  scope: Namespaced
  names: {kind: ProbeRollout, listKind: ProbeRolloutList, plural: proberollouts, singular: proberollout, shortNames: [prollout], categories: [streaminsight]}
  versions:
    - name: v1alpha1
      served: true
      storage: true
      subresources: {status: {}}
      additionalPrinterColumns:
        - {name: Image,   type: string,  jsonPath: .spec.image}
        - {name: Phase,   type: string,  jsonPath: .status.phase}
        - {name: Updated, type: integer, jsonPath: .status.updated}
        - {name: Total,   type: integer, jsonPath: .status.total}
        - {name: Age,     type: date,    jsonPath: .metadata.creationTimestamp}
      schema:
        openAPIV3Schema:
          type: object
          required: [spec]
          properties:
            spec:
              type: object
              required: [image]
              properties:
                image:                 {type: string, minLength: 1, maxLength: 512}
                maxUnavailablePercent: {type: number, minimum: 0.1, maximum: 100, default: 5}   # the operator reads it from its ConfigMap today (config.rollout.maxUnavailablePercent); reserved here
                strategy:              {type: string, enum: [auto], default: auto}              # make-before-break for cni / multicast-host, break-before-make for listener-host, chosen per class
                paused:                {type: boolean, default: false}
                canarySelector:
                  type: object
                  properties:
                    matchLabels: {type: object, additionalProperties: {type: string}}           # labels on the LiveSource objects
            status:
              type: object
              properties:
                phase:     {type: string, enum: [Progressing, Complete, Paused]}
                updated:   {type: integer}
                total:     {type: integer}
                failed:    {type: integer}
                startedAt: {type: string, format: date-time}
```

Only the object named `default` in `streaminsight-ingest` is read. Without it the operator uses its configured default image (`probeImage`).

## 3. ValidatingAdmissionPolicy for operator-created pods

No new file in `deploy/platform/policies/`: the policy is the optional template of the chart, rendered separately so the cluster-scoped objects stay under the main session's control:

```bash
helm template source-controller deploy/source-controller -n streaminsight-staging \
  --set image.repository=x --set image.tag=x --set probeImage=x \
  --set vap.enabled=true --set vap.imageRepository=<account>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-worker \
  --set 'vap.validationActions={Warn,Audit}' -s templates/vap.yaml | kubectl apply --server-side -f -     # first Warn+Audit, then Deny
```

Differences from the design text (section 7): Secret volumes are matched by NAME PREFIX `ls-` (the registry names a passphrase Secret like its LiveSource, `ls-<slug>-<hash>`); admission cannot read a Secret's labels and
the design's `si-source-*` does not exist in the repository. The policy matches CREATE only (image and volumes are immutable; the operator's later writes are annotation patches and `pods/resize`).
**The CEL could not be evaluated locally** (the CEL library needs re2): cluster test T0 must run `kubectl apply --dry-run=server` first and create one valid probe pod through the operator under `Warn`.

## 4. NATS permissions `deploy/platform/nats/`

- Operator user: subscribe `$KV.SOURCE_STATE.>`, `$KV.SOURCE_STATE_SHADOW.>` and the JetStream API calls of a KV watch (`$JS.API.STREAM.INFO.KV_SOURCE_STATE*`, `$JS.API.CONSUMER.CREATE.KV_SOURCE_STATE*.>`, `$JS.API.CONSUMER.DELETE.KV_SOURCE_STATE*.>`, `_INBOX.>`);
  publish `si.v1.probe.ctl.*.set_active` (and receive replies on `_INBOX.>`).
- Probe pods: subscribe `si.v1.probe.ctl.*.set_active` (each pod uses its own uid; NATS subject permissions cannot name a pod, so the wildcard stays).
- **Deviation from the design (section 12): the verb is NOT `si.v1.probe.cmd.<source>.set_active`.** Command subjects are addressed by source and subscribed only by the ACTIVE pod, so they can neither reach an inactive new pod nor
  choose between the two pods of a replacement. The control subject is `si.v1.probe.ctl.<pod_uid>.set_active` (probe-worker 1.1.0, `api/probe-ctl.schema.json`); `api/probe-cmd.schema.json` stays byte-equal to the probe-gateway copy.
- The KV bucket `SOURCE_STATE` (primary) is needed by gate G11 (record flip); `SOURCE_STATE_SHADOW` exists since cycle 12. Create it the way `streams.yaml` creates the shadow bucket (`--history 1 --ttl 90s`) if cycle 10 has not.

## 5. `deploy/probe-worker/` (cycle 12 chart, shared)

- `Chart.yaml`: `appVersion: "1.1.0"` (probe-worker 1.1.0 is built from `services/probe-worker`).
- `values.yaml` `podTemplate`: replace the cycle 12 design constants by the refit (the operator reads its own ConfigMap, but the fixture and the documentation read this block):

```yaml
podTemplate:
  terminationGracePeriodSeconds: 90
  # refit of docs/cycle12-shadow-final.md section 5: cpu = 75 m + 9 m x Mb/s ; memory = 75 Mi + 1.06 x ring + 10 Mi x tool (the supervisor 34.7 + tracker 13.3 MiB are inside the 75 Mi) ; limit adds the two headrooms
  cpuBaseMilli: 75
  cpuPerMbpsMilli: 9
  memoryBaseMiB: 75
  memoryRingFactor: 1.06      # new key; tests/cycle12/fixture/fixture.py ignores it (still ring x 1.0): update the fixture only if it is kept after the handover
  memoryToolMiB: 10
  memorySupervisorMiB: 0
  memoryLimitHeadroomMiB: 512
  defaultBitrateMbps: 20
  slotsHostDir: /var/lib/streaminsight/thumbnail-slots
```

- `pod-template.yaml` / `pod-variants.yaml`: **unchanged**; the operator copies them into its image (`prepare-context.sh`) and adds on top: labels `app.kubernetes.io/managed-by=source-controller` and `streaminsight.io/cr`, a controller ownerReference,
  `resizePolicy`, env `PROBE_SHADOW` / `PROBE_ACTIVE`, the `active` item of the config projection and its annotations. A changed template is detected through `streaminsight.io/template-rev` and treated like an image change (paced by ProbeRollout).

## 6. `deploy/README.md`: cycle 13 section (new)

```
### Cycle 13: source-controller (operator)
Prerequisites (main session, serial): CRD status additions and proberollouts CRD (docs/cycle13-shared-snippets.md 1-2), PriorityClass si-probe, probe-worker 1.1.0 deployed to the DaemonSet, NATS permissions (4),
optionally the VAP (3). Images: `services/source-controller/prepare-context.sh` then the Kaniko job (the template files come from deploy/probe-worker). Install in streaminsight-staging:
  helm upgrade --install source-controller deploy/source-controller -n streaminsight-staging \
    --set image.repository=<ecr>/streaminsight/source-controller --set image.tag=<tag> --set probeImage=<ecr>/streaminsight/probe-worker:<tag>
Handover from the cycle 12 fixture: `CONFIRM_HANDOVER=yes tests/cycle13/01-handover-fixture.sh` (one source at a time, one reconnect per shadow source).
Rollback: scale the operator to 0 (running probes keep running, bare pods); the cycle 12 fixture can recreate the shadow pods.
```

## 7. `docs/migration-plan.md`: cycle 13 section

Replace the status line with `Status: CODED (date), waiting for deploy and cluster test` and add to the scope/acceptance:

- annotations `streaminsight.io/record` (`legacy|probe`, valid only with `engine=probe`; `probe` replaces the pod make-before-break with `PROBE_SHADOW=false`) and `streaminsight.io/shadow` (default true);
- proactive in-place resize through `pods/resize` (limit first, then requests) with model / safety / OOM triggers; shrink REQUESTS only after the lower level held for the whole window (default 30 min), never within the quiet period after a grow, limits only
  after gate G5 (`config.sizing.shrinkLimits`); cap 8 GiB per pod; relocation off on one node;
- refit constants (CPU 75 m + 9 m x Mb/s, memory 75 Mi + 1.06 x ring + 10 Mi x tool, limit +512 Mi); supervisor kept in this cycle, inline-mode decision moves to cycle 14;
- probe-worker 1.1.0 (KV `cgroup` fields, `si.v1.probe.ctl.<pod_uid>.set_active`);
- gates G1-G15 of `docs/cycle13-source-controller.md` section 11 with the G5 cool-down test (three dips shorter than the window cause NO resize) and the scripts in `tests/cycle13/`.

## 8. Order and checks for the main session

1. CRDs (1, 2): `kubectl apply --server-side`; the 13 LiveSources keep their resourceVersion.
2. probe-worker 1.1.0: build, roll the DaemonSet image, redeploy nothing else (the fixture pods are replaced by the handover). Verify a KV value has `cgroup`.
3. NATS permissions (4), bucket `SOURCE_STATE`.
4. source-controller image build and install (6); `tests/cycle13/00-t0-preconditions.sh`.
5. Optional VAP (3) in Warn+Audit, then Deny after G1.
6. Handover (01), then the gates in the order of `tests/cycle13/run-all.sh`.
