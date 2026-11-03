"""A tiny synthetic transport stream with SCTE-35 (helpers copied from the baseline's tests/test_analyzer.py)."""
from __future__ import annotations

import base64
from pathlib import Path

from streamscope.analyzer import mpeg_crc32

REAL_SPLICE_INSERT = bytes.fromhex("fc302000000000000000fff00f05000000007ffffe014973d8000c000000004da818e9")
SPEC_TIME_SIGNAL = base64.b64decode("/DA0AAAAAAAA///wBQb+cr0AUAAeAhxDVUVJSAAAjn/PAAGlmbAICAAAAAAsoKGKNAIAmsnRfg==")


def section(body: bytes) -> bytes:
    return body + mpeg_crc32(body).to_bytes(4, "big")


def psi_packets(pid: int, data: bytes, cc: int = 0) -> list[bytes]:
    payload = b"\x00" + data
    packets, first = [], True
    while payload:
        chunk, payload = payload[:184], payload[184:]
        header = bytes([0x47, (0x40 if first else 0) | (pid >> 8), pid & 0xFF, 0x10 | (cc & 0x0F)])
        packets.append(header + chunk + b"\xff" * (184 - len(chunk)))
        first, cc = False, cc + 1
    return packets


def pmt_section() -> bytes:
    program_info = bytes([0x05, 4]) + b"CUEI"
    streams = (bytes([0x1B, 0xE0 | 0x01, 0x00, 0xF0, 0x00])
               + bytes([0x81, 0xE1, 0x01, 0xF0, 6, 0x0A, 4]) + b"eng" + b"\x00"
               + bytes([0x86, 0xE1, 0xF4, 0xF0, 3, 0x52, 1, 42]))
    body = bytes([0x02, 0xB0, 0x00, 0x00, 0x01, 0xC1, 0x00, 0x00, 0xE1, 0x00, 0xF0, len(program_info)]) + program_info + streams
    length = len(body) - 3 + 4
    body = body[:1] + bytes([0xB0 | (length >> 8), length & 0xFF]) + body[3:]
    return section(body)


def ts_bytes(two_events: bool = False) -> bytes:
    pat = section(bytes([0x00, 0xB0, 0x0D, 0x00, 0x01, 0xC1, 0x00, 0x00, 0x00, 0x01, 0xE0, 0x30]))
    packets = psi_packets(0, pat) + psi_packets(0x30, pmt_section())
    packets += psi_packets(0x1F4, SPEC_TIME_SIGNAL + b"\x00" * 170)
    if two_events:
        packets += psi_packets(0x1F4, REAL_SPLICE_INSERT + b"\x00" * 170, cc=2)
    return b"".join(packets)


def write_ts(path: Path, two_events: bool = False) -> Path:
    path.write_bytes(ts_bytes(two_events))
    return path
