# StreamInsight release 1.0: component manifest

State as deployed on the reference cluster (k3s, `tsanalyzer`) on **2026-11-15**. The Helm part was verified with `helm list -A` on that
day; the image tags are the ones the release table of the release manager lists. Digests are copied from the cycle deploy notes
(`git show archive/cycles-0-25:docs/cycle*-deploy-notes.md`, written when the image was built); a dash means no digest is recorded in the repository: read it from
ECR (`aws ecr describe-images --repository-name streaminsight/<service> --image-ids imageTag=<tag>`) before you publish the manifest.
The `<sha7>` suffix of a tag is a commit of this repository (`git show <sha7>`), the commit the image was built from.

Install with `docs/install-guide-k8s.md`; mirror exactly these tags (guide section 4.2).

## 1. Application releases

Registry prefix of all images: `123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/` (repository name = column Image).
"Chart" is the Helm chart version, "App" the chart `appVersion`.

| Helm release | Namespace | Chart | App | Image (repository: tag) | Digest | Flag |
|---|---|---|---|---|---|---|
| web-ui | streaminsight-staging | 0.2.0 | 1.1.0 | web-ui: 1.1.0-b9bad56 | sha256:e6f9cb4267e8508852f68b6056699b942ad4ca2ffffad182bce2ee24aeac8fc5 | UI icon and light/dark theme; 1.0.0-e8d8544 was the deployed 1.0 image |
| legacy-core | streaminsight-ingest | 0.1.0 | 0.14.1 | legacy-core: 0.14.1-b9bad56 | sha256:34e56a573388377a1f126c1bdad5bdf04970633e2640fed3fa4f1f50f23eec28 | monolith 0.14.1 = baseline `1eab3b9` + UI theme and icon; 0.14.0-1eab3b9 was the deployed 1.0 image |
| pq-service | streaminsight-ingest | 0.1.0 | 1.0.0 | pq-service: 1.0.0-123be05 | - | |
| media-batch | streaminsight-ingest | 0.1.0 | 1.0.0 | media-batch: 1.0.1-9449178 | - | **MISMATCH** (see 3) |
| media-inspector | streaminsight-ingest | 0.1.0 | 1.0.1 | media-inspector: 1.0.2-8465bcf | - | **MISMATCH** (see 3) |
| media-catalog | streaminsight-ingest | 0.1.0 | 1.1.0 | media-catalog: 1.1.0-a55ad0d | sha256:801b35b21ad5a7634dcc06d33be80cadf59833d945ab8c22ba073035bad497f5 | |
| ts-analysis | streaminsight-ingest | 0.2.1 | 1.2.0 | ts-analysis: 1.2.0-378807b | sha256:7a1e21db0f8be2328f51b7266b97026f6bde7bfaab36e98670ac43af0a4ff96a | |
| alarm-service | streaminsight-staging | 0.2.3 | 1.1.2 | alarm-service: 1.1.2-362b37d | - | |
| scte35-service | streaminsight-staging | 0.1.2 | 1.0.2 | scte35-service: 1.0.2-af4ae8c | sha256:65ae103a06c2d99341ed74946ccc7ce93892c35327787e652499da1a69c06b57 | |
| metrics-service | streaminsight-staging | 0.2.3 | 1.1.2 | metrics-service: 1.1.2-362b37d | - | |
| notification-service | streaminsight-staging | 0.1.3 | 1.0.3 | notification-service: 1.0.3-5527ae3 | sha256:2bc5b3647a38edc97106ddefdf803b28a810d1e244d7e33909fe80ae4bbfb349 | |
| legacy-bridge | streaminsight-ingest | 0.1.0 | 1.0.0 | legacy-bridge: 1.0.0-6ac7878 | - | alarms bridge, see 2 |
| legacy-bridge-scte35 | streaminsight-ingest | 0.2.1 | 1.1.1 | legacy-bridge: 1.1.1-33b9201 | sha256:f3a212c4a96ebea3c5ecaffe5390791473891ce662c389108fb1544597cb7415 | see 2 |
| legacy-bridge-metrics | streaminsight-ingest | 0.3.0 | 1.2.0 | legacy-bridge: 1.2.0-90965a9 | sha256:b122851c7aaaeb6516d4aac926e3d466cd91c96249c40b7306c1556c829adf77 | see 2 |
| legacy-bridge-events | streaminsight-ingest | 0.4.0 | 1.3.0 | legacy-bridge: 1.3.0-e4a44be | sha256:ff87abf48257e658c25b5526e02f18eb8b1a393b4b288d6ccdcb44ca1ffd97ef | see 2 |
| legacy-bridge-status | streaminsight-ingest | 0.4.0 | 1.3.0 | legacy-bridge: 1.3.0-e4a44be | sha256:ff87abf48257e658c25b5526e02f18eb8b1a393b4b288d6ccdcb44ca1ffd97ef | see 2 |
| source-registry | streaminsight-staging (API), streaminsight-ingest (follower) | 0.1.0 | 1.0.2 | source-registry: 1.0.2-d3772f8 | - | |
| probe-gateway | streaminsight-staging | 0.1.0 | 1.1.0 | probe-gateway: 1.1.0-a55ad0d | sha256:eedcbe44cc6ec32a3df5c1ee43191f9a0e6e5917d189a894298cd4d39dfba8ef | |
| probe-worker | streaminsight-ingest | 0.1.0 | 1.1.0 | probe-worker: 1.1.0-e077ac8 | sha256:e2a8ebabc082fbc57577f2ad2836d9ee906308b50ec9cf2fab631445bb9c5f2a | also the image of every probe pod (source-controller `probeImage`), see 3 |
| source-controller | streaminsight-staging | 0.1.0 | 1.0.5 | source-controller: 1.0.5-9cf1043 | sha256:84ffebf5a19ae2ba1c3e46cbc99ab5f04ced358f818dfdcdbc5edeb822d211d9 | **git HEAD differs** (see 3) |
| node-agent | streaminsight-ingest | 0.1.0 | 1.0.0 | node-agent: 1.0.0-378807b | sha256:0cc875c404dc5d9323cb57ce4100c1a6903cce0f9fccca8d495494653b61b4f8 | |
| health-service | streaminsight-ingest | 0.1.1 | 1.0.1 | health-service: 1.0.1-6cb7613 | sha256:e82546b95baab4cc8ad857e6c156375ec2123178c66ceba4ce6e6d281691e268 | |

Build base image (not a running workload): `si-media-base: 1.0.0`, digest
`sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f` (default `BASE_IMAGE` of 17 `services/*/Dockerfile`;
FFmpeg 9.0.2 with libvmaf, SRT 1.5.4, librist, ccextractor, tesseract). Not released: `si-loadgen` (cycle 14 benchmark tool,
`deploy/si-loadgen`), `deploy/kaniko` (build helper).

Objects that are not Helm releases but belong to the release: namespaces (`deploy/namespaces.yaml`), PriorityClass `si-probe`,
CRDs `livesources.streaminsight.io` and `proberollouts.streaminsight.io`, ValidatingAdmissionPolicy `si-source-secrets-guard`,
Gateway `streaminsight`, CNPG Cluster `si-pg`, PVC `si-media` and Job `si-media-init`, NATS streams and KV buckets (all of `deploy/platform`).

## 2. The five legacy-bridge releases and their four image tags

One chart (`deploy/legacy-bridge`), one image repository (`streaminsight/legacy-bridge`), five Helm releases, **four image tags and four
chart versions**. Each release was installed when its mode was added and was deliberately **not upgraded** afterwards, because each
cycle's rule was "do not touch the soaked bridge releases" (CHANGELOG `services/legacy-bridge/CHANGELOG.md`: 1.1.0, 1.2.0 and 1.3.0 state
that the earlier modes and envelopes are byte-for-byte unchanged). A later image is therefore a superset of an earlier one, but a single
tag for all five has never been run.

| Release | Mode (`config.tables`) | Values | Chart | Image tag | Why this tag |
|---|---|---|---|---|---|
| `legacy-bridge` | `alarms` | chart defaults, `nameOverride` empty (the Deployment selector is immutable) | 0.1.0 | 1.0.0-6ac7878 | cycle 7, the first bridge. Alarms release, kept on its soaked version |
| `legacy-bridge-scte35` | `scte35` | `--set nameOverride=legacy-bridge-scte35 --set config.tables=scte35 --set config.resyncSubject=si.v1.legacy.bridge.resync.scte35` | 0.2.1 | 1.1.1-33b9201 | cycle 8: 1.1.0 added the scte35 table spec, 1.1.1 is the F3 fix (lag metric) built in the cycle 8 fix round |
| `legacy-bridge-metrics` | `metrics,pid_metrics,srt_metrics` | `--set nameOverride=legacy-bridge-metrics --set 'config.tables=metrics\,pid_metrics\,srt_metrics' --set config.resyncSubject=si.v1.legacy.bridge.resync.metrics` | 0.3.0 | 1.2.0-90965a9 | cycle 9: 1.2.0 added the `ts`-tail mode |
| `legacy-bridge-events` | `events` | `-f deploy/legacy-bridge/values-events.yaml` | 0.4.0 | 1.3.0-e4a44be | cycle 10: 1.3.0 added the `events` table spec |
| `legacy-bridge-status` | `status` (no SQLite, no PVC) | `-f deploy/legacy-bridge/values-status.yaml` | 0.4.0 | 1.3.0-e4a44be | cycle 10: 1.3.0 added the `status` mode |

Reproducing chart versions 0.1.0, 0.2.1 and 0.3.0: git `HEAD` only carries chart 0.4.0 (app 1.3.0). The older chart versions are in
history (`git show 2728d38:deploy/legacy-bridge` = 0.1.0, `6f492ff` = 0.2.1, `d9923ea` = 0.3.0, `b5da41f` = 0.4.0). Chart 0.4.0
renders the alarms, scte35 and metrics releases the same way except labels and `BRIDGE_VERSION` (chart notes in
`deploy/legacy-bridge/values.yaml`), so a fresh install from HEAD may use chart 0.4.0 with each release's tag listed above (this
combination, and also all five on `1.3.0-e4a44be`, are **UNVERIFIED** on a clean cluster). Decision for the release manager: keep four tags
(proven on the reference cluster) or move all five to one tag (simpler, needs a soak).

## 3. Mismatches to reconcile (reported, not resolved)

| # | Where | Observation | Decide |
|---|---|---|---|
| M1 | media-batch | Helm chart `appVersion` 1.0.0, `services/media-batch/VERSION` 1.0.1, deployed image tag `1.0.1-9449178` (also `docs/migration-plan.md` cycle 3: image `media-batch:1.0.1-9449178`). The chart was not bumped when the image went 1.0.0 to 1.0.1 | which is right for the release label: bump `appVersion` to 1.0.1 (chart 0.1.1) or keep 1.0.0 |
| M2 | media-inspector | chart `appVersion` 1.0.1, `VERSION` 1.0.2, deployed image `1.0.2-8465bcf` (migration plan cycle 4 says 1.0.2) | same decision (chart 0.1.1, appVersion 1.0.2) |
| M3 | source-controller | the cluster runs chart 0.1.0 / app 1.0.5 (image `1.0.5-9cf1043`); git `HEAD` has chart **0.2.0 / app 1.1.0** (`VERSION` 1.1.0, cycle 14, `testInputs`, e2e metrics), never deployed. Chart 0.1.0 is commit `eb37b5b` | release 1.0 is 1.0.5: either tag that commit's chart as the release chart or deploy 1.1.0 and re-test (the guide installs by image tag and `probeImage`, so HEAD chart 0.2.0 with image 1.0.5 is also UNVERIFIED) |
| M4 | probe-worker | released chart 0.1.0 / app 1.1.0 / image `1.1.0-e077ac8`; git `HEAD` `services/probe-worker/VERSION` is **1.2.0** (cycle 14, not rolled out). Chart `HEAD` appVersion is still 1.1.0 | keep 1.1.0 for the release; do not rebuild probe-worker from HEAD |
| M5 | alarm-service, metrics-service | `archive/cycles-0-25:docs/deployment-guide.md` of 2026-11-14 listed `1.0.0-6ac7878` / `1.0.1-c6721b1`; the release table of 2026-11-15 is 1.1.2-362b37d for both (chart 0.2.3). The guide was updated to the release table here | none (resolved by this document) |
| M6 | legacy-bridge | five releases on four tags and four chart versions (section 2) | see section 2 |
| M7 | chart contents | the charts in this branch gained `imagePullSecrets` (default `[]`, rendering is byte-identical to before when unset) without a chart version bump, so chart `0.x.y` in the table above is not byte-identical to the chart that was deployed | bump all chart patch versions for the tag, or accept the additive change |
| M8 | image digests | most digests are missing in the repository | read them from ECR when freezing the manifest |
| M9 | alarm/metrics tags | the digest and the cycle notes for `1.1.2-362b37d` are not in the repository (the commit `362b37d` is: "docs: cycle14-fix-tg10 section 2b") | confirm the image was built from that commit |

## 4. Third-party components (versions on the reference cluster, 2026-11-15)

| Component | Helm release / chart | Namespace | Version | Used by StreamInsight |
|---|---|---|---|---|
| Traefik | `traefik`, chart traefik-40.1.5 (k3s bundled, configured by HelmChartConfig `deploy/platform/gateway/traefik-config.yaml`) | kube-system | Traefik 3.7.13 | yes, Gateway API controller (any conformant controller with HTTPRoute method matching works, UNVERIFIED) |
| cert-manager | chart v1.21.3 | cert-manager | v1.21.3 | **no**; only needed if you install the barman-cloud backup plugin (`deploy/platform/cnpg/backup/scheduledbackup.example.yaml`) |
| CloudNativePG | `cnpg`, chart cloudnative-pg 0.29.1 | cnpg-system | operator 1.30.1; PostgreSQL image `ghcr.io/cloudnative-pg/postgresql:17.7-standard-trixie` | yes |
| csi-driver-nfs | chart 4.13.6 | kube-system | 4.13.6 | only for the NFS RWX class; any RWX provisioner replaces it |
| KEDA | `keda`, chart 2.21.0 | keda | 2.21.0 | yes (ScaledJobs) |
| NATS | `nats`, chart 2.15.2 | streaminsight-data | server 2.15.2 (`nats:2.15.2-alpine`), nats-box 0.20.0 | yes |

Chart versions used by `deploy/platform/install.sh` are pinned in `deploy/platform/versions.env`.

## Release 1.0.1 (2026-11-16): UI icon and light/dark theme

Only two components changed compared with the 1.0 table above: `web-ui` 1.1.0 (chart 0.2.0) and `legacy-core` 0.14.1 (monolith source
`src/streamscope` 0.14.1). Both images were built by Kaniko from commit `b9bad56` and pushed to ECR with the tags
`web-ui:1.1.0-b9bad56` and `legacy-core:0.14.1-b9bad56`; the previous tags `1.0.0-e8d8544` and `0.14.0-1eab3b9` stay in ECR as the 1.0 images.
Every other row of the table is unchanged. Details: `docs/ui-theme.md`. The release was not deployed to the cluster (the cluster was empty
when the images were built); the production host was not changed.

The web-ui chart now lists the seven new static files in `route.exactPaths` (icons, manifest, `theme-init.js`); an upgrade with `--reuse-values`
from 1.0 would keep the old list, so pass the list or install fresh.

## Release 1.1 (2026-11-18): email notification channel (cycle 17)

Design: `docs/design/email-notification-design.md` (decisions in `docs/design/email-notification-open-questions.md`); code notes `docs/design/cycle17-stream-a.md` (monolith) and
`docs/design/cycle17-stream-b.md` (service). Email destinations: plain SMTP (25/465/587/2525/1025, STARTTLS default) and Microsoft Graph (Microsoft 365); no EWS,
no SMTP OAuth2, no IMAP. At most one email per minute per destination. Built by Kaniko from commit `d4a0425` (ECR 123456789012, us-east-1):

| Component | Chart | App | Image tag | Digest |
|---|---|---|---|---|
| web-ui | 0.2.0 | 1.2.0 | web-ui: 1.2.0-d4a0425 | sha256:3d83d10c281abfc7753c96737dbfb37394b847efec68894ef15d5116afbfea62 |
| legacy-core | 0.1.0 | 0.15.0 | legacy-core: 0.15.0-d4a0425 | sha256:b4ad5f65d6e6a4fda8355c7a4eb3dfcc45e1be80d02f78322e374a58491ad9b8 |
| notification-service | 0.2.0 | 1.1.0 | notification-service: 1.1.0-d4a0425 | sha256:e686a1597d58f777aa374584dd852f82b108bf53fd7626071770597ab86fa06a |

All other components are unchanged from the 1.0 table. Previous tags stay in ECR (web-ui 1.0.0-e8d8544 and 1.1.0-b9bad56; legacy-core 0.14.0-1eab3b9 and
0.14.1-b9bad56; notification-service 1.0.3-5527ae3).

**Rollback rule:** monolith 0.14.x and notification-service 1.0.x switch ALL notifications off when the settings contain an email destination. Remove the
email destinations (or restore `notifications.json`) before downgrading.

**Verification done:** offline tests (monolith 128 passed with the 12 UI tests skipped in the main run; service 199 passed); in-cluster smoke test of the three
images; legacy-core 0.15.0 sent a real multipart email to a Mailpit catcher (no Bcc header on the wire, password not in API or logs). Not run: the full
cluster gates (the platform was removed after release 1.0), notification-service against a database in the cluster, real Exchange or Microsoft 365, Outlook/Gmail
rendering.

**Lab monolith 192.0.2.159 upgraded 0.14.0 -> 0.15.0 on 2026-11-18 20:33 UTC** (user request): wheel `/tsanalyser/streaminsight-0150-release/streamscope-0.15.0-py3-none-any.whl`
(sha256 `e0e85f1a17eb13177f2c9b94f6fb085468d10703c92835534b8dc8449d32790e`), backup `/tsanalyser/backups/streamscope-before-0.15.0-20261118T203325Z/`.
After restart: service active, 16 of 16 streams running (same as before), Telegram destination and its rule intact, new UI files served, and an unsaved test email
(through a temporary SSH tunnel to Mailpit, since removed) was accepted and arrived with the right time zone (EST). No email destination was saved on the lab.
Rollback: restore `notifications.json` if an email destination was added, `pip install --no-deps --no-index --force-reinstall
/tsanalyser/streaminsight-0140-release/streamscope-0.14.0-py3-none-any.whl`, restart.

## Release 1.2 (2026-11-22): cycles 18-23

Built by Kaniko from commit `f814381` (ECR 123456789012, us-east-1, immutable tags `<version>-f814381`). BASELINE `d8d1c6d` (monolith 0.16.0) for every service except web-ui and legacy-core, which use BASELINE `7a24218` (monolith 0.16.2). legacy-core uses base `si-media-base@sha256:653a128dab9ab4ae03720ebacd779716ae8d8dbb239c21f32fc88123f835382f`.

| Component | Chart | App | Image tag | Digest |
|---|---|---|---|---|
| alarm-service | 0.3.0 | 1.2.0 | alarm-service: 1.2.0-f814381 | sha256:7b4e45e49151264db89c2a3d62b2758a2b45b8fd67f2181e52ec1a13f22dcaa9 |
| health-service | 0.2.0 | 1.1.0 | health-service: 1.1.0-f814381 | sha256:696e028779e400bcfbf58364b87ce587aa81cacc34d45ec799c425abf17eb3af |
| legacy-bridge | 0.5.0 | 1.4.0 | legacy-bridge: 1.4.0-f814381 | sha256:48c17a9521bc14e4fe204537cf8b89388f3e049fd4d0de9bcb21d1d11880926f |
| legacy-core | 0.1.1 | 0.16.2 | legacy-core: 0.16.2-f814381 | sha256:4cc3cc2b72f0cc335ba14b217c83bb68ae67eab4ece46e78af2592939dd22278 |
| media-batch | 0.2.0 | 1.1.0 | media-batch: 1.1.0-f814381 | sha256:a37ba035d6f83ce2aec5a5548ea0d905f9bc850bc39a9557e3181061a946ab58 |
| media-catalog | 0.2.0 | 1.2.0 | media-catalog: 1.2.0-f814381 | sha256:b90ebbe9ea84b5996d495e55a42555b65b1b1d6c9288b735dea19e31f6c4c52d |
| media-ingest | 0.1.0 | 1.0.0 | media-ingest: 1.0.0-f814381 | sha256:37def637158e2f86cd8cfba7f6a1bc44e8aed1b1b4b259daff9cc8c7457289b0 |
| media-inspector | 0.2.0 | 1.1.0 | media-inspector: 1.1.0-f814381 | sha256:e4b8ef5444a85d5b89f79fcbdfddad6bba4245a2b877d2e96f44077023236f0e |
| metrics-service | 0.3.0 | 1.2.0 | metrics-service: 1.2.0-f814381 | sha256:d530b0923bb28278c452a8b80c25614fd6d11cca0b5f242304cb22875487d4b3 |
| notification-service | 0.3.0 | 1.2.0 | notification-service: 1.2.0-f814381 | sha256:eb3680e83a734361598196b82b64e017489f18b671d9291684b555c2273e8cbf |
| pq-service | 0.2.0 | 1.1.0 | pq-service: 1.1.0-f814381 | sha256:d605b5f89cc3b00d825a44a10ccab0839c1bb2082e66e6353c12ca4957bef442 |
| probe-gateway | 0.2.0 | 1.2.0 | probe-gateway: 1.2.0-f814381 | sha256:d6de99251b9afc30f78ed72ad04b18296e3f88d1c30b4416869c48f780c21ba0 |
| probe-worker | 0.2.0 | 1.3.0 | probe-worker: 1.3.0-f814381 | sha256:d684f13dcb4767430b001e990c39f48b45d7b2d867aca8b8896451b12275cc62 |
| report-service | 0.1.0 | 1.0.0 | report-service: 1.0.0-f814381 | sha256:22d420e0a7c297be3dca456db1ac8d3ddb26a02eaf0cffa25fd3acd79a670704 |
| scte35-service | 0.2.0 | 1.1.0 | scte35-service: 1.1.0-f814381 | sha256:ca671569174cb6b4b49a82d0aebbf5fd397ce17a13a40d51b5e8edc59af1dd18 |
| source-registry | 0.2.0 | 1.1.0 | source-registry: 1.1.0-f814381 | sha256:f654ccf3d46147eef657687af1e391c0bfab287e22d67c82b0562cd6ba3c2671 |
| ts-analysis | 0.3.0 | 1.3.0 | ts-analysis: 1.3.0-f814381 | sha256:5c9d88a59b8a02034a937114c5e51854952c8e2c6e704a58637ca31136c545b0 |
| web-ui | 0.2.1 | 1.3.0 | web-ui: 1.3.0-f814381 | sha256:535439a7fb673902273dba963d7a7132953f154e10ebaa84c24a8793e9c4aaca |

### Patch builds (2026-11-22)

Built by Kaniko from commit `7d187c7` (tags `<version>-7d187c7`), BASELINE `d8d1c6d`, base `si-media-base@sha256:653a128d...`. The two upload-server images use `debian:bookworm-slim@sha256:734a72b3d6142a71993b4bc580ca01d8ca687f77a2c422d96a961d3376b179bc`. In-image `python -m unittest discover -s tests -t .`: all pass (env-only signal tests skip) except notification-service 1.2.1 (two failures, see below).

| Component | Chart | App | Image tag | Digest |
|---|---|---|---|---|
| ts-analysis | 0.3.1 | 1.3.1 | ts-analysis: 1.3.1-7d187c7 | sha256:1264d49d2d264e36a1b5f45c7804a88240a7b46d06a3c5c4af83b021a8f7f2ab |
| media-batch | 0.2.1 | 1.1.1 | media-batch: 1.1.1-7d187c7 | sha256:df3fda1364b1c3cd4ef92ed8f6cc4a4df6bff8f3736f9158c657a63d9d44ffda |
| health-service | 0.2.1 | 1.1.1 | health-service: 1.1.1-7d187c7 | sha256:42721d9f7195a4c6639489125920bb91da9d1be846559097494d5c4410c7bfef |
| media-inspector | 0.2.1 | 1.1.1 | media-inspector: 1.1.1-7d187c7 | sha256:4ac311a30befb919e59e136a0f0720c1d991d5c93897527726e63455e4fc3d29 |
| notification-service | 0.3.1 | 1.2.1 | notification-service: 1.2.1-7d187c7 | sha256:d459420ed2ce2cc59a5e492e9d44a0535dcca0aa5e91edb98d93ec7ca11710fa |
| pq-service | 0.2.1 | 1.1.1 | pq-service: 1.1.1-7d187c7 | sha256:61179407981fd593222acd2d8af0e406a16daaf64bf3eae8e48904f6c804e4fd |
| probe-worker | 0.2.1 | 1.3.1 | probe-worker: 1.3.1-7d187c7 | sha256:da76d491205a15b9c4fabc795fe8a91d7048472946df1e313d3d0621e296d87d |
| media-ingest-sftp | (media-ingest 0.1.0) | 1.0.0 | media-ingest-sftp: 1.0.0-7d187c7 | sha256:36cebd6bc64fd426be75c7cde0a031b4111d93e3b85e439f931e2bd4068aafa2 |
| media-ingest-smb | (media-ingest 0.1.0) | 1.0.0 | media-ingest-smb: 1.0.0-7d187c7 | sha256:090c009f18689d39cb39f6fc1475af2e26e0c5d3fb1ca2d025a637690daaf340 |

Known issue in notification-service 1.2.1-7d187c7 (not fixed here, code/Dockerfile): `api/openapi.yaml` still says `info.version: 1.2.0` (test_contracts fails against VERSION 1.2.1), and the Dockerfile does not copy `tools/`, so `tests/test_vendored.py::test_the_generator_reproduces_the_file` errors in the image (health-service copies `tools`). Neither affects runtime.

## Release 1.3 (2026-11-23): media-cache cleaning (cycle 24), capture-trigger stop/disarm fixes, inspector indexing status

Lab monolith: 0.17.0 (2026-11-22 21:12 UTC), 0.17.1 (05:15 UTC), 0.17.2 (05:30 UTC), 0.17.3 (06:29 UTC); backups in `/tsanalyser/backups/streamscope-before-0.17.{0,1,2,3}-*`.
Kaniko builds, base `si-media-base@sha256:653a128d...` (pass `--build-arg BASE_IMAGE=...si-media-base@sha256:653a128d...` for legacy-core:
its default `si-media-base:latest` is pulled from Docker Hub and fails). Nothing deployed to the cluster.

| Component | Chart | App | Image tag | Digest | In-image tests |
|---|---|---|---|---|---|
| legacy-core | 0.1.5 | 0.17.3 | legacy-core: 0.17.3-c7a9cbc | sha256:03fa888494348d3fb03c9469e86abf53378c4f70ba377efca68cf87e9cd99028 | see note |
| web-ui | 0.2.4 | 1.4.2 | web-ui: 1.4.2-c7a9cbc | sha256:6422b7b7e70333938ce068d6bb907d6447cbeca10a9882806510339352322f33 | nginx -t OK |
| probe-worker | 0.2.3 | 1.3.3 | probe-worker: 1.3.3-c7a9cbc | sha256:e6e422d139fd6de1405412282047fc3864a7c9016bcedaec4ef2b57d02e2c7a9 | 151 pass, 2 skip |
| media-inspector | 0.3.0 | 1.2.0 | media-inspector: 1.2.0-bf11292 | sha256:6a958000de175460675a59ee83e0fc8fd72df92dec484bd943597e9e66416b72 | 84 pass, 10 skip |
| media-batch | 0.3.0 | 1.2.0 | media-batch: 1.2.0-bf11292 | sha256:5eb028bad8f0bb8edb0a74a65a0a8b6ae167aaaf6e5c5134eb6b95b2e2cf1d1a | 61 pass, 6 skip |
| pq-service | 0.3.0 | 1.2.0 | pq-service: 1.2.0-bf11292 | sha256:1531bdac4b5c36a3ef3df899427f83555c3174fe0dfbf1b070f37a3d7d5c1c35 | 60 pass, 29 skip |
| health-service | 0.3.0 | 1.2.0 | health-service: 1.2.0-bf11292 | sha256:d30b7fb7e2e3faa7e2b9a49d6f1b0e33c994ae8712295c8176f8dabbf1a61660 | 111 pass, 63 skip |
| notification-service | 0.3.2 | 1.2.2 | notification-service: 1.2.2-bf11292 | sha256:6bda9e1c84bf36a4f009797cb64c6dcc1f899592689560936f333d061c6eb6c4 | 53 pass, 154 skip |

Superseded, kept in ECR: legacy-core 0.17.0-bf11292, 0.17.2-e12a41f (sha256:29456160...); web-ui 1.4.0-bf11292, 1.4.1-e12a41f (sha256:1d09e4a5...); probe-worker 1.3.2-e12a41f (sha256:bd52ed53...).
Skips are PostgreSQL-scratch tests (no `*_TEST_DB_URL` in the pod) and signal tests under AppArmor.

legacy-core note: the image runs the whole monolith test tree, which includes tests that need repo files not in the image
(`services/`, `docs/`, `packaging/`), signals (AppArmor), or `mount`; identical failure set in 0.17.0 and 0.17.2. Real items:
`test_inputs` brand assertion was stale (fixed in the tree after e12a41f, test only); `cycle22.test_rollup.test_lock_held_briefly`
is timing-sensitive on a busy node (0.34 s vs 0.05 s).

## Release 1.4 (2026-11-24): PES timing table (cycle 25), PQ MPTS service/PID selection (cycle 26)

Lab monolith: 0.18.0 (2026-11-24 ~06:40 UTC); backup `/tsanalyser/backups/streamscope-before-0.18.0-*` (config.json, pip freeze); release dir `/tsanalyser/streaminsight-0180-release/` (wheel sha256 79c5b897...). Rollback: reinstall `/tsanalyser/streaminsight-0173-release/streamscope-0.17.3-py3-none-any.whl`.
Designs: `docs/design/cycle25-pts-dts-analysis.md`, `docs/design/cycle26-pq-mpts.md`; implementation notes `archive/cycles-0-25:docs/cycle25-implementation.md`, `archive/cycles-0-25:docs/cycle26-implementation.md`. BASELINE 59a07b5 for all seven services below
(ts-analysis moved from d8d1c6d, so cluster analyses now use analyzer_version 6). Kaniko builds as in Release 1.3 (legacy-core needs the `BASE_IMAGE` build arg). Nothing deployed to the cluster; cluster test T12 of cycle 26 not run.

| Component | Chart | App | Image tag | Digest | In-image tests |
|---|---|---|---|---|---|
| legacy-core | 0.1.6 | 0.18.0 | legacy-core: 0.18.0-59a07b5 | sha256:58847669edf188b59a4b4adfca6c06bbe43d404a37c26de893f7de4155df9591 | 746 pass, 31 env-only failures (see Release 1.3 note) |
| web-ui | 0.2.5 | 1.5.0 | web-ui: 1.5.0-59a07b5 | sha256:708efce78c457a409cfa9dd4b5b670da5573579201e62cd13dd5acae10bb4a73 | nginx -t OK |
| ts-analysis | 0.4.0 | 1.4.0 | ts-analysis: 1.4.0-59a07b5 | sha256:f97ddfedba4f3e1491f9fd2d05ae42fdb24be9c3b4696fca8ed6fff11453a0bc | 107 pass, 7 skip |
| probe-worker | 0.2.4 | 1.3.4 | probe-worker: 1.3.4-59a07b5 | sha256:5a9a8fa6ac3b38573157bc75de493fc10f8f848b8ede40aa08144bb89dbf80fb | 151 pass, 2 skip |
| pq-service | 0.4.0 | 1.3.0 | pq-service: 1.3.0-59a07b5 | sha256:671a3fc18a062657de54f9f0f2353a12e840da0fabff0995c65cc5ba57e2ba22 | 68 pass, 25 skip |
| media-inspector | 0.4.0 | 1.3.0 | media-inspector: 1.3.0-59a07b5 | sha256:db937319bff8f2365c921578c80bdf5cff3496891e1e12651f792946fd7befbf | 88 pass, 9 skip |
| media-batch | 0.3.1 | 1.2.1 | media-batch: 1.2.1-59a07b5 | sha256:a0af38455287170cac13182e5c0fda3e98ee8009535e319216941fa43be00e35 | 66 pass, 3 skip |

Not rebuilt (unchanged baseline code): health-service 1.2.0-bf11292, notification-service 1.2.2-bf11292. Previous images stay in ECR for rollback (tags are immutable).
Notes: the TS frame cache key gains `map-pid` (frames re-decode once after the upgrade); offline analyses report `analyzer_version` 6 (decode-lead checks use the interpolated STC);
new endpoint `GET /api/analysis/{id}/pes-table?pid=`; `/api/pq/probe` gains `programs`/`mpts`/`pid`; `POST /api/pq/jobs` sides accept `program`, `video_pid`, `audio_pid`.
Lab test file `uploads/test-mpts-2svc.ts` (2 services, made with ffmpeg from existing uploads) is for MPTS checks.

## Release 1.5 (2026-11-25): cycle 16a, legacy-free profile (not deployed yet)

Built with Kaniko from commit 9c7ae90, baseline 59a07b5. In-image check is the import smoke test only (these Dockerfiles run no pytest); unit tests ran locally (source-registry 103, probe-gateway 49, source-controller 167 with 1 import error on Python 3.14 in `test_podspec.py` that also fails without the change, media-catalog 114 with the pin repinned afterwards).

| Release | Chart | App | Image tag | Digest |
|---|---|---|---|---|
| source-registry | 0.3.0 | 1.2.0 | source-registry: 1.2.0-59a07b5 | sha256:8c6b472384061381d430572681425c3bee93ed5047d09dafa42d7465c7f88e11 |
| source-controller | 0.3.0 | 1.2.0 | source-controller: 1.2.0-59a07b5 | sha256:17d82e02dfac421a16541eb7f23f8ed032c417f0170aa7c5cd9b5ea156e8df0a |
| probe-gateway | 0.3.0 | 1.3.0 | probe-gateway: 1.3.0-59a07b5 | sha256:4a0608b08f9c72d7703320643c1135a93cb4344b47543da0818be422698f7fab |
| media-catalog | 0.3.0 | 1.3.0 | media-catalog: 1.3.0-59a07b5 | sha256:4f9317f9524e5a51a4841bae3687937f6c86bf57d077daa0c7a8d3c9988c8584 |

Install: `PROFILE=legacy-free deploy/si-release.sh install` (manifest `deploy/release/release-1.5.env`; no legacy-core, no bridges, routes on, source-registry primary, media-ingest and report-service included). Design: `docs/design/cycle16-legacy-retirement.md`. Requires the CRD change in `deploy/source-registry/platform/livesources-crd.yaml` (status.restartHandledAt) to be applied by the platform step. Not run against a cluster yet.

## Release 1.6 (2026-11-25): cycles 27-28 (file visibility, PQ time estimate), on the legacy-free install

Cycle 27 (built and deployed 2026-11-25 from da42cbd, BASELINE 75a61ce = monolith 0.19.0): MPEG-TS recognised by content (`streamscope.tsdetect`), PQ references/outputs listed in the TS Analyzer, non-TS refused by the analyzer with a 400, monolith `DELETE /api/capture` runs the PQ in-use check.

| Release | Chart | App | Image tag | Digest |
|---|---|---|---|---|
| ts-analysis | 0.4.1 | 1.4.1 | ts-analysis: 1.4.1-75a61ce | sha256:be04ea7416bce5d5c8d21f2f882593d32047ed8af801b4732d4dda87cada9458 |
| media-catalog | 0.3.1 | 1.3.1 | media-catalog: 1.3.1-75a61ce | sha256:0e84b9247df83b309451164e1a6857bdb4294a3d60e08df86951c5f4b07bb0d4 |
| media-batch | 0.3.2 | 1.2.2 | media-batch: 1.2.2-75a61ce | sha256:da402f3fd525be22c4fc21636bca0618dff6fc78204629cc84e02871f775bf71 |
| media-inspector | 0.4.1 | 1.3.1 | media-inspector: 1.3.1-75a61ce | sha256:d2ef1d0a8c6730922b01ab513903b8413706d1abc88550ad689bff6f7f4708ac |
| web-ui | 0.2.6 | 1.6.0 | web-ui: 1.6.0-75a61ce | sha256:5274b1b3b1dda75a842e8da3106f0686384fb3b1632d25ef32470fd75ebdfc3e |

Rollback (helm revisions before this upgrade): ts-analysis 1, media-catalog 2, media-batch 1, media-inspector 1, web-ui 1. Smoke: `/api/files`, `/api/pq/files`, `/api/analyses` byte-identical; `/api/library?kind=ts` lists the two PQ `.ts` files (0 before).

Cycle 28 (PQ time estimate, BASELINE c9f48f5 = monolith 0.20.0, built from cfd13d2) and cycle 29 (Video Inspector auto-align frame-rate fix, BASELINE c60947d = monolith 0.20.1, built from a862853), deployed 2026-11-25:

| Release | Chart | App | Image tag | Digest | Previous (helm revision) |
|---|---|---|---|---|---|
| web-ui | 0.2.7 | 1.7.0 | web-ui: 1.7.0-c9f48f5 | sha256:1cc280077530ed98b68090217198002707ea37dace70548a3844927a03d23ecb | rev 2 (1.6.0-75a61ce) |
| pq-service | 0.4.1 | 1.4.0 | pq-service: 1.4.0-c9f48f5 | sha256:0009e1b99864c133d598d806444e9c243e2075bf3407f487a0ed379af0a1191e | rev 2 (1.3.0-59a07b5) |
| media-batch | 0.3.3 | 1.2.3 | media-batch: 1.2.3-c60947d | sha256:84ea8571273fb3d12b3fa40b7abf9bc9f27d825c9f8b5a57569301358050ed44 | rev 2 (1.2.2-75a61ce) |

pq-worker memory: requests 6Gi, limit 16Gi (chart default since cycle 28; 4k extended jobs peak near 9 GiB; 5 GiB was OOM-killed). Verified: the Studio Title pair (job 1795588757) completed in 4,544 s; Video Inspector auto-align on the same two 60000/1001 files returns fps 59.94006, offset -12, reliable.

Cycle 29 follow-up (2026-11-25): ts-analysis 1.4.2 (chart 0.4.2), tag `ts-analysis: 1.4.2-75a61ce`, sha256:88c15cf3c2c12b11a7099ac8856b51dd00e5e2b179aa87cbe780eee35c85cc2e (built from 609e073; previous helm revision 2 = 1.4.1-75a61ce). Analyses of PQ files now carry their library title/description. Root cause of the empty `capture` was also the chart default `config.filesUrl` (Traefik answers 404 without the Gateway hostname); the default is now `http://media-catalog-api.streaminsight-ingest.svc/api/files` (release revision 4 carries it via --set). Verified: analyses 1000000/1000001 return "Studio Title source v3" / "Studio Title output v3".

## Release 1.7 (cycle 30: multi-stream capture, deployed on the lab cluster 2026-11-25)

Monolith 0.21.1 (cycle 30 core 0.21.0 + cycle 31 Docker hooks). Images (ECR, immutable tags; Kaniko from a clean checkout of 9e33a3a):

| Service | Tag | Digest |
|---|---|---|
| media-catalog 1.4.0 (chart 0.3.2) | `1.4.0-75a61ce` | sha256:ee3874798af3e466d65d452bb5569b2442012ebeffc749c52ed25fca1a91b309 |
| probe-worker 1.4.0 (chart 0.2.5) | `1.4.0-1ba9971` | sha256:3611a20df2ea78a3de3a6fc1a2e796b0255809e5406251a7a032eb8ca6e65431 |
| probe-gateway 1.4.0 (chart 0.3.1) | `1.4.0-1ba9971` | sha256:e4a1f770f420466b6b383fb84cc669c750743329654a727d993f0aea7a915a99 |
| web-ui 1.8.0 (chart 0.2.8) | `1.8.0-d9634f7` | sha256:5b0bbce92eb719b4ff9f4d3e1cc895fdf8b223139069af06ff99480529312430 |

Deploy order media-catalog, probe-worker, probe-gateway, web-ui. Probes are bare pods owned by source-controller: after the probe-worker upgrade set source-controller `probeImage` to the new tag (si-release.sh does this from `TAG_probe_worker`); upgrading restarts all probe pods (about 95 s paced). Upgrade the monolith of production 192.0.2.159 separately (not part of this cycle). Known limitation: `origin.group.clock_offset_ms` is stored as 0.0 (the gateway does not pass it to the probe).

## Release 1.8 (cycle 32: upload redesign, cycle 30 fixes; deployed on the lab cluster 2026-11-26)

Monolith 0.22.0. Images (ECR, Kaniko from a clean checkout of 3016799):

| Service | Tag | Digest |
|---|---|---|
| media-catalog 1.5.0 (chart 0.3.4) | `1.5.0-ae0f650` | sha256:63ab870183554c0b416d459317f33cf5e4b33632da2c5e4ad6f716787b962f76 |
| probe-gateway 1.4.1 (chart 0.3.2) | `1.4.1-1ba9971` | sha256:4e96872cafb150c6922b6164301ed43364623c8495fc36390a015e5b4f666947 |
| web-ui 1.9.0 (chart 0.2.9) | `1.9.0-ae0f650` | sha256:8cc0e6ca947f3be8bfb67d043f9115d612e12d9bd051e9496131d913a66c19a9 |

Fix found in the deploy test: media-catalog `config.analyzeUrl` defaulted to the Traefik service URL, which returns 404 without a Host header, so no analysis started after an upload. The chart default is now `http://ts-analysis-api.streaminsight-ingest.svc.cluster.local/api/analyze` (chart 0.3.4, helm revision 6). Note: `/api/files` stays an extension-based legacy listing; the UI lists files from `/api/library` (content based).

Release 1.8 follow-up (2026-11-26): web-ui 1.9.1 (chart 0.2.10, monolith 0.22.1 static UI), `1.9.1-c689345`, digest sha256:d43331639190bf6020661bae221498613cab55f527c5c1a6c1d98debea91a5d9; helm revision 6 (rollback: `helm rollback web-ui 5 -n streaminsight-staging`). 375 px overflow fixed on TS Analyzer; clearer non-TS upload choice; master/encode help line; "Resuming..." label.

Release 1.8 follow-up 2 (2026-11-26): web-ui 1.9.2 (chart 0.2.11, monolith 0.22.2 static UI), `1.9.2-34c64c1`, digest sha256:816d184bedff72dc44593774f21709a807630b9a480df4e31c85531956377e59; helm revision 7 (rollback: `helm rollback web-ui 6 -n streaminsight-staging`). Overview previews rotate through all eligible inputs (the refresh used to serve only the first four). Lab and production monoliths (0.18.0) not updated.

Release 1.8 follow-up 3 (2026-11-26, user request): the cycle 32 upload redesign UI is reverted (commits a46e437, a133c78) to the 1.8 pattern: choose the file, a details dialog (name, ID, description, role, tags) opens, and the upload starts on Upload / Upload and analyze. Kept: group capture, the overview preview rotation (1.9.2), the server-side content check (media-catalog 1.5.0, monolith uploads.py; it only runs for clients that use tus and rejects non-TS files on the TS target), tests/cycle32/test_upload_content.py. Removed: tests/cycle32/ui and the WP1 implementation notes (in git history of a46e437) (design doc docs/design/cycle32-upload-ux.md stays as history). web-ui 1.9.3 (chart 0.2.12, monolith 0.22.3 static UI), `1.9.3-af75523`, digest sha256:d0a76f16c480021dbb4adfdf5a0c3c88a482f22bdd7bf50ac6c68f45353043ea; helm revision 8 (rollback: `helm rollback web-ui 7 -n streaminsight-staging`). Lab monolith 192.0.2.159 upgraded 0.18.0 -> 0.22.2 -> 0.22.3 on 2026-11-26 (user request): wheels in `/tsanalyser/streaminsight-0222-release/` and `/tsanalyser/streaminsight-0223-release/` (0.22.3 sha256 `778afa66594d7ad0d94210955afa0066daa38494d76c715b87a6e4937657e956`), config backup `/tsanalyser/backups/streamscope-before-0.22.2-config`; rollback: `pip install --no-deps --no-index --force-reinstall /tsanalyser/streaminsight-0180-release/streamscope-0.18.0-py3-none-any.whl`, `systemctl restart streamscope`.

## Release 1.8 follow-up 4 (PQ alignment excursion fix)

2026-11-26. Monolith 0.22.4 baseline `eca1cd2` (prunes weakly supported short lag excursions, method framealign-v2.1). Built with Kaniko, pushed to ECR us-east-1, and deployed with `helm upgrade <svc> deploy/<svc> -n streaminsight-ingest --reset-then-reuse-values --wait --set image.tag=<tag>` (these three releases live in `streaminsight-ingest`, not `streaminsight-staging`; the PQ workers and report jobs use the same image).

| Service | Version | Tag | Digest | Chart | Helm revision (was) |
|---|---|---|---|---|---|
| pq-service | 1.4.1 | `1.4.1-eca1cd2` | `sha256:95b9212329e5edede3d88e385a1072171d7ddcbfc78241f1c8d62177f170c591` | 0.4.2 | 4 (3) |
| media-batch | 1.2.4 | `1.2.4-eca1cd2` | `sha256:8075bb439a29a479b198715f6cb3515645773c0e1cd2b181e4a4955b141e37bb` | 0.3.4 | 4 (3) |
| media-inspector | 1.3.2 | `1.3.2-eca1cd2` | `sha256:9ea001437d797b9e752834488c9a63c262cbeec9d11aed1cdc5811251ac8514f` | 0.4.2 | 3 (2) |

Rollback (previous images: pq-service `1.4.0-c9f48f5`, media-batch `1.2.3-c60947d`, media-inspector `1.3.1-75a61ce`):

```
helm rollback pq-service 3 -n streaminsight-ingest
helm rollback media-batch 3 -n streaminsight-ingest
helm rollback media-inspector 2 -n streaminsight-ingest
```

Smoke test: all api pods 1/1 Ready on the new images, `GET /api/pq/jobs` through the Gateway returns 200, no errors in the api pod logs.

## Release 1.8 follow-up 5 (PQ overlay warning, cycle 35)

2026-11-26. Monolith 0.23.0 baseline `6b1f827` (fixed-overlay detection warning with a removable rectangle; re-run without the area). Built with Kaniko, pushed to ECR us-east-1, deployed with `helm upgrade <svc> deploy/<svc> --reset-then-reuse-values --wait --set image.tag=<tag>`.

| Service | Version | Tag | Digest | Chart | Namespace | Helm revision (was) |
|---|---|---|---|---|---|---|
| pq-service | 1.5.0 | `1.5.0-6b1f827` | `sha256:0d623ba81be26ba0ed5c6e5b73f62ef9e2ea4ee7bbe85ce616865967aebb5a5a` | 0.5.0 | streaminsight-ingest | 5 (4) |
| web-ui | 1.10.0 | `1.10.0-6b1f827` | `sha256:7d1c7e2840014669c2cbc995abe9a3baa4fe6f6b77915aa03cf54de15be25ff4` | 0.2.13 | streaminsight-staging | 9 (8) |

Rollback (previous images: pq-service `1.4.1-eca1cd2`, web-ui `1.9.3-af75523`):

```
helm rollback pq-service 4 -n streaminsight-ingest
helm rollback web-ui 8 -n streaminsight-staging
```

Smoke test: pq-api pods (2) and web-ui pods (2) 1/1 Ready on the new images, `GET /api/pq/jobs` through the Gateway returns 200, the UI index serves, the served app.js contains "Re-run without this area", no errors in the pod logs. No PQ jobs were submitted.
