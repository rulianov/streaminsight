# StreamInsight user guide

Start page: [../README.md](../README.md).

StreamInsight is a Linux MPEG-TS monitoring and analysis service for small broadcast/IP facilities. One server monitors up to 10 simultaneous inputs, records 30 days of metrics and alarms, keeps rolling packet buffers, captures streams on demand, and analyzes live or offline transport-stream files from a web UI.

StreamInsight retains the `streamscope` Python package, command, systemd service, configuration/data paths and saved browser preferences for upgrade compatibility. The `streaminsight` command is also available after installation. Existing installations do not need a data migration or renamed service. The UI uses brand-inspired yellow accents; alarm and stream-health colors retain their operational meanings.

## Capabilities

### Inspector Alignment And Paired Playback

Load sources A and B, then use **Auto-align A/B > Find alignment**. The worker searches picture content within the selected offset range, verifies the match across independent moving regions, and proposes a frame offset. **Apply offset** adjusts A or B only when the match is reliable and the loaded sources have not changed. Static/repeated or inconsistent content, unmatched picture rates, and index/decode mismatches are rejected rather than guessed. The scan is limited to the first 18,000 decoded pictures; fingerprints and completed results are cached by file revision. Decoded presentation timestamps, not interlaced field-rate metadata, determine the picture cadence.

Indices, numbered-frame caches, playback proxies and alignment fingerprints are revisioned with the decoder configuration. Older cached indices are rebuilt automatically; reload open video sources after an upgrade. Alignment refuses any index/decoded-picture mismatch rather than applying a guessed offset.

Browser playback presents matched A/B frame numbers atomically. Both sides pause during buffering and recover together; one side is never deliberately shown ahead of the other. The **Playback** selector offers balanced 720p, low-bandwidth 540p and original-dimension proxies. These are playback previews only: stepping, PNG export and PSNR/SSIM continue to use original-size frames. New proxies preserve native frame cadence and use the exact Inspector first-picture timeline. Pair prefetch and coalesced cache-window decoding reduce repeated work. Smoothness still depends on browser decoding and network throughput; buffering is preferred to showing mismatched pictures.

### Captions And Subtitles

The TS Analyzer has a **Captions & subtitles** tab. Its explicit analysis action inventories per-PID/program payload and signaling, languages/services, CEA-608 fields, native CEA-708 service blocks, 608 compatibility data in A/53 transport, parity/sequence/truncation errors, DVB subtitle segment/page counts and teletext data units. Advertised descriptors are kept separate from observed payload and successfully decoded cues. Existing saved analyses need not be overwritten to use it.

Text extraction uses CCExtractor (tested native Linux 0.94 C decoder, per-program processing) and FFmpeg. Exports include SRT, WebVTT, supported SCC/native caption binary, raw A/53 blocks, a JSON report, decoder logs and a ZIP bundle. CC1/CC3 and CC2/CC4 are processed separately, as are 708 services. FFmpeg-supported separate text subtitle streams and DVB teletext text extraction are supported. DVB bitmap streams have native-track and PNG/XML exports; optional Tesseract English OCR is explicitly labeled and limited to 200 cues. PGS/DVD bitmap tracks can be exported natively; OCR/rendering for those formats, SCTE-27 rendering, encrypted tracks and burned-in text are not claimed as decoded. No tool supports every subtitle format or arbitrary character set: missing/unsupported decoders and failed partial exports appear as warnings. Full cue files are downloadable even when the transcript preview is capped.

Install `ccextractor`, `ffmpeg`/`ffprobe`, and optionally `tesseract` plus language data in the service PATH. Some official CCExtractor binaries require newer glibc than Rocky 9; use a compatible native package/build rather than replacing libc. NumPy and the `srt` parser are installed with the Python package. Heavy alignment/caption tasks run in a low-priority isolated worker, one at a time, with a bounded queue and timeout. Caption OCR is not ground truth, SRT/WebVTT cannot preserve all 708 styling, and cue timestamps are decoder-relative.

Clock display defaults to the browser's locale preference; the header also offers saved 12-hour and 24-hour overrides for systems whose clock preference is not exposed by the browser. Times use the browser's local timezone.

### The Timeline (Overview and Alarms)

One view with four tracks over a shared time axis: **Alarms** (a bar for as long as an alarm was reported), **Bitrate** (TS total with its min-max band, and PIDs), **Network & clock** (one metric with its limit) and **SCTE-35** (when there are events). Overview shows the chosen input; Alarms shows what passes its filters, and with several inputs you click an input's name to see its bitrate and network tracks. Both pages share the time window.

- **Point at a time**: a small card beside the pointer names the alarms there and the values. Nothing else changes: lists and panels never follow the pointer.
- **Choose a moment**: **click** a time or a bar. On Overview the panel beside the graph (below it on screens narrower than 1100 px) then shows that time: alarms, SCTE-35 events, TS and PID bitrates, network and link values; **Back to latest** or **Esc** returns. On Alarms the list shows only the alarms of that moment; **Show the whole range** or **Esc** returns. Choosing a moment pauses **Live**, removing it resumes it.
- **Look at one alarm** (Overview): click an alarm in the panel or its bar in the graph. The panel then shows only that alarm: when it started and ended, its PID, what viewers notice, the first thing to do, whom to tell and its messages. **All alarms** or **Esc** goes back.
- **Where did the errors come from?** SRT and RIST channels have an extra **SRT link** / **RIST link** track, and marks under it (under Network & clock for RTP and UDP). See [Errors from the SRT link, or already in the stream?](#errors-from-the-srt-link-or-already-in-the-stream).
- **Choose the window**: presets from 5 minutes to 30 days, **Custom…** for From/To, drag across the graphs to zoom, **Back** or double-click to return. Shift+drag, dragging the time axis, or the small history strip below moves the window. ⌘/Ctrl+wheel and pinch zoom. **Live** follows the present; any zoom into the past or choosing a moment pauses it.
- **Keyboard** (with the Timeline focused): ← → move the crosshair (Shift: faster), Home/End, Enter chooses the moment, Esc releases the chosen alarm, then the moment, + and − zoom, PageUp/PageDown move, N and P go to the next and previous alarm, L toggles Live, Backspace goes back. On the Alarms page **/** goes to the search.
- The list beside the graph shows or hides PIDs (the seven largest are shown at first). **0-based / Fit / Log** sets the bitrate axis. **Table** shows the window as numbers. A hatched area means nothing was recorded; values are never filled in.

The SRT/RIST link window keeps its own From/To controls; drag across its charts to zoom, and both charts share one crosshair.

For windows within the last hour, bitrate comes from the input's live 1 s history (TS and per-PID). If the input was restarted inside the window, the earlier part is filled from the stored 1 s TS totals and PIDs use 1-minute averages. Longer windows use time buckets: the line is the bucket average and the band shows its minimum and maximum, so a short outage stays visible. While an SRT input waits to reconnect, 0 b/s is recorded every second.

SRT history is now stored as minute summaries under the configured retention policy, including RTT minimum/maximum and packet counters. Historical RTT and counter summaries apply to the selected window; live health verdicts remain labeled separately. SRT data recorded before this feature cannot be recovered. Alarm durations accept minutes, hours or days and retain legacy saved filters.

Thumbnail generation decodes references before selecting keyframes, rather than skipping reference pictures/fields at the decoder. A keyframe is published only after a following picture has been decoded: a rolling buffer can end inside a picture, and FFmpeg can conceal that incomplete picture while still exiting successfully. A failed decode or unverifiable candidate keeps the previous clean image. Inspector frame requests share in-flight work and its decoded-image cache is capped near 96 MiB; image formats and exact-frame selection are unchanged.

- UDP multicast with an explicitly selected receive interface
- Per-socket multicast-group isolation (`IP_MULTICAST_ALL=0` on Linux), so inputs sharing one UDP port only receive their configured group
- UDP unicast
- RTP multicast/unicast with RTP sequence-loss detection
- SRT inputs, caller or listener, with AES-128/192/256 encryption, through `srt-live-transmit` (libsrt link statistics: RTT, loss, retransmissions, unrecovered packets, latency recommendation) or FFmpeg, received byte-for-byte without re-multiplexing, with configurable latency and automatic reconnection
- RIST inputs (main profile), caller or listener, with AES-128/256 encryption, through `ristreceiver` (librist link statistics: RTT, loss before and after retransmission, NACK rounds, buffer headroom, link quality), received byte-for-byte, with configurable buffer and automatic reconnection
- ETSI TR 101 290 priority 1/2/3 and other alarms, per-PID alarms, and a searchable alarm history with filters by input, priority, alarm type and PID
- One timeline for alarms, TS and per-PID bitrate, network metrics and SCTE-35: point at any moment to read every value (1 s resolution for the last hour, history for 30 days)
- Stream-wall dashboard with fleet health, aggregate bitrate/PID counts, search, Active/Attention/Inactive filters, input type labels, a report button per channel, sortable feeds, edit/enable/disable/capture actions and per-input detail view
- Live JPEG thumbnails for a confirmed single-program, single-video transport stream (SPTS); multiple-program streams and feeds without exactly one video show why a preview is unavailable. Thumbnails refresh on a 1 s dashboard poll, use a shared low-priority decoder pool sized from CPU count (one to four jobs), and are not captured from MPTS to avoid showing the wrong service
- Live IP/network metrics per second: MDI Delay Factor and Media Loss Rate (RFC 4445), packet inter-arrival jitter and max gap, RTP loss / reordering / duplicates and RFC 3550 jitter, TS packet loss estimated from continuity counters for plain UDP
- Live clock metrics: PCR overall jitter (PCR value vs. arrival time), PCR clock drift in ppm over a rolling 30 s, PCR accuracy (±500 ns, only for CBR TS with null stuffing)
- Kernel receive timestamps (SO_TIMESTAMPNS) on Linux for accurate jitter measurement
- TS sync, TEI, continuity-counter, PCR interval and RTP loss monitoring
- PAT/PMT program, PID, stream-type and PCR-PID discovery
- Rolling TS capture followed by automatic deep analysis
- Offline analysis by server-side file picker or browser upload (streamed to disk, any size)
- Full PSI/SI decode: PAT, PMT (program and ES descriptors: registration/CUEI, ISO 639 language, ATSC/DVB AC-3, AVC video, stream identifier, CA, caption service, cue identifier, …), SDT; table version history and CRC status
- ETSI TR 101 290 priority 1/2/3 indicators with first-occurrence stream time
- PID map with bitrate, share, CC errors, scrambling and PCR carriage; includes PMT-advertised PIDs with zero captured packets. Silent event-driven SCTE-35 PIDs are not counted as missing-PID errors. Re-analyze older reports to apply this behavior.
- PCR interval and accuracy (jitter), PTS/DTS cadence, max PTS gap and DTS−PCR buffer delay per PID
- H.264 structure: IDR/I/P/B counts, GOP lengths, slices per picture, SPS/PPS/SEI/AUD/filler/EOS, A/53 GA94 captions
- MPEG-2 structure: picture types, GOP headers/closed GOPs, frame/field structure, progressive flags, VBV buffer size
- Scan type (progressive / interlaced / mixed) per video PID, read from the bitstream: H.264 SPS `frame_mbs_only_flag`, MBAFF and per-picture field/frame structure; MPEG-2 `progressive_sequence`, `progressive_frame`, picture structure and field order; HEVC SPS source flags; shown as a Scan column in the report header and a table in **Video & codecs**
- Offline graphs: PCR accuracy and PCR interval over time, and per-PID decoder buffer fullness and buffer delay against the buffer size signalled in the stream (MPEG-2 `vbv_buffer_size`, H.264 SPS HRD `cpb_size`, or the profile/level limit), with underflow markers
- Audio levels for every channel of every audio PID: peak, RMS, true peak, silence and clipping, EBU R128 loudness (integrated, range, momentary, short-term) with graphs over time
- Rolling buffer with a stop trigger: keep a buffer in memory and save a capture around an SCTE-35 message, an alarm or packet loss, with a configurable time before and after
- SCTE-35 PID discovery, section reassembly, CRC validation and full decode: splice_null, splice_schedule, splice_insert (out_of_network, splice_immediate, program/component splice, break_duration + auto_return, unique_program_id, avail_num), time_signal, private_command, and splice descriptors (avail, DTMF, segmentation with UPID and type names, time)
- SCTE-35 events carry packet number, byte offset, stream time and pre-roll relative to video PTS; offline events appear in the SCTE-35 log as `file:<name>`
- Findings summary flags the ad-insertion issues found in this project (multi-slice pictures, GA94 captions, EOS NALs, non-IDR splice points, splice_immediate)
- Timing diagnosis: every PCR / PTS / DTS / buffer problem is reported with PID, stream time, packet number and byte offset, the measured value against its limit, and an explanation of cause and effect; each location has an **Inspect** button that opens the frame in the Video Inspector. Checks: PCR interval > 40 ms and > 100 ms, PCR discontinuity, PCR accuracy (per 1 s window, restarted at splices), PTS repetition > 700 ms, DTS jumps, irregular video frame cadence, DTS order, PTS < DTS, buffer underflow (DTS before PCR), low buffer margin, and buffer delay above the ISO/IEC 13818-1 limits (1 s MPEG-2/audio, 10 s AVC/HEVC)
- Video Inspector: frame-exact decode of any frame of any video PID, A/B comparison, synchronized playback, PSNR/SSIM, selectable deinterlacer (Auto, bwdif, yadif, w3fdif) with field-order override
- Picture quality: full-reference VMAF (and VMAF NEG), PSNR, SSIM and MS-SSIM of encodes or live captures against their source (MOV/MXF ProRes, DNxHD, v210 and other uncompressed, MP4, TS, …), with automatic deinterlacing, scaling, frame-rate matching and content-based frame alignment that follows dropped or repeated pictures; several outputs of one source are overlaid in one graph
- SCTE-35 page filters over the whole stored history: time range, source, PID, command, event ID, segmentation type, out-of-network, splice immediate, bad CRC and free-text search, with CSV export
- Offline analysis and frame decoding run in separate low-priority processes, so they cannot cause packet loss on live inputs
- FFprobe codec/program/format report when FFprobe is installed
- PSI/SI export of every unique section found (PAT, CAT, PMT, NIT, SDT, BAT, EIT, TDT/TOT, ATSC PSIP, SCTE-35): TSDuck XML decoded (via `tstabcomp` when installed), TSDuck XML lossless generic (exact bytes), or binary section file; all, per PID/table, or a single section. Verified: both XML forms recompile with `tstabcomp` to byte-identical sections.
- SQLite storage with automatic retention pruning

StreamInsight targets a dedicated Linux server. There is no fixed input count limit; capacity depends on aggregate packet rate, CPU, receive buffers and rolling-buffer memory. Each enabled input runs in its own supervised process, so inputs do not share a Python interpreter lock. It is not intended to replace a compliance recorder or a full distributed monitoring platform.

## Requirements

| Item               | Requirement                                                                                                                                                                                                                                                                                                                                                     |
| ------------------ | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| OS                 | Linux with systemd (tested on RHEL/Rocky/Alma 9 with SELinux enforcing); a container image is also provided                                                                                                                                                                                                                                                     |
| Python             | 3.11 or newer. RHEL 9 ships 3.9, so install `python3.11` next to it; never replace the system `python3`                                                                                                                                                                                                                                                         |
| FFmpeg and FFprobe | **9.0.2 or newer** in `PATH` (tested: BtbN static `ffmpeg-n9.0-latest-linux64-gpl-9.0`, FFmpeg 9.0.2). Needs H.264, HEVC, VVC and MPEG-2 decoders (SRT via FFmpeg, codec reports, Video Inspector, thumbnails, audio levels, deinterlacing). FFmpeg 7.0 decodes VVC only in experimental mode and is no longer supported. On RHEL-family systems use the static build below; the "free" `ffmpeg-free` RPM has no H.264 decoder |
| TSDuck (optional)  | `tstabcomp` enables the decoded PSI/SI XML export                                                                                                                                                                                                                                                                                                               |
| SRT tools          | `srt-live-transmit` (package `srt`, tested 1.4.4) for SRT link statistics; without it SRT inputs use FFmpeg                                                                                                                                                                                                                                                    |
| RIST tools         | `ristreceiver` (package `rist-tools` with `librist`, tested 0.2.7 from EPEL 9), required for RIST inputs                                                                                                                                                                                                                                                        |
| Network            | The selected NIC needs an IPv4 address and multicast routing must reach the host                                                                                                                                                                                                                                                                                |
| Disk               | Sized for captures and uploads; metrics themselves are small                                                                                                                                                                                                                                                                                                    |
| Cores and memory   | Each enabled input has its own receiver process; heavy work runs in separate low-priority processes. Capacity depends on aggregate packet rate and parsing cost, not a one-input-per-core limit. Allow headroom for OS/network/analysis and each input's rolling buffer (bitrate × rolling seconds). Watch per-input receive lag and drops while adding inputs. |

## Installation

Choose the target:

| Target | Guide |
|---|---|
| Kubernetes (microservice form, legacy-free, release 1.5) | [`docs/install-guide-k8s.md`](install-guide-k8s.md) |
| Docker Compose (the monolith as one container on a dedicated host) | [`docs/install-guide-docker.md`](install-guide-docker.md) |
| Native systemd (the monolith, below) | this section |

The index of all documents is [`docs/README.md`](README.md).

### Native install

These steps install StreamInsight as a systemd service. Run them as root on the server. Adjust `DATA` once; every later step uses it.

### 1. Install prerequisites

```bash
dnf install -y python3.11 tar xz rsync        # use python3.12 if 3.11 is not offered
# Debian/Ubuntu: apt install -y python3 python3-venv rsync
```

FFmpeg 9.0.2 (static build with VVC, AV1, VMAF, SRT and RIST support):

```bash
cd /tmp
curl -LO https://github.com/BtbN/FFmpeg-Builds/releases/download/latest/ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz
mkdir ffmpeg-9.0 && tar -xJf ffmpeg-n9.0-latest-linux64-gpl-9.0.tar.xz -C ffmpeg-9.0 --strip-components=1
install -m 0755 ffmpeg-9.0/bin/ffmpeg ffmpeg-9.0/bin/ffprobe /usr/local/bin/
restorecon -v /usr/local/bin/ffmpeg /usr/local/bin/ffprobe 2>/dev/null   # SELinux label
sudo -u nobody ffmpeg -hide_banner -version | head -1                     # ffmpeg version n9.0.x
ffmpeg -hide_banner -decoders | grep -E ' (vvc|hevc|h264) '               # all three must be listed
```

SRT link statistics (RTT, loss, retransmissions, unrecovered packets) need `srt-live-transmit` from the `srt` package. Without it, SRT inputs still work through FFmpeg, but the SRT link window cannot show libsrt counters:

```bash
dnf install -y epel-release && dnf install -y srt        # Debian/Ubuntu: apt install -y srt-tools
srt-live-transmit -version
```

RIST inputs need `ristreceiver` from `rist-tools` (librist 0.2.7 in EPEL 9):

```bash
dnf install -y epel-release && dnf install -y rist-tools  # Debian/Ubuntu: apt install -y rist-tools
ristreceiver --help 2>&1 | grep -m1 version              # ... libRIST library: 0.2.7
```

### 2. Create the service user and directories

```bash
DATA=/tsanalyser/lib/streamscope             # where the database, captures and uploads live
useradd --system --home-dir "$DATA" --shell /usr/sbin/nologin streamscope
mkdir -p /opt/streamscope /etc/streamscope "$DATA"
chown -R streamscope:streamscope "$DATA" /etc/streamscope
```

The service creates `captures/`, `uploads/` and `cache/` below `DATA` on first use.

### 3. Install the application

Run this from the unpacked source directory:

```bash
rsync -a --delete --exclude .venv --exclude __pycache__ ./ /opt/streamscope/source/
python3.11 -m venv /opt/streamscope/venv
/opt/streamscope/venv/bin/pip install --upgrade pip
/opt/streamscope/venv/bin/pip install /opt/streamscope/source
chmod -R a+rX /opt/streamscope
```

### 4. Configure

```bash
cp /opt/streamscope/source/config.example.json /etc/streamscope/config.json
chown streamscope:streamscope /etc/streamscope/config.json
vi /etc/streamscope/config.json              # paths, port, inputs; see Configuration below
```

If you do not use `/tsanalyser/lib/streamscope`, change the three paths in the config **and** the `ReadWritePaths=` line in the unit (step 6).

### 5. Allow large UDP receive buffers

The kernel silently caps each input's receive buffer at `net.core.rmem_max` (about 208 KiB by default). A buffer that small drops packets whenever the host is briefly busy. Raise it:

```bash
cat > /etc/sysctl.d/90-streamscope.conf <<'EOF'
net.core.rmem_max = 134217728
EOF
sysctl --system | grep rmem_max
```

StreamInsight requests `rcvbuf_bytes` (default 128 MiB) per input and shows what it actually received in **Overview > Receive buffer**, with a count of datagrams the kernel dropped. Linux reports twice the requested value for `SO_RCVBUF`; nine inputs can therefore use up to about 2.25 GiB of receive-buffer memory. Reduce the setting if host memory is constrained.

For multicast, each input socket joins only its configured group. Linux's `IP_MULTICAST_ALL` socket option is disabled per socket; without this, Linux can deliver every group joined on the host to every `SO_REUSEADDR` socket sharing the UDP port, mixing channels and saturating the receiver.

### 6. Install and start the service

```bash
cp /opt/streamscope/source/streamscope.service /etc/systemd/system/
systemctl daemon-reload
systemctl enable --now streamscope
systemctl status streamscope --no-pager
```

The shipped unit runs as the unprivileged `streamscope` user, makes the file system read-only except `ReadWritePaths`, and grants `CAP_NET_RAW` and `CAP_NET_BIND_SERVICE` (needed to listen on port 80). With `http_port` 1024 or above you can remove the second capability.

### 7. SELinux and firewall (RHEL family)

```bash
semanage fcontext -a -t bin_t '/opt/streamscope/venv/bin(/.*)?'      # dnf install policycoreutils-python-utils
restorecon -Rv /opt/streamscope
semanage fcontext -a -e /var/lib "$(dirname "$DATA")"                # only if DATA is outside /var/lib
restorecon -Rv "$(dirname "$DATA")"
firewall-cmd --permanent --add-port=80/tcp && firewall-cmd --reload  # use your http_port
```

### 8. Verify

```bash
curl -s http://localhost/api/status | head -c 300; echo
journalctl -u streamscope -n 20 --no-pager
```

Open `http://SERVER/` (or `http://SERVER:8098/` with the default port) and add inputs with **+ Add input**.

### Troubleshooting

| Symptom                                             | Cause and fix                                                                                                       |
| --------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------- |
| `requires a different Python: 3.9`                  | The venv was built with the system Python. Recreate it with `python3.11 -m venv`                                    |
| `status=226/NAMESPACE`, `No such file or directory` | A `ReadWritePaths=` directory does not exist. Create it, or let systemd create it with `StateDirectory=`            |
| `Failed at step EXEC ... Permission denied`         | Directory permissions or SELinux label on `/opt/streamscope`: step 3 (`chmod`) and step 7 (`semanage`/`restorecon`) |
| `PermissionError` binding the HTTP port             | Ports below 1024 need `CAP_NET_BIND_SERVICE` in the unit, or use a higher port                                      |
| "ffprobe is not installed" in the UI                | Install FFmpeg (step 1); the service needs it in `PATH` (`/usr/local/bin` is included by systemd)                   |
| Packet-loss alarms mentioning MONITOR-SIDE          | The kernel dropped datagrams in this server's receive buffer: apply step 5 and check host load                      |

## Upgrading

An upgrade replaces the application code and keeps the configuration, database, captures and uploads. Database changes between versions are additive and applied automatically at start-up.

**Before you start**, check **Overview** for running recordings and armed triggers, and **TS Analyzer** for running analyses. A restart ends them: recordings are closed cleanly, analyses are marked failed and can be re-run, armed triggers must be armed again. Live monitoring has a gap of a few seconds during the restart.

```bash
# 1. Back up the configuration, the database (online-safe copy) and the current code
STAMP=$(date +%Y%m%d-%H%M%S); DATA=/tsanalyser/lib/streamscope
mkdir -p /root/streamscope-backup-$STAMP
cp /etc/streamscope/config.json /etc/systemd/system/streamscope.service /root/streamscope-backup-$STAMP/
/opt/streamscope/venv/bin/python - <<EOF
import sqlite3
src = sqlite3.connect("$DATA/streamscope.db"); dst = sqlite3.connect("/root/streamscope-backup-$STAMP/streamscope.db")
src.backup(dst); dst.close(); src.close()
EOF
cp -a /opt/streamscope/source /root/streamscope-backup-$STAMP/source

# 2. Copy the new source over the old (run from the new source directory, or rsync from your workstation)
rsync -a --delete --exclude .venv --exclude __pycache__ ./ /opt/streamscope/source/

# 3. Reinstall into the existing virtual environment
/opt/streamscope/venv/bin/pip install --upgrade --force-reinstall /opt/streamscope/source
chmod -R a+rX /opt/streamscope

# 4. Compare the unit file; keep local edits (paths, capabilities) in a drop-in rather than editing the shipped file
diff /opt/streamscope/source/streamscope.service /etc/systemd/system/streamscope.service
# 5. Ensure the UDP buffer ceiling matches the 128 MiB per-input default (see Installation step 5)
[ -f /etc/sysctl.d/90-streamscope.conf ] || { echo 'net.core.rmem_max = 134217728' > /etc/sysctl.d/90-streamscope.conf; sysctl --system >/dev/null; }

# 6. Restart and verify
restorecon -Rv /opt/streamscope >/dev/null
systemctl daemon-reload && systemctl restart streamscope
sleep 3; systemctl is-active streamscope; curl -s http://localhost/api/status | head -c 200; echo
journalctl -u streamscope -n 15 --no-pager
```

After the upgrade, hard-refresh the browser (Ctrl+Shift+R) so it loads the new web UI. Analyses stored by an older analyzer show a banner; press **Re-analyze** on any report you want to see with the new scan type, graphs and buffer checks.

**Upgrading to 0.12 or later** also requires FFmpeg 9.0.2 or newer (Installation step 1) before the restart. Keep the previous binaries so you can roll back: `cp -a /usr/local/bin/ffmpeg /usr/local/bin/ffmpeg.prev; cp -a /usr/local/bin/ffprobe /usr/local/bin/ffprobe.prev`. Frame indexes, thumbnails and playback proxies are keyed to the decoder build and rebuild automatically on first use; reload open Inspector sources.

**Upgrading to 0.14 or later** adds the **Picture quality** tab. Nothing else to install: it uses the libvmaf in the FFmpeg 9.0.2 build required since 0.12. The folders `pq/references` and `pq/outputs` are created next to the database at start-up.

**Upgrading to 0.13 or later** adds RIST inputs: install `rist-tools` (Installation step 1) if you will use them. Existing SRT inputs keep working unchanged (caller, no encryption unless the URL already carried a passphrase). After the restart StreamInsight rewrites `/etc/streamscope/config.json` without access for other users on the next settings change; to do it now: `chmod o-rwx /etc/streamscope/config.json`.

**Rolling back**

```bash
systemctl stop streamscope
rsync -a --delete /root/streamscope-backup-$STAMP/source/ /opt/streamscope/source/
/opt/streamscope/venv/bin/pip install --force-reinstall --no-deps /opt/streamscope/source
# only if the database misbehaves after the upgrade:
cp /root/streamscope-backup-$STAMP/streamscope.db "$DATA/streamscope.db" && chown streamscope:streamscope "$DATA/streamscope.db"
systemctl start streamscope
```

Upgrading Python (for example 3.11 to 3.12): `rm -rf /opt/streamscope/venv`, create it again with the new interpreter, and run steps 3 to 6 of Installation.

## Container

For a supported, installable Docker Compose deployment (image, `si-docker.sh`, migration from native, upgrade, backup) use [`docs/install-guide-docker.md`](install-guide-docker.md). The plain `docker build` below is for local trials only.

Multicast reception normally requires host networking:

```bash
docker build -t streamscope .
docker run --rm --network host \
  -v streamscope-data:/var/lib/streamscope \
  -v "$PWD/config.json:/etc/streamscope/config.json:ro" \
  streamscope
```

Set `net.core.rmem_max` on the Docker host (Installation step 5); containers share the host kernel setting.

## Inputs

Input URLs:

```text
udp://239.10.11.1:50000
rtp://235.10.11.1:50000
udp://192.0.2.10:5000
srt://198.51.100.20:9000?latency=200          # SRT caller
srt://:9000                                   # SRT listener (Connection mode: Listener)
rist://198.51.100.30:8000                     # RIST caller, main profile
rist://:8000                                  # RIST listener (Connection mode: Listener)
```

For multicast, select the interface by Linux name (`eth0`, `bond0`) or IPv4 address. The service joins the group with that interface address. RTP is detected from the packet header; `rtp://` also documents the expected transport in configuration.

In Kubernetes the port of an SRT or RIST listener is assigned by the system (20000-29999) whatever port you enter: after adding the input, read its address and give that port to the sender and the firewall.

Each input has an optional expected bitrate (entered in Mb/s) and tolerance. A zero expected bitrate disables bitrate alarms. Rolling capture duration is configurable from 10 to 600 seconds.

**Edit** on an input card changes any setting except the ID (alarms and history are stored under it); saving restarts monitoring of that input, which resets its live counters, rolling buffer and 1-hour graph but keeps stored history. **Disable** stops monitoring an input without deleting it; a disabled card shows **Enable**. Alarm limits per input: MDI delay factor, PCR jitter and the PCR accuracy alarm.

### Channels on the Overview

- **Type label**: after each channel name (and in the channel details) a small label says how it arrives: **SRT**, **RIST**, **RTP** or **UDP** ("multicast" when the address is a multicast group). Point at it for more. It never shows the address.
- **Active** (shown first) are the channels that are switched on, also those with no signal, because that is a fault. **Attention** are the active channels that need a look. **Inactive** are the channels you switched off; their history is kept. **Channels OK** counts active channels only. In the timeline's channel list the inactive ones are at the end.
- **Disable** moves a channel to Inactive; **Enable** moves it back.
- **Report**: the **Report** button on a channel box (Expert view) or in the channel details makes a report of that channel for the last 24 hours. In **Reports**, under **Report for**, choose **All channels** or tick the **Chosen channels**; with nothing ticked no report is made. The heading of a report names its channels (up to five) or says how many.

### Import and export input lists

Use **Overview > Export inputs** to download a real `.xls` or `.xlsx` workbook. The export contains every configured input, including disabled inputs, and every setting except SRT/RIST passphrases, which never leave the server. Use it as an editable import template; imported rows keep each input's saved passphrase. URLs may still contain other credentials (for example an SRT `streamid`); keep exported spreadsheets private.

Use **Import inputs**, select an Excel file, and press **Preview**. Review additions and updates, confirm, then apply. Rows match existing inputs by `id`; inputs not listed are kept. All rows are checked before any changes are saved. Duplicate IDs and invalid settings are rejected. A changed input restarts, while unchanged inputs do not. Stop an input's recording or disarm its trigger before updating it. Stored history and captures are kept. There is no fixed ten-input limit.

The sheet is named `Inputs` (or the first worksheet is used). Required columns are `id`, `name`, `url`; optional columns use the exact names in the export, including `interface`, `enabled`, `expected_bitrate_bps`, `capture_seconds`, `srt_latency_ms`, `link_mode` (`caller`/`listener`), `encryption_bits` (0, 128, 192, 256) and `rist_buffer_ms`. Bitrate is in **bit/s** and latency in **milliseconds**. Booleans accept TRUE/FALSE, yes/no or 1/0. Missing optional columns preserve existing settings, or use defaults for new inputs; a blank interface cell selects the system default. Files are limited to 2 MiB and 1000 rows per upload, not a total input limit. Formula cells in XLSX are rejected; use literal values.

### Server health

Planned service shutdown marks every receiver as stopping before waiting for threads or HTTP. The systemd unit uses `KillMode=mixed`: SIGTERM goes to the main service, which closes receivers gracefully; remaining processes are killed only if the 90-second stop timeout expires. Planned deployment/maintenance stops do not raise `RECEIVER_RESTART`; actual receiver crashes and stalls still do. Deployments still reset live counters and buffers.

Enabled inputs own their sockets, parsing, captures and ring buffers in separate processes. HTTP and SQLite work run in the parent, with bounded asynchronous telemetry; slow database writes cannot block packet reception. Receiver exits are alarmed as `RECEIVER_RESTART` and restarted with backoff. A missing heartbeat for 15 seconds triggers restart; an active bounded control request is allowed to finish first. Automatic recovery restores input configuration, but resets live counters/ring buffers and does not silently rearm triggers or resume interrupted recordings. Restarting cannot recover packets already lost.

Health includes each receiver's PID, CPU, memory, kernel receive lag, sample interval, socket drops, restart count and telemetry status. Kernel receive lag above 500 ms raises `RECEIVER_BACKLOG`; SRT and RIST receive lag is unavailable because libsrt and librist re-buffer the stream. Lag, intervals, telemetry-loss counts and UDP-drop counters are persisted with metrics using original sample times. Bounded telemetry overflow is explicitly reported; it is not treated as packet loss. CPU placement is left to the OS rather than pinning one input per core. Host-wide thumbnail decoding concurrency is bounded independently.

There is no absolute zero-loss guarantee: network loss, a failed host, exhausted memory, a stalled disk or insufficient aggregate CPU can still cause loss. Add capacity based on measured receive lag and drops, not just total CPU percent. Stop active captures and triggers before deployment.

The **Health** tab samples the host every five seconds on a background thread and shows CPU usage and load averages, available memory, swap, uptime, free/total disk space for capture/upload/database/cache paths, interface link state and cumulative error/drop counters, and StreamInsight process CPU/memory/threads. Samples are stored in the database (same retention as metrics) and drawn as two charts over 15 minutes to 7 days: **CPU** (host average and peak, % of all cores, and StreamInsight = service + receivers + decoders) and **Memory** (host used, StreamInsight resident memory and swap, % of RAM/swap). Each chart has a colour legend (click to hide a series), hover shows time and values, drag zooms and double-click resets.

**Critical events** lists, for the selected range: service starts/stops, unclean exits (`SERVICE_CRASH`: the previous run never logged a clean stop) and host reboots; kernel UDP receive-buffer drops (`/proc/net/snmp` RcvbufErrors, host-wide), network backlog drops (`/proc/net/softnet_stat`), NIC receive drops/errors and link down; out-of-memory kills (`/proc/vmstat`); CPU ≥ 90 % for 15 s, memory ≥ 90 %, swap ≥ 50 % and disk free ≤ 10 % with recovery events; and the receiver alarms `RECEIVER_RESTART`, `RECEIVER_DROPS`, `INPUT_FAILED` (critical) and `RECEIVER_BACKLOG`, `SRT_DROPPED`, `RIST_LOST`, `INPUT_RECONNECT` (warning). Counter events are aggregated to at most one per minute.

The page also shows live/enabled input counts, aggregate bitrate, UDP socket drops, reconnects, active captures/triggers and running analyses. Resource warnings flag CPU or memory above 90%, storage above 90% used or below 2 GiB free, current socket drops, and enabled inputs with no signal. Storage paths may share a filesystem, so their free-space values must not be summed. Interface counters are since boot; socket counters are since input restart.

### SRT inputs

**Connection mode** (Edit input): **Caller** connects to `srt://host:port` (the source is the listener). **Listener** opens the port on this server and waits for the source to call it: enter `srt://:9000` (all addresses) or `srt://<local IP>:9000`, and open UDP 9000 in the firewall (`firewall-cmd --permanent --add-port=9000/udp && firewall-cmd --reload`). A listener that has no caller yet keeps waiting without reconnect alarms (the card shows `NO_SIGNAL`); after a caller disconnects it is listening again within 1 s. SRT rendezvous mode is not supported. URL options such as `streamid=` are passed through; `mode=`, `passphrase=` and `pbkeylen=` typed in a URL are moved into the input settings when saved.

**Encryption**: choose AES-128, AES-192, AES-256 or "key length set by the sender" and enter the passphrase (10–79 characters, as on the source). StreamInsight passes it to `srt-live-transmit` (`passphrase`/`pbkeylen`) or FFmpeg (`-passphrase`/`-pbkeylen`). A wrong passphrase is reported by the source refusing the connection, shown as the reconnect reason.

When `srt-live-transmit` is installed it receives SRT and reports libsrt statistics; otherwise FFmpeg is used. Either way only the SRT transport is handled: the payload is passed through unchanged, so PIDs, continuity counters, PCR and tables are exactly what the source sends, and results match other analyzers. Many encoders and gateways send **RTP/TS over SRT** (a 12-byte RTP header before every 7 TS packets); StreamInsight detects this framing automatically, strips the RTP headers and uses the RTP sequence numbers for exact loss, reordering and duplicate counts. The card's network table shows which framing was detected. Plain TS over SRT is re-aligned to 188-byte packets; a real loss of sync is counted once per event.

**SRT latency** is set per input in milliseconds (**Edit > SRT latency**; 0 = SRT default 120 ms). StreamInsight writes it in the unit each receiver expects (milliseconds for `srt-live-transmit`, microseconds for FFmpeg), replacing any `latency=` in the URL. Both ends negotiate and use the higher value.

**SRT link statistics**: click the SRT line on the input card (or **SRT link statistics** in the input detail). The window refreshes every 2 s and shows a verdict with reasons, then:

- _Delivery_: unrecovered packets (dropped by the receiver because the retransmission arrived after the latency window; these are visible errors) and belated retransmissions, for 60 s, 15 min and the connection.
- _Network_: loss before retransmission (%), retransmitted share, RTT now and min/avg/max, libsrt's link-capacity estimate.
- _Latency and buffer_: configured, effective (negotiated) and recommended latency, and the receive buffer. The recommendation is the RTT multiplier for the worst one-minute loss (3× up to 1 %, 4× up to 3 %, 6× up to 7 %, 8× up to 10 %, else 10×; Haivision guidance) times the average RTT, never below 120 ms.
- 15-minute charts of RTT/buffer/latency and lost/retransmitted/unrecovered/belated packets per second, a counter table, and StreamInsight's own RTP loss after SRT for cross-checking.

Verdict: **PROBLEM** if disconnected, any unrecovered packet in the last 60 s, or more than one reconnect in 15 min; **CHECK** for unrecovered packets earlier in the 15 min, network loss above 1 %, belated packets, one reconnect, or latency below the recommendation; otherwise **HEALTHY**. Every second with unrecovered packets also raises `SRT_DROPPED` (critical). Link statistics are kept in memory for 15 minutes.

If the source stops, the receiver exits, or no data arrives for 10 s, StreamInsight raises `INPUT_RECONNECT` (critical, with the reason) and reconnects after 1, 2, 5, 10 and then every 30 s, indefinitely. The card shows `reconnecting (n)` and the reason. Continuity and PCR tracking restart after a reconnect, so the gap is reported once instead of as a burst of CC/PCR errors.

Many SRT sources accept only one caller. While StreamInsight is connected, a second receiver (for example another analyzer or a test `ffmpeg`) may be refused or receive nothing.

### RIST inputs

RIST is received with `ristreceiver` (librist, **main profile**), which delivers the stream unchanged to a private loopback UDP port inside the input's receiver process; PIDs, continuity counters, PCR and tables are exactly what the source sends. Install `rist-tools` first (Installation step 1).

- **Caller**: `rist://host:port`; the source must be a RIST listener on that port.
- **Listener**: `rist://:port` (or `rist://<local IP>:port`); the source sends to `rist://<this server>:port`. Main profile uses one UDP port; open it in the firewall. A `rist://@host:port` URL is accepted and saved as listener mode.
- **Encryption**: AES-128 or AES-256 with a pre-shared passphrase (1–128 characters), passed to `ristreceiver -s/-e`. Both ends must use the same key length and passphrase. If the source encrypts and this input does not, or the passphrase/key length differs, the input shows the reason ("the sender encrypts the stream…" or "cannot decrypt the stream…") instead of just "no data".
- **RIST buffer** (ms): time allowed for retransmissions; 0 = librist default 1000 ms. Use the same value as the source. Other librist URL options (for example `cname=`, `rtt-min=`, `weight=`) are passed through.

**RIST link statistics** (click the RIST line on the card, or **RIST link statistics** in the input detail) use librist's per-second flow statistics:

- _Delivery_: unrecovered packets (holes released to the output: visible errors), packets that arrived after their output time, and librist link quality (received ÷ (received + missing)).
- _Network_: loss before retransmission (gaps seen on arrival), recovered share, RTT now and min/avg/max, number of live paths.
- _Buffer headroom_: configured buffer, average time in buffer, how many recovery rounds fit (buffer ÷ max(peak RTT, librist rtt-min 50 ms)), and how many NACK rounds recoveries actually needed (1, 2, 3, 4, 5+).
- Charts of RTT/time in buffer and missing/recovered/unrecovered/late packets per second, a counter table (also duplicates, reordered, retransmission requests, buffer-full drops), and StreamInsight's own continuity-counter check.

Verdict: **PROBLEM** if disconnected, any unrecovered packet in the last 60 s, or more than one reconnect in 15 min; **CHECK** for unrecovered packets earlier in the 15 min, network loss above 1 %, late or buffer-full drops, one reconnect, or recoveries that needed nearly all the rounds the buffer allows; otherwise **HEALTHY**. Every second with unrecovered packets raises `RIST_LOST` (critical). Minute summaries are stored with the same retention as SRT history.

Reconnection works as for SRT: a caller that gets no response, a receiver exit, or no data for 10 s raises `INPUT_RECONNECT` with the reason and restarts the receiver (1, 2, 5, 10, then every 30 s); a listener restarts within 1 s and otherwise waits for the source.

**Passphrases** (SRT and RIST) are stored only in `/etc/streamscope/config.json`, which StreamInsight writes without access for other users (mode 0640 or stricter). They are never returned by the API, shown in the UI or exported. `srt-live-transmit` and `ristreceiver` accept them only on the command line, so while an input runs its passphrase is in the receiver's process arguments, readable by any local user (`ps`). Restrict shell access to the server, or mount `/proc` with `hidepid=2` to hide other users' processes.

### Errors from the SRT link, or already in the stream?

A continuity (CC) error or lost packets can be made by the SRT link, or they can already be in the stream that was sent over it. StreamInsight compares, second by second, the errors with the link's own counters. **Unrecovered** packets are the ones that matter: packets that were missing and repaired by sending them again cause no error. The timeline shows this in the **SRT link** / **RIST link** track (*Packets*, *RTT*, or *Buffer and latency*) and with a mark under it; point at a mark to read it, click to choose that time. A chosen CC error or packet loss alarm has a **Cause** part, and the SRT/RIST link window says in one line what its time range contains (**Show on timeline** opens the graph).

| Mark | Meaning | What to do |
|---|---|---|
| **L** link | Lost on the link: packets were not recovered in time. | Raise the latency (RIST: buffer), or check the network path. |
| **S** source | Already in the stream before the link: the link delivered every packet. For plain RTP: already there when it was sent. | Ask who sends the stream. |
| **M** mixed | Loss on the link, and more loss than it explains. | Check both. |
| **I** interrupted | The stream had just come back after an interruption. | Look at why it stopped. |
| **N** network | Plain RTP: lost between the RTP sender and this monitor. | Check the network. |
| **R** monitor | This monitor dropped packets; the stream may be fine. | Check System health. |
| **?** unknown | It cannot be told. The text gives the reason. | |

What it cannot tell:

- "Source" means *before the SRT sender's output*: encoder, multiplexer, the network into the SRT sender, or an earlier SRT link. It cannot show which.
- "Link" is a match in time (about 2 seconds), not proof for each packet. Damage already in the stream during the same 2 seconds can be hidden.
- The unrecovered count also includes packets the sender gave up on and packets that could not be decrypted. A receiver that is too slow is probably counted there too (an assumption; the SRT documentation does not say).
- The lost packet numbers from CC errors are a minimum, and link loss that hit only filler (null) packets gives no CC error.
- When SRT is received by FFmpeg there are no link counters, so the answer is always unknown.
- **Plain UDP** has no packet numbers, so it cannot show where packets were lost (only "this monitor"). Check other channels on the same network.
- With RTP, packets that arrive very much out of order look like loss.
- The newest seconds show "unknown" for a moment until the link's next report. Data recorded by older versions only has minute values: a minute without unrecovered packets means "source", otherwise unknown.

### Capturing a live input

Press **Capture…** on an input card and choose one of these modes:

- **Record for a fixed duration**: seconds, minutes or hours, for example 15 minutes. The recording stops by itself when the time is up.
- **Record until I press Stop**: the card shows **■ Stop recording**.
- **Save rolling buffer only**: an instant snapshot of the last 10–600 s.

Recordings are written straight to disk while packets arrive, so memory use stays flat. While a recording runs, the card shows a REC indicator with elapsed time, size and progress.

Options:

- **Prepend rolling buffer**: the file also contains the seconds received before you pressed Start.
- **Analyze when finished**: the file is analyzed automatically when the recording stops.

Files are named `<input>-<date>-<time>-rec-<900s|manual>.ts` and saved in `capture_dir`. They contain only the TS payload: RTP headers and RTCP datagrams are removed.

A recording also stops when:

- the input stops;
- free disk space drops below 2 GiB;
- the file reaches `max_capture_bytes` (default 50 GiB);
- it has run for 24 h.

Only one recording can run per input at a time.

### Rolling buffer with a stop trigger

Choose **Rolling buffer with a stop trigger** in the capture dialog to save a capture around an event instead of recording continuously. The input already keeps a rolling buffer in memory (its **Rolling capture** setting, 10 to 600 s). When the trigger fires, StreamInsight writes the buffered seconds before the event and keeps recording for the time after it, then optionally analyzes the file.

Trigger conditions (any selected one fires):

- **An SCTE-35 message arrives**, optionally only for chosen commands (`splice_insert`, `time_signal`, ...). Checked once per second.
- **Packet loss is detected.**
- **An alarm is raised**, up to a chosen urgency (critical, warning or all), optionally only for listed alarm codes such as `PCR_ACCURACY` or `PTS_ERROR`.

Settings: **keep before the trigger** (up to the input's rolling buffer; default 30 s), **keep after the trigger** (seconds or minutes), **analyze when finished**, and **arm again after each capture** with a cooldown between captures. Without re-arming, the trigger fires once.

The input card shows `ARMED` with the conditions, and a **Disarm** button; while saving it shows the trigger reason. Files are named `<input>-<date>-<time>-trigger-<reason>.ts`. If a recording is already running, a trigger is skipped. An armed trigger is kept in memory and is lost when the service restarts. The rolling buffer is held in memory (about bitrate x rolling seconds per input), so size it for the number of inputs.

To reclaim disk space, select a capture in **TS Analyzer**, press **Delete capture**, and confirm the filename and size. Deletion is permanent; saved analysis reports are retained, but frame inspection requires the original file. Only transport-stream files directly inside `capture_dir` can be deleted. Active recordings, running analyses, symlinks, uploads in subdirectories, and external source media are protected.

For database cleanup, use **TS Analyzer > Clean database**. Choose one analysis record or the entire database history, then type `DELETE` to confirm. Full cleanup removes analyses, alarms, SCTE-35 events, TS metrics, and PID metrics, but preserves the database schema, media files, and input configuration. Running analyses must finish before their records can be removed; full cleanup is blocked while any analysis is running. SQLite is compacted to reclaim space, which can take time and temporarily block database writes. Monitoring continues afterward and adds new records; live counters and in-memory graph history are not reset. Perform large cleanups during a maintenance window.

API: `DELETE /api/database` with `{"scope":"all","confirmation":"DELETE"}` or `{"scope":"analysis","analysis_id":123,"confirmation":"DELETE"}`. Keep this destructive endpoint on a trusted management network or behind an authenticated reverse proxy, like the rest of the application.

API:

- Delete a capture: `DELETE /api/capture {"path":"/path/to/captures/recording.ts"}`.

- Timed recording: `POST /api/capture {"stream_id","mode":"record","duration_s":900,"include_buffer":false,"analyze":true}`
- Manual recording: same request with `"duration_s":null`.
- Stop a recording: `POST /api/capture/stop {"stream_id"}`
- Buffer snapshot: `POST /api/capture {"stream_id","mode":"buffer"}`
- Arm a trigger: `POST /api/capture/trigger {"stream_id","scte35":true,"scte35_commands":["splice_insert"],"packet_loss":true,"alarm":true,"alarm_priority":2,"alarm_codes":["PCR_ACCURACY"],"pre_s":30,"post_s":60,"analyze":true,"rearm":false,"cooldown_s":60}`
- Disarm: `DELETE /api/capture/trigger {"stream_id"}`
- Audio levels: `POST /api/audio {"path","force":false}` starts the measurement; `GET /api/audio?path=...` returns `status` (`missing`, `running`, `complete`, `failed`) and the cached `result`.
- SCTE-35 history: `GET /api/scte35?stream_id=&pid=&command=&event_id=&segmentation=&immediate=1|0&out_of_network=1|0&crc_bad=1&q=&since=&until=&limit=` and `GET /api/scte35/facets`.
- Recording progress: the `recording`, `last_recording`, `trigger` and `last_trigger` fields of each stream in `/api/status`.

## Channel status

Each channel card shows one status with a sentence saying what is wrong and since when:

| Status | Meaning |
|---|---|
| OK | Picture and sound are arriving. Black, frozen or silent content is not checked yet. |
| Degraded | It works with faults: some packet loss or errors, or one of several sound tracks or programmes is missing. |
| Down | For 10 seconds or more: nothing arrives, loss is 30 % or more, or tables, picture or all sound are missing. |
| Not monitored | The channel is switched off, or there is no current data from the monitor. |

The card also says what viewers notice, the first thing to check and whom to tell. These texts are drafts until an engineer has
approved them. Technical numbers are under "Technical details". The number beside **Alarms** is the channels Down or Degraded now.
The Alarms page lists every alarm of the chosen time range; those viewers may notice come first, technical ones below.

**Reports** use the same Down rule (availability method 2). Availability figures can be lower than before. Choose method 1 in a report
to get the figures as version 2.1.0 calculated them.

## Alarm priorities

**P1, P2 and P3** are the three tables of ETSI TR 101 290 V1.4.1 and nothing else. Every other alarm (no signal, packets lost, black picture, silent sound, bitrate, server) is **Other**.

| Group | TR 101 290 indicators that are monitored |
| ----- | ---------------------------------------- |
| P1    | 1.1 TS sync loss, 1.2 sync byte, 1.3 PAT, 1.4 continuity count, 1.5 PMT, 1.6 PID |
| P2    | 2.1 transport error, 2.2 CRC, 2.3a PCR repetition (above 100 ms), 2.3b PCR discontinuity, 2.4 PCR accuracy (constant-bitrate UDP/RTP), 2.5 PTS, 2.6 CAT |
| P3    | 3.1a/b NIT, 3.2 SI repetition, 3.3 buffer (late data only), 3.4 unreferenced PID, 3.5a/b SDT, 3.6a to c EIT, 3.7 RST, 3.8 TDT, 3.10 data delay (estimate) |

3.9 (empty buffer) is not monitored: it needs a decoder buffer simulation. NIT, EIT, RST and TDT are DVB tables; a missing one is an error only on a channel with the DVB profile that carries at least one of NIT, EIT or TDT.

Apart from the group, every alarm has an **urgency**: critical, warning or information. Messages and automatic recording are set by urgency. The checks that are new in 2.10 (CAT, NIT, SI repetition, buffer, SDT other, EIT, RST, TDT, data delay) send a message or start a recording only when a rule names them. PCR intervals between 40 and 100 ms, on a channel set to 40 ms, are reported as Other. The Transport Analyzer's channel setting and the file analysis use the same numbers.

Repeated alarms of the same type, input and PID are suppressed for 10 seconds.

Errors that belong to a PID (CC, transport error, PCR repetition and discontinuity, PTS, CRC, PCR jitter and accuracy) are raised once per affected PID, with the PID and its content in the message, for example `Continuity counter discontinuity on PID 256 (0x0100) H.264/AVC video (3 new)`. A burst across more than five PIDs is summarised in one extra alarm.

### The Alarms page

The filter bar is always at the top. Below it are the graph and one list of alarms, each scrolling on its own (one column on screens narrower than 1000 px).

- **Filters**: channels, time range, **search**, **priority** (P1, P2, P3, Other), **alarm type** and **PID**. They work on the graph lanes, the list, the records and the CSV together. Counts are for the chosen time range under the other filters.
- **Search**: every word must match the start of a word: an indicator number (`1.4`), a standard or plain name, a code, `cc`, `p1`, `other`, a PID (decimal or hex), a channel, or (from three characters) the text of any stored message.
- The line under the filters says how many alarms are shown of how many, with a chip for each filter; click a chip to remove it. **Clear filters** removes all of them and keeps the channels and the time range.
- **Hide this type** (in an opened line of the list, or **×** beside a lane name) leaves that kind of alarm out, in this browser only; its chip brings it back. Nothing is deleted. It replaces "Accept" of earlier versions: alarms accepted before are shown again.
- Click a **lane name** in the graph to show only that type; click it again to show all.
- **The list** shows every alarm of the range, grouped by channel and type, under **Priority 1**, **Priority 2**, **Priority 3** and **Other alarms**; a line that viewers may notice says so. Open a group to see each alarm, then an alarm to see its messages; **Show on graph** marks it.
- **A moment**: click in the graph to list only the alarms of that time; **‹ earlier** and **later ›** step between alarms. The list changes only when you click. While you are reading it, new alarms wait behind a **new - show** button.
- **Records** shows the stored records instead of alarms, 500 at a time (**Show more**); **CSV (N records)** downloads all of them, with the group, the TR 101 290 number and the urgency. **Statistics for this range**, below, counts alarms per channel, type and PID. The tab badge counts critical alarms in the last hour. Alarms are not acknowledged; they are kept for the retention period.
- Priority, types, PID, hidden types and channels are remembered in the browser; search text and the chosen moment are not.

### Comparing inputs

When two or more inputs are picked (or none, meaning all):

- The Timeline has one row per input; open a row to see its alarm types, click the name to show that input's bitrate and network tracks. The list has one line per input and type.
- An **Input comparison** table: P1/P2/P3/Other and total counts, alarms per hour, most frequent type, shared-time buckets, first and last alarm per input.

Input colour swatches are also shown in the statistics. The selection is remembered in the browser.

## Notifications (Microsoft Teams, Slack, Telegram)

The **Notifications** tab sends selected events to chat apps. Step-by-step setup for each app is in the [notifications setup guide](../src/streamscope/static/notifications-guide.html), also served by the UI at `/notifications-guide.html`.

- **Destinations**: Microsoft Teams (Workflows webhook; Office 365 connector webhooks were retired in 2026), Slack (incoming webhook) and Telegram (bot token + chat ID, optional forum topic). Each has **Send test**, an on/off switch and its last delivery result.
- **Rules**: destinations; all or selected inputs; **Input down / restored** (no packets for the configured time, default 15 s, or receiver failed); **live alarms** by urgency (critical, warning, information) and/or individual type; **server and service health** (crash, reboot, out-of-memory, kernel/NIC drops, disk, CPU, memory, swap, optionally service start/stop) with a minimum severity; recovery messages.
- **Storm control**: per-rule repeat suppression (same alarm type on the same input at most once per 1 min … 24 h, with an optional end-of-period summary such as “repeated 57× in 15 min”); burst grouping (events within a few seconds become one message); a per-destination messages-per-minute cap that merges excess events instead of dropping them.
- **Messages** are compact: coloured severity, source and event in the title, one detail line, and a footer with code, PID, time, server name and an **Open in StreamInsight** link (`#alarms/<input>`, `#health`).
- **Heartbeat URL** (for example Healthchecks.io or Uptime Kuma push) detects a dead service or server from outside; on restart StreamInsight also reports a crash or reboot.
- A master switch turns everything off without losing configuration. Delivery runs in background threads with retries and never delays alarm recording. **Recent deliveries** lists the last 200 results.

Settings and secrets live in `notifications.json` next to the database (mode 0600; override with `notifications_file` in `config.json`), not in `config.json`. Webhook URLs and bot tokens are write-only in the UI, and only Teams, Slack and Telegram endpoints are accepted.

## Offline analysis

Use **TS Analyzer** in the UI to:

1. Pick any capture in the configured media directories and press **Analyze**.
2. Upload a `.ts`, `.mpg`, `.mpeg`, `.m2ts`, `.mts` or `.trp` file.
3. Capture the rolling buffer of a live input and analyze it immediately.

**Recording details.** Uploads and live captures (fixed duration, manual, rolling-buffer snapshot and trigger captures) take an optional name, ID/ticket (up to 64 characters) and description (up to 2000 characters). They are shown in the analyses list, in the report header (with the origin, for example "Live recording of input NHL (nhl)"), in the capture pickers and in the Video Inspector, and can be added or edited later with **Edit name / description**. Details are stored in the database by file path and removed when the capture is deleted.

The report has sections for Summary (findings + TR 101 290 + table versions), PSI / SI tables, PIDs, PCR & timing, Graphs, Video & codecs, Audio levels, SCTE-35 and Raw JSON. Every SCTE-35 row opens a full field-by-field decode, and **Show frame** jumps the Video Inspector to the splice point (or to the arrival point for `splice_immediate`).

- **Graphs** plots PCR accuracy, PCR interval, and for every video and audio PID the decoder buffer fullness (just before and after each access unit is removed) and the buffer delay. Hover for values, drag to zoom, double-click to reset. Buffer fullness is a byte-accurate model of the elementary stream buffer: bytes received by the PCR time of each decode minus the access units already removed. It does not model the transport and multiplex buffer leak rates. An access unit that is incomplete at its DTS is reported as `EB_UNDERFLOW` under PCR & timing, with its stream time, packet and byte offset. PCR accuracy is only meaningful for constant-bitrate streams with null stuffing; for other streams it is marked n/a.
- **Video & codecs** starts with a Scan type table (progressive, interlaced or mixed, field order, frame rate and how it was determined).
- **Codec coverage.** Bitstream structure is parsed without decoding for H.264, HEVC, **VVC (H.266)**, MPEG-2, **AV1**, **JPEG XS**, and audio **AC-3 / E-AC-3**, **AC-4** and **MPEG-H 3D audio**; PMT descriptors are decoded for all of them. Thumbnails, the Video Inspector, playback, HDR and FFprobe reports need an FFmpeg decoder (H.264, HEVC, VVC, MPEG-2).

  | Codec | Signalling recognised | Bitstream analysis | Decoded (thumbnails, Inspector, audio levels) |
  | --- | --- | --- | --- |
  | VVC / H.266 | stream type 0x33, VVC video descriptor (0x39: profile, tier, level, temporal layers, HDR/WCG) | access units, IDR/CRA/GDR, intra/inter pictures, non-reference pictures, temporal IDs, IRAP intervals, slices, SPS profile/level/size/bit depth, frame-only constraint | yes (FFmpeg 9.0) |
  | AV1 | stream type 0x06 + registration `AV01` + AV1 video descriptor (0x80), per AOM "Carriage of AV1 in MPEG-2 TS" | OBUs (start-code or size-field framing), temporal units, KEY/INTER/INTRA_ONLY/SWITCH frames, shown/hidden/show-existing, key-frame intervals, sequence header (profile, level, tier, size, bit depth, colour, PQ/HLG) | no: FFmpeg has no AV1-in-TS demuxer |
  | JPEG XS | stream type 0x32, JPEG XS video descriptor | access units, frame-size statistics, codestream picture header (profile, level, size, components, bit depth, slice height, decomposition levels, colour transform), `jxes` headers | no decoder in standard FFmpeg builds |
  | E-AC-3 / AC-3 | ATSC stream types 0x81/0x87 and descriptors 0x81/0xCC; DVB descriptors 0x6A/0x7A | sync frames per independent/dependent substream, channel mode + LFE, sample rate, data rate, blocks per frame; a dependent substream flags 7.1 / extra components | yes |
  | AC-4 | DVB AC-4 extension descriptor (0x7F/0x15) or registration `AC-4` | sync frames, frame sizes, TOC bitstream version, sample rate, frame rate, I-frames, presentations, sequence-counter gaps | no: there is no open-source AC-4 decoder |
  | MPEG-H 3D audio | stream type 0x2D/0x2E, MPEG-H 3D audio descriptor (0x3F/0x08) | MHAS packet types, frames, frame sizes, profile/level, sample rate, reference loudspeaker layout (CICP) | no decoder in standard FFmpeg builds |

  Bitstream results appear in **Video & codecs** (video) and at the top of **Audio levels** (audio). Re-analyze captures made before version 0.12 to see them. Live inputs carrying AV1 or JPEG XS show why no thumbnail is available.
- **HDR & colour** (in Video & codecs) gives one card per video PID with the dynamic-range format — Dolby Vision (profile, level, base-layer compatibility such as 8.1 HDR10 or 8.4 HLG, BL/EL/RPU layers), HDR10+, HDR10, PQ10, HLG, HDR Vivid, SDR wide colour gamut (BT.2020) or SDR BT.709/BT.601 — merged with transfer function, colour primaries, matrix, range, bit depth, chroma sampling and location. It shows mastering display metadata (gamut such as P3-D65/BT.2020, primaries, white point, min/max luminance), MaxCLL/MaxFALL, dynamic metadata presence, ambient viewing environment and frame side data, plus consistency checks (8-bit HDR, HDR transfer with BT.709 primaries or matrix, full range, MaxCLL above mastering peak, MaxFALL above MaxCLL, PQ without static metadata, missing VUI). Stream signalling comes from FFprobe; SEI side data is sampled from decoded key frames in the first 10 s and cached per file. The FFprobe Colour column also shows the detected format.
- **Audio levels** measures every channel of every audio PID on demand (peak, RMS, true peak, silent time, clipped windows, integrated loudness, loudness range, momentary and short-term loudness) and plots them with the EBU R128 -23 LUFS and ATSC A/85 -24 LUFS reference lines. The result is cached per file. Silence is below -60 dBFS and clipping is at or above -0.1 dBFS in 100 ms windows.

Only files inside `capture_dir`, `upload_dir` and `media_dirs` can be analyzed or decoded; add your capture folders to `media_dirs`.

Analysis, frame indexing and audio measurement run in a separate child process at low CPU priority, so even a very large file cannot slow down live inputs.

## SCTE-35 page

The SCTE-35 page lists decoded events from live inputs and analyzed files. The filters apply to the whole stored history (30 days by default), not just the rows on screen: time range, source, PID, command, event ID, segmentation type, out of network (break start or return), splice immediate, bad CRC, and a text search across every decoded field (UPIDs, ad IDs). Dropdowns show how many events each value has. **Apply** or Enter runs the filter, **Reset** clears it, and **CSV** exports the rows shown. The table refreshes automatically with the filters you applied.

## Video Inspector

The Inspector indexes full decoded display frames, not PES packets or individual PAFF fields. Frame numbers in older field-based indexes may change when rebuilt. P/B images are fully reconstructed through FFmpeg using their reference history, not replaced with I-pictures. Each request decodes a byte slice starting two keyframes before the frame (so open-GOP and PAFF references are present) and selects the picture by PTS; it also renders the next 24 frames (12 for PNG), or the previous ones when stepping backwards, into an on-disk cache (`cache/frames`, 2 GB, least recently used first), so stepping is instant. If the slice cannot produce the frame, the whole file is decoded from the start. The preview defaults to JPEG (about 300 KB per 1080 frame); PNG previews are about 10× larger and slow over remote links, and **Save** always exports a lossless PNG. Captures that start mid-GOP open on the first keyframe, and earlier frames are labelled as missing references. Decoders run at nice 10 / idle-class I/O with threads and concurrent jobs sized from the CPU count, so live receivers keep priority. Genuine decoder reference/concealment warnings are shown separately from extraction errors. PNG exports and the browser preview use 8-bit RGB; source chroma sampling and source bit depth are shown explicitly (including 4:2:0, 4:2:2 and 10-bit).

The GOP strip distinguishes confirmed IDR/BLA closed entries and MPEG-2 closed/open flags from ordinary I-pictures, which alone do not prove closed-GOP independence. CRA entries allow leading pictures. Reference-B pictures or HEVC temporal-layer IDs are shown as hierarchy evidence; absent evidence is labeled not established rather than guessed. The format metadata reflects the decoded stream format, not a per-frame SPS-change audit.

**TS / original** in the toolbar (selected capture) and in each report header downloads the capture without transcoding, with HTTP byte-range support. **PCAP** downloads a same-basename `.pcap`/`.pcapng` sidecar when an original network capture exists; otherwise the report shows "PCAP not recorded". StreamInsight does not reconstruct original packet headers, arrival timing or discarded packets from TS. No synthetic PCAP is presented as wire evidence.

The Inspector shows the recording name of A and B in the source bar, the frame info and the on-image badges, and a recording panel below the frames with name, ID, description, origin, file, size, codec, frame count and duration.

Select a file and video PID for **A** and optionally **B**.

| Control             | Function                                                                                                                                                                                                                                                                                                                                                                                                                                                                                       |
| ------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| A / B               | Show one source                                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| Side by side        | A and B next to each other                                                                                                                                                                                                                                                                                                                                                                                                                                                                     |
| Split               | B drawn over A to the right of a vertical divider; drag on the picture or use the slider to move the split                                                                                                                                                                                                                                                                                                                                                                                     |
| Overlay             | B over A with adjustable opacity                                                                                                                                                                                                                                                                                                                                                                                                                                                               |
| Difference          | Absolute pixel difference with 1–16× gain                                                                                                                                                                                                                                                                                                                                                                                                                                                      |
| Butterfly           | Left half of A next to the horizontally mirrored same region of B, meeting at the centre line; drag to choose the region                                                                                                                                                                                                                                                                                                                                                                       |
| Zoom                | Fit, 50–800 % (pixel-exact above 200 %)                                                                                                                                                                                                                                                                                                                                                                                                                                                        |
| Deinterlace         | Off, Auto (only frames the decoder flags as interlaced, bwdif), or all frames with bwdif, yadif or w3fdif. **Field order** (Auto, Top first, Bottom first) overrides wrong stream flags. The setting applies to decoded frames, saved PNGs, PSNR/SSIM and the playback proxy. The deinterlacer sees the neighbouring fields before the frame is selected, so results match what a playback chain would show. The frame info line reports the source's interlace flag and the deinterlacer used |
| PNG / JPEG          | Lossless or fast frame transfer                                                                                                                                                                                                                                                                                                                                                                                                                                                                |
| PSNR / SSIM         | Objective metrics of the current A/B frame pair (B scaled to A)                                                                                                                                                                                                                                                                                                                                                                                                                                |
| Save A / Save B     | Download the exact decoded frame as lossless full-resolution PNG (file name includes PID, frame number, picture type and PTS)                                                                                                                                                                                                                                                                                                                                                                  |
| Save view           | Download the current comparison (split, butterfly, difference, …) as PNG                                                                                                                                                                                                                                                                                                                                                                                                                       |
| Labels              | Show A and B picture type (I/P/B, key), frame number and time on the picture                                                                                                                                                                                                                                                                                                                                                                                                                   |
| A offset / B offset | Frame offsets added to the timeline position for each source, to align them                                                                                                                                                                                                                                                                                                                                                                                                                    |
| GOP frame map       | Per source, the GOP containing the current frame (I/IDR to next I/IDR, presentation order): coloured cells for IDR, I, P, B with frame-size bars, pattern string (e.g. `[IDR]BBPBBPBBP`), GOP number and counts. Click a cell to show that frame; ◀ GOP / GOP ▶ switch GOPs; the map follows playback and stepping. Picture types are parsed from the bitstream (H.264 IDR/I/P/B, MPEG-2 I/P/B with closed-GOP I, HEVC IDR/CRA/BLA)                                                            |
| Fullscreen          | Full-screen inspection (`F`)                                                                                                                                                                                                                                                                                                                                                                                                                                                                   |

Keyboard: `←`/`→` frame, `Shift+←/→` keyframe, `Home`/`End`, `Space` play/pause, `1`–`7` modes, `F` fullscreen.

Frame stepping is frame-exact: frames are indexed per PID in presentation order, split at PTS discontinuities (splices), and decoded by byte position and raw PTS, so the picture shown is exactly the requested one even across splice points. Frames whose reference pictures were cut away by a splice are reported as not decodable instead of showing concealment artefacts. Each frame shows its number, picture type, PTS, size, field order, checksum and segment.

**Play** builds a browser MP4 proxy in the background (H.264 progressive sources are stream-copied; others are encoded with libx264 CRF 16) and then plays A and B synchronously with drift correction. Until the proxy is ready, playback steps through decoded frames.

## Picture quality (VMAF, PSNR, SSIM)

The **Picture quality** tab scores encoded outputs, or live captures of an encoder's output, against their source. One reference can be compared with any number of outputs (different resolutions, frame rates, codecs and scan types); each output is a separate comparison and completed ones are overlaid in one graph with a summary table.

### Where to copy files

Copy the files to the server; they are not uploaded through the browser:

| Folder (default)                               | Put here                                                                                                     |
| ---------------------------------------------- | ------------------------------------------------------------------------------------------------------------ |
| `/tsanalyser/lib/streamscope/pq/references/`  | Sources / mezzanine files (the reference)                                                                    |
| `/tsanalyser/lib/streamscope/pq/outputs/`     | Encoded outputs                                                                                              |
| Captures and uploads folders                   | Already listed: a recording of a live input can be used directly as an output                                |

The folders are `pq/references` and `pq/outputs` next to the database (`pq_dir` in the configuration changes the location); the tab shows the exact paths. Sub-folders are allowed. Example from a workstation:

```bash
scp master.mov root@192.0.2.159:/tsanalyser/lib/streamscope/pq/references/
scp encode-720p.ts encode-270p.mp4 root@192.0.2.159:/tsanalyser/lib/streamscope/pq/outputs/
# files must be readable by the service user; copying (not moving) keeps the right SELinux label
ssh root@192.0.2.159 'chmod a+r /tsanalyser/lib/streamscope/pq/*/*; restorecon -R /tsanalyser/lib/streamscope/pq'
```

Then press **Refresh file list**. Any video FFmpeg can read is accepted: MOV/MXF (ProRes, DNxHD/HR, v210, v410, r210 and other uncompressed or intra formats), MP4/M4V, MKV, AVI, WebM, MPEG-TS/M2TS, MPEG-PS, Y4M and raw H.264/HEVC/VVC/AV1 elementary streams. Raw `.yuv` without a header is not supported (no picture size); wrap it as Y4M. Up to 60 minutes of each file are used; *Compare at most* limits the output length.

### Running a comparison

Choose the reference file and its video stream, tick one or more outputs (choose the stream for multi-program TS), choose the viewing model and press **Start comparison**. Comparisons run one at a time in a separate low-priority process (CPU nice 15, its FFmpeg decoders and scorer nice 19, lowest best-effort I/O priority) and survive closing the browser. The table shows progress, then mean VMAF, harmonic mean, 5th percentile, minimum, PSNR-Y, SSIM and MS-SSIM. **View** overlays all completed comparisons of the same reference; hover the graph for the per-picture values and the matched output/reference picture numbers. **CSV** downloads the per-picture scores. **×** cancels or deletes.

### Method

The workflow follows Netflix's published VMAF practice and adds what broadcast material needs:

1. **Scan type.** Each side's scan and field order come from the decoded pictures' own flags, cross-checked with FFmpeg's `idet` picture analysis (container field-order tags are often wrong, e.g. in MOV). Intra/uncompressed files flagged progressive but showing combing are treated as interlaced. The **Scan** setting overrides this for either side.
2. **Deinterlacing.** Interlaced pictures are deinterlaced with `bwdif` at field rate (1080i29.97 becomes 59.94 pictures/s).
3. **Frame rate.** Scores are computed at the lower picture rate of the two sides; the other must be an integer multiple (1080i29.97 against 720p59.94, 1080p29.97 or 480×270 at 29.97 all work). Which field/picture phase the encoder kept is found from the content. Conversions that are not integer multiples (25 ↔ 29.97, 23.976 ↔ 29.97 telecine) are refused: frame-by-frame metrics are not defined across them.
4. **Resolution.** Both sides are scaled with bicubic to the display of the viewing model (1920×1080 for HD TV and phone, 3840×2160 for 4K TV), keeping the reference's aspect ratio, in limited range, at 10 bits if either side is above 8 bits. This is how VMAF is defined: it scores the picture on the display, so a 480×270 output is judged as shown full-screen on an HD TV. Outputs with a different display aspect ratio (letterbox, pillarbox, crop) are refused.
5. **Colour.** If both sides carry different colour matrix tags (BT.601 / BT.709 / BT.2020), the output is converted to the reference's matrix. Untagged files are compared as coded (scalers keep values and drop tags). HDR (PQ/HLG) is compared only with HDR, with a warning that the VMAF models are trained on SDR.
6. **Alignment.** Small thumbnails of every picture are matched by content: a global search finds the offset of the output in the reference (the output may start anywhere, before or after), then tracking re-checks the offset every 0.5 s on moving content. Pictures missing from the output (packet loss, an encoder or capture outage of any length) or repeated in it are detected and the pairing re-synchronises at the exact picture; each event is listed with its time. Frozen pictures are compared with the advancing reference, so the scores show what a viewer saw. If the match is not reliable (static, black or repetitive content, or a different programme), the comparison stops with the reason; enter the offset manually in that case.
7. **Scoring.** Each aligned pair goes through libvmaf in one pass: VMAF (`vmaf_v0.6.1`, `vmaf_4k_v0.6.1`, or the phone model), PSNR Y/Cb/Cr and SSIM. Tick **Also VMAF NEG and MS-SSIM** to add VMAF NEG (no enhancement gain, which discounts sharpening) and MS-SSIM; they take about 5× longer. Pooled values: mean, harmonic mean (penalises bad stretches), minimum, 1st and 5th percentiles, median and standard deviation.

Each result lists the exact FFmpeg filter chains, the scorer settings, the alignment evidence (match score and separation from the next candidate) and all warnings, so a result can be reproduced with plain FFmpeg.

Viewing model guide: **HD TV** (`vmaf_v0.6.1`) for 1080p TV viewing at three picture heights, the usual broadcast choice; **4K TV** (`vmaf_4k_v0.6.1`) for UHD outputs viewed at 1.5 picture heights; **Phone** for mobile viewing. Typical interpretation for HD TV: 93+ is visually transparent for most viewers, 80–90 good, 70–80 fair, below 60 clearly impaired; always compare outputs with the same model.

Validated on this server with real broadcast content (a 60 s ProRes 422 HQ 1080i29.97 master made from the ION capture), each output found and aligned automatically:

| Output                                             | Alignment found                                  | VMAF mean (harm. / 5% / min) | PSNR-Y  | SSIM   |
| -------------------------------------------------- | ------------------------------------------------ | ---------------------------- | ------- | ------ |
| 1080i29.97 H.264 8 Mb/s                            | offset 0, interlaced on both sides               | 96.1 (96.0 / 93.2 / 81.5)    | 48.4 dB | 0.9993 |
| 720p59.94 H.264 6 Mb/s, started 2 s late           | offset 2.002 s                                   | 91.8 (91.8 / 89.1 / 81.7)    | 41.6 dB | 0.9990 |
| 720p59.94 H.264 6 Mb/s with a 3 s capture outage   | "180 pictures missing at 00:00:25.008", re-synced | 92.2 (92.1 / 90.2 / 87.4)    | 41.8 dB | 0.9991 |
| 480×270p29.97 H.264 400 kb/s                       | every 2nd reference picture, phase 0             | 50.7 (49.5 / 41.0 / 24.8)    | 31.4 dB | 0.9813 |

Comparing the source with itself gives VMAF 99.4 and PSNR at the 10-bit ceiling (tests).

### Resources

Measured on this server (20 × Xeon E5-2698 v4 2.2 GHz, 31 GB) with 6 scorer threads (the default `pq_threads` for 20 cores), 1080p comparison, while all live inputs were running:

| Metric set                                                  | Speed (1080p pairs/s) | Time for 1 min of 59.94 p output | CPU               |
| ----------------------------------------------------------- | --------------------- | --------------------------------- | ----------------- |
| Standard: VMAF, PSNR Y/Cb/Cr, SSIM (default)                | 17–19                 | about 3–3.5 min                   | about 6.5 cores   |
| Extended: also VMAF NEG and MS-SSIM (tick the option)       | about 5                | about 12 min                      | about 6.5 cores   |

Time grows with the comparison resolution (the 4K model is about 4× slower) and with the output picture rate (29.97 p outputs need half the pairs). Memory: about 1.4 GB per running comparison with the standard metrics and 2.2 GB with the extended set (thumbnails of up to one hour of pictures, a one-second picture buffer and libvmaf). Temporary data stays in the cache folder on the data disk, never on the root file system. Only one comparison runs at a time; the rest wait in the queue.

The live receivers were unaffected during these measurements: about 25 minutes of continuous scoring raised host CPU to 41% busy with no new socket drops, RTP loss or continuity errors on any of the 13 inputs (Hallmark's continuity errors occur at the same rate all day and come from its source). **No extra hardware is needed** for occasional comparisons: CPU use averaged 16% before, and a comparison adds about a third of the cores at the lowest priority. If you plan to score many hours of content every day, add about 8 cores (and raise `pq_threads` to 10–12, which roughly doubles the speed) so comparisons finish sooner; memory is sufficient.

## Configuration

Copy `config.example.json` to `/etc/streamscope/config.json`. Inputs changed in the UI are written back atomically.

```json
{
  "http_bind": "0.0.0.0",
  "http_port": 8098,
  "access_log": false,
  "database": "/var/lib/streamscope/streamscope.db",
  "capture_dir": "/var/lib/streamscope/captures",
  "upload_dir": "/var/lib/streamscope/uploads",
  "cache_dir": "/var/lib/streamscope/cache",
  "media_dirs": [],
  "max_upload_bytes": 53687091200,
  "max_capture_bytes": 53687091200,
  "rcvbuf_bytes": 134217728,
  "retention_days": 30,
  "streams": []
}
```

| Key                 | Default               | Meaning                                                                                                    |
| ------------------- | --------------------- | ---------------------------------------------------------------------------------------------------------- |
| `database`          | required              | SQLite file with metrics, alarms, SCTE-35 events and analysis reports                                      |
| `capture_dir`       | required              | Where recordings and snapshots are saved; only files directly inside can be deleted from the UI            |
| `upload_dir`        | `capture_dir/uploads` | Where browser uploads are stored                                                                           |
| `cache_dir`         | next to the database  | Frame indexes, audio-level results and playback proxies; safe to delete                                    |
| `media_dirs`        | `[]`                  | Extra folders whose files can be analyzed and opened in the Video Inspector (read-only)                    |
| `max_upload_bytes`  | 50 GiB                | Largest accepted upload                                                                                    |
| `max_capture_bytes` | 50 GiB                | A recording stops at this size                                                                             |
| `rcvbuf_bytes`      | 128 MiB               | UDP receive buffer requested per input; the kernel caps it at `net.core.rmem_max`                          |
| `srt_receiver`      | `auto`                | `auto` uses `srt-live-transmit` when installed (link statistics), else FFmpeg; `ffmpeg` always uses FFmpeg |
| `pq_dir`            | next to the database  | Picture-quality folders `references/` and `outputs/` (created at start-up)                                 |
| `pq_threads`        | cores ÷ 3, 2–8        | libvmaf threads for picture-quality comparisons (decoders use their own few threads)                       |
| `retention_days`    | 30                    | Metrics, alarms, events and reports older than this are pruned                                             |

This initial version has no built-in user authentication. Deploy it on a protected management network or behind an authenticated reverse proxy. Uploaded captures may be large, so set a reverse-proxy body-size limit and monitor disk usage.

## Development and tests

```bash
python3 -m venv .venv
. .venv/bin/activate
pip install -e .        # the package must be installed: some tests read its version through importlib.metadata
pip install pyyaml      # used by the chart/manifest checks under tests/cycle*
PYTHONPATH=src python -m unittest discover -s tests -p 'test_*.py' -v   # from the repository root
streamscope --config config.example.json
```

`tests/` is not a package, so run discovery from the repository root with `-p 'test_*.py'` (without the pattern, or with
`-t .`, unittest stops with "Start directory is not importable"). One cycle folder: `PYTHONPATH=src python -m unittest discover -s tests/cycle23 -t .`.
Each service under `services/<name>` has its own suite: `cd services/<name> && PYTHONPATH=src python -m unittest discover -s tests -t .`
(with the monolith package importable; PostgreSQL-backed cases need `<PREFIX>_TEST_DB_URL` or the `pgserver` package and are
skipped otherwise; helm-based chart checks are skipped without `helm`).

The UI is dependency-free. Python dependencies are installed by pip: `xlrd`/`xlwt` and `openpyxl`/`defusedxml` for Excel workbooks, and `psutil` for host health. FFmpeg/FFprobe and optional SRT tools are external runtime tools.
