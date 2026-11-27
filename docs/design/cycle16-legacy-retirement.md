# Cycle 16: legacy retirement and production cutover (design)

| | |
|---|---|
| Status | DESIGN, not started. Approved by the user to start; production reads and the DNS/URL switch still need a go-ahead at the time |
| Base | `main` at `8b62347` (release 1.4 manifest, BASELINE `59a07b5` = monolith 0.18.0) |
| Inputs read | `docs/migration-plan.md` (6.2, 9 cycle 16, 12), `docs/release-1.0.md`, `archive/cycles-0-25:docs/deployment-guide.md`, `archive/cycles-0-25:docs/quickstart-ecr.md`, `deploy/si-release.sh`, `deploy/release/release-1.4.env`, all charts (rendered with `helm template`), service code. Cluster: read-only `kubectl get`. ECR: read-only `describe-repositories`/`list-images`. Node: read-only `ls`/`df`/`sysctl`. Production 192.0.2.159: **not read** |
| Goals | (a) the app runs with no `legacy-core` and no `legacy-bridge`; (b) the cycle scaffolding leaves the main tree (kept in git history under a tag) |

## 0. Findings in one screen

1. **Nothing has a runtime need for legacy-core that cannot be removed with values or a small code change.** Each `/api/*` path the monolith serves (`src/streamscope/app.py`) has an owner route in some chart (checked with `helm template` of all 16 charts against the `app.py` dispatch list). The only behaviours that exist **only** in the monolith are F1 to F3 in section 1.3.
2. **The default install is still the strangler.** `deploy/si-release.sh:47-69` installs legacy-core and five bridges, routes OFF, source-registry in `mirror` mode, every CR `engine/record=legacy` with shadow probes. A legacy-free profile does not exist yet.
3. **media-ingest and report-service are not in the release.** They are missing from `si-release.sh` `TABLE` (`:47-69`), from `release-1.4.env` and from the deployment guide (0 mentions). Today their paths are served by legacy-core's catch-all route. Without legacy-core, upload servers, inbox, remote ingest and live reports would go away.
4. **Primary mode was never run in the application namespace.** In primary mode, source-registry writes `engine=probe` but never `streaminsight.io/record` (`services/source-registry/src/source_registry/crmap.py:247-253`). The operator then treats each source as `record=legacy` (`services/source-controller/src/source_controller/reconciler.py:187-193`) and runs every probe as a shadow (`podspec.py:163`, `PROBE_SHADOW=true`). Result: no source would be "recorded" by anyone.
5. **Most routes have never been ON together.** Only scte35-service's route was ever ON (plan cycle 8). Releases 1.2-1.4 were built but never deployed: "Nothing deployed to the cluster" (release-1.0.md, Release 1.3/1.4). Cycle 16 is therefore also the first cluster run of those images.
6. **`./src` cannot leave the tree.** Fifteen service images (and legacy-core) `pip install` the unmodified `streamscope` package from `git archive <BASELINE> pyproject.toml src tests`, and web-ui ships `src/streamscope/static`. `./src` is now the shared library and the UI source, not "the monolith".
7. **The cluster is empty of StreamInsight**, apart from 5 PVs created on 2026-11-25 03:08Z that are bound to `streaminsight-ingest` PVC names. One of them is `pv-legacy-core-data` (section 5).

## 1. Gap analysis: what still depends on legacy-core

Classes: **V** = removable now with values or flags only; **C** = needs a code change (service, size); **B** = blocked (needs a decision or another step first).

### 1.1 Runtime dependencies

| # | Dependency | Evidence | Class | Change for cycle 16 |
|---|---|---|---|---|
| D1 | legacy-core release, catch-all route `PathPrefix /` | `deploy/legacy-core/templates/httproute.yaml:16`; `si-release.sh:48` | V | not installed. Unknown paths then get the Gateway's 404 instead of legacy's 404 (acceptable) |
| D2 | 5 legacy-bridge releases (alarms, scte35, metrics, events, status) | `si-release.sh:56,58,60,66,67,71` | V | not installed. Their consumers are covered by D7-D12 |
| D3 | **record=legacy sources**: CR defaults `engine=legacy`, `record=legacy`; the operator's `shadowDefault: true` | `reconciler.py:187-193`; `deploy/source-controller/values.yaml:49`; `podspec.py:163` | **C** source-registry (S) + V | primary writer sets `streaminsight.io/record=probe` next to `engine=probe` (`crmap.py:247-253`, `writer.py:201-203`; new key `REG_PRIMARY_RECORD`, default `probe`); controller values `shadowDefault=false`. Existing CRs are flipped by annotation (3.3) |
| D4 | What probe-worker covers for a record=probe source | `probe-gateway/api.py:279-312` (capture, record start/stop, trigger arm/disarm, thumbnail, pidstats, `/v1/probe/*`); live history from the probe (`metrics-service/live.py:133-152`); KV `SOURCE_STATE` read by health and notification | none | complete for every monolith per-source command. Exception: F1 (reset counters) |
| D5 | **Auto-analysis after recording** | `probe-worker/commands.py:113-120` -> `clients.py:49-59` `POST ts-analysis /v1/analyses` (`PROBE_TS_ANALYSIS_URL`, default `config.py:72`); upload analysis `media-catalog values.yaml:48` `analyzeUrl` via the gateway | V | covered. `analyzeUrl` must resolve to ts-analysis: the ts-analysis route must be ON (the gateway URL otherwise hits nothing) |
| D6 | source-registry `mode: mirror`, follower mounts `legacy-core-data` read-only, writes forwarded to legacy | `deploy/source-registry/values.yaml:21-24,59-69` | V | `config.mode=primary`, `follower.enabled=false`, `rbac.write=true`, `config.legacyUrl=""` |
| D7 | probe-gateway: CR missing or `engine=legacy` -> proxy to legacy; unknown paths -> legacy; history default = legacyUrl | `probe-gateway/api.py:139-156,200-201,229-231,248-250,280-283,340-342`; `config.py:41-42`; values `:19,21` | **C** probe-gateway (S) | `legacyUrl=""` mode: missing CR -> `400 {"error":"unknown input"}` (legacy text), other unknown paths -> 404, never a proxy to an empty URL. `historyUrl` = metrics-service (values) |
| D8 | metrics-service: DB-down fallback and live slices from legacy | `deploy/metrics-service/values.yaml:37-40`; `live.py:139-152` (legacy branch only when the probe is not the record owner) | V | `legacyUrl=""`, `legacyFallback=false` (the code accepts an empty value, `config.py:93`) |
| D9 | alarm-service / scte35-service DB-down fallback | `alarm-service values.yaml:32-35`; `scte35-service values.yaml:23-28`; empty value accepted (`alarm config.py:66-68`, `scte35 config.py:67-69`) | V | `legacyUrl=""`, `legacyFallback=false` |
| D10 | Anti-entropy request-reply to the bridges (`si.v1.legacy.bridge.resync.*`) | `alarm values.yaml:39`, `metrics values.yaml:48`, `scte35 values.yaml:36`; `alarm-service/antientropy.py:37-41` (fails, warns, retries) | V | `antiEntropySeconds=0` on all three (`deployment-ingest.yaml:41`, `deployment-writer.yaml:41`). A gap-forced resync still logs one warning: cosmetic. Clean removal is part of the dead-code removal in 4.4 |
| D11 | alarm-service does not publish `si.v1.alarm.recorded` by default, so notification-service gets no alarms | `alarm-service values.yaml:42` `publishRecorded: false`; `si-release.sh:55` does not set it | V | `config.publishRecorded=true` (legacy-core sent its own notifications; nothing replaces it otherwise) |
| D12 | health-service: clean-database owner `legacy-core` (kind legacy); events go to the shadow subject; bridge KV heartbeat | `deploy/health-service/values.yaml:40,61-70`; `maintenance.py:117-129`; `config.py:29,165` | V | drop the legacy owner (the `_all` guard asks ts-analysis for running analyses itself, `maintenance.py:107-113`); `eventSubject: live` (or `POST /v1/health/settings`); `route` and `dbRoute` ON. Keep KV `SI_LEGACY_BRIDGE` until 4.4 (`HS_KV_BRIDGE` is read at start, `config.py:165`) |
| D13 | notification-service: per-source feed follows `record`; bridge heartbeat; UA version | `notification_service/feeds.py:3-7,122`; values `:44,49` | V | works when every CR is `record=probe`. Set `agentVersion` to the release version |
| D14 | **Merged analyses list** (`/api/analyses` merges legacy IDs below `idBase` 1,000,000 and forwards them) | `deploy/ts-analysis/values.yaml:37-39`; `ts-analysis/api.py:117-120,142-159`; `config.py:68-69` (empty = off) | V | `legacyUrl=""`. IDs start at 1,000,000; there are no legacy analyses (history is not migrated) |
| D15 | ts-analysis interim `DELETE /api/database` route (equal-specificity tie with health-service's dbRoute) | `ts-analysis values.yaml:113-114`; `health-service values.yaml:152-155` | V | `ts-analysis dbRoute=false`, `health-service dbRoute=true` |
| D16 | **legacy-core-data read-only mounts** | chart defaults `legacy.claimName: legacy-core-data`: `pq-service values.yaml:30-31`, `media-batch :26-27`, `media-inspector :26-27`, `ts-analysis :25-26`; source-registry follower `:66-67` | V (+ chart default) | `si-release.sh` already overrides these to `si-media` (`:50-54`). Change the chart defaults to `si-media` so a plain `helm install` cannot bind a non-existent PVC (chart patch, no code) |
| D17 | **si-media mounts** | media-catalog rw (`values.yaml:24-27`), probe pods (captures), the 4 batch services ro (D16), health-service ro (`values.yaml:84-86`), legacy-core `subPath pq` | none | si-media is the shared media volume, independent of legacy-core. The `si-media-init` Job stays; drop the comment "must finish before legacy-core" (`si-release.sh:12`, quickstart step c) |
| D18 | **media-catalog write-through, importer and delete delegation** | `_helpers.tpl:15-16` (`default` turns `legacyUrl: ""` back into the legacy URL); `legacy.py:166-183` importer, `:237-250` write-through; `api.py:422-442` `DELETE /api/capture` calls legacy-core to unlink | **C** media-catalog (S-M) | chart: render `CAT_LEGACY_URL` verbatim (empty = off). Code: with legacy off, `DELETE /api/capture` unlinks the file itself after `validate_deletable` + in-use check, as `library.delete` already does for `/api/library/file` (`api.py:411-413`). Importer and write-through already stop when the URL is empty |
| D19 | media-ingest (upload servers, remote ingest, inbox) | no legacy reference in `services/media-ingest/src`; route `/api/ingest`, `/api/upload-servers`, `/api/inbox` in its chart | **B** (release) | add to `si-release.sh` and the manifest (images `media-ingest`, `-sftp`, `-smb` `1.0.0-*` exist in ECR); db-init exists |
| D20 | report-service (`/api/reports*`) | no legacy runtime reference; route in its chart | **B** (release) | same as D19 |
| D21 | web-ui upstreams | `services/web-ui/nginx.conf:55-116` serves static files only (no `proxy_pass`); the 14 `exactPaths` (`values.yaml:37-51`) equal the 13 files of `src/streamscope/static` plus `/` | none | route ON. Its comment "legacy-core keeps everything else" becomes obsolete |
| D22 | Routes OFF by default for every service | `si-release.sh:49-65` `--set route.enabled=false` | V | the legacy-free profile installs with routes ON (there is no other upstream) |
| D23 | Platform: KV buckets `SI_LEGACY_BRIDGE`, `SOURCE_STATE_SHADOW`; install warning text | `deploy/platform/nats/streams.yaml:46-57`; `install.sh:74` | V (keep) | keep both buckets in 16 (D12/D13 read the first; shadow probes are optional). Edit the warning text in the cleanup commit |

### 1.2 Per-source commands not covered (sizes: S < 1 day, M 1-3 days of coder time)

| # | Gap | Evidence | Owner, size |
|---|---|---|---|
| G-a | `DELETE /api/database {scope: stream, reset_counters: true}` returns **501** for probe sources | `source-registry/fanout.py:6,50-51` | source-registry + source-controller, M: a restart annotation (`streaminsight.io/restart-at`) that the operator turns into a pod replacement; the registry waits for the new pod's KV entry and answers `counters_reset: true` |
| G-b | `DELETE /api/capture` unlink lives in legacy-core | D18 | media-catalog, S |
| G-c | Missing CR or unknown path -> proxy to legacy | D7 | probe-gateway, S |
| G-d | Primary mode never sets `record=probe` | D3 | source-registry, S |

### 1.3 Behaviour that exists only in the monolith

| # | Feature | Status after cycle 16 |
|---|---|---|
| F1 | "Clean input history" with **reset counters** (restarts the receiver) | gap G-a. Fallback without code: `kubectl delete pod` of the probe, then clean without reset |
| F2 | Physical delete of a capture file | gap G-b |
| F3 | History held only in the monolith's SQLite: analyses below 1,000,000, `capture_meta`, alarms, SCTE-35, metrics, host samples, events | **not migrated** (user decision, plan 6.2, 12.1). Users start with empty history. Media files stay on the production host |
| F4 | Lab-host packaging: systemd units `packaging/upload-servers/*`, `streamscope.service`, wheels | not needed in the cluster: media-ingest and its `-sftp`/`-smb` images replace them. Keep in the tree while the production host lives (4.2) |

## 2. Build-time dependence on `./src`

- Each `services/*/prepare-context.sh` that uses a baseline runs `git archive "$BASELINE" pyproject.toml src tests`. Examples: `services/ts-analysis/prepare-context.sh:13`, `services/media-ingest/prepare-context.sh:18` (no `tests`), and `services/web-ui/prepare-context.sh:15` (`src/streamscope/static` only). It reads **a commit, never the working tree**.
- The Dockerfiles `pip install ./baseline` (for example `services/ts-analysis/Dockerfile:9`). Baselines in use: `59a07b5` (legacy-core, web-ui, ts-analysis, probe-worker, pq-service, media-inspector, media-batch), `d8d1c6d` (alarm, catalog, ingest, metrics, notification, probe-gateway, report, scte35, registry), `a605732` (health-service).
- Services that need no `./src` at all: node-agent, source-controller, legacy-bridge, si-loadgen.

| Item | Needed to build released tags | Needed for future builds | Verdict |
|---|---|---|---|
| `src/streamscope/**` (incl. `static/`, `reporting/`) | no (read from commits) | **yes**: every feature fix lands in `src` and becomes a new BASELINE | **keep, unchanged** |
| `pyproject.toml` (root) | no | yes (`git archive ... pyproject.toml`) | keep |
| `tests/` at baseline (archived into every context) | no | yes for in-image test runs of the archived tree; nothing in the Dockerfiles imports `baseline/tests` | keep the kept tests (4.2); removing `tests/cycle0-15` from future baselines is harmless (grep: no `baseline/tests` reference in any Dockerfile) |
| `config.example.json` | legacy-core only (`services/legacy-core/prepare-context.sh:14`) | no | may go with legacy-core; keep while the production host lives (4.2, Q5) |
| `Dockerfile` (root, `python:3.12-slim` monolith image) | no reference anywhere | no | remove |
| `services/si-loadgen/{src,bin}` | only `services/probe-worker/prepare-context.sh:15-22` `--bench` | no (benchmark only) | remove together with the `--bench` branch and `Dockerfile.bench` (the dormant `PROBE_TEST_INPUTS` code in probe-worker stays; it needs no repo file) |

The archive tag (4.1) also protects the baselines: `d8d1c6d`, `a605732`, `59a07b5` and older stay reachable even if a branch is ever rewritten.

## 3. Cutover plan

### 3.1 Choice of path

| | Path A (recommended): legacy-free install, production is the parity reference | Path B: release 1.4 strangler install, then flip |
|---|---|---|
| What runs | the release 1.5 profile without legacy-core and bridges | legacy-core (staging copy of the production config) + bridges + shadow probes, flipped source by source, then legacy removed |
| Parity reference | production `/api/status` and `/api/alarms`, read over HTTP (read-only, go-ahead P2) | in-cluster legacy-core (the cycle 12 method) |
| Production reads | P1 (config), P2 (24 h comparison), P3 (final delta) | P1 (config for legacy-core), P3 |
| Cost | one install, one config import | two installs of everything, five extra releases, double receivers per input |
| Why | The probe runs the same analyser code as the production monolith (BASELINE `59a07b5` = 0.18.0). The cycle 12 shadow already proved probe vs legacy parity. Comparing with production directly gives the same answer with half the moving parts | Use it if the user does not want 24 h of production reads |

Note: PV `pv-legacy-core-data` (2026-11-25 03:08Z) suggests that a Path B install may already be in preparation. If so, section 3.3 is the flip procedure.

### 3.2 Path A steps (each has a rollback)

| # | Step | Who | Production read? | Rollback |
|---|---|---|---|---|
| 0 | Cycle 16a code merged (G-a..G-d, chart fixes D16/D18); release 1.5 images built (Kaniko); `release-1.5.env` + `si-release.sh` legacy-free profile (no legacy rows; adds media-ingest, report-service; D3, D6-D15, D22 values) | coder, deployer, main session | no | keep release 1.4 tags (immutable in ECR) |
| 1 | Platform (`deploy/platform/install.sh`), storage PVs/PVCs, `si-media` | main session | no | `helm uninstall` / delete namespaces (cluster only) |
| 2 | `si-release.sh install` (legacy-free) with **notification-service import OFF and no channels**; routes ON; smoke G1-G3 | deployer | no | `si-release.sh` uninstall; the cluster has no users yet |
| 3 | **P1: read the production configuration.** HTTP `GET /api/inputs/export?format=xlsx` (no passphrases, `spreadsheets.py:18`). Over SSH read-only `cat` of `/etc/streamscope/config.json` (passphrases, mode 0600) and of `<db dir>/notifications.json`. List `ingest.json`, `upload-servers.json`, `ftp.json`, `pq/.../templates.json` to count them (Q2). Files go to a 0600 scratch file and are never printed; they are deleted after step 4 | main session | **yes: fresh go-ahead** | none needed (read-only) |
| 4 | Import inputs: `POST /api/inputs/import` + `/api/inputs/apply` on source-registry (primary; same validator), then for each passphrase source `POST /api/streams` with the passphrase (the registry writes Secret `si-source-<id>`). CRs are created `engine=probe`, `record=probe`, `shadow=false` (D3). Probes start | deployer | no (uses the step 3 file) | `DELETE /api/streams/{id}` per input, or delete the CRs; production is untouched |
| 5 | **P2: parity window, 24 h.** A collector reads production `/api/status` every 60 s and `/api/alarms?since=` every hour, and compares them with the cluster's (criteria G4). Each SRT/RIST input gets one more receiver; the sources allow 10 (project memory) | tester (cluster) | **yes: fresh go-ahead** for the 24 h window | stop the collector; nothing to undo |
| 6 | **P3: delta check** just before the switch: re-read `config.json` and `notifications.json` and diff them against the cluster (ignoring revisions). Re-import if changed | main session | **yes: fresh go-ahead** | none |
| 7 | Import notification settings: Secret from the step 6 file, `import.enabled=true` (`values.yaml:107-110`); webhook URLs go to `si-notify-webhooks`; timezone and instance name come with the file | deployer | no | `helm upgrade --set import.enabled=false`, then delete the destinations via `/api/notifications` |
| 8 | **Switch the operator URL / DNS** from 192.0.2.159 to the Gateway | **user** | no | **user** points the URL / DNS back. Production never stopped |
| 9 | **User** turns notifications off on production (its own UI), or accepts duplicates. This is a production change, so we never make it | **user** | n/a | the user turns them back on |
| 10 | Watch 72 h (G4 criteria continue without production reads; G6-G8 live). Production stays as the rollback until the user retires it (plan 9, cycle 16) | tester | no | step 8 rollback |

Configuration only (plan 6.2): inputs, passphrases, notification settings. No captures, uploads, PQ files, capture metadata, analyses, metrics, alarms, SCTE-35, health history.

### 3.3 Flipping record=legacy sources to record=probe (Path B, or any CR still `engine=legacy`)

1. Precondition: each source has a shadow pod (`shadowDefault: true`) that has run 24 h, and the cycle 12 revised criteria pass (`archive/cycles-0-25:docs/cycle12-shadow-final.md` section 6). Gate details are in G4.
2. Per source, in batches of at most 4: `kubectl -n streaminsight-ingest annotate livesource <cr> streaminsight.io/engine=probe streaminsight.io/record=probe --overwrite`. `record=probe` makes the operator start the pod with `PROBE_SHADOW=false` (`podspec.py:163`). legacy-bridge-status skips the source within 10 s (`legacy_bridge/status.py:5-7`). Health and notification then select the probe entry (`selection.py:4-7`).
3. Per-flip gate, within 60 s: a fresh KV `SOURCE_STATE` entry (`engine_hint=probe`, `active`, not shadow); `/api/status` shows the probe; the bitrate is within the G4 tolerances of the last legacy value; captures work for that source.
   Rollback: `kubectl annotate ... engine=legacy record=legacy --overwrite`.
4. When all sources are flipped and have been stable for 1 h, upgrade source-registry to `mode=primary`, `follower.enabled=false`, `rbac.write=true`. Rollback: `mode=mirror` (the follower re-projects legacy's config).
5. Then, in this order: set values D7-D15, uninstall the five bridges, then the `legacy-core` route, then `legacy-core` itself. Rollback for each: `helm rollback` / reinstall from the release 1.4 manifest.

## 4. Repository cleanup proposal

### 4.1 Mechanics

1. Tag the current state: `git tag -a archive/cycles-0-25 8b62347 -m "Strangler-era tree: cycle designs, notes, gate scripts, legacy-core/legacy-bridge, si-loadgen"`, then push the tag.
2. Make one cleanup commit on `main` (main session only, because it touches shared files). Make it **after** the cycle 16 cluster gates pass, so the strangler charts remain available until the legacy-free install is proven.
3. Add a short "History" note to `README.md`: `git show archive/cycles-0-25:docs/<file>`. About 122 live files cite `docs/cycle*.md` in comments (count from grep); those links resolve through the tag, and rewriting them is not worth the churn.

### 4.2 Leaves the main tree vs stays

| Leaves (path) | Files | Check done |
|---|---|---|
| `services/legacy-core/`, `deploy/legacy-core/` | 2 + 8 | referenced only by `si-release.sh` rows (edited), docs, `deploy/legacy-core/values.yaml` itself |
| `services/legacy-bridge/`, `deploy/legacy-bridge/` | 40 + 8 | `services/metrics-service/tests/test_contract_files.py:74` already skips when absent |
| `services/si-loadgen/`, `deploy/si-loadgen/` | 41 + 27 | same commit: drop `--bench` from `services/probe-worker/prepare-context.sh:4-22` and `services/probe-worker/Dockerfile.bench` |
| `tests/cycle0` ... `tests/cycle15`, `tests/cycle14-fix` | ~620 | strangler/bridge/shadow gate scripts. Two live references to fix in the same commit: `services/source-controller/tests/test_podspec.py:16` loads `tests/cycle12/fixture/fixture.py` (it skips when missing, so **copy the fixture into `services/source-controller/tests/`** to keep the parity tests); `deploy/platform/install.sh:125` and `deploy/platform/README-storage.md:13` mention `tests/cycle0` (edit the text) |
| `docs/cycle*-*.md`, `docs/cycle10-events-config-*.json`, `archive/cycles-0-25:docs/containers-cycles19-23.md`, `docs/design/cycles18-23-open-questions.md` | 73 | `tests/cycle18/test_admin_page.py:301` reads `archive/cycles-0-25:docs/cycle18-implementation.md`: remove that assertion in the same commit |
| `docs/design/email-notification-open-questions.md`, `docs/design/email-notification-mockup.html` | 2 | not referenced by code. **Unsure:** `email-notification-design.md` documents a live feature. Recommended: remove (it is in the tag) |
| `Dockerfile` (root) | 1 | no reference |
| `deploy/release/release-1.4.env` rows `TAG_legacy_*` | - | superseded by `release-1.5.env`; keep the 1.4 file as is, for rollback to 1.4 |

| Stays | Why |
|---|---|
| `src/`, `pyproject.toml`, root `tests/test_*.py`, `tests/goldens`, `tests/ui-theme` | shared library + UI source + their tests (section 2) |
| `tests/cycle17` ... `tests/cycle26`, `tests/cycle25b` | **unit tests of `./src` features** (email, admin, telemetry, library/ingest, alignment, reports, cache, PES, MPTS). Two service suites import `tests/cycle22/synth.py` (`services/metrics-service/tests/test_report_rollup.py:26`, `services/report-service/tests/test_parity_monolith.py:38`), and `test_*_shots_committed` asserts that the PNGs are present. **Unsure:** renaming them to `tests/features/<name>` is a separate, optional commit (about 10 path references) |
| `services/*` and `deploy/*` of the 18 live releases (incl. media-ingest, report-service), `deploy/platform`, `deploy/site`, `deploy/kaniko`, `deploy/namespaces.yaml` | live charts and build helper |
| `deploy/si-release.sh`, `deploy/release/*.env`, `docs/release-1.0.md`, `archive/cycles-0-25:docs/deployment-guide.md`, `archive/cycles-0-25:docs/quickstart-ecr.md`, `deploy/README.md`, `docs/ui-theme.md` (read by `tests/cycle18/test_admin_page.py:298`), `docs/migration-plan.md` | release and operator docs. The guide (120 "legacy" mentions, section 5.7 legacy-core, 5.13 route switches) and `deploy/README.md` (132 "legacy", 25 `tests/cycle` mentions) **must be rewritten** for the legacy-free install in cycle 16, not deleted |
| `packaging/`, `streamscope.service`, `config.example.json` | the production host still runs from them until the user retires it (`tests/test_upload_servers.py` reads `packaging/upload-servers`) |

### 4.3 Verification of the cleanup commit (tester, local)

`grep -rn` for each removed path over `services deploy src tests README.md docs` returns only the history note. Every service suite passes (`cd services/<n> && PYTHONPATH=src python -m unittest discover -s tests -t .`), and the root suite passes. Every `prepare-context.sh` (default BASELINE) builds its context into scratch. `si-release.sh plan` renders. `helm lint` passes for each remaining chart.

### 4.4 Later (cycle 16d, optional, after the production host is retired)

Remove the dead legacy code paths in the services: `*/legacy.py` adapters, the source-registry mirror/follower, the probe-gateway fallback, health owner kind `legacy`, `kvBridge`, anti-entropy. Then remove the KV buckets `SI_LEGACY_BRIDGE` / `SOURCE_STATE_SHADOW` and the shadow mode. Each is a minor version with the N-1 rule (plan 4.4). This is not needed to run without the monolith.

## 5. Cluster cleanup list (read-only look on 2026-11-24/25; nothing deleted)

| Item | State found | Ours? | Proposal |
|---|---|---|---|
| Namespaces `streaminsight-*`, `si-c1*` scratch, `cnpg-system`, `keda` | **none exist** (`get ns`: only cert-manager, dcm, default, digitalcontentmanager-system, kube-*, vdcm-build, vdcm-monitor) | - | nothing to do |
| KV buckets (`_C10`, `_C15`, shadow), PostgreSQL scratch schemas, Jobs, CRs (`LiveSource`, `ProbeRollout`) | gone with the `streaminsight-data/-ingest` namespaces and the CRDs (no `streaminsight.io` CRD, no CNPG/KEDA/NATS CRD) | - | nothing to do |
| PriorityClass `si-probe`, VAP `si-source-secrets-guard`, Gateway `streaminsight`, StreamInsight ClusterRoles | none | - | nothing |
| PVs `pv-legacy-core-data` (`/tsanalyzer/legacy-core`), `pv-si-media`, `pv-media-batch-data`, `pv-media-inspector-cache`, `pv-pq-service-results`; StorageClasses `local-tsanalyzer`, `local-tsanalyzer-media` | **created 2026-11-25 03:08Z**, Available, claimRef `streaminsight-ingest/*`; the backing dirs on `/tsanalyzer` and `/tsanalyzer-media` (new LVs, 373 GB free each) are still empty | yes (claimRefs) | **in use by an install being prepared: do not touch.** With Path A, `pv-legacy-core-data` is not needed; delete it only after the main session confirms |
| Two default StorageClasses (`local-path` and `nfs` both "(default)") | regressed from plan 12.2 (k3s re-applies the `local-path` default) | platform | main session: remove the default annotation from `local-path` again, or set the k3s `--default-local-storage-path`/addon option. Not a deletion |
| Node labels `streaminsight.io/multicast=true`, `if-media=bond0`; `net.core.rmem_max=134217728`; kubelet `max-pods=250` | present | yes | **keep** (needed by multicast probes) |
| Node `/var/lib/rancher/k3s/storage` (old local-path PVC dirs of si-pg, NATS, legacy-core) | not readable as `rulianov` (permission denied) | likely ours | operator check with sudo: `ls` for `pvc-*_streaminsight-*` dirs; delete only those after confirmation |
| NFS share `192.0.2.38:/tsanalyzer` (class `nfs`, csi-driver-nfs) | not inspected (no mount on the node; read-only mount needed) | partly | operator check: remove `pvc-*` subdirs that belong to no PV. **Exclude `pvc-4afc4b05-c8a3-453e-906a-f3ff83f7c053`** (bound to `vdcm-monitor/vdcm-monitor-backup`, not ours) |
| ECR `streaminsight/*` (24 repos) | `legacy-core` 8 images, `legacy-bridge` 5, `si-loadgen` **0** (empty repo); others 1-8 images | yes | after the cutover gates: delete the empty `si-loadgen` repo. Keep `legacy-core`/`legacy-bridge` until the production host is retired (they are the Path B rollback), then delete (Q5). Superseded tags of live services: keep (immutable rollback) |
| traefik, traefik-crd, csi-driver-nfs, cert-manager | platform/third-party | not ours (cert-manager excluded) | none |

## 6. Tests and gates (cluster tester), risks, questions

### 6.1 Gates

| Gate | Pass condition |
|---|---|
| G1 legacy-free install | no Pod/Service/HTTPRoute/PVC/Helm release named `legacy-*`; no HTTPRoute with `PathPrefix /`; `kubectl get deploy,sts,ds -A -o json` has no env value containing `legacy-core.` (D7-D15 off) |
| G2 route coverage | a script requests every path of the `app.py` dispatch list and Appendix A (GET with harmless parameters; mutations only on scratch data) and asserts that a service answers (not the Gateway 404), for all 18 releases incl. media-ingest and report-service |
| G3 config import | CR count = production input count; every CR `engine=probe`, `record=probe`, Ready; passphrase Secrets exist for SRT/RIST inputs (values never printed); registry `GET /api/inputs/export` equals the production export row for row (volatile columns ignored) |
| G4 parity, 24 h | cycle 12 revised criteria (`archive/cycles-0-25:docs/cycle12-shadow-final.md` 6) against production: bitrate per source and hour within 0.5 %; multicast cc/tei/sync exact per hour; alarm code sets equal per (source, hour), counts `max(3, 2 %)` per hour and `max(3, 1 %)` per 24 h; SRT/RIST `dropped` 0 and `unique` within 0.01 %; probe restarts 0; KV age <= 2 s |
| G5 media | buffer capture, record start/stop, stop-trigger and in-use refusal work per probe class; auto-analysis returns ID >= 1,000,000 and appears in `/api/analyses`; `DELETE /api/capture` removes the file (G-b) and refuses while recording |
| G6 notifications | scratch release + mock webhook (cycle 10 method): alarm -> notification (needs `publishRecorded`), input-down from KV, health event on the live subject, email path to Mailpit; main release public settings equal production's after import |
| G7 health and maintenance | `/api/health` and `/api/status` keys equal the monolith's; clean-database `all` / `analysis` / `stream` incl. `reset_counters` (G-a); `deleted` keys cover the monolith's `tables` + report tables (`store.clean_database`) |
| G8 features | library, tus upload, upload servers (sftp/smb), inbox, PQ incl. MPTS, reports, inspector, alignment, cache card: one smoke each |
| G9 rollback drill | `helm rollback` of one service and a `ProbeRollout` rollback with no input outage > 10 s; documented URL/DNS revert |
| G10 no legacy traffic | 0 messages on `si.v1.legacy.>`; `antientropy_failures_total` flat; no `X-SI-Upstream: legacy-core` header |
| G11 cleanup commit | section 4.3 |

### 6.2 Risks

| Risk | Mitigation |
|---|---|
| First cluster run of the 1.2-1.4 images and of all routes ON together | G2 and G8 before any production read; fix forward in 16a |
| Duplicate notifications during the parallel window | import notifications only at step 7, and the user turns production's off at step 9 |
| One more receiver per SRT/RIST input during P2 | source limit is 10; the collector polls HTTP only |
| History reset visible to users (F3) | user decision; say so in the release note |
| Single node: PostgreSQL/NATS on local disk, sizing for about 100-120 sources (plan 6.4) | unchanged; 16 inputs today |
| Production reads need go-ahead three times | steps 3, 5, 6 are separate asks; the deployer stops and waits at each |
| Path A loses the in-cluster reference that cycle 12 used | G4 uses the same criteria against production; Path B stays available |

### 6.3 Questions for the user (each has a recommended default)

1. **Path:** A (legacy-free install, 24 h read-only comparison with production) or B (strangler install, then flip)? **Default A.**
2. **Configuration beyond inputs, passphrases and notifications** (remote ingest sources, upload-server accounts, PQ report templates, media-cache settings): no importer exists for these. **Default:** count them at P1, then re-enter them in the new UI after the switch.
3. **Notifications at the switch:** you turn production's notifications off when you switch the URL (step 9). **Default yes**; the alternative is accepting duplicates for a while.
4. **Repo cleanup scope:** remove `tests/cycle0-15` and all `docs/cycle*`, keep `tests/cycle17-26` (they test `./src`), tag `archive/cycles-0-25`. **Default yes.**
5. **When production is retired:** delete the ECR repos `legacy-core`, `legacy-bridge` and remove `packaging/`, `streamscope.service`, `config.example.json`. **Default:** only after you retire 192.0.2.159.
