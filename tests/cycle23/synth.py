"""Synthetic MPEG-TS for the cycle 23 TR 101 290 tests (stdlib only; grown from the audit's c23synth.py).

`Mux` builds a CBR-like TS on a virtual clock: per PCR period one PCR packet, one video and one audio PES packet,
optional sporadic data PES (DVB subtitles, teletext, private data) and PAT/PMT/SDT every 100 ms. Knobs inject the
faults the audit reproduced (PCR jumps with or without discontinuity_indicator, slow PCR, a PMT that stops, ...).
`packets()` yields (time_s, packet) so live tests can also feed them with wall-clock arrival times.
"""
from __future__ import annotations

from typing import Iterator

from streamscope.analyzer import TsAnalyzer, mpeg_crc32

VIDEO, AUDIO, SUBS, TELETEXT, PRIVATE = 0x100, 0x101, 0x102, 0x103, 0x104
DATA_PIDS = (SUBS, TELETEXT, PRIVATE)
SDT_PID = 0x11


def _section(body: bytes) -> bytes:
    return body + mpeg_crc32(body).to_bytes(4, "big")


def long_section(table_id: int, ext: int, payload: bytes, version: int = 0) -> bytes:
    length = 5 + len(payload) + 4
    head = bytes([table_id, 0xB0 | (length >> 8), length & 0xFF, ext >> 8, ext & 0xFF, 0xC1 | (version << 1), 0, 0])
    return _section(head + payload)


def pat(programs: dict[int, int], table_id: int = 0x00) -> bytes:
    """programs: program_number -> PMT PID"""
    body = b"".join(bytes([n >> 8, n & 0xFF, 0xE0 | (pid >> 8), pid & 0xFF]) for n, pid in sorted(programs.items()))
    return long_section(table_id, 1, body)


def pmt(number: int, pcr_pid: int, base: int, data: bool = True) -> bytes:
    """Video at base, audio at base+1 and (data=True) subtitles, teletext and private data at base+2..4."""
    streams = bytes([0x1B, 0xE0 | (base >> 8), base & 0xFF, 0xF0, 0x00])
    streams += bytes([0x0F, 0xE0 | ((base + 1) >> 8), (base + 1) & 0xFF, 0xF0, 0x00])
    if data:
        subs = bytes([0x59, 8]) + b"eng" + bytes([0x10, 0, 1, 0, 1])
        ttx = bytes([0x56, 5]) + b"eng" + bytes([0x09, 0x00])
        for pid, desc in ((base + 2, subs), (base + 3, ttx), (base + 4, b"")):
            streams += bytes([0x06, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0, len(desc)]) + desc
    return long_section(0x02, number, bytes([0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF, 0xF0, 0x00]) + streams)


def sdt() -> bytes:
    return long_section(0x42, 1, bytes([0, 1, 0xFF]) + bytes([0, 1, 0xFC, 0x80, 0]))


class Mux:
    def __init__(self, *, seconds: float = 6.0, pcr_period: float = 0.03, programs: int = 1, data_period: float | None = None,
                 data_pids: tuple[int, ...] = DATA_PIDS, with_sdt: bool = True, jump_at: float | None = None,
                 jump_s: float = 0.0, jump_flag: bool = True, stop_pmt: tuple[int, float] | None = None,
                 stop_pids: dict[int, tuple[float, float]] | None = None, pat_table_id: int = 0x00,
                 sdt_until: float | None = None) -> None:
        self.seconds, self.pcr_period = seconds, pcr_period
        self.programs = {n: 0x1000 + n - 1 for n in range(1, programs + 1)}  # program -> PMT PID
        self.data_period, self.data_pids, self.with_sdt = data_period, data_pids, with_sdt
        self.jump_at, self.jump_s, self.jump_flag = jump_at, jump_s, jump_flag
        self.stop_pmt = stop_pmt                    # (program, from_s): that PMT is no longer sent
        self.stop_pids = stop_pids or {}            # pid -> (from_s, to_s): no packets on that PID
        self.pat_table_id = pat_table_id
        self.sdt_until = sdt_until                  # SDT stops at this time
        self.cc: dict[int, int] = {}

    def base(self, number: int) -> int:
        return VIDEO + (number - 1) * 0x10

    def pkt(self, pid: int, payload: bytes = b"", pusi: bool = False, pcr: int | None = None, disc: bool = False,
            cc: int | None = None, tei: bool = False, scrambled: bool = False) -> bytes:
        if cc is None:
            cc = self.cc.get(pid, 0)
            self.cc[pid] = (cc + 1) & 15
        b1 = (0x80 if tei else 0) | (0x40 if pusi else 0) | (pid >> 8)
        b3 = (0x80 if scrambled else 0)
        if pcr is not None:
            base, ext = pcr // 300, pcr % 300
            af = bytes([0x10 | (0x80 if disc else 0), (base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF,
                        (base >> 1) & 0xFF, ((base & 1) << 7) | 0x7E | (ext >> 8), ext & 0xFF])
            room = 184 - 1 - len(af)
            body = payload[:room]
            af += b"\xff" * (room - len(body))
            return bytes([0x47, b1, pid & 0xFF, b3 | 0x30 | cc, len(af)]) + af + body
        body = payload[:184]
        return bytes([0x47, b1, pid & 0xFF, b3 | 0x10 | cc]) + body + b"\xff" * (184 - len(body))

    def psi(self, pid: int, section: bytes) -> bytes:
        return self.pkt(pid, b"\x00" + section, pusi=True)

    def pes(self, pid: int, pts: int) -> bytes:
        pts %= 1 << 33
        ts = bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 0x01 | ((pts >> 14) & 0xFE), (pts >> 7) & 0xFF,
                    0x01 | ((pts << 1) & 0xFE)])
        return self.pkt(pid, b"\x00\x00\x01\xe0\x00\x00\x80\x80\x05" + ts, pusi=True)

    def _silent(self, pid: int, t: float) -> bool:
        window = self.stop_pids.get(pid)
        return bool(window and window[0] <= t < window[1])

    def packets(self) -> Iterator[tuple[float, bytes]]:
        t, offset, next_data, last_psi = 0.0, 0, 0.0, -1
        jumped = False
        while t < self.seconds:
            flag = False
            if self.jump_at is not None and not jumped and t >= self.jump_at:
                offset += int(self.jump_s * 27_000_000)
                flag, jumped = self.jump_flag, True
            pcr = int(t * 27_000_000) + offset + 27_000_000 * 100
            pts = pcr // 300 + 45_000
            for number in self.programs:
                base = self.base(number)
                if not self._silent(base, t):
                    yield t, self.pkt(base, pcr=pcr, disc=flag)
                    yield t, self.pes(base, pts)
                if not self._silent(base + 1, t):
                    yield t, self.pes(base + 1, pts)
                if self.data_period is not None and t >= next_data:
                    for pid in self.data_pids:
                        yield t, self.pes(base + (pid - VIDEO), pts)
            if self.data_period is not None and t >= next_data:
                next_data += self.data_period
            if int(t / 0.1) != last_psi:
                last_psi = int(t / 0.1)
                yield t, self.psi(0, pat(self.programs, self.pat_table_id))
                for number, pmt_pid in self.programs.items():
                    if self.stop_pmt and self.stop_pmt[0] == number and t >= self.stop_pmt[1]:
                        continue
                    yield t, self.psi(pmt_pid, pmt(number, self.base(number), self.base(number)))
                if self.with_sdt and (self.sdt_until is None or t < self.sdt_until):
                    yield t, self.psi(SDT_PID, sdt())
            t = round(t + self.pcr_period, 9)


def analyze(mux: Mux, **options) -> TsAnalyzer:
    analyzer = TsAnalyzer(**options)
    for _, packet in mux.packets():
        analyzer.feed_packet(packet)
    return analyzer


def errors(analyzer: TsAnalyzer) -> dict[str, int]:
    return {code: count for code, count in analyzer.errors.items() if count}
