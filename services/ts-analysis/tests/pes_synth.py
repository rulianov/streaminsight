"""Synthetic MPEG-TS for the cycle 25 PES timing tests (stdlib only).

`Mux` places PES packets on a CBR clock: item k is sent no earlier than its arrival time, PCRs run on their own PID
(optionally absent), PCR jumps can be injected. Presentation times are given by the caller in 90 kHz ticks; `stc90(t)` is the
STC base at mux time t, so `dts = stc90(t) + lead` gives a controlled decode lead.
"""
from __future__ import annotations

import struct
from pathlib import Path

from streamscope.analyzer import mpeg_crc32

VIDEO, AUDIO, PCR_PID = 0x100, 0x101, 0x1FF
WRAP27 = (1 << 33) * 300
MASK33 = (1 << 33) - 1


# ------------------------------------------------------------------ PSI
def _section(table_id: int, ext: int, payload: bytes) -> bytes:
    length = 5 + len(payload) + 4
    head = bytes([table_id, 0xB0 | (length >> 8), length & 0xFF, ext >> 8, ext & 0xFF, 0xC1, 0, 0])
    body = head + payload
    return body + mpeg_crc32(body).to_bytes(4, "big")


def pat(pmt_pid: int = 0x1000, program: int = 1) -> bytes:
    return _section(0, 1, bytes([program >> 8, program & 0xFF, 0xE0 | (pmt_pid >> 8), pmt_pid & 0xFF]))


def pmt(streams: list[tuple[int, int, bytes]], pcr_pid: int, program: int = 1) -> bytes:
    body = bytes([0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF, 0xF0, 0x00])
    for stream_type, pid, descriptors in streams:
        body += bytes([stream_type, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0 | (len(descriptors) >> 8), len(descriptors) & 0xFF]) + descriptors
    return _section(2, program, body)


# ------------------------------------------------------------------ PES
def ts_field(prefix: int, value: int, marker: bool = True) -> bytes:
    value &= MASK33
    out = bytes([(prefix << 4) | (((value >> 30) & 7) << 1) | 1, (value >> 22) & 0xFF,
                 (((value >> 15) & 0x7F) << 1) | 1, (value >> 7) & 0xFF, ((value & 0x7F) << 1) | 1])
    if not marker:
        out = out[:2] + bytes([out[2] & 0xFE]) + out[3:]
    return out


def pes(stream_id: int, payload: bytes, pts: int | None = None, dts: int | None = None, *, flags: int | None = None,
        header_len: int | None = None, bad_marker: bool = False, length: int | None = 0, align: bool = False) -> bytes:
    """PES packet. dts given: PTS+DTS ('11'); only pts: '10'. `flags` forces PTS_DTS_flags, `header_len` the header length."""
    fl = 0 if pts is None else (3 if dts is not None else 2)
    stamps = b""
    if pts is not None:
        stamps = ts_field(3 if dts is not None else 2, pts, not bad_marker)
        if dts is not None:
            stamps += ts_field(1, dts)
    if flags is not None:
        fl = flags
        if flags == 1 and not stamps:
            stamps = ts_field(2, pts or 0)
    head = bytes([0x80 | (4 if align else 0), fl << 6, len(stamps) if header_len is None else header_len]) + stamps
    total = len(head) + len(payload)
    plen = length if length is not None else total
    return b"\x00\x00\x01" + bytes([stream_id]) + struct.pack(">H", plen) + head + payload


# ------------------------------------------------------------------ elementary stream builders
class BitWriter:
    def __init__(self) -> None:
        self.bits: list[int] = []

    def u(self, count: int, value: int) -> "BitWriter":
        self.bits += [(value >> (count - 1 - i)) & 1 for i in range(count)]
        return self

    def ue(self, value: int) -> "BitWriter":
        value += 1
        width = value.bit_length()
        return self.u(width - 1, 0).u(width, value)

    def rbsp(self) -> bytes:
        bits = self.bits + [1]
        while len(bits) % 8:
            bits.append(0)
        return bytes(int("".join(map(str, bits[i:i + 8])), 2) for i in range(0, len(bits), 8))


def escape(rbsp: bytes) -> bytes:
    out, zeros = bytearray(), 0
    for byte in rbsp:
        if zeros >= 2 and byte <= 3:
            out.append(3)
            zeros = 0
        out.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    return bytes(out)


def h264_sps(*, reorder: int | None = 1, ticks: int = 1, scale: int = 50, interlaced: bool = False) -> bytes:
    """Baseline SPS 320x240 with VUI timing (frame rate = scale / (2 * ticks)) and optional bitstream restriction."""
    w = BitWriter().u(8, 66).u(8, 0).u(8, 30).ue(0).ue(0).ue(2).ue(1).u(1, 0).ue(19).ue(14 if not interlaced else 7)
    w.u(1, 0 if interlaced else 1)
    if interlaced:
        w.u(1, 0)               # mb_adaptive_frame_field_flag
    w.u(1, 1).u(1, 0)           # direct_8x8_inference, frame_cropping
    w.u(1, 1)                   # vui_parameters_present_flag
    w.u(1, 0).u(1, 0).u(1, 0).u(1, 0)   # aspect ratio, overscan, video signal, chroma loc
    w.u(1, 1).u(32, ticks).u(32, scale).u(1, 1)
    w.u(1, 0).u(1, 0).u(1, 0)   # nal hrd, vcl hrd, pic_struct_present
    if reorder is None:
        w.u(1, 0)
    else:
        w.u(1, 1).u(1, 1).ue(2).ue(1).ue(16).ue(16).ue(reorder).ue(reorder + 1)
    return b"\x00\x00\x00\x01\x67" + escape(w.rbsp())


def h264_pps() -> bytes:
    return b"\x00\x00\x00\x01\x68" + escape(BitWriter().ue(0).ue(0).u(1, 0).u(1, 0).ue(0).ue(0).ue(0).u(1, 0).u(2, 0).u(1, 0).u(1, 0).u(1, 0).rbsp())


H264_SLICE = {"P": 0, "B": 1, "I": 2}


def h264_au(kind: str, *, size: int = 120, aud: bool = True, sps: bytes = b"", field: str | None = None, interlaced: bool = False) -> bytes:
    """One access unit: AUD, optional SPS+PPS, one slice. kind: IDR, I, P, B. field: 'T'/'B' for a field picture (SPS interlaced)."""
    out = b"\x00\x00\x00\x01\x09\xf0" if aud else b""
    if sps:
        out += sps + h264_pps()
    idr = kind == "IDR"
    w = BitWriter().ue(0).ue(H264_SLICE.get(kind, 2)).ue(0).u(4, 1)
    if interlaced:
        w.u(1, 1 if field else 0)
        if field:
            w.u(1, 1 if field == "B" else 0)
    header = escape(w.rbsp())
    body = bytes(max(size - len(header) - 4, 0)) .replace(b"\x00", b"\x55")
    return out + b"\x00\x00\x01" + bytes([0x65 if idr else 0x41]) + header + body


def mpeg2_seq(low_delay: bool = False, rate_code: int = 3) -> bytes:
    seq = b"\x00\x00\x01\xb3" + bytes([0x14, 0x00, 0xF0, (2 << 4) | rate_code, 0x00, 0x03, 0xFF, 0xA0])
    ext = b"\x00\x00\x01\xb5" + bytes([0x14, 0x8A, 0x00, 0x01, 0x00, 0x80 if low_delay else 0x00, 0x00, 0x00])
    return seq + ext


def mpeg2_picture(kind: str, *, structure: int = 3, rff: bool = False, tff: bool = True, size: int = 100, gop: bool = False) -> bytes:
    code = {"I": 1, "P": 2, "B": 3}[kind]
    out = b"\x00\x00\x01\xb8\x00\x08\x00\x40" if gop else b""
    out += b"\x00\x00\x01\x00" + bytes([0x00, (code << 3) | 0x07, 0xFF, 0xF8])
    ext = b"\x00\x00\x01\xb5" + bytes([0x8F, 0xFF, 0xF0 | structure, (0x80 if tff else 0) | (2 if rff else 0), 0x80, 0x00])
    return out + ext + b"\x00\x00\x01\x01" + bytes(size).replace(b"\x00", b"\x55")


ADTS_INDEX = {96000: 0, 88200: 1, 64000: 2, 48000: 3, 44100: 4, 32000: 5}


def adts_frame(rate: int = 48000, size: int = 200) -> bytes:
    return bytes([0xFF, 0xF1, (1 << 6) | (ADTS_INDEX[rate] << 2), 0x80 | ((size >> 11) & 3), (size >> 3) & 0xFF,
                  ((size & 7) << 5) | 0x1F, 0xFC]) + b"\x11" * (size - 7)


def mp2_frame() -> bytes:
    """MPEG-1 Layer II, 48 kHz, 128 kbit/s: 384 bytes, 1152 samples."""
    return bytes([0xFF, 0xFD, 0x84, 0x00]) + b"\x22" * 380


def ac3_frame() -> bytes:
    """AC-3 48 kHz 192 kbit/s: 768 bytes, 1536 samples."""
    return bytes([0x0B, 0x77, 0x00, 0x00, 0x14, 0x40, 0x40, 0x00]) + b"\x33" * 760


def eac3_frame(kind: int = 0, substream: int = 0, size: int = 512, blocks_code: int = 3) -> bytes:
    words = size // 2 - 1
    return (bytes([0x0B, 0x77, (kind << 6) | (substream << 3) | (words >> 8), words & 0xFF, (blocks_code << 4) | (7 << 1), 0x80, 0x00, 0x00])
            + b"\x44" * (size - 8))


# ------------------------------------------------------------------ mux
class Mux:
    def __init__(self, *, video_type: int | None = 0x1B, audio_type: int | None = 0x0F, pcr_pid: int = PCR_PID,
                 with_pcr: bool = True, rate_bps: int = 8_000_000, pcr_start_s: float = 100.0, pcr_period_s: float = 0.03,
                 jump: tuple[float, float, bool] | None = None, audio_descriptors: bytes = b"") -> None:
        self.streams = []
        if video_type is not None:
            self.streams.append((video_type, VIDEO, b""))
        if audio_type is not None:
            self.streams.append((audio_type, AUDIO, audio_descriptors))
        self.pcr_pid, self.with_pcr = pcr_pid, with_pcr
        self.dt = 188 * 8 / rate_bps
        self.pcr_start, self.pcr_period = pcr_start_s, pcr_period_s
        self.jump = jump                      # (mux time, shift in s, discontinuity_indicator)
        self.items: list[tuple[float, int, bytes, int | None]] = []
        self.cc: dict[int, int] = {}

    def stc90(self, t: float) -> int:
        """STC base (90 kHz, 33 bits) at mux time t, before any PCR jump."""
        return int((self.pcr_start + t) * 90000) & MASK33

    def add(self, pid: int, arrival: float, data: bytes, af_flags: int | None = None) -> None:
        self.items.append((arrival, pid, data, af_flags))

    def _next_cc(self, pid: int) -> int:
        cc = self.cc.get(pid, 0)
        self.cc[pid] = (cc + 1) & 15
        return cc

    def _packet(self, pid: int, chunk: bytes, pusi: bool, af_flags: int | None = None, pcr: int | None = None, disc: bool = False) -> bytes:
        head = bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF])
        if pcr is not None:
            base, ext = pcr // 300, pcr % 300
            af = bytes([0x10 | (0x80 if disc else 0), (base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                        ((base & 1) << 7) | 0x7E | (ext >> 8), ext & 0xFF])
            return head + bytes([0x20 | self.cc.get(pid, 0), 183]) + af + b"\xff" * (183 - len(af))
        room = 184 - len(chunk)
        if room == 0 and af_flags is None:
            return head + bytes([0x10 | self._next_cc(pid)]) + chunk
        if af_flags is None:
            af_flags = 0
        length = room - 1
        af = bytes([length]) + (bytes([af_flags]) + b"\xff" * (length - 1) if length else b"")
        return head + bytes([0x30 | self._next_cc(pid)]) + af + chunk

    def _pes_packets(self, pid: int, data: bytes, af_flags: int | None) -> list[bytes]:
        out, pos, first = [], 0, True
        while pos < len(data) or first:
            take = 184 - (2 if (first and af_flags is not None) else 0)
            chunk = data[pos:pos + take]
            pos += len(chunk)
            out.append(self._packet(pid, chunk, first, af_flags if first else None))
            first = False
        return out

    def build(self, path: Path | str | None = None, tail_s: float = 0.4) -> bytes:
        items = sorted(self.items, key=lambda x: x[0])
        end = (items[-1][0] if items else 0) + tail_s
        out: list[bytes] = []
        queue: list[bytes] = []
        psi_due: list[bytes] = []
        k, next_pcr, next_psi, pos = 0, 0.0, 0.0, 0
        jumped = False
        pat_section, pmt_section = b"\x00" + pat(), b"\x00" + pmt(self.streams, self.pcr_pid)
        while True:
            t = k * self.dt
            if t > end and not queue and pos >= len(items):
                break
            if self.with_pcr and t >= next_pcr:
                next_pcr += self.pcr_period
                shift = 0.0
                disc = False
                if self.jump and t >= self.jump[0]:
                    shift = self.jump[1]
                    if not jumped:
                        jumped, disc = True, self.jump[2]
                pcr = int((self.pcr_start + t + shift) * 27_000_000) % WRAP27
                out.append(self._packet(self.pcr_pid, b"", False, pcr=pcr, disc=disc))
            elif t >= next_psi:
                next_psi += 0.1
                psi_due = [self._packet(0, pat_section, True), self._packet(0x1000, pmt_section, True)]
                out.append(psi_due[0])
                queue = psi_due[1:] + queue
            elif queue:
                out.append(queue.pop(0))
            elif pos < len(items) and items[pos][0] <= t:
                _, pid, data, af = items[pos]
                pos += 1
                packets = self._pes_packets(pid, data, af)
                out.append(packets[0])
                queue = packets[1:]
            else:
                out.append(self._packet(0x1FFF, b"\xff" * 184, False))
            k += 1
        blob = b"".join(out)
        if path is not None:
            Path(path).write_bytes(blob)
        return blob
