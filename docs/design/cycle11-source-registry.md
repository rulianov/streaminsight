# Cycle 11: source-registry, probe-gateway and the `LiveSource` CRD, implementation design

Status: design ready for the coder. Baseline: `1eab3b9` (the unmodified `streamscope` package). Parent plan: `docs/migration-plan.md`, cycle 11, sections 4.2-4.4, 5.2-5.6, 9.0 and 10.5. Patterns reused, with only the differences described here:
- `docs/design/cycle5-media-catalog.md`: duck-typed manager running unbound legacy code, Exact/method route matches, delegation to legacy-core, 503 texts.
- `docs/design/cycle6-ts-analysis.md`: `ApiHandler` subclass, error handling, `X-Served-By`, test harness.
- `docs/design/cycle7-bridge-alarms.md`: a separate pod that mounts the `legacy-core-data` PVC read-only on the legacy node (here for `config.json`, not SQLite).

This cycle delivers **two independently deployable services and one platform change**:
- **`source-registry`**: input CRUD, validation, import/export, history-delete fan-out. Two Deployments from one image: `source-registry-api` (stateless, `streaminsight-staging`) and `source-registry-follower` (singleton mirror of legacy-core's input list into CRs, `streaminsight-ingest`).
- **`probe-gateway`**: HTTP to per-source command routing. NATS request-reply for sources run by probe pods, reverse proxy to legacy-core for sources still run by legacy-core (all of them in this cycle).
- **Platform (serial, main session)**: the `LiveSource` CRD and a ValidatingAdmissionPolicy that limits which Secrets the registry may write.

Inputs checked for this design (2026-11-03, all read-only):
- `src/streamscope/app.py` 28-33, 56-120, 120-330 (GET), 330-470 (POST), 470-500 (DELETE), 736-800; `monitor.py` 37-54, 60-100, 133-225 (`public_config`, `srt_input_url`, `rist_command`, `link_settings`), 1688-2050 (`MonitorManager` config methods), 2050-2215 (capture, trigger, history, probe calls), 2371-2382 (`_write_config`); `receiver.py` 72-77, 215-270 (`state`, `_call`); `spreadsheets.py` (all); `store.py` 425-444; `static/app.js` 406-450, 571-581, 826-870, 5040-5070, 5170-5360.
- Tests: `tests/test_inputs.py` 580-800, `tests/test_links.py` 40-145.
- Cluster: HTTPRoutes (all namespaces), CRDs, namespaces, pods, `deploy/legacy-core` chart, `deploy/platform/nats/streams.yaml`, `deploy/platform/cnpg/cluster.yaml`, k3s server config on the node (`/etc/rancher/k3s/config.yaml`: no `secrets-encryption`).
- Staging legacy-core `config.json` and production `/etc/streamscope/config.json`: **structure only** (key counts, value types, schemes, whether a passphrase is set). No value was printed or copied. Staging gateway `GET /api/status` (13 inputs, all `running`).
- `chat.json` was not used; the code and the running apps are the evidence.

## 0. Decisions at a glance

| Topic | Decision | Why (evidence) |
|---|---|---|
| **Who is authoritative during the transition** | **legacy-core stays authoritative for input configuration until cycle 13 moves a source to a probe pod.** The registry runs in **mirror mode**: every mutating request (`POST /api/streams`, `/enabled`, `DELETE /api/streams/{id}`, `/api/inputs/import`, `/api/inputs/apply`) is **forwarded verbatim to legacy-core**, and legacy's answer is returned. The **follower** then mirrors legacy's resulting `config.json` into `LiveSource` CRs and passphrase Secrets. | Legacy's responses carry live worker state (`save_stream` returns `ProcessWorker.state()`, `monitor.py:1878`; the initial snapshot is `receiver.py:219-225`), and its import refuses updates of inputs that are recording or armed (`monitor.py:1924-1931`). Only legacy knows those, so only legacy can answer with parity. A naive dual write (CR first, then legacy, or the reverse) has a window where one side succeeds and the other fails, and needs compensation. Ordering every write through legacy's single file (its own lock and atomic rename, `monitor.py:2371`) makes legacy the log and the CRs a projection of it: there is no conflict to resolve (section 4). |
| Follower | Separate Deployment `source-registry-follower` (same image), 1 replica, `Recreate`, in `streaminsight-ingest`, mounting PVC **`legacy-core-data` read-only** (the RWO local-path PV pins it to the legacy node, as the cycle 7 bridge). It stats `config/config.json` every 0.5 s and, on change, server-side-applies the CRs and Secrets. It runs as **uid 0 with all capabilities dropped**, because the file is `root:root 0600` (checked) and the owner bit is enough. | Reading the file is the only way to get passphrases from legacy: `public_config` strips them from every API answer (`monitor.py:133`). The follower also mirrors writes made **directly** to legacy (tester, route rollback), so a route rollback cannot leave the CRs stale. |
| Cycle 7 bridge | **Not needed.** The follower reads `config.json`, not SQLite, and needs no NATS. The registry does not consume any bridged event. | Section 11, "Dependencies". |
| CR is the future source of truth | Plan 5.2 stays: from cycle 13 on, per source, the CR is authoritative (**primary mode**). The primary write path is built and unit-tested in this cycle and run in the cluster only in a scratch namespace (gate G5). | The round-trip gate needs a registry that owns its data without legacy. |
| CR namespace | **`streaminsight-ingest`** (plan 5.2 said `streaminsight`, which does not exist) | The operator (cycle 13) sets an owner reference from each probe Pod to its CR, and cross-namespace owner references are disallowed ([K8s owners and dependents](https://kubernetes.io/docs/concepts/overview/working-with-objects/owners-dependents/)). Probe pods run in `streaminsight-ingest` (plan 10.5) and mount the passphrase Secret, which must be in the Pod's namespace. |
| CR name vs source id | `metadata.name` = `ls-<slug>-<h10>`: slug = lower-cased id, characters outside `[a-z0-9-]` replaced by `-`, runs collapsed, trimmed, at most 40 characters; `h10` = first 10 hex digits of SHA-256 of the exact id (UTF-8). The exact id lives in **`spec.sourceId`** (immutable). | Production ids include upper case (`SPORTS2`, `NEWS1-SRT-DIRECT-MAIN`); legacy also allows `_` and any Unicode letter or digit (`str.isalnum`, `monitor.py:1805`; `"café"` is valid). Object names must be lower-case DNS subdomains ([K8s object names](https://kubernetes.io/docs/concepts/overview/working-with-objects/names/)). The hash keeps `SPORTS2`/`sports2` and `a_b`/`a-b` distinct; the deterministic name makes the API server enforce id uniqueness. Length ≤ 54 leaves room for pod-name suffixes. |
| CRD validation | The schema checks **types and structure only**, never legacy's business ranges. Ranges stay in the registry (legacy code). | Legacy validates a range **only if the key is in the request** (`monitor.py:1835-1857`), so stored configs can legally hold values outside the ranges (production holds partial entries: 12 of 13 have 11-12 of 16 keys). A range in the CRD would make the follower fail to mirror valid legacy data. |
| Passphrases | One Secret per source that has one, **named like the CR**, label `streaminsight.io/component=source-passphrase`, key `passphrase`, owner reference to the CR (garbage-collected with it). **No service has `get`/`list`/`watch` on Secrets.** The follower (and the primary-mode API) may only `create`/`patch`/`delete`, and a ValidatingAdmissionPolicy limits even that to Secrets with the label. Only the kubelet reads them (probe pods mount them in cycle 12). | RBAC cannot restrict `create` by name, and restricting `list`/`watch` by name needs a field selector ([K8s RBAC, "Referring to resources"](https://kubernetes.io/docs/reference/access-authn-authz/rbac/)), so a plain Role would allow writing any Secret in `streaminsight-ingest` (including `legacy-core-config` and DB credentials). ValidatingAdmissionPolicy is stable since v1.30 ([K8s VAP](https://kubernetes.io/docs/reference/access-authn-authz/validating-admission-policy/)); k3s is v1.36.5. |
| Probe-gateway boundary | **A separate service**, not part of source-registry (deviation from plan 4.2, which lists it inside the registry). It watches `LiveSource`s itself (read-only) to know each source's engine. | Different load and scaling: the UI polls thumbnails every second per visible card (`app.js:406`, plan 2.2), config writes are rare. Different failure domain: a registry outage must not stop captures, and vice versa. No runtime call between the two. |
| Engine per source | Annotation **`streaminsight.io/engine: legacy | probe`** on the CR (absent = `legacy`). The follower writes `legacy` in this cycle. Cycle 12 flips single sources to `probe` for gateway tests; cycle 13 owns the cutover. | It is a transition switch, so it is not in `spec` (`v1alpha1` stays clean; removed at cycle 16). |
| Routes | Split `/api/streams` **by method**: source-registry `PathPrefix /api/streams` + `POST`, + `DELETE`; probe-gateway `PathPrefix /api/streams` + `GET`, + `HEAD`. Exact matches for `/api/inputs/{export,import,apply}`, `POST /api/capture`, `/api/capture/stop`, `/api/capture/trigger`. Section 7. | Per-source paths have the id in the middle (`/api/streams/{id}/thumbnail`), which Exact/PathPrefix cannot split. RegularExpression path matches are implementation-specific (portability). Method matching already works on this Traefik (cycle 5 verified `Exact /api/capture` + `DELETE`). |
| `/bitrates`, `/srt`, `/series` | Served by probe-gateway's GET prefix and **forwarded to a configurable history upstream** (`history.url`, default legacy-core; metrics-service after cycle 9). | They share the GET prefix. Cycle 9 must plug into `history.url` instead of adding a route (snippet for the plan). |
| Events | **No NATS events published in this cycle.** `si.v1.source.changed` stays reserved. Consumers watch `LiveSource`s (read RBAC) instead. | No consumer exists yet (cycle 5 rule). Kubernetes watch already is the change feed. |
| NATS | No new stream or KV. Probe commands use core request-reply on `si.v1.probe.cmd.<source_id>.<verb>` (never in a stream; `streams.yaml` already states the rule). | Section 6. |
| Database | **None.** No CNPG role. | The CR is the store (plan 5.2). |
| Namespaces, AppArmor | `source-registry-api` and `probe-gateway` in `streaminsight-staging` (baseline), default AppArmor. `source-registry-follower` in `streaminsight-ingest` (needs the namespace-scoped PVC), default AppArmor. | Plan 10.5: none of them starts child processes. |

## 1. Scope: legacy behaviour that moves

### 1.1 Endpoints owned by source-registry

General behaviour (as cycles 5-7): the handler subclasses the baseline `ApiHandler`; compact JSON with `Cache-Control: no-store`; POST catches `KeyError/TypeError/ValueError/OSError/JSONDecodeError` -> 400 `{"error": str(exc)}`; DELETE the same without `JSONDecodeError` (it is a `ValueError`); a JSON body over 1 MiB -> `request body too large`. Every response adds `X-Served-By: source-registry` and `X-SI-Pod`. Mirror mode adds `X-SI-Mirror: synced|pending` (section 4.3).

| Method + path | Legacy code | Response | Errors / quirks to keep (verbatim) |
|---|---|---|---|
| `POST /api/streams` (JSON) | `save_stream` -> `validate_stream` -> `link_settings` | 201, `ProcessWorker.state()` for an enabled input, else `{**public_config, "status": "disabled"}` | every `ValueError` text of `validate_stream`/`link_settings` (35 distinct texts, `monitor.py:175-217, 1789-1858`); `unknown input setting(s): a, b`; passphrase extracted from `?passphrase=`/`?secret=` and the RIST `@` listener form |
| `POST /api/streams/{id}/enabled` | `set_enabled` | 200, as above | regex `[A-Za-z0-9_-]+` (ASCII only: a Unicode id cannot be toggled; legacy bug, inherited); `unknown input`; `enabled` is `bool(...)` of anything |
| `DELETE /api/streams/{id}` | `delete_stream` | 200 `{"deleted": true|false}` (unknown id -> `false`, not an error) | the id is `self.path.rsplit("/",1)[-1]` of the **raw path, query string included, not URL-decoded** (`DELETE /api/streams/a?x=1` deletes id `a?x=1`, i.e. nothing; `/api/streams/x/y` deletes `y`) |
| `GET|HEAD /api/inputs/export?format=xls|xlsx` | `spreadsheets.write_inputs` over the list in legacy order | file, `Content-Disposition: attachment; filename="streaminsight-inputs.<fmt>"`, `application/vnd.ms-excel` or the OOXML type (the content type is chosen before the format check: `format=csv` -> 400 `export format must be xls or xlsx`) | passphrase column never written (`spreadsheets.COLUMNS`) |
| `POST /api/inputs/import` (raw workbook) | `read_inputs` + `import_streams(rows)` | 200 `{revision, changes[{row, action, config: public_config}], errors[], applied: false, rows}` | `choose an Excel file no larger than 2 MiB` (closes the connection), header/formula/row errors of `read_inputs` |
| `POST /api/inputs/apply` (JSON) | `import_streams(rows, True, revision)` | 200 when applied, **400 with the full result** when rows have errors | `provide a nonempty list of input rows` (1..1000 dicts), `confirm the input import`, `input settings changed; preview the spreadsheet again`, `stop the recording or disarm the trigger before updating this input` (row error) |
| other methods/paths inside the claimed matches (`POST /api/streams/`, `POST /api/streams/a/b`, `GET /api/inputs/import`, ...) | legacy 404 JSON or static 404 | **forwarded verbatim to legacy-core** in mirror mode; answered locally (`{"error":"not found"}` 404 / static 404 text) in primary mode | |

Revision (`monitor.py:1890-1896`): `sha256(json.dumps(streams, sort_keys=True))` over the **stored dicts including passphrases**. In mirror mode the revision the client sees is legacy's (preview and apply are both forwarded), so it stays consistent. The registry never computes a hash over passphrases itself (section 3.4).

### 1.2 Endpoints owned by probe-gateway

| Method + path | Legacy code | Notes |
|---|---|---|
| `GET|HEAD /api/streams/{id}/thumbnail` | `thumbnail` -> `request_thumbnail`, `thumbnail()` | image/jpeg with `X-Thumbnail-Age/-Program/-PID`; 200 JSON `{"eligible": false, "reason": "Input is disabled"}` for a disabled or unknown id; 202 JSON while generating |
| `GET|HEAD /api/streams/{id}/pidstats?seconds=` | `pid_stats` (RPC) | `input is not running` |
| `GET|HEAD /api/streams/{id}/bitrates`, `/srt`, `/series` | `bitrate_history`, `srt_report`, `metric_series` | **forwarded to `history.url`** unchanged (legacy-core now) |
| any other `GET|HEAD /api/streams*` | static 404 | forwarded to legacy-core (`fallback.url`) |
| `POST /api/capture {stream_id, mode, duration_s, include_buffer, analyze, meta}` | `start_recording` (202) / `capture_buffer` + `analyze_async` (201) | `stream is not running`; `'stream_id'` (KeyError text) |
| `POST /api/capture/stop {stream_id}` | `stop_recording` | |
| `POST|DELETE /api/capture/trigger {stream_id, ...}` | `arm_trigger` (201) / `disarm_trigger` (`{"trigger": ...}`) | |
| other methods on these three Exact paths | | forwarded to legacy-core |

`DELETE /api/capture` (media-catalog), `/api/capture/download` and `/api/capture/meta` (media-catalog) are **not** touched.

### 1.3 History delete (fan-out)

`DELETE /api/database {"scope":"stream","stream_id","reset_counters"}` (`app.py:449-466`, `monitor.py:2195-2212`) does four things: check the id is configured (`unknown input`), delete the input's rows from `metrics, pid_metrics, alarms, scte35, srt_metrics` (`store.py:425-444`), clear the worker's in-memory history, and restart the input when `reset_counters` is set. The **route stays with ts-analysis** (cycle 6 facade, which forwards `scope=stream` to legacy-core) until health-service (cycle 15). This cycle adds the fan-out endpoint those facades will call: `DELETE /v1/sources/{id}/history` (section 3.3).

**Not migrated in this cycle:** `/api/status` (legacy-core until cycle 15: it is mostly live state), auto-analysis after captures (legacy-core until cycle 12), live probe commands over NATS for real sources (cycle 12).

## 2. Service structure

```
services/source-registry/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh, pyproject.toml (kubernetes client, pinned)
  constraints.txt              copy of services/alarm-service/constraints.txt (legacy-core freeze)
  api/openapi.yaml             /v1 contract (section 3)
  src/source_registry/
    __main__.py                python -m source_registry api | follower | adopt-check
    config.py  crmap.py (StreamConfig <-> LiveSource)  informer.py  k8s.py (SSA writes, Lease)
    manager.py (duck-typed MonitorManager)  api.py  mirror.py (forward + wait)  follower.py
    fanout.py  shadow.py  log.py (never logs values of input fields)
  tests/                       ported legacy tests + service tests (section 8.1)
services/probe-gateway/
  VERSION 1.0.0, CHANGELOG.md, Dockerfile, prepare-context.sh, pyproject.toml (nats-py>=2.9,<3, kubernetes)
  api/openapi.yaml, api/probe-cmd.schema.json   HTTP /v1/probe and the NATS command contract (section 6)
  src/probe_gateway/
    __main__.py api.py informer.py (copy of the registry's; no shared lib exists yet) natscmd.py proxy.py cache.py log.py
  tests/
deploy/source-registry/        Helm chart: api Deployment (staging), follower Deployment + Roles (ingest), HTTPRoute
deploy/source-registry/platform/livesources-crd.yaml, source-secrets-guard.yaml   DRAFTS of the platform objects (the main
                               session copies them to deploy/platform/, section 10; the chart never installs them)
deploy/probe-gateway/          Helm chart: Deployment, HPA, PDB, Role (ingest, read), HTTPRoute
tests/cycle11/                 tester scripts (section 8)
```

**Images**: same recipe as alarm-service 1.0.0: `FROM si-media-base@sha256:653a128d...`, `pip install -c constraints.txt ./baseline` (`git archive 1eab3b9`), uid 10001, read-only rootfs, tag `1.0.0-<sha7>`. The registry imports `streamscope.monitor` and `streamscope.spreadsheets` unbound; the probe-gateway imports `streamscope.app` only for `ApiHandler` helpers. ECR repositories `streaminsight/source-registry` and `streaminsight/probe-gateway` (immutable tags).

### 2.1 Duck-typed manager (load-bearing for parity)

```python
from streamscope.monitor import MonitorManager, StreamConfig, public_config   # unmodified
from streamscope import spreadsheets

PLACEHOLDER = "*" * 10            # stands for a SAVED passphrase during validation (section 3.4); never written anywhere

class RegistryManager:            # what the unbound MonitorManager methods touch
    validate_stream = MonitorManager.validate_stream
    save_stream     = MonitorManager.save_stream
    import_streams  = MonitorManager.import_streams
    set_enabled     = MonitorManager.set_enabled
    delete_stream   = MonitorManager.delete_stream
    def __init__(self, cache, writer):
        self.settings = {"streams": cache.legacy_dicts(placeholder=PLACEHOLDER)}   # legacy order, full asdict()
        self.workers = {}          # primary mode: stubs; busy flags come from probe state (cycle 12)
        self.lock = threading.Lock()
        self._writer = writer
    def _write_config(self): self._writer.apply(self.settings["streams"])          # diff -> CRs/Secrets (primary only)
    def _start_worker(self, config): self.workers[config.id] = StubWorker(config)   # state() = receiver.py:219 snapshot
```

`StubWorker.state()` returns legacy's initial snapshot (`{**public_config, "status": "starting", "recording": None, "trigger": None, "metrics": {}}` plus `receiver_pid: None`, `receiver_restarts: 0`, `telemetry_error: ""`, `snapshot_age_s: 0.0`), which is what legacy answers immediately after a save. In mirror mode the manager is used **only for the shadow comparison** (section 4.4); in primary mode it produces the answer.

### 2.2 Configuration (env)

| Var | Default | Notes |
|---|---|---|
| `REG_MODE` | `mirror` | `mirror` (this cycle in staging) or `primary` (scratch gate G5; cycle 13+ per source) |
| `REG_NAMESPACE` | `streaminsight-ingest` | where `LiveSource`s and passphrase Secrets live |
| `REG_LEGACY_URL` | `http://legacy-core.streaminsight-ingest.svc.cluster.local` | forward target; connect 2 s, read 60 s (`/api/streams`), 300 s (`/api/inputs/apply`: legacy joins each restarted worker up to 15 s) |
| `REG_MIRROR_WAIT_S` | `3` | read-your-writes wait after a forwarded write (4.3) |
| `REG_FOLLOWER_STALE_S` | `30` | follower heartbeat age above which exports are forwarded to legacy (4.3) |
| `REG_HISTORY_OWNERS` | `[]` | JSON list `[{"name","url"}]` of native-history owners for the fan-out (3.3); staging: `[{"name":"alarm-service","url":"http://alarm-service-api.streaminsight-staging.svc"}]` once cycle 7 is live |
| `REG_PROBE_GATEWAY_URL` | `http://probe-gateway.streaminsight-staging.svc` | `clear_history` for `engine=probe` sources |
| `FOL_CONFIG_PATH` | `/legacy/config/config.json` | follower only; PVC mounted read-only at `/legacy` |
| `FOL_POLL_S` / `FOL_RESYNC_S` | `0.5` / `300` | stat interval; full idempotent re-apply interval |
| `FOL_WRITE_CONCURRENCY` | `8` | parallel API writes (1,000-row import: about 2,000 objects) |
| `FOL_MASS_DELETE_RATIO` | `0.5` | section 4.2 guard |

`/healthz`: process alive. `/readyz`: informer synced (initial list done and the watch is running) and, in primary mode, the API server reachable. legacy-core is **not** a readiness condition (a legacy outage answers 503 per request, as in cycle 5).

## 3. API contracts

### 3.1 `LiveSource` CRD (`streaminsight.io/v1alpha1`)

Mapping from `StreamConfig` (`monitor.py:37-54`) is one-to-one and lossless (every legacy field has exactly one place; defaults applied with `asdict(StreamConfig(**item))`):

| Legacy field | CR field | Schema type |
|---|---|---|
| `id` | `spec.sourceId` (+ derived `metadata.name`) | string, 1..253, immutable |
| `name` | `spec.displayName` | string, ≤ 4096 |
| `url` | `spec.url` | string, ≤ 4096 (legacy has already moved passphrase/mode out of it) |
| `interface` | `spec.interface` | string, ≤ 256, kept **verbatim** (NIC name; the plan's `interfaceRole` is dropped: production uses `ens224`, staging `bond0`, and cycle 13 matches it against node label `streaminsight.io/if-media`) |
| `enabled` | `spec.enabled` | boolean |
| `expected_bitrate_bps` | `spec.expectedBitrateBps` | integer (int64) |
| `bitrate_tolerance_percent` | `spec.limits.bitrateTolerancePercent` | number |
| `capture_seconds` | `spec.captureSeconds` | integer |
| `df_limit_ms`, `pcr_jitter_limit_ms`, `pcr_accuracy_alarm` | `spec.limits.dfMs`, `.pcrJitterMs`, `.pcrAccuracyAlarm` | number, number, boolean |
| `srt_latency_ms`, `link_mode`, `encryption_bits`, `rist_buffer_ms` | `spec.link.latencyMs`, `.mode`, `.encryptionBits`, `.ristBufferMs` | integer, enum `caller|listener`, integer, integer |
| `passphrase` | Secret `<metadata.name>`, key `passphrase`; `spec.link.passphraseSecretRef.name` set iff non-empty (gives `passphrase_set`) | |
| list order | `spec.position` | integer ≥ 0 (sparse, increasing in legacy order) |

```yaml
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

Notes:
- CEL validation rules with `oldSelf` (transition rules) are GA since v1.29 ([K8s CRD validation rules](https://kubernetes.io/docs/tasks/extend-kubernetes/custom-resources/custom-resource-definitions/#validation-rules); [Google OSS blog](https://opensource.googleblog.com/2023/11/kubernetes-crd-validation-using-cel.html)). Every `string` carries `maxLength`, which keeps the CEL cost estimate bounded.
- **Additive evolution only** (plan 4.4): cycle 12 adds optional `spec.ringBuffer` (default `memory`) and `spec.bindGroupAddress`; cycle 13 adds optional `spec.packing`. N-1 readers ignore unknown fields. Required fields are never added to `v1alpha1`.
- Metadata on every CR: labels `streaminsight.io/source-key=<h10>`, `app.kubernetes.io/managed-by=source-registry`; annotation `streaminsight.io/engine` (section 0).
- **Number types**: Python keeps `15` and `15.0` apart, legacy stores both (production: 12 inputs hold `int` in the three float fields, 1 holds `float`). A whole-valued float sent to the API server most likely comes back as an integer (`15.0` -> `15`) [unverified: JSON number handling of unstructured objects; the tester records it in G2]. The registry therefore never relies on the number type: comparisons are numeric (`15 == 15.0` in Python), primary-mode output renders float fields as `float`. Legacy exports and imports compare equal either way, because `read_inputs` converts the columns by name (`spreadsheets._value`).

Name derivation (`crmap.cr_name`):

```python
def cr_name(source_id: str) -> str:
    slug = re.sub(r"-+", "-", re.sub(r"[^a-z0-9-]", "-", source_id.lower())).strip("-")[:40].strip("-")
    return f"ls-{slug + '-' if slug else ''}{hashlib.sha256(source_id.encode()).hexdigest()[:10]}"
```

A CR whose name matches but whose `spec.sourceId` differs (a 40-bit collision) is reported as an error, never overwritten.

### 3.2 Passphrase Secret

```yaml
apiVersion: v1
kind: Secret
metadata:
  name: <LiveSource name>
  namespace: streaminsight-ingest
  labels: {streaminsight.io/component: source-passphrase, streaminsight.io/source-key: <h10>,
           app.kubernetes.io/managed-by: source-registry}
  ownerReferences: [{apiVersion: streaminsight.io/v1alpha1, kind: LiveSource, name: <name>, uid: <uid>,
                     controller: false, blockOwnerDeletion: false}]
type: Opaque
data: {passphrase: <base64>}
```

- Written with **server-side apply** (field manager `source-registry-follower` or `source-registry`), never client-side `kubectl apply`, so there is no `last-applied-configuration` annotation ([K8s server-side apply](https://kubernetes.io/docs/reference/using-api/server-side-apply/)). `managedFields` contain field paths, not values.
- Order on create: CR first (needed for the owner `uid`), then the Secret. A probe Pod (cycle 13) whose Secret is missing stays `Pending` with reason `passphrase Secret missing`.
- Cleared passphrase (`"passphrase": ""`): `passphraseSecretRef` removed from the CR, then the Secret deleted.
- `blockOwnerDeletion: false`, so no permission on `livesources/finalizers` is needed.

### 3.3 `/v1` API of source-registry (`api/openapi.yaml`, additive-only rules per plan 4.4)

The path segment `-` is used for collection operations because `-` can never be a source id (`"-".replace("-","")` is empty, so `isalnum()` is false). A colon form (`/v1/sources:export`) is avoided: Gateway API `PathPrefix /v1/sources` matches whole path elements, so it would not cover it.

| Endpoint | Purpose |
|---|---|
| `GET /v1/sources` | `{"sources":[{...public_config(full legacy dict), "passphrase_set", "engine", "resource_version"}]}` in `position` order (informer cache) |
| `GET /v1/sources/{id}` | one item or 404 `{"error":"unknown input"}` (id URL-decoded here, unlike the legacy DELETE quirk) |
| `PUT /v1/sources/{id}` | body as `POST /api/streams` without `id` (taken from the path); mirror mode: forwarded as `POST /api/streams` |
| `PUT /v1/sources/{id}/enabled` `{"enabled": bool}` | strict bool (400 otherwise) |
| `DELETE /v1/sources/{id}` | 200 `{"deleted": bool}` |
| `GET /v1/sources/-/export?format=` / `POST /v1/sources/-/import` / `POST /v1/sources/-/apply` | same as the legacy endpoints |
| `DELETE /v1/sources/{id}/history?reset_counters=true|false` | **fan-out** (below) |
| `GET /v1/sources/-/mirror` | follower state: `{"mode","heartbeat_age_s","last_sync","sources","secrets","errors":[{"id","reason"}],"blocked_deletes"}` (ids and reasons only, never values) |

**History fan-out** (`fanout.py`):
1. Id not in the cache -> 400 `{"error":"unknown input"}` (legacy text).
2. `engine=legacy` (all sources now): `DELETE REG_LEGACY_URL/api/database {"confirmation":"DELETE","scope":"stream","stream_id":id,"reset_counters":b}`. Legacy deletes its five tables, clears the worker history and restarts if asked. A 400 is relayed verbatim; unreachable/5xx -> 502 `{"error":"legacy-core is unavailable; nothing was deleted"}` and **no owner is called**.
3. Each `REG_HISTORY_OWNERS` entry: `POST <url>/v1/admin/purge {"scope":"stream","stream_id":id}` (alarm-service, cycle 7 section 4.3, deletes **native** rows only; legacy rows are already gone from legacy and the bridge's anti-entropy follows). Timeout 10 s each.
4. `engine=probe` (cycle 12+): probe-gateway verb `clear_history`, and for `reset_counters` the restart is a probe-pod restart requested from the operator (cycle 13; 501 until then).
5. Response: legacy's shape `{"deleted": {"metrics","pid_metrics","alarms","scte35","srt_metrics"}, "counters_reset": bool}`, where each count is legacy's count plus the owners' native counts for the same table. Owners purge disjoint rows (native vs legacy), so nothing is counted twice. An owner failure after step 2 -> 502 `{"error":"<name> is unavailable; history was partly deleted, retry","deleted":{...}}`; a retry is idempotent.

Nothing routes to this endpoint from the UI in this cycle (open question 2).

**Errors**: 400 `{"error"}` with legacy texts; 404 unknown id; 409 `{"error":"input settings changed; preview the spreadsheet again"}` for a stale `/v1` apply revision; 503 `{"error":"legacy-core is unavailable; try again"}` (mirror mode, nothing changed); 503 `{"error":"input registry is unavailable; try again"}` (API server unreachable).

### 3.4 Passphrases: how `public_config` never leaks them

| Output | Rule |
|---|---|
| Legacy-shaped JSON (`/api/streams*`, import preview `changes[].config`, `/v1/sources*`) | always through the unmodified `public_config` (drops the key, adds `passphrase_set`) |
| Import preview `rows` | echoed only from a parsed spreadsheet, whose `COLUMNS` exclude `passphrase` (`read_inputs` rejects the header). Apply JSON rows are never echoed |
| Export | `write_inputs` (no passphrase column) |
| CR spec/status, labels, annotations, Kubernetes Events | never contain the value; only `passphraseSecretRef.name` |
| Revision | mirror mode: legacy's (computed in legacy). Primary mode: `sha256` over `[(sourceId, CR resourceVersion)]` in position order; a passphrase change bumps the CR annotation `streaminsight.io/passphrase-generation`, hence its resourceVersion. **No hash of a passphrase is ever produced by the new services** (a short RIST passphrase of 1-8 characters would be easy to brute-force from a hash) |
| Validation in primary mode | the saved passphrase is represented by `PLACEHOLDER` (10 `*`, valid for SRT 10-79 and RIST 1-128 and for `PASSPHRASE_RE`). Only a request that sets a new value carries a real one. Known corner case: switching an input from RIST to SRT while keeping a saved RIST passphrase shorter than 10 characters passes primary-mode validation, which legacy would reject (`SRT passphrase must be 10 to 79 characters`); the probe then fails to connect. Documented deviation D4 |
| Logs | request bodies are never logged; mismatch and drift logs carry field **names** and ids only; exceptions are logged by type and legacy message (legacy messages contain no values); `json.JSONDecodeError` texts contain positions only |
| NATS | no command or event carries a passphrase. Probe pods (cycle 12) read the Secret from a **volume**, not an env var |
| HTTP between services | the forwarded request to legacy-core carries the passphrase as the browser sent it (plain HTTP in the cluster, as browser to gateway today; no authentication by user decision). NetworkPolicy (plan 10.3) is the mitigation |
| At rest | Secrets in the k3s datastore are **not encrypted**: `/etc/rancher/k3s/config.yaml` has no `secrets-encryption`, and it is off by default ([k3s secrets encryption](https://docs.k3s.io/security/secrets-encryption)). Today the same passphrases sit in a 0600 file on disk. Open question 1 |

## 4. Transition: mirror mode, follower and failure handling

### 4.1 Write path (mirror mode)

```
client -> gateway -> source-registry-api
  1. parse as legacy does (same exceptions -> same 400s, no forward). Type pre-check (4.5): reject only what legacy
     would accept but a CR cannot hold.
  2. shadow: run the unbound legacy method on RegistryManager (mirror state), keep the result (4.4)
  3. forward method, raw path + query, body bytes, Content-Type and Content-Length to REG_LEGACY_URL
       - transport error or 5xx  -> 503 "legacy-core is unavailable; try again"   (nothing changed)
       - any other answer        -> relayed verbatim (status, body, Content-Type, Content-Disposition)
  4. on a 2xx (or apply with applied=true): wait until the informer shows the follower's projection of legacy's
     new state for the affected ids (equal public fields and passphrase_set; deleted -> absent), up to
     REG_MIRROR_WAIT_S; header X-SI-Mirror: synced | pending
  5. compare the shadow result with legacy's answer (4.4)
```

The registry API **never writes a CR or Secret in mirror mode** (its Role is read-only, section 9). Every CR change comes from the follower reading legacy's file.

### 4.2 Follower

```
every FOL_POLL_S: st = stat(config.json)
  if (st_ino, st_mtime_ns, st_size) unchanged and the last pass succeeded and < FOL_RESYNC_S since the last full pass: skip
  read; json.loads (a JSONDecodeError is retried once after 100 ms, then the pass is skipped and counted)
  desired = [asdict(StreamConfig(**item)) for item in settings["streams"]]   # TypeError for one item -> that id
                                                                           # is reported in /status and skipped
  per item: map to spec (3.1); type check (4.5) -> unmappable items reported, skipped
  positions: walk legacy order; keep an existing CR's position if it is greater than the last assigned, else last+1
             (appends and deletes cost no extra writes; a reorder renumbers only what is needed)
  diff against the informer cache:
    create/patch CR (SSA, field manager source-registry-follower, force=true; annotation engine=legacy on create)
    passphrase: kept in memory as {id: sha256(passphrase)} of the LAST file read (never logged, never exported);
                Secret SSA when it changed or on the first pass after start; ref removed + Secret deleted when cleared
    delete CRs whose id is gone (Secret goes with it by garbage collection)
      GUARD: if the pass would delete more than max(2, FOL_MASS_DELETE_RATIO x existing CRs), or the file has 0
      streams while CRs exist: delete nothing, set follower_mass_delete_blocked=1, log the count. A human releases it by
      annotating the follower Lease  streaminsight.io/allow-delete-count=<exact count>  (consumed once)
  CRs with engine=probe are never touched (cycle 13 makes them authoritative)
  renew Lease source-registry-follower (heartbeat every 5 s; annotations last-sync-unix, sources, errors)
```

Write cost: a 1,000-row import creates about 2,000 objects at `FOL_WRITE_CONCURRENCY` 8; at about 100 writes/s on the single SQLite-backed k3s server [unverified; measured in G9] that is about 20 s. The API's mirror wait (3 s) then returns `X-SI-Mirror: pending`; legacy's answer is already correct.

### 4.3 Conflicts and failures

| Situation | Outcome |
|---|---|
| Legacy rejects (validation, revision changed, busy input) | its 400 is relayed; no CR changes because legacy's file did not change |
| Two clients write concurrently (two API replicas) | serialised by legacy's lock and its single file; the follower projects the final file. There is no second writer to conflict with |
| legacy-core unreachable or 5xx | 503 `legacy-core is unavailable; try again`; nothing changed anywhere |
| Legacy applied, follower down or slow | the client gets legacy's answer with `X-SI-Mirror: pending`; the follower converges on restart (first pass re-applies everything idempotently) |
| Follower heartbeat older than `REG_FOLLOWER_STALE_S` | `GET /api/inputs/export` is **forwarded to legacy** (parity kept); `/v1/sources` answers from the cache with `X-SI-Mirror: stale`; metric `registry_follower_stale=1` |
| API server unreachable | mutating requests still go to legacy (legacy is authoritative), wait times out (`pending`); reads from the last cache; `/readyz` stays true once synced |
| Direct writes to legacy (tester, route rollback) | mirrored by the follower like any other change |
| A stored value the CRD cannot hold (hand-edited config: `capture_seconds: 30.5`, `NaN`, a non-string `interface`) | that source is skipped and listed in `/v1/sources/-/mirror`; metric `follower_unmappable_sources`. Not present in staging or production today (checked) |
| Mass deletion in one pass (truncated or reseeded file) | blocked (4.2 guard) |
| Watch broken / `410 Gone` | informer relists, then watches from the new resourceVersion with bookmarks ([K8s API concepts, efficient detection of changes](https://kubernetes.io/docs/reference/using-api/api-concepts/#efficient-detection-of-changes)) |

### 4.4 Shadow comparison

For every forwarded request the API compares its own result (2.1) with legacy's: status code, error text, and for successes the public config (numeric comparison; live fields such as `metrics`, `receiver_pid`, `snapshot_at`, `status` of a running worker are ignored). Import preview: `changes` (row, action, config) and `errors`; the revision is not compared (passphrase hash, 3.4). A mismatch increments `registry_shadow_mismatch_total{endpoint}` and logs the endpoint, id and differing **field names**. Gate G3 requires 0 at the end of the parity suite. This is what proves primary mode before cycle 13 relies on it.

### 4.5 Type pre-check (documented deviations)

Applied only when the shadow validation **passes** (legacy would accept) but the resulting config cannot be stored in the CRD:

| # | Input legacy accepts | Registry answer (400) |
|---|---|---|
| D1 | `id` longer than 253 characters | `stream id is longer than 253 characters` |
| D2 | non-integral number in an integer field (`capture_seconds: 30.5`, `expected_bitrate_bps: 1.5e6`... a whole-valued float such as `2000000.0` is accepted and stored as an integer) | `<key> must be a whole number` |
| D3 | non-finite number (`expected_bitrate_bps: NaN`, which passes `validate_stream`'s `< 100_000` test) | `<key> must be a finite number` |
| D3b | a non-string `interface` (`5`), not validated by legacy | `interface must be text` |
| D4 | RIST -> SRT switch keeping a short saved passphrase (primary mode only, 3.4) | accepted (legacy rejects) |

All are edge cases the UI cannot produce (`app.js:5181-5195` sends strings, integers via `Math.round`, and finite numbers). The parity suite includes them and expects these texts.

### 4.6 Seeding, rollback of traffic, end of mirror mode

- **Seed**: deploying the follower is the seed. Its first pass creates 13 CRs (0 Secrets in staging: no staging or production input has a passphrase set; the RIST input has an empty one).
- **Route rollback** (`route.enabled=false`): the UI writes legacy directly; the follower keeps the CRs equal. Re-enabling needs no reconciliation step.
- **End of mirror mode** (cycle 13, per source): annotation `engine=probe` makes that CR authoritative; the follower stops touching it; the API writes it in primary mode and keeps legacy's copy disabled. Details belong to cycle 13; the hooks (engine annotation, primary path, Lease mutex) exist now.

### 4.7 Primary mode (built now, cluster-tested only in the scratch namespace)

1. Acquire Lease `source-registry-writer` in `REG_NAMESPACE` (CAS on `holderIdentity`, 15 s, renewed every 5 s while the request runs).
2. Rebuild `RegistryManager` from the cache; run the unbound legacy method; `_write_config` computes the diff.
3. Multi-object changes (import apply): write a journal Secret `source-registry-journal` (label `source-passphrase`, so the VAP allows it; the Role grants `get` on exactly that name) with the full change set, then apply the CRs/Secrets, then delete the journal. On start, and before every write, a leftover journal is re-applied (idempotent SSA).
4. Answer from `StubWorker.state()` / `public_config`.

## 5. Probe-gateway

### 5.1 Routing per request

```
id   = path.split("/")[3] (GET paths) or body["stream_id"] (POST/DELETE capture paths; a body without it -> forward)
cr   = informer.by_source_id(id)
if path is /bitrates|/srt|/series      -> reverse-proxy to history.url   (legacy-core now)
elif cr is None or engine(cr)=="legacy" -> reverse-proxy to legacy-core   (verbatim: status, headers, body)
else (engine=probe)                     -> NATS request si.v1.probe.cmd.<id>.<verb> (5.2)
```

Reverse proxy: streaming body, `Connection` handling per hop, upstream timeouts 75 s (capture/record: legacy's RPC timeout is 70 s, `receiver.py:252`), 10 s for thumbnail and pidstats. Responses add `X-Served-By: probe-gateway` and `X-SI-Upstream: legacy-core|probe|history`.

### 5.2 NATS command contract (`api/probe-cmd.schema.json`)

- Subject `si.v1.probe.cmd.<source_id>.<verb>`. Source ids contain no `.`, `*`, `>` or whitespace (legacy validation); Unicode letters are valid UTF-8 subject characters. Ids longer than 253 cannot exist (D1), well under NATS' control-line limit.
- Request: headers `Si-Request-Id`, `Si-Timeout-Ms`; JSON body `{"v": 1, "args": {...}}`.
- Reply: JSON `{"ok": true, "result": ...}` or `{"ok": false, "status": 400, "error": "<legacy text>"}`. Binary replies (thumbnail): header `Si-Content-Type: image/jpeg`, `Si-Status: 200`, `Si-Header-X-Thumbnail-Age` etc. copied to HTTP headers, body = JPEG bytes. NATS `max_payload` (default 1 MB) bounds a thumbnail; larger replies answer `{"ok": false, "status": 500, "error": "thumbnail too large"}`.
- Only the pod holding the `active` flag subscribes (plan 5.5), with a plain subscription (no queue group), so exactly one probe answers.

| Verb | Legacy call | HTTP | Timeout |
|---|---|---|---|
| `thumbnail` | `request_thumbnail()` + `thumbnail()` | GET thumbnail | 5 s |
| `pidstats` `{seconds}` | `pid_stats` | GET pidstats | 10 s |
| `capture` `{meta}` | `capture_buffer` | POST /api/capture (buffer) | 70 s |
| `record_start` `{duration_s, include_buffer, analyze, meta}` | `start_recording` | POST /api/capture (record) | 70 s |
| `record_stop` | `stop_recording` | POST /api/capture/stop | 70 s |
| `trigger_arm` `{spec, meta}` / `trigger_disarm` | `arm_trigger` / `disarm_trigger` | POST/DELETE /api/capture/trigger | 10 s |
| `bitrate_history` `{seconds}`, `srt_report` | live slice for metrics-service | internal `/v1/probe` only | 10 s |
| `clear_history` | `clear_history` | registry fan-out | 10 s |
| `in_use` `{path}` | recorder / post-stop flush check | media-catalog in-use contract (cycle 5 section 2.5) | 2 s |
| `state` | `state()` | internal | 2 s |

Cycle 12 decides how a probe-originated capture obtains `analysis_id` and capture metadata (via `/api/analyze` on the gateway Service and `media-catalog /v1/files/meta`, the cycle 5 pattern); the contract above does not change for it.

Error mapping (legacy texts, so the UI behaves the same):

| Condition | Answer |
|---|---|
| CR `enabled=false` or id unknown | thumbnail 200 `{"eligible": false, "reason": "Input is disabled"}`; pidstats/srt 400 `input is not running`; capture/record/stop/trigger 400 `stream is not running` |
| NATS **no responders** (the server answers at once with status 503 when nobody subscribes, [NATS request-reply](https://docs.nats.io/learn/core-nats/request-reply)) | 400 `receiver is starting or restarting; retry shortly` (`receiver.py:256`) |
| timeout | 400 `receiver command timed out` (`receiver.py:262`) |
| NATS unreachable | 503 `probe command bus is unavailable; try again` (new) |

Thumbnail load at scale: for `engine=probe`, concurrent requests for the same source within 1 s share one NATS request (single-flight plus a 1 s cache, matching `THUMBNAIL_INTERVAL_S`). Legacy pass-through is not cached (verbatim parity).

### 5.3 `/v1/probe` (internal, also routed)

`POST /v1/probe/{id}/{verb}` with JSON `args` -> the reply's `result` (200) or `{"error"}` with the mapped status. For metrics-service (live slice), media-catalog (`in_use`) and the registry (`clear_history`). For `engine=legacy` sources it answers 409 `{"error":"source is run by legacy-core"}`: legacy has no equivalent API, and callers keep their legacy paths until cycle 12.

## 6. NATS and platform objects

- **NATS**: no stream, consumer or KV is added. Subjects used: `si.v1.probe.cmd.>` (core request-reply; `streams.yaml` already forbids adding it to a stream). Reserved, not published: `si.v1.source.changed`.
- **CRD** `livesources.streaminsight.io` (3.1) and **ValidatingAdmissionPolicy** (below): cluster-scoped, installed serially by the main session with `kubectl apply --server-side` from `deploy/platform/` (section 10). Not in any Helm chart: Helm installs `crds/` once and never upgrades or deletes them ([Helm CRD best practices](https://helm.sh/docs/chart_best_practices/custom_resource_definitions/)), and deleting a CRD deletes every CR.

```yaml
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicy
metadata: {name: si-source-secrets-guard}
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
  validations:
    - expression: >-
        (request.operation == 'CREATE' || (has(oldObject.metadata.labels) &&
          oldObject.metadata.labels.?['streaminsight.io/component'].orValue('') == 'source-passphrase'))
        && (request.operation == 'DELETE' || (has(object.metadata.labels) &&
          object.metadata.labels.?['streaminsight.io/component'].orValue('') == 'source-passphrase'))
      message: "the source registry may only write Secrets labelled streaminsight.io/component=source-passphrase"
---
apiVersion: admissionregistration.k8s.io/v1
kind: ValidatingAdmissionPolicyBinding
metadata: {name: si-source-secrets-guard}
spec:
  policyName: si-source-secrets-guard
  validationActions: [Deny]
```

(For `DELETE`, `object` is null and `oldObject` is set; the garbage collector's deletes do not match the service accounts. The scratch-namespace condition serves gate G5 only and can be dropped after cycle 11. The CEL optional syntax `.?` needs the optional library, available in VAP since v1.29 [unverified; the deployer checks `kubectl apply` succeeds and test T0.4 proves the denial].)

## 7. Placement, resources and routes

| Object | Namespace | Spec |
|---|---|---|
| Deployment `source-registry-api` | `streaminsight-staging` | 2 replicas, `maxUnavailable 0 / maxSurge 1`, preStop 5 s, grace 330 s (an in-flight apply may take minutes in legacy), requests `100m/256Mi`, memory limit `768Mi` (cache: about 2 KB per CR, 10 MB at 5,000), default AppArmor, uid 10001, drop ALL, read-only rootfs, `/tmp` emptyDir 64Mi |
| HPA / PDB | | min 2, max 4, CPU 150%; PDB `minAvailable: 1`. Load is UI CRUD and exports; it is not a scaling hot spot |
| Deployment `source-registry-follower` | `streaminsight-ingest` | 1 replica, **`Recreate`** (singleton; the Lease also refuses a second holder), requests `20m/96Mi`, limit `256Mi`; PVC `legacy-core-data` **`readOnly: true`** at `/legacy`; **uid 0, drop ALL, no privilege escalation, read-only rootfs**, default AppArmor. Liveness `/healthz` (fails when no pass completed for 60 s) |
| Deployment `probe-gateway` | `streaminsight-staging` | 2 replicas, `maxUnavailable 0 / maxSurge 1`, grace 90 s (in-flight 70 s commands), requests `100m/128Mi`, limit `512Mi` |
| HPA / PDB | | min 2, max 6, CPU 100%. CPU follows request rate (thumbnails dominate). KEDA adds nothing here: no queue, no scale-from-zero need |
| Services | | ClusterIP 80 -> 8080 for `source-registry-api`, `source-registry-follower` (status/metrics only, no route), `probe-gateway` |
| Total requests | | about 0.4 CPU / 0.9 GiB |

At thousands of sources: the registry and gateway hold one informer each (plan 5.8 counted 3 watchers); the follower is the only bulk writer and exists only while legacy runs; probe-gateway CPU scales with UI viewers, not with source count.

### 7.1 Routes

Existing (cluster, 2026-11-03): legacy-core `PathPrefix /`; media-batch `Exact /api/media/align`, `PathPrefix /api/media/captions`, `PathPrefix /api/media/jobs`, `Exact /api/audio`; media-catalog `Exact /api/files`, `/api/upload`, `/api/capture/download`, `/api/capture/meta`, `Exact /api/capture` + `DELETE`, `PathPrefix /v1/files`, `/v1/uploads`; media-inspector `Exact /api/media/{info,index,frame,metrics}`, `PathPrefix /api/media/proxy`, `/media/proxy`; pq-service `PathPrefix /api/pq`; ts-analysis `Exact /api/analyze`, `/api/analyses`, `PathPrefix /api/analysis`, `Exact /api/database`; web-ui `Exact /`, `/index.html`, `/app.js`, `/styles.css`, `/notifications-guide.html`. Designed, not live: alarm-service `Exact /api/alarms`, `PathPrefix /api/alarms`, `PathPrefix /v1/alarms`.

New (both in `streaminsight-staging`, attached to Gateway `streaminsight`, `route.enabled` default **false** until the gates pass):

```yaml
# HTTPRoute source-registry
rules:
  - matches:
      - {path: {type: PathPrefix, value: /api/streams}, method: POST}
      - {path: {type: PathPrefix, value: /api/streams}, method: DELETE}
      - {path: {type: Exact, value: /api/inputs/export}}
      - {path: {type: Exact, value: /api/inputs/import}}
      - {path: {type: Exact, value: /api/inputs/apply}}
      - {path: {type: PathPrefix, value: /v1/sources}}
    backendRefs: [{name: source-registry-api, port: 80}]
---
# HTTPRoute probe-gateway
rules:
  - matches:
      - {path: {type: PathPrefix, value: /api/streams}, method: GET}
      - {path: {type: PathPrefix, value: /api/streams}, method: HEAD}
      - {path: {type: Exact, value: /api/capture}, method: POST}
      - {path: {type: Exact, value: /api/capture/stop}}
      - {path: {type: Exact, value: /api/capture/trigger}}
      - {path: {type: PathPrefix, value: /v1/probe}}
    backendRefs: [{name: probe-gateway, port: 80}]
```

Precedence (Exact, then longest prefix, then method; [Gateway API HTTPRouteRule](https://gateway-api.sigs.k8s.io/reference/spec/#httprouterule); method matching is Extended support, verified on Traefik 3.7.13 in cycle 5):
- every new match beats legacy-core's `PathPrefix /`;
- `/api/streams` POST/DELETE (registry) and GET/HEAD (gateway) are disjoint by method; any other method on `/api/streams*` (OPTIONS, PUT, PATCH) stays with legacy-core, which answers 501 as its `BaseHTTPRequestHandler` does today;
- `Exact /api/capture` + POST (gateway) and + DELETE (media-catalog) are disjoint; `GET /api/capture` stays with legacy-core;
- `/api/capture/download`, `/api/capture/meta` stay with media-catalog (different Exact paths);
- PathPrefix matches whole segments: `/api/streamsX` and `/v1/sourcesX` stay with legacy-core.

**Must not be claimed by this cycle**: `PathPrefix /api`, `PathPrefix /v1`, `PathPrefix /api/capture`, `PathPrefix /api/inputs`, `Exact /api/capture` without a method, `/api/status`, `/api/health`, `/api/interfaces`, `/api/database` (ts-analysis), `/api/notifications*`, `/api/alarms*`, `/api/scte35*`, `/api/metrics`.

**Rule for later cycles** (plan snippet): `/api/streams/{id}/bitrates|srt|series` are reached through probe-gateway's GET prefix. Cycle 9 sets `history.url` to metrics-service instead of adding an HTTPRoute; no other service may add a `GET` match under `/api/streams`.

**Portability fallback**: on a Gateway implementation without method matching, set `route.methodSplit=false` in both charts: probe-gateway then claims `PathPrefix /api/streams` for all methods and forwards POST/DELETE to the registry (`registry.url`), one extra in-cluster hop for rare writes.

### 7.2 Rollout order (deployer)

1. Platform, serial (main session): `kubectl apply --server-side -f deploy/platform/crds/livesources.streaminsight.io.yaml`; `kubectl wait --for condition=established crd/livesources.streaminsight.io`; apply `deploy/platform/policies/si-source-secrets-guard.yaml`; run T0.
2. ECR repositories `streaminsight/source-registry`, `streaminsight/probe-gateway`; Kaniko builds.
3. `helm upgrade --install source-registry deploy/source-registry -n streaminsight-staging --set route.enabled=false ...` (creates the follower and the Roles in `streaminsight-ingest`). The follower's first pass seeds 13 CRs. Gate G2.
4. `helm upgrade --install probe-gateway deploy/probe-gateway -n streaminsight-staging --set route.enabled=false ...`.
5. Gates G3-G11 (direct to the Services), then `route.enabled=true` for both, then G12-G13.

## 8. Tester plan (`tests/cycle11/`, harness copied from `tests/cycle7/common.sh`)

L = legacy-core Service, R = source-registry-api Service, G = probe-gateway Service, W = gateway `192.0.2.105`. In-cluster one-shot pods for bulk calls (cycle 4 lesson). Mutations use **synthetic disabled inputs** (`c11-*` ids, `srt://192.0.2.10:9000`, TEST-NET addresses) except where a real input is required, and `99-cleanup.sh` deletes every `c11-*` input through L.

**T0 Platform**
1. CRD established; `kubectl explain livesource.spec` shows every field of 3.1; a CR missing `spec.link` is refused; changing `sourceId` is refused (`sourceId is immutable`).
2. RBAC matrix with `kubectl auth can-i --as=system:serviceaccount:...`: registry API (staging) can list/watch `livesources` in ingest and **cannot** get/list/watch/create Secrets or create `livesources` (mirror values); follower can SSA `livesources` and create/patch/delete Secrets but **cannot get/list/watch Secrets**; probe-gateway can only get/list/watch `livesources`.
3. VAP: as the follower SA, creating an unlabelled Secret, patching `legacy-core-config`, and deleting a scratch unlabelled Secret are all **denied** with the policy message; a labelled Secret is allowed.
4. Number types: create a scratch CR with `dfMs: 15.0` and read it back; record whether it returns `15` (closes the [unverified] note in 3.1).

**G1 Unit tests (in the image)**: baseline `tests/test_inputs.py` and `tests/test_links.py` pass unchanged; the **ported** config tests (`test_inputs.py` 615-800: order/keep fields, preview/apply/revision, bad rows/duplicates/limits, unchanged legacy value, HTTP endpoints, busy inputs and failed save, enable/disable; `test_links.py` 50-145: URL extraction, invalid settings, passphrase kept server-side, UDP rejects link settings) run against `RegistryManager` with a fake API server; CR mapping round trip for random `StreamConfig`s (property test, including Unicode ids, partial legacy dicts, int/float mixes); name derivation; follower positions, guard, unmappable items; informer relist on 410; VAP expressions with a CEL evaluator if available (else covered by T0.3).

**G2 Mirror correctness** (after the seed): CR count 13; for each legacy entry (read inside the legacy-core pod by a script that prints only per-id **equal/different flags and field names**, never values) the CR maps back to `public_config(asdict(StreamConfig(**item)))` with numeric equality; `passphrase_set` equals `passphraseSecretRef` presence; positions follow legacy order; Secrets count equals the number of non-empty passphrases (0 today). Follower restart and legacy-core restart produce **no** CR writes (resourceVersions unchanged). Mirror lag for a single edit made on L: p50 / p95 over 20 edits, **gate p95 ≤ 2 s**.

**G3 Parity, mirror mode** (R vs L, each case run on R and on L from the same state; status + body + Content-Type/Content-Disposition equal; `X-Served-By`/`X-SI-*` ignored):
- `POST /api/streams`: every validation text (35, enumerated from `monitor.py:175-217,1789-1858` by the test generator), unknown keys, JSON errors, body > 1 MiB, passphrase in URL (`?passphrase=`, `?secret=`, `pbkeylen`, `aes-type`, RIST `@`), edit keeping unspecified fields and order, the D1-D3b cases (expect the documented registry texts; L accepts, and the test then deletes the L-created input).
- `/enabled`: true, false, `"yes"` (truthy), unknown id, Unicode id (legacy 404 JSON), missing body.
- `DELETE /api/streams/...`: existing, unknown (`false`), `?x=1` quirk, `/a/b`, `%41` (not decoded).
- import: invalid bytes, 0 length and > 2 MiB (`Content-Length` header only; connection closed), formulas, bad/duplicate headers, missing required columns, row errors, duplicate ids, 1,001 rows, xls and xlsx; apply: no confirmation, empty rows, non-dict rows, stale revision, **busy input** (a 60 s recording on one real input started through W) -> row error text, success; HEAD and `format=csv` export.
- Export: `read_inputs(R export) == read_inputs(L export)` for xls and xlsx, and after every mutation above.
- **Gate: `registry_shadow_mismatch_total` is 0** at the end (both pods' `/metrics`), apart from the D-cases, which are excluded by design.

**G4 Probe-gateway parity** (G vs L): thumbnail (image + three `X-Thumbnail-*` headers present; 202 JSON; disabled/unknown id JSON), HEAD, pidstats (`seconds` clamp 10..3600), bitrates/srt/series bodies equal (forwarded), capture buffer on a real input (201, `path`, `analysis_id`), record 30 s + stop, trigger arm/disarm, missing `stream_id`, unknown id texts, other methods on the three Exact paths (forwarded answer equal). **Latency gate**: 20 rps thumbnails for 2 min, added p95 (G minus L) ≤ 15 ms; record CPU per pod.

**G5 Lossless round trip of the production input list** (scratch primary registry):
1. Read production **read-only**: `curl -s http://192.0.2.159/api/inputs/export?format=xlsx` and `?format=xls` (GET only; passphrases are never exported, and production has none set: checked by structure). Store under `tests/cycle11/.local/` (git-ignored: internal addresses, not committed); `99-cleanup.sh` deletes it.
2. Create namespace `si-c11-scratch` (PSA baseline), a scratch release `source-registry` with `REG_MODE=primary`, `REG_NAMESPACE=si-c11-scratch`, follower disabled, no route, RBAC write values.
3. Import preview of the production xlsx: 13 `add`, 0 errors; apply: `applied: true`; 13 CRs.
4. Export xls and xlsx from the scratch registry: `read_inputs` equals `read_inputs` of the production file **for both formats and across formats** (xls -> import -> xlsx export).
5. Re-import the exported file: 13 `unchanged`; apply: **no CR resourceVersion changes** (no-op SSA).
6. Passphrase preservation (synthetic, production has none): add `c11-pp-srt` (SRT, 32-character canary, AES-256) and `c11-pp-rist`; export/import/apply: `passphrase_set` stays true, Secret resourceVersion unchanged, no canary in any file.
7. Cross-check against staging legacy: preview of the production xlsx on L (non-mutating) differs only in `interface` on the 6 multicast inputs (`ens224` -> `bond0`, the cycle 0 mapping).
8. Delete the scratch namespace (CRs and Secrets go with it).

**G6 Passphrase leak scan**: canaries `C11LEAK<random>` of valid characters: SRT (32 characters), RIST (8), one passed only inside the URL (`?passphrase=`), one RIST `secret=`. Create, edit without passphrase, edit with a new one, toggle, export, import, apply, history fan-out, delete, through W. During the run capture: every HTTP response body and header; `kubectl get livesources -o yaml --show-managed-fields` in ingest and scratch; `kubectl get events -A -o yaml`; logs of registry API, follower, probe-gateway, Traefik and legacy-core (cycle 5 lesson: use `kubectl logs --since`, not `/proc/1/fd/1`); a `nats sub '>'` capture (nats-box) for the whole run; the `/metrics` and `/v1/sources/-/mirror` outputs; unzipped xlsx XML and raw xls bytes. Search for the canary in plain text, URL-encoded, and base64 at all three alignments. **Gate**: found only in the legacy-core config file (legacy's own store) and in the `data.passphrase` of the matching labelled Secret (checked by the deployer with admin rights: exactly one Secret per canary, owner reference set, no `last-applied-configuration` annotation); CR `spec.url` has no `passphrase=`/`secret=`.

**G7 NATS path** (fake probe): a test pod subscribes `si.v1.probe.cmd.c11-fake.>`; a synthetic CR `c11-fake` gets `streaminsight.io/engine=probe` (the follower must leave it alone: verify no revert for 30 s). Check: JSON success, `{"ok":false,"status":400,"error":...}` relayed, binary thumbnail with headers, single-flight (10 parallel thumbnail GETs -> 1 NATS request), disabled CR texts, no responders (stop the fake) -> `receiver is starting or restarting; retry shortly` in < 100 ms, timeout (fake sleeps; scratch release with `Si-Timeout-Ms` 1 s) -> `receiver command timed out`, NATS blocked by a label-selected NetworkPolicy (cycle 6 technique) -> 503 text. `/v1/probe/<legacy id>/state` -> 409.

**G8 History fan-out**: synthetic enabled UDP input `c11-hist` on an unused multicast group (it raises NO_SIGNAL alarms, so legacy holds rows); after 2 min `DELETE R/v1/sources/c11-hist/history`: counts equal a direct legacy call's shape, legacy's alarm rows gone; a stub owner (scratch pod) receives `POST /v1/admin/purge`; unknown id -> 400 `unknown input`; legacy unreachable (scratch release) -> 502 and the stub sees no call; stub down -> 502 partial text; retry succeeds.

**G9 Scale (scratch primary)**: import 1,000 synthetic rows (spreadsheet generated by `write_inputs`): apply duration, API server p99 mutating latency, k3s server CPU; **gate: apply ≤ 120 s, export p95 ≤ 2 s, `GET /v1/sources` p95 ≤ 500 ms**, informer equals `kubectl get` exactly; registry RSS. Follower bulk path: a scratch follower on a scratch file (ConfigMap-mounted fake `config.json`, run as a non-root user since the fake file is world-readable) with 1,000 entries: time to converge; mass-delete guard (replace with 0 and with 400 entries -> blocked, Lease annotation releases it once).

**G10 Failure and restart**: legacy-core unreachable (scratch release pointing at an unused port) -> 503 on writes, exports served from the cache while the follower is fresh; follower scaled to 0 -> `X-SI-Mirror: pending` on a write and export forwarded to legacy after 30 s; scale back -> converges; API server watch interrupted (registry pod restart) -> `/readyz` false until synced.

**G11 Rolling update and rollback**: `rollout restart` and `helm upgrade`/`helm rollback` of both services under a 5 rps in-cluster loop (export + thumbnail + `/v1/sources`): 0 non-2xx. `route.enabled=false`: all matches lose `X-Served-By`; a UI-style edit through W lands in legacy and appears in the CRs within 2 s (follower); re-enable.

**G12 Gateway**: `X-Served-By` on every claimed match; `OPTIONS /api/streams` and `GET /api/capture` reach legacy-core; `DELETE /api/capture` still reaches media-catalog; `/api/database`, `/api/files`, `/api/media/*`, `/api/pq/*`, `/api/analyses` keep their owners.

**G13 UI** (browser pass, or an API replay of the same sequence as in cycles 4-6): add input with passphrase, edit without retyping it (placeholder `saved — leave blank to keep it`), toggle, delete, export xls/xlsx, import preview and apply, thumbnails on all cards, buffer capture, record and stop, trigger arm/disarm, PID chart, SRT tab.

**G14**: no `apparmor="DENIED"` lines from the new pods; no OOM kills; follower never wrote outside its PVC (read-only mount).

## 9. RBAC

| Subject | Namespace of the Role | Rules |
|---|---|---|
| SA `source-registry` (staging) | `streaminsight-ingest` | `streaminsight.io/livesources`: get, list, watch; `coordination.k8s.io/leases`: get (`resourceNames: [source-registry-follower]`). **`rbac.write=true` (primary mode only, scratch in this cycle)** adds: livesources create, patch, update, delete; secrets create, patch, delete (VAP-limited); secrets get `resourceNames: [source-registry-journal]`; leases get/create/update `resourceNames: [source-registry-writer]` (create is not name-restrictable; accepted) |
| SA `source-registry-follower` (ingest) | `streaminsight-ingest` | livesources get, list, watch, create, patch, update, delete; secrets create, patch, delete (VAP-limited); leases get, create, update (`source-registry-follower`) |
| SA `probe-gateway` (staging) | `streaminsight-ingest` | livesources get, list, watch |
| (cycle 13) SA `source-controller` | | livesources get/list/watch, `livesources/status` patch, pods CRUD in ingest; never Secrets |

All Roles and RoleBindings are templated by the service charts (the RoleBinding in `streaminsight-ingest` references the ServiceAccount in `streaminsight-staging`). Nothing is cluster-scoped except the CRD and the VAP (platform).

## 10. Rollback

- **Traffic**: `route.enabled=false` per chart. legacy-core never stopped being authoritative, and the follower keeps the CRs current, so nothing needs repair.
- **Service versions**: `helm rollback` (stateless; N-1 compatible: the CRD is unchanged within `v1alpha1`).
- **Follower**: scaling it to 0 freezes the CRs (no effect on legacy or the UI).
- **CRD**: never deleted as a rollback (it would delete every CR). To remove the cycle entirely: uninstall both releases, `kubectl -n streaminsight-ingest delete livesources --all` (Secrets are garbage-collected), then the main session may delete the VAP and CRD.

## 11. Dependencies

- **Needs**: cycle 0 (platform, namespaces, gateway, NATS), and the routes of cycles 5 and 6 as neighbours (no runtime dependency on either service).
- **Does not need cycle 7** (legacy-bridge): the follower reads `config.json` directly from the same read-only PVC pattern; nothing in this cycle consumes bridged events or `SI_LEGACY_BRIDGE`. It also does not need cycles 8, 9 or 10. The optional history owner `alarm-service` is configuration (`REG_HISTORY_OWNERS`), empty unless cycle 7 is deployed.
- **Ordering constraint with cycle 9**: route ownership of `GET /api/streams*` (7.1 rule). If cycle 9 deploys first it must not add an `/api/streams` route; it keeps fetching live slices from legacy-core as its plan says.
- **Needed by**: cycle 12 (CRD, engine annotation, probe-gateway NATS contract, Secret layout), cycle 13 (CRD, status schema, primary mode, Lease mutex), cycle 15 (history fan-out).

## 12. Risks

1. **Follower couples to legacy's file format.** It reads the unmodified baseline's own `StreamConfig` through `asdict(StreamConfig(**item))`, so a format change would need a new baseline anyway. The follower is retired with legacy (cycle 16).
2. **Follower runs as root** (owner of a 0600 file) in the privileged namespace, with all capabilities dropped and a read-only mount. Alternative: none without changing legacy-core (which the strangler rule forbids).
3. **Passphrases at rest unencrypted** in the k3s datastore (open question 1); RBAC + VAP keep them away from every service.
4. **Method-split routes** depend on Extended method matching (fallback in 7.1).
5. **Extra hop for thumbnails** (1 Hz per visible card); gate G4 bounds it.
6. **Shadow logic drift**: primary mode is proven only by shadow comparison and G5; cycle 13 must keep G3's mismatch counter at 0 before switching sources.
7. **Bulk writes** on the single SQLite-backed k3s server (1,000-row import about 2,000 objects); G9 measures; the API's mirror wait is capped.
8. **Number-type cosmetics** (`15` vs `15.0`) in primary-mode JSON; JavaScript does not distinguish them, exports compare equal.
9. **D1-D4 deviations** (4.5), all unreachable from the UI.

## 13. Not done in cycle 11

- Events on `si.v1.source.changed`; `/api/status` (cycle 15); NATS commands to real probes (cycle 12); per-source cutover and the operator (cycle 13); switching ts-analysis's `scope=stream` forward to the fan-out (open question 2); NetworkPolicies; multi-node; the `libs/si-common` informer (copied into probe-gateway for now).

## 14. Open questions

1. **Enable k3s secrets encryption at rest** (`secrets-encryption: true` in `/etc/rancher/k3s/config.yaml`, then a k3s server restart and `k3s secrets-encrypt reencrypt`)? It is a node change and needs the user's approval. Not blocking: no staging input has a passphrase today.
2. Should ts-analysis forward `DELETE /api/database scope=stream` to `DELETE /v1/sources/{id}/history` now (a small ts-analysis change) or only when health-service takes the route in cycle 15? Default: cycle 15.
3. Accept deviations D1-D4 (4.5)? Default: yes.
4. Accept the probe-gateway as its own service (deviation from plan 4.2)? Default: yes.

## 15. Findings for the main session

- **F1**: plan 2.6 says "7 SRT caller, 6 UDP multicast, 1 RIST caller" (14). Production has **6 SRT caller + 6 UDP multicast + 1 RIST caller = 13** (read-only structure check, 2026-11-03).
- **F2**: production and staging configs hold **partial input entries** (12 of 13 have 11-12 of the 16 `StreamConfig` keys; no `link_mode`, `passphrase`, `encryption_bits`, `rist_buffer_ms`) and `int` values in the three float fields. Legacy fills defaults at load. Anything that hashes or byte-compares the stored list must expect this (the registry does not).
- **F3**: no input in production or staging has a passphrase set; G5/G6 use synthetic ones.
- **F4**: k3s secrets encryption is off (open question 1).
- **F5**: legacy quirks inherited on purpose: `/enabled` accepts ASCII ids only although ids may be Unicode; `DELETE /api/streams/{id}` uses the raw, undecoded path including the query string.
- **F6**: plan 5.2's namespace `streaminsight` does not exist; CRs go to `streaminsight-ingest` (owner references cannot cross namespaces).
- **F7**: staging `GET /api/status` shows 13/13 inputs with `status: running` today. That field does not show whether the multicast inputs receive data (cycle 7's F1); bitrates were not checked.
- **F8**: no explicit dependency list exists per cycle in the plan; the snippet below adds one line for cycle 11.
