"""Synthetic transport streams for the cycle 36 bitrate tests (stdlib only, no media).

The mux runs on a slot clock: slot i is sent at i / rate_pps seconds. Every `pcr_every`-th slot carries a PCR on the main PCR
PID; PAT/PMTs take fixed slots (3, 7, 11 ...) every 400 slots; every other slot is given to the PID that `plan(slot)` returns
(None = null packet). `Built.slots[pid]` lists the slots a PID used, so tests can recompute any window from the ground truth.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable, Iterator

from streamscope.analyzer import mpeg_crc32

PCR_PID = 0x1FF
H264, AAC, PRIVATE, SCTE35 = 0x1B, 0x0F, 0x06, 0x86


def _section(table_id: int, ext: int, payload: bytes) -> bytes:
    length = 5 + len(payload) + 4
    body = bytes([table_id, 0xB0 | (length >> 8), length & 0xFF, ext >> 8, ext & 0xFF, 0xC1, 0, 0]) + payload
    return body + mpeg_crc32(body).to_bytes(4, "big")


def pat(programs: list[tuple[int, int]]) -> bytes:
    body = b"".join(bytes([n >> 8, n & 0xFF, 0xE0 | (p >> 8), p & 0xFF]) for n, p in programs)
    return _section(0, 1, body)


def pmt(program: int, pcr_pid: int, streams: list[tuple[int, int]]) -> bytes:
    body = bytes([0xE0 | (pcr_pid >> 8), pcr_pid & 0xFF, 0xF0, 0x00])
    for stream_type, pid in streams:
        body += bytes([stream_type, 0xE0 | (pid >> 8), pid & 0xFF, 0xF0, 0x00])
    return _section(2, program, body)


@dataclass
class Program:
    number: int
    pmt_pid: int
    pcr_pid: int
    streams: list[tuple[int, int]]


@dataclass
class Built:
    packets: list[bytes]
    slots: dict[int, list[int]] = field(default_factory=dict)
    rate_pps: int = 0

    def __iter__(self) -> Iterator[bytes]:
        return iter(self.packets)

    def write(self, path) -> None:
        with open(path, "wb") as handle:
            handle.write(b"".join(self.packets))


def _pcr_field(pcr: int) -> bytes:
    base, ext = divmod(pcr, 300)
    return bytes([(base >> 25) & 0xFF, (base >> 17) & 0xFF, (base >> 9) & 0xFF, (base >> 1) & 0xFF,
                  ((base & 1) << 7) | 0x7E | (ext >> 8), ext & 0xFF])


def build(seconds: float, plan: Callable[[int], int | None], *, programs: list[Program] | None = None, rate_pps: int = 2000,
          pcr_every: int = 20, jumps: tuple[tuple[int, int], ...] = (), with_pcr: bool = True) -> Built:
    """`jumps`: (slot, ticks) pairs; PCRs from `slot` on are shifted by `ticks` (27 MHz) on top of the nominal clock."""
    programs = programs or [Program(1, 0x1000, PCR_PID, [(H264, 0x100), (AAC, 0x101)])]
    psi = [(0, pat([(p.number, p.pmt_pid) for p in programs]))] + [
        (p.pmt_pid, pmt(p.number, p.pcr_pid, p.streams)) for p in programs]
    psi_slots = {3 + 4 * k: item for k, item in enumerate(psi)}
    cc: dict[int, int] = {}
    out = Built([], {}, rate_pps)

    def payload_packet(pid: int, body: bytes, pusi: bool) -> bytes:
        count = cc[pid] = (cc.get(pid, -1) + 1) & 15
        return bytes([0x47, (0x40 if pusi else 0) | (pid >> 8), pid & 0xFF, 0x10 | count]) + body.ljust(184, b"\xff")

    def pcr_packet(pid: int, pcr: int) -> bytes:
        return (bytes([0x47, pid >> 8, pid & 0xFF, 0x20 | (cc.get(pid, 0) & 15), 183, 0x10]) + _pcr_field(pcr)).ljust(188, b"\xff")

    pending = sorted(jumps)
    shift = 0
    for i in range(int(seconds * rate_pps)):
        while pending and i >= pending[0][0]:
            shift += pending.pop(0)[1]
        pcr = (100 * 27_000_000 + i * 27_000_000 // rate_pps + shift) % ((1 << 33) * 300)
        if with_pcr and i % pcr_every == 0:
            pid = programs[0].pcr_pid
            packet = pcr_packet(pid, pcr)
        elif with_pcr and len(programs) > 1 and i % pcr_every == 10 and (i // pcr_every) % 2 == 0:
            pid = programs[1].pcr_pid
            packet = pcr_packet(pid, pcr)
        elif i % 400 in psi_slots:
            pid, section = psi_slots[i % 400]
            packet = payload_packet(pid, b"\x00" + section, True)
        else:
            pid = plan(i)
            if pid is None:
                pid = 0x1FFF
                packet = bytes([0x47, 0x1F, 0xFF, 0x10]) + b"\xff" * 184
            else:
                packet = payload_packet(pid, b"\x55" * 184, False)
        out.packets.append(packet)
        out.slots.setdefault(pid, []).append(i)
    return out
