# Making the repository easy to deploy and easy to change

Status: proposal, 2026-12-24. Nothing has been moved, deleted or implemented.

## Summary

- **Two deployments stay:** Docker (one container) and Kubernetes (18 services). The native systemd install goes.
- **`src/streamscope` must stay.** It looks like "the monolith", but it is the shared code of both deployments. The Docker image runs all of it, and 16 of the 18 Kubernetes services are built from it (15 use its Python code, `web-ui` uses its web pages).
- **The main obstacle for a new contributor or AI is the build, not the folders.** Each service is built from an old, pinned commit, so editing `src/` changes nothing until someone also moves the pin. Build everything from the current files, under one version number.
- **Images are public, but the installers still point at the private AWS registry.** Docker can be installed from the public images today with one override. Kubernetes cannot.
- **Urgent, separate from the restructuring:** the GitHub repository is **public**, and its old branch `cycle6-code` still contains real lab addresses, the AWS account id and a work email (decision 1).

## 1. Today

### What each folder belongs to

| Folder or file | Native | Docker | Kubernetes | What it is |
|---|:-:|:-:|:-:|---|
| `src/streamscope/` | yes | yes | yes | **Shared product code**, including the web UI (`static/`) |
| `pyproject.toml` | yes | yes | yes | Package definition of the shared code |
| `config.example.json` | yes | yes | | Example configuration |
| `streamscope.service`, README "Native install" | yes | | | systemd install |
| `Dockerfile` (root) | | | | Obsolete early image. The real one is `packaging/docker/Dockerfile` |
| `packaging/docker/` | | yes | | Docker image, Compose file, install script |
| `packaging/upload-servers/` | yes | yes | | SFTP/SMB/NFS helper, installed on the host |
| `services/<name>/` | | | yes | Service code added around the shared code |
| `services/si-media-base/` | | yes | yes | Base image: FFmpeg, SRT, RIST, VMAF |
| `services/legacy-*`, `deploy/legacy-*`, `release-1.4.env` | | | old | Bridge to the monolith, used only during the migration |
| `services/si-loadgen/`, `deploy/si-loadgen/` | | | test | Load-test tool |
| `deploy/<name>/`, `deploy/platform/`, `deploy/site/`, `deploy/release/` | | | yes | Helm charts, platform, site settings, image versions |
| `deploy/kaniko/` | | yes | yes | Image build inside the owner's cluster; needs AWS |
| `tests/test_*.py`, `tests/goldens/` | yes | yes | yes | Regression tests of the shared code |
| `tests/cycle*/` | | | | Mix of real tests, one-off acceptance scripts and recorded results |
| `docs/install-guide-*.md` | | yes | yes | Install guides |
| `docs/design/`, `docs/migration-plan.md` | | | | Project history |

`build/`, `build-context/`, `dist/`, `.venv/`, `chat.json` and `ecr-access/` are local only, not in git.

### Why changing the code is hard

Each `services/<name>/prepare-context.sh` contains a line such as `BASELINE=d8d1c6d` and copies `src/` from that commit.

- 16 of the 18 services are pinned to 10 different commits. Alarm, SCTE-35, metrics, notification, media-ingest and report still use version 0.16.0; the current version is 0.24.2 (33 files changed since).
- A fix in `src/` therefore reaches the Docker image but not Kubernetes, with no warning.
- Release tags such as `web-ui:1.11.1-6befdef` name local commits that do not exist on GitHub, because the published history was rewritten.
- Some services also hold hand-made copies of shared code (`*_vendored.py`), guarded by tests that compare them with the original.

**Risk of removing the pins.** All 82 pinned function fingerprints (media-batch, media-catalog, media-inspector, ts-analysis) match today's `src/`. That is encouraging, but it covers only those functions. The full test suites were not run: this machine has no usable Python environment for them. Six services would jump from 0.16.0 to 0.24.2, so each needs its own tests and a cluster test.

### What someone without AWS access is missing

Checked against Docker Hub on 2026-12-24.

| Item | State | Effect |
|---|---|---|
| 18 service images and `streamscope` | Public | Good |
| Docker install script | Defaults to AWS | Works only with an `SI_IMAGE` override |
| Kubernetes image names | Script builds `<registry>/web-ui`; Docker Hub has `streaminsight-web-ui` | `si-release.sh` cannot use Docker Hub |
| Kubernetes default profile | Old migration profile | Asks for two images that are not public |
| `media-ingest-sftp`, `media-ingest-smb` | **Not public**, but switched on in the site file | Those pods cannot start |
| `si-media-base` | **Not public** | Every service except `web-ui` needs it to build |
| FFmpeg archive in the Docker image | Copied from a lab server | An outsider cannot rebuild the same image |
| Site settings | Contain the lab's addresses | Wrong on any other cluster |
| Processor type | All images are amd64 only | No ARM servers |
| Licence | No `LICENSE` file | Others have no clear permission to use or change the code |

FFmpeg here is built with GPL parts (x264, x265). FFmpeg's own checklist asks distributors to provide the matching source and build configuration ([ffmpeg.org](https://www.ffmpeg.org/legal.html)). Publish that with the images. This is not legal advice.

### Why GitHub Copilot probably refused

**Known**

- `CLAUDE.md` calls the monolith "READ-ONLY", says `./src` is a "read-only reference", says to "NEVER make changes" on the server, and requires a private cluster, kubeconfig and AWS profile. "Run locally" and "Tests" are still empty placeholders.
- Copilot cloud agent and Copilot CLI read `CLAUDE.md`. Copilot Chat in VS Code reads `AGENTS.md` and `.github/copilot-instructions.md`, not `CLAUDE.md` ([GitHub](https://docs.github.com/en/copilot/reference/custom-instructions-support)). This repository has neither of those two.

**Likely, not proven** (I have not seen the Copilot conversation)

- Cloud agent or CLI: it followed the read-only rules.
- VS Code Chat: it had no instructions and found no build or deploy command it could run.
- Deployment: a cloud tool normally cannot reach a private lab network, and no instruction file can change that. It can prepare and publish a release; the deploy command must run on a machine with access.

## 2. Target

### Folder tree

```text
README.md                 Start here: "Deploy" or "Change the code"
AGENTS.md                 Rules and commands for any AI tool or developer
CLAUDE.md                 One line: read AGENTS.md
.github/
  copilot-instructions.md Short pointer to AGENTS.md
  workflows/              Tests on every change; images on every release
LICENSE  THIRD_PARTY.md
VERSION                   One version for the whole product
si                        One command for install, test, build and release
src/streamscope/          SHARED: analysis, inputs, web UI
services/<name>/          KUBERNETES ONLY: service code around src/
images/                   Base image, FFmpeg, upload servers
deploy/
  docker/                 DOCKER deployment (was packaging/)
  kubernetes/
    charts/<name>/  platform/  site.example/
tests/
  unit/  features/  deploy/
docs/
  install-docker.md  install-kubernetes.md
  architecture.md  add-a-feature.md  release.md
  history/                Short summary of past decisions
```

The internal Python name `streamscope` and the data paths stay. Renaming them would break existing installations and help nobody.

`AGENTS.md` contains, in about one page: what the product is, a "where do I change what" table, test commands, release steps and safety rules (no secrets in git; deploy only when the user asks). Lab addresses, and the rule protecting the lab server, move to `CLAUDE.local.md`, which is not in git.

### Where a new feature goes

| Change | Edit | Reaches |
|---|---|---|
| Web page, button, filter | `src/streamscope/static/` | Docker and Kubernetes |
| Analysis, inputs, reports | `src/streamscope/` | Docker and Kubernetes |
| API, storage or scaling of one service | `services/<name>/` | Kubernetes |
| New API address | `src/streamscope/app.py`, the owning service and its chart route | Both |
| Install settings | `deploy/docker/` or `deploy/kubernetes/` | That deployment |

### Journey A: deploy what is available

No build, no AWS. **Target commands; `./si` does not exist yet.**

```bash
git clone https://github.com/rulianov/streaminsight && cd streaminsight

# Docker, one server
sudo ./si install docker

# Kubernetes
cp -r deploy/kubernetes/site.example site        # edit: host name, storage, addresses
export KUBECONFIG=/path/to/kubeconfig
./si install kubernetes --site site

# Later
./si upgrade docker|kubernetes 2.1.0
./si rollback docker|kubernetes
```

Docker Hub allows 100 anonymous pulls per 6 hours per address ([Docker](https://docs.docker.com/docker-hub/usage/)), so a large cluster needs a free login or a mirror.

**Docker from public images today** (from the scripts; I did not run it). First create the user, folders and configuration as in `docs/install-guide-docker.md`, section 4:

```bash
cd packaging/docker
sudo SI_IMAGE=docker.io/rulianov/streaminsight-streamscope ./si-docker.sh install --tag 0.24.2-9ea16c7
```

### Journey B: add a feature and release it

```bash
git switch -c my-feature
#   edit src/ or services/<name>/
./si test                       # all tests, or: ./si test web-ui
./si build web-ui               # local image; needs only Docker
git commit -am "Add my feature" && git push      # pull request; tests run on GitHub

# After merge
./si release 2.1.0              # sets VERSION and the tag; GitHub builds and publishes
./si upgrade kubernetes 2.1.0   # or: docker
```

A fork publishes under its own name with one setting: `SI_REGISTRY=docker.io/<name>/streaminsight-`.

### Design choices

| Choice | Why | Cost |
|---|---|---|
| Build from the current files, not pinned commits | An edit has the expected effect | A shared-code change can affect 16 services, so all their tests must run |
| One version for all images | "Install 2.1.0" is enough | Unchanged services get a new tag too. `upgrade --only web-ui` keeps single-service updates and rollback |
| GitHub Actions as the standard build | Free for public repositories ([GitHub](https://docs.github.com/en/actions/concepts/billing-and-usage)); needs no cluster or AWS | Needs a Docker Hub token stored as a GitHub secret. The FFmpeg base image is slow, so build it only when it changes |
| Local Docker build as second option | Works for any contributor | Needs Docker |
| Kaniko stays as an optional script | The owner can still build in the cluster | One more path to maintain |
| Keep the copies in `*_vendored.py` for now | Smaller change | Replace them with imports later, one service at a time |

Services keep accepting messages and database schemas from the previous version, because an upgrade replaces them one by one. Upgrading probes interrupts live inputs, so probes keep their existing gradual rollout.

## 3. Deletion candidates

**Nothing is deleted until you approve.** A git tag `archive/pre-restructure` is made first, so every file stays recoverable.

| Group | Files / size | What it is | If removed | Recommendation |
|---|---|---|---|---|
| `tests/cycle31/bench/` | 60 / 2.1 MB | Docker benchmark scripts and results | Raw evidence gone; conclusions stay in the summary | **Delete** |
| `tests/cycle0` to `cycle15`, `cycle14-fix` | 467 / 2.1 MB | Mostly one-off cluster acceptance scripts | 25 files are Python tests, some still useful | **Move the useful tests, delete the rest** |
| `tests/cycle16` to `cycle37`, except 31 | 186 / 1.8 MB | Mostly real feature tests (65 test files) | Lose protection against regressions. Two services and one main test use files from cycles 20 and 22 | **Keep**; rename by feature. Delete only screenshot and cluster scripts |
| `tests/cycle31/` outside `bench` | 4 / 31 KB | Tests of the Docker packaging | Lose Docker checks | **Keep**, move to `tests/deploy/` |
| `tests/test_*.py`, `goldens`, `ui-theme` | 21 / 0.5 MB | Main regression tests; the Docker build runs the `test_*.py` files | Docker build fails | **Keep** |
| `docs/design/` | 50 / 1.5 MB | Design notes per work cycle | About 77 code and chart files mention these notes in comments | **Summarise in `docs/architecture.md`, then delete** |
| `migration-plan.md`, `release-1.0.md`, install test log | 3 / 0.2 MB | History | `CLAUDE.md` refers to the plan | **Shorten into `docs/history/`** |
| `services/si-loadgen`, `deploy/si-loadgen` | 68 / 0.4 MB | Load-test tool | No scale tests | **Keep**, move to `tools/loadgen/` |
| `legacy-core`, `legacy-bridge`, `release-1.4.env` | 59 / 0.2 MB | Migration bridge | No return to the old hybrid setup | **Delete after** the lab's final switch-over is confirmed |
| Root `Dockerfile`, `streamscope.service` | 2 / 1 KB | Obsolete image; native install | No new native installs | **Delete** |
| `packaging/upload-servers/` | 5 / 44 KB | Upload helper used by Docker | Docker loses SFTP/SMB/NFS upload | **Keep**, move to `deploy/docker/` |
| `deploy/kaniko/`, `packaging/docker/kaniko/` | 8 / 16 KB | In-cluster build | Owner loses that build path | **Keep** as optional |

Local folders outside git (`build/`, `build-context/`, `dist/`) are safe to clear. `chat.json` (102 MB) and `ecr-access/` may be private or in use, so they stay unless you say otherwise.

## 4. Plan

Each phase can ship alone.

| Phase | Work | Done when |
|---|---|---|
| **0. Close the exposure** | Handle the old public branch (decision 1). Scan every public branch and tag for private values | The scan is clean and the old commits no longer open on GitHub |
| **1. One repository, clear instructions** | Bring missing local commits to the clean GitHub version and make it the only one. Add `AGENTS.md`, the pointers, `LICENSE` and a new README | A fresh clone contains no private values. Copilot, given only the clone, makes a small UI change and opens a pull request |
| **2. Deploy without AWS** | Publish the 3 missing images. Fix Docker Hub names and defaults. Replace lab addresses with an example site | Docker and Kubernetes both install on clean machines with no AWS login |
| **3. Build from current files** | Remove the pins in small groups: first web-ui, media-inspector, ts-analysis, pq-service; last the six on 0.16.0. Add GitHub builds and one version. Pin a public FFmpeg build | Every service passes its tests and a cluster test, with rollback proven. One edit in `src/` appears in both deployments |
| **4. Clean and rename** | Delete approved files, move folders, rename tests by feature. No product change | The same tests pass as before, minus the approved deletions. Both installs still work |
| **5. Retire the old paths** | Remove the native install and, after the switch-over, the migration bridge | A native server has moved to Docker with its data, and rollback was tested |

Phase 3 carries the real risk. Until each service is switched, its current image stays available for rollback.

In phase 5, `migrate-from-native` stays for at least one release so existing servers can move. The lab server is not touched without your approval.

For phase 3, the public FFmpeg builds keep the last build of each month for two years ([BtbN](https://github.com/BtbN/FFmpeg-Builds)). Keep our own copy as well.

## 5. Decisions for you

### Decision 1: private data in the public GitHub repository (urgent)

I was told the repository is private, but GitHub shows it as **public**. The main branch was cleaned, but the old branch `cycle6-code` was not. In its latest version, 109 files contain lab addresses and 50 contain the AWS account id. Its history also shows a work email address. A pattern scan of that history for common key and token formats found only placeholders. I did not check for customer names, and I only spot-checked the other branches and tags.

- **A. Make the repository private now, remove the branch, scan, then publish again.** Stops access immediately. Outsiders cannot clone until it is public again.
- **B. Only delete the branch.** Quick, but GitHub says old commits can stay reachable by their id until GitHub Support removes them ([GitHub](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/removing-sensitive-data-from-a-repository)).
- **C. Leave it.** The data stays public.

**Recommendation: A.** Before publishing again, either ask GitHub Support to purge the old commits or create a fresh repository. There are no forks. **If you do not decide:** nothing changes and the data stays public.

### Decision 2: one repository instead of two versions

Your computer has the original history with private values. GitHub has a cleaned copy with different commit ids. Every publication needs a manual cleaning step.

- **A. The cleaned GitHub version becomes the only one.** The original is kept as a private backup.
- **B. Keep both.** The original history stays in daily use, but the cleaning step and the risk of a leak remain.

**Recommendation: A.** **If you do not decide:** both remain, and phase 1 waits.

### Decision 3: how new versions are built

Today each service has its own version and is built from an old commit, inside your cluster, into AWS.

- **A. One version for everything, built from the current files by GitHub and published to Docker Hub.** Any contributor can follow it. You add a Docker Hub token to GitHub, and the project rule "build with Kaniko" changes to "optional".
- **B. One version from the current files, still built in your cluster.** Fixes the confusing pins, but only you can release.
- **C. Keep today's method and document it.** No migration risk, but it stays hard for people and AI tools.

**Recommendation: A.** **If you do not decide:** C continues.

### Decision 4: which files to delete

Section 3 lists every group.

- **A. Accept the recommendations.** Removes the benchmark data, old acceptance scripts, design notes (after summarising), the obsolete Dockerfile and the native service file. Keeps useful tests. The migration bridge goes only after you confirm the switch-over.
- **B. Move everything to an `archive/` folder.** Nothing disappears, but people and AI tools still find outdated files.
- **C. Delete only the benchmark data.** Smallest change; most of the clutter stays.

**Recommendation: A**, with the archive tag made first. **If you do not decide:** nothing is deleted.

### Decision 5: licence

The code is public but has no licence, so others have no clear right to use or change it.

- **A. Apache 2.0.** Anyone may use, change and sell it, and must keep the notices.
- **B. GPL 3.0.** Anyone may use it, but those who distribute changed versions must share their source.
- **C. No open licence.** People can look, but need your permission to use it.

**Recommendation: A**, if you own the code and want outside contributors. If it was written for an employer, get their approval first. The FFmpeg parts keep their own GPL terms in every case. **If you do not decide:** C applies.
