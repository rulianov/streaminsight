from __future__ import annotations

from typing import Any

PTS_MASK = (1 << 33) - 1

STREAM_TYPES = {
    0x01: "MPEG-1 video", 0x02: "MPEG-2 video", 0x03: "MPEG-1 audio", 0x04: "MPEG-2 audio",
    0x05: "Private sections", 0x06: "PES private data", 0x0B: "DSM-CC U-N", 0x0C: "DSM-CC stream descriptors",
    0x0D: "DSM-CC sections", 0x0F: "AAC (ADTS)", 0x10: "MPEG-4 video", 0x11: "AAC (LATM)",
    0x15: "Metadata (PES)", 0x1B: "H.264/AVC video", 0x21: "JPEG 2000 video", 0x24: "HEVC video",
    0x2D: "MPEG-H 3D audio", 0x2E: "MPEG-H 3D audio (auxiliary)", 0x32: "JPEG XS video",
    0x33: "VVC video", 0x81: "AC-3 audio (ATSC)", 0x82: "SCTE-27 subtitles", 0x86: "SCTE-35 splice info",
    0x87: "E-AC-3 audio (ATSC)", 0xC0: "DigiCipher II text",
}
VIDEO_TYPES = {0x01, 0x02, 0x10, 0x1B, 0x21, 0x24, 0x32, 0x33}
AUDIO_TYPES = {0x03, 0x04, 0x0F, 0x11, 0x2D, 0x2E, 0x81, 0x87}

DESCRIPTOR_NAMES = {
    0x02: "video_stream", 0x03: "audio_stream", 0x05: "registration", 0x06: "data_stream_alignment",
    0x09: "CA", 0x0A: "ISO_639_language", 0x0E: "maximum_bitrate", 0x10: "smoothing_buffer",
    0x11: "STD", 0x1C: "MPEG-4 audio", 0x28: "AVC_video", 0x2A: "AVC_timing_HRD", 0x38: "HEVC_video",
    0x39: "VVC_video", 0x3F: "MPEG-2 extension", 0x7F: "DVB extension",
    0x48: "service", 0x52: "stream_identifier", 0x56: "teletext", 0x59: "subtitling",
    0x5F: "private_data_specifier", 0x66: "data_broadcast_id", 0x6A: "AC-3 (DVB)", 0x7A: "enhanced_AC-3 (DVB)",
    0x7C: "AAC (DVB)", 0x81: "AC-3 audio (ATSC)", 0x86: "caption_service", 0x87: "content_advisory",
    0x8A: "cue_identifier", 0xA0: "extended_channel_name", 0xB0: "DOVI_video_stream", 0xCC: "E-AC-3 audio (ATSC)",
}
CUE_STREAM_TYPES = {0x00: "splice_insert/null/schedule", 0x01: "all commands", 0x02: "segmentation",
                    0x03: "tiered splicing", 0x04: "tiered segmentation"}
AUDIO_TYPE_NAMES = {0: "undefined", 1: "clean effects", 2: "hearing impaired", 3: "visual impaired commentary"}
AC3_SAMPLE_RATES = {0: "48 kHz", 1: "44.1 kHz", 2: "32 kHz"}
AC3_BITRATES = [32, 40, 48, 56, 64, 80, 96, 112, 128, 160, 192, 224, 256, 320, 384, 448, 512, 576, 640]
AC3_CHANNELS = {0: "1+1", 1: "1/0", 2: "2/0", 3: "3/0", 4: "2/1", 5: "3/1", 6: "2/2", 7: "3/2",
                8: "1 (mono)", 9: "≤2", 10: "≤3", 11: "≤4", 12: "≤5", 13: "≤6"}
AVC_PROFILES = {66: "Baseline", 77: "Main", 88: "Extended", 100: "High", 110: "High 10", 122: "High 4:2:2", 244: "High 4:4:4"}

SPLICE_COMMANDS = {0x00: "splice_null", 0x04: "splice_schedule", 0x05: "splice_insert", 0x06: "time_signal",
                   0x07: "bandwidth_reservation", 0xFF: "private_command"}
SEGMENTATION_TYPES = {
    0x00: "Not Indicated", 0x01: "Content Identification", 0x10: "Program Start", 0x11: "Program End",
    0x12: "Program Early Termination", 0x13: "Program Breakaway", 0x14: "Program Resumption",
    0x15: "Program Runover Planned", 0x16: "Program Runover Unplanned", 0x17: "Program Overlap Start",
    0x18: "Program Blackout Override", 0x19: "Program Join", 0x20: "Chapter Start", 0x21: "Chapter End",
    0x22: "Break Start", 0x23: "Break End", 0x24: "Opening Credit Start", 0x25: "Opening Credit End",
    0x26: "Closing Credit Start", 0x27: "Closing Credit End", 0x30: "Provider Advertisement Start",
    0x31: "Provider Advertisement End", 0x32: "Distributor Advertisement Start",
    0x33: "Distributor Advertisement End", 0x34: "Provider Placement Opportunity Start",
    0x35: "Provider Placement Opportunity End", 0x36: "Distributor Placement Opportunity Start",
    0x37: "Distributor Placement Opportunity End", 0x38: "Provider Overlay Placement Opportunity Start",
    0x39: "Provider Overlay Placement Opportunity End", 0x3A: "Distributor Overlay Placement Opportunity Start",
    0x3B: "Distributor Overlay Placement Opportunity End", 0x3C: "Provider Promo Start", 0x3D: "Provider Promo End",
    0x3E: "Distributor Promo Start", 0x3F: "Distributor Promo End", 0x40: "Unscheduled Event Start",
    0x41: "Unscheduled Event End", 0x42: "Alternate Content Opportunity Start",
    0x43: "Alternate Content Opportunity End", 0x44: "Provider Ad Block Start", 0x45: "Provider Ad Block End",
    0x46: "Distributor Ad Block Start", 0x47: "Distributor Ad Block End", 0x50: "Network Start", 0x51: "Network End",
}
SUB_SEGMENT_TYPES = {0x34, 0x36, 0x38, 0x3A, 0x44, 0x46}
UPID_TYPES = {0x00: "Not Used", 0x01: "User Defined (deprecated)", 0x02: "ISCI (deprecated)", 0x03: "Ad-ID",
              0x04: "UMID", 0x05: "ISAN (deprecated)", 0x06: "ISAN", 0x07: "TID", 0x08: "TI", 0x09: "ADI",
              0x0A: "EIDR", 0x0B: "ATSC Content Identifier", 0x0C: "MPU", 0x0D: "MID", 0x0E: "ADS Information",
              0x0F: "URI", 0x10: "UUID", 0x11: "SCR"}
TEXT_UPIDS = {0x01, 0x02, 0x03, 0x07, 0x09, 0x0E, 0x0F}


def mpeg_crc32(data: bytes) -> int:
    crc = 0xFFFFFFFF
    for byte in data:
        crc ^= byte << 24
        for _ in range(8):
            crc = ((crc << 1) ^ 0x04C11DB7) & 0xFFFFFFFF if crc & 0x80000000 else (crc << 1) & 0xFFFFFFFF
    return crc


class BitReader:
    def __init__(self, data: bytes, byte_offset: int = 0) -> None:
        self.data = data
        self.bit = byte_offset * 8

    def read(self, bits: int) -> int:
        if self.bit + bits > len(self.data) * 8:
            raise ValueError("truncated field")
        value = 0
        for _ in range(bits):
            value = (value << 1) | ((self.data[self.bit >> 3] >> (7 - (self.bit & 7))) & 1)
            self.bit += 1
        return value

    def flag(self) -> bool:
        return bool(self.read(1))

    def skip(self, bits: int) -> None:
        self.bit += bits

    def bytes(self, count: int) -> bytes:
        start = self.bit >> 3
        if start + count > len(self.data):
            raise ValueError("truncated field")
        self.bit += count * 8
        return self.data[start:start + count]

    @property
    def pos(self) -> int:
        return self.bit >> 3


def pts_seconds(value: int | None) -> float | None:
    return None if value is None else round(value / 90000, 6)


def _ascii(data: bytes) -> str:
    return data.decode("latin-1").rstrip("\x00")


def decode_descriptors(data: bytes) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    pos = 0
    while pos + 2 <= len(data):
        tag, length = data[pos], data[pos + 1]
        body = data[pos + 2:pos + 2 + length]
        pos += 2 + length
        item: dict[str, Any] = {"tag": tag, "tag_hex": f"0x{tag:02X}", "name": DESCRIPTOR_NAMES.get(tag, "unknown"),
                                "length": length, "hex": body.hex()}
        try:
            item.update(_descriptor_fields(tag, body))
        except (IndexError, ValueError):
            item["decode_error"] = "malformed descriptor"
        result.append(item)
    return result


def _descriptor_fields(tag: int, b: bytes) -> dict[str, Any]:
    if tag == 0x05:
        return {"format_identifier": _ascii(b[:4]), "additional": b[4:].hex()}
    if tag == 0x09:
        return {"ca_system_id": f"0x{int.from_bytes(b[0:2], 'big'):04X}", "ca_pid": ((b[2] & 0x1F) << 8) | b[3]}
    if tag == 0x0A:
        return {"languages": [{"language": _ascii(b[i:i + 3]), "audio_type": AUDIO_TYPE_NAMES.get(b[i + 3], b[i + 3])}
                              for i in range(0, len(b) - 3, 4)]}
    if tag == 0x0E:
        return {"maximum_bitrate_bps": ((b[0] & 0x3F) << 16 | b[1] << 8 | b[2]) * 50 * 8}
    if tag == 0x28:
        return {"profile": AVC_PROFILES.get(b[0], b[0]), "level": b[2] / 10, "constraint_flags": f"0x{b[1]:02X}"}
    if tag == 0x52:
        return {"component_tag": b[0]}
    if tag == 0x59:
        if len(b) % 8:
            raise ValueError("truncated subtitling descriptor")
        return {"subtitles": [{"language": _ascii(b[i:i + 3]), "subtitling_type": b[i + 3],
                               "hearing_impaired": 0x20 <= b[i + 3] <= 0x24,
                               "composition_page_id": int.from_bytes(b[i + 4:i + 6], "big"),
                               "ancillary_page_id": int.from_bytes(b[i + 6:i + 8], "big")}
                              for i in range(0, len(b), 8)]}
    if tag in (0x56, 0x46):
        if len(b) % 5:
            raise ValueError("truncated teletext descriptor")
        return {"pages": [{"language": _ascii(b[i:i + 3]), "teletext_type": b[i + 3] >> 3,
                           "subtitle": b[i + 3] >> 3 in (2, 5), "hearing_impaired": b[i + 3] >> 3 == 5,
                           "magazine": b[i + 3] & 7 or 8, "page": f"{b[i + 3] & 7 or 8}{b[i + 4]:02X}"}
                          for i in range(0, len(b), 5)]}
    if tag == 0x48:
        provider_len = b[1]
        provider = _ascii(b[2:2 + provider_len])
        name_len = b[2 + provider_len]
        return {"service_type": b[0], "provider": provider, "service_name": _ascii(b[3 + provider_len:3 + provider_len + name_len])}
    if tag == 0x81:
        rate = (b[1] >> 2) & 0x3F
        return {"sample_rate": AC3_SAMPLE_RATES.get(b[0] >> 5, b[0] >> 5), "bsid": b[0] & 0x1F,
                "bit_rate_kbps": AC3_BITRATES[rate & 0x1F] if (rate & 0x1F) < len(AC3_BITRATES) else None,
                "bit_rate_is_upper_limit": bool(rate & 0x20), "bsmod": b[2] >> 5,
                "channels": AC3_CHANNELS.get((b[2] >> 1) & 0x0F, (b[2] >> 1) & 0x0F), "full_svc": bool(b[2] & 1)}
    if tag == 0x6A:
        return {"flags": f"0x{b[0]:02X}"} if b else {}
    if tag == 0x86:
        services = []
        pos = 1
        for _ in range(b[0] & 0x1F):
            lang = _ascii(b[pos:pos + 3])
            digital = bool(b[pos + 3] & 0x80)
            services.append({"language": lang, "type": "708" if digital else "608",
                             "service": b[pos + 3] & 0x3F if digital else b[pos + 3] & 1,
                             "easy_reader": bool(b[pos + 4] & 0x80), "wide_aspect_ratio": bool(b[pos + 4] & 0x40)})
            pos += 6
        return {"services": services}
    if tag == 0x8A:
        return {"cue_stream_type": CUE_STREAM_TYPES.get(b[0], f"0x{b[0]:02X}")}
    if tag == 0x02:
        return {"frame_rate_code": (b[0] >> 3) & 0x0F, "mpeg1_only": bool(b[0] & 0x04)}
    if tag == 0x39:
        return _vvc_descriptor(b)
    if tag == 0x7A:
        return _eac3_dvb_descriptor(b)
    if tag == 0xCC:
        return _eac3_atsc_descriptor(b)
    if tag == 0x7F and b:
        return _dvb_extension(b)
    if tag == 0x3F and b:
        return _mpeg_extension(b)
    return {}


VVC_PROFILES = {1: "Main 10", 65: "Main 10 Still Picture", 33: "Main 10 4:4:4", 97: "Main 10 4:4:4 Still Picture",
                17: "Multilayer Main 10", 49: "Multilayer Main 10 4:4:4"}
HDR_WCG = {0: "SDR", 1: "WCG SDR", 2: "HDR and WCG", 3: "not indicated"}
AC4_CHANNEL_MODES = {0: "mono", 1: "stereo", 2: "multichannel", 3: "reserved"}
MPEGH_PROFILES = {**{0x0B + i: f"Low Complexity level {i + 1}" for i in range(5)},
                  **{0x10 + i: f"Baseline level {i + 1}" for i in range(5)}}
CICP_LAYOUTS = {1: "1.0 (mono)", 2: "2.0", 3: "3.0", 4: "3.1", 5: "5.0", 6: "5.1", 7: "7.1 (front)", 9: "2.1",
                10: "2.2", 11: "6.1", 12: "7.1", 13: "22.2", 14: "5.1+2H", 15: "5.1+2H+2 (10.2)",
                16: "5.1+4H", 17: "6.1+4H+1T", 18: "7.1+4H+1T", 19: "7.1.4", 20: "9.1.4"}


def vvc_level(level_idc: int) -> str:
    return f"{level_idc // 16}.{(level_idc % 16) // 3}"


def _vvc_descriptor(b: bytes) -> dict[str, Any]:
    # ITU-T H.222.0 (2021) VVC_video_descriptor.
    reader = BitReader(b)
    profile, tier = reader.read(7), reader.read(1)
    sub_profiles = [f"0x{reader.read(32):08X}" for _ in range(reader.read(8))]
    flags = reader.read(8)
    level = reader.read(8)
    extra = reader.read(8)
    video = reader.read(8)
    out = {"profile": VVC_PROFILES.get(profile, f"profile_idc {profile}"), "tier": "High" if tier else "Main",
           "level": vvc_level(level), "sub_profiles": sub_profiles,
           "progressive_source": bool(flags & 0x80), "interlaced_source": bool(flags & 0x40),
           "non_packed_constraint": bool(flags & 0x20), "frame_only_constraint": bool(flags & 0x10),
           "still_pictures": bool(extra & 0x40), "pictures_24h": bool(extra & 0x20),
           "hdr_wcg": HDR_WCG[video >> 6], "video_properties_tag": video & 0x0F}
    if extra & 0x80:
        out.update(temporal_id_min=reader.read(8) & 7, temporal_id_max=reader.read(8) & 7)
    return out


def _eac3_dvb_descriptor(b: bytes) -> dict[str, Any]:
    if not b:
        return {}
    flags, pos, out = b[0], 1, {}
    for bit, name in ((0x80, "component_type"), (0x40, "bsid"), (0x20, "mainid"), (0x10, "asvc")):
        if flags & bit and pos < len(b):
            out[name] = b[pos]
            pos += 1
    out["mixinfo"] = bool(flags & 0x08)
    substreams = [b[pos + i] for i, bit in enumerate((0x04, 0x02, 0x01)) if flags & bit and pos + i < len(b)]
    if substreams:
        out["substreams"] = substreams
    if "component_type" in out:
        component = out["component_type"]
        out["enhanced"] = bool(component & 0x80)
        out["full_service"] = bool(component & 0x40)
        out["channels"] = {0: "mono", 1: "1+1", 2: "2 channel", 3: "2 channel Dolby Surround",
                           4: "multichannel > 2", 5: "multichannel > 5.1", 6: "multiple substreams"}.get(component & 7, component & 7)
    return out


def _eac3_atsc_descriptor(b: bytes) -> dict[str, Any]:
    # ATSC A/52 Annex G E-AC-3 audio descriptor: the first byte carries the presence flags.
    out: dict[str, Any] = {"bsid_flag": bool(b[0] & 0x40), "mainid_flag": bool(b[0] & 0x20),
                           "asvc_flag": bool(b[0] & 0x10), "mixinfo": bool(b[0] & 0x08)}
    if len(b) > 1:
        out.update(full_service=bool(b[1] & 0x40), audio_service_type=(b[1] >> 3) & 7,
                   channels={0: "mono", 1: "1+1", 2: "2.0", 3: "2.0 surround", 4: "> 2 channels",
                             5: "> 5.1", 6: "multiple substreams"}.get(b[1] & 7, b[1] & 7))
    return out


def _dvb_extension(b: bytes) -> dict[str, Any]:
    extension = b[0]
    if extension == 0x15:
        out: dict[str, Any] = {"extension": "AC-4", "name": "AC-4"}
        if len(b) > 1:
            config, toc = bool(b[1] & 0x80), bool(b[1] & 0x40)
            pos = 2
            if config and pos < len(b):
                out.update(dialog_enhancement=bool(b[pos] & 0x80), channel_mode=AC4_CHANNEL_MODES[(b[pos] >> 5) & 3])
                pos += 1
            if toc and pos < len(b):
                out["toc_bytes"] = b[pos]
        return out
    names = {0x06: "supplementary_audio", 0x0F: "T2MI", 0x19: "audio_preselection", 0x14: "TTML subtitling"}
    return {"extension": names.get(extension, f"0x{extension:02X}")}


def _mpeg_extension(b: bytes) -> dict[str, Any]:
    extension = b[0]
    if extension == 0x08 and len(b) >= 3:
        return {"extension": "MPEG-H 3D audio", "name": "MPEG-H_3dAudio",
                "profile_level": MPEGH_PROFILES.get(b[1], f"0x{b[1]:02X}"), "interactivity_enabled": bool(b[2] & 0x80),
                "reference_layout": CICP_LAYOUTS.get(b[2] & 0x3F, f"CICP {b[2] & 0x3F}")}
    if extension == 0x14 and len(b) >= 6:
        # JPEG XS video descriptor: version, then the coded picture size.
        width, height = int.from_bytes(b[2:4], "big"), int.from_bytes(b[4:6], "big")
        out = {"extension": "JPEG XS", "name": "JPEG_XS_video", "descriptor_version": b[1]}
        if 0 < width <= 32768 and 0 < height <= 32768:
            out["resolution"] = f"{width}x{height}"
        return out
    names = {0x02: "object descriptor", 0x04: "HEVC timing and HRD", 0x0F: "MPEG-H 3D audio config"}
    return {"extension": names.get(extension, f"0x{extension:02X}")}


def _av1_descriptor(b: bytes) -> dict[str, Any]:
    # AOM "Carriage of AV1 in MPEG-2 TS" av1_video_descriptor (private tag 0x80 after an AV01 registration).
    if len(b) < 4 or not b[0] & 0x80:
        return {"decode_error": "not an AV1 video descriptor"}
    sx, sy = bool(b[2] & 0x08), bool(b[2] & 0x04)
    depth = 12 if b[2] & 0x20 else 10 if b[2] & 0x40 else 8
    return {"name": "AV1_video", "version": b[0] & 0x7F, "seq_profile": b[1] >> 5, "seq_level_idx": b[1] & 0x1F,
            "tier": "High" if b[2] & 0x80 else "Main", "bit_depth": depth, "monochrome": bool(b[2] & 0x10),
            "chroma": "4:0:0" if b[2] & 0x10 else "4:2:0" if sx and sy else "4:2:2" if sx else "4:4:4",
            "hdr_wcg": HDR_WCG[b[3] >> 6]}


def registration(descriptors: list[dict[str, Any]]) -> str | None:
    return next((d.get("format_identifier") for d in descriptors if d["tag"] == 0x05), None)


def codec_of(stream_type: int, descriptors: list[dict[str, Any]]) -> str | None:
    """Short codec id used to pick a bitstream scanner."""
    by_type = {0x01: "mpeg2", 0x02: "mpeg2", 0x1B: "h264", 0x24: "hevc", 0x33: "vvc", 0x32: "jpegxs",
               0x21: "jpeg2000", 0x2D: "mpegh", 0x81: "ac3", 0x87: "eac3", 0x03: "mpeg-audio", 0x04: "mpeg-audio",
               0x0F: "aac", 0x11: "aac-latm"}
    if stream_type in by_type:
        return by_type[stream_type]
    if stream_type == 0x06:
        tags = {d["tag"] for d in descriptors}
        reg = registration(descriptors)
        if reg == "AV01":
            return "av1"
        if reg == "AC-4" or any(d["tag"] == 0x7F and d.get("extension") == "AC-4" for d in descriptors):
            return "ac4"
        if 0x7A in tags or reg == "EAC3":
            return "eac3"
        if 0x6A in tags or reg == "AC-3":
            return "ac3"
    return None


def _section_bounds(section: bytes) -> tuple[int, bool]:
    total = 3 + (((section[1] & 0x0F) << 8) | section[2])
    return total, total <= len(section) and mpeg_crc32(section[:total]) == 0


def parse_pat(section: bytes) -> dict[str, Any]:
    total, crc_ok = _section_bounds(section)
    programs = []
    for pos in range(8, total - 4, 4):
        number = int.from_bytes(section[pos:pos + 2], "big")
        pid = ((section[pos + 2] & 0x1F) << 8) | section[pos + 3]
        programs.append({"program_number": number, "pid": pid, "type": "NIT" if number == 0 else "PMT"})
    return {"table": "PAT", "transport_stream_id": int.from_bytes(section[3:5], "big"),
            "version": (section[5] >> 1) & 0x1F, "current_next": bool(section[5] & 1), "crc_ok": crc_ok,
            "programs": programs}


def parse_pmt(section: bytes) -> dict[str, Any]:
    total, crc_ok = _section_bounds(section)
    info_length = ((section[10] & 0x0F) << 8) | section[11]
    pmt: dict[str, Any] = {
        "table": "PMT", "program_number": int.from_bytes(section[3:5], "big"), "version": (section[5] >> 1) & 0x1F,
        "current_next": bool(section[5] & 1), "crc_ok": crc_ok, "pcr_pid": ((section[8] & 0x1F) << 8) | section[9],
        "program_descriptors": decode_descriptors(section[12:12 + info_length]), "streams": [],
    }
    pos = 12 + info_length
    while pos + 5 <= total - 4:
        stream_type = section[pos]
        pid = ((section[pos + 1] & 0x1F) << 8) | section[pos + 2]
        es_length = ((section[pos + 3] & 0x0F) << 8) | section[pos + 4]
        descriptors = decode_descriptors(section[pos + 5:pos + 5 + es_length])
        if stream_type == 0x06 and registration(descriptors) == "AV01":
            for item in descriptors:
                if item["tag"] == 0x80:
                    item.update(_av1_descriptor(bytes.fromhex(item["hex"])))
        pmt["streams"].append({"pid": pid, "stream_type": stream_type, "stream_type_hex": f"0x{stream_type:02X}",
                               "stream_type_name": _stream_name(stream_type, descriptors),
                               "kind": _stream_kind(stream_type, descriptors), "codec": codec_of(stream_type, descriptors),
                               "descriptors": descriptors})
        pos += 5 + es_length
    return pmt


def parse_sdt(section: bytes) -> dict[str, Any]:
    total, crc_ok = _section_bounds(section)
    services = []
    pos = 11
    while pos + 5 <= total - 4:
        service_id = int.from_bytes(section[pos:pos + 2], "big")
        loop_length = ((section[pos + 3] & 0x0F) << 8) | section[pos + 4]
        descriptors = decode_descriptors(section[pos + 5:pos + 5 + loop_length])
        service = next((d for d in descriptors if d["tag"] == 0x48), {})
        services.append({"service_id": service_id, "running_status": section[pos + 3] >> 5,
                         "free_ca": not section[pos + 3] & 0x10, "provider": service.get("provider"),
                         "service_name": service.get("service_name"), "descriptors": descriptors})
        pos += 5 + loop_length
    return {"table": "SDT", "transport_stream_id": int.from_bytes(section[3:5], "big"),
            "version": (section[5] >> 1) & 0x1F, "original_network_id": int.from_bytes(section[8:10], "big"),
            "crc_ok": crc_ok, "services": services}


def _stream_name(stream_type: int, descriptors: list[dict[str, Any]]) -> str:
    if stream_type == 0x06:
        tags = {d["tag"] for d in descriptors}
        codec = codec_of(stream_type, descriptors)
        if codec == "av1":
            return "AV1 video"
        if codec == "ac4":
            return "AC-4 audio (DVB)"
        if 0x6A in tags:
            return "AC-3 audio (DVB)"
        if 0x7A in tags:
            return "E-AC-3 audio (DVB)"
        if 0x56 in tags:
            return "Teletext"
        if 0x59 in tags:
            return "DVB subtitles"
    return STREAM_TYPES.get(stream_type, f"Unknown 0x{stream_type:02X}")


def _stream_kind(stream_type: int, descriptors: list[dict[str, Any]]) -> str:
    if stream_type in VIDEO_TYPES:
        return "video"
    codec = codec_of(stream_type, descriptors) if stream_type == 0x06 else None
    if codec == "av1":
        return "video"
    if stream_type in AUDIO_TYPES or codec in ("ac3", "eac3", "ac4"):
        return "audio"
    if stream_type == 0x86:
        return "scte35"
    return "data"


def _splice_time(reader: BitReader, pts_adjustment: int) -> dict[str, Any]:
    if reader.flag():
        reader.skip(6)
        pts = reader.read(33)
        adjusted = (pts + pts_adjustment) & PTS_MASK
        return {"time_specified": True, "pts_time": adjusted, "pts_time_s": pts_seconds(adjusted)}
    reader.skip(7)
    return {"time_specified": False, "pts_time": None, "pts_time_s": None}


def _break_duration(reader: BitReader) -> dict[str, Any]:
    auto_return = reader.flag()
    reader.skip(6)
    duration = reader.read(33)
    return {"auto_return": auto_return, "duration": duration, "duration_s": pts_seconds(duration)}


def _splice_insert(reader: BitReader, pts_adjustment: int) -> dict[str, Any]:
    out: dict[str, Any] = {"splice_event_id": reader.read(32), "splice_event_cancel": reader.flag()}
    reader.skip(7)
    if out["splice_event_cancel"]:
        return out
    out.update({"out_of_network": reader.flag(), "program_splice": reader.flag(), "duration_flag": reader.flag(),
                "splice_immediate": reader.flag(), "event_id_compliance": reader.flag()})
    reader.skip(3)
    if out["program_splice"] and not out["splice_immediate"]:
        out["splice_time"] = _splice_time(reader, pts_adjustment)
    if not out["program_splice"]:
        components = []
        for _ in range(reader.read(8)):
            component = {"component_tag": reader.read(8)}
            if not out["splice_immediate"]:
                component["splice_time"] = _splice_time(reader, pts_adjustment)
            components.append(component)
        out["components"] = components
    if out["duration_flag"]:
        out["break_duration"] = _break_duration(reader)
    out.update({"unique_program_id": reader.read(16), "avail_num": reader.read(8), "avails_expected": reader.read(8)})
    return out


def _splice_schedule(reader: BitReader) -> dict[str, Any]:
    events = []
    for _ in range(reader.read(8)):
        event: dict[str, Any] = {"splice_event_id": reader.read(32), "splice_event_cancel": reader.flag()}
        reader.skip(7)
        if not event["splice_event_cancel"]:
            event.update({"out_of_network": reader.flag(), "program_splice": reader.flag(), "duration_flag": reader.flag()})
            reader.skip(5)
            if event["program_splice"]:
                event["utc_splice_time"] = reader.read(32)
            else:
                event["components"] = [{"component_tag": reader.read(8), "utc_splice_time": reader.read(32)}
                                       for _ in range(reader.read(8))]
            if event["duration_flag"]:
                event["break_duration"] = _break_duration(reader)
            event.update({"unique_program_id": reader.read(16), "avail_num": reader.read(8), "avails_expected": reader.read(8)})
        events.append(event)
    return {"events": events}


def _segmentation_descriptor(body: bytes) -> dict[str, Any]:
    reader = BitReader(body, 4)
    out: dict[str, Any] = {"segmentation_event_id": reader.read(32), "segmentation_event_cancel": reader.flag(),
                           "event_id_compliance": reader.flag()}
    reader.skip(6)
    if out["segmentation_event_cancel"]:
        return out
    out.update({"program_segmentation": reader.flag(), "duration_flag": reader.flag(), "delivery_not_restricted": reader.flag()})
    if not out["delivery_not_restricted"]:
        out.update({"web_delivery_allowed": reader.flag(), "no_regional_blackout": reader.flag(),
                    "archive_allowed": reader.flag(), "device_restrictions": reader.read(2)})
    else:
        reader.skip(5)
    if not out["program_segmentation"]:
        out["components"] = []
        for _ in range(reader.read(8)):
            tag = reader.read(8)
            reader.skip(7)
            out["components"].append({"component_tag": tag, "pts_offset": reader.read(33)})
    if out["duration_flag"]:
        duration = reader.read(40)
        out.update({"segmentation_duration": duration, "segmentation_duration_s": pts_seconds(duration)})
    upid_type, upid_length = reader.read(8), reader.read(8)
    upid = reader.bytes(upid_length)
    out.update({"upid_type": upid_type, "upid_type_name": UPID_TYPES.get(upid_type, f"0x{upid_type:02X}"),
                "upid_hex": upid.hex()})
    if upid_type in TEXT_UPIDS:
        out["upid"] = _ascii(upid)
    elif upid_type == 0x0D:
        out["mid"] = _mid_upids(upid)
    type_id = reader.read(8)
    out.update({"segmentation_type_id": type_id, "segmentation_type_hex": f"0x{type_id:02X}",
                "segmentation_type": SEGMENTATION_TYPES.get(type_id, "Reserved"),
                "segment_num": reader.read(8), "segments_expected": reader.read(8)})
    if type_id in SUB_SEGMENT_TYPES and reader.pos + 2 <= len(body):
        out.update({"sub_segment_num": reader.read(8), "sub_segments_expected": reader.read(8)})
    return out


def _mid_upids(data: bytes) -> list[dict[str, Any]]:
    """MID (upid_type 0x0D, SCTE 35 table 22): a list of (upid_type, upid_length, upid) items, expanded one level (cycle 23 A12)."""
    items, pos = [], 0
    while pos + 2 <= len(data):
        upid_type, length = data[pos], data[pos + 1]
        value = data[pos + 2:pos + 2 + length]
        item: dict[str, Any] = {"upid_type": upid_type, "upid_type_name": UPID_TYPES.get(upid_type, f"0x{upid_type:02X}"),
                                "upid_hex": value.hex()}
        if len(value) < length:
            item["decode_error"] = "truncated MID item"
        elif upid_type in TEXT_UPIDS:
            item["upid"] = _ascii(value)
        items.append(item)
        pos += 2 + length
    return items


def _splice_descriptors(data: bytes) -> list[dict[str, Any]]:
    names = {0x00: "avail_descriptor", 0x01: "DTMF_descriptor", 0x02: "segmentation_descriptor",
             0x03: "time_descriptor", 0x04: "audio_descriptor"}
    result = []
    pos = 0
    while pos + 2 <= len(data):
        tag, length = data[pos], data[pos + 1]
        body = data[pos + 2:pos + 2 + length]
        pos += 2 + length
        item: dict[str, Any] = {"tag": tag, "name": names.get(tag, "private"), "identifier": _ascii(body[:4]), "hex": body.hex()}
        try:
            if tag == 0x00:
                item["provider_avail_id"] = int.from_bytes(body[4:8], "big")
            elif tag == 0x01:
                item.update({"preroll": body[4], "dtmf_chars": _ascii(body[6:6 + (body[5] >> 5)])})
            elif tag == 0x02:
                item.update(_segmentation_descriptor(body))
            elif tag == 0x03:
                item.update({"tai_seconds": int.from_bytes(body[4:10], "big"), "tai_ns": int.from_bytes(body[10:14], "big"),
                             "utc_offset": int.from_bytes(body[14:16], "big")})
        except (IndexError, ValueError):
            item["decode_error"] = "malformed descriptor"
        result.append(item)
    return result


def decode_scte35(section: bytes) -> dict[str, Any]:
    if len(section) < 17 or section[0] != 0xFC:
        raise ValueError("not a SCTE-35 splice_info_section")
    total = 3 + (((section[1] & 0x0F) << 8) | section[2])
    if total > len(section):
        raise ValueError("truncated SCTE-35 section")
    section = section[:total]
    reader = BitReader(section, 1)
    header: dict[str, Any] = {"table_id": "0xFC", "section_syntax_indicator": reader.flag(),
                              "private_indicator": reader.flag(), "sap_type": reader.read(2), "section_length": reader.read(12),
                              "protocol_version": reader.read(8), "encrypted_packet": reader.flag(),
                              "encryption_algorithm": reader.read(6)}
    pts_adjustment = reader.read(33)
    header.update({"pts_adjustment": pts_adjustment, "pts_adjustment_s": pts_seconds(pts_adjustment),
                   "cw_index": reader.read(8), "tier": f"0x{reader.read(12):03X}"})
    command_length = reader.read(12)
    command_type = reader.read(8)
    command_start = reader.pos
    header.update({"splice_command_length": command_length, "splice_command_type": command_type,
                   "command": SPLICE_COMMANDS.get(command_type, f"reserved_0x{command_type:02X}"),
                   "crc_ok": mpeg_crc32(section) == 0, "crc32": f"0x{int.from_bytes(section[-4:], 'big'):08X}",
                   "raw_hex": section.hex()})
    if header["encrypted_packet"]:
        header["detail"] = {"note": "encrypted command not decoded"}
        return header
    try:
        if command_type == 0x05:
            detail = _splice_insert(reader, pts_adjustment)
        elif command_type == 0x06:
            detail = {"splice_time": _splice_time(reader, pts_adjustment)}
        elif command_type == 0x04:
            detail = _splice_schedule(reader)
        elif command_type == 0xFF:
            detail = {"identifier": _ascii(reader.bytes(4)), "private_hex": section[reader.pos:command_start + command_length].hex()}
        else:
            detail = {}
    except ValueError as exc:
        detail = {"decode_error": str(exc)}
    header["detail"] = detail
    loop_start = command_start + command_length if command_length != 0xFFF else reader.pos
    if loop_start + 2 <= total - 4:
        loop_length = int.from_bytes(section[loop_start:loop_start + 2], "big")
        header["descriptors"] = _splice_descriptors(section[loop_start + 2:loop_start + 2 + loop_length])
    else:
        header["descriptors"] = []
    return header


def scte35_summary(event: dict[str, Any]) -> dict[str, Any]:
    detail = event.get("detail", {})
    splice_time = detail.get("splice_time") or {}
    duration = detail.get("break_duration") or {}
    segmentation = [d for d in event.get("descriptors", []) if d.get("tag") == 0x02]
    out, out_source = scte35_direction(event)
    return {
        "command": event.get("command"),
        "event_id": detail.get("splice_event_id", segmentation[0].get("segmentation_event_id") if segmentation else None),
        "out_of_network": out,
        "out_source": out_source,
        "splice_immediate": detail.get("splice_immediate"),
        "pts_time": splice_time.get("pts_time"),
        "pts_time_s": splice_time.get("pts_time_s"),
        "break_duration_s": duration.get("duration_s"),
        "auto_return": duration.get("auto_return"),
        "segmentation_types": [d.get("segmentation_type") for d in segmentation],
        "crc_ok": event.get("crc_ok"),
    }


# ---- BEGIN scte35 brief (cycle 23 W3). Byte-copied into services/scte35-service/src/scte35_service/brief_vendored.py
# (tests/cycle23/test_scte35_api.py checks the copy). Pure functions, stdlib only, safe on any JSON value.
SEGMENTATION_OUT = frozenset({0x10, 0x20, 0x22, 0x30, 0x32, 0x34, 0x36, 0x38, 0x3A, 0x40, 0x44, 0x46})
SEGMENTATION_IN = frozenset(t + 1 for t in SEGMENTATION_OUT)


def _segmentation_type_id(descriptor: dict[str, Any]) -> int | None:
    value = descriptor.get("segmentation_type_id")
    if type(value) is int:
        return value
    text = descriptor.get("segmentation_type_hex")
    if isinstance(text, str):
        try:
            return int(text, 16)
        except ValueError:
            return None
    return None


def _segmentations(event: dict[str, Any]) -> list[dict[str, Any]]:
    descriptors = event.get("descriptors")
    if not isinstance(descriptors, list):
        return []
    return [d for d in descriptors if isinstance(d, dict) and d.get("tag") == 2]


def scte35_direction(event: Any) -> tuple[bool | None, str | None]:
    """(out_of_network, source). splice_insert carries the flag itself; time_signal (and a splice_insert without the flag) takes it from
    the first segmentation descriptor whose type is a start (out: 0x10, 0x20, 0x22, 0x30, 0x32, 0x34, 0x36, 0x38, 0x3A, 0x40, 0x44, 0x46)
    or the matching end (in: type + 1). (None, None) when neither applies (cycle 23 A12)."""
    if not isinstance(event, dict):
        return None, None
    detail = event.get("detail")
    if isinstance(detail, dict) and isinstance(detail.get("out_of_network"), bool):
        return detail["out_of_network"], "splice_insert"
    for descriptor in _segmentations(event):
        type_id = _segmentation_type_id(descriptor)
        if type_id in SEGMENTATION_OUT:
            return True, "segmentation"
        if type_id in SEGMENTATION_IN:
            return False, "segmentation"
    return None, None


def scte35_brief(item: dict[str, Any]) -> dict[str, Any]:
    """One row of GET /api/scte35?fields=summary (cycle 23 U5): what the SCTE-35 table, its CSV and the Decode dialog title need. The full
    event comes from GET /api/scte35/<id>. Keys whose value is null are left out (the client treats a missing key as null)."""
    raw = item.get("data")
    event = raw if isinstance(raw, dict) else {}
    detail = event.get("detail") if isinstance(event.get("detail"), dict) else {}
    splice_time = detail.get("splice_time") if isinstance(detail.get("splice_time"), dict) else {}
    duration = detail.get("break_duration") if isinstance(detail.get("break_duration"), dict) else {}
    summary = event.get("summary") if isinstance(event.get("summary"), dict) else {}
    segs = _segmentations(event)
    first = segs[0] if segs else {}
    out, out_source = scte35_direction(event)
    event_id = detail.get("splice_event_id")
    if event_id is None:
        event_id = first.get("segmentation_event_id")
    seconds = duration.get("duration_s")
    if seconds is None:
        seconds = first.get("segmentation_duration_s")
    labels = ", ".join(f"{d.get('segmentation_type_hex') or ''} {d.get('segmentation_type') or ''}".strip() for d in segs)
    row = {
        "id": item.get("id"), "ts": item.get("ts"), "stream_id": item.get("stream_id"),
        "command": event.get("command", item.get("command")), "pid": event.get("pid"), "event_id": event_id,
        "out": out, "out_source": out_source, "immediate": detail.get("splice_immediate"),
        "pts_s": splice_time.get("pts_time_s"), "pts": splice_time.get("pts_time"), "preroll_s": summary.get("preroll_s"),
        "duration_s": seconds, "auto_return": duration.get("auto_return"), "segmentation": labels or None,
        "stream_time_s": event.get("stream_time_s"), "packet": event.get("packet"), "crc_ok": event.get("crc_ok"),
    }
    return {key: value for key, value in row.items() if value is not None or key in ("id", "ts", "stream_id", "command")}
# ---- END scte35 brief
