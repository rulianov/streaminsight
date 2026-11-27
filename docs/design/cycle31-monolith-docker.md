# Cycle 31: run the monolith (streamscope) as a Docker deployment

Status: design and feasibility only (no production code). Author: architect, 2026-11-25.
Scope: the Python monolith `streamscope` (`./src`, version 0.20.1 in `pyproject.toml`) on one dedicated host. Not in scope:
the Kubernetes microservice release (it is unchanged), multi-stream capture (cycle 30, parallel architect).
Shared files (`docs/migration-plan.md`, `deploy/README.md`, `CLAUDE.md`) are not touched here; section 9 lists what the main
session may want to copy into them.

Evidence sources: `./src`, `packaging/`, `Dockerfile`, `build-context/legacy-core/Dockerfile`, `services/si-media-base/Dockerfile`,
`deploy/legacy-core/values.yaml`, cycle documents, and a **read-only** inspection of the lab host 192.0.2.159 on 2026-11-25
(`systemctl cat`, `ps`, `ss`, `sysctl`, `ip maddr`, `/proc/<pid>/{limits,status,cgroup,mountinfo}`, `curl localhost/api/*`).
Nothing was changed on any host. External facts carry their source URL; "single source" is marked where it applies.

---

## 0. Decision in one paragraph

**GO with conditions.** The monolith is a good fit for one container on a dedicated host with **host networking**: multicast,
IGMP joins on a named NIC, UDP receive buffers, SRT/RIST and the HTTP/FTP ports then use exactly the same kernel network stack as
today (no veth, no NAT, no bridge), CPU and memory run without cgroup limits (the native service already runs in a cgroup v2
slice, `0::/system.slice/streamscope.service`), and all data stays on the same ext4 data disk through bind mounts at the **same
absolute paths** (no overlay2 in the data path, no data migration, trivial rollback). The repository already runs this exact
image shape in Kubernetes (`legacy-core`: monolith + `si-media-base`, `hostNetwork: true`), and the cycle 12 shadow test showed
containerised receivers on host networking matching native bitrate within 0.0007 % with identical CC/TEI/sync counts and 0
socket drops (`archive/cycles-0-25:docs/cycle12-shadow-final.md`). The expected performance cost is "none" for networking, disk and memory and
"small, below measurement noise" for CPU (seccomp filter per syscall). The conditions are: (1) the A/B benchmark of section 3
passes on a Docker-capable copy of the lab host (no Docker host exists today, section 7.4); (2) the image ships the **same
static FFmpeg build** the native install uses (otherwise PQ timing and the media cache key change, section 2.3); (3) Docker's
`data-root` moves to the data disk (the lab root filesystem has 1.1 GB free); (4) the five small code changes of section 6.2.

---

## 1. How the monolith runs today (lab host, read-only inspection)

### 1.1 Host and service

| Item | Observed on 192.0.2.159 | Source / command |
|---|---|---|
| OS / kernel | Rocky Linux 9.8, kernel 5.14.0-687 (EL9), SELinux **Enforcing**, firewalld **inactive** | `/etc/os-release`, `getenforce`, `systemctl is-active firewalld` |
| Shape | VMware VM, 20 vCPU, 31 GiB RAM, swap 1 GiB (2 MiB used), THP `always`, no cpufreq governor (VM), no GPU (`/dev/dri` is the VMware SVGA device; no code path uses it) | `nproc`, `free`, `swapon`, `/sys/kernel/mm/transparent_hugepage/enabled` |
| Disks | `/` = 7.2 GB ext4, **85 % used, 1.1 GB free**; `/tsanalyser` = 98 GB ext4 (`/dev/sdb1`), 80 % used | `df -hT` |
| NICs | `ens192` 192.0.2.159/24 (management, HTTP); `ens224` 203.0.113.14/24 (media VLAN, multicast) | `ip -br addr` |
| Multicast | 6 groups joined on `ens224` (233.30-36.x.x), receivers bound to `0.0.0.0:50000` with `IP_MULTICAST_ALL=0` | `ip maddr`, `ss -lnup`, `monitor.py:392-399, 615-621` |
| Unit | `/etc/systemd/system/streamscope.service`: `User=streamscope` (uid/gid 996), `ExecStart=/opt/streamscope/venv/bin/streamscope --config /etc/streamscope/config.json`, `Restart=on-failure`, `NoNewPrivileges`, `PrivateTmp`, `ProtectSystem=strict`, `ReadWritePaths=/tsanalyser/lib/streamscope /etc/streamscope`, `AmbientCapabilities=CAP_NET_RAW CAP_NET_BIND_SERVICE`; drop-in `50-graceful-stop.conf`: `KillMode=mixed`, `TimeoutStopSec=90` | `systemctl cat streamscope` |
| Effective caps | `CapEff=0x2400` = `NET_BIND_SERVICE` + `NET_RAW` | `/proc/<pid>/status` |
| Limits | `nofile` soft 1024 / hard 524288, `nproc` 127141, memlock 8 MiB | `/proc/<pid>/limits` |
| Second unit | `streamscope-upload-servers.path` active (watches the desired-state file), `.service` oneshot as root; `/etc/streamscope-helper/` exists but is **empty** (no `policy.json`), so SFTP/SMB/NFS upload servers are not enabled on the lab | `systemctl cat`, `ls` |
| Time | `America/New_York`, chronyd synchronised; LANG `en_US.UTF-8` | `timedatectl`, `locale` |
| Logs | stdout/stderr to journald (35.7 MB journal total; about 6 lines/hour from the service; `access_log: false`) | `journalctl` |

### 1.2 Processes and threads (steady state, 16 inputs)

- 1 main process `streamscope` (52 threads, 229 MB RSS): `ThreadingHTTPServer` on `0.0.0.0:80` (`app.py:1254`), health
  sampler, disk scanner, cache cleaner, notification sender, job threads.
- 15 receiver children via `multiprocessing.get_context("spawn")` (`receiver.py:218`), 22-24 threads each, 110-480 MB RSS,
  3-29 % CPU each; plus the multiprocessing `resource_tracker`.
- 9 `srt-live-transmit` grandchildren (`/usr/bin`, EL9 RPM `srt-1.4.4`, `-statsout:/dev/fd/N`) and 1 `ristreceiver`
  (`rist-tools-0.2.7` RPM).
- On demand: `ffmpeg`/`ffprobe` (`/usr/local/bin`, **static build** `n9.0.2-39-g7adfbe40dc-20261030`, 166 MB each, with
  libvmaf, libsrt, librist), `ccextractor` (`/usr/local/bin`, 0.94 hand-built), `tesseract` (`/usr/bin`, EL9 RPM),
  `nice`/`ionice` (`media.py:22-23`), `python -m streamscope.ftpserver` (FTP/FTPS child, pyftpdlib, port 21, passive
  50000-50049, `upload_servers.py`), PQ scoring processes (`pq.py`, peak about 9 GiB for 4K jobs, per the task brief).
- Load average about 2 on 20 vCPU; host CPU 8.5 %; 26 GB of 31 GB available.

### 1.3 Ports

| Port | Proto | Owner | Note |
|---|---|---|---|
| 80 | TCP | main process | `http_port: 80` in config.json; needs `CAP_NET_BIND_SERVICE` |
| 21 + 50000-50049 | TCP | FTP child (when enabled) | needs `CAP_NET_BIND_SERVICE` for 21 |
| 50000 (and others) | UDP | receivers | multicast group ports; ephemeral UDP for SRT/RIST callers |
| 22 / 445 / 2049 | TCP | host sshd / smbd / nfsd | only when the root helper enables SFTP/SMB/NFS upload servers |

### 1.4 Data and configuration

| Path (lab) | Content | Size |
|---|---|---|
| `/etc/streamscope/config.json` (0640 streamscope) | 12 keys: `http_bind`, `http_port`, `database`, `capture_dir`, `upload_dir`, `cache_dir`, `media_dirs` (empty), `rcvbuf_bytes` (128 MiB), `retention_days`, `max_upload_bytes`, `access_log`, `streams` (16: 6 udp multicast with `interface`, 9 srt, 1 rist; may hold SRT `passphrase`) | 7 KB |
| `/etc/streamscope/upload-servers.json`, `upload-servers.secrets.json` | desired state and pending passwords of the upload servers (written by the app) | absent on the lab |
| `/tsanalyser/lib/streamscope/streamscope.db` (+ `-wal`, `-shm`) | SQLite catalog, metrics, events, capture meta (**absolute paths**) | 5.9 GB + 527 MB WAL |
| `.../captures` | recordings | 2.0 GB |
| `.../cache` (`align`, `alignment`, `audio`, `frames`, `hdr`, `index`, `media-jobs`, `pq-jobs`, `proxy`) | decode cache; keyed by FFmpeg path, size and mtime (`media.py:_decoder_revision`) | 11 GB |
| `.../pq` (`inbox`, `outputs`, `references`, `reports`) | PQ library and results | 4.6 GB |
| `.../uploads` | uploaded files | 8.2 GB |
| `.../reports`, `notifications.json` | report output, notification state | < 1 MB |
| `/tmp` (PrivateTmp, on the **root** filesystem) | thumbnails, decode slices, PSI export work, job JSON (`monitor.py:1738`, `media.py:1672/1818`, `pq_frames.py:46`, `psi_export.py:101`, `worker.py:25`) | transient |

Host settings that matter: `net.core.rmem_max=134217728` (`/etc/sysctl.d/90-streamscope.conf`), `rp_filter` all=0 /
ens224=1 (effective 1, works because sources are on-link), `igmp_max_memberships=20`, `netdev_max_backlog=1000`.
No hugepage reservation, no IRQ affinity tuning (irqbalance runs), no CPU pinning.

### 1.5 Differences between deployed and source (report, not guessed)

| # | Deployed (lab) | `./src` / repo | Impact on this cycle |
|---|---|---|---|
| X1 | streamscope **0.18.0** (wheel from `/tsanalyser/streaminsight-0180-release`, `/api/health` says 0.18.0) | 0.20.1 | Benchmark must run the same version in both modes (install 0.20.x natively on the test host). |
| X2 | Python 3.11.13 venv | images use Python 3.12 (D6 in the migration plan; the legacy unit tests pass on 3.12) | small; covered by the A/B benchmark. |
| X3 | static FFmpeg n9.0.2-39 (BtbN-style `ffbuild` cross build, 166 MB, not an RPM; tarball staged in `/tsanalyser/ffmpeg-9.0-stage/ff.tar.xz`) | `si-media-base` compiles FFmpeg 9.0.2 itself with a smaller feature set | **decisive** for PQ timing and the cache key: section 2.3. |
| X4 | SRT 1.4.4 and rist-tools 0.2.7 (EL9 RPMs) | `si-media-base`: SRT 1.5.4, librist 0.2.11 | newer is what the k8s probes already run (cycle 12 shadow passed); benchmark covers it. |
| X5 | `/opt/streamscope/source` is a stale 0.14.0 tree; the venv is what runs | - | the native install has no single source of truth for its toolchain: an argument for the image. |
| X6 | `KillMode`/`TimeoutStopSec` live in a drop-in | `streamscope.service` in the repo has them inline | same behaviour (D4 of the migration plan). |
| X7 | HTTP on port 80, data under `/tsanalyser/lib/streamscope` | root `Dockerfile` and README: 8098, `/var/lib/streamscope` | D5; the Docker design keeps the **deployed** values. |
| X8 | root `Dockerfile` installs Debian `ffmpeg` only | - | it cannot reproduce the runtime (D7); it is replaced, not reused (section 5). |
| X9 | `CAP_NET_RAW` granted | no code uses raw sockets; cycle 12 R1 proved timestamps and drop counters need no capability | drop `NET_RAW` in the container. |

**Host features listed in the brief that do not exist in the monolith:** there is no time-zone setter, no system-update or
restart button, no log viewer and no "restart service" action in `./src` (grep of `app.py`, `health.py`, `static/app.js` for
`systemctl`, `journalctl`, `timedatectl`, `dnf`, `reboot`: no hits). Those are in the microservice admin page (cycle 18), not
here. What the monolith does touch on the host is listed in section 4.3.

---

## 2. Performance impact of containerising

### 2.1 Why the cost is near zero

Docker's host network driver shares the host network namespace: no veth, no NAT, no userland proxy
([docs.docker.com host driver](https://docs.docker.com/engine/network/drivers/host/)). Sockets, `IP_ADD_MEMBERSHIP` on
`ens224`, `SO_RCVBUF` (capped by the host's `rmem_max`), `SO_TIMESTAMPNS`, `/proc/net/snmp` and `/proc/net/softnet_stat` are
the host's. Namespaces (mount, pid, ipc, uts) add no per-operation cost; cgroup v2 accounting is already paid by the native
systemd service. The remaining differences are the default seccomp BPF filter on each syscall, bind-mount path lookups (same
ext4, no overlay2), the Docker log pipe, and the toolchain inside the image.

### 2.2 Aspect table

| Aspect | Native | Container (proposed) | Expected impact | Mitigation | How to verify |
|---|---|---|---|---|---|
| Network path, multicast, IGMP on a named NIC | host stack | `network_mode: host`; `interface` names resolve with `SIOCGIFADDR` on host NICs (`monitor.py:503-531`) | **none** | - | B1: `ip maddr show dev ens224` shows the groups; per-input bitrate/CC equal |
| UDP receive buffers | `rmem_max` 128 MiB host sysctl | same host sysctl; `net.core.*` cannot be set per container and `net.*` sysctls are refused in the host namespace ([moby#30778](https://github.com/moby/moby/issues/30778)) | **none** | installer keeps `/etc/sysctl.d/90-streamscope.conf` | B1: `getsockopt(SO_RCVBUF)` = 256 MiB in `/api/health` receivers; `RcvbufErrors` delta 0 |
| SRT/RIST latency, jitter | userspace UDP, host stack | same; tools SRT 1.5.4 / librist 0.2.11 (X4) | **none** (network), small (tool version) | keep the probe-proven versions | B1: srt stats `pktRcvLoss`/`pktRcvDrop`/RTT per input |
| CPU | no limit, CFS default | no `--cpus`, no cpuset; default seccomp filter | **small** (well below 1 % at about 16k recv syscalls/s) | if B1/B5 fail on CPU only: `security_opt: seccomp=unconfined` (keep off by default) | B1/B5: cgroup `cpu.stat usage_usec` of the service cgroup vs the container cgroup |
| Memory, OOM | no limit; global OOM killer | no limit (`deploy.resources` absent); `oom_score_adj` 0 (same) | **none** | optional `oom_score_adj` later | B2: peak `memory.peak` of the cgroup during the 4K PQ job |
| Swap | host swap 1 GiB | same (no `memswap_limit`) | none | - | - |
| Disk I/O (SQLite WAL, captures, cache) | ext4 `/tsanalyser` | **bind mounts at the same paths** on the same ext4; overlay2 holds only the read-only image | **none** | never put data in the image layer or a named volume on the root disk | B3: capture MB/s; SQLite insert rate in B1 |
| `/tmp` | PrivateTmp on the root ext4 | bind `${SI_HOME}/tmp` (data disk) to `/tmp`; not tmpfs (RAM) | none (better: off the 1.1 GB root fs) | - | B4: thumbnail and frame timings |
| Image storage | - | `data-root` on `/tsanalyser/docker` (`/etc/docker/daemon.json`, [dockerd reference](https://docs.docker.com/reference/cli/dockerd/)) | none | **required**: the root fs has 1.1 GB free | install gate I3 |
| File descriptors | soft 1024 / hard 524288 | Docker 29 with containerd 2.x gives containers soft 1024 unless set ([Docker Engine release notes](https://docs.docker.com/engine/release-notes/), [containerd 2.0](https://containerd.io/docs/2.2/containerd-2.0/)); set `ulimits.nofile: 65536/524288` | none (more headroom; the app uses no `select()`) | compose `ulimits` | `/proc/<pid>/limits` inside the container |
| Clock, time sync | chronyd on host | same clock (no time namespace); `TZ` env + `/etc/localtime` ro | none | installer copies the host zone | gate F6: `/api/health` `server_time_zone` |
| Logging | journald | `logging.driver: journald`, `tag: streamscope` (`journalctl -t streamscope` keeps working) ([logging drivers](https://docs.docker.com/engine/logging/configure/)) | none (6 lines/hour) | `local` driver as fallback, never unrotated `json-file` | B5 idle CPU of dockerd/containerd/shim |
| Process supervision, stop | systemd, `KillMode=mixed`, 90 s | `init: true` (tini reaps orphaned `srt-live-transmit`/`ffmpeg`), `stop_grace_period: 90s`, `restart: unless-stopped`, dockerd `live-restore: true` | none | - | gate F8: `SERVICE_STOP` event written on `si-docker.sh stop` |
| Healthcheck | none | `GET /api/healthz` every 30 s (new, cheap; `/api/health` costs about 100 ms and 37 KB) | none | - | B5 |
| Toolchain (FFmpeg) | static n9.0.2-39 | **the same static binaries** copied into the image at `/usr/local/bin` with the original mtime | none | see 2.3 | B2 scores bit-identical; cache key unchanged (gate M4) |
| Python | 3.11 venv | 3.12 | small (+/- a few %) | - | B2/B4 |

### 2.3 FFmpeg in the image: decision

The image is built on `si-media-base` (SRT, librist, ccextractor, tesseract, tini: shared with the microservice release), but
`ffmpeg` and `ffprobe` are **replaced by the same static build the native install uses** (n9.0.2-39-g7adfbe40dc-20261030).
Reasons: (1) PQ wall time and VMAF scores then compare like for like, so the benchmark measures containerisation and not two
FFmpeg builds; (2) `media._decoder_revision()` keys the 11 GB cache on FFmpeg path, size and mtime; identical path
`/usr/local/bin/ffmpeg`, size 173534088 and mtime keep every cache entry valid after migration (otherwise all entries become
orphans and are re-decoded on demand); (3) the static build enables far more libraries than `si-media-base` (configure lines
differ), so any decode difference is avoided rather than tested. Because BtbN-style daily builds are rotated
off their release page, the tarball is pinned once into ECR as a scratch image `streaminsight/ffmpeg-static:9.0.2-39-20261030`
(sha256 of the tarball recorded) and copied with `COPY --from`. The build is GPL v3 without non-free parts (configure line on
the lab: `--enable-gpl --enable-version3`, `--disable-libfdk-aac`), so redistribution obligations are the same as for the
native bundle today.

### 2.4 Benchmark plan (tester, on the Docker test host of section 7.4)

Same host, same version (monolith 0.20.x wheel natively, same commit in the image), same config.json and data directory,
**alternating A-B-A-B** (native, container, native, container) to cancel source variation. Only one mode runs at a time
(`systemctl stop streamscope` / `si-docker.sh stop`). Drop page cache before B2/B3/B4 runs on the test host
(`sync; echo 3 > /proc/sys/vm/drop_caches`; test host only, never the lab).

| Id | Workload | Measure (same method both modes) | Pass criterion |
|---|---|---|---|
| B1a | Live: the 16 lab inputs (6 multicast on the media NIC, 9 SRT, 1 RIST), 60 min per run | per input: mean bitrate, CC/TEI/sync errors, `socket_drops`, receiver lag p50/p99 (`/api/health` receivers); host `/proc/net/snmp` Udp `InErrors`/`RcvbufErrors` deltas; SRT `pktRcvLoss`/`pktRcvDrop`/`msRTT`; service cgroup `cpu.stat` and `memory.current` | socket drops 0 in both; `RcvbufErrors` delta 0; CC/TEI/sync: container <= native + max(2, 3 %) per input-hour (real sources produce their own errors; compare A/B pairs); bitrate within 0.1 %; CPU (cgroup usage) within +3 %; lag p99 within +10 % or +2 ms |
| B1b | Synthetic multicast: N = 10, 20, 40 streams at 10 Mb/s from the `si-loadgen` pacer (deterministic CC/PCR, `docs/design/cycle14-scale-benchmark.md`) sent to local groups on the media NIC, 20 min per N | as B1a | **0** CC errors not produced by the generator, 0 drops, CPU within +3 % at every N |
| B2 | PQ: the same 4K reference/distorted pair that peaks near 9 GiB, 3 runs per mode, PQ result cache emptied | wall time; cgroup `memory.peak`; scores | median wall time container <= native x 1.03; peak memory within 5 %; scores bit-identical (same FFmpeg) |
| B3 | Capture: 120 s simultaneous capture on all 6 multicast inputs, plus a 20 GiB sequential write into `captures/` from inside vs outside the container | MB/s, capture gaps, receiver drops during capture | within 3 %; 0 gaps, 0 drops |
| B4 | Media: frame index + 50 frame grabs + proxy of one 10 min HEVC file; one captions job | wall time | within 5 % (median of 3) |
| B5 | Idle: no inputs, 15 min | app cgroup CPU; dockerd + containerd + shim CPU and RSS | app CPU within +0.5 % of one core; runtime overhead < 0.2 % of one core and < 150 MB RSS |
| B6 | HTTP: 1000 x `GET /api/status` from another host | p50/p99 | within +10 % / +5 ms |

Output: `docs/design/cycle31-benchmark-results.md` (tester) with the raw CSV in `tests/cycle31/results/`.

---

## 3. Packaging options

### 3.1 Options compared

| Criterion | (a) single container + supervisor (s6/supervisord) | (b) compose stack, several containers | **(c) compose project with one app service (recommended)** |
|---|---|---|---|
| Process model | supervisor would duplicate what the app already does (it supervises receivers, FTP child, jobs) | split PQ worker / proxy / upload servers: PQ shares SQLite, cache and in-process queues, so a split is code work (that is the microservice path, already done in k8s) | app is its own supervisor; `init: true` (tini) reaps orphans and forwards SIGTERM |
| Install / upgrade / rollback | `docker run` with 20 flags in a script | `docker compose up -d` | `docker compose up -d`; every flag is in `compose.yaml`; tag in `.env` |
| Upload servers | inside the same image: needs root and system daemons | SMB/SFTP from `media-ingest` images possible (3.4) | FTP stays in the app; SFTP/SMB/NFS keep the native root helper (optional) |
| Image | one image | 1 + N images | one image (`streaminsight/streamscope`), plus existing images only if later profiles are enabled |
| Consistency with the release | - | - | same ECR registry, Kaniko build, immutable `<version>-<sha7>` tags as `deploy/kaniko/build.sh` |

Recommendation: **(c)**. Compose gives a declarative, reviewable run definition and one-command lifecycle without adding
containers that the monolith cannot use without code changes. A reverse proxy is not needed (the app serves port 80 today,
no TLS); a `proxy` profile can be added later if TLS is requested (open question Q7).

### 3.2 Image `streaminsight/streamscope` (spec for the coder)

- Base: `si-media-base` **by digest** (`sha256:653a128d...`, as `legacy-core`), Python 3.12 slim bookworm.
- Add: `libpango-1.0-0 libpangoft2-1.0-0 fonts-dejavu-core` (weasyprint, as `pq-service`), `tzdata`, `libcap2-bin`
  (build stage only, for `setcap`), `util-linux` (ionice) if absent.
- `COPY --from=<ECR>/streaminsight/ffmpeg-static:9.0.2-39-20261030` `ffmpeg`, `ffprobe` to `/usr/local/bin/` replacing the
  `si-media-base` symlinks, then `touch -d @<native mtime>` (keeps the cache key; gate M4).
- `pip install --no-cache-dir -c constraints.txt ".[ingest,upload-servers,pdf]"` from a `git archive` of the commit
  (`prepare-context.sh`, as `services/legacy-core/prepare-context.sh`), then `python -m compileall`.
- Bind privilege: `setcap cap_net_bind_service=+ep` on the real `python3.12` binary (see 3.3). Build-time check:
  `getcap` prints it; gate S2 re-checks it on the **pulled** image (Kaniko must keep the `security.capability` xattr).
- `/usr/local/bin/si-healthcheck` (stdlib Python: reads `http_port` from the config, `GET /api/healthz`, 3 s timeout).
- `ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 HOME=/tmp XDG_CACHE_HOME=/tmp/.cache STREAMSCOPE_DEPLOYMENT=docker`.
- No `VOLUME`, no baked config, no `USER` line (uid comes from `.env`), `STOPSIGNAL SIGTERM`,
  `CMD ["streamscope","--config","/etc/streamscope/config.json"]`, OCI labels (version, commit, ffmpeg build, base digest).
- Self-test stage (`RUN`): `streamscope --help`, `python -m unittest discover -s tests -t .` (the 167 legacy tests),
  every tool present (`ffmpeg ffprobe srt-live-transmit ristreceiver ccextractor tesseract ionice nice`), `ffmpeg -filters |
  grep libvmaf`, `python -c "import weasyprint, paramiko, smbprotocol, pyftpdlib"`.
- Expected size: about 1.4-1.7 GB uncompressed (base + 2 x 166 MB static binaries + pango); measured at build, reported.

### 3.3 Run definition (`packaging/docker/compose.yaml`, spec)

```yaml
name: streaminsight
services:
  streamscope:
    image: ${SI_IMAGE}:${SI_TAG}
    network_mode: host
    init: true
    user: "${SI_UID}:${SI_GID}"
    restart: unless-stopped
    stop_signal: SIGTERM
    stop_grace_period: 90s
    read_only: true
    cap_drop: [ALL]
    cap_add: [NET_BIND_SERVICE]
    security_opt: ["no-new-privileges:true"]     # + "apparmor=unconfined" only if gate S4 fails on an AppArmor host
    shm_size: 1g
    ulimits: { nofile: { soft: 65536, hard: 524288 } }
    environment: { TZ: "${SI_TZ}", STREAMSCOPE_DEPLOYMENT: docker, STREAMSCOPE_IMAGE: "${SI_IMAGE}:${SI_TAG}",
                   STREAMSCOPE_UPLOAD_HELPER_INSTALL: "sudo ${SI_HOME}/si-docker.sh upload-helper" }
    volumes:   # same absolute paths inside and outside; the installer renders compose.override.yaml for extra roots
      - /etc/streamscope:/etc/streamscope
      - ${SI_DATA}:${SI_DATA}
      - ${SI_HOME}/tmp:/tmp
      - /etc/localtime:/etc/localtime:ro
      # optional (helper installed): /etc/streamscope-helper:/etc/streamscope-helper:ro
      #                              /run/streamscope-upload-servers:/run/streamscope-upload-servers:ro
      # media_dirs from config.json: <path>:<path>:rslave (late NFS mounts become visible)
    healthcheck: { test: ["CMD", "si-healthcheck"], interval: 30s, timeout: 5s, retries: 3, start_period: 120s }
    logging: { driver: journald, options: { tag: streamscope } }
```

No `deploy.resources` limits: the host is dedicated, and limits would add CFS throttling and a container-local OOM that native
does not have. `cpuset`, `--cpus`, `--memory` are deliberately absent; `.env` may set `SI_MEM_LIMIT` later (Q5).

**Privileges.** Port 80 and FTP 21 need `NET_BIND_SERVICE`. A non-root container user does not keep added capabilities across
`execve` without file capabilities; Docker >= 24.0.6 keeps the requested caps in the permitted set so file capabilities work
together with `no-new-privileges` ([moby#46221](https://github.com/moby/moby/pull/46221), single source for the version).
Hence: file capability on the Python binary + `cap_add: NET_BIND_SERVICE` + `no-new-privileges`, running as the host's
`streamscope` uid/gid so every file stays owned exactly as natively (rollback needs this). `NET_RAW` is dropped (X9).
Fallback if gate S2 fails (xattr lost by Kaniko or the runtime): host sysctl `net.ipv4.ip_unprivileged_port_start=21` in
`/etc/sysctl.d/91-streamscope-docker.conf` (dedicated host; it cannot be set from the container in host network mode,
[moby#30778](https://github.com/moby/moby/issues/30778)). Running as uid 0 with dropped capabilities (the `legacy-core` k8s
choice) is rejected here because new files would be root-owned and break rollback to native. `privileged` is not needed.

**SELinux (Rocky/RHEL enforcing).** Docker CE ships with `selinux-enabled` off unless configured
([dockerd reference](https://docs.docker.com/reference/cli/dockerd/); the "default false" statement rests on older man pages
and a Red Hat bug, so treat it as single-source and verify). Bind mounts then need no relabel. If a site enables it, add `:z`
(shared label, never `:Z`); the native unit (`unconfined_service_t`) still reads `container_file_t`, so rollback is unaffected.
Gate S3 checks writes under enforcing mode.

**Docker daemon settings** (`packaging/docker/host/daemon.json`, written only if absent; the installer shows a diff otherwise):
`{"data-root": "/tsanalyser/docker", "log-driver": "journald", "live-restore": true}`. `live-restore` keeps the app running
across a dockerd upgrade or restart.

### 3.4 Uploads (FTP/SFTP/SMB/NFS)

- **FTP/FTPS**: unchanged; it is a child of the app (`python -m streamscope.ftpserver`), binds 21 and 50000-50049 in the host
  namespace, writes under `upload_dir`.
- **SFTP/SMB/NFS** (lab: not enabled): keep the existing root helper on the host (`packaging/upload-servers/install.sh`,
  path unit + oneshot). It reads `/etc/streamscope/upload-servers*.json`, which the app writes through the same bind-mounted
  directory, and writes `/run/streamscope-upload-servers/status.json`, which the container reads through a read-only bind.
  No code change except the install hint (C4). `si-docker.sh upload-helper` wraps the existing installer.
- **Reuse of the `media-ingest` SFTP/SMB images**: possible later as compose profiles, but not in this cycle: they render
  accounts from a Kubernetes Secret layout (`/etc/si-accounts/<name>.meta|passwd|keys`) while the monolith writes
  `upload-servers.json` + pending plaintext secrets; SFTP in a container would need another port than the host sshd's 22
  (UX change); NFS in a container needs the kernel nfsd (privileged). An adapter that renders the Secret layout from the
  monolith's files is a separate work package (Q6, default: not now).

### 3.5 Delivery to customers

1. **Offline bundle (default for customers)**: `streaminsight-docker-<version>-<sha7>.tar.gz` = `image.tar.gz` (`docker save`,
   docker-loadable in both the classic and containerd image stores), `compose.yaml`, `env.example`, `si-docker.sh`,
   `host/` (sysctl, daemon.json), `README.md`, `RELEASE-NOTES.md`, `SHA256SUMS` + `image-id.txt` (the image config digest;
   `si-docker.sh` refuses to start an image whose `docker image inspect .Id` differs).
2. **ECR pull** (lab and internal): `REG=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight`, `aws ecr
   get-login-password | docker login` (token valid 12 h; same flow as `si-release.sh pull-secret`). A customer without AWS
   access can be given a one-off 12 h token, but the bundle is simpler and works air-gapped.

Bundle creation needs a Docker host (none exists today, 7.4): on the Docker test host `docker pull` + `docker save`; or Kaniko
`--tar-path` in the build Job. Default: the test host.

---

## 4. Migration of an existing native installation

### 4.1 Principle: same paths, same uid, same port

The container sees `/etc/streamscope/config.json` and the data directories at the **same absolute paths** with the **same
uid/gid** and listens on the **same port** (`http_port` from config.json, host network). Therefore: no config rewrite, no
SQLite path rewrite (capture paths are stored absolute), no file copy, same URL, and rollback is `docker compose down` +
`systemctl start streamscope`.

### 4.2 `si-docker.sh migrate-from-native` (one command, idempotent)

1. Preflight (read-only): Docker >= 24.0.6 and compose v2 present; `data-root` not on a filesystem with < 10 GB free;
   `rmem_max` >= `rcvbuf_bytes`; read config.json (Python stdlib, no secrets printed) and derive the bind set:
   `dirname(database)`, `capture_dir`, `upload_dir`, `cache_dir`, every `media_dirs` entry, minimal distinct roots; uid/gid of
   `streamscope`; zone from `timedatectl show -p Timezone --value`; is the upload helper installed.
2. Write `${SI_HOME}/.env` and `compose.override.yaml` (extra binds), create `${SI_HOME}/tmp` owned by the uid.
3. Load or pull the image; verify `image-id.txt`.
4. Online backup: SQLite backup API of `streamscope.db` into `${SI_HOME}/backups/<ts>/` + copy of `/etc/streamscope/`
   (0600, root-owned directory).
5. `systemctl stop streamscope` (90 s graceful, writes `SERVICE_STOP`), `systemctl disable streamscope` (unit file kept).
6. `docker compose up -d`; wait for `healthy` (start period 120 s); check `/api/status` lists every input as live within 60 s.
7. On failure at 6: automatic `revert-to-native` (below) and non-zero exit.

### 4.3 Rollback, upgrade, backup, restore

- `revert-to-native`: `docker compose down` (90 s), `systemctl enable --now streamscope`. Files are owned by the same uid, paths
  unchanged. Precondition: the native venv version is >= the schema the container last ran (schema changes are additive
  `ALTER TABLE ADD COLUMN`, `store.py:120-124`; an older binary tolerates extra columns, but restore the step-4 backup if the
  container ran a newer minor version).
- `upgrade <bundle|tag>`: verify, online backup, keep `.env` as `.env.prev`, set `SI_TAG`, `docker compose up -d` (Recreate;
  single instance: SQLite + host ports, never two at once), health wait, auto-rollback to `.env.prev` on failure.
- `rollback`: swap `.env.prev`, `up -d`; offer the pre-upgrade DB backup when the versions' minor numbers differ.
- `backup [--with-media]`: online SQLite backup + `/etc/streamscope` + `.env`; `--with-media` adds captures/pq/uploads
  (rsync, large). Cache is never backed up (rebuildable). `restore <dir>`: stop, restore, start.
- Secrets: config.json may hold SRT passphrases and notification credentials; it stays where it is (0640, uid 996), is never
  baked into an image, never printed; backups are written 0600 under a 0700 root-owned directory. The ECR token is only
  piped to `docker login`.

### 4.4 Host-touching features inside the container

| Feature | Code | Inside the container | Change |
|---|---|---|---|
| NIC list / interface selection | `monitor.network_interfaces()`, `interface_address()`; `GET /api/interfaces` | host NICs (host netns) | none |
| Multicast join | `monitor.join_multicast_group()` | host stack | none |
| Health sampler CPU/mem/swap/uptime | `health.HealthSampler` via psutil, `/proc/stat`, `/proc/meminfo` | host values (no limits set) | none |
| Network counters | `health.py:43-53` `/proc/net/snmp`, `/proc/vmstat`, `/proc/net/softnet_stat` | host netns values | none |
| Disk list | `health.partitions()` (`psutil.disk_partitions`) | sees overlay `/` and the file bind mounts `/etc/hosts`, `/etc/resolv.conf`, `/etc/hostname`, `/etc/localtime` | **C3**: skip regular-file mountpoints; label overlay `/` as "container root" |
| Disk usage scan | `diskusage.py`, `StorageScanner` | same paths, same ext4 | none |
| Host reboot / service start events | `health._service_start()` (`psutil.boot_time()` = host btime) | host boot time; container restart = service restart, as natively | none |
| Hostname | `platform.node()` | host networking gives the host's hostname | none (gate F7) |
| Time zone | `reporting/periods.server_zone()`: config `timezone`, then `$TZ`, then `/etc/localtime` link | `TZ` from `.env` (installer copies host zone); `/etc/localtime` bind is a file, not a link, so `TZ` is what names it | none; `si-docker.sh reconfigure` after a host zone change |
| Upload helper hint | `UploadServers.helper_info()` `install_command` | native `sudo packaging/upload-servers/install.sh ...` is wrong in Docker | **C4** |
| Health identity | `HealthSampler` snapshot (`health.py:555`) | - | **C2**: `deployment` and `image` fields |
| Liveness | - | Docker healthcheck | **C1**: `GET /api/healthz` |
| Logs | stdout/stderr | journald driver, tag `streamscope` | none |
| Temp files | `tempfile` | `/tmp` = data-disk bind | none |
| nice/ionice | `media._low()` | lowering priority needs no capability | none |

---

## 5. Decision: GO with conditions

GO, because every high-rate path (packet receive, SQLite, capture write, FFmpeg decode) uses the same kernel objects as native
and the only new per-operation cost is the seccomp filter; and because the install/upgrade/rollback of the native form today
is manual (wheel + hand-staged FFmpeg + RPMs + ccextractor build, X3-X5), which the image fixes. Conditions:

1. A/B benchmark B1-B6 passes (section 2.4). If only CPU misses by a small margin, retest with `seccomp=unconfined` and
   report both; if a network criterion fails, NO-GO until explained.
2. Static FFmpeg parity (2.3) and gate M4 (cache key unchanged).
3. `data-root` on the data disk; root fs free space checked by the installer.
4. Code changes C1-C4 (native behaviour unchanged, unit-tested both ways).
5. Native form stays supported: same wheel, same `streamscope.service`; Docker is an additional packaging, not a fork.

NO-GO triggers: socket drops or `RcvbufErrors` in container runs only; CC errors on synthetic streams; PQ > 3 % slower with
identical binaries; bind privilege impossible without `privileged`.

---

## 6. Implementation plan

### 6.1 Files to create (all new; `src/` changes listed in 6.2)

| Path | Purpose |
|---|---|
| `packaging/docker/Dockerfile` | image of 3.2 |
| `packaging/docker/prepare-context.sh` | `git archive` of the commit + constraints + healthcheck into a Kaniko context; writes `VERSION` = `<pyproject version>-<sha7>` |
| `packaging/docker/constraints.txt` | pinned Python deps (from the lab venv list: numpy 2.4.6, psutil 7.2.2, paramiko 5.1.0, smbprotocol 1.17.0, pyftpdlib 2.2.0, pyOpenSSL 26.4.0, srt 3.5.3, weasyprint 70.0, ...) |
| `packaging/docker/ffmpeg-static/Dockerfile` + `SHA256` | scratch image holding the pinned static `ffmpeg`/`ffprobe` |
| `packaging/docker/si-healthcheck` | stdlib Python liveness probe |
| `packaging/docker/compose.yaml`, `env.example` | 3.3 |
| `packaging/docker/si-docker.sh` | `preflight, install, migrate-from-native, revert-to-native, upgrade, rollback, backup, restore, status, logs, stop, start, reconfigure, upload-helper, verify-bundle` |
| `packaging/docker/host/90-streamscope.conf`, `host/daemon.json` | host sysctl and daemon settings |
| `packaging/docker/make-bundle.sh` | builds the offline bundle on a Docker host (`docker pull/save`, checksums) |
| `packaging/docker/README.md` | operator guide (install, migrate, upgrade, rollback, backup, troubleshooting) |
| `deploy/kaniko` usage note in `packaging/docker/README.md` | `deploy/kaniko/build.sh streamscope <ctx> <ver>-<sha7> --build-arg BASE_IMAGE=... --build-arg FFMPEG_IMAGE=...` (no edit to `deploy/kaniko/*`) |
| `tests/cycle31/` | unit tests for C1-C4 and the installer's config parsing; benchmark scripts and gate checklists |
| `archive/cycles-0-25:docs/cycle31-implementation.md`, `docs/design/cycle31-benchmark-results.md` | coder and tester reports |

Versioning: monolith code changes bump the patch level (0.20.1 -> **0.20.2**; if cycle 30 merges first with a minor bump, take
the next patch after it; the main session assigns). Image tag `<monolith version>-<sha7>` (immutable, ECR repository
`streaminsight/streamscope`); bundle `streaminsight-docker-<version>-<sha7>`; release notes list base digest, FFmpeg build,
SRT/librist versions, image ID. The Docker packaging has no separate version number: it is the monolith's.

### 6.2 Code changes in `src/` (all additive; native unchanged)

| Id | File / function | Change | Native behaviour |
|---|---|---|---|
| C1 | `app.py` `Handler.do_GET` | `GET /api/healthz` -> `{"status":"ok","version":...,"deployment":...}` after `SELECT 1` on the store; 503 when the store or the HTTP loop is unusable; no psutil, no disk scan | new endpoint only |
| C2 | `health.py` `HealthSampler` snapshot (dict at line 555) | add `"deployment": os.environ.get("STREAMSCOPE_DEPLOYMENT", "native")`, `"image": os.environ.get("STREAMSCOPE_IMAGE", "")` | `"native"`, `""` |
| C3 | `health.py` `partitions()` | skip mountpoints that are regular files; report fstype `overlay` at `/` as label "container root" | no-op natively (no such mounts) |
| C4 | `upload_servers.py` `UploadServers.helper_info()` | `install_command` from `STREAMSCOPE_UPLOAD_HELPER_INSTALL` when set, else today's text | unchanged |
| C5 | `static/app.js` (health/about panel) | show "Docker image <tag>" when `deployment == "docker"` | unchanged |

No change is needed for time zone, NIC selection, multicast, disk scan, temp files, signals or the receivers.

### 6.3 Work packages (parallel where independent; each in its own worktree)

| WP | Touches only | Depends on | Content |
|---|---|---|---|
| W1 code | `src/streamscope/{app,health,upload_servers}.py`, `src/streamscope/static/app.js`, `pyproject.toml` version, `tests/cycle31/test_w1_*.py`, `archive/cycles-0-25:docs/cycle31-w1-implementation.md` | - | C1-C5 + unit tests (native and `STREAMSCOPE_DEPLOYMENT=docker` cases); full legacy suite passes |
| W2 image | `packaging/docker/{Dockerfile,prepare-context.sh,constraints.txt,ffmpeg-static/**,si-healthcheck}`, `archive/cycles-0-25:docs/cycle31-w2-implementation.md` | W1 merged (for the tag build; Dockerfile work can start in parallel) | image + ffmpeg-static image; Kaniko builds; self-test stage |
| W3 run + scripts | `packaging/docker/{compose.yaml,env.example,si-docker.sh,make-bundle.sh,host/**,README.md}`, `tests/cycle31/test_w3_*.{py,sh}`, `archive/cycles-0-25:docs/cycle31-w3-implementation.md` | - (parallel with W1/W2) | compose, installer, migrate/revert/upgrade/rollback/backup/restore; config parsing tested with fixtures (no Docker needed for unit tests: `--dry-run` prints commands) |
| W4 tester | `tests/cycle31/bench/**`, `docs/design/cycle31-benchmark-results.md` | W1-W3 + Docker test host | gates of 6.4, benchmark 2.4 |

The ECR scratch image for FFmpeg (W2) needs the tarball from the lab: copy `/tsanalyser/ffmpeg-9.0-stage/ff.tar.xz` **read-only**
(scp from the lab to the build context) and verify its sha256; nothing is written on the lab.

### 6.4 Verification gates (tester, Docker test host)

| Gate | Check |
|---|---|
| I1-I3 install | `preflight` passes; `data-root` on the data disk; image ID matches `image-id.txt` |
| S1 | `docker inspect`: not privileged, `CapAdd=[NET_BIND_SERVICE]`, `CapDrop=[ALL]`, `ReadonlyRootfs=true`, NoNewPrivileges, user = streamscope uid |
| S2 | pulled image: `getcap` shows `cap_net_bind_service=ep` on python3.12; app listens on 80 and FTP on 21 (`ss -ltnp`); `/proc/<pid>/status` CapEff = `0x400` only |
| S3 | SELinux enforcing: no AVC denials (`ausearch -m avc -ts recent`), writes under all bind mounts work |
| S4 | Ubuntu/AppArmor host (if a customer platform): the legacy unit tests that signal their own children pass under `docker-default`; else set `apparmor=unconfined` (cycle 10.5 lesson) |
| F1 | all inputs live; `ip maddr show dev <media NIC>` lists the groups; `/api/interfaces` lists host NICs |
| F2 | capture start/stop/trigger, download, delete; files owned by uid 996 |
| F3 | PQ job end-to-end with PDF report (weasyprint); captions job (ccextractor, tesseract); media inspector frames |
| F4 | FTP/FTPS upload into the inbox (21 + passive range); if the helper is installed: SFTP account via helper, status visible in the UI |
| F5 | notifications test mail |
| F6 | `/api/health` `server_time_zone` = host zone; report periods in that zone |
| F7 | `/api/health` hostname = host hostname; `deployment = docker` |
| F8 | `si-docker.sh stop`: `SERVICE_STOP` event, exit within 90 s, no orphan `srt-live-transmit`; `kill -9` of a receiver child is restarted by the app; `systemctl restart docker` with `live-restore` keeps inputs live |
| M1 | `migrate-from-native` on a copy of the lab data (0.20.x native): same URL, all inputs, DB counts equal, no file copies |
| M2 | `revert-to-native`: native service starts on the same data, writes work (ownership) |
| M3 | `upgrade` to a second tag and `rollback`; induced failed upgrade auto-rolls back |
| M4 | `cache_revision()` inside the container equals native (`python -c "from streamscope import media; print(media.cache_revision())"`); cached frames served without re-decode |
| M5 | `backup` + `restore` round trip; bundle install on a host without registry access |
| P | benchmark 2.4 B1-B6 pass |

---

## 7. Environments: where to build and test

### 7.1 Build
Kaniko on the k3s node 192.0.2.105 via `deploy/kaniko/build.sh` (existing ECR flow, immutable tags). No local Docker is
needed for the build.

### 7.2 What can run Docker today (checked read-only, nothing installed)
| Host | Docker / compose | Notes |
|---|---|---|
| This Mac | none (`docker`, `podman`, `colima`, `nerdctl` absent; `crane`/`skopeo` absent) | unit tests of W1/W3 only |
| k3s node 192.0.2.105 | none (only k3s `ctr`) | busy with cluster tests; not suitable for A/B timing |
| Lab 192.0.2.159 | none | read-only for us; root fs 1.1 GB free |

### 7.3 Consequence
A Docker host must be provided by the user. **Recommended default (Q1): a clone of the lab VM** (same 20 vCPU / 31 GiB /
Rocky 9.8 / NIC on the media VLAN, its own IP; data disk copied or a fresh 100 GB disk with a copy of
`/tsanalyser/lib/streamscope` minus `cache`), where the user installs Docker CE from Docker's RHEL repository
([docs.docker.com/engine/install/rhel](https://docs.docker.com/engine/install/rhel/)) and native 0.20.x, and grants us root
SSH. A/B runs need both forms on one host. Alternative: a maintenance window on the lab itself (user installs Docker; we stop
the native service during container runs); this touches the production lab and needs explicit approval.

---

## 8. Main risks

| Risk | Likelihood | Mitigation |
|---|---|---|
| No Docker test host -> no benchmark -> no evidence | high until Q1 is answered | Q1 |
| File capability lost by Kaniko layer snapshot | medium | gate S2; fallback host sysctl `ip_unprivileged_port_start=21` |
| Root filesystem fills (Docker on `/var/lib/docker`) | high on the lab shape | `data-root` on the data disk; preflight |
| Different SRT/librist versions change SRT stats or behaviour | low (probes run them in k8s) | B1a SRT columns; pin back to 1.4.4 only if B1a fails |
| AppArmor on Ubuntu hosts denies signalling children | medium (seen on k3s, cycle 10.5) | gate S4; `apparmor=unconfined` |
| Media cache invalidated on migration | low with 2.3 | gate M4; otherwise one-time re-decode, no data loss |
| Docker 29 `nofile` default 1024 | certain without setting | compose `ulimits` |
| Customer hosts with other containers or a strict firewall | low (dedicated host) | host-network rules = host INPUT rules, as natively |

---

## 9. Open questions (recommended default in bold; accept all in one answer)

| # | Question | Default |
|---|---|---|
| Q1 | Which Docker test host? | **Clone of the lab VM, user installs Docker CE + grants root SSH; nothing done on 192.0.2.159** |
| Q2 | FFmpeg in the image | **Same static build as native (n9.0.2-39-20261030), pinned as an ECR scratch image**; `si-media-base` FFmpeg only if the user prefers one toolchain everywhere (then accept a one-time cache invalidation and re-baseline PQ timings) |
| Q3 | Bind privilege for ports 80/21 | **File capability on python3.12 + `cap_add NET_BIND_SERVICE` + `no-new-privileges`, run as the host `streamscope` uid**; fallback host sysctl `ip_unprivileged_port_start=21` |
| Q4 | Drop `NET_RAW` | **Yes** (no code uses it; cycle 12 R1) |
| Q5 | Resource limits | **None** (dedicated host); optional `SI_MEM_LIMIT` in `.env` later |
| Q6 | SFTP/SMB/NFS uploads | **Keep the native root helper on the host (optional); FTP inside the app**; `media-ingest` images as compose profiles in a later cycle |
| Q7 | Reverse proxy / TLS | **Not in this cycle** (parity with native port 80) |
| Q8 | ECR repository name | **`streaminsight/streamscope`** (not `legacy-core`, which names the k8s strangler role) |
| Q9 | Customer delivery | **Offline bundle (docker save + compose + si-docker.sh + checksums)**; ECR pull for lab/internal |
| Q10 | Logging driver | **journald, tag `streamscope`** (operators keep `journalctl -t streamscope`); `local` driver on hosts without journald |
| Q11 | Monolith version for C1-C5 | **0.20.2** (or next patch after cycle 30's merge, assigned by the main session) |
| Q12 | Pass threshold | **3 %** for CPU, PQ wall time, capture throughput; **0** drops and 0 synthetic CC errors |
| Q13 | Supported Docker version | **Docker Engine >= 24.0.6 with compose v2** (needed for Q3); tested on the current Docker CE for RHEL 9 |

## 10. For the main session (shared files, not edited here)

- `docs/migration-plan.md`: add cycle 31 row "monolith Docker packaging (single host, host network)"; dependencies: none on
  cycle 30 code, but both bump the monolith version (coordinate Q11); W2 depends on W1 for the tagged build.
- `CLAUDE.md`: no change needed unless a Docker test host is added (Q1): then record its address and "Docker allowed".

## Sources

- Docker host network driver: https://docs.docker.com/engine/network/drivers/host/
- Sysctls refused in the host network namespace: https://github.com/moby/moby/issues/30778 (issue thread; single source)
- Non-root containers and capabilities (Docker 24.0.6 backport): https://github.com/moby/moby/pull/46221 (single source for the version)
- Docker Engine release notes (29: container `nofile` default 1024; 25: LimitNOFILE change): https://docs.docker.com/engine/release-notes/ , https://docs.docker.com/engine/release-notes/25.0/
- containerd 2.0 rlimit inheritance: https://containerd.io/docs/2.2/containerd-2.0/
- Logging drivers (json-file not rotated by default; local rotates): https://docs.docker.com/engine/logging/configure/ , https://docs.docker.com/engine/logging/drivers/local/
- dockerd options (`data-root`, `selinux-enabled`, `live-restore`): https://docs.docker.com/reference/cli/dockerd/ (SELinux default: older man page + Red Hat bug, treat as single source, verify with gate S3)
- Docker CE on RHEL: https://docs.docker.com/engine/install/rhel/
- socket(7) (`SO_RCVBUF` up to `rmem_max` needs no capability): https://man7.org/linux/man-pages/man7/socket.7.html (already cited in `docs/design/cycle12-probe-worker.md`)
- Internal evidence: `archive/cycles-0-25:docs/cycle12-shadow-final.md` (container vs native parity), `docs/design/cycle12-probe-worker.md` R1, `docs/migration-plan.md` D4-D7 and 10.5, `deploy/legacy-core/values.yaml`, `services/si-media-base/Dockerfile`.
