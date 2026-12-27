# StreamInsight monolith (streamscope) on Docker

Operator guide (clean install, verification, uninstall, limits): [`docs/install-guide-docker.md`](../../docs/install-guide-docker.md). This file is the packaging reference.

One container, host networking, data on bind mounts at the same paths as the native install. Design:
`docs/design/cycle31-monolith-docker.md`; implementation notes and the list of what is still unverified:
`archive/cycles-0-25:docs/cycle31-w2w3-implementation.md`. Everything below needs Docker Engine >= 24.0.6 with compose v2 and root.

The container healthcheck calls `GET /api/healthz`, which arrives with W1 (code change C1). Until the image contains W1, the
container never becomes `healthy` and `install`/`upgrade` report a failed health wait.

## Files

| File | Purpose |
|---|---|
| `Dockerfile`, `constraints.txt`, `si-healthcheck`, `prepare-context.sh` | image `streaminsight/streamscope:<version>-<sha7>` (`./si build streamscope`, or Kaniko in the cluster) |
| `ffmpeg-static/` | scratch image with the same static FFmpeg build as the native install |
| `kaniko/build.sh`, `kaniko/job.example.yaml` | build recipe (wrapper over `deploy/kaniko/build.sh`) and a reviewable rendered Job |
| `compose.yaml`, `env.example` | run definition and its settings |
| `si-docker.sh` | lifecycle: install, migrate, upgrade, rollback, backup, restore, bench-prep, offline bundle, test-cleanup |
| `make-bundle.sh` | offline customer bundle (`docker save`) |
| `host/90-streamscope.conf`, `host/daemon.json` | host sysctl (UDP buffers) and Docker daemon settings (data-root on the data disk) |

## Install on a host with an existing config and data directory

1. Put `/etc/streamscope/config.json` and the data directory in place (the same layout the native install uses). Create the
   `streamscope` user (uid/gid are copied into `.env`) or export `SI_UID`/`SI_GID`. **The directory holding `config.json` must be
   writable by that uid**: the app saves settings atomically through `config.tmp` in the same directory, which fails otherwise
   (preflight warns; fix with `chown <uid> /etc/streamscope`).
2. The default image is the public `docker.io/rulianov/streaminsight-streamscope` (no login). Another private registry: set `SI_IMAGE` and `docker login`. Offline: use a bundle (below).
3. `sudo ./si-docker.sh --dry-run install` prints every command; then without `--dry-run` (`--tag <version>-<sha7>` picks another release).
   `install` runs preflight, copies `compose.yaml` and the script to `/opt/streaminsight-docker`, installs `host/90-streamscope.conf`,
   writes `/etc/docker/daemon.json` only if absent (a different existing file is shown as a diff, never overwritten), renders
   `.env` and `compose.override.yaml` (extra binds for `capture_dir`, `media_dirs` ... outside the data root), pulls or loads the image,
   starts it and waits for `healthy`.
4. Open the same URL as before (port from `http_port`). `si-docker.sh status`, `si-docker.sh logs -f` (`journalctl -t streamscope`).

Firewall: host networking means host firewall rules apply as they did natively. Open the HTTP port (and the FTP control and passive
ports if the FTP upload server is used); on firewalld hosts `firewall-cmd --add-port=<port>/tcp`.

## Read-only page (share chosen channels)

Off by default: the container opens no second port. To switch it on, add `SI_SHARE_PORT` (and `SI_SHARE_PUBLIC_URL`) to
`$SI_HOME/.env` (see `env.example`), then `si-docker.sh reconfigure`. Shares are made in the application (`/api/shares`): a name,
chosen channels, an expiry and a link with a secret token. A share can be withdrawn at once. The page shows names, status, history,
pictures when the share allows them and published one-page reports; nothing else exists on that port. With `SI_SHARE_TLS_CERT` and
`SI_SHARE_TLS_KEY` it serves HTTPS itself; otherwise put an HTTPS proxy in front when it leaves a trusted network. Shares are stored in
`shares.json` beside the database (hashes of the tokens only). To switch off, remove `SI_SHARE_PORT` and reconfigure.

**Firewall viewers from every other port of the host.** The application on its HTTP port (and FTP, if used) has no sign-in: a
viewer who can reach it sees and changes everything. Open only the share port to them.

**A page that faces the internet needs a reverse proxy with its own rate and connection limits.** The built-in limits (16 KiB and
5 s for the request headers, requests and connections per client address) keep one careless or hostile client from using up the
server; they are no protection against many clients. Name the proxy in `SI_SHARE_TRUSTED_PROXY`, else all viewers count as one
address. The proxy must append the client to `X-Forwarded-For`.

Changes to shares from a browser are refused when the page's address is not the one asked (`Origin` against `Host`). A proxy
that rewrites `Host`, or protection against DNS rebinding, needs `SI_SHARE_ADMIN_HOSTS` (the names you type to open the
application). Deleting a channel takes it out of every share. An expired share cannot be revived: make a new one. If
`shares.json` cannot be read, no link works and the file is not overwritten.

## Black, frozen and silent checks (trial)

Switched on per channel on the page; off by default. Each checked channel runs one low-priority FFmpeg (key frames only, about
0.05 to 0.1 processor core for HD). Two optional keys of `config.json`: `content_check_limit` (channels checked at once, default 4) and
`content_check` (`false`: this host does not check). Quiet times use the server time zone (`timezone` in `config.json`, else `TZ`, else
`/etc/localtime`).

## Migrate a native systemd install

`sudo ./si-docker.sh migrate-from-native --tag <version>-<sha7>` (or `--bundle <dir>`). Order: preflight, image, `.env`, online SQLite
backup + copy of `/etc/streamscope` into `/opt/streaminsight-docker/backups/<timestamp>` (0700), `systemctl stop` (graceful, up to 90 s),
`systemctl disable` (unit file kept), `docker compose up -d`, wait for `healthy` and `/api/status`. If the container does not become
healthy the script reverts to native by itself and exits non-zero. No file is copied or rewritten: same paths, same uid, same port.

## Upgrade, rollback

- `si-docker.sh upgrade <tag>` or `upgrade --bundle <dir>`: image, backup, `.env` -> `.env.prev`, new tag, recreate, health wait,
  automatic `rollback` on failure.
- `si-docker.sh rollback`: swaps `.env.prev` back and recreates. If the failed version had a newer minor schema, also
  `si-docker.sh restore <pre-upgrade backup>` (schema changes are additive, so an older binary normally tolerates them).
- `si-docker.sh revert-to-native`: `docker compose down`, `systemctl enable --now streamscope`. Same data, same ownership.

## Backup and restore

`si-docker.sh backup [--with-media]`: SQLite online backup (safe while running, WAL included), `/etc/streamscope` (may contain SRT
passphrases and notification credentials: the backup directory is 0700, nothing is printed), `.env`, the `*.json` settings files beside the database; `--with-media` adds captures, evidence,
pq and uploads with rsync. The decode cache is never backed up. `si-docker.sh restore <dir>` stops the service, keeps the live
database as `<db>.pre-restore`, restores database and config and starts again.

## Offline bundle (customers without registry access)

On a Docker host with registry access: `./si-docker.sh offline-bundle <tag> [outdir]` (wraps `make-bundle.sh`) produces
`streaminsight-docker-<tag>.tar.gz` (image tarball, compose, env example, script, host files, upload-server helper, `SHA256SUMS`,
`image-id.txt`, `tag.txt`). On the target: unpack, `./si-docker.sh install --bundle <dir>`; checksums and the image ID are verified.

## SFTP / SMB / NFS upload servers

Not containerised. They keep the host root helper: `sudo /opt/streaminsight-docker/si-docker.sh upload-helper --protocols sftp,smb`
(wraps `packaging/upload-servers/install.sh`). FTP/FTPS stays inside the app (its ports are options of the Upload servers page).

## Build (Kaniko in the k3s cluster, by the deployer)

1. FFmpeg scratch image, once: copy `ff.tar.xz` read-only from the lab (`/tsanalyser/ffmpeg-9.0-stage/ff.tar.xz`) into an empty directory,
   add `ffmpeg-static/SHA256` with its real digest, then `packaging/docker/kaniko/build.sh ffmpeg-static <dir>`.
2. Note `stat -c %Y /usr/local/bin/ffmpeg` on the native host (read-only) = `FFMPEG_MTIME`; pin si-media-base by digest.
3. `BASE_IMAGE=<ecr>/streaminsight/si-media-base@sha256:... FFMPEG_MTIME=<epoch> packaging/docker/kaniko/build.sh streamscope`
   (`DRY_RUN=1` renders the Job only). Tags are immutable `<pyproject version>-<sha7>`.
4. Pull the pushed image on the Docker host and check gate S2 (`getcap` on python keeps `cap_net_bind_service`).

## Test host (shared host with other containers)

`si-docker.sh --test <command>` isolates a test installation: prefix `si-c31-` (project, container `si-c31-streamscope`, journald tag),
home `/opt/si-c31` with `conf/` and `data/` below it, HTTP 18080 and FTP 12121 instead of 80/21, no sysctl, no `daemon.json`, no Docker
restart, no native unit handling. Override with `SI_PREFIX`, `SI_HOME`, `SI_CONF_DIR`, `SI_DATA`, `SI_HTTP_PORT`, `SI_FTP_PORT`, `SI_UID`, `SI_GID`.

1. Create `/opt/si-c31/conf/config.json` with `http_port: 18080` and all paths under `/opt/si-c31/data` (and a copy of test data).
2. `./si-docker.sh --test install --tag <tag>`; `./si-docker.sh --test status`.
3. Finish with `./si-docker.sh --test test-cleanup` (removes only containers labelled `streaminsight.test-prefix=si-c31-`, images this script
   pulled or loaded when no other container uses them, and the project files in `/opt/si-c31`; `--purge-data` removes the whole directory).
   It never runs `prune`, never touches other containers, networks, volumes, images or host settings.
4. The healthcheck reads `SI_HTTP_PORT`; the app itself listens on `http_port` of the config, so keep both equal (preflight warns).
5. Preflight refuses a first install when the HTTP port is already taken, and warns when firewalld is active (open the port yourself).

## Benchmark prerequisites (A/B native vs container, docs/design/cycle31-monolith-docker.md 2.4)

- A Docker host that is not shared with other busy workloads (the test host above carries about 25 unrelated containers: usable for
  functional gates, NOT for the timing pass criteria), same CPU/RAM shape as the lab, NIC on the media VLAN for multicast.
- Native streamscope of the **same version** installed on it, the same `config.json` and a copy of the data (without `cache`), FFmpeg at
  `/usr/local/bin/ffmpeg` identical to the one in the image.
- Only one mode at a time (`si-docker.sh bench-switch native|docker`); alternate A-B-A-B; `sync; echo 3 > /proc/sys/vm/drop_caches` before B2-B4.
- `si-docker.sh bench-prep` records kernel, CPU count, Docker version, image, `rmem_max`, THP and the cgroup paths in
  `/opt/streaminsight-docker/bench/env.txt` and prints the recipe. cgroup v2 required (`cpu.stat`, `memory.peak`).
- `si-loadgen` reachable for the synthetic multicast runs (B1b) and a second host for HTTP latency (B6).

## Troubleshooting

| Symptom | Check |
|---|---|
| never `healthy` | W1 (`/api/healthz`) missing in the image; `docker inspect` health log; `si-docker.sh logs` |
| cannot bind port 80/21 | gate S2: `getcap` on python in the pulled image. `no-new-privileges` must NOT be set (the kernel then ignores the file capability; it was removed from `compose.yaml`; check `compose.override.yaml` too). Alternative: keep it and set host sysctl `net.ipv4.ip_unprivileged_port_start=21` |
| settings cannot be saved in the UI | the config directory is not writable by `SI_UID` (`config.tmp`): `chown <uid> /etc/streamscope` |
| upgrade/rollback keeps the old tag | `compose` reads `$SI_HOME/.env`; check that file's `SI_TAG` and for a `compose.override.yaml` pinning an image |
| no multicast data | `ip maddr show dev <nic>`, `rp_filter`, firewall; same as native |
| root filesystem full | Docker `data-root` must be on the data disk (`host/daemon.json`) |
| files owned by root | `SI_UID/SI_GID` in `.env` must be the data owner; never run the container as root |
