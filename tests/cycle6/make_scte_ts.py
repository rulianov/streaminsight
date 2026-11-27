#!/usr/bin/env python3
"""S1, the synthetic SCTE-35 reference stream (docs/design/cycle6-ts-analysis.md 7.1). Stdlib only; needs ffmpeg on PATH.
Run inside legacy-core:  kubectl exec -i deploy/legacy-core -c legacy-core -- python - OUT [SECONDS=30] < make_scte_ts.py
  1. ffmpeg: testsrc2 1080i25 H.264 (-streamid 0:256) + AC-3 stereo (-streamid 1:257), MPEG-TS
  2. the packets of ffmpeg's own PAT/PMT are dropped; our PAT (PMT PID 0x30) and the PMT of tests/test_analyzer.py (video 0x100 = PCR PID,
     AC-3-style 0x101, SCTE-35 0x1F4, program descriptor CUEI) are inserted about every 40 ms of packets
  3. four SCTE-35 sections on PID 0x1F4: SPEC_TIME_SIGNAL, REAL_SPLICE_INSERT, a splice_null and a copy of the splice_insert with a damaged CRC
  4. one payload packet of PID 0x100 is dropped: exactly one continuity-counter error
Expected analysis: 4 SCTE events (one crc_ok false), 1 CC error on PID 256, PSI sections for PAT, PMT and table 0xFC."""
import base64
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REAL_SPLICE_INSERT = bytes.fromhex("fc302000000000000000fff00f05000000007ffffe014973d8000c000000004da818e9")
SPEC_TIME_SIGNAL = base64.b64decode("/DA0AAAAAAAA///wBQb+cr0AUAAeAhxDVUVJSAAAjn/PAAGlmbAICAAAAAAsoKGKNAIAmsnRfg==")


def mpeg_crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


def section(body: bytes) -> bytes:
    return body + mpeg_crc32(body).to_bytes(4, "big")


def psi_packets(pid: int, data: bytes, cc: int) -> list[bytes]:
    payload, packets, first = b"\x00" + data, [], True
    while payload:
        chunk, payload = payload[:184], payload[184:]
        packets.append(bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x10 | (cc & 0x0F)]) + chunk + b"\xff" * (184 - len(chunk)))
        first, cc = False, cc + 1
    return packets


def pmt_section() -> bytes:
    program_info = bytes([0x05, 4]) + b"CUEI"
    streams = (bytes([0x1B, 0xE0 | 0x01, 0x00, 0xF0, 0x00]) + bytes([0x81, 0xE1, 0x01, 0xF0, 6, 0x0A, 4]) + b"eng" + b"\x00"
               + bytes([0x86, 0xE1, 0xF4, 0xF0, 3, 0x52, 1, 42]))
    body = bytes([0x02, 0xB0, 0x00, 0x00, 0x01, 0xC1, 0x00, 0x00, 0xE1, 0x00, 0xF0, len(program_info)]) + program_info + streams
    length = len(body) - 3 + 4
    return section(body[:1] + bytes([0xB0 | (length >> 8), length & 0xFF]) + body[3:])


out = Path(sys.argv[1])
seconds = sys.argv[2] if len(sys.argv) > 2 else "30"
ffmpeg = shutil.which("ffmpeg")
with tempfile.TemporaryDirectory() as directory:
    src = Path(directory) / "src.ts"
    subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=1920x1080:rate=25",
                    "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000", "-t", seconds,
                    "-vf", "interlace=scan=tff:lowpass=0", "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
                    "-flags", "+ildct+ilme", "-x264-params", "tff=1", "-g", "25", "-b:v", "6M", "-streamid", "0:256",
                    "-c:a", "ac3", "-ac", "2", "-b:a", "192k", "-streamid", "1:257", "-f", "mpegts", str(src)], check=True)
    raw = src.read_bytes()
assert len(raw) % 188 == 0
packets = [raw[i:i + 188] for i in range(0, len(raw), 188)]
pid_of = lambda p: ((p[1] & 0x1F) << 8) | p[2]
packets = [p for p in packets if pid_of(p) not in (0, 0x1000)]
n = len(packets)
step = max(20, n // (int(float(seconds) * 25)))       # about one PAT+PMT per 40 ms of content
cues = {int(n * 0.20): SPEC_TIME_SIGNAL + b"\x00" * 170, int(n * 0.40): REAL_SPLICE_INSERT + b"\x00" * 170,
        int(n * 0.55): section(bytes.fromhex("fc3011000000000000fff00000000000")) + b"\x00" * 170,
        int(n * 0.70): (REAL_SPLICE_INSERT[:-1] + b"\x00") + b"\x00" * 170}
pat = section(bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE0, 0x30]))
pmt = pmt_section()
cc = {0: 0, 0x30: 0, 0x1F4: 0}
out_packets, dropped = [], False
drop_at = int(n * 0.85)
for i, packet in enumerate(packets):
    if i % step == 0:
        for pid, data in ((0, pat), (0x30, pmt)):
            ps = psi_packets(pid, data, cc[pid])
            cc[pid] = (cc[pid] + len(ps)) & 0x0F
            out_packets += ps
    for at in [a for a in cues if a == i]:
        ps = psi_packets(0x1F4, cues.pop(at), cc[0x1F4])
        cc[0x1F4] = (cc[0x1F4] + len(ps)) & 0x0F
        out_packets += ps
    if not dropped and i >= drop_at and pid_of(packet) == 0x100 and packet[3] & 0x10 and not packet[1] & 0x40:
        dropped = True
        continue                                       # the lost packet: one continuity error on PID 256
    out_packets.append(packet)
assert dropped and not cues
out.write_bytes(b"".join(out_packets))
print(out, out.stat().st_size, "packets", len(out_packets))
