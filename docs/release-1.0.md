# StreamInsight release 1.0: component manifest

State as deployed on the reference cluster (k3s, `tsanalyzer`) on **2026-11-15**. The Helm part was verified with `helm list -A` on that
day; the image tags are the ones the release table of the release manager lists. Digests are copied from the cycle deploy notes
(`docs/cycle*-deploy-notes.md`, written when the image was built); a dash means no digest is recorded in the repository: read it from
ECR (`aws ecr describe-images --repository-name streaminsight/<service> --image-ids imageTag=<tag>`) before you publish the manifest.
The `<sha7>` suffix of a tag is a commit of this repository (`git show <sha7>`), the commit the image was built from.

Install with `docs/deployment-guide.md`; mirror exactly these tags (guide section 4).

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
| M5 | alarm-service, metrics-service | `docs/deployment-guide.md` of 2026-11-14 listed `1.0.0-6ac7878` / `1.0.1-c6721b1`; the release table of 2026-11-15 is 1.1.2-362b37d for both (chart 0.2.3). The guide was updated to the release table here | none (resolved by this document) |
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

Design: `docs/email-notification-design.md` (decisions in `docs/email-notification-open-questions.md`); code notes `docs/cycle17-stream-a.md` (monolith) and
`docs/cycle17-stream-b.md` (service). Email destinations: plain SMTP (25/465/587/2525/1025, STARTTLS default) and Microsoft Graph (Microsoft 365); no EWS,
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
