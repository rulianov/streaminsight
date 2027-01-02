# StreamInsight: install the monolith with Docker Compose

Audience: an operator who installs, upgrades and removes the StreamInsight monolith (`streamscope`: receivers, analysis, web UI, SQLite) as **one container** on a dedicated Linux host.

Every command, flag and path below was read from `packaging/docker/si-docker.sh`, `compose.yaml`, `env.example` and `host/*` of this repository. What was run on a real host is listed in section 14 (benchmark and test host, 2026-11-25/26, SRT only). Anything not run, or not confirmable from those files, is marked **UNVERIFIED**.

Conventions:

- `<version>` is the product version (file `VERSION`, currently `2.10.0`); public images are tagged with it. Your own builds may use `<version>-<sha7>` (`<sha7>`: the commit) so that a rebuild gets a new, immutable tag.
- All commands run as root (`sudo -i`) on the Docker host unless stated otherwise. `si-docker.sh` refuses to continue without root (preflight).
- Nothing here needs a password or key in a file. Registry login is done by you, interactively.

---

## 1. What this is, and when to choose it

One container, `network_mode: host`, running as the same uid as a native install, with data on bind mounts at **the same absolute paths** inside and outside the container (`compose.yaml`). Consequences: the URL, ports, `config.json` and database paths of a native install do not change, and going back to native is a service switch, not a data move.

| Choose | When |
|---|---|
| **Docker Compose (this guide)** | One dedicated host, no Kubernetes, you want a pinned, reproducible image (static FFmpeg, SRT and RIST tools inside), simple upgrade and rollback, or an offline bundle for a site without registry access. |
| Kubernetes (`docs/install-guide-k8s.md`) | The microservice form: several services, PostgreSQL, NATS, probes as pods, scaling. A different product shape, not a container of the monolith. |
| Native systemd ([user guide](user-guide.md), Installation) | You already run it, or the host cannot run Docker. |

Not in the container: the SFTP, SMB and NFS upload servers (they stay on the host, section 11). FTP/FTPS upload runs inside the app.

---

## 2. Requirements

| Item | Requirement | Source |
|---|---|---|
| OS | Linux with systemd and journald (the container logs to journald). Tested: Rocky 9.4, kernel 5.14, SELinux enforcing, firewalld active | `compose.yaml`; benchmark host |
| Docker Engine | **>= 24.0.6** (checked by `preflight`) | `si-docker.sh` `MIN_DOCKER` |
| Compose | `docker compose` v2 plugin (tested 2.39.1 with Docker 28.3.3) | `preflight`; benchmark |
| Root | required; the container itself runs as the service uid, not root | `preflight`, `compose.yaml` `user:` |
| `python3`, `curl`, `sort -V`, `ss` | used by the script (`python3` parses `config.json` and does the SQLite backup, `curl` checks `/api/status`) | `si-docker.sh` |
| Docker data-root | **>= 10 GB free** (`preflight`). The image is about 740 MB; a root filesystem is often too small, so `host/daemon.json` puts `data-root` on the data disk (`/tsanalyser/docker`: edit the path to your disk) | `preflight`, `host/daemon.json`, benchmark section 2 |
| Data disk | sized for captures, uploads and cache; metrics are small. The database, `capture_dir`, `upload_dir` and `cache_dir` live under the directory of `database` in `config.json` | [user guide](user-guide.md) Requirements |
| Kernel / sysctl | `net.core.rmem_max = 134217728` (`host/90-streamscope.conf`, installed by `install`). Without it the kernel caps every input's receive buffer at about 208 KiB and packets drop. It cannot be set per container in host network mode | `host/90-streamscope.conf` |
| cgroup v2 | only needed for the benchmark helpers (`bench-prep`) | `si-docker.sh` |
| NIC | an IPv4 address on the interface the inputs use; for multicast the routing and IGMP must reach the host (UNVERIFIED in the container, section 14) | [user guide](user-guide.md) Requirements |
| Ports | TCP `http_port` of `config.json` (80 in `config.example.json`); FTP control and passive ports if the in-app FTP server is on; SRT/RIST listener ports and UDP multicast inputs as configured | `config.example.json`; [user guide](user-guide.md) |
| Firewall | host networking: **host firewall rules apply as for a native install**. `preflight` warns when firewalld is active; open the port yourself, for example `firewall-cmd --add-port=<port>/tcp` (runtime only unless `--permanent`) | `preflight` |
| Registry access | pull the public image from Docker Hub (no login) **or** an offline bundle (section 10) | `si-docker.sh` `image_get` |

One CPU/memory figure from the benchmark: the SRT-only test ran 36 inputs (720 Mb/s) on an 88-CPU, 62 GiB host (section 14). There is no tested minimum size (UNVERIFIED). The compose file sets **no resource limits** on purpose (dedicated host).

---

## 3. Image source

Default image: `docker.io/rulianov/streaminsight-streamscope:2.10.0`, public, x86-64 only. No login and no AWS account. `install` without `--tag` uses that tag. (Pulling it through `si-docker.sh` has not been run on a Docker host; only `--dry-run`.)

Pull manually before the install if you like (otherwise `install` pulls it):

```bash
docker pull docker.io/rulianov/streaminsight-streamscope:2.10.0
```

Another registry or a mirror: export `SI_IMAGE=<registry>/<path>` for every `si-docker.sh` call (it is also stored in `.env`), after `docker login` if it is private. No registry at all: offline bundle (section 10). Building your own image: `packaging/docker/README.md`, "Build".

---

## 4. Fresh install, no existing data

`si-docker.sh install` expects what a native install has: a service user, `config.json`, and a data directory. On a new host create them first. (An existing native install is section 7.)

### 4.1 Get the files

Use a checkout of this repository (`packaging/docker/`) or an unpacked offline bundle; both contain `si-docker.sh`, `compose.yaml`, `env.example` and `host/`. `install` copies `compose.yaml` and the script to `/opt/streaminsight-docker` (`SI_HOME`).

### 4.2 Install Docker

Install Docker Engine >= 24.0.6 and the compose plugin from your distribution or Docker's repository, and enable it (`systemctl enable --now docker`). Check:

```bash
docker version --format '{{.Server.Version}}'
docker compose version
```

### 4.3 Service user and directories

The container runs as the uid:gid of the user `streamscope` (copied into `.env`). If you use another user, export `SI_UID` and `SI_GID` for all `si-docker.sh` calls.

```bash
DATA=/tsanalyser/lib/streamscope                 # the directory of "database" in config.json; change both together
useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin streamscope
install -d -o streamscope -g streamscope "$DATA"
install -d -o streamscope -g streamscope /etc/streamscope
```

Both directories must exist and belong to that user before the first start. Docker would otherwise create a missing bind source as `root`, and the app could not write to it. The app creates `captures/`, `uploads/` and `cache/` below `DATA` on first use ([user guide](user-guide.md), step 2). **The directory holding `config.json` must be writable by the uid**: the app saves settings through `config.tmp` in the same directory (`preflight` warns when it is not).

### 4.4 config.json

```bash
cp config.example.json /etc/streamscope/config.json      # from the repository root or bundle
chown streamscope:streamscope /etc/streamscope/config.json
$EDITOR /etc/streamscope/config.json
```

Check these keys (defaults are in `config.example.json`):

- `database`, `capture_dir`, `upload_dir`, `cache_dir`: absolute paths. Keep them below one data root (default `/tsanalyser/lib/streamscope/...`). Directories **outside** that root (`media_dirs`, a `capture_dir` elsewhere) are bind-mounted automatically: `install` writes them into `compose.override.yaml` with `:rslave`. They must exist before the start.
- `http_port` (default 80) and `http_bind`. The container binds low ports through the file capability `NET_BIND_SERVICE` (`compose.yaml`).
- `rcvbuf_bytes` (default 134217728): needs the host `rmem_max` of section 2.
- `streams`: the example has one disabled input. You can leave it and add inputs in the UI (**+ Add input**) or by XLSX import.

The file may later hold SRT passphrases and notification credentials. Keep it `0600`/owner-only if you can; `si-docker.sh` parses it and never prints values.

### 4.5 Look first: `--dry-run`

`--dry-run` prints every command and changes nothing. It still reads `config.json` (preflight), so do 4.3 and 4.4 first.

```bash
cd packaging/docker                  # or the unpacked bundle directory
./si-docker.sh --dry-run install
```

Read the output: the `.env` it would render (image, tag, uid:gid, time zone, data root), the sysctl and `daemon.json` steps, `docker pull`, `docker compose ... up -d`, and the health wait. External checks that need Docker are printed as `[dry-run] would check: ...`.

### 4.6 Install

```bash
./si-docker.sh install                 # or: install --tag <version>-<sha7>
```

(add `--yes` to skip the confirmation question; with your own user: `SI_UID=<uid> SI_GID=<gid> ./si-docker.sh install ...`; inside `sudo` pass the variables as `sudo SI_UID=... ./si-docker.sh ...`.)

In order, `install`: runs preflight (root, Docker version, compose, 10 GB free in data-root, port free, `rmem_max`, config directory writable, user exists); installs `compose.yaml` and the script into `/opt/streaminsight-docker`; installs `/etc/sysctl.d/90-streamscope.conf` and runs `sysctl --system`; writes `/etc/docker/daemon.json` **only if it does not exist** (an existing different file is shown as a diff and left alone; after writing a new one restart Docker with `systemctl restart docker` before the image is loaded; the script asks); pulls (or loads) the image; renders `/opt/streaminsight-docker/.env` (and `compose.override.yaml` when needed); runs `docker compose up -d`; waits up to 240 s (`SI_HEALTH_WAIT`) for the container to be `healthy` and `GET /api/status` to answer.

Files left on the host:

| Path | Content |
|---|---|
| `/opt/streaminsight-docker/{compose.yaml,.env,si-docker.sh}` | run definition, settings (no secrets), the script |
| `/opt/streaminsight-docker/.env.prev`, `.env.failed` | previous settings after an upgrade, and the failed ones after a rollback |
| `/opt/streaminsight-docker/compose.override.yaml` | extra bind mounts derived from `config.json` (only when needed) |
| `/opt/streaminsight-docker/backups/<timestamp>/` | backups, directory mode `0700` |
| `/opt/streaminsight-docker/tmp` | the container's `/tmp` (the root filesystem of the container is read-only) |
| `/etc/sysctl.d/90-streamscope.conf`, `/etc/docker/daemon.json` | host settings |

The container (`compose.yaml`): `read_only: true`, all capabilities dropped except `NET_BIND_SERVICE`, `stop_grace_period: 90s`, `restart: unless-stopped`, `shm_size: 1g`, `nofile` 65536/524288, journald logging, a healthcheck that calls `GET /api/healthz`.

Time zone: `SI_TZ` is taken from `timedatectl show -p Timezone --value` (fallback UTC) at install time; set `SI_TZ=<IANA name>` before `install` to override. To change it later: `SI_TZ=<IANA name> ./si-docker.sh reconfigure` (the value in `.env` is kept otherwise; the change was not run: UNVERIFIED).

---

## 5. Verify the install

| # | Check | Command | Expected |
|---|---|---|---|
| 1 | Container healthy | `./si-docker.sh status` | image tag as installed, `health=healthy` |
| 2 | Liveness | `curl -s http://127.0.0.1:<http_port>/api/healthz` | `{"status": "ok", "version": "<version>", "deployment": "docker"}` (the `deployment` field is `docker` in the container, `native` otherwise; read from `app.py`) |
| 3 | Status API | `curl -s http://127.0.0.1:<http_port>/api/status \| head -c 300` | JSON, no error |
| 4 | UI | open `http://<host>:<http_port>/` | page loads; `GET /api/health` reports `deployment: docker` and the image (benchmark section 4) |
| 5 | Logs | `./si-docker.sh logs` | only the start line (`StreamInsight listening on http://0.0.0.0:<port>`), no traceback |
| 6 | SRT input | UI **+ Add input**, URL e.g. `srt://<source>:<port>` (caller) or `srt://:<port>` (listener), enable it | state `running` within about a minute; the SRT window shows RTT and loss counters (they need `srt-live-transmit`, present in the image). `lag_ms` is empty for SRT/RIST by design |
| 7 | Receive buffer | UI Overview > Receive buffer | requested vs granted; granted lower than requested means `rmem_max` is not applied: `sysctl net.core.rmem_max` |
| 8 | Capture | UI input > record, or `POST /api/capture {"stream_id":"<id>","mode":"record","duration_s":60,"analyze":true}` (README "Capturing a live input") | a `.ts` file appears in `capture_dir`, owned by the service uid |
| 9 | Upload | TS Analyzer: choose a transport-stream file, fill the details dialog, Upload | file in `upload_dir`, analysis runs. (The upload flow was not part of the Docker benchmark: UNVERIFIED in the container) |
| 10 | Ownership | `ls -ln <data root>` | files owned by the `SI_UID` in `.env`, never root |
| 11 | Survives restart | `docker restart streamscope`, then check 1 | healthy again within the 120 s start period (UNVERIFIED as a documented drill; the 90 s stop grace and `restart: unless-stopped` are in `compose.yaml`) |

---

## 6. Day-to-day commands

```bash
cd /opt/streaminsight-docker
./si-docker.sh status                # compose ps + image, health, start time
./si-docker.sh logs -f               # journalctl -t streamscope -f ; no argument = last 200 lines
./si-docker.sh stop                  # docker compose stop (graceful, up to 90 s)
./si-docker.sh start                 # docker compose up -d
./si-docker.sh reconfigure           # re-render .env and compose.override.yaml from config.json, recreate, wait for health
```

Run `reconfigure` after you change a path in `config.json` (for example a new `media_dirs` entry), so the extra bind mount is added.

---

## 7. Migrate from a native systemd install

The container uses the same `config.json`, database, data directory, uid and port as the native unit `streamscope`. Nothing is copied or rewritten.

```bash
cd packaging/docker
./si-docker.sh --dry-run migrate-from-native --tag <version>-<sha7>      # read the plan
./si-docker.sh migrate-from-native --tag <version>-<sha7>
```

Order: preflight, image, `.env`, online SQLite backup plus a copy of `/etc/streamscope` into `/opt/streaminsight-docker/backups/<timestamp>`, `systemctl stop streamscope` (graceful, up to 90 s), `systemctl disable streamscope` (the unit file stays), `docker compose up -d`, health wait. **If the container does not become healthy the script reverts to native by itself** and exits non-zero.

Check section 5 afterwards, plus: the inputs of the native install are all listed and running; alarms and history are present (same database).

Go back later: `./si-docker.sh revert-to-native` (`docker compose down`, `systemctl enable --now streamscope`). If the container ran a newer minor version, the database may carry additive schema changes; restore the backup if the older binary misbehaves (section 9).

Do not run both at once: two receivers on the same ports and the same SQLite file. `install` refuses while the native unit is active (`use migrate-from-native`).

---

## 8. Upgrade and rollback

```bash
./si-docker.sh --dry-run upgrade <version>-<sha7>
./si-docker.sh upgrade <version>-<sha7>              # or: upgrade --bundle <unpacked bundle dir>
```

`upgrade`: gets the image (already present locally means no pull: tags are immutable), takes a backup, replaces `compose.yaml` and the installed script with those next to the script you run (so run it from the checkout or bundle of the **new** release; the old `compose.yaml` is kept as `compose.yaml.prev`, local changes belong in `compose.override.yaml`), writes the new tag into `.env` (the old file becomes `.env.prev`), recreates the container, waits for health. On failure it **rolls back by itself** (`.env.prev` back, container recreated) and exits non-zero.

Manual rollback: `./si-docker.sh rollback` (swaps `.env.prev` back, the failed file is kept as `.env.failed`). If the failed version had a newer minor schema and the old one misbehaves, also restore the pre-upgrade database: `./si-docker.sh restore <backup dir>` (schema changes are additive, so an older binary normally tolerates them).

After a rollback `.env.prev` is gone, so a second rollback is not possible. Keep the old image on the host: the script never removes images outside `test-cleanup`.

---

## 9. Backup and restore

```bash
./si-docker.sh backup                  # database (SQLite online backup, safe while running), /etc/streamscope, .env, the settings files beside the database
./si-docker.sh backup --with-media     # plus captures, pq, uploads and evidence (rsync from <data root>)
```

Target: `/opt/streaminsight-docker/backups/<timestamp>/` (0700; the config copy can hold passphrases and notification credentials; nothing is printed). The decode cache is never backed up. Copy backups to another host yourself; they are on the same disk as the data.

```bash
./si-docker.sh restore /opt/streaminsight-docker/backups/<timestamp>
```

Asks for confirmation, stops the container, keeps the live database as `<db>.pre-restore`, removes `-wal`/`-shm`, restores the database, `/etc/streamscope` and the settings files (notifications, webhooks, mutes, incident messages, share links, ingest), starts and waits for health. Restore to a fresh host: install first (section 4), then `restore` from a copied backup directory.

---

## 10. Offline bundle (no registry access on the target)

On a Docker host that can pull the image:

```bash
./si-docker.sh offline-bundle <version>-<sha7> /path/to/out       # wraps make-bundle.sh; DRY_RUN=1 is honoured with --dry-run
```

Result: `streaminsight-docker-<tag>.tar.gz` holding `image.tar.gz` (`docker save`), `compose.yaml`, `env.example`, `si-docker.sh`, `host/`, `upload-servers/`, `tag.txt`, `image-id.txt`, `README.md`, `SHA256SUMS`. On the target:

```bash
tar -xzf streaminsight-docker-<tag>.tar.gz && cd streaminsight-docker-<tag>
./si-docker.sh verify-bundle .                      # sha256sum -c SHA256SUMS
./si-docker.sh --dry-run install --bundle .
./si-docker.sh install --bundle .                   # or: upgrade --bundle .
```

The image ID after `docker load` is compared with `image-id.txt`; a mismatch aborts. The Docker packages themselves are not in the bundle.

---

## 11. SFTP, SMB and NFS upload servers

Not containerised. They are installed on the host by an admin with `packaging/upload-servers/install.sh` (`--protocols sftp,ftp,smb,nfs`, `--inbox DIR`, `--networks CIDR,...`; `--help` lists them). `si-docker.sh upload-helper [args]` is a wrapper for it, but it looks for the script at `<script dir>/../upload-servers/install.sh`: it works from a repository checkout (`packaging/docker/si-docker.sh`), **not from the copy in `/opt/streaminsight-docker`, and not from a bundle** (there `upload-servers/` is inside the bundle directory). Run `upload-servers/install.sh` directly from the checkout or bundle instead. The installer also installs `pyftpdlib` into a Python venv (`--venv`, default `/opt/streamscope/venv`), which does not exist in the Docker form: how these servers combine with the container is **UNVERIFIED**. FTP/FTPS stays inside the app (its ports are options of the Upload servers page).

---

## 12. Logs

The container logs to journald with the tag `streamscope`:

```bash
journalctl -t streamscope -n 200 --no-pager       # same as ./si-docker.sh logs
journalctl -t streamscope -f
docker inspect --format '{{json .State.Health}}' streamscope | head -c 1000
```

Without journald, put the logging driver `local` into a `compose.override.yaml` (`preflight` warns when `journalctl` is missing). The app's own events and alarms are in the UI.

---

## 13. Uninstall

There is no uninstall command (the `test-cleanup` command works only with a test prefix). Manual sequence; **UNVERIFIED as a script**, each step is plain Docker/systemd:

```bash
cd /opt/streaminsight-docker
./si-docker.sh backup                                  # keep a copy first
docker compose --project-directory /opt/streaminsight-docker --env-file .env -f compose.yaml down
# optional: go back to native instead of removing: systemctl enable --now streamscope
docker image rm <image>:<tag>                          # tags are listed in .env and in .images
rm -f /etc/sysctl.d/90-streamscope.conf && sysctl --system >/dev/null      # only if nothing else needs it
# /etc/docker/daemon.json: remove only if si-docker.sh wrote it (data-root, log-driver, live-restore)
# data and config are yours to keep or delete: <data root> and /etc/streamscope
rm -rf /opt/streaminsight-docker                       # also removes backups/: copy them away first
```

---

## 14. Known limits and evidence

Source: `docs/design/cycle31-benchmark-results.md` (tester, 2026-11-25/26, shared Rocky 9.4 host, 88 CPUs, 62 GiB, 1 GbE, monolith 0.22.2, the image built on the test host).

What was **shown** (SRT only, container against a native control built from the same image root filesystem, A-B-A-B):

- 14, 28 and 36 live SRT inputs (322, 644 and 720 Mb/s): CPU of the service -0.1 % / +1.1 % / +1.4 % (docker against native mean; run-to-run range of one mode 1.8 to 4.0 %), memory -0.5 to -1 %, 0 socket drops, 0 `RcvbufErrors`, 0 receiver restarts, per-input bitrate within 0.02 to 0.06 %, capture of 14 inputs for 120 s byte-identical with 0 CC errors in 25.7 M packets, sequential write -1.3 %, idle CPU not higher, runtime overhead about 0.1 % of one core and about +22 MB RSS, HTTP API latency the same. Conclusion of the report: no measurable cost for SRT ingest, capture, disk, media jobs, idle and API ("GO with changes").
- Frame index CPU +5.3 % (wall time -6.9 %) and the 36-input CC counts (+10 % on the mean, inside a native range of 328 to 536 per input-hour) were not cleanly resolved.

What is **not verified**:

- **Multicast ingest** in the container (IGMP, `SO_RCVBUF` against the host sysctl, `RcvbufErrors`, loss and jitter): the test host had no multicast access. Required before a go-live on multicast sites.
- **PQ 4K** (picture quality: peak memory `memory.peak`, wall time, score identity): no reference media.
- Frame index on an HEVC reference (an MPEG-2 capture was used), the design's 60-minute runs, the lab toolchain (static FFmpeg n9.0.2-39 against the FFmpeg 9.0.2 in `si-media-base`), and a quiet dedicated host. RIST, FTP/SFTP/SMB uploads and the notification channels were not part of the benchmark.
- Receiver lag (`lag_ms`) is empty for SRT/RIST by design (srt-live-transmit re-buffers); the criterion only applies to UDP inputs.

Defects found in that test (P1 to P7) and their effect on this guide:

| # | Finding | Effect for the operator |
|---|---|---|
| P1 | The ECR repositories `streaminsight/streamscope` and `streaminsight/ffmpeg-static` were deleted by the 2026-11-16 cleanup and must be recreated, with `ffmpeg-static` rebuilt from the lab's `ff.tar.xz` | The image tag of section 3 exists only after the main session rebuilt and pushed it (this guide describes that final state) |
| P2 | `bench-prep` and `bench-switch` do not work in `--test` mode or without a systemd unit `streamscope` | Benchmark helpers only; not needed for operation |
| P3 | Design B1a asked for lag p50/p99 of SRT; `lag_ms` is null for SRT/RIST | see above |
| P4 | A 1 GbE host cannot take 42 inputs at the lab mix (966 Mb/s) | keep NIC receive below about 75 % |
| P5 | firewalld blocks `SI_HTTP_PORT` for a request from another host (only the preflight warning) | open the port, or use `ssh -L` for a test |
| P6 | After `compose stop` the exited container shows `unhealthy` | cosmetic; `./si-docker.sh status` after `stop` prints it |
| P7 | `prepare-context.sh` with macOS `tar` prints `LIBARCHIVE.xattr` warnings | harmless; use `COPYFILE_DISABLE=1 tar --no-xattrs` |

Other limits read from the files:

- `compose.yaml` has no `no-new-privileges` on purpose: with it the kernel ignores the file capability on python and the non-root uid cannot bind ports 80 and 21. Alternative: keep it and set the host sysctl `net.ipv4.ip_unprivileged_port_start=21`.
- SELinux: the benchmark host was enforcing and the install passed with the bind mounts as rendered (no `:Z` label). Other policies: UNVERIFIED.
- `/etc/docker/daemon.json` of the repository sets `live-restore: true` and `log-driver: journald`; hosts that already have a daemon.json get a diff, not an overwrite.

---

## 15. Troubleshooting

| Symptom | Cause and check |
|---|---|
| `preflight failed: root privileges` | run as root; with `sudo` pass `SI_*` variables on the command line |
| `config not found: /etc/streamscope/config.json` | create it first (4.4); `--dry-run` also needs it |
| `user streamscope not found` | create the user (4.3) or export `SI_UID`/`SI_GID` |
| `install: the native service streamscope is running` | use `migrate-from-native`, or stop and disable the native unit |
| `TCP port N is already in use on this host` | another process holds the port; change `http_port` in `config.json` (and `SI_HTTP_PORT`) |
| `Docker data-root has >= 10 GB free` fails | move `data-root` to the data disk (`host/daemon.json`, restart Docker) |
| warning `rmem_max=... < rcvbuf_bytes` | the sysctl file was not applied: `sysctl --system`; `sysctl net.core.rmem_max` must be 134217728 |
| never `healthy`, "container not healthy after 240s" | `docker inspect --format '{{json .State.Health}}' streamscope`, `./si-docker.sh logs`; the healthcheck calls `/api/healthz` on the port from `config.json` (or `SI_HTTP_PORT`): an image without that endpoint never becomes healthy |
| cannot bind port 80 or 21 | the file capability on python in the image (`getcap`); `no-new-privileges` must not be set (check `compose.override.yaml`) |
| settings cannot be saved in the UI | the config directory is not writable by the uid: `chown <uid> /etc/streamscope` |
| files owned by root | `SI_UID`/`SI_GID` in `.env` must be the data owner; never run the container as root; create the data directory before the first start |
| upgrade or rollback keeps the old tag | compose reads `/opt/streaminsight-docker/.env`: check `SI_TAG` there and for an image pin in `compose.override.yaml` |
| `ImagePullBackOff`-like "no basic auth credentials" on pull | ECR token expired (12 h): log in again, or use a bundle |
| no multicast data | `ip maddr show dev <nic>`, `rp_filter`, host firewall; same checks as native; multicast in the container is UNVERIFIED |
| firewall blocks the UI | firewalld: `firewall-cmd --add-port=<http_port>/tcp` |
| root filesystem full | Docker `data-root` is on the root disk: move it (section 2) |
