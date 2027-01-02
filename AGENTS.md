# StreamInsight: instructions for developers and AI tools

StreamInsight monitors and analyzes MPEG transport streams (UDP, RTP, SRT, RIST) and files, with a web UI. It ships in two forms from one code base:

- **Docker**: one container running the whole application (SQLite).
- **Kubernetes**: 18 services (PostgreSQL, NATS, KEDA), each a thin layer around the same code.

The Python package, command and data paths are called `streamscope`. Keep those names.

## Where do I change what

| Change | Edit | Reaches |
|---|---|---|
| Web page, button, filter | `src/streamscope/static/` | Docker and Kubernetes (`web-ui`) |
| Analysis, inputs, reports | `src/streamscope/*.py` | Docker and every Kubernetes service that uses it |
| API, storage or scaling of one service | `services/<name>/` | Kubernetes |
| New API address | `src/streamscope/app.py`, the owning service, the route in `deploy/<name>/` | Both |
| Kubernetes settings, charts | `deploy/<name>/`, `deploy/site/`, `deploy/si-release.sh` | Kubernetes |
| Docker install | `packaging/docker/` | Docker |

Every image is built from the files as they are: an edit in `src/` is in the next build of the Docker image and of every service.
So a change in `src/` can break a service: run all tests, not only the shared ones.

`services/*/src/**/*_vendored.py` are copies of shared code. If you change the original, update the copy (`services/<name>/tools/vendor_*.py`); tests compare them.
Some tests also pin a digest of a shared function that a service reuses or copies; when one fails, review the service code first, then update the digest.
Kubernetes services are upgraded one at a time, so database changes and messages between services must stay compatible with the previous version.
In an image the shared code is installed from `baseline/` (the folder name is historical; it is a copy of the current `src/`).

## Test

Python 3.11 or newer (the images use 3.12). From the repository root:

```bash
./si setup                 # .venv with everything the tests need
./si test                  # everything: shared code, then each service
./si test shared           # src/ only
./si test web-ui pq-service   # named services (web-ui has no tests of its own)
```

`./si test shared` needs the package installed (`./si setup` does that). Work-item folders `tests/cycle7`, `8`, `9`, `11` and `12` are old one-off
acceptance tests that need other services on the path and assert values of their time; `./si test` does not run them.

Database tests are skipped unless `SI_TEST_DB_URL` points at a throwaway PostgreSQL. Some tests need `ffmpeg` or `helm`, or Linux, and are skipped
or fail without them; compare with the result on an unchanged checkout. GitHub runs the same commands on every push and pull request
(`.github/workflows/tests.yml`).

## Build

```bash
./si list                  # the images of the product
./si build web-ui          # local image; needs Docker. `all` builds every image
./si context web-ui        # only write build-context/web-ui (no Docker needed)
```

The owner can also build inside the Kubernetes cluster with Kaniko (needs a cluster, kubectl and an AWS profile):

```bash
./si context <name> && deploy/kaniko/build.sh <name> build-context/<name> <tag>
packaging/docker/kaniko/build.sh streamscope          # Docker image; see packaging/docker/README.md
```

## Version and release

There is one product version, in `VERSION`. Every image and chart carries it; the commit is recorded in the image label
`org.opencontainers.image.revision` (with `-dirty` when built from uncommitted changes).

```bash
./si version 2.0.1         # writes the version everywhere and deploy/release/release-2.0.1.env
./si test && git commit -am "Release 2.0.1"
git tag v2.0.1 && git push origin main v2.0.1
```

Only a `vX.Y.Z` tag publishes: `.github/workflows/images.yml` tests, builds and pushes `docker.io/rulianov/streaminsight-<name>:<version>`
(repository secrets `DOCKERHUB_USERNAME`, `DOCKERHUB_TOKEN`). A published tag is never overwritten.

Install or upgrade Kubernetes from a release manifest; one service can be moved on its own:

```bash
MANIFEST=deploy/release/release-2.0.1.env deploy/si-release.sh upgrade web-ui     # no names: all services
```

Roll back with `helm rollback <release>` or an older manifest. A fork can publish under its own name (`SI_REGISTRY=<registry>/<prefix>`
for `./si build --push`) and install with the same setting.

The installers default to release 2.10.0 (`deploy/si-release.sh`, `packaging/docker/si-docker.sh`). After publishing a new version, move both defaults and `packaging/docker/env.example` to it.

## Safety rules

- No secrets in git: no passwords, tokens, keys, kubeconfig files or stream passphrases. Never print a kubeconfig.
- This repository is public. Do not commit real addresses, account ids, e-mail addresses, company, customer or channel names. Use `192.0.2.0/24`, `example.org`, `123456789012`.
- Deploy, push images or change a running system only when the user asks.
- Local, machine-specific instructions belong in `CLAUDE.local.md` (not in git). Read it if it exists.

## More

`README.md` (start), `docs/README.md` (index), `docs/user-guide.md` (product and native install), `deploy/README.md` (per-chart reference).
