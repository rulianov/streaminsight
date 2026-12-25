# StreamInsight: instructions for developers and AI tools

StreamInsight monitors and analyzes MPEG transport streams (UDP, RTP, SRT, RIST) and files, with a web UI. It ships in two forms from one code base:

- **Docker**: one container running the whole application (SQLite).
- **Kubernetes**: 18 services (PostgreSQL, NATS, KEDA), each a thin layer around the same code.

The Python package, command and data paths are called `streamscope`. Keep those names.

## Where do I change what

| Change | Edit | Reaches |
|---|---|---|
| Web page, button, filter | `src/streamscope/static/` | Docker; Kubernetes `web-ui` after its pin moves |
| Analysis, inputs, reports | `src/streamscope/*.py` | Docker; Kubernetes services after their pins move |
| API, storage or scaling of one service | `services/<name>/` | Kubernetes |
| New API address | `src/streamscope/app.py`, the owning service, the route in `deploy/<name>/` | Both |
| Kubernetes settings, charts | `deploy/<name>/`, `deploy/site/`, `deploy/si-release.sh` | Kubernetes |
| Docker install | `packaging/docker/` | Docker |

`services/*/src/**/*_vendored.py` are copies of shared code. If you change the original, update the copy; tests compare them.
Database changes and messages between services must stay compatible with the previous version.

## Test

From the repository root, Python 3.11 or newer:

```bash
python3 -m venv .venv && . .venv/bin/activate
pip install -e '.[ingest,upload-servers]' pyyaml

PYTHONPATH=src python -m unittest discover -s tests -p 'test_*.py'          # everything under tests/
(cd tests && PYTHONPATH=../src python ../packaging/docker/selftest.py)      # core suite only (what the image build runs)
PYTHONPATH=src python -m unittest discover -s tests/cycle31 -t .            # Docker packaging checks

# one service (install its pinned dependencies first)
pip install -r services/<name>/constraints.txt
(cd services/<name> && PYTHONPATH=src:../../src python -m unittest discover -s tests -t .)
```

`tests/` is not a package: do not add `-t .` to the first command. Folders are named `tests/cycleN` after the work item that added them.
Some tests need `ffmpeg`, `helm` or PostgreSQL and are skipped or fail without them; compare with the result on an unchanged checkout.

## Build and release today

**Docker** builds from a commit (default `HEAD`), so a committed edit is included.

**Kubernetes does not build from the current `src/`.** Most services copy `src/` from a pinned old commit, so editing `src/` changes nothing for them until you move the pin:

1. Commit the change in `src/`. Note the commit: `git rev-parse --short=7 HEAD`.
2. In `services/<name>/prepare-context.sh`, set `BASELINE="${BASELINE:-<that commit>}"` for every service that must get the change.
3. Raise `services/<name>/VERSION`, run that service's tests against the new code, commit.
4. `services/<name>/prepare-context.sh` writes `build-context/<name>/`.

Moving a pin brings in every `src/` change since the old pin, not only yours. See what that is with `git log --oneline <old>..<new> -- src`.

`legacy-bridge`, `node-agent`, `si-loadgen` and `source-controller` have no pin. A service's own code (`services/<name>/src`) is always taken from the working tree.

**Images** are built with Kaniko inside a Kubernetes cluster and pushed to a private AWS ECR registry:

```bash
deploy/kaniko/build.sh <name> build-context/<name> <VERSION>-<sha7>   # needs a cluster, kubectl, an AWS profile
packaging/docker/kaniko/build.sh streamscope                          # Docker image; see packaging/docker/README.md
```

There is no script or CI for publishing: copy each new image to `docker.io/rulianov/streaminsight-<name>:<tag>` (for example with `crane copy` or `skopeo copy --all`),
then set `TAG_<name>` in `deploy/release/release-1.5.env` (or the default tag in `packaging/docker/si-docker.sh`).
A fork can publish under its own name and install with `SI_REGISTRY=<registry>/<prefix>`.
To build from the public base image, `services/*/Dockerfile` default to `docker.io/rulianov/streaminsight-si-media-base`.

Image tags name commits of the original history; see "Note on commit ids" in `docs/README.md`.

## Safety rules

- No secrets in git: no passwords, tokens, keys, kubeconfig files or stream passphrases. Never print a kubeconfig.
- This repository is public. Do not commit real addresses, account ids, e-mail addresses, company, customer or channel names. Use `192.0.2.0/24`, `example.org`, `123456789012`.
- Deploy, push images or change a running system only when the user asks.
- Local, machine-specific instructions belong in `CLAUDE.local.md` (not in git). Read it if it exists.

## More

`README.md` (start), `docs/README.md` (index), `docs/user-guide.md` (product and native install), `deploy/README.md` (per-chart reference).
