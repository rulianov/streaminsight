"""Synthetic transport streams with known faults for the receiver tests (release 2.2.0, package 2A)."""
from __future__ import annotations

import random

from streamscope.analyzer import mpeg_crc32

PMT_PID, VIDEO, AUDIO, AUDIO2, VIDEO_B, AUDIO_B, PMT_PID_B = 0x30, 0x100, 0x101, 0x102, 0x200, 0x201, 0x31


def _section(table_id: int, body: bytes) -> bytes:
    length = len(body) + 4
    data = bytes([table_id, 0xB0 | (length >> 8), length & 0xFF]) + body
    return data + mpeg_crc32(data).to_bytes(4, "big")


def pat(programs: dict[int, int]) -> bytes:
    body = b"\x00\x01\xc1\x00\x00"
    for number, pid in programs.items():
        body += bytes([number >> 8, number & 0xFF, 0xE0 | (pid >> 8), pid & 0xFF])
    return _section(0x00, body)


def pmt(number: int, pcr_pid: int, streams: list[tuple[int, int]]) -> bytes:
    body = bytes([number >> 8, number & 0xFF, 0xC1, 0, 0, 0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF, 0xF0, 0])
    for stream_type, pid in streams:
        body += bytes([stream_type, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0, 0])
    return _section(0x02, body)


def pts_bytes(pts: int) -> bytes:
    return bytes([0x21 | ((pts >> 29) & 0x0E), (pts >> 22) & 0xFF, 1 | ((pts >> 14) & 0xFE),
                  (pts >> 7) & 0xFF, 1 | ((pts << 1) & 0xFE)])


class Mux:
    """One 20 ms slot at a time: PSI every 100 ms, one PCR, PES starts with a PTS, then filler packets."""

    SLOT_S = 0.02

    def __init__(self, filler: int = 4, programs: int = 1, audio_tracks: int = 1) -> None:
        self.filler = filler
        self.slot = 0
        self.cc: dict[int, int] = {}
        audio = [AUDIO, AUDIO2][:audio_tracks]
        self.programs = {1: (PMT_PID, VIDEO, audio)}
        if programs == 2:
            self.programs[2] = (PMT_PID_B, VIDEO_B, [AUDIO_B])

    def _header(self, pid: int, start: bool, afc: int) -> bytes:
        cc = self.cc[pid] = (self.cc.get(pid, -1) + 1) & 0x0F
        return bytes([0x47, (0x40 if start else 0) | (pid >> 8), pid & 0xFF, (afc << 4) | cc])

    def _psi(self, pid: int, section: bytes) -> bytes:
        return (self._header(pid, True, 1) + b"\x00" + section).ljust(188, b"\xff")

    def _pes(self, pid: int, stream_id: int) -> bytes:
        pts = self.slot * 1800 + 9000
        return (self._header(pid, True, 1) + bytes([0, 0, 1, stream_id, 0, 0, 0x80, 0x80, 5]) + pts_bytes(pts)).ljust(188, b"\x00")

    def _pcr(self, pid: int) -> bytes:
        base = self.slot * 1800
        pcr = bytes([base >> 25 & 0xFF, base >> 17 & 0xFF, base >> 9 & 0xFF, base >> 1 & 0xFF, (base << 7 & 0x80) | 0x7E, 0])
        return (self._header(pid, False, 3) + bytes([7, 0x10]) + pcr).ljust(188, b"\x00")

    def packets(self, *, drop: tuple[str, ...] = (), no_pes: tuple[int, ...] = ()) -> list[bytes]:
        """The next slot. ``drop``: "pat", "pmt" or PIDs (int) that the source leaves out."""
        out: list[bytes] = []
        if self.slot % 5 == 0:
            if "pat" not in drop:
                out.append(self._psi(0, pat({n: p[0] for n, p in self.programs.items()})))
            if "pmt" not in drop:
                for number, (pmt_pid, video, audio) in self.programs.items():
                    streams = [(0x1B, video)] + [(0x0F, a) for a in audio]
                    out.append(self._psi(pmt_pid, pmt(number, video, streams)))
        for _, video, audio in self.programs.values():
            body: list[bytes] = []
            if video not in drop:
                out.append(self._pcr(video))
                if self.slot % 2 == 0 and video not in no_pes:
                    out.append(self._pes(video, 0xE0))
                body = [(self._header(video, False, 1)).ljust(188, b"\x11") for _ in range(self.filler)]
            for pid in audio:
                if pid not in drop and pid not in no_pes:
                    # as in a real multiplex, the PES starts anywhere between two PCRs
                    body.insert((self.slot * 97 + pid) % (len(body) + 1), self._pes(pid, 0xC0))
            out += body
        self.slot += 1
        return out


def lossy(packets: list[bytes], ratio: float, rng: random.Random) -> list[bytes]:
    """Loses packets at random, but never the PCR packets, so every loss falls inside a PCR interval."""
    return [p for p in packets if p[3] >> 4 == 3 or rng.random() >= ratio]
