# Cycle 31: Docker vs native performance benchmark (SRT-only variant)

Tester run of 2026-11-25/26 on the shared Docker test host `root@198.51.100.59` (Rocky 9.4, kernel 5.14.0-427.13.1.el9_4, 88 CPUs, 62 GiB, Docker 28.3.3,
compose v2.39.1, 1 GbE `enp1s0f0`, `rmem_max` 212992, SELinux enforcing, firewalld active, about 25 unrelated containers). Design:
`docs/design/cycle31-monolith-docker.md` 2.4 (B1-B6). Monolith 0.22.2, source commit 34c64c1 (image built from 31a7e28, `src/` identical), wheel
`dist/streamscope-0.22.2-py3-none-any.whl` sha256 c3c0fd0f...925f21f. Raw data and scripts: `tests/cycle31/bench/`.

## 0. Verdict in one paragraph

**GO with changes** for the Docker form of the monolith, on SRT-only evidence. For 14, 28 and 36 live SRT inputs (322, 644 and 720 Mb/s,
up to 36 receivers) the container and the native control are indistinguishable inside the run-to-run noise: service CPU -0.1 % / +1.1 % / +1.4 %
(docker vs native mean; run-to-run range of a mode 1.8-4.0 %), memory -0.5 to -1 %, 0 socket drops, 0 `RcvbufErrors`, 0 `InErrors`, 0 sync/TEI errors,
0 receiver restarts, per-input bitrate within 0.02-0.06 % (14 and 28 inputs), capture of 14 inputs for 120 s byte-identical in both modes with 0 CC
errors in 25.7 M captured packets, sequential write -1.3 % (inside the container), idle CPU not higher (0.72 % vs 0.97 % of one core), runtime overhead
(dockerd + containerd + shim) about 0.1 % of one core and about +22 MB RSS. Only B4 frame index CPU (+5.3 %, wall -6.9 %) and the 36-input CC counts
(+10 % on the mean, buried in a native range of 328-536 per input-hour) are not cleanly resolved. **Not verified and therefore still open:** multicast
(B1a multicast, B1b, B3 multicast: the host has no multicast access and the user said not to use it), B2 (PQ 4K peak memory and wall time, no reference media),
B4 with the HEVC reference file (an MPEG-2 1080i capture of SRT 55007 was used instead), the 60 min run length of the design, the lab toolchain
(static FFmpeg n9.0.2-39 instead of the `si-media-base` FFmpeg 9.0.2 used here) and a quiet, dedicated host. Changes requested are in sections 10 and 12.

## 1. Pass/fail summary

| Id | Check | Result | Evidence |
|---|---|---|---|
| prep | image built on the host from `packaging/docker/Dockerfile` (self-test stage 284 tests OK, 1 known-flaky excluded), compose `--test` install, healthy | PASS | section 2 |
| prep | SRT reachable from container and native; all 14 ports connect, carry one decodable program (60001: 32 Mb/s, 55013: 50 Mb/s, 12 ports 20 Mb/s) | PASS (0 ports dropped) | section 3 |
| B1a | 14 SRT inputs, 20 min, A-B-A-B: socket drops 0, RcvbufErrors 0, bitrate within 0.1 %, CPU within +3 %, CC per input-hour within limit | PASS | 4.1 |
| B1a | receiver lag p50/p99 (`/api/health` receivers) | NOT MEASURABLE for SRT (`lag_ms` is null: srt-live-transmit re-buffers); proxies identical | 4.1 |
| B1c | 28 inputs (2 per port), 15 min, A-B-A-B: same criteria | PASS | 4.2 |
| B1c | 42 inputs (3 per port) | NOT RUN as specified: 3 x 322 Mb/s = 966 Mb/s saturates the 1 GbE NIC. Replaced by 36 inputs (3 per port on the 12 ports of 20 Mb/s, 720 Mb/s) | 4.3 |
| B1c | 36 inputs, 15 min, 3 repeats per mode: CPU, drops, errors, bitrate | CPU, drops PASS; CC and 0.1 % bitrate criteria NOT RESOLVABLE (noise larger than the criterion in native alone) | 4.3 |
| B1b | synthetic multicast | NOT RUN (no multicast) | - |
| B2 | PQ 4K | NOT RUN (no reference media) | - |
| B3 | 120 s capture on all 14 inputs, A-B-A-B | PASS (identical bytes, 0 gaps, 0 drops, CPU +1.2 %) | 5 |
| B3 | 10 GiB `dd oflag=direct`, inside vs outside | PASS (-1.3 %, inside the run-to-run range) | 5 |
| B4 | frame index + 50 grabs + proxy + captions on a 10 min capture | PASS on wall time (<= +2.1 %, index -6.9 %); frame-index CPU +5.3 % (not a criterion), reference is MPEG-2 not HEVC, 2 repeats not 3 | 6 |
| B5 | idle 15 min, A-B-A-B | PASS | 7 |
| B6 | 1000 x GET /api/status | PASS on host (p50 2.1 vs 2.2 ms, p99 +0.3 ms); tunnel from the Mac p99 inconclusive | 8.1 |
| ops | logs clean, no restarts, no reconnects | PASS (journal holds only the start line; RestartCount 0; 0 receiver restarts in 16 runs) | 9 |
| cleanup | host back to baseline | PASS | 10 |

## 2. Method

* **Image.** The ECR repositories `streaminsight/streamscope` and `streaminsight/ffmpeg-static` no longer exist (release cleanup of 2026-11-16);
  only `streaminsight/si-media-base:1.0.0` is left. The image was therefore built **on the test host** from the unchanged
  `packaging/docker/Dockerfile` (context from `prepare-context.sh`, git commit 31a7e28) with these build args: `BASE_IMAGE=si-media-base:1.0.0`,
  `FFMPEG_IMAGE=si-c31-ffmpeg:local` (a scratch image holding the FFmpeg 9.0.2 binaries copied out of si-media-base, because the lab's `ff.tar.xz`
  was not fetched), `FFMPEG_SIZE=24832584`, `FFMPEG_BUILD="ffmpeg version 9.0.2"`. Build 9 min, of which the self-test stage 7 min (284 tests OK, 3 skipped,
  1 excluded). Tag `si-c31-streamscope:0.22.2-31a7e28`, 740 MB. ECR login used a temporary docker config dir (`/opt/si-c31/dcfg`, deleted), the token was
  piped from the Mac and never written elsewhere.
* **Docker mode.** `si-docker.sh --test --yes install --tag 0.22.2-31a7e28` (uid 5931, `SI_IMAGE=si-c31-streamscope`), compose project `si-c31`,
  container `si-c31-streamscope`, `network_mode: host`, port 18080, journald logging, healthcheck on. Between runs `si-docker.sh --test stop` / `start`.
* **Native control.** The host has python 3.9 only and installing packages on a shared host is not allowed, so the control is **the image's own root
  filesystem exported to `/opt/si-c31/native/rootfs`**, a venv inside it with the 0.22.2 wheel (`pip install --no-deps` on top of the image's dependencies), started as
  transient unit `si-c31-native` (`systemd-run -p RootDirectory=... -p MountAPIVFS=yes -p BindPaths=...`), user 5931 via `setpriv` (all capabilities dropped),
  no seccomp filter, no container namespaces, no docker logging, journald stdout. Port 18081. Same binaries, same python 3.12, same libraries, same
  `srt-live-transmit` and ffmpeg as the container: **the A/B isolates the container runtime (seccomp, namespaces, cgroup, bind mounts, healthcheck exec, log pipe), not
  Python 3.11 vs 3.12 and not the lab toolchain.** cgroups read: `system.slice/si-c31-native.service` and `system.slice/docker-<id>.scope` (`cpu.stat usage_usec`, `memory.current`).
* **Same config.** `tests/cycle31/bench/mkconfig.py` writes the same `config.json` (only `http_port` differs, 18080 vs 18081), data root `/opt/si-c31/data`
  (same absolute path inside and outside the container), a fresh empty data directory for every run, caller-mode SRT inputs `srt://198.19.245.128:<port>`.
* **Order and hygiene.** One mode at a time, A-B-A-B (native, docker, native, docker). Before every run: stop both, new data dir, `sync; echo 3 > /proc/sys/vm/drop_caches`
  (test host only), start, 60 s warm-up, then the measurement window (20 min B1a, 15 min B1c/B5). `bench.py` samples every 10 s (`GET /api/status`, `/api/health` every 60 s) and
  takes t0/t1 snapshots of cgroup CPU and memory, `/proc/net/snmp` Udp, `/proc/stat`, NIC counters, load average, `docker stats` of the 25 foreign containers and dockerd/containerd/shim CPU and RSS.
  SRT counters (`packetsLost`, `packetsDropped`, `packetsRetransmitted`, RTT) come from `GET /api/streams/<id>/srt` at the end of the window (cumulative since connect, includes the 60 s warm-up).
* **SRT source load.** At most 3 clients per port from this test at any time (1, 2, 3 per port in B1a, B1c28, B1c36), never refused, no reconnects.
* **Noise.** The host is shared. The foreign containers used 0.4-0.85 cores in all runs (supabase, pooler, analytics); load average at run start 0.6-8.6 with two exceptions (see 4.4).
  Differences are therefore judged against the observed run-to-run range of the same mode (column "range N / D" = (max-min)/mean across repeats).

## 3. SRT reachability and source characterisation (step 2)

Native control, one input per port (14 inputs): all 14 reached `running` within 60 s, RTT 0.26-0.44 ms, 0 CC errors at connect.
Each carries one program, SRT latency negotiated 200 ms, `srt-live-transmit` used.

| port | 55007 55005 55011 55003 55001 55008 55009 55012 55004 55002 55010 | 55006 | 60001 | 55013 |
|---|---|---|---|---|
| mean bitrate | 20.0 Mb/s | 20.0 Mb/s | 32.0 Mb/s | 50.0 Mb/s |

Sum 322 Mb/s for one client per port. A reference capture of 55007: MPEG-2 1080i 29.97 fps, 2 x AC-3 5.1, 600 s = 1.5 GB.

## 4. B1: live SRT inputs

Columns: native A1, docker B1, native A2, docker B2 (B1c36 also A3/B3). "spread" = (max-min)/mean over the repeats of that mode.

### 4.1 B1a: 14 inputs, 20 min, 322 Mb/s

| metric | native A1 | docker B1 | native A2 | docker B2 | native mean | docker mean | docker vs native | range N / D |
|---|---|---|---|---|---|---|---|---|
| service cgroup CPU (cores) | 1.2845 | 1.2876 | 1.2413 | 1.2369 | 1.2629 | 1.2623 | -0.1 % | 3.4 / 4.0 % |
|   user (cores) | 1.0529 | 1.0584 | 1.0277 | 1.0216 | 1.0403 | 1.0400 | -0.0 % | 2.4 / 3.5 % |
|   system (cores) | 0.2316 | 0.2292 | 0.2136 | 0.2153 | 0.2226 | 0.2223 | -0.2 % | 8.1 / 6.3 % |
| memory.current mean (MB) | 3476 | 3457 | 3476 | 3448 | 3476 | 3452 | -0.7 % | 0.0 / 0.2 % |
| memory.current max sampled (MB) | 3498 | 3482 | 3502 | 3473 | 3500 | 3478 | -0.6 % | 0.1 / 0.3 % |
| udp InErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| udp RcvbufErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| host busy (cores, all processes) | 1.85 | 1.86 | 1.79 | 1.83 | 1.82 | 1.85 | +1.4 % | 3.3 / 1.6 % |
| foreign busy (host minus service, cores) | 0.57 | 0.57 | 0.55 | 0.59 | 0.56 | 0.58 | +3.6 % | 3.6 / 3.4 % |
| inputs running / configured | 14 | 14 | 14 | 14 | 14 | 14 | +0.0 % | 0.0 / 0.0 % |
| sum of mean bitrates (Mb/s) | 322.00 | 322.00 | 322.00 | 322.00 | 322.00 | 322.00 | +0.0 % | 0.0 / 0.0 % |
| NIC rx (Mb/s) | 336.9 | 336.9 | 336.9 | 337.0 | 336.9 | 336.9 | +0.0 % | 0.0 / 0.0 % |
| socket_drops_total (sum) | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| CC errors (sum, window) | 9 | 25 | 24 | 4 | 16 | 14 | -12.1 % | 90.9 / 144.8 % |
| sync + TEI errors (sum) | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| receiver reconnects + restarts | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| SRT pktRcvLoss (sum, whole connection) | 21671 | 21360 | 20496 | 21140 | 21084 | 21250 | +0.8 % | 5.6 / 1.0 % |
| SRT pktRcvDrop (sum) | 32 | 73 | 76 | 9 | 54 | 41 | -24.1 % | 81.5 / 156.1 % |
| SRT retransmitted (sum) | 22303 | 21646 | 20627 | 21457 | 21465 | 21552 | +0.4 % | 7.8 / 0.9 % |
| SRT msRTT mean of per-input avg (ms) | 0.342 | 0.356 | 0.344 | 0.335 | 0.343 | 0.346 | +0.7 % | 0.6 / 6.1 % |
| SRT msRTT max (ms) | 1.8 | 2.7 | 5.2 | 2.1 | 3.5 | 2.4 | -31.6 % | 98.4 / 25.9 % |
| receiver sample interval p99 (s) | 1.0053 | 1.0053 | 1.0053 | 1.0053 | 1.0053 | 1.0053 | +0.0 % | 0.0 / 0.0 % |
| receiver sample interval max (s) | 1.0056 | 1.0054 | 1.0057 | 1.0055 | 1.0057 | 1.0055 | -0.0 % | 0.0 / 0.0 % |
| receive_loop_age p99 (ms) | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | +0.0 % | 0.0 / 0.0 % |
| receiver_lag_ms samples (null for srt-live-transmit) | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| GET /api/status p50 (ms, in-host sampler) | 26.2 | 26.2 | 27.4 | 27.0 | 26.8 | 26.6 | -0.7 % | 4.5 / 3.0 % |
| GET /api/status p99 (ms) | 65.4 | 52.4 | 54.4 | 62.2 | 59.9 | 57.3 | -4.3 % | 18.4 / 17.1 % |
| receiver process CPU mean (% of one core, per input) | 6.23 | 6.23 | 6.06 | 5.96 | 6.14 | 6.10 | -0.8 % | 2.8 / 4.4 % |

Per-input mean bitrate, docker vs native: worst relative difference 0.010 % over 14 inputs (criterion 0.1 %).
CC errors per input-hour: native 1.93 / 5.14 (mean 3.53), docker 5.35 / 0.86 (mean 3.10); allowed docker <= native + max(2, 3 %) = 5.53.

Criteria: socket drops 0 (PASS), RcvbufErrors 0 (PASS), bitrate within 0.1 % (PASS, worst input 0.018 % docker vs native, native vs native 0.010 %), CPU within +3 % (PASS, -0.1 %),
CC/TEI/sync (PASS: sync and TEI 0 everywhere; CC per input-hour docker 3.1 vs native 3.5, the CC counts follow the SRT drops of the network path and differ 4x between repeats of the **same** mode),
lag p99 (NOT MEASURABLE: `receiver_lag_ms` is null for srt-live-transmit inputs; the receive-loop proxies, `sample_interval` p99 1.0053 s and `receive_loop_age` p99 5 ms, are identical in all four runs).
SRT `pktRcvLoss` is about 1 500 packets per input per 21 min (about 0.06 %), recovered by retransmission (retransmitted >= lost); `pktRcvDrop` 9-76 per run: a property of the source/path, equal in both modes.

### 4.2 B1c: 28 inputs (2 per port), 15 min, 644 Mb/s

| metric | native A1 | docker B1 | native A2 | docker B2 | native mean | docker mean | docker vs native | range N / D |
|---|---|---|---|---|---|---|---|---|
| service cgroup CPU (cores) | 2.6207 | 2.6282 | 2.5740 | 2.6239 | 2.5973 | 2.6261 | +1.1 % | 1.8 / 0.2 % |
|   user (cores) | 2.1511 | 2.1590 | 2.1134 | 2.1522 | 2.1322 | 2.1556 | +1.1 % | 1.8 / 0.3 % |
|   system (cores) | 0.4696 | 0.4692 | 0.4606 | 0.4718 | 0.4651 | 0.4705 | +1.2 % | 1.9 / 0.6 % |
| memory.current mean (MB) | 6832 | 6792 | 6830 | 6796 | 6831 | 6794 | -0.5 % | 0.0 / 0.0 % |
| memory.current max sampled (MB) | 6887 | 6844 | 6885 | 6844 | 6886 | 6844 | -0.6 % | 0.0 / 0.0 % |
| udp InErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| udp RcvbufErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| host busy (cores, all processes) | 3.41 | 3.41 | 3.41 | 3.33 | 3.41 | 3.37 | -1.2 % | 0.0 / 2.4 % |
| foreign busy (host minus service, cores) | 0.79 | 0.78 | 0.84 | 0.71 | 0.81 | 0.74 | -8.6 % | 6.1 / 9.4 % |
| inputs running / configured | 28 | 28 | 28 | 28 | 28 | 28 | +0.0 % | 0.0 / 0.0 % |
| sum of mean bitrates (Mb/s) | 643.99 | 643.99 | 643.89 | 644.01 | 643.94 | 644.00 | +0.0 % | 0.0 / 0.0 % |
| NIC rx (Mb/s) | 673.9 | 674.2 | 674.1 | 673.8 | 674.0 | 674.0 | +0.0 % | 0.0 / 0.1 % |
| socket_drops_total (sum) | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| CC errors (sum, window) | 462 | 454 | 485 | 490 | 474 | 472 | -0.3 % | 4.9 / 7.6 % |
| sync + TEI errors (sum) | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| receiver reconnects + restarts | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| SRT pktRcvLoss (sum, whole connection) | 36390 | 32350 | 35341 | 38213 | 35866 | 35282 | -1.6 % | 2.9 / 16.6 % |
| SRT pktRcvDrop (sum) | 12246 | 10153 | 10240 | 12957 | 11243 | 11555 | +2.8 % | 17.8 / 24.3 % |
| SRT retransmitted (sum) | 43763 | 37253 | 41843 | 43013 | 42803 | 40133 | -6.2 % | 4.5 / 14.4 % |
| SRT msRTT mean of per-input avg (ms) | 1.242 | 1.416 | 1.178 | 1.099 | 1.210 | 1.257 | +3.9 % | 5.3 / 25.2 % |
| SRT msRTT max (ms) | 27.3 | 14.0 | 32.7 | 17.2 | 30.0 | 15.6 | -47.9 % | 18.0 / 20.5 % |
| receiver sample interval p99 (s) | 1.0053 | 1.0053 | 1.0053 | 1.0053 | 1.0053 | 1.0053 | +0.0 % | 0.0 / 0.0 % |
| receiver sample interval max (s) | 1.0057 | 1.0059 | 1.0058 | 1.0063 | 1.0057 | 1.0061 | +0.0 % | 0.0 / 0.0 % |
| receive_loop_age p99 (ms) | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | +0.0 % | 0.0 / 0.0 % |
| receiver_lag_ms samples (null for srt-live-transmit) | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| GET /api/status p50 (ms, in-host sampler) | 42.2 | 42.0 | 41.5 | 41.0 | 41.9 | 41.5 | -0.8 % | 1.7 / 2.4 % |
| GET /api/status p99 (ms) | 108.7 | 109.8 | 107.2 | 111.0 | 108.0 | 110.4 | +2.3 % | 1.4 / 1.1 % |
| receiver process CPU mean (% of one core, per input) | 6.31 | 6.32 | 6.14 | 6.36 | 6.22 | 6.34 | +1.8 % | 2.7 / 0.6 % |

Per-input mean bitrate, docker vs native: worst relative difference 0.034 % over 28 inputs (criterion 0.1 %).
CC errors per input-hour: native 65.93 / 69.22 (mean 67.58), docker 64.79 / 69.93 (mean 67.36); allowed docker <= native + max(2, 3 %) = 69.60.

All criteria PASS (CPU +1.1 % with native range 1.8 % and docker range 0.2 %; worst bitrate difference 0.064 % where native vs native is 0.057 %).
At this rate SRT starts to drop (10-13 k `pktRcvDrop` per run, about 2-3 packets/s overall) in **both** modes: the source or the 1 GbE path is the limit, not the container.

### 4.3 B1c: 36 inputs (3 per port on the 12 ports of 20 Mb/s), 15 min, 720 Mb/s (NIC rx 754 Mb/s of 1000)

42 inputs (3 per port on all 14 ports = 966 Mb/s payload) were not run: the NIC would saturate and the other hosts' traffic and the source would be distorted.
The first A-B-A-B gave docker +2.7 % CPU (all docker runs above all native runs), close to the 3 % limit, so a third pair (A3/B3) was added.

| metric | native A1 | docker B1 | native A2 | docker B2 | native A3 | docker B3 | native mean | docker mean | docker vs native | range N / D |
|---|---|---|---|---|---|---|---|---|---|---|
| service cgroup CPU (cores) | 3.0121 | 3.1036 | 2.9984 | 3.0667 | 3.0673 | 3.0344 | 3.0259 | 3.0682 | +1.4 % | 2.3 / 2.3 % |
|   user (cores) | 2.4553 | 2.5308 | 2.4554 | 2.5002 | 2.5058 | 2.4821 | 2.4722 | 2.5044 | +1.3 % | 2.0 / 1.9 % |
|   system (cores) | 0.5569 | 0.5728 | 0.5430 | 0.5665 | 0.5615 | 0.5523 | 0.5538 | 0.5639 | +1.8 % | 3.3 / 3.6 % |
| memory.current mean (MB) | 7835 | 7759 | 7827 | 7771 | 7859 | 7748 | 7840 | 7759 | -1.0 % | 0.4 / 0.3 % |
| memory.current max sampled (MB) | 7891 | 7818 | 7884 | 7829 | 7912 | 7806 | 7896 | 7818 | -1.0 % | 0.4 / 0.3 % |
| udp InErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| udp RcvbufErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| host busy (cores, all processes) | 3.76 | 3.86 | 3.73 | 3.80 | 3.79 | 3.75 | 3.76 | 3.80 | +1.2 % | 1.6 / 2.9 % |
| foreign busy (host minus service, cores) | 0.75 | 0.76 | 0.73 | 0.73 | 0.72 | 0.72 | 0.73 | 0.74 | +0.5 % | 4.1 / 5.4 % |
| inputs running / configured | 36 | 36 | 36 | 36 | 36 | 36 | 36 | 36 | +0.0 % | 0.0 / 0.0 % |
| sum of mean bitrates (Mb/s) | 719.95 | 719.92 | 719.71 | 719.64 | 719.60 | 719.32 | 719.75 | 719.63 | -0.0 % | 0.0 / 0.1 % |
| NIC rx (Mb/s) | 753.7 | 753.6 | 753.6 | 753.9 | 753.8 | 753.7 | 753.7 | 753.7 | +0.0 % | 0.0 / 0.0 % |
| socket_drops_total (sum) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| CC errors (sum, window) | 3471 | 2901 | 2952 | 5465 | 4824 | 4000 | 3749 | 4122 | +9.9 % | 49.9 / 62.2 % |
| sync + TEI errors (sum) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| receiver reconnects + restarts | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| SRT pktRcvLoss (sum, whole connection) | 64789 | 66179 | 51923 | 89756 | 118237 | 79211 | 78316 | 78382 | +0.1 % | 84.7 / 30.1 % |
| SRT pktRcvDrop (sum) | 19518 | 21289 | 19805 | 23797 | 28471 | 24412 | 22598 | 23166 | +2.5 % | 39.6 / 13.5 % |
| SRT retransmitted (sum) | 90044 | 84379 | 62935 | 126454 | 170951 | 102863 | 107977 | 104565 | -3.2 % | 100.0 / 40.2 % |
| SRT msRTT mean of per-input avg (ms) | 1.828 | 1.662 | 1.454 | 2.240 | 2.261 | 2.208 | 1.848 | 2.037 | +10.2 % | 43.7 / 28.4 % |
| SRT msRTT max (ms) | 39.7 | 39.1 | 34.3 | 39.6 | 39.3 | 38.9 | 37.8 | 39.2 | +3.8 % | 14.2 / 1.8 % |
| receiver sample interval p99 (s) | 1.0053 | 1.0053 | 1.0053 | 1.0053 | 1.0054 | 1.0053 | 1.0053 | 1.0053 | -0.0 % | 0.0 / 0.0 % |
| receiver sample interval max (s) | 1.0194 | 1.0365 | 1.0116 | 1.0057 | 1.0057 | 1.0056 | 1.0122 | 1.0159 | +0.4 % | 1.4 / 3.0 % |
| receive_loop_age p99 (ms) | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | 5.0 | +0.0 % | 0.0 / 0.0 % |
| receiver_lag_ms samples (null for srt-live-transmit) | 0 | 0 | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| GET /api/status p50 (ms, in-host sampler) | 55.8 | 53.7 | 56.2 | 56.8 | 57.0 | 57.4 | 56.3 | 56.0 | -0.7 % | 2.1 / 6.6 % |
| GET /api/status p99 (ms) | 147.8 | 151.3 | 143.2 | 142.8 | 177.6 | 180.5 | 156.2 | 158.2 | +1.3 % | 22.0 / 23.8 % |
| receiver process CPU mean (% of one core, per input) | 5.29 | 5.62 | 5.36 | 5.59 | 5.54 | 5.47 | 5.40 | 5.56 | +3.0 % | 4.6 / 2.7 % |

Per-input mean bitrate, docker vs native: worst relative difference 0.114 % over 36 inputs (criterion 0.1 %).
CC errors per input-hour: native 385.32 / 327.71 / 535.52 (mean 416.19), docker 322.05 / 606.68 / 444.05 (mean 457.59); allowed docker <= native + max(2, 3 %) = 428.67.

Result: CPU +1.4 % over three pairs (the first pair alone said +2.7 %, the third pair reversed the sign: A3 3.067 vs B3 3.034), inside the 2.3 % range of each mode: **PASS, no measurable CPU divergence up to 36 inputs.**
Socket drops 0, RcvbufErrors 0, no restarts or reconnects: PASS. CC counts: docker mean 458 vs native 416 per input-hour (+10 %), but native alone ranges 328-536 and docker 322-607 and the
count tracks SRT `pktRcvDrop`/`pktRcvLoss` of the network path (highest in B2 and A3): **not resolvable, inconclusive, not evidence of a container effect.** The 0.1 % bitrate criterion cannot be
judged here: native vs native already differs by 0.14-0.21 % on single inputs at this load (per-second rate dips during SRT recovery). Receiver sample interval max 1.006-1.037 s in both modes (one 1.037 s outlier in B1).

### 4.4 Noise record

Load average (1 min) at the start of the windows: 2.7, 8.6, 2.8, 2.3 (B1a A1 B1 A2 B2); 4.2, 2.9, 4.3, 5.0 (B1c28); 3.1, **74.6**, 3.2, 4.4, 6.1, 5.4 (B1c36 A1 B1 A2 B2 A3 B3). The 74.6 spike at the start of B1c36-B1 (and 8.6 in B1a-B1)
was already decaying by the end of the run (1-min load 5.2 at t1) and is probably the cache drop plus foreign container activity; B1c36-B1 is also the highest CPU docker run (3.104). Without it the docker mean
would be 3.050 (+0.8 %). Foreign containers' CPU summed by `docker stats` at t0: 7-82 % of one core (median about 40 %), `/proc/stat` busy minus the service cgroup: 0.42-0.85 cores in all runs, equal for A and B.

## 5. B3: capture and disk

120 s simultaneous `POST /api/capture` (record, analyze off) on all 14 inputs, A-B-A-B, followed by a TS check (sync byte, TEI, continuity per PID) of each file.

| run | files | total bytes | MB/s total | start calls (14 in parallel) | live CC delta / socket drops / restarts | TS check: packets, CC err, sync, TEI | service CPU (cores) | RcvbufErrors |
|---|---|---|---|---|---|---|---|---|
| native A1 | 14 | 4 830 151 272 | 40.251 | 0.11 s | 0 / 0 / 0 | 25 692 294, 0, 0, 0 | 1.340 | 0 |
| docker B1 | 14 | 4 830 151 272 | 40.251 | 0.46 s | 0 / 0 / 0 | 25 692 442, 0, 0, 0 | 1.364 | 0 |
| native A2 | 14 | 4 830 151 272 | 40.252 | 0.25 s | 0 / 0 / 0 | 25 692 511, 0, 0, 0 | 1.358 | 0 |
| docker B2 | 14 | 4 830 151 272 | 40.251 | 0.45 s | 0 / 0 / 0 | 25 692 311, 0, 0, 0 | 1.367 | 0 |

PASS (within 3 %: bytes identical, CPU +1.2 %; 0 gaps, 0 drops). The 14 parallel start calls take 0.11-0.25 s native vs 0.45-0.46 s docker (container exec/seccomp on the capture path? or noise: 2 vs 2 samples, an
observation, not a criterion). 10 GiB sequential `dd if=/dev/zero bs=1M count=10240 oflag=direct` into the bind-mounted `/opt/si-c31/data/captures` (app idle, page cache dropped before):

| run | location | MB/s | 10 GiB wall |
|---|---|---|---|
| native A1 | host (outside container) | 60.3 | 178.0 s |
| docker B1 | `docker exec` (inside container, uid 5931) | 59.1 | 181.7 s |
| native A2 | host | 58.3 | 184.2 s |
| docker B2 | inside | 57.9 | 185.5 s |
| reference, same dir, host dd right after each of the above | host | 61.3, 64.0, 61.3, 61.6 | - |

Inside 58.5 vs outside 59.3 MB/s = -1.3 % (spread of the outside pair 3.4 %): PASS (within 3 %). The disk (shared LVM root) only delivers about 60 MB/s for direct 1 MiB writes: the 4.83 GB capture stream of 40 MB/s is close to that and still
lossless in both modes.

## 6. B4: media (frame index, 50 frame grabs, proxy, captions), one 10 min capture, 2 runs per mode

Reference: 600 s MPEG-2 1080i capture of SRT 55007 (17 953 frames, 1.5 GB; the design asked for HEVC). Fresh cache and page cache dropped before each run. Wall seconds (cgroup CPU seconds):

| step | native A1 | docker B1 | native A2 | docker B2 | docker vs native (wall) |
|---|---|---|---|---|---|
| media info | 2.01 (0.20) | 1.45 (0.20) | 1.97 (0.21) | 1.36 (0.20) | -29 % (cold-start, sub-2 s) |
| frame index (`/api/media/index`) | 16.70 (66.9) | 16.37 (71.2) | 17.71 (65.7) | 15.68 (68.5) | -6.9 % wall, +5.3 % CPU |
| 50 frame grabs (jpg 640 px) | 11.64 (48.8) | 11.49 (48.9) | 11.34 (48.3) | 11.47 (48.8) | -0.1 % (median grab 0.226 s both) |
| playback proxy 960 px | 46.13 (380.1) | 47.13 (386.2) | 46.12 (379.8) | 46.12 (381.4) | +1.1 % wall, +1.0 % CPU |
| captions job | 47.12 (53.3) | 48.13 (53.9) | 47.13 (52.9) | 48.12 (53.8) | +2.1 % wall, +1.5 % CPU |

PASS on wall time (<= 5 %; proxy and captions are polled at 1 s so +1 s is the polling step). Caveat: two repeats, MPEG-2 not HEVC, same FFmpeg binary in both modes, so this measures the runtime only. The frame-index CPU is +5.3 %
(wall the opposite sign): multi-threaded index decode, probably scheduler noise on a shared host, not resolvable with 2 repeats.

## 7. B5: idle, 15 min, no inputs

| metric | native A1 | docker B1 | native A2 | docker B2 | native mean | docker mean | docker vs native | range N / D |
|---|---|---|---|---|---|---|---|---|
| service cgroup CPU (cores) | 0.0095 | 0.0072 | 0.0099 | 0.0072 | 0.0097 | 0.0072 | -25.8 % | 4.1 / 0.0 % |
|   user (cores) | 0.0049 | 0.0058 | 0.0052 | 0.0058 | 0.0050 | 0.0058 | +14.9 % | 5.9 / 0.0 % |
|   system (cores) | 0.0046 | 0.0013 | 0.0047 | 0.0014 | 0.0046 | 0.0014 | -71.0 % | 2.2 / 7.4 % |
| memory.current mean (MB) | 102 | 104 | 104 | 106 | 103 | 105 | +2.0 % | 2.0 / 2.0 % |
| memory.current max sampled (MB) | 103 | 115 | 105 | 114 | 104 | 115 | +10.3 % | 2.0 / 1.0 % |
| udp InErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| udp RcvbufErrors delta | 0 | 0 | 0 | 0 | 0 | 0 | +nan % | 0.0 / 0.0 % |
| host busy (cores, all processes) | 0.43 | 0.43 | 0.43 | 0.43 | 0.43 | 0.43 | +0.0 % | 0.0 / 0.0 % |
| foreign busy (host minus service, cores) | 0.42 | 0.42 | 0.42 | 0.42 | 0.42 | 0.42 | +0.0 % | 0.0 / 0.0 % |
| dockerd CPU (cores, all containers on the host) | 0.0142 | 0.0148 | 0.0138 | 0.0144 | 0.0140 | 0.0146 | +4.3 % | 2.9 / 2.7 % |
| dockerd RSS (MB) | 286.8 | 290.3 | 287.9 | 287.8 | 287.4 | 289.1 | +0.6 % | 0.4 / 0.9 % |
| containerd CPU (cores, all containers on the host) | 0.0142 | 0.0151 | 0.0148 | 0.0149 | 0.0145 | 0.0150 | +3.4 % | 4.1 / 1.3 % |
| containerd RSS (MB) | 111.8 | 110.1 | 105.5 | 106.6 | 108.7 | 108.3 | -0.3 % | 5.8 / 3.2 % |
| shim CPU (cores, all containers on the host) | 0.0155 | 0.0152 | 0.0149 | 0.0153 | 0.0152 | 0.0152 | +0.3 % | 3.9 / 0.7 % |
| shim RSS (MB) | 272.5 | 290.9 | 279.6 | 303.4 | 276.1 | 297.1 | +7.6 % | 2.6 / 4.2 % |

App cgroup CPU: native 0.97 % of one core, docker 0.72 % (healthcheck exec included): within +0.5 pp, PASS. Memory 103 vs 105 MB mean (peak sampled 104 vs 115 MB: probably the
`si-healthcheck` exec every 30 s). Runtime overhead: dockerd + containerd + shim CPU differs docker minus native by +0.0006 + 0.0005 + 0.0000 = +0.0011 cores (0.11 % of one core, below the 0.2 % limit; but these are shared with the 25
foreign containers and the differences are within their own spread) and RSS +1.7 + (-0.4) + 21 = about +22 MB (limit 150 MB). PASS.

## 8. B6 and other checks

### 8.1 B6: 1000 x GET /api/status (14 live inputs, 71 KB payload)

| run | on the host (python urllib, new connection each) p50 / p99 / max | from this Mac through an SSH tunnel (curl, one connection) p50 / p99 / max |
|---|---|---|
| native A1 | 2.2 / 2.4 / 34 ms | 167.8 / 338.5 / 566 ms |
| docker B1 | 2.1 / 2.8 / 38 ms | 167.0 / 423.8 / 841 ms |
| native A2 | 2.1 / 2.5 / 151 ms | 168.5 / 364.9 / 932 ms |
| docker B2 | 2.1 / 2.7 / 57 ms | 167.4 / 420.0 / 570 ms |

The test host firewall blocks 18080/18081 from other hosts and must not be changed, so the "other host" request went through an SSH tunnel (the tunnel and the Mac network dominate: 167 ms p50). p50 is identical (167-168 ms; 2.1-2.2 ms on the host).
p99 on the host is +0.3 ms docker (2.45 vs 2.75 ms, +11 % but far below +5 ms). The tunnel p99 is 340-365 ms native vs 420-424 ms docker in both pairs (+60 ms, above the +10 %): the container uses host networking and the same code, a 60 ms
tail cannot come from the container itself and native max values (566, 932 ms) show the tunnel jitter; **host measurement PASS, tunnel p99 inconclusive** (repeat from a host on the LAN with the port opened by the owner).

### 8.2 Not run in this cycle

* B1b synthetic multicast, multicast B1a/B3, `ip maddr`, IGMP, `SO_RCVBUF` 256 MiB with `rmem_max` 128 MiB: no multicast on the host (user decision), and the host `rmem_max` is the default 212992.
* B2 PQ 4K: no reference pair, peak memory (`memory.peak`) and score identity not measured. Note: `memory.peak` exists in the cgroups of this EL9 kernel (5.14.0-427), so the criterion is measurable on the lab (same kernel family).
* Cluster-style checks (HPA, rolling update) do not apply: this is a Docker host test.

## 9. Operations observations

* Docker logs: `journalctl -t si-c31-streamscope` holds only `StreamInsight listening on http://0.0.0.0:18080` per start (the cache.cycle info events excluded), 43 starts in total (both modes), one `warning:` line in the whole test: `upload staging /opt/si-c31/data/.staging is on another filesystem than some targets` at the first native B4 run (artifact of the native control's separate bind mounts, never seen in the container; harmless), no error, traceback or exception.
* Container: RestartCount 0, healthcheck `healthy` after install and during the B6 runs (last 5 probes exit 0, FailingStreak 0). After `compose stop`, `docker inspect` of the exited container reports `unhealthy` (cosmetic; `si-docker.sh status` after a stop would print it).
* `si-docker.sh --test install`, `stop`, `start`, `test-cleanup --purge-data` worked as documented (cleanup stopped the container with exit code 0 and removed the project files; the images and build cache are not covered, see 10).
* `/api/health` reports `deployment: docker`, `image: si-c31-streamscope:0.22.2-31a7e28` in container mode (C1/C2 of W1 verified).

## 10. Defects and proposed patches (nothing was changed in `src/` or `packaging/`)

| # | Severity | Finding | Proposed patch |
|---|---|---|---|
| P1 | medium | The ECR repositories `streaminsight/streamscope` and `streaminsight/ffmpeg-static` were deleted by the 2026-11-16 cleanup; the documented build path (README "Build") cannot be followed until they are recreated and `ffmpeg-static` rebuilt from the lab's `ff.tar.xz`. | Recreate both repos and push once, or document that the cycle 31 image needs the Kaniko ffmpeg-static step first. The Dockerfile needed no change (all four overrides are build args). |
| P2 | medium | `si-docker.sh bench-prep` / `bench-switch` cannot be used in `--test` mode or without a persistent systemd unit named `streamscope` (`check "native unit ..." systemctl cat` fails; `bench-switch native` runs `systemctl start`). The A/B was driven by `tests/cycle31/bench/ctl.sh` instead. | In `cmd_bench_prep` guard the unit check with `((TEST)) \|\| check ...` and let `bench-switch` call `${SI_NATIVE_START_CMD:-systemctl start $SI_NATIVE_UNIT}` / `SI_NATIVE_STOP_CMD`. |
| P3 | low (doc) | Design 2.4 B1a asks for receiver lag p50/p99 from `/api/health` receivers: `lag_ms` is null for SRT/RIST inputs (srt-live-transmit, "SRT is re-buffered"), so the criterion only applies to UDP multicast inputs. | Reword B1a in the design: "lag p99 for UDP inputs; SRT/RIST: receiver sample interval and receive-loop age". |
| P4 | low (doc) | 1 GbE test hosts cannot take the "3 per port, 42 inputs" load (966 Mb/s): B1c needs a bandwidth budget (about 24 Mb/s per input at the lab's mix). | Add "keep NIC rx below 75 %" to 2.4/7.4. |
| P5 | low (doc) | The README test-host section does not say that firewalld blocks `SI_HTTP_PORT` for the B6 "other host" request (only the preflight warning). | Document `ssh -L` as the no-firewall-change alternative. |
| P6 | low | After `compose stop` the exited container shows `unhealthy`. | Cosmetic; ignore or have `cmd_status` print health only when running. |
| P7 | info | `prepare-context.sh` + macOS `tar` piped to GNU tar prints `LIBARCHIVE.xattr` warnings (harmless). | Use `COPYFILE_DISABLE=1 tar --no-xattrs` in the docs. |

## 11. Cleanup verification (host 198.51.100.59)

| object | baseline (2026-11-25 23:34) | after test (2026-11-26 07:25) |
|---|---|---|
| running containers | 25 | 25 |
| all containers | 28 | 28 (container list identical, ID and name) |
| images | 588 (list hash ee74cc12...) | 588 (same hash) |
| volumes | 6 (hash 64a6faee...) | 6 (same hash) |
| networks | 7 (hash 575d6a0e...) | 7 (same hash) |
| build cache entries | 39 (80.33 MB) | 39 (80.33 MB); 32 own entries removed by ID, 2 zero-byte local-context entries last |
| `/opt` | containerd, mpd, rh, (no si-c31) | containerd, mpd, rh |
| transient unit `si-c31-native`, processes, listeners 18080/18081/12121, `/tmp` files | - | none |
| firewalld ports, `rmem_max`, sysctl | unchanged (no change was made) | unchanged |

Removed: container, images `si-c31-streamscope`, `si-c31-ffmpeg`, the pulled `si-media-base:1.0.0` (this run pulled it), `/opt/si-c31` (rootfs 0.6 GB, 1.5 GB reference capture, data, ECR docker config with the token). Disk peak of the test about 20 GB
(10 GiB dd + 4.8 GB capture + 1.5 GB reference + images/rootfs 2 GB), root free space back to 173 GB. Not removable without touching shared state: the journald entries of the tags `si-c31-streamscope` and the unit `si-c31-native` (they age out with the shared journal).
`drop_caches` was written about 34 times (test host only).

## 12. Recommendation

**GO with changes for the Docker form, SRT-only evidence.** Containerisation adds no measurable cost for SRT ingest at 14-36 inputs and 322-720 Mb/s, for capture, disk writes, media jobs, idle and the HTTP API; the largest observed CPU difference
(+2.7 % in the first 36-input pair) disappeared with a third pair (+1.4 %, range 2.3 %).

Changes before release: (1) recreate the ECR repos and the `ffmpeg-static` scratch image (P1); (2) fix `bench-prep`/`bench-switch` for test mode (P2); (3) amend the design for SRT lag, NIC budget and firewall (P3-P5).

Still unverified and required before a customer GO on multicast sites: multicast ingest on the media NIC (IGMP, `SO_RCVBUF` with the host sysctl, `RcvbufErrors`, loss and jitter) at B1a/B1b scale; B2 PQ 4K wall time and `memory.peak`
(memory.peak is available on this kernel); B4 on the HEVC reference; the design's 60 min runs; and a repeat on a quiet host with the lab's static FFmpeg (the control here shares the container's toolchain, so Python 3.11 vs 3.12 and FFmpeg build effects were not measured).

## 13. Files

* Scripts: `tests/cycle31/bench/{ctl.sh,mkconfig.py,bench.py,run_all.sh,run_extra.sh,b3.py,b3_run.sh,b4.py,b4_run.sh,b6_http.sh,b6_run.sh,analyze.py,tables.py}`.
* Data: `tests/cycle31/bench/raw/*.json.gz` (per run: samples, t0/t1 snapshots, SRT stats), `summaries/summary-*.json`, `B3/`, `B4/`, `b6/`, `env.txt`, `baseline-host.txt`, `run_progress.log`.
