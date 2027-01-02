from __future__ import annotations

import json
import math
import shutil
import subprocess
import time
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable

from .psi import (PTS_MASK, decode_descriptors, decode_scte35, mpeg_crc32, parse_pat, parse_pmt, parse_sdt, pts_seconds,
                  scte35_summary)
from .bitstreams import Ac3Scanner, Ac4Scanner, Av1Scanner, JpegXsScanner, MpeghScanner, PesAssembler, audio_frames
from .netstats import NetworkStats
from .si_monitor import ALLOWED as SI_ALLOWED, NO_CRC, WRONG_TABLE, SiMonitor
from .pesbuild import join_access_units
from .timing import (DTS_TIMEBASE_LIMIT_S, PCR_DISCONTINUITY_MS, PCR_DVB_INTERVAL_MS, PCR_ISO_MAX_INTERVAL_MS,
                     PCR_MISSING_MIN_SPAN_S, PCR_REPETITION_LIMITS_MS, PES_ROW_CODES, TimingDiagnostics)

__all__ = ["Alarm", "TsAnalyzer", "H264Scanner", "Mpeg2Scanner", "analyze_file", "decode_scte35",
           "iter_ts_packets", "mpeg_crc32", "strip_rtp"]

TS_PACKET_SIZE = 188
PCR_WRAP = (1 << 33) * 300
NULL_PID = 0x1FFF
BITRATE_BUCKETS = 600
BITRATE_TOP_PIDS = 16
BITRATE_KINDS = [("video", "Video"), ("audio", "Audio"), ("data", "Data / subtitles"), ("scte35", "SCTE-35"),
                 ("psi", "PSI/SI"), ("pcr", "PCR-only PIDs"), ("null", "Null (stuffing)"), ("unreferenced", "Unreferenced")]
SI_PIDS = {0x00, 0x01, 0x02, 0x10, 0x11, 0x12, 0x13, 0x14, 0x1FFB}
MAX_SECTIONS_PER_PID = 200
RESERVED_PIDS = {0x00: "PAT", 0x01: "CAT", 0x02: "TSDT", 0x10: "NIT", 0x11: "SDT/BAT", 0x12: "EIT",
                 0x13: "RST", 0x14: "TDT/TOT", 0x1FFB: "ATSC PSIP", NULL_PID: "Null"}

# TR 101 290 checks: name -> (urgency, description); the upper-cased name is the alarm code. The number is the urgency of the
# alarm (1 critical, 2 warning, 3 information), not the TR 101 290 priority: that comes from the code (tr101290.py). The last
# two are outside the standard. SDT_error depends on the input's `psi_profile`; `TsAnalyzer.tr101290()` says which applies.
TR101290 = {
    "TS_sync_loss": (1, "Two or more wrong sync bytes in a row"),
    "Sync_byte_error": (1, "Sync byte is not 0x47"),
    "PAT_error": (1, "PAT missing for more than 0.5 s, table_id other than 0x00 on PID 0, or PID 0 scrambled"),
    "CC_error": (1, "Continuity counter discontinuity (or more than one duplicate packet)"),
    "PMT_error": (1, "PMT of a program missing for more than 0.5 s, or PMT PID scrambled"),
    "PID_error": (1, "PID referenced in PMT carries no packets"),
    "Transport_error": (2, "transport_error_indicator set"),
    "CRC_error": (2, "CRC mismatch in a CAT, PAT, PMT, NIT, EIT, BAT, SDT or TOT section"),
    "PCR_repetition_error": (2, f"PCR interval above {PCR_ISO_MAX_INTERVAL_MS:g} ms"),
    "PCR_discontinuity_error": (2, f"PCR jump (backwards or above {PCR_DISCONTINUITY_MS:g} ms) without "
                                   "discontinuity_indicator"),
    "PCR_accuracy": (2, "PCR accuracy outside ±500 ns (constant-bitrate TS)"),
    "PTS_error": (2, "PTS interval above 700 ms on a video or audio PID"),
    "CAT_error": (2, "CAT missing while packets are scrambled, or another table on PID 1"),
    "NIT_actual_error": (3, "NIT actual missing for more than 10 s, another table on PID 16, or two within 25 ms"),
    "NIT_other_error": (3, "NIT other repeated after more than 10 s"),
    "SI_repetition_error": (3, "SI table repeated later than its DVB limit (ETSI TS 101 211)"),
    "Buffer_error": (2, "Data arrived after its decoding time"),
    "Unreferenced_PID": (3, "PID not referenced by PSI"),
    "SDT_error": (3, "SDT missing for more than 2 s (ATSC profile: only after one was seen), another table on PID 17, "
                     "or two within 25 ms"),
    "SDT_other_error": (3, "SDT other repeated after more than 10 s"),
    "EIT_actual_error": (3, "EIT present or following missing for 2 s, another table on PID 18, or two within 25 ms"),
    "EIT_other_error": (3, "EIT present/following of another stream repeated after more than 10 s"),
    "EIT_PF_error": (3, "Only one of EIT present and following exists"),
    "RST_error": (3, "Another table on PID 19, or two RST within 25 ms"),
    "TDT_error": (3, "TDT missing for more than 30 s, another table on PID 20, or two within 25 ms"),
    "Data_delay_error": (3, "Data waits too long before its decoding time (estimate)"),
    "PCR_interval_40ms": (2, f"PCR interval above {PCR_DVB_INTERVAL_MS:g} ms (reported because this input asks for it)"),
    "Table_CRC_error": (2, "CRC mismatch in an SCTE-35 or ATSC table section"),
}
# timing diagnostics that are TR 101 290 3.3 and 3.10 (and 2.4 of a file)
TIMING_ERRORS = {"BUFFER_UNDERFLOW": "Buffer_error", "BUFFER_OVERFLOW_RISK": "Data_delay_error", "PCR_ACCURACY": "PCR_accuracy"}
CRC_TABLES = frozenset({0x00, 0x01, 0x02, 0x40, 0x41, 0x42, 0x46, 0x4A, 0x73, *range(0x4E, 0x70)})
NO_PCR_AFTER_S = 1.0          # a live input without a main PCR this long is judged on arrival time
# PSI profile of an input: "atsc" (default; an SDT that never appears is not an error) or "dvb" (SDT is mandatory).
PSI_PROFILES = ("atsc", "dvb")
DEFAULT_PSI_PROFILE = "atsc"
# PIDs whose PES must repeat (PTS_error, live PID_error); subtitles, teletext, private data and SCTE-35 are sporadic.
TIMED_KINDS = ("video", "audio")
PTS_LIMIT_S = 0.7
# Recovery of the analysis clock: this many undamaged PCR steps that agree within this share replace a different value.
PCR_RECOVERY_STEPS = 3
PCR_RECOVERY_SPREAD = 0.2
# Live PID_error: a PMT-referenced video/audio PID without packets for longer than this (cycle 23, Q5).
PID_TIMEOUT_S = 1.0
# Longest gap the analysis clock bridges with the packet-position estimate after a PCR jump.
MAX_BRIDGE_S = 10.0


@dataclass
class Alarm:
    priority: int
    code: str
    message: str
    pid: int | None = None
    value: float | int | None = None
    timestamp: float = field(default_factory=time.time)


class SectionAssembler:
    def __init__(self) -> None:
        self.buffers: dict[int, bytearray] = defaultdict(bytearray)

    def feed(self, pid: int, payload: bytes, payload_start: bool) -> list[bytes]:
        completed: list[bytes] = []
        if not payload:
            return completed
        if payload_start:
            pointer = payload[0]
            if pointer and self.buffers[pid]:
                self.buffers[pid].extend(payload[1:1 + pointer])
                completed.extend(self._take(pid))
            self.buffers[pid] = bytearray(payload[1 + pointer:])
        elif self.buffers[pid]:
            self.buffers[pid].extend(payload)
        completed.extend(self._take(pid))
        return completed

    def _take(self, pid: int) -> list[bytes]:
        result: list[bytes] = []
        buf = self.buffers[pid]
        while len(buf) >= 3 and buf[0] != 0xFF:
            size = 3 + (((buf[1] & 0x0F) << 8) | buf[2])
            if len(buf) < size:
                break
            result.append(bytes(buf[:size]))
            del buf[:size]
        if buf and buf[0] == 0xFF:
            buf.clear()
        return result


class TsAligner:
    """Re-frames a byte stream (pipe, SRT, TCP) into whole 188-byte TS packets.

    Reads from a stream have arbitrary lengths, so packet boundaries must be tracked across reads.
    Sync is (re)acquired only where three consecutive packets start with 0x47.
    """

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.locked = False
        self.resyncs = 0
        self.skipped_bytes = 0

    def reset(self) -> None:
        self.buffer.clear()
        self.locked = False

    def feed(self, data: bytes) -> bytes:
        buf = self.buffer
        buf.extend(data)
        out = bytearray()
        pos = 0
        while True:
            if not self.locked:
                start = self._find_sync(buf, pos)
                if start < 0:
                    keep = max(pos, len(buf) - 2 * TS_PACKET_SIZE)
                    self.skipped_bytes += keep - pos
                    pos = keep
                    break
                self.skipped_bytes += start - pos
                pos, self.locked = start, True
            whole = (len(buf) - pos) // TS_PACKET_SIZE * TS_PACKET_SIZE
            if not whole:
                break
            syncs = bytes(buf[pos:pos + whole:TS_PACKET_SIZE])
            bad = len(syncs) - len(syncs.lstrip(b"\x47"))
            if bad == len(syncs):
                out += buf[pos:pos + whole]
                pos += whole
                break
            out += buf[pos:pos + bad * TS_PACKET_SIZE]
            pos += bad * TS_PACKET_SIZE + 1
            self.locked = False
            self.resyncs += 1
        del buf[:pos]
        return bytes(out)

    @staticmethod
    def _find_sync(buf: bytearray, pos: int) -> int:
        while True:
            index = buf.find(b"\x47", pos)
            if index < 0 or index + 2 * TS_PACKET_SIZE >= len(buf):
                return -1
            if buf[index + TS_PACKET_SIZE] == 0x47 and buf[index + 2 * TS_PACKET_SIZE] == 0x47:
                return index
            pos = index + 1


class SrtDeframer:
    """Splits an SRT byte stream into units the analyzer understands.

    SRT carries either plain TS or RTP/TS (a 12+ byte RTP header before each group of up to 7 TS packets).
    FFmpeg hands over a byte stream without message boundaries, so the framing is detected from the data.
    """

    MAX_TS_PER_RTP = 7

    def __init__(self) -> None:
        self.aligner = TsAligner()
        self.buffer = bytearray()
        self.mode: str | None = None
        self.rtp_resyncs = 0

    @property
    def resyncs(self) -> int:
        return self.aligner.resyncs + self.rtp_resyncs

    def reset(self) -> None:
        self.aligner.reset()
        self.buffer.clear()
        self.mode = None

    @staticmethod
    def _rtp_at(buf: bytearray, pos: int) -> int:
        """Payload offset if an RTP/TS header starts at pos and two TS packets follow it, else 0."""
        if len(buf) - pos < 12 or buf[pos] >> 6 != 2 or buf[pos + 1] & 0x7F != 33:
            return 0
        offset = 12 + (buf[pos] & 0x0F) * 4
        if buf[pos] & 0x10:
            if len(buf) - pos < offset + 4:
                return 0
            offset += 4 + int.from_bytes(buf[pos + offset + 2:pos + offset + 4], "big") * 4
        end = pos + offset
        if end + TS_PACKET_SIZE >= len(buf) or buf[end] != 0x47 or buf[end + TS_PACKET_SIZE] != 0x47:
            return 0
        return offset

    def _detect(self) -> None:
        buf = self.buffer
        if len(buf) < 4 * 1328:
            return
        for pos in range(min(len(buf) - 1328, 1400)):
            offset = self._rtp_at(buf, pos)
            if offset and self._rtp_at(buf, pos + offset + self.MAX_TS_PER_RTP * TS_PACKET_SIZE):
                self.mode = "rtp"
                return
        self.mode = "ts"

    def feed(self, data: bytes) -> list[bytes]:
        if self.mode is None:
            self.buffer.extend(data)
            self._detect()
            if self.mode is None:
                return []
            data, self.buffer = bytes(self.buffer), bytearray()
        if self.mode == "ts":
            out = self.aligner.feed(data)
            return [out] if out else []
        return self._rtp(data)

    def _rtp(self, data: bytes) -> list[bytes]:
        buf = self.buffer
        buf.extend(data)
        out: list[bytes] = []
        pos = 0
        while len(buf) - pos >= 12:
            offset = self._rtp_at(buf, pos)
            if not offset:
                if len(buf) - pos < 12 + 2 * TS_PACKET_SIZE + 64:
                    break  # header may still be incomplete
                start = next((p for p in range(pos + 1, len(buf) - 12) if self._rtp_at(buf, p)), -1)
                self.rtp_resyncs += 1
                if start < 0:
                    pos = max(pos, len(buf) - (12 + 2 * TS_PACKET_SIZE + 64))
                    break
                pos = start
                continue
            end, count = pos + offset, 0
            while count < self.MAX_TS_PER_RTP and end + TS_PACKET_SIZE <= len(buf) and buf[end] == 0x47:
                end += TS_PACKET_SIZE
                count += 1
            # A datagram ends after 7 packets or where the next RTP header starts; otherwise wait for more data.
            if count < self.MAX_TS_PER_RTP and not self._rtp_at(buf, end) and len(buf) - end < 12 + 2 * TS_PACKET_SIZE + 64:
                break
            out.append(bytes(buf[pos:end]))
            pos = end
        del buf[:pos]
        return out


class TsAnalyzer:
    def __init__(self, keep_history: bool = False, network: bool = False,
                 pcr_repetition_limit_ms: float = PCR_DVB_INTERVAL_MS, psi_profile: str = DEFAULT_PSI_PROFILE) -> None:
        if pcr_repetition_limit_ms not in PCR_REPETITION_LIMITS_MS:
            raise ValueError(f"PCR repetition limit must be one of {PCR_REPETITION_LIMITS_MS} ms")
        if psi_profile not in PSI_PROFILES:
            raise ValueError(f"PSI profile must be one of {PSI_PROFILES}")
        self.started = time.time()
        self.keep_history = keep_history
        self.pcr_repetition_limit_ms = float(pcr_repetition_limit_ms)
        self.psi_profile = psi_profile
        self.timing = TimingDiagnostics()
        self.timing.on_record = self._on_timing
        self.si = SiMonitor(self)
        # Few attributes on purpose: past CPython's instance-dictionary size every attribute read of the packet loop gets
        # slower (about 5 %). The state of the table checks, sync (1.1/1.2), 1.6 of a file and 3.3/3.10 lives on `self.si`.
        self._pcr_wall = 0.0
        # CAT, CA descriptor and ATSC MGT PIDs: referenced, although no PMT lists them as a stream
        self.extra_pids: set[int] = set()
        # Analysis clock (s): follows the main PCR but is re-based across PCR jumps (flagged or not), so PSI and PTS
        # repetition checks never see a playout loop or splice as a missing table. stream_time() keeps raw positions.
        self.clock_s: float | None = None
        self.clock_index = 0
        self.cc_dups: dict[int, int] = {}
        # Wall clock of the datagram being fed (live inputs) and the last wall time each PID carried a packet.
        self.wall = 0.0
        self.pid_seen_at: dict[int, float] = {}
        # PID silences longer than pid_timeout_s that ended before pid_presence() looked (start, end), and the last
        # silence of the whole TS (that is NO_SIGNAL, so PID silences inside it do not count).
        self.pid_timeout_s = PID_TIMEOUT_S
        self.pid_gaps: dict[int, tuple[float, float]] = {}
        self.ts_gap: tuple[float, float] | None = None
        self.pid_listed_at: dict[int, float] = {}
        self.pid_first_wall: dict[int, float] = {}
        self.net = NetworkStats() if network else None
        self.arrival: float | None = None
        self.video_steps: dict[int, list[tuple[int, float | None, int]]] = defaultdict(list)
        self.cc_missing = 0
        self.raw_sections: dict[tuple[int, bytes], dict[str, Any]] = {}
        self.raw_per_pid: Counter[int] = Counter()
        self.packets = 0
        self.bytes = 0
        self.sync_errors = 0
        self.tei_errors = 0
        self.cc_errors: Counter[int] = Counter()
        self.pid_packets: Counter[int] = Counter()
        self.pid_scrambled: Counter[int] = Counter()
        self.pid_first: dict[int, int] = {}
        self.last_cc: dict[int, int] = {}
        self.pat: dict[str, Any] | None = None
        self.pmts: dict[int, dict[str, Any]] = {}
        # 2.4.0, live receivers only: looks at the start of every picture (service_info.Pictures)
        self.pictures: Any = None
        self.pmt_pids: dict[int, int] = {}
        self.sdt: dict[str, Any] | None = None
        self.table_versions: list[dict[str, Any]] = []
        self.streams: dict[int, dict[str, Any]] = {}
        self.pcr_pid: int | None = None
        self.last_pcr: dict[int, int] = {}
        self.first_pcr: tuple[int, int] | None = None
        self.last_main_pcr: tuple[int, int] | None = None
        self.pcr_per_packet = 0.0
        # Loss counters at the last main PCR, and the recent undamaged PCR steps that disagreed with `pcr_per_packet`
        self._pcr_loss_mark = (0, 0, 0)
        self._pcr_recovery: deque[float] = deque(maxlen=PCR_RECOVERY_STEPS)
        # Valid PAT and PMT sections parsed so far: the monitor asks whether one arrived in the last second
        self.pat_sections = 0
        self.pmt_sections = 0
        self.pcr_count = 0
        self.pcr_interval_max_ms = 0.0
        self.pcr_over_40ms = 0
        self.recent_pcr_intervals: deque[float] = deque(maxlen=200)
        self.pcr_samples: list[tuple[int, int]] = []
        self.pcr_samples_by_pid: dict[int, list[tuple[int, int]]] = defaultdict(list)   # offline: every PCR PID
        self.row_codes: dict[tuple[int, int], list[str]] = defaultdict(list)           # offline: (pid, PUSI packet) -> codes
        self._clocks: dict[int | None, StcClock | None] = {}
        self.pes_records: dict[int, list[list[Any]]] = defaultdict(list)
        self.pes_open: dict[int, list[Any]] = {}
        self._pcr_error_cache: list[tuple[int, int, float]] | None = None
        # Offline: 1 s bitrate windows delimited by main-PCR packets. marks[k] = (packet index, PCR, kind) with kind 0 =
        # first PCR, 1 = a window of >= 1 s closed here, 2 = a window cut short by a PCR discontinuity (or the capture end);
        # window k-1..k holds the packets (marks[k-1].index, marks[k].index]. _win_cum[pid][k] = packets of pid up to mark k.
        self._win_marks: list[tuple[int, int, int]] = []
        self._win_cum: dict[int, array] = {}
        self._win_cache: tuple[int, list[tuple[int, float, dict[int, int]]]] | None = None
        self.pes: dict[int, dict[str, Any]] = defaultdict(lambda: {
            "count": 0, "last_pts": None, "last_dts": None, "pts_steps": Counter(), "dts_non_increasing": 0,
            "dts_pcr_min_s": None, "dts_pcr_max_s": None, "first_pts": None, "last_pts_at": None, "max_pts_gap_s": 0.0,
        })
        self.scte35: list[dict[str, Any]] = []
        self.alarms: list[Alarm] = []
        self.sections = SectionAssembler()
        self.errors: Counter[str] = Counter()
        self.error_pids: dict[str, Counter[int]] = defaultdict(Counter)
        self.error_first: dict[str, float] = {}
        # "PAT", "SDT" and ("PMT", program_number) -> analysis-clock time last seen
        self.table_seen: dict[Any, float] = {}
        self.rtp_packets = 0
        self.rtp_loss = 0
        self.rtp_duplicates = 0
        self.rtp_reordered = 0
        self.rtp_source_changes = 0
        self.rtcp_packets = 0
        self.last_rtp_seq: int | None = None
        self.last_rtp_ssrc: int | None = None

    # ------------------------------------------------------------ input
    def feed_datagram(self, data: bytes, arrival: float | None = None) -> None:
        # RTCP (packet types 200-207) often shares the RTP port pair; it carries no TS.
        if len(data) >= 8 and data[0] >> 6 == 2 and 200 <= data[1] <= 207 and data[0] != 0x47:
            self.rtcp_packets += 1
            return
        rtp_payload = strip_rtp(data)
        if rtp_payload is not None:
            seq = int.from_bytes(data[2:4], "big")
            ssrc = int.from_bytes(data[8:12], "big")
            if self.last_rtp_ssrc is not None and ssrc != self.last_rtp_ssrc:
                self.rtp_source_changes += 1
                self.last_rtp_seq = seq
            elif self.last_rtp_seq is None:
                self.last_rtp_seq = seq
            else:
                gap = (seq - self.last_rtp_seq) & 0xFFFF
                if gap == 0:
                    self.rtp_duplicates += 1
                elif gap < 0x8000:
                    self.rtp_loss += gap - 1
                    self.last_rtp_seq = seq
                else:
                    self.rtp_reordered += 1
            self.last_rtp_ssrc = ssrc
            self.rtp_packets += 1
            if self.net and arrival is not None:
                self.net.on_rtp(arrival, int.from_bytes(data[4:8], "big"))
            data = rtp_payload
        self.arrival = arrival
        wall = arrival if arrival is not None else time.time()
        if self.wall and wall - self.wall > self.pid_timeout_s:
            self.ts_gap = (self.wall, wall)
            self._tables_unjudged()
        if not self._pcr_wall:
            self._pcr_wall = wall
        self.wall = wall
        if self.net and arrival is not None:
            self.net.on_datagram(arrival, len(data))
        offset = data.find(b"\x47")
        if offset and len(data) >= 2 * TS_PACKET_SIZE and not len(data) % TS_PACKET_SIZE and data[TS_PACKET_SIZE] == 0x47:
            offset = 0                  # only the first sync byte is wrong: the packets are still where they belong
        if offset < 0:
            self._error("TS_sync_loss")
            self.sync_errors += 1
            return
        for pos in range(offset, len(data) - 187, TS_PACKET_SIZE):
            self.feed_packet(data[pos:pos + TS_PACKET_SIZE])
        if wall - self._pcr_wall > NO_PCR_AFTER_S and wall - self.si.checked >= 0.1:
            self.si.checked = wall
            self._check_repetition()

    def feed_packet(self, packet: bytes) -> None:
        self.bytes += len(packet)
        if len(packet) != TS_PACKET_SIZE or packet[0] != 0x47:
            self.sync_errors += 1
            self._bad_sync()
            return
        index = self.packets
        self.packets += 1
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        if packet[1] & 0x80:
            # The header may be corrupt, so PID, CC, PCR and payload of this packet are not trusted (TR 101 290 2.2).
            self.tei_errors += 1
            self._error("Transport_error", pid)
            return
        self.pid_packets[pid] += 1
        if pid not in self.pid_first:
            self.pid_first[pid] = index
            self.pid_first_wall[pid] = self.wall
        else:
            previous = self.pid_seen_at[pid]
            if self.wall - previous > self.pid_timeout_s:
                self.pid_gaps[pid] = (previous, self.wall)
        self.pid_seen_at[pid] = self.wall
        if packet[3] & 0xC0:
            self.pid_scrambled[pid] += 1
            if pid == 0:
                self._error("PAT_error", 0)
            elif pid in self.pmt_pids:
                self._error("PMT_error", pid)
        afc = (packet[3] >> 4) & 3
        cc = packet[3] & 0x0F
        payload_present = bool(afc & 1)
        has_af = afc & 2 and packet[4] > 0
        discontinuity = bool(has_af and packet[5] & 0x80)
        if payload_present and pid != NULL_PID:
            last = self.last_cc.get(pid)
            if last is not None and not discontinuity:
                if cc == last:
                    # ISO/IEC 13818-1 allows one duplicate packet; a second one in a row is a CC error.
                    dups = self.cc_dups[pid] = self.cc_dups.get(pid, 0) + 1
                    if dups > 1:
                        self.cc_errors[pid] += 1
                        self._error("CC_error", pid)
                else:
                    self.cc_dups[pid] = 0
                    if cc != ((last + 1) & 0x0F):
                        self.cc_errors[pid] += 1
                        self.cc_missing += (cc - last - 1) & 0x0F
                        self._error("CC_error", pid)
            else:
                self.cc_dups[pid] = 0
            self.last_cc[pid] = cc
        if has_af and packet[4] >= 7 and packet[5] & 0x10:
            self._pcr(pid, index, packet, discontinuity)
        if not payload_present:
            return
        offset = 4 + (packet[4] + 1 if afc & 2 else 0)
        if offset >= TS_PACKET_SIZE:
            return
        payload = packet[offset:]
        payload_start = bool(packet[1] & 0x40)
        if pid in self.streams:
            if self.pictures is not None and (payload_start or pid in self.pictures.open) and self.streams[pid]["kind"] == "video":
                self.pictures.packet(pid, self.streams[pid].get("codec"), payload, payload_start)
            if self.keep_history and self.streams[pid]["kind"] != "scte35":
                self._es_presence(pid)
                self._pes_bytes(pid, index, len(payload), payload_start, packet[5] if has_af else 0)
            if payload_start and payload[:3] == b"\x00\x00\x01" and len(payload) >= 14:
                self._pes(pid, payload)
            if self.streams[pid]["kind"] != "scte35":
                return
        if pid in SI_PIDS or pid in self.pmt_pids or pid in self.streams:
            for section in self.sections.feed(pid, payload, payload_start):
                if self.keep_history:
                    self._keep_section(pid, section, index)
                self._section(pid, section, index)

    # ------------------------------------------------------------ clocks
    def stream_time(self) -> float | None:
        if not self.first_pcr or not self.last_main_pcr:
            return None
        since = max(self.packets - 1 - self.last_main_pcr[0], 0) * self.pcr_per_packet
        return (((self.last_main_pcr[1] - self.first_pcr[1]) % PCR_WRAP) + since) / 27_000_000

    def current_pcr(self) -> float | None:
        if not self.last_main_pcr:
            return None
        return self.last_main_pcr[1] + max(self.packets - 1 - self.last_main_pcr[0], 0) * self.pcr_per_packet

    def analysis_time(self) -> float | None:
        """Seconds on the analysis clock: PCR time since the first PCR, re-based across PCR jumps (see `_pcr`)."""
        if self.clock_s is None:
            return None
        return self.clock_s + max(self.packets - 1 - self.clock_index, 0) * self.pcr_per_packet / 27_000_000

    def reconnected(self) -> None:
        """The input was re-established: nothing measured across the gap is a stream error, and the clock is learnt anew."""
        self.last_cc.clear()
        self.last_rtp_seq = None        # RTP inside SRT/RIST: the outage is not RTP loss either
        self.last_pcr.clear()
        self.pcr_per_packet = 0.0
        self.last_main_pcr = None
        self._pcr_recovery.clear()
        self._tables_unjudged()
        if self.pictures is not None:
            self.pictures.reset()
        for stats in self.pes.values():
            stats["last_pts_at"] = None

    def _update_packet_time(self, step: int, packets: int, gap_like: bool, discontinuity: bool) -> None:
        """`pcr_per_packet` from the step between two main PCRs `packets` apart.

        An interval with CC, RTP or sync loss holds fewer packets than were sent, so it must not change the value: it
        would ratchet up until no good step passes the 50 % window any more, and PTS_error would then fire for ever. A
        value that is wrong anyway is replaced once three undamaged steps agree with each other but not with it."""
        mark = (self.errors.get("CC_error", 0), self.rtp_loss, self.sync_errors)
        damaged, self._pcr_loss_mark = mark != self._pcr_loss_mark, mark
        if damaged or discontinuity:
            self._pcr_recovery.clear()
            return
        if gap_like:
            self.pcr_per_packet = step / packets
            self._pcr_recovery.clear()
            return
        if not 0 < step <= PCR_DISCONTINUITY_MS * 27_000:
            self._pcr_recovery.clear()
            return
        self._pcr_recovery.append(step / packets)
        if len(self._pcr_recovery) == PCR_RECOVERY_STEPS:
            low, high = min(self._pcr_recovery), max(self._pcr_recovery)
            mean = sum(self._pcr_recovery) / PCR_RECOVERY_STEPS
            if high <= low * (1 + PCR_RECOVERY_SPREAD) and abs(mean - self.pcr_per_packet) > self.pcr_per_packet * PCR_RECOVERY_SPREAD:
                self.pcr_per_packet = mean
                self._pcr_recovery.clear()

    def _pcr(self, pid: int, index: int, packet: bytes, discontinuity: bool) -> None:
        raw = packet[6:12]
        pcr = ((raw[0] << 25) | (raw[1] << 17) | (raw[2] << 9) | (raw[3] << 1) | (raw[4] >> 7)) * 300 + ((raw[4] & 1) << 8) + raw[5]
        main = self.pcr_pid is None or pid == self.pcr_pid
        if self.keep_history:
            self.pcr_samples_by_pid[pid].append((index, pcr))
        step = estimate = None  # 27 MHz ticks: PCR value step, and the elapsed time expected from the packet position
        gap_like = False
        if main and self.last_main_pcr and index > self.last_main_pcr[0]:
            step = (pcr - self.last_main_pcr[1]) % PCR_WRAP
            if self.pcr_per_packet:
                estimate = (index - self.last_main_pcr[0]) * self.pcr_per_packet
            # A step that matches the packet position is a real gap between PCRs; one that does not is a clock jump.
            gap_like = step < 27_000_000 and (estimate is None or abs(step - estimate) <= step / 2)
        if pid in self.last_pcr and not discontinuity:
            ticks = (pcr - self.last_pcr[pid]) % PCR_WRAP
            interval = (ticks - PCR_WRAP if ticks > PCR_WRAP // 2 else ticks) / 27_000
            if interval < 0 or interval > PCR_DISCONTINUITY_MS:
                # TR 101 290 2.3b: a step outside 0..100 ms without discontinuity_indicator.
                self._error("PCR_discontinuity_error", pid)
                self.timing.record("PCR_DISCONTINUITY", pid, index, self.stream_time(), interval)
                if main and gap_like and interval > 0:  # PCRs really were that far apart: also a repetition error
                    self.pcr_interval_max_ms = max(self.pcr_interval_max_ms, interval)
                    self.pcr_over_40ms += 1
                    self.timing.record("PCR_REPETITION", pid, index, self.stream_time(), interval)
                    self._error("PCR_repetition_error", pid)
            else:
                self.recent_pcr_intervals.append(interval)
                self.pcr_interval_max_ms = max(self.pcr_interval_max_ms, interval)
                if interval > PCR_DVB_INTERVAL_MS:
                    self.pcr_over_40ms += 1
                # TR 101 290 2.3a is 100 ms (above it: the branch before). 40 to 100 ms is outside the standard: it is
                # always in the timing table and an alarm only when the input's limit is 40 ms.
                if interval > PCR_DVB_INTERVAL_MS:
                    self.timing.record("PCR_INTERVAL_40MS", pid, index, self.stream_time(), interval)
                    if interval > self.pcr_repetition_limit_ms:
                        self._error("PCR_interval_40ms", pid)
        self.last_pcr[pid] = pcr
        if main:
            self.pcr_count += 1
            self._pcr_wall = self.wall
            if self.net and self.arrival is not None:
                self.net.on_pcr(self.arrival, pcr, index)
            if step is not None:
                if step <= PCR_DISCONTINUITY_MS * 27_000 or (gap_like and not discontinuity):
                    advance = step
                else:
                    # Clock jump (playout loop, splice, re-stamp), flagged or not: bridge it with the elapsed time
                    # expected from the packet position so PAT/PMT/SDT/PTS ages do not jump with the PCR.
                    advance = min(estimate or 0.0, MAX_BRIDGE_S * 27_000_000)
                self.clock_s = (self.clock_s or 0.0) + advance / 27_000_000
                self._update_packet_time(step, index - self.last_main_pcr[0], gap_like, discontinuity)
            elif self.clock_s is None:
                self.clock_s = 0.0
            self.clock_index = index
            self.last_main_pcr = (index, pcr)
            if self.first_pcr is None:
                self.first_pcr = (index, pcr)
            if self.keep_history:
                self.pcr_samples.append((index, pcr))
                self._window_mark(index, pcr, step)
            self._check_repetition()

    def _window_mark(self, index: int, pcr: int, step: int | None, final: bool = False) -> None:
        marks = self._win_marks
        if not marks:
            if not final:
                self._win_snapshot(index, pcr, 0)
            return
        if final:
            if index > marks[-1][0]:
                self._win_snapshot(index, marks[-1][1], 2)
            return
        if step is None:
            return
        if step == 0 or step > 27_000_000:   # same split as _pcr_segments: windows never span a splice or loop
            self._win_snapshot(index, pcr, 2)
        elif (pcr - marks[-1][1]) % PCR_WRAP >= 27_000_000:
            self._win_snapshot(index, pcr, 1)

    def _win_snapshot(self, index: int, pcr: int, kind: int) -> None:
        count = len(self._win_marks)
        cum = self._win_cum
        for pid, packets in self.pid_packets.items():
            series = cum.get(pid)
            if series is None:
                series = cum[pid] = array("Q", bytes(8 * count))
            series.append(packets)
        self._win_marks.append((index, pcr, kind))

    def _windows(self) -> list[tuple[int, float, dict[int, int]]]:
        """Complete 1 s windows: (first packet index, seconds on the PCR clock, packets per PID); absent PIDs are omitted."""
        marks = self._win_marks
        if self._win_cache and self._win_cache[0] == len(marks):
            return self._win_cache[1]
        windows = []
        for k in range(1, len(marks)):
            if marks[k][2] != 1:
                continue
            counts = {}
            for pid, series in self._win_cum.items():
                delta = series[k] - series[k - 1]
                if delta:
                    counts[pid] = delta
            windows.append((marks[k - 1][0], ((marks[k][1] - marks[k - 1][1]) % PCR_WRAP) / 27_000_000, counts))
        self._win_cache = (len(marks), windows)
        return windows

    def si_time(self) -> float | None:
        """The clock the table checks run on: analysis time; for a live input without a main PCR for a second, arrival
        time. It never jumps when the one takes over from the other."""
        clock = self.analysis_time()
        if self.wall and self.wall - self._pcr_wall > NO_PCR_AFTER_S:
            if self.si.arrival is None:
                self.si.arrival = (self.wall, self.si.last)
            self.si.last = self.si.arrival[1] + self.wall - self.si.arrival[0]
            return self.si.last
        if clock is None:
            return None
        if self.si.arrival is not None:
            self.si.arrival, self.si.offset = None, self.si.last - clock
        self.si.last = clock + self.si.offset
        return self.si.last

    def _tables_unjudged(self) -> None:
        """A gap of the whole stream or a new connection: no table is late because of it."""
        now = self.si.last
        clock = self.analysis_time()
        if clock is not None:
            self.si.offset = now - clock
        self.si.arrival = None
        for key in self.table_seen:
            self.table_seen[key] = now
        self.si.reset()
        self._pcr_wall = 0.0

    def _check_repetition(self) -> None:
        now = self.si_time()
        if now is None:
            return
        self.si.tick(now)
        checks: list[tuple[Any, float, str, int | None]] = [("PAT", 0.5, "PAT_error", 0)]
        # TR 101 290 1.5: every program listed in the PAT needs its own PMT (A7).
        checks += [(("PMT", number), 0.5, "PMT_error", pmt_pid) for pmt_pid, number in self.pmt_pids.items()]
        checks.append(("SDT", 2.0, "SDT_error", 0x11))
        for key, limit, code, pid in checks:
            seen = self.table_seen.get(key)
            if seen is None:
                # Never seen: PAT after 0.5 s; a PMT 0.5 s after its program appeared in the PAT (_section sets the start);
                # an SDT only in the DVB profile (ATSC carries no SDT).
                if (key == "SDT" and self.psi_profile != "dvb") or now < limit:
                    continue
                self.table_seen[key] = now
                self._error(code, pid)
            elif now - seen > limit:
                self.table_seen[key] = now
                self._error(code, pid)

    # ------------------------------------------------------------ PSI
    def _keep_section(self, pid: int, section: bytes, index: int) -> None:
        if len(section) < 3:
            return
        key = (pid, section)
        item = self.raw_sections.get(key)
        if item:
            item["count"] += 1
            item["last_packet"] = index
            return
        if self.raw_per_pid[pid] >= MAX_SECTIONS_PER_PID:
            return
        self.raw_per_pid[pid] += 1
        long_form = bool(section[1] & 0x80) and len(section) >= 12
        self.raw_sections[key] = {
            "pid": pid, "table_id": section[0], "long": long_form, "length": len(section),
            "table_id_ext": int.from_bytes(section[3:5], "big") if long_form else None,
            "version": (section[5] >> 1) & 0x1F if long_form else None,
            "current": bool(section[5] & 1) if long_form else None,
            "section_number": section[6] if long_form else None,
            "last_section_number": section[7] if long_form else None,
            "crc_ok": mpeg_crc32(section) == 0 if long_form or section[0] == 0xFC else None,
            "first_packet": index, "last_packet": index, "count": 1,
            "stream_time_s": self.stream_time(), "hex": section.hex(),
        }

    def section_list(self) -> list[dict[str, Any]]:
        return sorted(self.raw_sections.values(), key=lambda s: (s["pid"], s["table_id"], s["table_id_ext"] or 0,
                                                                   s["version"] or 0, s["section_number"] or 0, s["first_packet"]))

    def _section(self, pid: int, section: bytes, index: int) -> None:
        table_id = section[0]
        if pid in SI_ALLOWED:
            if table_id not in SI_ALLOWED[pid]:
                self._error(WRONG_TABLE[pid], pid)
                return
        elif pid == 0 and table_id != 0x00 and len(section) >= 8:
            self._error("PAT_error", 0)  # TR 101 290 1.3: only table_id 0x00 may occur on PID 0
            return
        short = pid in SI_ALLOWED and table_id in NO_CRC     # TDT, RST and stuffing have no CRC
        if not short:
            if len(section) < 8 and table_id != 0xFC:
                return
            if table_id != 0xFC and mpeg_crc32(section) != 0:
                if table_id in CRC_TABLES and pid != 0x1FFB:
                    self._error("CRC_error", pid)
                elif pid == 0x1FFB or section[1] & 0x80:
                    self._error("Table_CRC_error", pid)
                return
        now = self.si_time() or 0.0
        if pid in SI_ALLOWED:
            self.si.section(pid, section, now, self.clock_s is not None and self.si.arrival is None)
            if pid == 0x01:
                self.extra_pids |= _ca_pids(decode_descriptors(section[8:-4]))
        elif pid == 0x1FFB and table_id == 0xC7:
            self.extra_pids |= _mgt_pids(section)
        if pid == 0:
            pat = parse_pat(section)
            self.pat_sections += 1
            self.table_seen["PAT"] = now
            if not self.pat or self.pat["version"] != pat["version"]:
                self._version("PAT", None, pat["version"], index)
            self.pat = pat
            self.pmt_pids = {p["pid"]: p["program_number"] for p in pat["programs"] if p["program_number"]}
            listed = set(self.pmt_pids.values())
            for key in [k for k in self.table_seen if isinstance(k, tuple) and k[1] not in listed]:
                del self.table_seen[key]
            for number in listed:
                self.table_seen.setdefault(("PMT", number), now)  # the 0.5 s for a new program start now
        elif pid in self.pmt_pids and table_id == 0x02:
            pmt = parse_pmt(section)
            pmt["pmt_pid"] = pid
            number = pmt["program_number"]
            self.pmt_sections += 1
            self.table_seen[("PMT", number)] = now
            if number not in self.pmts or self.pmts[number]["version"] != pmt["version"]:
                self._version("PMT", number, pmt["version"], index)
            self.pmts[number] = pmt
            self.extra_pids |= _ca_pids(pmt["program_descriptors"])
            for stream in pmt["streams"]:
                self.extra_pids |= _ca_pids(stream["descriptors"])
            if self.pcr_pid is None:
                self.pcr_pid = pmt["pcr_pid"]
            for stream in pmt["streams"]:
                self.streams[stream["pid"]] = {**stream, "program_number": number}
                self.pid_listed_at.setdefault(stream["pid"], self.wall)
        elif pid == 0x11 and table_id == 0x42:
            sdt = parse_sdt(section)
            self.table_seen["SDT"] = now
            if not self.sdt or self.sdt["version"] != sdt["version"]:
                self._version("SDT", None, sdt["version"], index)
            self.sdt = sdt
        elif table_id == 0xFC and self.streams.get(pid, {}).get("kind") == "scte35":
            self._scte35(pid, section, index)

    def _version(self, table: str, program: int | None, version: int, index: int) -> None:
        self.table_versions.append({"table": table, "program_number": program, "version": version,
                                    "packet": index, "stream_time_s": self.stream_time()})

    def _scte35(self, pid: int, section: bytes, index: int) -> None:
        try:
            event = decode_scte35(section)
        except ValueError as exc:
            self.alarms.append(Alarm(2, "SCTE35_DECODE", str(exc), pid))
            return
        if not event["crc_ok"]:
            self._error("Table_CRC_error", pid)
        program = self.streams[pid].get("program_number")
        video_pts = next((self.pes[s]["last_pts"] for s, info in self.streams.items()
                          if info["kind"] == "video" and info.get("program_number") == program
                          and self.pes[s]["last_pts"] is not None), None)
        event.update({"pid": pid, "program_number": program, "packet": index, "byte_offset": index * TS_PACKET_SIZE,
                      "stream_time_s": self.stream_time(), "timestamp": time.time(),
                      "video_pts_at_arrival": video_pts, "video_pts_at_arrival_s": pts_seconds(video_pts)})
        summary = scte35_summary(event)
        if summary["pts_time"] is not None and video_pts is not None:
            preroll = (summary["pts_time"] - video_pts) & PTS_MASK
            if preroll > 1 << 32:
                preroll -= 1 << 33
            summary["preroll_s"] = round(preroll / 90000, 3)
        event["summary"] = summary
        self.scte35.append(event)

    # ------------------------------------------------------------ PES
    def _row_code(self, code: str, pid: int | None, packet: int) -> None:
        if code in PES_ROW_CODES and pid is not None:
            self.row_codes[(pid, packet)].append(code)

    def _pes_bytes(self, pid: int, index: int, size: int, start: bool, af_flags: int = 0) -> None:
        # [first packet, last packet, TS payload bytes, PTS, coded DTS or None, flags, PES header bytes, TS packets];
        # one record per PES packet. flags: 1 random_access_indicator, 2 discontinuity_indicator, 4 data_alignment_indicator,
        # 16 PES_packet_length = 0 (the first two come from the adaptation field of the PUSI packet).
        record = self.pes_open.get(pid)
        if start:
            record = self.pes_open[pid] = [index, index, size, None, None,
                                           (1 if af_flags & 0x40 else 0) | (2 if af_flags & 0x80 else 0), 0, 1]
            self.pes_records[pid].append(record)
        elif record:
            record[1] = index
            record[2] += size
            record[7] += 1

    def _pes(self, pid: int, payload: bytes) -> None:
        # Streams without the optional PES header (padding, private_stream_2, ECM/EMM, ...) carry no timestamps.
        if payload[3] in NO_PES_HEADER_IDS or payload[6] >> 6 != 2:
            return
        flags = payload[7] >> 6
        index, now = self.packets - 1, self.stream_time()
        record = self.pes_open.get(pid) if self.keep_history else None
        if record is not None:
            record[6] = 9 + payload[8]
            if payload[6] & 0x04:
                record[5] |= 4
            if not (payload[4] or payload[5]):
                record[5] |= 16
        header_length = payload[8]
        if flags >= 2 and header_length >= 5 * (flags - 1) and len(payload) < 9 + 5 * (flags - 1):
            return  # the timestamps are cut off by the end of the first packet: cannot judge
        if flags == 1 or (flags >= 2 and not _timestamps_valid(payload, flags, header_length)):
            self.timing.record("PES_HEADER_ERROR", pid, index, now, 0)
            return
        if not flags & 2:
            return
        pts = _timestamp90(payload[9:14])
        dts_coded = _timestamp90(payload[14:19]) if flags == 3 else None
        dts = pts if dts_coded is None else dts_coded
        if record is not None:
            record[3], record[4] = pts, dts_coded
        stats = self.pes[pid]
        kind = self.streams[pid]["kind"]
        if stats["first_pts"] is None:
            stats["first_pts"] = pts
        if stats["last_pts"] is not None:
            step = _signed33(pts - stats["last_pts"])
            stats["pts_steps"][abs(step)] += 1
        if stats["last_dts"] is not None:
            dstep = _signed33(dts - stats["last_dts"])
            if abs(dstep) > 90000:
                self.timing.record("TIMESTAMP_DISCONTINUITY", pid, index, now, dstep / 90)
            elif dstep <= 0:
                stats["dts_non_increasing"] += 1
                implied_before = stats.get("last_implied")
                if kind == "video" and (implied_before or dts_coded is None):
                    # A picture with only a PTS has its DTS implied equal to the PTS: report it at the picture that lacks it.
                    where = (stats["last_index"], stats["last_now"]) if implied_before else (index, now)
                    self.timing.record("DTS_MISSING", pid, where[0], where[1], dstep / 90, higher_is_worse=False)
                else:
                    self.timing.record("DTS_NOT_MONOTONIC", pid, index, now, dstep / 90, higher_is_worse=False)
            elif kind == "video" and self.keep_history:
                self.video_steps[pid].append((index, now, dstep))
        if flags == 3 and _signed33(pts - dts) < 0:
            self.timing.record("PTS_BEFORE_DTS", pid, index, now, _signed33(pts - dts) / 90, higher_is_worse=False)
        clock = self.analysis_time()
        if clock is not None:
            if stats["last_pts_at"] is not None:
                gap = clock - stats["last_pts_at"]
                stats["max_pts_gap_s"] = max(stats["max_pts_gap_s"], gap)
                # TR 101 290 2.5 applies to video and audio; data PIDs (subtitles, teletext) are informational only.
                if gap > PTS_LIMIT_S and kind in TIMED_KINDS:
                    self._error("PTS_error", pid)
                    self.timing.record("PTS_REPETITION", pid, index, now, gap * 1000)
            stats["last_pts_at"] = clock
        stats["count"] += 1
        stats["last_pts"], stats["last_dts"] = pts, dts
        stats["last_implied"], stats["last_index"], stats["last_now"] = dts_coded is None, index, now
        clock = self.current_pcr()
        program = self.pmts.get(self.streams[pid].get("program_number"))
        if clock is not None and (program is None or program["pcr_pid"] == self.pcr_pid):
            delta = (dts * 300 - clock) % PCR_WRAP
            if delta > PCR_WRAP // 2:
                delta -= PCR_WRAP
            delay = delta / 27_000_000
            if abs(delay) > DTS_TIMEBASE_LIMIT_S:
                if not self.keep_history:   # offline analyses judge every PES against the interpolated STC (build_pes_table)
                    self.timing.record("PTS_PCR_TIMEBASE", pid, index, now, delay * 1000)
                return
            stats["dts_pcr_min_s"] = delay if stats["dts_pcr_min_s"] is None else min(stats["dts_pcr_min_s"], delay)
            stats["dts_pcr_max_s"] = delay if stats["dts_pcr_max_s"] is None else max(stats["dts_pcr_max_s"], delay)
            if not self.keep_history:
                self._lead_check(pid, delay, index, now)

    def _lead_check(self, pid: int, delay: float, index: int, now: float | None) -> None:
        """DTS - clock lead (s) of one PES against the TR 101 290 / ISO buffer residence limits."""
        if delay < 0:
            self.timing.record("BUFFER_UNDERFLOW", pid, index, now, delay * 1000, higher_is_worse=False)
        elif delay < 0.010:
            self.timing.record("LOW_BUFFER_MARGIN", pid, index, now, delay * 1000, higher_is_worse=False)
        elif self.streams[pid]["stream_type"] in (0x1B, 0x24, 0x33):
            if delay > 10.0:
                self.timing.record("BUFFER_OVERFLOW_RISK", pid, index, now, delay * 1000)
            elif delay > 1.0:
                self.timing.record("BUFFER_DELAY_HIGH", pid, index, now, delay * 1000)
        elif delay > 1.0:
            self.timing.record("BUFFER_OVERFLOW_RISK", pid, index, now, delay * 1000)

    # ------------------------------------------------------------ errors / output
    def _bad_sync(self) -> None:
        """TR 101 290 1.1 and 1.2. Only reached on a wrong sync byte: two in a row lose sync (1.1), five good packets
        regain it; a single wrong byte is 1.2."""
        good = self.packets - self.si.bad_at if self.si.bad_at >= 0 else None
        if good == 0:
            self.si.bad_run += 1
        else:
            self.si.bad_run = 1
            if good is not None and good >= 5:
                self.si.sync_lost = False
        self.si.bad_at = self.packets
        if self.si.bad_run == 2 and not self.si.sync_lost:
            self.si.sync_lost = True
            if self.errors.get("Sync_byte_error"):      # the first of the two belongs to this loss
                self.errors["Sync_byte_error"] -= 1
        self._error("TS_sync_loss" if self.si.sync_lost else "Sync_byte_error")

    def _on_timing(self, code: str, pid: int | None, packet: int) -> None:
        if self.keep_history:
            self._row_code(code, pid, packet)
        name = TIMING_ERRORS.get(code)
        if name is None:
            return
        if not self.keep_history:           # live: one late PES alone is not an alarm, two within 10 s are
            now = self.si_time() or 0.0
            last = self.si.lead_bad.get((name, pid))
            self.si.lead_bad[(name, pid)] = now
            if last is None or now - last > 10.0:
                return
        self._error(name, pid)

    def _es_presence(self, pid: int) -> None:
        """Files, TR 101 290 1.6: a video or audio PID without packets for longer than the live limit."""
        clock = self.analysis_time()
        if clock is None or self.streams[pid]["kind"] not in TIMED_KINDS:
            return
        last = self.si.es_seen.get(pid)
        if last is not None and clock - last > self.pid_timeout_s:
            self._error("PID_error", pid)
        self.si.es_seen[pid] = clock

    def _error(self, code: str, pid: int | None = None) -> None:
        self.errors[code] += 1
        if pid is not None:
            self.error_pids[code][pid] += 1
        if code not in self.error_first:
            self.error_first[code] = self.stream_time() or 0.0

    def finish(self) -> None:
        if self.keep_history and self.last_main_pcr and self._win_marks:
            self._window_mark(self.last_main_pcr[0], self.last_main_pcr[1], None, final=True)   # tail: not a complete window
        referenced = set(self.streams) | set(self.pmt_pids) | {self.pcr_pid} | self.extra_pids
        if self.packets and not self.pat and not self.errors.get("PAT_error"):
            self._error("PAT_error", 0)          # also a file without any PCR to time it
        end = self.analysis_time()
        for pid, last in self.si.es_seen.items():
            if end is not None and end - last > self.pid_timeout_s:
                self._error("PID_error", pid)
        if self.keep_history:
            self.pcr_accuracy()                  # before the snapshot: it counts 2.4
        for pid in self.streams:
            if not self.pid_packets.get(pid) and self.streams[pid]["kind"] != "scte35":
                self._error("PID_error", pid)
        for pid in self.pid_packets:
            if pid not in referenced and pid not in RESERVED_PIDS and pid >= 0x20:
                self._error("Unreferenced_PID", pid)
        for pid, steps in self.video_steps.items():
            counts = Counter(step for _, _, step in steps)
            frequent = [s for s, c in counts.items() if c >= len(steps) * 0.1]
            nominal = counts.most_common(1)[0][0] if counts else None
            for index, now, step in steps:
                if not any(abs(step - f) <= 2 for f in frequent):
                    self.timing.record("TIMESTAMP_IRREGULAR", pid, index, now, step / 90,
                                       expected=nominal / 90 if nominal else None)
        # PCR_MISSING: a program whose PCR_PID never carried a PCR while its video/audio PIDs carry timestamps.
        for number, pmt in self.pmts.items():
            pcr_pid = pmt.get("pcr_pid")
            if pcr_pid is None or pcr_pid == NULL_PID or pcr_pid in self.last_pcr:
                continue
            spans = []
            for pid, stream in self.streams.items():
                stats = self.pes.get(pid)
                if (stream.get("program_number") == number and stream["kind"] in TIMED_KINDS and stats
                        and stats["first_pts"] is not None and stats["last_pts"] is not None):
                    spans.append(abs(_signed33(stats["last_pts"] - stats["first_pts"])) / 90)
            if spans and max(spans) >= PCR_MISSING_MIN_SPAN_S * 1000:
                self.timing.record("PCR_MISSING", pcr_pid, 0, None, max(spans))

    def _pid_silence(self, start: float, end: float) -> float:
        """Seconds a PID was silent in [start, end] while the TS itself was not (a whole-TS silence is NO_SIGNAL)."""
        overlap = 0.0
        if self.ts_gap:
            overlap = max(0.0, min(end, self.ts_gap[1]) - max(start, self.ts_gap[0]))
        return end - start - overlap

    def pid_presence(self, now: float, unreferenced_after_s: float = 2.0) -> dict[str, Any]:
        """Live TR 101 290 1.6 PID_error and 3.4 Unreferenced_PID at wall time `now` (live inputs feed datagrams).

        missing: {pid: seconds without packets} for video/audio PIDs referenced by the current PMTs that are silent for more
        than `pid_timeout_s` now, or were since the previous call (so a short gap between two 1 s ticks is not lost). Data,
        subtitle and SCTE-35 PIDs are sporadic and excluded. Empty while the whole TS is silent: that is NO_SIGNAL.
        unreferenced: PIDs >= 0x20 that no current PSI references and that have carried packets for `unreferenced_after_s`;
        only judged once the PAT and every PMT it lists were received.
        """
        missing: dict[int, float] = {}
        unreferenced: list[int] = []
        timeout_s = self.pid_timeout_s
        if not self.wall or now - self.wall > timeout_s:
            return {"missing": missing, "unreferenced": unreferenced}
        gaps, self.pid_gaps = self.pid_gaps, {}
        referenced: set[int] = set(self.pmt_pids) | {self.pcr_pid} | self.extra_pids
        complete = bool(self.pat) and all(n in self.pmts for n in self.pmt_pids.values())
        for number in self.pmt_pids.values():
            pmt = self.pmts.get(number)
            if not pmt:
                continue
            referenced.add(pmt["pcr_pid"])
            for stream in pmt["streams"]:
                pid = stream["pid"]
                referenced.add(pid)
                if stream.get("kind") not in TIMED_KINDS:
                    continue
                last = self.pid_seen_at.get(pid) or self.pid_listed_at.get(pid) or now
                silent = max(self._pid_silence(last, now), self._pid_silence(*gaps[pid]) if pid in gaps else 0.0)
                if silent > timeout_s:
                    missing[pid] = round(silent, 3)
        if complete:
            for pid, first in self.pid_first_wall.items():
                if (pid >= 0x20 and pid not in referenced and pid not in RESERVED_PIDS
                        and now - first >= unreferenced_after_s and now - self.pid_seen_at.get(pid, 0.0) <= timeout_s):
                    unreferenced.append(pid)
        return {"missing": missing, "unreferenced": sorted(unreferenced)}

    def _pcr_segments(self, samples: list[tuple[int, int]] | None = None) -> list[list[tuple[int, int]]]:
        segments: list[list[tuple[int, int]]] = [[]]
        for sample in (self.pcr_samples if samples is None else samples):
            if segments[-1]:
                step = (sample[1] - segments[-1][-1][1]) % PCR_WRAP
                if step == 0 or step > 27_000_000:
                    segments.append([])
            segments[-1].append(sample)
        return [s for s in segments if len(s) >= 3]

    def _stream_clock(self, pid: int) -> StcClock | None:
        """STC of the program a PID belongs to (offline analyses): interpolated from the PCRs of the program's PCR PID."""
        program = self.pmts.get(self.streams[pid].get("program_number"))
        pcr_pid = program["pcr_pid"] if program else self.pcr_pid
        if pcr_pid not in self._clocks:
            samples = self.pcr_samples if pcr_pid == self.pcr_pid else self.pcr_samples_by_pid.get(pcr_pid, [])
            segments = self._pcr_segments(samples)
            self._clocks[pcr_pid] = StcClock(segments) if segments else None
        return self._clocks[pcr_pid]

    def build_pes_table(self, au_info: dict[int, dict[int, list[Any]]], audio_rows: dict[int, dict[int, Any]],
                        video_scan: dict[int, dict[str, Any]], reorder: dict[int, int | None]) -> dict[str, Any]:
        """Offline PES timing checks (interpolated STC) and the PES timing table; see pesbuild.py."""
        from .pesbuild import build_pes_table
        return build_pes_table(self, au_info, audio_rows, video_scan, reorder)

    def duration_s(self) -> float | None:
        if not self.first_pcr or not self.last_main_pcr or self.last_main_pcr[0] == self.first_pcr[0]:
            return None
        return ((self.last_main_pcr[1] - self.first_pcr[1]) % PCR_WRAP) / 27_000_000

    def ts_bitrate(self) -> float | None:
        duration = self.duration_s()
        if not duration:
            return None
        return (self.last_main_pcr[0] - self.first_pcr[0]) * TS_PACKET_SIZE * 8 / duration

    def snapshot(self, interval_seconds: float | None = None) -> dict[str, Any]:
        elapsed = interval_seconds or max(time.time() - self.started, 0.001)
        timing = {}
        for pid, stats in self.pes.items():
            common = stats["pts_steps"].most_common(1)
            timing[pid] = {
                "pes_count": stats["count"],
                "common_pts_step": common[0][0] if common else None,
                "common_pts_step_ms": round(common[0][0] / 90, 3) if common else None,
                "dts_non_increasing": stats["dts_non_increasing"],
                "dts_pcr_min_s": stats["dts_pcr_min_s"],
                "dts_pcr_max_s": stats["dts_pcr_max_s"],
                "max_pts_gap_s": round(stats["max_pts_gap_s"], 3),
            }
        return {
            "packets": self.packets,
            "bytes": self.bytes,
            "bitrate_bps": self.bytes * 8 / elapsed,
            "sync_errors": self.sync_errors,
            "tei_errors": self.tei_errors,
            "cc_errors": sum(self.cc_errors.values()),
            "cc_errors_by_pid": dict(self.cc_errors),
            "rtp_packets": self.rtp_packets,
            "rtp_loss": self.rtp_loss,
            "rtp_duplicates": self.rtp_duplicates,
            "rtp_reordered": self.rtp_reordered,
            "rtp_source_changes": self.rtp_source_changes,
            "cc_missing_packets": self.cc_missing,
            "programs": {number: pmt["pmt_pid"] for number, pmt in self.pmts.items()},
            "pcr_pid": self.pcr_pid,
            "streams": {pid: info["stream_type"] for pid, info in self.streams.items()},
            "scte35_count": len(self.scte35),
            "pcr_interval_max_ms": max(self.recent_pcr_intervals, default=0.0),
            "pid_packets": dict(self.pid_packets),
            "pes_timing": timing,
            "tr101290": self.tr101290(),
            "error_pids": {code: dict(counts) for code, counts in self.error_pids.items()},
            "timing_issue_counts": {row["code"]: row["count"] for row in self.timing.report()},
        }

    def tr101290(self) -> list[dict[str, Any]]:
        described = dict(TR101290)
        if self.psi_profile == "dvb":
            described["SDT_error"] = (3, "SDT missing for more than 2 s (DVB profile), another table on PID 17, or two "
                                         "within 25 ms")
        return [{"code": code, "priority": priority, "description": description, "count": self.errors.get(code, 0),
                 "first_stream_time_s": self.error_first.get(code)}
                for code, (priority, description) in described.items()]

    def _window_range(self, counts_of: Any) -> tuple[int, int] | None:
        """Min and max b/s over the complete windows of `counts_of(window counts)`; None without a complete window."""
        low = high = None
        for _, seconds, counts in self._windows():
            rate = counts_of(counts) * TS_PACKET_SIZE * 8 / seconds
            low = rate if low is None else min(low, rate)
            high = rate if high is None else max(high, rate)
        return None if low is None else (round(low), round(high))

    def ts_bitrate_range(self) -> tuple[int, int] | None:
        return self._window_range(lambda counts: sum(counts.values()))

    def _pid_ranges(self) -> dict[int, tuple[int, int]]:
        windows = self._windows()
        if not windows:
            return {}
        low: dict[int, float] = {}
        high: dict[int, float] = {}
        seen: Counter[int] = Counter()
        for _, seconds, counts in windows:
            for pid, count in counts.items():
                rate = count * TS_PACKET_SIZE * 8 / seconds
                seen[pid] += 1
                if pid not in low or rate < low[pid]:
                    low[pid] = rate
                if rate > high.get(pid, 0):
                    high[pid] = rate
        return {pid: (round(0 if seen[pid] < len(windows) else low[pid]), round(high[pid])) for pid in low}

    def pid_table(self) -> list[dict[str, Any]]:
        duration = self.duration_s()
        ranges = self._pid_ranges()
        have_windows = bool(self._windows())
        rows = []
        for pid in sorted(set(self.pid_packets) | set(self.streams) | set(self.pmt_pids)):
            count = self.pid_packets.get(pid, 0)
            stream = self.streams.get(pid)
            if stream:
                name, kind = stream["stream_type_name"], stream["kind"]
            elif pid in self.pmt_pids:
                name, kind = f"PMT (program {self.pmt_pids[pid]})", "psi"
            elif pid in RESERVED_PIDS:
                name, kind = RESERVED_PIDS[pid], "psi" if pid != NULL_PID else "null"
            else:
                name, kind = "Unreferenced", "unknown"
            rows.append({
                "pid": pid, "pid_hex": f"0x{pid:04X}", "name": name, "kind": kind,
                "observed": count > 0, "advertised": pid in self.streams or pid in self.pmt_pids,
                "program_number": stream.get("program_number") if stream else self.pmt_pids.get(pid),
                "packets": count, "percent": round(count * 100 / max(self.packets, 1), 3),
                "bitrate_bps": round(count * TS_PACKET_SIZE * 8 / duration) if duration else None,
                "bitrate_min_bps": ranges.get(pid, (0, 0))[0] if have_windows else None,
                "bitrate_max_bps": ranges.get(pid, (0, 0))[1] if have_windows else None,
                "cc_errors": self.cc_errors.get(pid, 0), "scrambled_packets": self.pid_scrambled.get(pid, 0),
                "pcr": pid in self.last_pcr, "first_packet": self.pid_first.get(pid),
            })
        return rows

    def _pcr_errors(self) -> list[tuple[int, int, float]]:
        # CBR model per continuous PCR segment, fitted in 1 s windows; splices restart the model.
        if self._pcr_error_cache is not None:
            return self._pcr_error_cache
        result: list[tuple[int, int, float]] = []
        for segment in self._pcr_segments():
            windows, current = [], [segment[0]]
            for sample in segment[1:]:
                if (sample[1] - current[0][1]) % PCR_WRAP > 27_000_000:
                    windows.append(current)
                    current = [current[-1]]
                current.append(sample)
            windows.append(current)
            for window in windows:
                if len(window) >= 3:
                    result.extend((index, pcr, error) for (index, pcr), error in zip(window, _fit_errors_ns(window)))
        self._pcr_error_cache = result
        return result

    def pcr_accuracy(self) -> dict[str, Any] | None:
        # TR 101 290 PCR_AC assumes a constant-rate TS; without null stuffing the deviation is meaningless.
        if self.si.accuracy is None:
            self.si.accuracy = (self._measure_accuracy(),)
        return self.si.accuracy[0]

    def _measure_accuracy(self) -> dict[str, Any] | None:
        applicable = self.pid_packets.get(NULL_PID, 0) > 0
        worst, errors_all = None, []
        for index, pcr, error_ns in self._pcr_errors():
            errors_all.append(error_ns)
            if applicable and abs(error_ns) > 500:
                stream_time = ((pcr - self.first_pcr[1]) % PCR_WRAP) / 27_000_000 if self.first_pcr else None
                self.timing.record("PCR_ACCURACY", self.pcr_pid, index, stream_time, abs(error_ns))
            if worst is None or abs(error_ns) > abs(worst[1]):
                worst = (index, error_ns)
        if not errors_all:
            return None
        return {"samples": len(errors_all), "segments": len(self._pcr_segments()), "applicable": applicable,
                "min_ns": round(min(errors_all), 1), "max_ns": round(max(errors_all), 1),
                "spread_ns": round(max(errors_all) - min(errors_all), 1),
                "worst_packet": worst[0], "worst_ns": round(worst[1], 1),
                "over_500ns": sum(1 for e in errors_all if abs(e) > 500) if applicable else 0}

    # ------------------------------------------------------------ graphs (offline analysis)
    def _segment_clock(self) -> list[dict[str, Any]]:
        """Piecewise PCR time base: packet index <-> 27 MHz time inside each continuous PCR segment."""
        return build_clock(self._pcr_segments())

    def graphs(self, hints: dict[int, dict[str, Any]] | None = None, max_points: int = 1200) -> dict[str, Any]:
        """Time series for PCR accuracy/interval and per-PID decoder buffer occupancy, decimated for plotting."""
        clock = self._segment_clock()
        if not clock:
            return {}
        starts = [seg["idx"][0] for seg in clock]

        def locate(index: int) -> dict[str, Any] | None:
            k = bisect_right(starts, index) - 1
            return clock[k] if k >= 0 and index <= clock[k]["idx"][-1] else None

        accuracy_x, accuracy_y = [], []
        for index, _, error in self._pcr_errors():
            seg = locate(index)
            if seg:
                accuracy_x.append(seg["offset"] + _interp(seg["idx"], seg["t27"], index) / 27_000_000)
                accuracy_y.append(error)
        interval_x, interval_y = [], []
        for seg in clock:
            for k in range(1, len(seg["t27"])):
                interval_x.append(seg["offset"] + seg["t27"][k] / 27_000_000)
                interval_y.append((seg["t27"][k] - seg["t27"][k - 1]) / 27_000)
        result: dict[str, Any] = {
            "duration_s": round(clock[-1]["offset"] + clock[-1]["t27"][-1] / 27_000_000, 3),
            "pcr_accuracy": {**_decimate(accuracy_x, accuracy_y, max_points), "limit_ns": 500, "samples": len(accuracy_x),
                             "applicable": self.pid_packets.get(NULL_PID, 0) > 0},
            "pcr_interval": {**_decimate(interval_x, interval_y, max_points), "limit_ms": 40, "hard_limit_ms": 100,
                             "samples": len(interval_x)},
            "buffers": [],
        }
        for pid, records in sorted(self.pes_records.items()):
            stream = self.streams.get(pid)
            if stream and stream["kind"] in ("video", "audio"):
                series = self._buffer_series(pid, records, clock, locate, max_points)
                if series:
                    series.update({"pid": pid, "name": stream["stream_type_name"], "kind": stream["kind"],
                                   "stream_type": stream["stream_type"], **(hints or {}).get(pid, {})})
                    result["buffers"].append(series)
        bitrate = self.bitrate_series(locate)
        if bitrate:
            result["bitrate"] = bitrate
        return result

    # ------------------------------------------------------------ bitrate by component
    def _component(self, pid: int) -> str:
        stream = self.streams.get(pid)
        if stream:
            return stream["kind"]
        if pid == NULL_PID:
            return "null"
        if pid in SI_PIDS or pid in self.pmt_pids:
            return "psi"
        if any(pmt.get("pcr_pid") == pid for pmt in self.pmts.values()):
            return "pcr"
        return "unreferenced"

    def _program_of(self, pid: int) -> int | None:
        stream = self.streams.get(pid)
        if stream:
            return stream.get("program_number")
        if pid in self.pmt_pids:
            return self.pmt_pids[pid]
        for number, pmt in self.pmts.items():
            if pmt.get("pcr_pid") == pid:
                return number
        return None

    def bitrate_series(self, locate: Any, max_buckets: int = BITRATE_BUCKETS) -> dict[str, Any] | None:
        """Bitrate per component in 1 s PCR windows (see docs/design/cycle36-ts-bitrate-components.md)."""
        windows = self._windows()
        duration = self.duration_s()
        if not self._win_marks:
            return None
        xs: list[float] = []
        for index, seconds, _ in windows:
            seg = locate(index)
            if seg:
                xs.append(seg["offset"] + _interp(seg["idx"], seg["t27"], index) / 27_000_000)
            else:
                xs.append(xs[-1] + windows[len(xs) - 1][1] if xs else 0.0)
        step = max(1, -(-len(windows) // max_buckets))
        starts = list(range(0, len(windows), step))
        bits = TS_PACKET_SIZE * 8

        def series(members: set[int] | None, pids: list[int]) -> dict[str, Any]:
            per = [sum(c.get(p, 0) for p in pids) if members is not None else sum(c.values()) for _, _, c in windows]
            rates = [n * bits / w[1] for n, w in zip(per, windows)]
            out: dict[str, Any] = {"mean": [round(sum(per[a:a + step]) * bits / sum(w[1] for w in windows[a:a + step]))
                                            for a in starts]}
            if step > 1:
                out["min"] = [round(min(rates[a:a + step])) for a in starts]
                out["max"] = [round(max(rates[a:a + step])) for a in starts]
            out["min_bps"] = round(min(rates)) if rates else None
            out["max_bps"] = round(max(rates)) if rates else None
            total = sum(self.pid_packets.get(p, 0) for p in pids) if members is not None else self.packets
            out["avg_bps"] = (round(self.ts_bitrate() or 0) if members is None else round(total * bits / duration)) if duration else None
            return out

        present = sorted(pid for pid, n in self.pid_packets.items() if n)
        rows = {row["pid"]: row for row in self.pid_table()}
        order = sorted(present, key=lambda pid: (-self.pid_packets[pid], pid))
        kinds = []
        for key, label in BITRATE_KINDS:
            pids = [pid for pid in present if self._component(pid) == key]
            if pids:
                kinds.append({"key": key, "label": label, "pids": pids, **series(set(pids), pids)})
        programs = []
        numbers = sorted(set(self.pmt_pids.values()))
        if len(numbers) >= 2:
            for number in numbers:
                pids = [pid for pid in present if self._program_of(pid) == number]
                if pids:
                    programs.append({"key": f"p{number}", "program_number": number, "label": f"Program {number}",
                                     "pids": pids, **series(set(pids), pids)})
            shared = [pid for pid in present if self._program_of(pid) not in numbers]
            if shared:
                programs.append({"key": "shared", "program_number": None, "label": "Shared", "pids": shared,
                                 **series(set(shared), shared)})
        top, rest = order[:BITRATE_TOP_PIDS], order[BITRATE_TOP_PIDS:]
        pid_rows = []
        for pid in top:
            row = rows.get(pid, {})
            item = {"pid": pid, "name": row.get("name", ""), "kind": row.get("kind", "unknown"), **series({pid}, [pid])}
            pid_rows.append(item)
        return {
            "window_s": 1.0, "windows": len(windows),
            "partial_windows": sum(1 for _, _, kind in self._win_marks if kind == 2),
            "covered_s": round(sum(w[1] for w in windows), 3), "pcr_pid": self.pcr_pid, "step": step,
            "x": [round(xs[a], 3) for a in starts],
            "ts": series(None, []), "kinds": kinds, "programs": programs, "pids": pid_rows,
            "other": {"pids": rest, **series(set(rest), rest)} if rest else None,
        }

    def _buffer_series(self, pid: int, records: list[list[Any]], clock: list[dict[str, Any]], locate: Any,
                       max_points: int) -> dict[str, Any] | None:
        """Elementary-stream buffer occupancy at each access unit's DTS.

        Occupancy = bytes received up to that PCR time - bytes of earlier access units already removed.
        This is the byte-accurate part of the T-STD (EB); the transport/multiplex buffer leak rates are not modelled.
        """
        starts = [r[0] for r in records]
        ends = [r[1] for r in records]
        cumulative = [0]
        for record in records:
            cumulative.append(cumulative[-1] + record[2])

        def received(index: int) -> float:
            k = bisect_right(starts, index) - 1
            if k < 0:
                return 0.0
            if index >= ends[k]:
                return float(cumulative[k + 1])
            return cumulative[k] + records[k][2] * (index - starts[k]) / max(ends[k] - starts[k], 1)

        xs, before, after, delay, underflows = [], [], [], [], []
        for number, record in enumerate(records):
            dts = record[3] if record[4] is None else record[4]   # a PTS-only PES has its DTS implied equal to the PTS
            if dts is None:
                continue
            seg = locate(record[0])
            if seg is None:
                continue
            offset = (dts * 300 - seg["base"]) % PCR_WRAP
            decode_time = offset - PCR_WRAP if offset > PCR_WRAP // 2 else offset
            if decode_time > seg["t27"][-1]:
                continue  # decode time lies after the captured PCR range
            arrival = _interp(seg["idx"], seg["t27"], record[0])
            level = received(int(_interp(seg["t27"], seg["idx"], max(decode_time, 0)))) - cumulative[number]
            xs.append(seg["offset"] + max(decode_time, 0) / 27_000_000)
            before.append(level)
            after.append(level - record[2])
            delay.append((decode_time - arrival) / 27_000)
            if level < record[2] - 184:
                underflows.append((record[0], xs[-1], record[2] - level))
        if len(xs) < 2:
            return None
        ordered = sorted(delay)
        median = ordered[len(ordered) // 2]
        reliable = 0 <= median <= 10_000
        if reliable:
            for index, x, deficit in underflows:
                self.timing.record("EB_UNDERFLOW", pid, index, x, deficit)
        return {
            "samples": len(xs), "median_delay_ms": round(median, 1), "reliable": reliable,
            "peak_bytes": round(max(before)), "min_after_bytes": round(min(after)),
            "underflows": len(underflows) if reliable else 0,
            "first_underflows": [{"x": round(x, 3), "deficit_bytes": round(d)} for _, x, d in underflows[:20]] if reliable else [],
            "occupancy": _decimate(xs, before, max_points), "after_removal": _decimate(xs, after, max_points),
            "delay_ms": _decimate(xs, delay, max_points),
        }


def build_clock(segments: list[list[tuple[int, int]]]) -> list[dict[str, Any]]:
    clock, offset = [], 0.0
    for segment in segments:
        elapsed, previous, times = 0, segment[0][1], []
        for _, pcr in segment:
            elapsed += (pcr - previous) % PCR_WRAP
            previous = pcr
            times.append(elapsed)
        clock.append({"base": segment[0][1], "idx": [i for i, _ in segment], "t27": times, "offset": offset})
        offset += times[-1] / 27_000_000
    return clock


class StcClock:
    """Piecewise PCR clock of one PCR PID: TS packet index -> (STC in 27 MHz ticks mod 2^33*300, stream time s, segment).

    Inside a segment the arrival time of a packet is interpolated linearly between the surrounding PCRs. After the last PCR of
    a segment the clock is extrapolated at the segment's mean rate for at most 100 ms; before the first PCR it is unknown."""

    EXTRAPOLATE_TICKS = 2_700_000

    def __init__(self, segments: list[list[tuple[int, int]]]) -> None:
        self.clock = build_clock(segments)
        self.starts = [seg["idx"][0] for seg in self.clock]

    def __bool__(self) -> bool:
        return bool(self.clock)

    def at(self, index: int) -> tuple[int, float, int] | None:
        k = bisect_right(self.starts, index) - 1
        if k < 0:
            return None
        seg = self.clock[k]
        idx, t27 = seg["idx"], seg["t27"]
        if index <= idx[-1]:
            t = _interp(idx, t27, index)
        else:
            span = idx[-1] - idx[0]
            if span <= 0:
                return None
            t = t27[-1] + (index - idx[-1]) * (t27[-1] - t27[0]) / span
            if t - t27[-1] > self.EXTRAPOLATE_TICKS:
                return None
        return (seg["base"] + int(t)) % PCR_WRAP, seg["offset"] + t / 27_000_000, k


NO_PES_HEADER_IDS = {0xBC, 0xBE, 0xBF, 0xF0, 0xF1, 0xF2, 0xF8, 0xFF}


def _timestamps_valid(payload: bytes, flags: int, header_length: int) -> bool:
    """PES header sanity of the timestamps (ISO/IEC 13818-1 2.4.3.7): header length, prefix nibbles and marker bits."""
    need = 5 if flags == 2 else 10
    if header_length < need:
        return False
    prefix = 0x20 if flags == 2 else 0x30
    if payload[9] & 0xF0 != prefix or payload[9] & 1 == 0 or payload[11] & 1 == 0 or payload[13] & 1 == 0:
        return False
    if flags == 3:
        return payload[14] & 0xF0 == 0x10 and payload[14] & 1 and payload[16] & 1 and payload[18] & 1
    return True


def _signed33(value: int) -> int:
    value &= PTS_MASK
    return value - (1 << 33) if value > 1 << 32 else value


def _interp(xs: list[int], ys: list[int], x: float) -> float:
    k = bisect_right(xs, x)
    if k <= 0:
        return ys[0]
    if k >= len(xs):
        return ys[-1]
    return ys[k - 1] + (ys[k] - ys[k - 1]) * (x - xs[k - 1]) / (xs[k] - xs[k - 1]) if xs[k] != xs[k - 1] else ys[k - 1]


def _decimate(xs: list[float], ys: list[float], points: int) -> dict[str, list[float]]:
    """Reduce to at most `points` buckets, keeping each bucket's min and max so spikes survive."""
    step = max(1, -(-len(xs) // points))
    x, low, high = [], [], []
    for start in range(0, len(xs), step):
        chunk = ys[start:start + step]
        x.append(round(xs[start], 3))
        low.append(round(min(chunk), 2))
        high.append(round(max(chunk), 2))
    return {"x": x, "min": low, "max": high}


def _fit_errors_ns(window: list[tuple[int, int]]) -> list[float]:
    base_index, base_pcr = window[0]
    xs = [float(i - base_index) for i, _ in window]
    ys = [float((p - base_pcr) % PCR_WRAP) for _, p in window]
    mx, my = sum(xs) / len(xs), sum(ys) / len(ys)
    sxx = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / sxx if sxx else 0.0
    return [(y - (my + slope * (x - mx))) / 0.027 for x, y in zip(xs, ys)]


def _ca_pids(descriptors: list[dict[str, Any]]) -> set[int]:
    return {d["ca_pid"] for d in descriptors if "ca_pid" in d}


def _mgt_pids(section: bytes) -> set[int]:
    """The table PIDs an ATSC Master Guide Table lists (A/65 6.2)."""
    pids: set[int] = set()
    pos = 11
    for _ in range(int.from_bytes(section[9:11], "big")):
        if pos + 11 > len(section) - 4:
            break
        pids.add(((section[pos + 2] & 0x1F) << 8) | section[pos + 3])
        pos += 11 + (((section[pos + 9] & 0x0F) << 8) | section[pos + 10])
    return pids


def strip_rtp(data: bytes) -> bytes | None:
    if len(data) < 12 or data[0] >> 6 != 2 or data[1] & 0x7F != 33:
        return None
    offset = 12 + (data[0] & 0x0F) * 4
    if data[0] & 0x10:
        if offset + 4 > len(data):
            return None
        offset += 4 + int.from_bytes(data[offset + 2:offset + 4], "big") * 4
    end = len(data)
    if data[0] & 0x20:
        padding = data[-1]
        if padding == 0 or padding > end - offset:
            return None
        end -= padding
    payload = data[offset:end]
    if len(payload) < 2 * TS_PACKET_SIZE or len(payload) % TS_PACKET_SIZE:
        return None
    if any(payload[pos] != 0x47 for pos in range(0, len(payload), TS_PACKET_SIZE)):
        return None
    return payload


def _timestamp90(data: bytes) -> int:
    return (((data[0] >> 1) & 7) << 30) | (data[1] << 22) | ((data[2] >> 1) << 15) | (data[3] << 7) | (data[4] >> 1)


def _annexb_starts(data: bytes | bytearray) -> list[tuple[int, int]]:
    result = []
    pos = 0
    while True:
        pos = data.find(b"\x00\x00\x01", pos)
        if pos < 0:
            break
        prefix = 4 if pos > 0 and data[pos - 1] == 0 else 3
        result.append((pos - 1 if prefix == 4 else pos, prefix))
        pos += 3
    return result


def _read_ue(rbsp: bytes, bit: int) -> tuple[int | None, int]:
    total = len(rbsp) * 8
    leading = 0
    while bit < total and not (rbsp[bit >> 3] & (0x80 >> (bit & 7))):
        leading += 1
        bit += 1
    if bit >= total or leading > 31:
        return None, bit
    bit += 1
    value = 1
    for _ in range(leading):
        if bit >= total:
            return None, bit
        value = (value << 1) | (1 if rbsp[bit >> 3] & (0x80 >> (bit & 7)) else 0)
        bit += 1
    return value - 1, bit


def _slice_header(data: bytes) -> tuple[int | None, int | None]:
    # Only the first bytes are needed for first_mb_in_slice and slice_type.
    rbsp = bytearray()
    zeros = 0
    for byte in data[:24]:
        if zeros == 2 and byte == 3:
            zeros = 0
            continue
        rbsp.append(byte)
        zeros = zeros + 1 if byte == 0 else 0
    first_mb, bit = _read_ue(bytes(rbsp), 0)
    slice_type, _ = _read_ue(bytes(rbsp), bit)
    return first_mb, slice_type


def _first_mb_in_slice(data: bytes) -> int | None:
    return _slice_header(data)[0]


class _Bits:
    """MSB-first bit reader over an RBSP; raises IndexError when the data runs out."""

    def __init__(self, data: bytes) -> None:
        self.data, self.pos = data, 0

    def u(self, count: int) -> int:
        value = 0
        for _ in range(count):
            if self.pos >= len(self.data) * 8:
                raise IndexError("bitstream ended")
            value = (value << 1) | ((self.data[self.pos >> 3] >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return value

    def ue(self) -> int:
        zeros = 0
        while self.u(1) == 0:
            zeros += 1
            if zeros > 31:
                raise IndexError("invalid Exp-Golomb code")
        return (1 << zeros) - 1 + (self.u(zeros) if zeros else 0)

    def se(self) -> int:
        value = self.ue()
        return (value + 1) // 2 if value % 2 else -(value // 2)


HIGH_PROFILES = {100, 110, 122, 244, 44, 83, 86, 118, 128, 138, 139, 134, 135}


def _parse_hrd(bits: _Bits) -> dict[str, int]:
    count = bits.ue() + 1
    rate_scale, size_scale = bits.u(4), bits.u(4)
    first: dict[str, int] = {}
    for index in range(count):
        rate, size = bits.ue() + 1, bits.ue() + 1
        bits.u(1)
        if index == 0:
            first = {"hrd_bitrate_bps": rate << (6 + rate_scale), "cpb_size_bits": size << (4 + size_scale)}
    bits.u(20)
    return first


def parse_sps(nal: bytes) -> dict[str, Any] | None:
    """Fields of an H.264 SPS that decide scan type, size, frame rate and decoder buffer size."""
    try:
        bits = _Bits(nal[1:].replace(b"\x00\x00\x03", b"\x00\x00"))
        profile, constraints, level, sps_id = bits.u(8), bits.u(8), bits.u(8), bits.ue()
        chroma, separate = 1, 0
        if profile in HIGH_PROFILES:
            chroma = bits.ue()
            if chroma == 3:
                separate = bits.u(1)
            bits.ue(), bits.ue(), bits.u(1)
            if bits.u(1):
                for index in range(8 if chroma != 3 else 12):
                    if bits.u(1):
                        last = following = 8
                        for _ in range(16 if index < 6 else 64):
                            if following:
                                following = (last + bits.se() + 256) % 256
                            last = last if following == 0 else following
        log2_frame_num = bits.ue() + 4
        poc_type = bits.ue()
        if poc_type == 0:
            bits.ue()
        elif poc_type == 1:
            bits.u(1), bits.se(), bits.se()
            for _ in range(bits.ue()):
                bits.se()
        bits.ue(), bits.u(1)
        width_mbs, height_units = bits.ue() + 1, bits.ue() + 1
        frame_mbs_only = bits.u(1)
        mbaff = 0 if frame_mbs_only else bits.u(1)
        bits.u(1)
        crop = [bits.ue() for _ in range(4)] if bits.u(1) else [0, 0, 0, 0]
        unit_x = 2 if chroma in (1, 2) else 1
        unit_y = (2 if chroma == 1 else 1) * (2 - frame_mbs_only)
        info: dict[str, Any] = {
            "id": sps_id, "profile_idc": profile, "constraint_flags": constraints, "level_idc": level,
            "chroma_format_idc": chroma, "separate_colour_plane": separate, "log2_max_frame_num": log2_frame_num,
            "frame_mbs_only": bool(frame_mbs_only), "mbaff": bool(mbaff),
            "resolution": f"{width_mbs * 16 - unit_x * (crop[0] + crop[1])}x{(2 - frame_mbs_only) * height_units * 16 - unit_y * (crop[2] + crop[3])}",
        }
    except (IndexError, ValueError):
        return None
    try:  # VUI is optional; a truncated one must not discard the fields above.
        if bits.u(1):
            if bits.u(1) and bits.u(8) == 255:
                bits.u(32)
            if bits.u(1):
                bits.u(1)
            if bits.u(1):
                bits.u(4)
                if bits.u(1):
                    bits.u(24)
            if bits.u(1):
                bits.ue(), bits.ue()
            if bits.u(1):
                ticks, scale = bits.u(32), bits.u(32)
                bits.u(1)
                if ticks:
                    info["frame_rate"] = round(scale / (2 * ticks), 3)
            hrd: dict[str, int] = {}
            nal_hrd = bits.u(1)
            if nal_hrd:
                hrd = _parse_hrd(bits)
            vcl_hrd = bits.u(1)
            if vcl_hrd:
                vcl = _parse_hrd(bits)
                hrd = hrd or vcl
            if nal_hrd or vcl_hrd:
                bits.u(1)
            info.update(hrd)
            info["pic_struct_present"] = bool(bits.u(1))
            if bits.u(1):  # bitstream_restriction_flag
                bits.u(1), bits.ue(), bits.ue(), bits.ue(), bits.ue()
                info["max_num_reorder_frames"] = bits.ue()
    except (IndexError, ValueError):
        pass
    return info


class H264Scanner:
    SLICE_TYPES = {0: "P", 1: "B", 2: "I", 3: "SP", 4: "SI"}

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.marker_tail = b""
        self.ga94_markers = 0
        self.access_units = 0
        self.aud_nals = 0
        self.idr_pictures = 0
        self.eos_nals = 0
        self.sps_nals = 0
        self.pps_nals = 0
        self.sei_nals = 0
        self.filler_nals = 0
        self.current_slices = 0
        self.current_idr = False
        self.current_type: str | None = None
        self.slice_histogram: Counter[int] = Counter()
        self.gop_histogram: Counter[int] = Counter()
        self.picture_types: Counter[str] = Counter()
        self.last_idr_au: int | None = None
        self.sps: dict[int, dict[str, Any]] = {}
        self.pps_sps: dict[int, int] = {}
        self.field_pictures = 0
        self.frame_pictures = 0
        self.mbaff_pictures = 0
        self.current_structure: str | None = None
        self.current_bottom: bool | None = None
        # Optional per-access-unit log [(ES byte offset of the opening NAL, picture type, structure)] (cycle 25).
        self.au_log: list[tuple[int, str, str | None]] | None = None
        self.base = 0           # bytes removed from the front of self.buffer so far
        self._off = 0
        self._open: int | None = None

    @property
    def reorder_declared(self) -> int | None:
        sps = next(iter(self.sps.values()), None)
        return sps.get("max_num_reorder_frames") if sps else None

    def feed(self, data: bytes | bytearray) -> None:
        markers = self.marker_tail + bytes(data)
        self.ga94_markers += markers.count(b"GA94")
        self.marker_tail = markers[-3:]
        self.buffer.extend(data)
        starts = _annexb_starts(self.buffer)
        if len(starts) < 2:
            if len(self.buffer) > 2_000_000:
                self.base += len(self.buffer) - 4
                del self.buffer[:-4]
            return
        for index in range(len(starts) - 1):
            start, prefix = starts[index]
            # Parameter sets are parsed in full; slices only need their first bytes.
            limit = 160 if self.buffer[start + prefix] & 0x1F in (7, 8) else 32
            self._off = self.base + start
            self._nal(bytes(self.buffer[start + prefix:min(starts[index + 1][0], start + prefix + limit)]))
        self.base += starts[-1][0]
        del self.buffer[:starts[-1][0]]

    def finish(self) -> dict[str, Any]:
        starts = _annexb_starts(self.buffer)
        if starts:
            start, prefix = starts[0]
            self._off = self.base + start
            self._nal(bytes(self.buffer[start + prefix:start + prefix + 32]))
        self._finish_access_unit()
        return {
            "codec": "H.264", "access_units": self.access_units, "aud_nals": self.aud_nals,
            "idr_pictures": self.idr_pictures, "eos_nals": self.eos_nals, "sps_nals": self.sps_nals,
            "pps_nals": self.pps_nals, "sei_nals": self.sei_nals, "filler_nals": self.filler_nals,
            "ga94_caption_markers": self.ga94_markers,
            "picture_types": dict(self.picture_types),
            "slices_per_picture": dict(sorted(self.slice_histogram.items())),
            "gop_lengths": dict(sorted(self.gop_histogram.items())),
            "scan": self.scan_info(), "sps": list(self.sps.values()),
            "resolution": next((s["resolution"] for s in self.sps.values()), None),
        }

    def scan_info(self) -> dict[str, Any]:
        sps = next(iter(self.sps.values()), None)
        if sps is None:
            return {"scan_type": "unknown", "detail": "No SPS found in the capture.", "source": "bitstream"}
        info: dict[str, Any] = {"source": "bitstream", "frame_mbs_only": sps["frame_mbs_only"], "mbaff": sps["mbaff"],
                                "field_pictures": self.field_pictures, "frame_pictures": self.frame_pictures,
                                "mbaff_frames": self.mbaff_pictures, "frame_rate": sps.get("frame_rate")}
        if sps["frame_mbs_only"]:
            info.update(scan_type="progressive", detail="SPS frame_mbs_only_flag=1: every picture is a complete frame.")
        elif self.field_pictures and self.frame_pictures:
            info.update(scan_type="interlaced", detail=f"Interlaced coding with mixed field pictures ({self.field_pictures}) and frame pictures ({self.frame_pictures}).")
        elif self.field_pictures:
            info.update(scan_type="interlaced", detail=f"Interlaced, coded as field pictures (PAFF): {self.field_pictures} field pictures.")
        elif sps["mbaff"]:
            info.update(scan_type="interlaced", detail=f"Interlaced, coded as MBAFF frames: {self.frame_pictures} frame pictures.")
        else:
            info.update(scan_type="interlaced", detail="SPS frame_mbs_only_flag=0 (interlaced tools enabled) but all pictures are plain frame pictures; the content may be progressive carried in an interlaced stream (PsF).")
        return info

    def _nal(self, nal: bytes) -> None:
        if not nal:
            return
        nal_type = nal[0] & 0x1F
        if nal_type == 9:
            self.aud_nals += 1
            self._finish_access_unit()
            self._open = self._off
        elif nal_type in (1, 5):
            first_mb, slice_type = _slice_header(nal[1:])
            if not self.aud_nals and first_mb == 0 and self.current_slices:
                self._finish_access_unit()
            if self._open is None and not self.current_slices:
                self._open = self._off
            self.current_slices += 1
            if self.current_slices == 1:
                self.current_structure = self._structure(nal)
            self.current_idr = self.current_idr or nal_type == 5
            if slice_type is not None:
                kind = self.SLICE_TYPES.get(slice_type % 5, "?")
                if self.current_type is None or kind == "B" or (kind == "P" and self.current_type == "I"):
                    self.current_type = kind
        elif nal_type == 6:
            self.sei_nals += 1
        elif nal_type == 7:
            self.sps_nals += 1
            info = parse_sps(nal)
            if info:
                self.sps[info["id"]] = info
        elif nal_type == 8:
            self.pps_nals += 1
            try:
                bits = _Bits(nal[1:].replace(b"\x00\x00\x03", b"\x00\x00"))
                pps_id = bits.ue()
                self.pps_sps[pps_id] = bits.ue()
            except IndexError:
                pass
        elif nal_type == 10:
            self.eos_nals += 1
        elif nal_type == 12:
            self.filler_nals += 1

    def _structure(self, nal: bytes) -> str | None:
        # first_mb, slice_type, pps_id, [colour_plane], frame_num, then field_pic_flag when interlaced tools are on.
        try:
            bits = _Bits(nal[1:].replace(b"\x00\x00\x03", b"\x00\x00"))
            bits.ue(), bits.ue()
            sps = self.sps.get(self.pps_sps.get(bits.ue(), -1)) or (next(iter(self.sps.values())) if len(self.sps) == 1 else None)
            if not sps:
                return None
            if sps["separate_colour_plane"]:
                bits.u(2)
            bits.u(sps["log2_max_frame_num"])
            if sps["frame_mbs_only"]:
                return "frame"
            if bits.u(1):
                try:
                    self.current_bottom = bool(bits.u(1))
                except IndexError:
                    self.current_bottom = None
                return "field"
            return "mbaff" if sps["mbaff"] else "frame"
        except IndexError:
            return None

    def _finish_access_unit(self) -> None:
        if not self.current_slices:
            return
        self.access_units += 1
        self.slice_histogram[self.current_slices] += 1
        self.picture_types["IDR" if self.current_idr else (self.current_type or "?")] += 1
        if self.au_log is not None:
            code = {"frame": "F", "mbaff": "M", "field": "B" if self.current_bottom else "T" if self.current_bottom is False else "F"}
            self.au_log.append((self._open if self._open is not None else self._off,
                                "IDR" if self.current_idr else (self.current_type or "?"), code.get(self.current_structure or "")))
        self._open = None
        self.current_bottom = None
        if self.current_structure == "field":
            self.field_pictures += 1
        elif self.current_structure in ("frame", "mbaff"):
            self.frame_pictures += 1
            self.mbaff_pictures += self.current_structure == "mbaff"
        self.current_structure = None
        if self.current_idr:
            self.idr_pictures += 1
            if self.last_idr_au is not None:
                self.gop_histogram[self.access_units - self.last_idr_au] += 1
            self.last_idr_au = self.access_units
        self.current_slices = 0
        self.current_idr = False
        self.current_type = None


class HevcScanner:
    """HEVC access units, picture types, slice segments, IRAP distances and SPS scan/format fields."""

    IRAP = {16: "BLA", 17: "BLA", 18: "BLA", 19: "IDR", 20: "IDR", 21: "CRA"}
    SLICE_TYPES = {0: "B", 1: "P", 2: "I"}

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.marker_tail = b""
        self.ga94_markers = 0
        self.flags: int | None = None
        self.sps_info: dict[str, Any] = {}
        self.pps: dict[int, tuple[bool, int]] = {}
        self.access_units = 0
        self.vps_nals = self.sps_nals = self.pps_nals = 0
        self.sei_nals = self.aud_nals = self.eos_nals = self.filler_nals = 0
        self.idr_pictures = self.cra_pictures = self.bla_pictures = 0
        self.leading_pictures = 0
        self.current_slices = 0
        self.current_kind: str | None = None
        self.slice_histogram: Counter[int] = Counter()
        self.gop_histogram: Counter[int] = Counter()
        self.picture_types: Counter[str] = Counter()
        self.temporal_ids: Counter[int] = Counter()
        self.last_irap_au: int | None = None
        self.au_log: list[tuple[int, str, str | None]] | None = None
        self.base = 0
        self._off = 0
        self._open: int | None = None

    @property
    def reorder_declared(self) -> int | None:
        return self.sps_info.get("max_num_reorder_pics")

    def feed(self, data: bytes | bytearray) -> None:
        markers = self.marker_tail + bytes(data)
        self.ga94_markers += markers.count(b"GA94")
        self.marker_tail = markers[-3:]
        self.buffer.extend(data)
        starts = _annexb_starts(self.buffer)
        if len(starts) < 2:
            if len(self.buffer) > 2_000_000:
                self.base += len(self.buffer) - 4
                del self.buffer[:-4]
            return
        for index in range(len(starts) - 1):
            start, prefix = starts[index]
            body = start + prefix
            limit = 256 if (self.buffer[body] >> 1) & 0x3F in (32, 33, 34) else 48
            self._off = self.base + start
            self._nal(bytes(self.buffer[body:min(starts[index + 1][0], body + limit)]))
        self.base += starts[-1][0]
        del self.buffer[:starts[-1][0]]

    def _nal(self, nal: bytes) -> None:
        if len(nal) < 3:
            return
        kind = (nal[0] >> 1) & 0x3F
        rbsp = nal[2:].replace(b"\x00\x00\x03", b"\x00\x00")
        if kind <= 31:
            self._slice(kind, (nal[1] & 7) - 1, rbsp)
        elif kind == 32:
            self.vps_nals += 1
        elif kind == 33:
            self.sps_nals += 1
            self._sps(rbsp)
        elif kind == 34:
            self.pps_nals += 1
            try:
                bits = _Bits(rbsp)
                pps_id = bits.ue()
                bits.ue()
                self.pps[pps_id] = (bool(bits.u(1)), (bits.u(1), bits.u(3))[1])
            except IndexError:
                pass
        elif kind == 35:
            self.aud_nals += 1
            self._finish_access_unit()
            self._open = self._off
        elif kind in (36, 37):
            self.eos_nals += 1
        elif kind == 38:
            self.filler_nals += 1
        elif kind in (39, 40):
            self.sei_nals += 1

    def _slice(self, kind: int, temporal_id: int, rbsp: bytes) -> None:
        try:
            bits = _Bits(rbsp)
            first = bits.u(1)
            if first:
                self._finish_access_unit()
                if self._open is None:
                    self._open = self._off
            self.current_slices += 1
            if not first:
                return
            self.temporal_ids[temporal_id] += 1
            if kind in self.IRAP:
                self.current_kind = self.IRAP[kind]
                return
            if kind in (6, 7, 8, 9):
                self.leading_pictures += 1
            if 16 <= kind <= 23:
                bits.u(1)
            pps = self.pps.get(bits.ue())
            if pps is None:
                self.current_kind = "before first PPS"  # capture started mid-GOP
                return
            # First segment of a picture: no dependent flag or address; skip the extra header bits.
            bits.u(pps[1])
            self.current_kind = self.SLICE_TYPES.get(bits.ue(), "?")
        except IndexError:
            self.current_kind = self.current_kind or "?"

    def _sps(self, rbsp: bytes) -> None:
        if len(rbsp) >= 7 and self.flags is None:
            self.flags = rbsp[6]
        if self.sps_info:
            return
        try:
            bits = _Bits(rbsp)
            bits.u(4)
            sub_layers = bits.u(3)
            bits.u(1)
            bits.u(2), bits.u(1)
            profile = bits.u(5)
            bits.u(32), bits.u(48)
            level = bits.u(8)
            present = [(bits.u(1), bits.u(1)) for _ in range(sub_layers)]
            if sub_layers:
                bits.u(2 * (8 - sub_layers))
            for profile_present, level_present in present:
                bits.u(88 if profile_present else 0)
                bits.u(8 if level_present else 0)
            bits.ue()
            chroma = bits.ue()
            if chroma == 3:
                bits.u(1)
            width, height = bits.ue(), bits.ue()
            self.sps_info = {
                "profile_idc": profile,
                "level": level / 30,
                "chroma_format": {0: "4:0:0", 1: "4:2:0", 2: "4:2:2", 3: "4:4:4"}.get(chroma, str(chroma)),
                "resolution": f"{width}x{height}",
            }
            if bits.u(1):  # conformance window crops the coded size
                sub_w, sub_h = (2, 2) if chroma == 1 else (2, 1) if chroma == 2 else (1, 1)
                left, right, top, bottom = bits.ue(), bits.ue(), bits.ue(), bits.ue()
                self.sps_info["resolution"] = f"{width - sub_w * (left + right)}x{height - sub_h * (top + bottom)}"
            self.sps_info["bit_depth"] = bits.ue() + 8
            bits.ue(), bits.ue()
            ordering = bits.u(1)  # sps_sub_layer_ordering_info_present_flag
            reorder = 0
            for _ in range(sub_layers + 1 if ordering else 1):
                bits.ue()
                reorder = bits.ue()
                bits.ue()
            self.sps_info["max_num_reorder_pics"] = reorder  # of the highest temporal sub-layer
        except IndexError:
            pass

    def _finish_access_unit(self) -> None:
        if not self.current_slices:
            return
        self.access_units += 1
        self.slice_histogram[self.current_slices] += 1
        kind = self.current_kind or "?"
        self.picture_types[kind] += 1
        if self.au_log is not None:
            self.au_log.append((self._open if self._open is not None else self._off, kind, None))
        self._open = None
        if kind in ("IDR", "CRA", "BLA"):
            self.idr_pictures += kind == "IDR"
            self.cra_pictures += kind == "CRA"
            self.bla_pictures += kind == "BLA"
            if self.last_irap_au is not None:
                self.gop_histogram[self.access_units - self.last_irap_au] += 1
            self.last_irap_au = self.access_units
        self.current_slices = 0
        self.current_kind = None

    def finish(self) -> dict[str, Any]:
        starts = _annexb_starts(self.buffer)
        if starts:
            start, prefix = starts[0]
            self._off = self.base + start
            self._nal(bytes(self.buffer[start + prefix:start + prefix + 256]))
        self._finish_access_unit()
        info: dict[str, Any] = {"source": "bitstream", "scan_type": "unknown"}
        if self.flags is None:
            info["detail"] = "No HEVC SPS found in the capture."
        else:
            progressive, interlaced = bool(self.flags & 0x80), bool(self.flags & 0x40)
            info.update(general_progressive_source_flag=progressive, general_interlaced_source_flag=interlaced,
                        frame_only_constraint=bool(self.flags & 0x10))
            if progressive and not interlaced:
                info.update(scan_type="progressive", detail="SPS general_progressive_source_flag=1, general_interlaced_source_flag=0.")
            elif interlaced and not progressive:
                info.update(scan_type="interlaced", detail="SPS general_interlaced_source_flag=1: interlaced source, coded as field pictures (field_seq).")
            else:
                info["detail"] = ("SPS declares both progressive and interlaced source flags (mixed or unspecified)."
                                  if progressive else "SPS leaves the source scan type unspecified (both source flags are 0).")
        return {
            "codec": "HEVC", "access_units": self.access_units, "vps_nals": self.vps_nals,
            "sps_nals": self.sps_nals, "pps_nals": self.pps_nals, "sei_nals": self.sei_nals,
            "aud_nals": self.aud_nals, "filler_nals": self.filler_nals, "eos_nals": self.eos_nals,
            "idr_pictures": self.idr_pictures, "cra_pictures": self.cra_pictures, "bla_pictures": self.bla_pictures,
            "leading_pictures": self.leading_pictures, "ga94_caption_markers": self.ga94_markers,
            "picture_types": dict(self.picture_types),
            "slices_per_picture": dict(sorted(self.slice_histogram.items())),
            "gop_lengths": dict(sorted(self.gop_histogram.items())),
            "temporal_ids": dict(sorted(self.temporal_ids.items())),
            "resolution": self.sps_info.get("resolution"), "sps": [self.sps_info] if self.sps_info else [],
            "scan": info,
        }


VVC_GCI_FLAG_BITS = 71


class VvcScanner:
    """VVC (H.266) access units, IRAP/GDR pictures, intra/inter pictures, temporal layers and SPS fields."""

    IRAP = {7: "IDR", 8: "IDR", 9: "CRA", 10: "GDR"}
    PROFILES = {1: "Main 10", 65: "Main 10 Still Picture", 33: "Main 10 4:4:4", 97: "Main 10 4:4:4 Still Picture",
                17: "Multilayer Main 10", 49: "Multilayer Main 10 4:4:4"}

    def __init__(self) -> None:
        self.buffer = bytearray()
        self.sps_info: dict[str, Any] = {}
        self.counts: Counter[str] = Counter()
        self.access_units = 0
        self.current_slices = 0
        self.current_kind: str | None = None
        self.current_non_ref = False
        self.picture_types: Counter[str] = Counter()
        self.slice_histogram: Counter[int] = Counter()
        self.gop_histogram: Counter[int] = Counter()
        self.temporal_ids: Counter[int] = Counter()
        self.non_reference = 0
        self.leading_pictures = 0
        self.last_irap_au: int | None = None
        self.au_log: list[tuple[int, str, str | None]] | None = None
        self.base = 0
        self._off = 0
        self._open: int | None = None

    reorder_declared = None  # sps_max_num_reorder_pics is not parsed for VVC

    def feed(self, data: bytes | bytearray) -> None:
        self.buffer.extend(data)
        starts = _annexb_starts(self.buffer)
        if len(starts) < 2:
            if len(self.buffer) > 2_000_000:
                self.base += len(self.buffer) - 4
                del self.buffer[:-4]
            return
        for index in range(len(starts) - 1):
            start, prefix = starts[index]
            body = start + prefix
            limit = 256 if len(self.buffer) > body + 1 and (self.buffer[body + 1] >> 3) == 15 else 48
            self._off = self.base + start
            self._nal(bytes(self.buffer[body:min(starts[index + 1][0], body + limit)]))
        self.base += starts[-1][0]
        del self.buffer[:starts[-1][0]]

    def _nal(self, nal: bytes) -> None:
        # PES start codes (0x000001E0..) also match; forbidden_zero_bit rejects them.
        if len(nal) < 3 or nal[0] & 0x80:
            return
        kind, temporal_id = nal[1] >> 3, (nal[1] & 7) - 1
        rbsp = nal[2:].replace(b"\x00\x00\x03", b"\x00\x00")
        if kind <= 11:
            self.counts["slice"] += 1
            try:
                in_slice = _Bits(rbsp).u(1)
            except IndexError:
                in_slice = 0
            if in_slice:
                self._finish_access_unit()
                if self._open is None:
                    self._open = self._off
                self._picture_header(rbsp, 1, kind)
            self._slice(kind, temporal_id)
        elif kind == 19:
            self.counts["picture_header"] += 1
            self._finish_access_unit()
            if self._open is None:
                self._open = self._off
            self._picture_header(rbsp, 0, None)
        elif kind == 20:
            self.counts["aud"] += 1
            self._finish_access_unit()
            self._open = self._off
        else:
            name = {12: "opi", 13: "dci", 14: "vps", 15: "sps", 16: "pps", 17: "aps", 18: "aps", 21: "eos",
                    22: "eob", 23: "sei", 24: "sei", 25: "filler"}.get(kind)
            if name:
                self.counts[name] += 1
            if kind == 15 and not self.sps_info:
                self._sps(rbsp)

    def _picture_header(self, rbsp: bytes, offset: int, kind: int | None) -> None:
        try:
            bits = _Bits(rbsp)
            bits.u(offset)
            irap_or_gdr, non_ref = bits.u(1), bits.u(1)
            if irap_or_gdr:
                bits.u(1)
            inter = bits.u(1)
            intra = bits.u(1) if inter else 1
            self.current_kind = "I" if not inter else "P/B" if not intra else "P/B (intra allowed)"
            self.current_non_ref = bool(non_ref)
        except IndexError:
            self.current_kind = "?"

    def _slice(self, kind: int, temporal_id: int) -> None:
        if not self.current_slices:
            self.temporal_ids[temporal_id] += 1
            if kind in self.IRAP:
                self.current_kind = self.IRAP[kind]
            elif kind in (2, 3):
                self.leading_pictures += 1
        self.current_slices += 1

    def _sps(self, rbsp: bytes) -> None:
        try:
            bits = _Bits(rbsp)
            bits.u(4), bits.u(4)
            sublayers = bits.u(3)
            chroma = bits.u(2)
            bits.u(2)
            info: dict[str, Any] = {"chroma_format": {0: "4:0:0", 1: "4:2:0", 2: "4:2:2", 3: "4:4:4"}[chroma]}
            if bits.u(1):  # sps_ptl_dpb_hrd_params_present_flag
                profile, tier, level = bits.u(7), bits.u(1), bits.u(8)
                frame_only, _ = bits.u(1), bits.u(1)
                info.update(profile=self.PROFILES.get(profile, f"profile_idc {profile}"),
                            tier="High" if tier else "Main", level=f"{level // 16}.{(level % 16) // 3}",
                            frame_only_constraint=bool(frame_only))
                if bits.u(1):  # gci_present_flag: constraint flags, then extra bits
                    bits.u(VVC_GCI_FLAG_BITS)
                    bits.u(bits.u(8))
                while bits.pos % 8:
                    bits.u(1)
                present = [bits.u(1) for _ in range(sublayers)]
                while bits.pos % 8:
                    bits.u(1)
                bits.u(8 * sum(present))
                bits.u(32 * bits.u(8))
            bits.u(1)  # sps_gdr_enabled_flag
            if bits.u(1):  # sps_ref_pic_resampling_enabled_flag
                bits.u(1)
            width, height = bits.ue(), bits.ue()
            info["resolution"] = f"{width}x{height}"
            if bits.u(1):
                sub_w, sub_h = (2, 2) if chroma == 1 else (2, 1) if chroma == 2 else (1, 1)
                left, right, top, bottom = bits.ue(), bits.ue(), bits.ue(), bits.ue()
                info["resolution"] = f"{width - sub_w * (left + right)}x{height - sub_h * (top + bottom)}"
            if not bits.u(1):  # without subpictures the bit depth follows directly
                info["bit_depth"] = bits.ue() + 8
            self.sps_info = info
        except (IndexError, KeyError):
            pass

    def _finish_access_unit(self) -> None:
        if not self.current_slices:
            return
        self.access_units += 1
        self.slice_histogram[self.current_slices] += 1
        kind = self.current_kind or "?"
        self.picture_types[kind] += 1
        if self.au_log is not None:
            self.au_log.append((self._open if self._open is not None else self._off, kind, None))
        self._open = None
        self.non_reference += self.current_non_ref
        if kind in ("IDR", "CRA", "GDR"):
            if self.last_irap_au is not None:
                self.gop_histogram[self.access_units - self.last_irap_au] += 1
            self.last_irap_au = self.access_units
        self.current_slices, self.current_kind, self.current_non_ref = 0, None, False

    def finish(self) -> dict[str, Any]:
        starts = _annexb_starts(self.buffer)
        if starts:
            start, prefix = starts[0]
            self._off = self.base + start
            self._nal(bytes(self.buffer[start + prefix:start + prefix + 256]))
        self._finish_access_unit()
        scan: dict[str, Any] = {"source": "bitstream", "scan_type": "unknown",
                                "detail": "No VVC SPS found in the capture."}
        if self.sps_info.get("frame_only_constraint"):
            scan.update(scan_type="progressive", detail="SPS ptl_frame_only_constraint_flag=1: every picture is a frame.")
        elif self.sps_info:
            scan["detail"] = "SPS allows field coding (ptl_frame_only_constraint_flag=0); see the PMT descriptor and FFprobe."
        return {
            "codec": "VVC", "access_units": self.access_units,
            "vps_nals": self.counts["vps"], "sps_nals": self.counts["sps"], "pps_nals": self.counts["pps"],
            "aps_nals": self.counts["aps"], "picture_header_nals": self.counts["picture_header"],
            "sei_nals": self.counts["sei"], "aud_nals": self.counts["aud"], "filler_nals": self.counts["filler"],
            "eos_nals": self.counts["eos"],
            "idr_pictures": self.picture_types["IDR"], "cra_pictures": self.picture_types["CRA"],
            "gdr_pictures": self.picture_types["GDR"], "leading_pictures": self.leading_pictures,
            "non_reference_pictures": self.non_reference,
            "picture_types": dict(self.picture_types),
            "slices_per_picture": dict(sorted(self.slice_histogram.items())),
            "gop_lengths": dict(sorted(self.gop_histogram.items())),
            "temporal_ids": dict(sorted(self.temporal_ids.items())),
            "resolution": self.sps_info.get("resolution"), "sps": [self.sps_info] if self.sps_info else [],
            "scan": scan,
        }


class Mpeg2Scanner:
    PICTURE_TYPES = {1: "I", 2: "P", 3: "B", 4: "D"}
    STRUCTURES = {1: "top field", 2: "bottom field", 3: "frame"}

    def __init__(self) -> None:
        self.tail = b""
        self.sequence_headers = 0
        self.gop_headers = 0
        self.closed_gops = 0
        self.pictures = 0
        self.picture_types: Counter[str] = Counter()
        self.structures: Counter[str] = Counter()
        self.progressive_frames = 0
        self.progressive_sequence: bool | None = None
        self.top_field_first = 0
        self.repeat_first_field = 0
        self.vbv_bytes: int | None = None
        self.frame_rate: float | None = None
        self.bit_rate_bps: int | None = None
        self.resolution: str | None = None
        self.ga94_markers = 0
        self.gop_histogram: Counter[int] = Counter()
        self.last_i: int | None = None
        self.au_log: list[tuple[int, str, str | None]] | None = None
        self.fed = 0                # bytes fed so far
        self.low_delay: bool | None = None
        self._open: int | None = None
        self._last_abs = -1

    @property
    def reorder_declared(self) -> int | None:
        if self.low_delay:
            return 0
        return 1 if self.picture_types.get("B") else (0 if self.pictures else None)

    FRAME_RATES = {1: 24000 / 1001, 2: 24.0, 3: 25.0, 4: 30000 / 1001, 5: 30.0, 6: 50.0, 7: 60000 / 1001, 8: 60.0}

    def feed(self, data: bytes | bytearray) -> None:
        buf = self.tail + bytes(data)
        self.ga94_markers += buf.count(b"GA94") - self.tail.count(b"GA94")
        origin = self.fed - len(self.tail)      # absolute ES offset of buf[0]
        self.fed += len(data)
        pos = buf.find(b"\x00\x00\x01")
        while pos >= 0 and pos + 12 <= len(buf):
            code = buf[pos + 3]
            absolute = origin + pos
            if code in (0xB3, 0xB8, 0x00):
                if absolute <= self._last_abs:  # the 12-byte tail is scanned twice: log a header once
                    pos = buf.find(b"\x00\x00\x01", pos + 3)
                    continue
                self._last_abs = absolute
            if code in (0xB3, 0xB8) and self._open is None:
                self._open = absolute
            if code == 0xB3:
                self.sequence_headers += 1
                self.resolution = f"{(buf[pos + 4] << 4) | (buf[pos + 5] >> 4)}x{((buf[pos + 5] & 0x0F) << 8) | buf[pos + 6]}"
                self.frame_rate = self.FRAME_RATES.get(buf[pos + 7] & 0x0F)
                bit_rate = (buf[pos + 8] << 10) | (buf[pos + 9] << 2) | (buf[pos + 10] >> 6)
                self.bit_rate_bps = None if bit_rate == 0x3FFFF else bit_rate * 400
                self.vbv_bytes = (((buf[pos + 10] & 0x1F) << 5) | (buf[pos + 11] >> 3)) * 2048
            elif code == 0xB8:
                self.gop_headers += 1
                self.closed_gops += bool(buf[pos + 7] & 0x40)
            elif code == 0x00:
                kind = self.PICTURE_TYPES.get((buf[pos + 5] >> 3) & 7, "?")
                self.pictures += 1
                self.picture_types[kind] += 1
                if self.au_log is not None:
                    self.au_log.append((self._open if self._open is not None else absolute, kind, None))
                self._open = None
                if kind == "I":
                    if self.last_i is not None:
                        self.gop_histogram[self.pictures - self.last_i] += 1
                    self.last_i = self.pictures
            elif code == 0xB5:
                extension = buf[pos + 4] >> 4
                if extension == 1:
                    self.progressive_sequence = bool(buf[pos + 5] & 0x08)
                    self.low_delay = bool(buf[pos + 9] & 0x80)
                elif extension == 8:
                    self.structures[self.STRUCTURES.get(buf[pos + 6] & 3, "?")] += 1
                    if self.au_log:
                        structure = buf[pos + 6] & 3
                        code_st = "R" if structure == 3 and buf[pos + 7] & 0x02 else {1: "T", 2: "B", 3: "F"}.get(structure)
                        last = self.au_log[-1]
                        self.au_log[-1] = (last[0], last[1], code_st)
                    self.top_field_first += bool(buf[pos + 7] & 0x80)
                    self.repeat_first_field += bool(buf[pos + 7] & 0x02)
                    self.progressive_frames += bool(buf[pos + 8] & 0x80)
            pos = buf.find(b"\x00\x00\x01", pos + 3)
        self.tail = buf[-12:]

    def scan_info(self) -> dict[str, Any]:
        fields = self.structures.get("top field", 0) + self.structures.get("bottom field", 0)
        frames = self.structures.get("frame", 0)
        info: dict[str, Any] = {"source": "bitstream", "progressive_sequence": self.progressive_sequence,
                                "field_pictures": fields, "frame_pictures": frames,
                                "progressive_frames": self.progressive_frames, "frame_rate": self.frame_rate,
                                "top_field_first": self.top_field_first, "repeat_first_field": self.repeat_first_field}
        if self.progressive_sequence:
            info.update(scan_type="progressive", detail="Sequence extension progressive_sequence=1: all pictures are progressive frames.")
        elif self.progressive_sequence is None:
            info.update(scan_type="unknown", detail="No MPEG-2 sequence extension found (MPEG-1 style stream or capture started mid-GOP).")
        elif fields:
            info.update(scan_type="interlaced", detail=f"Interlaced: {fields} field pictures, {frames} frame pictures.")
        elif frames and self.progressive_frames == frames:
            info.update(scan_type="progressive", detail="progressive_sequence=0 but every frame is flagged progressive_frame=1: progressive content in an interlaced-capable stream.")
        elif self.progressive_frames == 0:
            first = "top field first" if self.top_field_first >= frames / 2 else "bottom field first"
            info.update(scan_type="interlaced", detail=f"Interlaced frame pictures, {first} ({self.top_field_first} of {frames} frames flagged top_field_first).")
        else:
            info.update(scan_type="mixed", detail=f"{self.progressive_frames} of {frames} frame pictures are flagged progressive_frame=1; the rest are interlaced (film/video mix).")
        return info

    def finish(self) -> dict[str, Any]:
        return {
            "codec": "MPEG-2", "resolution": self.resolution, "sequence_headers": self.sequence_headers,
            "gop_headers": self.gop_headers, "closed_gops": self.closed_gops, "pictures": self.pictures,
            "picture_types": dict(self.picture_types), "picture_structures": dict(self.structures),
            "progressive_sequence": self.progressive_sequence, "progressive_frames": self.progressive_frames,
            "ga94_caption_markers": self.ga94_markers, "gop_lengths": dict(sorted(self.gop_histogram.items())),
            "scan": self.scan_info(), "vbv_buffer_bytes": self.vbv_bytes, "bit_rate_bps": self.bit_rate_bps,
        }


def iter_ts_packets(path: Path, chunk_size: int = 188 * 4096) -> Iterable[bytes]:
    carry = b""
    with path.open("rb") as handle:
        while chunk := handle.read(chunk_size):
            data = carry + chunk
            offset = data.find(b"\x47")
            if offset < 0:
                carry = data[-187:]
                continue
            data = data[offset:]
            complete = len(data) // 188 * 188
            for pos in range(0, complete, 188):
                yield data[pos:pos + 188]
            carry = data[complete:]


def ffprobe_info(path: Path) -> dict[str, Any]:
    ffprobe = shutil.which("ffprobe")
    if not ffprobe:
        return {"error": "ffprobe not installed"}
    process = subprocess.run(
        [ffprobe, "-v", "error", "-show_programs", "-show_streams", "-show_format", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=180, check=False,
    )
    if process.returncode != 0:
        return {"error": process.stderr.strip()}
    return json.loads(process.stdout)


PES_SCANNERS = {"av1": Av1Scanner, "jpegxs": JpegXsScanner, "ac4": Ac4Scanner, "mpegh": MpeghScanner,
                "ac3": Ac3Scanner, "eac3": Ac3Scanner}


AUDIO_FRAME_CODECS = ("aac", "aac-latm", "mpeg-audio", "ac3", "eac3")


class _NoScanner:
    """PES consumer that only lets a PesAssembler hand payloads to its tap."""

    def pes(self, payload: bytes) -> None:
        pass

    def finish(self) -> dict[str, Any]:
        return {}


def _audio_tap(codec: str, rows: dict[int, tuple[int, int, int | None]]) -> Callable[[int, bytes], None]:
    def tap(index: int, payload: bytes) -> None:
        found = audio_frames(codec, payload)
        if found is not None:
            rows[index] = found
    return tap


def analyze_file(path: str | Path, progress: Callable[[float], None] | None = None) -> dict[str, Any]:
    file_path = Path(path).resolve()
    size = file_path.stat().st_size
    analyzer = TsAnalyzer(keep_history=True)
    scanners: dict[int, Any] = {}
    pes_scanners: dict[int, Any] = {}
    pending: dict[int, bytearray] = defaultdict(bytearray)
    fed: dict[int, int] = defaultdict(int)                       # video PID -> ES bytes fed so far
    es_offsets: dict[int, list[tuple[int, int]]] = defaultdict(list)   # video PID -> (ES offset at PES start, PUSI packet)
    audio_rows: dict[int, dict[int, tuple[int, int, int | None]]] = {}
    audio_only: dict[int, PesAssembler] = {}
    for packet in iter_ts_packets(file_path):
        analyzer.feed_packet(packet)
        pid = ((packet[1] & 0x1F) << 8) | packet[2]
        stream = analyzer.streams.get(pid)
        if not stream or not (packet[3] >> 4) & 1:
            pass
        elif stream.get("codec") in PES_SCANNERS:
            if pid not in pes_scanners:
                tap = None
                if stream.get("codec") in AUDIO_FRAME_CODECS and stream["kind"] == "audio":
                    tap = _audio_tap(stream["codec"], audio_rows.setdefault(pid, {}))
                pes_scanners[pid] = PesAssembler(PES_SCANNERS[stream["codec"]](), tap)
            pes_scanners[pid].packet(packet, analyzer.packets - 1)
        elif stream["stream_type"] in (0x1B, 0x24, 0x33, 0x02, 0x01):
            if pid not in scanners:
                scanners[pid] = {0x1B: H264Scanner, 0x24: HevcScanner, 0x33: VvcScanner}.get(stream["stream_type"], Mpeg2Scanner)()
                scanners[pid].au_log = []
            offset = 4 + (packet[4] + 1 if (packet[3] >> 4) & 2 else 0)
            if offset < 188:
                if packet[1] & 0x40:
                    es_offsets[pid].append((fed[pid], analyzer.packets - 1))
                fed[pid] += 188 - offset
                buf = pending[pid]
                buf.extend(packet[offset:])
                if len(buf) >= 1 << 20:
                    scanners[pid].feed(buf)
                    buf.clear()
        elif stream.get("codec") in AUDIO_FRAME_CODECS and stream["kind"] == "audio":
            if pid not in audio_only:
                audio_only[pid] = PesAssembler(_NoScanner(), _audio_tap(stream["codec"], audio_rows.setdefault(pid, {})))
            audio_only[pid].packet(packet, analyzer.packets - 1)
        if progress and analyzer.packets % 200_000 == 0:
            progress(min(analyzer.packets * 188 / max(size, 1), 0.99))
    for pid, buf in pending.items():
        if buf:
            scanners[pid].feed(buf)
    for assembler in audio_only.values():
        assembler.flush()
    analyzer.finish()
    structure = {pid: scanner.finish() for pid, scanner in scanners.items()}
    audio_structure = {}
    for pid, assembler in pes_scanners.items():
        summary = assembler.finish()
        if analyzer.streams[pid]["kind"] == "video":
            structure[pid] = summary
        else:
            audio_structure[pid] = summary
    probe = ffprobe_info(file_path)
    graphs = analyzer.graphs(_buffer_hints(analyzer, structure))
    video_scan = _video_scan(analyzer, structure, probe)
    pes_table = analyzer.build_pes_table(
        {pid: join_access_units(scanner.au_log, es_offsets[pid]) for pid, scanner in scanners.items()},
        audio_rows, video_scan, {pid: scanner.reorder_declared for pid, scanner in scanners.items()})
    result = analyzer.snapshot()
    result.pop("bitrate_bps")
    result.update({
        "path": str(file_path),
        "name": file_path.name,
        "size": size,
        "duration_s": analyzer.duration_s(),
        "ts_bitrate_bps": analyzer.ts_bitrate(),
        "ts_bitrate_min_bps": (analyzer.ts_bitrate_range() or (None, None))[0],
        "ts_bitrate_max_bps": (analyzer.ts_bitrate_range() or (None, None))[1],
        "pcr_count": analyzer.pcr_count,
        "pcr_interval_max_ms": analyzer.pcr_interval_max_ms,
        "pcr_over_40ms": analyzer.pcr_over_40ms,
        "pcr_accuracy": analyzer.pcr_accuracy(),
        "timing_issues": analyzer.timing.report(),
        "sections": analyzer.section_list(),
        "pat": analyzer.pat,
        "pmts": list(analyzer.pmts.values()),
        "sdt": analyzer.sdt,
        "table_versions": analyzer.table_versions,
        "pids": analyzer.pid_table(),
        "scte35": analyzer.scte35,
        "alarms": [asdict(alarm) for alarm in analyzer.alarms],
        "video_structure": structure,
        "audio_structure": audio_structure,
        "video_scan": video_scan,
        "graphs": graphs,
        "ffprobe": probe,
        "pes_table": pes_table,
        "analyzer_version": 9,
    })
    if progress:
        progress(1.0)
    return result


# Table A-1 MaxCPB per level_idc, in units of cpbBrVclFactor bits.
H264_MAX_CPB = {9: 350, 10: 175, 11: 500, 12: 1000, 13: 2000, 20: 2000, 21: 4000, 22: 4000, 30: 10000, 31: 14000,
                32: 20000, 40: 25000, 41: 62500, 42: 62500, 50: 135000, 51: 240000, 52: 240000, 60: 240000,
                61: 480000, 62: 800000}
H264_VCL_FACTOR = {100: 1250, 110: 3000, 122: 4000, 244: 4000, 44: 4000}


def _buffer_hints(analyzer: TsAnalyzer, structure: dict[int, dict[str, Any]]) -> dict[int, dict[str, Any]]:
    hints: dict[int, dict[str, Any]] = {}
    for pid, info in structure.items():
        if info.get("codec") == "MPEG-2" and info.get("vbv_buffer_bytes"):
            hints[pid] = {"limit_bytes": info["vbv_buffer_bytes"], "limit_source": "MPEG-2 sequence header vbv_buffer_size"}
        elif info.get("codec") == "H.264" and info.get("sps"):
            sps = info["sps"][0]
            if sps.get("cpb_size_bits"):
                hints[pid] = {"limit_bytes": sps["cpb_size_bits"] // 8, "limit_source": "SPS HRD cpb_size"}
            elif sps["level_idc"] in H264_MAX_CPB:
                bits = H264_MAX_CPB[sps["level_idc"]] * H264_VCL_FACTOR.get(sps["profile_idc"], 1000)
                hints[pid] = {"limit_bytes": bits // 8, "limit_source": f"H.264 level {sps['level_idc'] / 10:g} MaxCPB (Table A-1), informative"}
    return hints  # audio is left without a size line: its PES packets hold several frames, which the per-PES model cannot split


def _video_scan(analyzer: TsAnalyzer, structure: dict[int, dict[str, Any]], probe: dict[str, Any]) -> dict[int, dict[str, Any]]:
    """Per video PID: progressive or interlaced, from the bitstream where possible, else from FFprobe."""
    streams = {int(s["id"], 16): s for s in probe.get("streams", []) if str(s.get("id", "")).startswith("0x")}
    order = {"progressive": "progressive", "tt": "top field first", "tb": "top field first",
             "bb": "bottom field first", "bt": "bottom field first"}
    rows: dict[int, dict[str, Any]] = {}
    for pid, stream in analyzer.streams.items():
        if stream["kind"] != "video":
            continue
        found = streams.get(pid, {})
        scan = dict((structure.get(pid) or {}).get("scan") or {})
        field_order = found.get("field_order")
        if scan.get("scan_type", "unknown") == "unknown":
            kind = "progressive" if field_order == "progressive" else "interlaced" if field_order in order else "unknown"
            scan = {"source": "ffprobe", "scan_type": kind,
                    "detail": f"FFprobe field_order={field_order}; this codec is not parsed at bitstream level." if field_order
                    else "Scan type could not be determined (no SPS or sequence extension in the capture)."}
        rate = scan.get("frame_rate") or _fraction(found.get("avg_frame_rate")) or _fraction(found.get("r_frame_rate"))
        rows[pid] = {"pid": pid, "codec": stream["stream_type_name"], **scan, "frame_rate": rate,
                     "resolution": (structure.get(pid) or {}).get("resolution")
                     or (f"{found['width']}x{found['height']}" if found.get("width") else None),
                     "ffprobe_field_order": field_order, "field_dominance": order.get(field_order)}
    return rows


def _fraction(value: Any) -> float | None:
    try:
        numerator, _, denominator = str(value).partition("/")
        return round(float(numerator) / float(denominator or 1), 3) if float(denominator or 1) else None
    except ValueError:
        return None
