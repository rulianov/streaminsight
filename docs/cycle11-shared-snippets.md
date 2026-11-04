# Cycle 11: snippets for the shared files (applied by the main session when merging)

Parallel agents must not edit these files. Nothing below has been applied. Design: `docs/cycle11-source-registry.md`; implementation notes: `docs/cycle11-implementation-notes.md`.
The two platform objects exist as drafts in `deploy/source-registry/platform/` (identical to sections 1 and 2); copy them, do not retype them.

## 1. `deploy/platform/crds/livesources.streaminsight.io.yaml` (new file): the `LiveSource` CRD

Copy of `deploy/source-registry/platform/livesources-crd.yaml`. Apply with `kubectl apply --server-side`, then `kubectl wait --for condition=established crd/livesources.streaminsight.io`.
Never from a Helm chart (Helm does not upgrade or delete CRDs; deleting the CRD deletes every CR).

```yaml
# DRAFT of deploy/platform/crds/livesources.streaminsight.io.yaml (cycle 11, docs/cycle11-source-registry.md section 3.1).
# Installed serially by the main session with `kubectl apply --server-side -f`; NOT part of any Helm chart (Helm never upgrades or deletes
# CRDs, and deleting a CRD deletes every CR). The schema checks types and structure only, never legacy's business ranges.
apiVersion: apiextensions.k8s.io/v1
kind: CustomResourceDefinition
metadata:
  name: livesources.streaminsight.io
  annotations: {streaminsight.io/owner-cycle: "11"}
spec:
  group: streaminsight.io
  scope: Namespaced
  names: {kind: LiveSource, listKind: LiveSourceList, plural: livesources, singular: livesource,
          shortNames: [lsrc], categories: [streaminsight]}
  versions:
    - name: v1alpha1
      served: true
      storage: true
      subresources: {status: {}}
      additionalPrinterColumns:
        - {name: Source,  type: string,  jsonPath: .spec.sourceId}
        - {name: Enabled, type: boolean, jsonPath: .spec.enabled}
        - {name: URL,     type: string,  jsonPath: .spec.url, priority: 1}
        - {name: Engine,  type: string,  jsonPath: ".metadata.annotations['streaminsight\\.io/engine']"}
        - {name: Phase,   type: string,  jsonPath: .status.phase}
        - {name: Age,     type: date,    jsonPath: .metadata.creationTimestamp}
      schema:
        openAPIV3Schema:
          type: object
          required: [spec]
          properties:
            spec:
              type: object
              required: [sourceId, displayName, url, interface, enabled, expectedBitrateBps, captureSeconds, limits, link, position]
              x-kubernetes-validations:
                - {rule: "self.sourceId == oldSelf.sourceId", message: "sourceId is immutable"}
              properties:
                sourceId:           {type: string, minLength: 1, maxLength: 253}
                displayName:        {type: string, maxLength: 4096}
                url:                {type: string, maxLength: 4096}
                interface:          {type: string, maxLength: 256}
                enabled:            {type: boolean}
                expectedBitrateBps: {type: integer, format: int64}
                captureSeconds:     {type: integer}
                position:           {type: integer, format: int64, minimum: 0}
                limits:
                  type: object
                  required: [bitrateTolerancePercent, dfMs, pcrJitterMs, pcrAccuracyAlarm]
                  properties:
                    bitrateTolerancePercent: {type: number}
                    dfMs:                    {type: number}
                    pcrJitterMs:             {type: number}
                    pcrAccuracyAlarm:        {type: boolean}
                link:
                  type: object
                  required: [mode, latencyMs, encryptionBits, ristBufferMs]
                  properties:
                    mode:           {type: string, enum: [caller, listener]}
                    latencyMs:      {type: integer}
                    encryptionBits: {type: integer}
                    ristBufferMs:   {type: integer}
                    passphraseSecretRef:
                      type: object
                      required: [name]
                      properties: {name: {type: string, maxLength: 253}}
            status:                       # written ONLY by source-controller (cycle 13), on phase changes
              type: object
              properties:
                phase:              {type: string, enum: [Pending, Running, Restarting, Unschedulable, Disabled]}
                reason:             {type: string, maxLength: 1024}
                podName:            {type: string}
                nodeName:           {type: string}
                probeClass:         {type: string, enum: [cni, multicast-host, listener-host]}
                listenAddress:      {type: string}
                image:              {type: string}
                observedGeneration: {type: integer, format: int64}
                conditions:
                  type: array
                  maxItems: 16
                  x-kubernetes-list-type: map
                  x-kubernetes-list-map-keys: [type]
                  items:
                    type: object
                    required: [type, status]
                    properties:
                      type: {type: string}
                      status: {type: string, enum: ["True", "False", "Unknown"]}
                      reason: {type: string}
                      message: {type: string, maxLength: 1024}
                      lastTransitionTime: {type: string, format: date-time}
```

## 2. `deploy/platform/policies/si-source-secrets-guard.yaml` (new file): ValidatingAdmissionPolicy limiting the registry's Secret writes

Copy of `deploy/source-registry/platform/source-secrets-guard.yaml`. One difference from the design text, on purpose: the label test uses `'key' in labels` and `labels['key']` instead of
the optional syntax `labels.?['key'].orValue('')` (which the design itself marked [unverified]; `.?[` is also not the CEL spelling of an optional index, that is `[?'key']`). The plain form needs
no optional library. If `kubectl apply` rejects the policy, the deployer reports the error text before anything else is changed.

```yaml
# DRAFT of deploy/platform/policies/si-source-secrets-guard.yaml (cycle 11, docs/cycle11-source-registry.md section 6).
# RBAC cannot restrict `create` by name, so the registry's Roles (which grant create/patch/delete on Secrets) would otherwise allow writing
# ANY Secret of streaminsight-ingest (legacy-core-config, database credentials ...). This ValidatingAdmissionPolicy limits the registry's
# service accounts to Secrets labelled streaminsight.io/component=source-passphrase. Stable since Kubernetes v1.30 (k3s here is v1.36.5).
# Installed serially by the main session (`kubectl apply --server-side -f`), after the CRD. Cluster test T0.3 proves the denials.
#
# Difference from the design text: the label lookup uses plain `in` / index instead of the optional syntax `labels.?['k'].orValue('')`
# (the design marked that syntax [unverified] for VAP; the plain form needs no optional library and means the same).
# The si-c11-scratch condition serves gate G5 only and can be dropped after cycle 11.
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata:
  name: si-source-secrets-guard
spec:
  failurePolicy: Fail
  matchConstraints:
    resourceRules:
      - {apiGroups: [""], apiVersions: [v1], resources: [secrets], operations: [CREATE, UPDATE, DELETE]}
  matchConditions:
    - name: registry-service-accounts
      expression: >-
        request.userInfo.username in [
          'system:serviceaccount:streaminsight-ingest:source-registry-follower',
          'system:serviceaccount:streaminsight-staging:source-registry']
        || request.userInfo.username.startsWith('system:serviceaccount:si-c11-scratch:')
  variables:
    # For DELETE `object` is null and `oldObject` is set; for CREATE `oldObject` is null. The garbage collector's deletes do not match
    # the service accounts above, so a Secret still goes away with its LiveSource.
    - name: oldOk
      expression: >-
        request.operation == 'CREATE' || (oldObject != null && has(oldObject.metadata.labels)
          && 'streaminsight.io/component' in oldObject.metadata.labels
          && oldObject.metadata.labels['streaminsight.io/component'] == 'source-passphrase')
    - name: newOk
      expression: >-
        request.operation == 'DELETE' || (object != null && has(object.metadata.labels)
          && 'streaminsight.io/component' in object.metadata.labels
          && object.metadata.labels['streaminsight.io/component'] == 'source-passphrase')
  validations:
    - expression: "variables.oldOk && variables.newOk"
      message: "the source registry may only write Secrets labelled streaminsight.io/component=source-passphrase"
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicyBinding
metadata:
  name: si-source-secrets-guard
spec:
  policyName: si-source-secrets-guard
  validationActions: [Deny]
```

## 3. `deploy/platform/install.sh`: apply the CRD and the policy

Insert after the `echo ">> namespaces"` block (the namespaces `streaminsight-ingest` and `streaminsight-staging` must exist; the policy names their service accounts):

```bash
echo ">> LiveSource CRD and source-secrets admission policy (cycle 11)"
if [[ -z "$DRY" ]]; then
  $K apply --server-side -f crds/livesources.streaminsight.io.yaml
  $K wait --for condition=established crd/livesources.streaminsight.io --timeout=60s
  $K apply --server-side -f policies/si-source-secrets-guard.yaml
else
  echo "(dry-run) kubectl apply --server-side crds/livesources.streaminsight.io.yaml policies/si-source-secrets-guard.yaml"
fi
```

(`--server-side` cannot be combined with `--dry-run=client`, hence the branch.) The platform tester runs T0 of `docs/cycle11-source-registry.md` section 8 right after this step.

## 4. `deploy/README.md`: new section `### 5.8 Cycle 11: source-registry, probe-gateway and the LiveSource CRD`

Place after 5.7. Text:

````markdown
### 5.8 Cycle 11: source-registry, probe-gateway and the `LiveSource` CRD

Two independently deployable services and one platform change. **source-registry** owns the input configuration (`POST /api/streams`, `/enabled`, `DELETE /api/streams/{id}`, `GET /api/inputs/export`,
`POST /api/inputs/import|apply`, additive `/v1/sources`): `source-registry-api` (`streaminsight-staging`, 2..4 pods, HPA, PDB) and `source-registry-follower` (`streaminsight-ingest`, 1 pod, `Recreate`,
PVC `legacy-core-data` mounted `readOnly`, uid 0 with all capabilities dropped). **probe-gateway** (`streaminsight-staging`, 2..6 pods) routes the per-source commands (`GET|HEAD /api/streams/{id}/thumbnail|pidstats|bitrates|srt|series`,
`POST /api/capture`, `/api/capture/stop`, `POST|DELETE /api/capture/trigger`) to legacy-core, or per source to a probe pod over NATS. **In this cycle legacy-core stays authoritative**: the registry runs in *mirror
mode* (every mutation is forwarded verbatim to legacy-core, whose answer is returned; the follower mirrors legacy's `config.json` into `LiveSource` CRs and passphrase Secrets), and every source has engine `legacy`, so the
gateway proxies to legacy-core. Platform: the CRD `livesources.streaminsight.io` and the ValidatingAdmissionPolicy `si-source-secrets-guard` (main session, `deploy/platform/install.sh`). Design: `docs/cycle11-source-registry.md`;
implementation notes: `docs/cycle11-implementation-notes.md`.

```bash
aws ecr create-repository --repository-name streaminsight/source-registry --image-tag-mutability IMMUTABLE --region us-east-1
aws ecr create-repository --repository-name streaminsight/probe-gateway --image-tag-mutability IMMUTABLE --region us-east-1
# 1. platform (main session, serial): CRD + admission policy, then test T0 (RBAC matrix, policy denials, number types)
deploy/platform/install.sh
kubectl get crd livesources.streaminsight.io
# 2. images
services/source-registry/prepare-context.sh               # baseline 1eab3b9 streamscope + source_registry -> build-context/source-registry
deploy/kaniko/build.sh source-registry build-context/source-registry 1.0.0-<sha7>
services/probe-gateway/prepare-context.sh
deploy/kaniko/build.sh probe-gateway build-context/probe-gateway 1.0.0-<sha7>
# 3. source-registry first (route OFF): this creates the follower and the Roles in streaminsight-ingest; the follower's first pass seeds the CRs (13 in staging)
helm upgrade --install source-registry deploy/source-registry -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/source-registry --set image.tag=1.0.0-<sha7> --wait
kubectl -n streaminsight-ingest get livesources
# 4. probe-gateway (route OFF)
helm upgrade --install probe-gateway deploy/probe-gateway -n streaminsight-staging --set route.enabled=false \
  --set image.repository=<acct>.dkr.ecr.us-east-1.amazonaws.com/streaminsight/probe-gateway --set image.tag=1.0.0-<sha7> --wait
# 5. gates G2-G11 against the Services, then switch traffic (both charts) and run G12-G14:
helm upgrade source-registry deploy/source-registry -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
helm upgrade probe-gateway deploy/probe-gateway -n streaminsight-staging --reset-then-reuse-values --set route.enabled=true
```

- **`route.enabled` defaults to false** in both charts. Rollback of traffic: `--reset-then-reuse-values --set route.enabled=false` (legacy-core never stopped being authoritative and the follower keeps the CRs equal; nothing to repair).
  Routes: source-registry `PathPrefix /api/streams` + `POST`/`DELETE`, `Exact /api/inputs/export|import|apply`, `PathPrefix /v1/sources`; probe-gateway `PathPrefix /api/streams` + `GET`/`HEAD`, `Exact /api/capture` + `POST`,
  `Exact /api/capture/stop|trigger`, `PathPrefix /v1/probe`. Where the gateway implementation has no method matching set `route.methodSplit=false` on both charts and `config.registryUrl` on probe-gateway.
- **The CRs live in `streaminsight-ingest`** (plan 5.2 said `streaminsight`, which does not exist; owner references cannot cross namespaces). Passphrases are Secrets of the same name as the CR, label `streaminsight.io/component=source-passphrase`.
  No service can read a Secret; the admission policy limits the registry's writes to that label. Secrets are **not encrypted at rest** in k3s today (design open question 1).
- **Mirror mode and the follower**: the follower reads `/legacy/config/config.json` read-only every 0.5 s and server-side-applies the difference. It refuses mass deletions (more than max(2, half of the CRs), or an empty file): release with
  `kubectl -n streaminsight-ingest annotate lease source-registry-follower streaminsight.io/allow-delete-count=<exact count>`. `GET /v1/sources/-/mirror` shows heartbeat age, errors and blocked deletes. Scaling the follower to 0 freezes the CRs and
  makes `GET /api/inputs/export` fall back to legacy-core after `config.followerStaleSeconds` (30).
- **Primary mode** (`config.mode=primary`, `rbac.write=true`) is for scratch namespaces only until cycle 13 (gate G5: `-n si-c11-scratch --set config.namespace=si-c11-scratch --set follower.enabled=false`).
- **History delete**: `DELETE /v1/sources/{id}/history` fans out to legacy-core, then to `config.historyOwners` (alarm-service once cycle 7 is live). The UI's route (`DELETE /api/database`, ts-analysis) is not changed in this cycle.
- **Probe commands**: `si.v1.probe.cmd.<source_id>.<verb>` (core NATS request-reply, `services/probe-gateway/api/probe-cmd.schema.json`). No probe subscribes before cycle 12; with every source on engine `legacy` the gateway never publishes one.
  Set the engine of one test source with `kubectl -n streaminsight-ingest annotate livesource <name> streaminsight.io/engine=probe` (the follower leaves such CRs alone).
- NATS, legacy-core and the Kubernetes API are never readiness conditions of the gateway; the registry's readiness is the informer being synced.
````

## 5. `docs/migration-plan.md`: corrections and additions found by the design and the implementation

- Cycle 11 and section 5.2: CRs live in `streaminsight-ingest` (not `streaminsight`); `metadata.name` is `ls-<slug>-<h10>` with the exact id in `spec.sourceId`; `spec.interface` is kept verbatim (no `interfaceRole`); the engine is an annotation `streaminsight.io/engine: legacy|probe`
  (absent = legacy), not a `spec` field.
- Cycle 11 transition: legacy-core stays authoritative (mirror mode, follower projection) instead of "the registry also pushes each change to legacy-core": only legacy can answer with live worker state and refuse updates of recording or armed inputs.
- Section 4.2: probe-gateway is its own service (different load and failure domain), watching `LiveSource`s read-only.
- Cycle 9 rule: `/api/streams/{id}/bitrates|srt|series` are reached through probe-gateway's GET prefix; cycle 9 sets probe-gateway `config.historyUrl` to metrics-service instead of adding an HTTPRoute; no other service may add a `GET` match under `/api/streams`.
- Cycle 11 dependency line (finding F8): "needs cycle 0; no dependency on cycles 5-10 at runtime (the follower reads `config.json`, not SQLite, so the cycle 7 bridge is not needed)".
- F1: production has 6 SRT caller + 6 UDP multicast + 1 RIST caller = 13 inputs (plan 2.6 said 14). F2: stored inputs may be partial (12 of 13 have 11-12 of the 16 keys) and hold `int` values in float fields. F3: no production or staging input has a passphrase.
- Section 12 / risks: Secrets in the k3s datastore are not encrypted (`secrets-encryption` is off); decision pending (design open question 1).
- Implementation findings to add under cycle 11: see `docs/cycle11-implementation-notes.md` section 6 (a non-ASCII input id can be created but never deleted or toggled through legacy-core; the monolith's `link_settings` rejects a passphrase that is not an exact `str`).
