"""Bitstream summaries for codecs that are analysed from complete PES payloads (no decoding)."""

from __future__ import annotations

import re
from collections import Counter
from typing import Any

from .psi import CICP_LAYOUTS, MPEGH_PROFILES


class Bits:
    def __init__(self, data: bytes, pos: int = 0) -> None:
        self.data, self.pos = data, pos * 8

    def u(self, count: int) -> int:
        value = 0
        for _ in range(count):
            if self.pos >= len(self.data) * 8:
                raise IndexError("bitstream ended")
            value = (value << 1) | ((self.data[self.pos >> 3] >> (7 - (self.pos & 7))) & 1)
            self.pos += 1
        return value

    def uvlc(self) -> int:
        zeros = 0
        while not self.u(1):
            zeros += 1
            if zeros >= 32:
                raise IndexError("invalid uvlc")
        return (1 << zeros) - 1 + self.u(zeros)


class PesAssembler:
    """Collects one PES payload per PUSI and hands it (without the PES header) to a scanner."""

    def __init__(self, scanner: Any, tap: Any = None) -> None:
        self.scanner = scanner
        self.tap = tap                  # optional callback(pusi_packet_index, payload_without_pes_header)
        self.buffer = bytearray()
        self.started = False
        self.start_index: int | None = None

    def packet(self, packet: bytes, index: int | None = None) -> None:
        offset = 4 + (packet[4] + 1 if packet[3] & 0x20 else 0)
        if offset >= 188:
            return
        if packet[1] & 0x40:
            self.flush()
            self.started = True
            self.start_index = index
        if self.started:
            self.buffer += packet[offset:]
            if len(self.buffer) > 8 << 20:  # a broken stream must not grow without bound
                self.buffer.clear()
                self.started = False

    def flush(self) -> None:
        data = bytes(self.buffer)
        self.buffer.clear()
        if len(data) >= 9 and data[:3] == b"\x00\x00\x01":
            payload = data[9 + data[8]:]
            self.scanner.pes(payload)
            if self.tap is not None and self.start_index is not None:
                self.tap(self.start_index, payload)

    def finish(self) -> dict[str, Any]:
        self.flush()
        return self.scanner.finish()


def _stats(values: list[int]) -> dict[str, Any] | None:
    if not values:
        return None
    return {"min": min(values), "avg": round(sum(values) / len(values)), "max": max(values)}


# ------------------------------------------------------------------ AV1
OBU_NAMES = {1: "sequence_header", 2: "temporal_delimiter", 3: "frame_header", 4: "tile_group", 5: "metadata",
             6: "frame", 7: "redundant_frame_header", 8: "tile_list", 15: "padding"}
AV1_FRAME_TYPES = {0: "KEY", 1: "INTER", 2: "INTRA_ONLY", 3: "SWITCH"}
TRANSFER_HDR = {16: "PQ (HDR10)", 18: "HLG"}


def _leb128(data: bytes, pos: int) -> tuple[int, int]:
    value = 0
    for i in range(8):
        if pos + i >= len(data):
            raise IndexError("leb128 truncated")
        byte = data[pos + i]
        value |= (byte & 0x7F) << (7 * i)
        if not byte & 0x80:
            return value, pos + i + 1
    raise IndexError("leb128 too long")


def _unescape(data: bytes) -> bytes:
    return data.replace(b"\x00\x00\x03", b"\x00\x00")


class Av1Scanner:
    """AV1 OBUs from TS: start-code framing (AOM TS carriage) or low-overhead OBUs with size fields."""

    def __init__(self) -> None:
        self.obus: Counter[str] = Counter()
        self.frame_types: Counter[str] = Counter()
        self.temporal_units = 0
        self.shown = self.hidden = self.show_existing = self.displayed = 0
        self.key_distance: Counter[int] = Counter()
        self.last_key: int | None = None
        self.temporal_ids: Counter[int] = Counter()
        self.sequence: dict[str, Any] = {}
        self.reduced = False
        self.framing: str | None = None
        self.errors = 0

    def pes(self, payload: bytes) -> None:
        if payload[:3] == b"\x00\x00\x01" or payload[:4] == b"\x00\x00\x00\x01":
            self.framing = "start codes (AOM TS carriage)"
            # Each OBU's size field bounds it, so a 4-byte start code's extra zero is ignored.
            for part in payload.split(b"\x00\x00\x01")[1:]:
                try:
                    self._obu(_unescape(part), sized=False)
                except IndexError:
                    self.errors += 1
        else:
            self.framing = self.framing or "low-overhead OBUs (size fields)"
            pos = 0
            try:
                while pos < len(payload):
                    pos = self._obu(payload, pos=pos, sized=True)
            except IndexError:
                self.errors += 1

    def _obu(self, data: bytes, pos: int = 0, sized: bool = False) -> int:
        if pos >= len(data):
            return len(data)
        header = data[pos]
        if header & 0x80:
            self.errors += 1
            return len(data)
        kind, extension, has_size = (header >> 3) & 15, bool(header & 4), bool(header & 2)
        cursor = pos + 1
        temporal_id = None
        if extension:
            temporal_id = data[cursor] >> 5
            cursor += 1
        if has_size:
            size, cursor = _leb128(data, cursor)
        elif sized:
            raise IndexError("OBU without size field in a low-overhead stream")
        else:
            size = len(data) - cursor
        body = data[cursor:cursor + size]
        self.obus[OBU_NAMES.get(kind, f"type {kind}")] += 1
        if kind == 2:
            self.temporal_units += 1
        elif kind == 1 and not self.sequence:
            self._sequence(body)
        elif kind in (3, 6):
            if temporal_id is not None:
                self.temporal_ids[temporal_id] += 1
            self._frame_header(body)
        return cursor + size

    def _sequence(self, body: bytes) -> None:
        try:
            b = Bits(body)
            profile, still, reduced = b.u(3), b.u(1), b.u(1)
            self.reduced = bool(reduced)
            info: dict[str, Any] = {"seq_profile": profile, "profile": {0: "Main", 1: "High", 2: "Professional"}.get(profile, profile),
                                    "still_picture": bool(still)}
            if reduced:
                info["seq_level_idx"] = b.u(5)
            else:
                decoder_model = False
                buffer_delay_bits = 0
                if b.u(1):  # timing_info_present_flag
                    units, scale = b.u(32), b.u(32)
                    if scale and units:
                        info["frame_rate"] = round(scale / units, 3)
                    if b.u(1):
                        ticks = b.uvlc() + 1
                        if "frame_rate" in info:
                            info["frame_rate"] = round(scale / (units * ticks), 3)
                    decoder_model = bool(b.u(1))
                    if decoder_model:
                        buffer_delay_bits = b.u(5) + 1
                        b.u(32), b.u(5), b.u(5)
                initial_delay = b.u(1)
                for index in range(b.u(5) + 1):
                    b.u(12)
                    level = b.u(5)
                    tier = b.u(1) if level > 7 else 0
                    if index == 0:
                        info.update(seq_level_idx=level, tier="High" if tier else "Main")
                    if decoder_model and b.u(1):
                        b.u(2 * buffer_delay_bits + 1)
                    if initial_delay and b.u(1):
                        b.u(4)
            level = info.get("seq_level_idx")
            if level is not None and level < 24:
                info["level"] = f"{2 + (level >> 2)}.{level & 3}"
            width_bits, height_bits = b.u(4) + 1, b.u(4) + 1
            info["resolution"] = f"{b.u(width_bits) + 1}x{b.u(height_bits) + 1}"
            if not reduced and b.u(1):  # frame_id_numbers_present_flag
                b.u(7)
            b.u(3)  # superblock size, filter intra, intra edge filter
            if not reduced:
                b.u(4)  # interintra, masked compound, warped motion, dual filter
                order_hint = b.u(1)
                if order_hint:
                    b.u(2)
                screen = 2 if b.u(1) else b.u(1)
                if screen and not b.u(1):
                    b.u(1)
                if order_hint:
                    b.u(3)
            b.u(3)  # superres, cdef, restoration
            high = b.u(1)
            depth = (12 if b.u(1) else 10) if profile == 2 and high else 10 if high else 8
            mono = b.u(1) if profile != 1 else 0
            info.update(bit_depth=depth, monochrome=bool(mono))
            if b.u(1):  # color_description_present_flag
                primaries, transfer, matrix = b.u(8), b.u(8), b.u(8)
                info.update(color_primaries=primaries, transfer_characteristics=transfer, matrix_coefficients=matrix,
                            dynamic_range=TRANSFER_HDR.get(transfer, "SDR"))
            self.sequence = info
        except IndexError:
            self.errors += 1

    def _frame_header(self, body: bytes) -> None:
        try:
            b = Bits(body)
            if self.reduced:
                kind, show = "KEY", 1
            else:
                if b.u(1):
                    self.show_existing += 1
                    self.displayed += 1
                    return
                kind, show = AV1_FRAME_TYPES[b.u(2)], b.u(1)
            self.frame_types[kind] += 1
            if show:
                self.shown += 1
                self.displayed += 1
            else:
                self.hidden += 1
            if kind == "KEY" and show:
                if self.last_key is not None:
                    self.key_distance[self.displayed - self.last_key] += 1
                self.last_key = self.displayed
        except IndexError:
            self.errors += 1

    def finish(self) -> dict[str, Any]:
        return {
            "codec": "AV1", "framing": self.framing, "access_units": self.temporal_units,
            "picture_types": dict(self.frame_types), "displayed_frames": self.displayed, "shown_frames": self.shown,
            "hidden_frames": self.hidden,
            "show_existing_frames": self.show_existing, "gop_lengths": dict(sorted(self.key_distance.items())),
            "temporal_ids": dict(sorted(self.temporal_ids.items())), "obus": dict(self.obus),
            "sequence_header": self.sequence, "resolution": self.sequence.get("resolution"),
            "parse_errors": self.errors,
            "scan": {"source": "bitstream", "scan_type": "progressive" if self.sequence else "unknown",
                     "detail": "AV1 codes progressive frames only." if self.sequence else "No AV1 sequence header found."},
        }


# ------------------------------------------------------------------ JPEG XS
class JpegXsScanner:
    """JPEG XS codestreams (ISO/IEC 21122-1): SOC/CAP/PIH markers per access unit."""

    def __init__(self) -> None:
        self.frames = 0
        self.sizes: list[int] = []
        self.header: dict[str, Any] = {}
        self.jxes = 0
        self.errors = 0

    def pes(self, payload: bytes) -> None:
        if payload[4:8] == b"jxes":
            self.jxes += 1
        soc = payload.find(b"\xff\x10\xff\x50")
        if soc < 0:
            self.errors += 1
            return
        self.frames += 1
        self.sizes.append(len(payload) - soc)
        if not self.header:
            pih = payload.find(b"\xff\x12", soc)
            if pih < 0 or pih + 28 > len(payload):
                return
            p = payload[pih + 2:]
            width, height = int.from_bytes(p[10:12], "big"), int.from_bytes(p[12:14], "big")
            self.header = {"codestream_bytes": int.from_bytes(p[2:6], "big"), "profile": f"0x{int.from_bytes(p[6:8], 'big'):04X}",
                           "level": f"0x{int.from_bytes(p[8:10], 'big'):04X}", "resolution": f"{width}x{height}",
                           "precinct_width": int.from_bytes(p[14:16], "big"), "slice_height": int.from_bytes(p[16:18], "big"),
                           "components": p[18], "bit_depth": p[21], "fractional_bits": p[22] >> 4,
                           "colour_transform": {0: "none", 1: "RCT", 3: "Star-Tetrix"}.get(p[23] & 15, p[23] & 15),
                           "horizontal_levels": p[24] >> 4, "vertical_levels": p[24] & 15}

    def finish(self) -> dict[str, Any]:
        return {"codec": "JPEG XS", "access_units": self.frames, "picture_types": {"I (intra-only)": self.frames} if self.frames else {},
                "frame_bytes": _stats(self.sizes), "codestream": self.header, "jxes_headers": self.jxes,
                "resolution": self.header.get("resolution"), "parse_errors": self.errors,
                "scan": {"source": "bitstream", "scan_type": "unknown",
                         "detail": "JPEG XS is intra-only; field/frame coding is signalled in the jxes header frat field."}}


# ------------------------------------------------------------------ audio
AC4_FRAME_RATES = {0: 23.976, 1: 24, 2: 25, 3: 29.97, 4: 30, 5: 47.952, 6: 48, 7: 50, 8: 59.94, 9: 60, 10: 100,
                   11: 119.88, 12: 120}
AC4_SYNC = re.compile(b"\xac[\x40\x41]")


def _variable_bits(b: Bits, n: int) -> int:
    value = 0
    while True:
        value += b.u(n)
        if not b.u(1):
            return value
        value = (value + 1) << n


class Ac4Scanner:
    """AC-4 (ETSI TS 103 190-2) sync frames and the start of each TOC; no decoding."""

    def __init__(self) -> None:
        self.frames = self.iframes = self.crc_frames = self.sequence_gaps = 0
        self.sizes: list[int] = []
        self.info: dict[str, Any] = {}
        self.last_sequence: int | None = None
        self.versions: Counter[int] = Counter()
        self.presentations: Counter[int] = Counter()

    def pes(self, payload: bytes) -> None:
        match = AC4_SYNC.search(payload)
        pos = match.start() if match else -1
        while 0 <= pos and pos + 4 <= len(payload):
            sync = int.from_bytes(payload[pos:pos + 2], "big")
            size, header = int.from_bytes(payload[pos + 2:pos + 4], "big"), 4
            if size == 0xFFFF:
                size, header = int.from_bytes(payload[pos + 4:pos + 7], "big"), 7
            self.frames += 1
            self.sizes.append(size)
            self.crc_frames += sync == 0xAC41
            self._toc(payload[pos + header:pos + header + min(size, 32)])
            pos += header + size + (2 if sync == 0xAC41 else 0)
            if pos + 2 <= len(payload) and payload[pos] == 0xAC and payload[pos + 1] in (0x40, 0x41):
                continue
            match = AC4_SYNC.search(payload, pos)
            pos = match.start() if match else -1

    def _toc(self, data: bytes) -> None:
        try:
            b = Bits(data)
            version = b.u(2)
            if version == 3:
                version += _variable_bits(b, 2)
            sequence = b.u(10)
            if b.u(1) and b.u(3):  # wait_frames > 0 carries a bitrate code
                b.u(2)
            fs, rate = b.u(1), b.u(4)
            iframe, single = b.u(1), b.u(1)
            presentations = 1 if single else (_variable_bits(b, 2) + 2 if b.u(1) else 0)
            self.versions[version] += 1
            self.presentations[presentations] += 1
            self.iframes += iframe
            if self.last_sequence is not None and sequence not in ((self.last_sequence + 1) % 1024, self.last_sequence):
                self.sequence_gaps += 1
            self.last_sequence = sequence
            if not self.info:
                self.info = {"bitstream_version": version, "sample_rate": 48000 if fs else 44100,
                             "frame_rate": AC4_FRAME_RATES.get(rate, f"index {rate}") if fs else "44.1 kHz family"}
        except IndexError:
            pass

    def finish(self) -> dict[str, Any]:
        return {"codec": "AC-4", "frames": self.frames, "frame_bytes": _stats(self.sizes), **self.info,
                "iframes": self.iframes, "crc_frames": self.crc_frames, "sequence_gaps": self.sequence_gaps,
                "presentations": dict(self.presentations), "bitstream_versions": dict(self.versions),
                "decoding": "not available (no open-source AC-4 decoder)"}


MHAS_TYPES = {0: "fill", 1: "config", 2: "frame", 3: "scene_info", 6: "sync", 7: "sync_gap", 8: "marker", 9: "crc16",
              10: "crc32", 11: "descriptor", 12: "user_interaction", 13: "loudness_drc", 14: "buffer_info",
              15: "global_crc16", 16: "global_crc32", 17: "truncation", 18: "generic_data", 19: "earcon",
              20: "pcm_config", 21: "pcm_data", 22: "loudness"}
USAC_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000, 7350, None, None,
              57600, 51200, 40000, 38400, 34150, 28800, 25600, 20000, 19200, 17075, 14400, 12800, 9600]


def _escaped(b: Bits, n1: int, n2: int, n3: int) -> int:
    value = b.u(n1)
    if value == (1 << n1) - 1:
        extra = b.u(n2)
        value += extra
        if extra == (1 << n2) - 1:
            value += b.u(n3)
    return value


class MpeghScanner:
    """MPEG-H 3D audio MHAS packets (ISO/IEC 23008-3 clause 14); no decoding."""

    def __init__(self) -> None:
        self.packets: Counter[str] = Counter()
        self.config: dict[str, Any] = {}
        self.frame_sizes: list[int] = []
        self.errors = 0

    def pes(self, payload: bytes) -> None:
        b = Bits(payload)
        try:
            while b.pos + 24 <= len(payload) * 8:
                kind, _, length = _escaped(b, 3, 8, 8), _escaped(b, 2, 8, 32), _escaped(b, 11, 24, 24)
                start = b.pos // 8
                if b.pos % 8 or start + length > len(payload):
                    self.errors += 1
                    return
                self.packets[MHAS_TYPES.get(kind, f"type {kind}")] += 1
                if kind == 2:
                    self.frame_sizes.append(length)
                elif kind == 1 and not self.config:
                    self._config(payload[start:start + length])
                b.pos = (start + length) * 8
        except IndexError:
            self.errors += 1

    def _config(self, data: bytes) -> None:
        try:
            b = Bits(data)
            profile, rate_index = b.u(8), b.u(5)
            rate = b.u(24) if rate_index == 0x1F else (USAC_RATES[rate_index] if rate_index < len(USAC_RATES) else None)
            b.u(3), b.u(1), b.u(1)
            layout_type = b.u(2)
            self.config = {"profile_level": MPEGH_PROFILES.get(profile, f"0x{profile:02X}"), "sample_rate": rate}
            if layout_type == 0:
                index = b.u(6)
                self.config["reference_layout"] = CICP_LAYOUTS.get(index, f"CICP {index}")
        except IndexError:
            self.errors += 1

    def finish(self) -> dict[str, Any]:
        return {"codec": "MPEG-H 3D audio", "frames": self.packets["frame"], "mhas_packets": dict(self.packets),
                "frame_bytes": _stats(self.frame_sizes), **self.config, "parse_errors": self.errors,
                "decoding": "not available in the installed FFmpeg"}


AC3_RATES = {0: 48000, 1: 44100, 2: 32000}
AC3_MODES = {0: "1+1", 1: "1/0 (mono)", 2: "2/0", 3: "3/0", 4: "2/1", 5: "3/1", 6: "2/2", 7: "3/2"}
AC3_KBPS = [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640]
EAC3_BLOCKS = {0: 1, 1: 2, 2: 3, 3: 6}


def ac3_frame_info(frame: bytes) -> tuple[int, int, int, str, int]:
    """(size in bytes, samples, sample rate, kind, substream) of the AC-3 / E-AC-3 sync frame at frame[0:].

    kind is "ac3", "independent", "dependent", "converted" or "reserved". Raises IndexError/KeyError on a bad header."""
    bsid = frame[5] >> 3
    b = Bits(frame, 2)
    if bsid <= 10:
        b.u(16)
        fscod, size_code = b.u(2), b.u(6)
        rate = AC3_RATES[fscod]
        kbps = AC3_KBPS[size_code >> 1]
        size = (kbps * 1000 * 1536 // rate // 8) if fscod != 1 else 2 * (kbps * 1000 * 1536 // 44100 // 16 + (size_code & 1))
        return size, 1536, rate, "ac3", 0
    kind, substream, frame_words = b.u(2), b.u(3), b.u(11)
    fscod = b.u(2)
    blocks = 6 if fscod == 3 else EAC3_BLOCKS[b.u(2)]
    rate = {0: 48000, 1: 44100, 2: 32000}.get(fscod, 24000)
    if fscod == 3:
        rate = {0: 24000, 1: 22050, 2: 16000}.get(b.u(2), 0)
    name = {0: "independent", 1: "dependent", 2: "converted"}.get(kind, "reserved")
    return (frame_words + 1) * 2, blocks * 256, rate, name, substream


ADTS_RATES = [96000, 88200, 64000, 48000, 44100, 32000, 24000, 22050, 16000, 12000, 11025, 8000]
MPEG_AUDIO_RATES = {3: (44100, 48000, 32000), 2: (22050, 24000, 16000), 0: (11025, 12000, 8000)}
MPEG_AUDIO_KBPS = {
    (3, 3): (0, 32, 64, 96, 128, 160, 192, 224, 256, 288, 320, 352, 384, 416, 448),
    (3, 2): (0, 32, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384),
    (3, 1): (0, 32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320),
    (2, 3): (0, 32, 48, 56, 64, 80, 96, 112, 128, 144, 160, 176, 192, 224, 256),
    (2, 2): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
    (2, 1): (0, 8, 16, 24, 32, 40, 48, 56, 64, 80, 96, 112, 128, 144, 160),
}


def _adts_at(data: bytes, pos: int) -> tuple[int, int, int] | None:
    """(frame length, samples, sample rate) of an ADTS header at pos, or None."""
    if pos + 7 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xF6 != 0xF0:
        return None
    length = ((data[pos + 3] & 3) << 11) | (data[pos + 4] << 3) | (data[pos + 5] >> 5)
    index = (data[pos + 2] >> 2) & 15
    if length < 7 or index >= len(ADTS_RATES):
        return None
    return length, 1024 * ((data[pos + 6] & 3) + 1), ADTS_RATES[index]


def _mpeg_audio_at(data: bytes, pos: int) -> tuple[int, int, int] | None:
    if pos + 4 > len(data) or data[pos] != 0xFF or data[pos + 1] & 0xE0 != 0xE0:
        return None
    version, layer = (data[pos + 1] >> 3) & 3, (data[pos + 1] >> 1) & 3
    bitrate_index, rate_index, padding = data[pos + 2] >> 4, (data[pos + 2] >> 2) & 3, (data[pos + 2] >> 1) & 1
    if version == 1 or layer == 0 or bitrate_index in (0, 15) or rate_index == 3:
        return None
    table = MPEG_AUDIO_KBPS.get((3 if version == 3 else 2, layer))
    if table is None:
        return None
    kbps, rate = table[bitrate_index], MPEG_AUDIO_RATES[version][rate_index]
    if layer == 3:
        return (12 * kbps * 1000 // rate + padding) * 4, 384, rate
    if layer == 2:
        return 144 * kbps * 1000 // rate + padding, 1152, rate
    mpeg1 = version == 3
    return (144 if mpeg1 else 72) * kbps * 1000 // rate + padding, 1152 if mpeg1 else 576, rate


def _latm_rate(data: bytes, pos: int) -> int | None:
    """Sampling rate from an in-band StreamMuxConfig of the LOAS frame at pos (audioMuxVersion 0 only)."""
    try:
        b = Bits(data, pos + 3)
        if b.u(1):          # useSameStreamMux: the config is not in this frame
            return None
        if b.u(1):          # audioMuxVersion 1 is not parsed
            return None
        b.u(1), b.u(6), b.u(4), b.u(3)
        object_type = b.u(5)
        if object_type == 31:
            b.u(6)
        index = b.u(4)
        return b.u(24) if index == 15 else ADTS_RATES[index] if index < len(ADTS_RATES) else None
    except IndexError:
        return None


def audio_frames(codec: str, payload: bytes) -> tuple[int, int, int | None] | None:
    """(frames starting in the payload, their samples, sample rate) of an audio PES payload, or None when the codec is
    not parsed. Frames are walked by length from the first valid sync word, so a frame continued from the previous PES
    is skipped; a frame that starts here but ends in the next PES is counted here."""
    n = len(payload)
    frames = samples = 0
    rate: int | None = None
    if codec in ("aac", "mpeg-audio"):
        probe = _adts_at if codec == "aac" else _mpeg_audio_at
        pos = 0
        while pos < n - 3:
            found = probe(payload, pos)
            if found is not None:
                length = found[0]
                end = pos + length
                # a start inside a frame that continues from the previous PES must chain to the next sync (or run to the end)
                if frames or end + 2 > n or probe(payload, end) is not None:
                    frames += 1
                    samples += found[1]
                    rate = rate or found[2]
                    pos = end
                    continue
            pos += 1
        return frames, samples, rate
    if codec == "aac-latm":
        pos = 0
        while pos < n - 3:
            if payload[pos] == 0x56 and payload[pos + 1] & 0xE0 == 0xE0:
                end = pos + 3 + (((payload[pos + 1] & 0x1F) << 8) | payload[pos + 2])
                if frames or end + 2 > n or (end + 1 < n and payload[end] == 0x56 and payload[end + 1] & 0xE0 == 0xE0):
                    frames += 1
                    samples += 1024
                    rate = rate or _latm_rate(payload, pos)
                    pos = end
                    continue
            pos += 1
        return frames, samples, rate
    if codec in ("ac3", "eac3"):
        pos = payload.find(b"\x0b\x77")
        while 0 <= pos and pos + 8 <= n:
            try:
                size, spf, frame_rate, kind, substream = ac3_frame_info(payload[pos:pos + 16])
            except (IndexError, KeyError):
                pos = payload.find(b"\x0b\x77", pos + 2)
                continue
            if kind in ("ac3", "independent") and substream == 0:
                frames += 1
                samples += spf
                rate = rate or frame_rate
            pos = payload.find(b"\x0b\x77", pos + max(size, 2))
        return frames, samples, rate
    return None


class Ac3Scanner:
    """AC-3 / E-AC-3 sync frames (ATSC A/52): independent and dependent substreams, channel mode, rate."""

    def __init__(self) -> None:
        self.frames: Counter[str] = Counter()
        self.info: dict[str, Any] = {}
        self.dependent: set[int] = set()
        self.independent: set[int] = set()
        self.errors = 0

    def pes(self, payload: bytes) -> None:
        pos = payload.find(b"\x0b\x77")
        while 0 <= pos and pos + 8 <= len(payload):
            try:
                size = self._frame(payload[pos:pos + 16])
            except (IndexError, KeyError):
                self.errors += 1
                size = 0
            pos = payload.find(b"\x0b\x77", pos + max(size, 2))

    def _frame(self, frame: bytes) -> int:
        size = ac3_frame_info(frame)[0]
        bsid = frame[5] >> 3
        b = Bits(frame, 2)
        if bsid <= 10:
            b.u(16)  # crc1
            fscod, size_code = b.u(2), b.u(6)
            b.u(5), b.u(3)
            mode = b.u(3)
            if mode & 1 and mode != 1:
                b.u(2)
            if mode & 4:
                b.u(2)
            if mode == 2:
                b.u(2)
            lfe = b.u(1)
            rate = AC3_RATES[fscod]
            kbps = AC3_KBPS[size_code >> 1]
            self.frames["AC-3"] += 1
            self.info.setdefault("ac3", {"sample_rate": rate, "bitrate_kbps": kbps, "channels": AC3_MODES[mode] + (" + LFE" if lfe else ""),
                                         "bsid": bsid})
            return size
        kind, substream, frame_words = b.u(2), b.u(3), b.u(11)
        fscod = b.u(2)
        blocks = 6 if fscod == 3 else EAC3_BLOCKS[b.u(2)]
        rate = {0: 48000, 1: 44100, 2: 32000}.get(fscod, 24000)
        if fscod == 3:
            rate = {0: 24000, 1: 22050, 2: 16000}.get(b.u(2), 0)
        mode, lfe = b.u(3), b.u(1)
        name = {0: "independent", 1: "dependent", 2: "AC-3 converted"}.get(kind, "reserved")
        self.frames[f"E-AC-3 {name}"] += 1
        (self.dependent if kind == 1 else self.independent).add(substream)
        key = f"eac3_{name}_{substream}"
        if key not in self.info:
            self.info[key] = {"sample_rate": rate, "channels": AC3_MODES[mode] + (" + LFE" if lfe else ""), "bsid": bsid,
                              "blocks_per_frame": blocks,
                              "bitrate_kbps": round(size * 8 * rate / (256 * blocks) / 1000)}
        return size

    def finish(self) -> dict[str, Any]:
        out: dict[str, Any] = {"codec": "E-AC-3" if any(k.startswith("E-AC-3") for k in self.frames) else "AC-3",
                               "frames": dict(self.frames), "substreams": self.info, "parse_errors": self.errors}
        if self.dependent:
            out["extended_channels"] = ("dependent substream present: more than 5.1 channels (for example 7.1) "
                                        "or additional programme components")
        return out
