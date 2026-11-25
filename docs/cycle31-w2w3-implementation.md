# Cycle 31 W2 + W3 implementation: image and compose/scripts for the monolith on Docker

Design: `docs/cycle31-monolith-docker.md` (proposed defaults Q1-Q13 used; Q1 now answered by the main session: test host
root@198.51.100.59). Operator guide (install, migrate, upgrade, rollback, backup, test host, benchmark prerequisites):
`packaging/docker/README.md`. Nothing was built, pushed or run on any host: this machine has no Docker.

## What exists

| Path | Content |
|---|---|
| `packaging/docker/Dockerfile` | image on `si-media-base@digest` (required build arg), static FFmpeg from `FFMPEG_IMAGE` with original mtime and size check, pango/tzdata/libcap2-bin, `pip install -c constraints.txt ".[ingest,upload-servers,pdf]"`, `setcap cap_net_bind_service=+ep` on the real python, self-test RUN (tools, libvmaf, imports, legacy unit tests), no USER/VOLUME/config, OCI labels |
| `packaging/docker/ffmpeg-static/{Dockerfile,SHA256}` | scratch image; refuses to build while `SHA256` says `PENDING` |
| `packaging/docker/{constraints.txt,si-healthcheck,prepare-context.sh}` | pins named in the design, stdlib `/api/healthz` probe (needs W1), `git archive` context + `VERSION` |
| `packaging/docker/kaniko/{build.sh,job.example.yaml}` | wrapper over `deploy/kaniko/build.sh` (no edit there) and a reviewable rendered Job |
| `packaging/docker/{compose.yaml,env.example}` | host network, user from `.env`, `read_only`, `cap_drop ALL` + `NET_BIND_SERVICE` (no `init`, no no-new-privileges: see defects D6, D7), nofile 65536/524288, 90 s stop, same-path binds, journald tag, healthcheck, no resource limits |
| `packaging/docker/si-docker.sh` | preflight, install, migrate-from-native, revert-to-native, upgrade, rollback, backup, restore, status, logs, start, stop, reconfigure, upload-helper, verify-bundle, offline-bundle, bench-prep, bench-switch, test-cleanup, derive-binds; `--dry-run`, `--yes`, `--test` |
| `packaging/docker/make-bundle.sh`, `host/{90-streamscope.conf,daemon.json}` | offline bundle (`docker save`, SHA256SUMS, image-id), host settings |
| `tests/cycle31/test_w2w3_packaging.py` | 43 Docker-free tests |

## Test-host support (coordinator request)

`--test` (or `SI_PREFIX`) isolates an installation on a shared host: project/container/journald-tag prefix `si-c31-`, container label
`streaminsight.test-prefix`, home `/opt/si-c31` with own `conf/` (mounted at `/etc/streamscope`) and `data/`, `SI_HTTP_PORT` 18080 and
`SI_FTP_PORT` 12121, `SI_UID`/`SI_GID` overrides. In this mode the script never writes sysctl or `/etc/docker/daemon.json`, never restarts
Docker and never touches the native unit. `test-cleanup [--purge-data]` removes only the compose project, containers carrying the label,
images the script itself pulled or loaded (recorded in `.images`, kept if another container uses them) and the project files; it refuses
without a prefix or when `SI_HOME` does not contain the prefix, and never prunes. The HTTP port is the config's `http_port` (the app has
no env override), so the tester must set it in the test `config.json`; `SI_HTTP_PORT` feeds the healthcheck and the health wait and a
mismatch is warned. The FTP port is an app option (Upload servers page), `SI_FTP_PORT` is informational. Preflight refuses a first install
when the HTTP port is taken and warns when firewalld is active (the script does not open ports).

## Tests run

`python3 -m unittest tests/cycle31/test_w2w3_packaging.py` on macOS, Python 3.9, ruby YAML fallback (no PyYAML): 43 tests, OK, 1 skipped
(shellcheck not installed; the test runs it when present). Covers `bash -n` of all scripts, compose YAML structure (host network, caps,
limits absent, journald, healthcheck, same-path binds, env.example completeness), Kaniko Job (digest pin, conventions of
`deploy/kaniko/job.yaml.tmpl`, secrets only via `secretKeyRef`), Dockerfile static assertions, config parsing (nested binds collapsed,
relative paths rejected, passphrases never printed), `--dry-run` command order for install/migrate/upgrade/rollback/revert/backup/restore/
bench/bundle, test-mode isolation and cleanup scoping, the real SQLite backup snippet on a temp database.

## Deviations from the design

1. `constraints.txt` lists only the 8 pins the design names (the other versions live in the lab venv, to be read by the deployer).
2. `libcap2-bin` stays in the final image (design: build stage only) so gate S2 can run `getcap` inside the pulled image; about 100 KB.
3. The FFmpeg scratch image, base digest and `FFMPEG_MTIME` are required inputs (the design truncates the digest: `sha256:653a128d...`).
4. Self-test removes `/opt/streamscope/{src,tests}` after the test run (the package is installed in site-packages).
5. Added beyond the design: `bench-prep`, `bench-switch`, `test-cleanup`, `--test`, `kaniko/build.sh`.
6. The image tag is not looked up automatically: `install`/`upgrade` need `--tag`, `--bundle` or `SI_TAG`.
7. SQLite backup uses python3 (stdlib `sqlite3.backup`), not the `sqlite3` CLI (absent on minimal hosts).

## Only a Docker host can verify

1. Kaniko builds of `ffmpeg-static` and `streamscope` succeed; image size; the self-test stage passes (needs W1 for nothing, but the legacy
   suite and the toolchain must be present in `si-media-base`).
2. Gate S2: `security.capability` xattr survives Kaniko and `docker pull`; python still starts under secure-exec (LD_LIBRARY_PATH ignored for the
   interpreter); app binds 80 (and 21) as uid != 0 with CapEff 0x400; fallback sysctl if not.
3. `compose.yaml` accepted by `docker compose config` with a rendered `.env` (variables, `name:` interpolation, container_name, labels); `read_only`
   with `/tmp` bind and `HOME=/tmp` works for the app; journald tag.
4. Docker 28.3.3: default `nofile` handling vs compose `ulimits`; `init: true`; `host` network with firewalld active.
5. Health: `healthy` after W1 only (`/api/healthz`); `start_period` sufficient with 16 inputs.
6. `si-docker.sh` real runs: preflight version/space checks, image pull/load and image-id verification, `docker inspect` health parsing, `compose up/down`,
   `.env.prev` rollback, automatic rollback on a failed upgrade, `revert-to-native` and `restore` ownership, `test-cleanup` scope on a host with other
   containers, `make-bundle.sh` tarball and `verify-bundle` (`sha256sum` on Linux), `live-restore`.
7. Migration gates M1-M5 (cache key unchanged with the same FFmpeg size/mtime), SELinux S3, all functional gates F1-F8 and the benchmark B1-B6
   (not meaningful on the shared test host).
8. `shellcheck` (not available here) on the four shell scripts.
9. W1 dependency: `/api/healthz`, `deployment`/`image` health fields, upload-helper install hint (C4) are not in `src/` yet.

## Defects found on the first Docker test host and fixed (D1-D8)

Source: tester run of the built image on a Docker host; patches tested there were re-read and adapted to main (e979314), not applied blindly.
Design note: where this section and `docs/cycle31-monolith-docker.md` (3.2, 3.3 and the Q3 row: `init: true`, `no-new-privileges`,
`unittest discover`) differ, this section wins; the design document itself is a shared file and was not edited.

| # | Defect | Fix |
|---|---|---|
| D1 | self-test `unittest discover -s tests -t .` fails: `tests/` has no `__init__.py` | context now also archives `packaging/upload-servers` (legacy tests read it), the Dockerfile COPYs it and runs the suite from inside `tests/` as top-level modules; cleanup removes `packaging` |
| D2 | `tests/test_links.py` `RistReceiverTests...statistics_and_alarms` asserts 2100 packets over loopback UDP and loses some under load | src tests untouched. `packaging/docker/selftest.py` (copied into the context and image build only) loads `test_*.py` and drops tests whose id contains `RistReceiverTests` and `statistics_and_alarms`; the excluded ids are printed. Everything else must pass |
| D3 | `image_get` / `make-bundle.sh` always `docker pull`, failing for a locally built tag | skipped when `docker image inspect` finds the tag (tags are immutable); dry-run still prints the pull |
| D4 | `compose()` ran with the environment `load_env` exported before `render_env`/`rollback` rewrote `.env` (shell env beats `--env-file`): upgrade kept the old image, rollback kept the failed one | `compose()` re-sources `$SI_HOME/.env` with `set -a` on every call; covers upgrade, rollback, reconfigure, bench-switch, start/stop/status |
| D5 | `restore` chowned to the `streamscope` user, ignoring `SI_UID/SI_GID` | uses `SI_UID/SI_GID`, then the service user, then 996 (as `render_env` does) |
| D6 | `no-new-privileges:true` makes the kernel ignore the python file capability: non-root bind of 80/21 fails | removed from `compose.yaml`; `cap_drop ALL` + `cap_add NET_BIND_SERVICE` kept; README troubleshooting row updated; sysctl alternative documented |
| D7 | `init: true` duplicates tini, already `ENTRYPOINT` of `si-media-base` | removed |
| D8 | the app writes `config.tmp` next to `config.json`: the directory must be writable by `SI_UID` | README install step and troubleshooting row; preflight warns (owner/mode check; dry-run only says what it would check) |

Tests: `tests/cycle31/test_w2w3_packaging.py` updated (no-new-privileges and init now asserted absent, self-test tokens) and
`tests/cycle31/test_w2w3_defects.py` added (dry-run order, `.env` re-sourcing with a fake docker, restore chown, local image skips pull,
selftest filter, preflight D8 warning).

Still needs a Docker host: a Kaniko rebuild with the new self-test command (D1/D2 pass), gate S2 bind as non-root without NNP on the pulled
image, upgrade/rollback actually switching the image tag, `restore` ownership, the D8 preflight warning on a real directory, a container
start without `init` (tini PID 1 from the base ENTRYPOINT), `make-bundle.sh` with a locally built tag.
