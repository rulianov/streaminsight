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
| `packaging/docker/{compose.yaml,env.example}` | host network, `init`, user from `.env`, `read_only`, `cap_drop ALL` + `NET_BIND_SERVICE`, no-new-privileges, nofile 65536/524288, 90 s stop, same-path binds, journald tag, healthcheck, no resource limits |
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
