# Cycle 11: implementation notes (coder)

Design: `docs/cycle11-source-registry.md` (baseline `1eab3b9`). Shared-file snippets for the main session: `docs/cycle11-shared-snippets.md`. Nothing here was run in a cluster, no image was built, 192.0.2.159 was not touched.

## 1. What exists

| Path | Content |
|---|---|
| `services/source-registry/` | `source_registry` package, Dockerfile (same recipe as alarm-service), `prepare-context.sh`, `constraints.txt` (legacy freeze + the Kubernetes client), `api/openapi.yaml`, 88 unit tests |
| `services/probe-gateway/` | `probe_gateway` package, Dockerfile, `prepare-context.sh`, `constraints.txt`, `api/openapi.yaml`, `api/probe-cmd.schema.json`, 28 unit tests |
| `deploy/source-registry/` | Helm chart: `source-registry-api` (staging, HPA 2..4, PDB), `source-registry-follower` (ingest, `Recreate`, PVC read-only, uid 0 / drop ALL), Services, Roles and bindings (`rbac.write` toggle), HTTPRoute (`route.enabled=false`, `route.methodSplit`). `platform/` holds the CRD and policy DRAFTS (identical to the snippets) |
| `deploy/probe-gateway/` | Helm chart: Deployment, HPA 2..6, PDB, Role (livesources get/list/watch only), HTTPRoute (`route.enabled=false`, `route.methodSplit`) |
| `tests/cycle11/` | `test_charts.py` (helm lint/template invariants), `run-local.sh`, `.gitignore` for the G5 download directory |

source-registry modules: `crmap` (name derivation, StreamConfig <-> spec, type pre-check, positions), `manager` (duck-typed `RegistryManager`: the **unmodified** `validate_stream/save_stream/import_streams/set_enabled/delete_stream`), `informer` (list + watch + 410 relist, `SourceCache`), `follower`, `writer` (primary mode: writer Lease, journal Secret, diff), `shadow`, `mirror` (forwarding client + read-your-writes wait), `fanout`, `api` (handler), `k8s` (interface + the real client), `__main__` (`api`, `follower`, `adopt-check`).

probe-gateway modules: `api` (handler, routing), `proxy` (streaming reverse proxy), `natscmd` (subject/verb contract, reply decoding, `NatsBus`), `cache` (single-flight + 1 s cache), `informer`/`k8s`/`crmap` (read-only copies), `config`.

## 2. Deviations from the design (all small; the first four change observable behaviour)

| # | Design | Implemented | Why |
|---|---|---|---|
| D5 | `PLACEHOLDER = "*" * 10` stands for a saved passphrase | a per-process random 10-character token (`secrets.token_hex(5)`), compared with `==` | The monolith's `link_settings` rejects a passphrase that is not an **exact** `str` (`type(...) is not str`), so a marker `str` subclass is impossible; with ten asterisks a user whose real passphrase is ten asterisks would silently keep the old one. The token is valid for SRT (10-79), RIST (1-128) and `PASSPHRASE_RE`, never leaves the process, and is stripped from every output by `public_config`. Test: `test_a_ten_asterisk_passphrase_is_a_real_value_not_the_placeholder` |
| D6 | VAP label test `labels.?['k'].orValue('')` | `'k' in labels && labels['k'] == v` in two `variables` | The design marked the optional syntax [unverified]; `.?[` is not the CEL spelling anyway (`[?'k']`). The plain form needs no optional library. T0.3 still proves the denials |
| D7 | fan-out body `POST <owner>/v1/admin/purge {"scope","stream_id"}` | adds `"confirmation": "DELETE"` | alarm-service's purge (cycle 7) refuses without it |
| D8 | `DELETE /v1/sources/{id}` forwards as the legacy DELETE | non-ASCII ids answer 400 `legacy-core cannot delete a non-ASCII id ...` | legacy takes the raw undecoded path, so no HTTP request can ever delete `café` (finding F9). `PUT .../enabled` is implemented as `save_stream({"id","enabled"})` (what `set_enabled` does), so Unicode ids stay toggleable on `/v1` |
| D9 | follower remembers `sha256(passphrase)` | HMAC-SHA256 with a random per-process key | design 3.4 says no hash of a passphrase is ever produced by the new services; an HMAC with a throw-away key cannot be brute-forced offline and is never exported or logged |
| D10 | pre-check texts D1-D3b | additional texts for the same cause: `name/url is longer than 4096 characters`, `<key> is out of range` (beyond int64), `<key> must be true or false` (non-bool stored in a bool field) | every input the CRD cannot hold needs a text; the follower reports the same reasons (field names only) in `/v1/sources/-/mirror` |
| D11 | primary-mode revision `sha256([(sourceId, resourceVersion)])` | as designed, but `import_streams` still hashes its own (placeholder-laden) dicts internally; the API replaces the `revision` field on the way out and checks the client's revision itself before calling it | the monolith method cannot be told another signature; the internal one is passed through only inside one lease session |
| D12 | stale `/v1` apply is 409 | also in primary mode; the legacy path stays 400 | |
| D13 | engine annotation of a CR created by the primary writer | `probe` (value of `REG_PRIMARY_ENGINE`, chart `config.primaryEngine`) | "primary" means the CR is authoritative, which is what `engine=probe` expresses; nothing in cycle 11 depends on it (scratch only) |
| D14 | `bitrate_history`, `srt_report` NATS verbs through the HTTP routes | only through `/v1/probe` | as designed ("internal only"); the HTTP GETs of these paths are forwarded to `history.url` |
| D15 | RBAC "RoleBinding in streaminsight-ingest references the SA in streaminsight-staging" | the Roles and bindings follow `config.namespace` (default `streaminsight-ingest`), the API ServiceAccount follows the release namespace | needed for the scratch gate G5 (`-n si-c11-scratch`, whose VAP condition matches `system:serviceaccount:si-c11-scratch:*`) |

No change to the CRD schema, the name derivation, the routes, the Role rules (apart from D15's namespace parameterisation) or the mirror/primary behaviour of the design.

## 3. Behaviours worth knowing

- **Mirror mode never writes a CR from the API.** The shadow run, the type pre-check and the local 400s (request too large, JSON errors, the import size check, `provide a nonempty list of input rows`, `confirm the input import`) use the same code paths as legacy and answer without forwarding; everything else is forwarded as the raw path, query string and body bytes. Legacy 5xx and transport errors become `503 legacy-core is unavailable; try again`.
- **`X-SI-Mirror: synced|pending`** after a 2xx mutation; the wait is `REG_MIRROR_WAIT_S`. A follower whose heartbeat is older than `REG_FOLLOWER_STALE_S` (or absent, or an informer that is not synced) makes `GET /api/inputs/export` fall through to legacy-core.
- **Follower**: stat -> parse (retry once after 100 ms) -> desired set -> positions (`assign_positions`) -> guarded deletes -> bounded-parallel SSA. `engine=probe` CRs are skipped everywhere; name collisions are reported, never overwritten; a CR whose input later becomes unmappable is kept (not deleted) and listed. A failed write keeps `_last_ok` false, so the next tick retries.
- **SSA detail the fake API server models and the code relies on**: a field the manager applied before and omits now is removed. The follower therefore re-sends the engine annotation on every apply of a CR that has it, and the primary writer carries the `engine` and `passphrase-generation` annotations over.
- **Primary mode**: writer Lease (CAS, 15 s, renewed every 5 s) -> fresh list -> journal replay -> unmodified method on a per-request manager -> `CrWriter.apply` (plan, journal Secret when more than one object changes, parallel SSA, journal deleted). A `Saved` value is "keep", `""` is "clear", any other string is "set"; a changed passphrase bumps the CR annotation `streaminsight.io/passphrase-generation`, which changes the revision without hashing it.
- **probe-gateway** answers for `engine=probe` are shaped by the same `ApiHandler._json/_send`, so bytes equal the monolith's for the same manager result (`ProbeParityTests` compare against the baseline handler). Unknown ids and CRs without the annotation go to legacy-core. A CR whose annotation has any value other than `probe` is treated as `legacy`.
- **Thumbnail reply contract** (cycle 12 must implement): binary reply headers `Si-Content-Type`, `Si-Status`, `Si-Header-X-Thumbnail-Age|Program|PID`; JSON reply `{"ok":true,"result":<profile>}` (status 202 when `eligible` and no image, else 200).

## 4. Tests and how they map to the gates

Run everything: `PYTHON=<python>=3.11 tests/cycle11/run-local.sh` (needs `helm`). Results of the last run are in the coder report; the baseline tests in `run-local.sh` run **unchanged** against `./src` (identical to `1eab3b9`).

| Gate | Local coverage | Left for the cluster tester |
|---|---|---|
| G1 | ported `InputEditTests` + `PassphrasePrivacyTests` on the primary path (`test_ported_inputs.py`), baseline `test_inputs`/`test_links` unchanged, CR mapping property test (400 random configs incl. Unicode ids, partial dicts, int/float mixes), name vectors, positions, follower guard/unmappable/probe-skip, informer 410 relist, CRD schema check with a structural validator | run inside the image; VAP expressions on a real API server (T0.3); `kubectl explain` |
| G2 | follower seed, CR -> `public_config` round trip, no writes on second pass / restart, Secret rv unchanged on restart | production-shaped `config.json`, mirror lag p50/p95, real SSA number-type behaviour (`15.0` -> `15`?) |
| G3 | mirror-mode parity matrix against two real baseline handlers (`test_parity_mirror.py`): 41 validation bodies, malformed requests, create/edit/toggle/delete quirks, link settings, import/apply error texts, xls+xlsx exports; shadow mismatch counter is 0 and a deliberately tampered cache raises it | busy input (recording started through the real gateway), 1,001-row import over the network |
| G4 | pass-through parity of the gateway with legacy for the GET and capture families (`PassThroughTests`), 502 on legacy down | latency (20 rps, added p95 <= 15 ms), real captures/records |
| G5 | primary registry vs baseline answers; 13-row xlsx -> apply -> xls import is all `unchanged`, no CR resourceVersion change on re-apply, exports equal across both formats; passphrase kept across export/import/apply | the real production export file, a real namespace, Secret resourceVersion on a real API server |
| G6 | canary scan (plain, URL-encoded, base64 x3) over HTTP responses, logs, `/metrics`, `/v1/sources*`, CRs, Leases, events, non-passphrase Secrets, journal; scanner positive controls | Traefik, legacy-core, nats-box capture, `--show-managed-fields`, events of a real cluster |
| G7 | fake bus: success, probe errors relayed, binary thumbnail with headers, single-flight (10 parallel -> 1 request), disabled-CR texts, no responders in < 100 ms, timeout and bus-down texts, `/v1/probe` 409/404, engine flip through the watch; `NatsBus` error mapping against a fake nats-py connection | the real NATS wire, `Si-Timeout-Ms` behaviour, NetworkPolicy block |
| G8 | fan-out with a real baseline legacy (rows deleted, counts summed with a stub owner), unknown id, owner down -> 502 partial and idempotent retry, legacy down -> 502 and no owner call, engine=probe + reset -> 501 | alarm-service as owner, NO_SIGNAL history |
| G9 | -- (1,000-row timings need the real API server) | everything |
| G10 | legacy down (503, no CR change, exports from cache, `/readyz` true), follower stopped (`pending`, export falls back to legacy after the stale age, convergence on restart), informer not synced -> `/readyz` 503 | pod-level restarts, API-server watch interruption |
| G11 | -- | rolling update and rollback |
| G12 | route sets rendered and checked: method split disjoint, forbidden claims absent, no duplicate `(type, path, method)` with any other chart that renders offline, `methodSplit=false` variant | real Traefik precedence |
| G13 | -- | UI pass |
| G14 | -- | AppArmor/OOM |

Also local: Role/RoleBinding invariants (nobody reads Secrets; gateway reads livesources only), follower pod spec (uid 0, drop ALL, PVC `readOnly`, `Recreate`), AppArmor toggles, HPA/PDB, env rendering without Helm float artifacts.

## 5. Not covered locally

- A real API server: server-side apply semantics (modelled in `tests/fake_kube.py`), the CRD's CEL rule `sourceId is immutable`, VAP evaluation, number types, watch/bookmark behaviour of the `kubernetes` client (`KubeApi` is the only untested class), RBAC. `KubeApi.apply_*` passes `_content_type="application/apply-patch+yaml"`: the first cluster run is its test.
- A real NATS server (no binary offline): `NatsBus` is tested against a fake connection; headers, no-responders status and `max_payload` need G7.
- The image build: `constraints.txt` pins the Kubernetes client chain as resolved on Python 3.15; the base image is Python 3.12.16. If a pin does not exist for 3.12 the Kaniko build says so at the first `pip install`.
- Real `ProcessWorker`s: inputs in the tests are disabled (the busy-input row error is covered with a stub worker in `test_import_blocks_busy_inputs_and_rolls_back_failed_save`; the real recording case is G3).
- Performance and load (G4, G9) and everything in G11-G14.

## 6. Findings (add to the plan)

- **F9**: a non-ASCII input id can be created and edited but never deleted or toggled through legacy-core: `DELETE` uses the raw undecoded path, the `/enabled` regex is ASCII, and `BaseHTTPRequestHandler` decodes the request line as latin-1. Production ids are ASCII. `/v1` toggles it (via save) and refuses the delete with a clear text.
- **F10**: `link_settings` checks `type(config.passphrase) is not str`: any in-process stand-in for a saved secret must be an exact `str` (see D5).
- **F11**: legacy's `save_stream` and `import_streams` mutate the manager's state before `_write_config` and do not roll back `save_stream`; the registry is immune because a manager lives for one request.
- **F12**: `ThreadingHTTPServer` with `protocol_version = "HTTP/1.1"` and an unread oversized body must set `close_connection` (done in both new handlers, as in ts-analysis).
- **F13**: `PUT`/`PATCH`/`OPTIONS` on the claimed gateway paths do not reach the new services (route methods); the handlers still proxy them to legacy-core so a route with fewer method matches stays safe.

## 7. Open questions for the main session

1. Design open questions 1-4 are unchanged (k3s secrets encryption, ts-analysis forwarding of `scope=stream`, deviations D1-D4, gateway as its own service). The defaults assumed here: no encryption change, ts-analysis unchanged, D1-D4 accepted, separate gateway.
2. D5, D6, D8, D10 are additional deviations; accepting them is assumed.
3. Gate G1 in the image: `tests/` of the baseline is copied to `baseline/tests` by `prepare-context.sh` but is not installed; the tester runs them with `PYTHONPATH=/opt/source-registry/baseline/src` or from the installed package as in the earlier cycles.
