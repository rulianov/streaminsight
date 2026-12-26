# StreamInsight documentation

## Which guide for which target

| You want | Read |
|---|---|
| The microservice form on Kubernetes (legacy-free, release 1.5 manifest) | [install-guide-k8s.md](install-guide-k8s.md); how it was tested on a second cluster: [install-guide-test-log.md](install-guide-test-log.md); per-chart reference: [../deploy/README.md](../deploy/README.md) |
| The monolith as one Docker Compose container on a dedicated host | [install-guide-docker.md](install-guide-docker.md); script and files: [../packaging/docker/README.md](../packaging/docker/README.md) |
| Features, use and configuration; native systemd install | [user-guide.md](user-guide.md) |
| Changing the code | [../AGENTS.md](../AGENTS.md) |
| What each service does, with its API | [../services/](../services/) (`CHANGELOG.md` per service, `README.md` for some), [../deploy/README.md](../deploy/README.md) |

## Release history

- [release-1.0.md](release-1.0.md): component manifests and release notes, releases 1.0 to 1.8 (tags, digests, what changed).
- Manifests used by the installer: `../deploy/release/release-2.1.0.env` (product version 2.1.0, the installer default), `release-2.0.0.env`, `release-1.5.env` (releases 1.5 to 1.8) and `release-1.4.env`.

## Migration history

- [migration-plan.md](migration-plan.md): the plan, decisions and gates of the migration from the monolith. Historical: cycles 0 to 33 are done.
- Per-cycle implementation notes, test results, deploy notes, shared snippets and evidence files were removed from `docs/`. They are in the git tag `archive/cycles-0-25`: `git show archive/cycles-0-25:docs/<file>`, `git ls-tree -r --name-only archive/cycles-0-25 docs/`.

## Design documents (`design/`)

Cycle numbers refer to the migration plan.

| Topic | Documents |
|---|---|
| Batch and media services | [cycle2 pq-service](design/cycle2-pq-service.md), [cycle3 media-batch](design/cycle3-media-batch.md), [cycle4 media-inspector](design/cycle4-media-inspector.md), [cycle5 media-catalog](design/cycle5-media-catalog.md), [cycle6 ts-analysis](design/cycle6-ts-analysis.md) |
| Event pipeline: alarms, SCTE-35, metrics | [cycle7 bridge and alarms](design/cycle7-bridge-alarms.md), [cycle8 scte35-service](design/cycle8-scte35-service.md), [cycle8 fixes](design/cycle8-fixes.md), [cycle9 metrics-service](design/cycle9-metrics-service.md), [cycle14 fix round (writer lag, connection caps)](design/cycle14-fix-tg10.md) |
| Notifications and email | [cycle10 notification-service](design/cycle10-notification-service.md), [email design](design/email-notification-design.md), [email open questions](design/email-notification-open-questions.md), [email mockup](design/email-notification-mockup.html), [cycle17 stream A (monolith)](design/cycle17-stream-a.md), [cycle17 stream B (service)](design/cycle17-stream-b.md) |
| Live inputs: registry, probes, operator | [cycle11 source-registry](design/cycle11-source-registry.md), [cycle12 probe-worker](design/cycle12-probe-worker.md), [cycle13 source-controller](design/cycle13-source-controller.md), [cycle14 scale benchmark](design/cycle14-scale-benchmark.md), [cycle30 multi-capture](design/cycle30-multi-capture.md), [cycle30 fixes](design/cycle30-fixes.md) |
| Health and platform | [cycle15 health-service](design/cycle15-health-service.md), [cycle19 health telemetry and disk](design/cycle19-health-telemetry-and-disk.md), [cycle24 media cache cleaning](design/cycle24-media-cache-cleaning.md) |
| Legacy retirement | [cycle16 legacy retirement](design/cycle16-legacy-retirement.md), [registry](design/cycle16-registry-implementation.md), [catalog](design/cycle16-catalog-implementation.md), [gateway](design/cycle16-gateway-implementation.md) |
| UI and reports | [cycle18 admin page](design/cycle18-admin-page.md), [cycle20 PQ library, ingest, reports](design/cycle20-pq-library-ingest-reports.md), [cycle20 report API](design/cycle20-w6-report-api.md), [cycle21 alignment viewer and inspector](design/cycle21-alignment-viewer-inspector.md), [cycle22 live-stream reports](design/cycle22-live-stream-reports.md), [cycle22 services](design/cycle22-services.md), [cycle22 renderer](design/cycle22-w0-renderer.md), [cycle23 end-to-end audit](design/cycle23-e2e-audit.md), [cycles 18-23 open questions](design/cycles18-23-open-questions.md), [cycle27 file visibility](design/cycle27-file-visibility.md), [cycle32 upload UX](design/cycle32-upload-ux.md), [UI theme](ui-theme.md) |
| Analysis and picture quality | [cycle25 PTS/DTS analysis](design/cycle25-pts-dts-analysis.md), [cycle26 PQ MPTS](design/cycle26-pq-mpts.md), [cycle28 PQ ETA](design/cycle28-pq-eta.md) |
| Docker form of the monolith | [cycle31 design](design/cycle31-monolith-docker.md) |

## Benchmark and test logs

- [design/cycle14-scale-benchmark.md](design/cycle14-scale-benchmark.md): probe scale benchmark design and results.
- [design/cycle30-cluster-results.md](design/cycle30-cluster-results.md): multi-stream capture on the cluster.
- [design/cycle31-benchmark-results.md](design/cycle31-benchmark-results.md): Docker against native, SRT only; defects P1 to P7.
- [design/cycle32-browser-results.md](design/cycle32-browser-results.md): browser pass of the lab cluster.
- [install-guide-test-log.md](install-guide-test-log.md): the Kubernetes install guide followed on an RKE2 cluster.

## Note on commit ids

This repository's history was rewritten before publication: site addresses, account ids, customer and stream names and e-mail addresses were replaced, and one test fixture (thumbnails of third-party footage) was dropped. Every commit id therefore differs from the one the released images were built from. The sha suffix in an image tag (for example `ts-analysis:1.5.0-5bad555`) names the commit in the original history; the same commit is `6690979` here. From release 2.0.0 images are built from the current files and tagged with the product version alone; the commit is in the image label. Image tags in `deploy/release/*.env` are unchanged.
