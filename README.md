# StreamInsight

StreamInsight is a Linux MPEG-TS monitoring and analysis service for broadcast/IP facilities: live inputs (UDP, RTP, SRT, RIST), metrics, alarms, SCTE-35, recording, transport-stream analysis, video inspection and picture quality, all from a web UI. [Features and use](docs/user-guide.md).

## Deploy

Ready-made images are public on Docker Hub (`docker.io/rulianov/streaminsight-*`, x86-64 only). No build and no AWS account is needed.

| Target | What you get | Guide |
|---|---|---|
| Docker | One container on one Linux host | [docs/install-guide-docker.md](docs/install-guide-docker.md) |
| Kubernetes | The application as 18 services | [docs/install-guide-k8s.md](docs/install-guide-k8s.md) |

Docker, in short (after creating the user, folders and `config.json` as in the guide, section 4):

```bash
cd packaging/docker && sudo ./si-docker.sh install
```

Kubernetes, in short (after preparing the cluster and the platform as in the guide, sections 3 and 5):

```bash
cp -r deploy/site site                 # edit every line marked SITE
export KUBECONFIG=<path>
deploy/si-release.sh media-storage
deploy/si-release.sh install
```

Docker Hub limits anonymous pulls; on a larger cluster use a free login or a mirror (`SI_REGISTRY=<registry>/<prefix>`).

## Change the code

Start with [AGENTS.md](AGENTS.md): where to change what, how to test, how to release. Note that most Kubernetes services are built from a pinned commit, so a change in `src/` needs the pin moved.

All documents: [docs/README.md](docs/README.md).

## Licence

[Apache License 2.0](LICENSE), copyright Roman Ulianov. The images contain third-party software with its own licences, including FFmpeg built with GPL components: see [THIRD_PARTY.md](THIRD_PARTY.md).
