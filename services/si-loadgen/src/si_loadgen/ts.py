"""MPEG-TS helpers for the pacer: a looping stream that stays continuous forever.

`TsLoop` parses a transport stream once (CBR, with null padding) and keeps a patch table: the continuity-counter byte of every payload packet, every PCR field and every
PES PTS/DTS field. `fill(buf, j)` rewrites those fields for loop number `j`, so loop j+1 follows loop j with no CC error and no PCR/PTS/DTS jump:

  CC   = (cc0 + j * n_pid) mod 16          n_pid = payload packets of that PID in one loop
  PCR  = (pcr0 + j * P) mod (2^33 * 300)   P = loop period in 27 MHz ticks, a multiple of 300
  PTS/DTS = (ts0 + j * P / 300) mod 2^33

The period is the PCR span of the file plus one average PCR interval, which is exactly the time the CBR packets of one loop take. Pure Python, stdlib only.
"""
from __future__ import annotations

from dataclasses import dataclass, field

TS = 188
DGRAM_PACKETS = 7
DGRAM = TS * DGRAM_PACKETS
NULL_PID = 0x1FFF
PCR_MOD = (1 << 33) * 300
PTS_MOD = 1 << 33


class TsError(ValueError):
    pass


def decode_pts(b: bytes | bytearray | memoryview) -> int:
    return (((b[0] >> 1) & 7) << 30) | (b[1] << 22) | ((b[2] >> 1) << 15) | (b[3] << 7) | (b[4] >> 1)


def encode_pts(prefix: int, value: int) -> bytes:
    value %= PTS_MOD
    return bytes([(prefix << 4) | (((value >> 30) & 7) << 1) | 1, (value >> 22) & 0xFF, (((value >> 15) & 0x7F) << 1) | 1, (value >> 7) & 0xFF, ((value & 0x7F) << 1) | 1])


def decode_pcr(b: bytes | bytearray | memoryview) -> int:
    base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
    ext = ((b[4] & 1) << 8) | b[5]
    return base * 300 + ext


def encode_pcr(value: int, reserved_bits: int = 0x7E) -> bytes:
    value %= PCR_MOD
    base, ext = divmod(value, 300)
    return bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF, ((base & 1) << 7) | (reserved_bits & 0x7E) | (ext >> 8), ext & 0xFF])


@dataclass
class TsLoop:
    data: bytes
    n_packets: int = 0
    period_27: int = 0                        # loop period in 27 MHz ticks (multiple of 300)
    cc_off: list[int] = field(default_factory=list)
    cc_base: list[int] = field(default_factory=list)
    cc_pid: list[int] = field(default_factory=list)       # index into pid_counts
    pid_counts: list[int] = field(default_factory=list)   # payload packets per PID in one loop (the step per loop)
    pcr_off: list[int] = field(default_factory=list)
    pcr_val: list[int] = field(default_factory=list)
    pts_off: list[int] = field(default_factory=list)      # offset of a 5-byte PTS/DTS field
    pts_val: list[int] = field(default_factory=list)
    pts_prefix: list[int] = field(default_factory=list)

    @classmethod
    def parse(cls, data: bytes, pad_to_datagram: bool = True) -> "TsLoop":
        """`pad_to_datagram`: append null packets so the loop is a whole number of 7-packet datagrams (at most 6 nulls; the period comes from the PCR span, not the size)."""
        if len(data) % TS or not data:
            raise TsError("size is not a multiple of 188")
        if pad_to_datagram and (len(data) // TS) % DGRAM_PACKETS:
            data = bytes(data) + (b"\x47\x1f\xff\x10" + b"\xff" * (TS - 4)) * (DGRAM_PACKETS - (len(data) // TS) % DGRAM_PACKETS)
        self = cls(data=bytes(data), n_packets=len(data) // TS)
        pid_index: dict[int, int] = {}
        pcr_first = pcr_last = None
        for p in range(self.n_packets):
            o = p * TS
            if data[o] != 0x47:
                raise TsError(f"lost sync at packet {p}")
            pid = ((data[o + 1] & 0x1F) << 8) | data[o + 2]
            afc = (data[o + 3] >> 4) & 3
            pos = 4
            if afc & 2:
                af_len = data[o + 4]
                if af_len >= 7 and data[o + 5] & 0x10 and afc != 1:
                    pcr = decode_pcr(data[o + 6:o + 12])
                    self.pcr_off.append(o + 6)
                    self.pcr_val.append(pcr)
                    pcr_first = pcr if pcr_first is None else pcr_first
                    pcr_last = pcr
                pos = 5 + af_len
            if not afc & 1 or pid == NULL_PID:
                continue
            idx = pid_index.setdefault(pid, len(pid_index))
            if idx == len(self.pid_counts):
                self.pid_counts.append(0)
            self.pid_counts[idx] += 1
            self.cc_off.append(o + 3)
            self.cc_base.append(data[o + 3] & 0x0F)
            self.cc_pid.append(idx)
            if data[o + 1] & 0x40 and pos + 14 <= TS and data[o + pos:o + pos + 3] == b"\x00\x00\x01" and (data[o + pos + 3] >= 0xC0 or data[o + pos + 3] == 0xBD):
                flags = data[o + pos + 7] >> 6
                if flags in (2, 3):
                    self._pts(o + pos + 9, data)
                if flags == 3 and pos + 19 <= TS:
                    self._pts(o + pos + 14, data)
        if len(self.pcr_off) < 2:
            raise TsError("need at least two PCRs to find the loop period")
        span = pcr_last - pcr_first
        if span <= 0:
            raise TsError("PCR does not advance")
        period = round(span * len(self.pcr_off) / (len(self.pcr_off) - 1) / 300) * 300
        self.period_27 = period
        return self

    def _pts(self, off: int, data: bytes) -> None:
        self.pts_off.append(off)
        self.pts_val.append(decode_pts(data[off:off + 5]))
        self.pts_prefix.append(data[off] >> 4)

    @property
    def period_s(self) -> float:
        return self.period_27 / 27_000_000

    @property
    def rate_bps(self) -> float:
        return len(self.data) * 8 / self.period_s

    def fill(self, buf: bytearray, j: int) -> bytearray:
        """Write loop number j into `buf` (len(self.data)); returns buf."""
        buf[:] = self.data
        if j == 0:
            return buf
        steps = [(j * n) & 15 for n in self.pid_counts]
        if any(steps):
            for off, base, idx in zip(self.cc_off, self.cc_base, self.cc_pid):
                buf[off] = (buf[off] & 0xF0) | ((base + steps[idx]) & 15)
        shift27 = (j * self.period_27) % PCR_MOD
        for off, val in zip(self.pcr_off, self.pcr_val):
            buf[off:off + 6] = encode_pcr(val + shift27)
        shift90 = (j * (self.period_27 // 300)) % PTS_MOD
        for off, val, prefix in zip(self.pts_off, self.pts_val, self.pts_prefix):
            buf[off:off + 5] = encode_pts(prefix, val + shift90)
        return buf


class Verifier:
    """Counts what an analyzer would count in the generator's own output: CC errors per PID, PCR jumps (delta far from the mean), PTS regressions."""

    def __init__(self, pcr_tolerance_27: int = 27_000_000 // 10) -> None:
        self.cc: dict[int, int] = {}
        self.cc_errors = 0
        self.pcr_last: int | None = None
        self.pcr_deltas: list[int] = []
        self.pcr_jumps = 0
        self.pcr_tol = pcr_tolerance_27
        self.packets = 0
        self.pts_regress = 0
        self._pts_last: dict[int, int] = {}

    def feed(self, data: bytes | bytearray) -> None:
        for o in range(0, len(data), TS):
            self.packets += 1
            pid = ((data[o + 1] & 0x1F) << 8) | data[o + 2]
            afc = (data[o + 3] >> 4) & 3
            pos = 4
            if afc & 2:
                af_len = data[o + 4]
                if af_len >= 7 and data[o + 5] & 0x10 and afc != 1:
                    pcr = decode_pcr(data[o + 6:o + 12])
                    if self.pcr_last is not None:
                        delta = (pcr - self.pcr_last) % PCR_MOD
                        if self.pcr_deltas and abs(delta - (sum(self.pcr_deltas) / len(self.pcr_deltas))) > self.pcr_tol:
                            self.pcr_jumps += 1
                        else:
                            self.pcr_deltas.append(delta)
                    self.pcr_last = pcr
                pos = 5 + af_len
            if not afc & 1 or pid == NULL_PID:
                continue
            cc = data[o + 3] & 15
            if pid in self.cc and cc != (self.cc[pid] + 1) & 15:
                self.cc_errors += 1
            self.cc[pid] = cc
            if data[o + 1] & 0x40 and pos + 14 <= TS and data[o + pos:o + pos + 3] == b"\x00\x00\x01" and data[o + pos + 7] >> 6 in (2, 3):
                pts = decode_pts(data[o + pos + 9:o + pos + 14])
                last = self._pts_last.get(pid)
                # video PTS may reorder within a GOP: only a jump of more than 10 s backwards is a regression
                if last is not None and ((pts - last) % PTS_MOD) > PTS_MOD // 2 and ((last - pts) % PTS_MOD) > 90_000 * 10:
                    self.pts_regress += 1
                self._pts_last[pid] = pts

    def result(self) -> dict[str, int]:
        return {"packets": self.packets, "cc_errors": self.cc_errors, "pcr_jumps": self.pcr_jumps, "pts_regress": self.pts_regress}


def synth_ts(seconds: float = 2.0, mbps: float = 5.0, fps: int = 25, with_dts: bool = True) -> bytes:
    """A small CBR transport stream for tests and the pacer self-test (no ffmpeg): PAT, video PID 0x100 (PCR every frame, PES with PTS+DTS), audio PID 0x101, nulls.

    Loop-safe: the packet count is a multiple of the null-padded frame period, so the file is a whole number of frames."""
    rate_pps = mbps * 1e6 / (TS * 8)
    frames = int(round(seconds * fps))
    per_frame = max(8, int(round(rate_pps / fps / DGRAM_PACKETS)) * DGRAM_PACKETS)       # whole datagrams per frame: a loop is a whole number of datagrams
    cc: dict[int, int] = {}
    out = bytearray()

    def packet(pid: int, payload: bytes, pusi: bool = False, pcr: int | None = None) -> bytes:
        if pcr is not None:
            af = bytes([7, 0x10]) + encode_pcr(pcr)
            body = af + payload
            stuffing = TS - 4 - len(body)
            if stuffing < 0:
                raise TsError("payload too large")
            af = bytes([7 + stuffing, 0x10]) + encode_pcr(pcr) + b"\xff" * stuffing
            afc = 3
            body = af + payload
        else:
            body = payload
            afc = 1
            if len(body) < TS - 4:
                pad = TS - 4 - len(body)
                body = bytes([pad - 1, 0x00] if pad >= 2 else [0]) + b"\xff" * max(0, pad - 2) + body
                afc = 3
        count = cc.get(pid, 0)
        cc[pid] = (count + 1) & 15
        return bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, (afc << 4) | count]) + body

    for f in range(frames):
        t27 = f * 27_000_000 // fps
        pts = 90_000 // 2 + f * 90_000 // fps
        pes = b"\x00\x00\x01\xe0\x00\x00\x80" + (b"\xc0\x0a" + encode_pts(3, pts + 3600) + encode_pts(1, pts) if with_dts else b"\x80\x05" + encode_pts(2, pts))
        body_len = (per_frame - 2) * (TS - 4)
        stream = pes + b"\xaa" * max(0, body_len - len(pes))
        count = 0
        # frame layout: PAT, audio, video packets, nulls
        out += packet(0, b"\x00\xb0\x0d\x00\x01\xc1\x00\x00\x00\x01\xe1\x00" + b"\x00" * 4 + b"\x00" * 168)
        count += 1
        apes = b"\x00\x00\x01\xc0\x00\x00\x80\x80\x05" + encode_pts(2, pts)
        out += packet(0x101, apes + b"\x55" * (TS - 4 - len(apes)), pusi=True)
        count += 1
        first = True
        pos = 0
        while count < per_frame:
            chunk = stream[pos:pos + (TS - 4 - (8 if first else 0))]
            pos += len(chunk)
            if first:
                out += packet(0x100, chunk, pusi=True, pcr=t27)
                first = False
            else:
                out += packet(0x100, chunk if chunk else b"\xaa" * (TS - 4))
            count += 1
    return bytes(out)
