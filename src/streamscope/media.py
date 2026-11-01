from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

from .worker import run_job

FRAME_EPSILON_S = 0.002
INDEX_VERSION = 6
NICE = shutil.which("nice")
IONICE = shutil.which("ionice")
CPUS = os.cpu_count() or 2
# Per-job decoder threads and concurrent jobs scale with the host but leave most cores to the receivers.
DECODE_THREADS = max(2, min(8, CPUS // 4))
DECODE_CONCURRENCY = max(2, min(6, CPUS // 5))
# Frames decoded per request; neighbours are cached so stepping does not decode again.
FRAME_WINDOW = {"jpg": 24, "png": 12}
FRAME_CACHE_BYTES = 2 << 30
PTS_WRAP = 1 << 33
DEINT_MODES = ("off", "auto", "bwdif", "yadif", "w3fdif")
PARITIES = ("auto", "tff", "bff")


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ValueError(f"{name} is not installed")
    return path


def _low(command: list[str]) -> list[str]:
    # Decoding must never compete with the live receivers for CPU or disk.
    prefix = [IONICE, "-c2", "-n7"] if IONICE else []
    return prefix + ([NICE, "-n", "10"] if NICE else []) + command


def deint_settings(mode: Any, parity: Any = None) -> tuple[str, str]:
    """Normalise request values; legacy 0/1 flags map to off/auto."""
    text = "off" if mode is None else str(mode).strip().lower()
    text = {
        "1": "auto",
        "true": "auto",
        "0": "off",
        "false": "off",
        "": "off",
        "none": "off",
    }.get(text, text)
    if text not in DEINT_MODES:
        raise ValueError(f"deinterlacer must be one of: {', '.join(DEINT_MODES)}")
    side = str(parity).strip().lower() if parity else "auto"
    if side not in PARITIES:
        raise ValueError(f"field order must be one of: {', '.join(PARITIES)}")
    return text, side


def _deint_filter(mode: str, parity: str) -> str:
    if mode == "off":
        return ""
    scope = "interlaced" if mode == "auto" else "all"
    if mode in ("auto", "bwdif"):
        return f"bwdif=mode=send_frame:parity={parity}:deint={scope}"
    if mode == "yadif":
        return f"yadif=mode=send_frame:parity={parity}:deint={scope}"
    return f"w3fdif=filter=complex:mode=frame:parity={parity}:deint={scope}"


def _key(*parts: Any) -> str:
    return hashlib.sha1("|".join(str(p) for p in parts).encode()).hexdigest()


def _file_key(path: Path, *extra: Any) -> str:
    stat = path.stat()
    return _key(path, stat.st_size, stat.st_mtime_ns, *extra)


def _decoder_revision() -> tuple[Any, ...]:
    tools = []
    for name in ("ffmpeg", "ffprobe"):
        tool = shutil.which(name)
        stat = Path(tool).stat() if tool else None
        tools.append((tool, stat.st_size, stat.st_mtime_ns) if stat else (name, 0, 0))
    return DECODE_THREADS, tuple(tools)


def _index_key(path: Path, stream: int) -> str:
    return _file_key(path, stream, f"v{INDEX_VERSION}-decoded", _decoder_revision())


def _rate(value: str | None) -> float | None:
    if not value or value in ("0/0", "N/A"):
        return None
    num, _, den = value.partition("/")
    return float(num) / float(den or 1) if float(den or 1) else None


HDR_SAMPLE_SECONDS = 10
HDR_SAMPLE_KEYFRAMES = 6
TRANSFERS = {
    "smpte2084": ("PQ", "SMPTE ST 2084 (PQ)"),
    "arib-std-b67": ("HLG", "ARIB STD-B67 (HLG)"),
    "bt709": ("SDR", "BT.709"),
    "smpte170m": ("SDR", "BT.601 (SMPTE 170M)"),
    "bt470bg": ("SDR", "BT.470 BG"),
    "bt470m": ("SDR", "BT.470 M"),
    "bt2020-10": ("SDR", "BT.2020 10-bit (SDR)"),
    "bt2020-12": ("SDR", "BT.2020 12-bit (SDR)"),
    "iec61966-2-1": ("SDR", "sRGB"),
    "iec61966-2-4": ("SDR", "xvYCC"),
    "linear": ("SDR", "Linear"),
    "smpte240m": ("SDR", "SMPTE 240M"),
    "smpte428": ("SDR", "SMPTE ST 428 (DCI)"),
}
PRIMARIES = {
    "bt709": "BT.709",
    "bt2020": "BT.2020",
    "smpte170m": "BT.601 525 (SMPTE 170M)",
    "bt470bg": "BT.601 625 (BT.470 BG)",
    "bt470m": "BT.470 M",
    "smpte431": "DCI-P3",
    "smpte432": "Display P3 (D65)",
    "smpte240m": "SMPTE 240M",
    "film": "Film",
}
MATRICES = {
    "bt709": "BT.709",
    "bt2020nc": "BT.2020 non-constant luminance",
    "bt2020c": "BT.2020 constant luminance",
    "smpte170m": "BT.601 (SMPTE 170M)",
    "bt470bg": "BT.601 (BT.470 BG)",
    "ictcp": "ICtCp",
    "gbr": "RGB (identity)",
    "fcc": "FCC",
    "smpte240m": "SMPTE 240M",
}
# CIE 1931 xy chromaticities as R, G, B, white point.
GAMUTS = {
    "BT.2020": ((0.708, 0.292), (0.170, 0.797), (0.131, 0.046), (0.3127, 0.3290)),
    "P3-D65": ((0.680, 0.320), (0.265, 0.690), (0.150, 0.060), (0.3127, 0.3290)),
    "DCI-P3": ((0.680, 0.320), (0.265, 0.690), (0.150, 0.060), (0.314, 0.351)),
    "BT.709": ((0.640, 0.330), (0.300, 0.600), (0.150, 0.060), (0.3127, 0.3290)),
}
DV_COMPATIBILITY = {
    0: "no cross-compatible base layer",
    1: "HDR10-compatible base layer",
    2: "SDR BT.709-compatible base layer",
    4: "HLG-compatible base layer",
    6: "Blu-ray HDR10-compatible base layer",
}


def _fraction(value: Any) -> float | None:
    if value is None:
        return None
    try:
        num, _, den = str(value).partition("/")
        return float(num) / float(den or 1) if float(den or 1) else None
    except ValueError:
        return None


def _signalled(value: Any) -> str | None:
    return None if value in (None, "", "unknown", "unspecified", "reserved") else str(value)


def _gamut(points: list[tuple[float, float]]) -> str:
    for name, ref in GAMUTS.items():
        if all(abs(a - b) <= 0.002 for p, r in zip(points, ref) for a, b in zip(p, r)):
            return name
    return "custom"


def _mastering(side: dict[str, Any]) -> dict[str, Any] | None:
    keys = ("red", "green", "blue", "white_point")
    points = [(_fraction(side.get(k + "_x")), _fraction(side.get(k + "_y"))) for k in keys]
    result: dict[str, Any] = {
        "max_luminance": _fraction(side.get("max_luminance")),
        "min_luminance": _fraction(side.get("min_luminance")),
    }
    if all(x is not None and y is not None for x, y in points):
        result.update(
            {k: [round(x, 4), round(y, 4)] for k, (x, y) in zip(keys, points)}
        )
        result["gamut"] = _gamut(points)  # type: ignore[arg-type]
    return result if any(v is not None for v in result.values()) else None


def _hdr_frames(path: Path, stream: int, cache_dir: Path | None) -> dict[str, Any]:
    """Sample decoded key frames for SEI/OBU-derived HDR side data."""
    cached = None
    if cache_dir is not None:
        key = _file_key(path, stream, "hdr-v1", HDR_SAMPLE_SECONDS, _decoder_revision())
        cached = cache_dir / "hdr" / f"{key}.json"
        if cached.is_file():
            try:
                return json.loads(cached.read_text())
            except (OSError, ValueError):
                pass
    try:
        process = subprocess.run(
            _low(
                [
                    _tool("ffprobe"),
                    "-v",
                    "error",
                    "-select_streams",
                    str(stream),
                    "-skip_frame",
                    "nokey",
                    "-read_intervals",
                    f"%+{HDR_SAMPLE_SECONDS}",
                    "-show_entries",
                    "frame=key_frame,pts_time,color_range,color_space,color_primaries,"
                    "color_transfer,chroma_location:frame_side_data_list",
                    "-of",
                    "json",
                    str(path),
                ]
            ),
            capture_output=True,
            text=True,
            timeout=45,
            check=False,
        )
        frames = json.loads(process.stdout or "{}").get("frames", [])
        result = {"frames": frames[:HDR_SAMPLE_KEYFRAMES], "sampled": len(frames)}
        if process.returncode and not frames:
            result["error"] = (process.stderr.strip() or "ffprobe failed")[:300]
    except (subprocess.TimeoutExpired, ValueError) as exc:
        return {"frames": [], "sampled": 0, "error": str(exc)[:300]}
    if cached is not None and "error" not in result:
        cached.parent.mkdir(parents=True, exist_ok=True)
        tmp = cached.with_suffix(f".{os.getpid()}.tmp")
        tmp.write_text(json.dumps(result))
        tmp.replace(cached)
    return result


def color_info(
    stream: dict[str, Any], sample: dict[str, Any], bit_depth: int | None
) -> dict[str, Any]:
    """Merge stream colour signalling and sampled frame side data into an HDR verdict."""
    frames = sample.get("frames") or []
    first = frames[0] if frames else {}

    def field(name: str) -> tuple[str | None, str]:
        if _signalled(stream.get(name)):
            return str(stream[name]), "stream"
        if _signalled(first.get(name)):
            return str(first[name]), "frame"
        return None, "not signalled"

    transfer, transfer_src = field("color_transfer")
    primaries, _ = field("color_primaries")
    matrix, _ = field("color_space")
    color_range, _ = field("color_range")
    chroma_location, _ = field("chroma_location")
    mastering = cll = dovi = ambient = None
    dynamic: dict[str, int] = {}
    side_types: set[str] = set()
    mastering_values: set[str] = set()
    for frame in frames:
        seen: set[str] = set()
        for side in frame.get("side_data_list") or []:
            kind = str(side.get("side_data_type") or "")
            side_types.add(kind)
            low = kind.lower()
            if low.startswith("mastering display"):
                value = _mastering(side)
                if value:
                    mastering = mastering or value
                    mastering_values.add(json.dumps(value, sort_keys=True))
            elif low.startswith("content light level"):
                cll = cll or {
                    "max_cll": side.get("max_content"),
                    "max_fall": side.get("max_average"),
                }
            elif "2094-40" in low or "hdr10+" in low:
                seen.add("HDR10+ (SMPTE ST 2094-40)")
            elif "vivid" in low or "cuva" in low:
                seen.add("HDR Vivid (CUVA 005)")
            elif "dolby vision" in low or "dovi" in low:
                seen.add("Dolby Vision RPU")
            elif low.startswith("ambient viewing"):
                ambient = {
                    "illuminance_lux": _fraction(side.get("ambient_illuminance")),
                    "light_x": _fraction(side.get("ambient_light_x")),
                    "light_y": _fraction(side.get("ambient_light_y")),
                }
        for kind in seen:
            dynamic[kind] = dynamic.get(kind, 0) + 1
    for side in stream.get("side_data_list") or []:
        kind = str(side.get("side_data_type") or "")
        low = kind.lower()
        if "dovi" in low or "dolby vision" in low:
            dovi = {
                "version": f"{side.get('dv_version_major', '?')}.{side.get('dv_version_minor', '?')}",
                "profile": side.get("dv_profile"),
                "level": side.get("dv_level"),
                "rpu": bool(side.get("rpu_present_flag")),
                "el": bool(side.get("el_present_flag")),
                "bl": bool(side.get("bl_present_flag")),
                "compatibility_id": side.get("dv_bl_signal_compatibility_id"),
            }
            dovi["compatibility"] = DV_COMPATIBILITY.get(
                dovi["compatibility_id"], "unknown compatibility"
            )
        elif low.startswith("mastering display") and not mastering:
            mastering = _mastering(side)
        elif low.startswith("content light level") and not cll:
            cll = {"max_cll": side.get("max_content"), "max_fall": side.get("max_average")}
    family = TRANSFERS.get(transfer or "", (None, None))[0]
    hdr10plus = "HDR10+ (SMPTE ST 2094-40)" in dynamic
    if dovi or "Dolby Vision RPU" in dynamic:
        profile = dovi.get("profile") if dovi else None
        compat = dovi.get("compatibility_id") if dovi else None
        name = "Dolby Vision"
        if profile is not None:
            name += f" profile {profile}" + (f".{compat}" if profile in (8, 9) and compat else "")
        fallback = {1: "HDR10", 2: "SDR", 4: "HLG", 6: "HDR10"}.get(compat)
        if not fallback and family == "HLG":
            fallback = "HLG"
        elif not fallback and family == "PQ" and profile != 5:
            fallback = "HDR10+" if hdr10plus else "HDR10" if (mastering or cll) else "PQ10"
        label = name + (f" · {fallback} fallback" if fallback else "")
        category = "HDR"
    elif family == "PQ":
        label = "HDR10+" if hdr10plus else "HDR10" if (mastering or cll) else "PQ10"
        if "HDR Vivid (CUVA 005)" in dynamic:
            label = "HDR Vivid (PQ)"
        category = "HDR"
    elif family == "HLG":
        label = "HLG" + (" · HDR Vivid" if "HDR Vivid (CUVA 005)" in dynamic else "")
        category = "HDR"
    elif primaries == "bt2020":
        label, category = "SDR · wide colour gamut (BT.2020)", "SDR"
    elif family == "SDR" or primaries or matrix:
        standard = PRIMARIES.get(primaries or "") or MATRICES.get(matrix or "") or "BT.709"
        label, category = f"SDR · {standard}", "SDR"
    else:
        label, category = "SDR (colour not signalled)", "unknown"
    warnings = []
    if category == "HDR" and bit_depth is not None and bit_depth < 10:
        warnings.append(f"{bit_depth}-bit video with an HDR transfer function; HDR expects ≥10-bit.")
    if family in ("PQ", "HLG") and primaries and primaries != "bt2020":
        warnings.append(f"HDR transfer signalled with {PRIMARIES.get(primaries, primaries)} primaries; BT.2100 uses BT.2020.")
    if family in ("PQ", "HLG") and matrix and matrix not in ("bt2020nc", "bt2020c", "ictcp"):
        warnings.append(f"HDR transfer signalled with {MATRICES.get(matrix, matrix)} matrix; BT.2100 uses BT.2020 NCL/CL or ICtCp.")
    if category == "HDR" and color_range == "pc":
        warnings.append("Full range signalled; broadcast HDR is normally limited (narrow) range.")
    if family is None and transfer is None:
        warnings.append("Transfer characteristics not signalled in the VUI; decoders will assume a default.")
    if family != "PQ" and (mastering or cll) and not dovi:
        warnings.append("Static HDR metadata present but transfer is not PQ; it will normally be ignored.")
    if family == "PQ" and not (mastering or cll) and not dovi and not dynamic:
        warnings.append("PQ without mastering display or content light level metadata (PQ10); displays use default tone mapping.")
    if cll and mastering and cll.get("max_cll") and mastering.get("max_luminance") and cll["max_cll"] > mastering["max_luminance"]:
        warnings.append("MaxCLL exceeds the mastering display peak luminance.")
    if cll and cll.get("max_cll") and cll.get("max_fall") and cll["max_fall"] > cll["max_cll"]:
        warnings.append("MaxFALL exceeds MaxCLL; content light level metadata is inconsistent.")
    if cll and cll.get("max_cll") == 0 and cll.get("max_fall") == 0:
        warnings.append("Content light level metadata is present but zero (unknown).")
    if len(mastering_values) > 1:
        warnings.append("Mastering display metadata changes between sampled key frames.")
    if transfer_src == "frame":
        warnings.append("Colour description found in decoded frames but not in the stream parameters.")
    return {
        "category": category,
        "format": label,
        "transfer": transfer,
        "transfer_name": TRANSFERS.get(transfer or "", (None, transfer))[1],
        "primaries": primaries,
        "primaries_name": PRIMARIES.get(primaries or "", primaries),
        "matrix": matrix,
        "matrix_name": MATRICES.get(matrix or "", matrix),
        "range": {"tv": "limited (narrow)", "pc": "full"}.get(color_range or "", color_range),
        "chroma_location": chroma_location,
        "bit_depth": bit_depth,
        "mastering_display": mastering,
        "content_light_level": cll,
        "dolby_vision": dovi,
        "dynamic_metadata": dynamic,
        "ambient_viewing": ambient,
        "side_data_types": sorted(t for t in side_types if t),
        "sampled_keyframes": sample.get("sampled", 0),
        "sample_error": sample.get("error"),
        "warnings": warnings,
    }


def probe(path: Path, cache_dir: Path | None = None) -> dict[str, Any]:
    process = subprocess.run(
        [
            _tool("ffprobe"),
            "-v",
            "error",
            "-show_programs",
            "-show_streams",
            "-show_format",
            "-of",
            "json",
            str(path),
        ],
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    if process.returncode:
        raise ValueError(process.stderr.strip() or "ffprobe failed")
    data = json.loads(process.stdout)
    start = float(data.get("format", {}).get("start_time") or 0)
    programs = {
        s["index"]: p.get("program_id")
        for p in data.get("programs", [])
        for s in p.get("streams", [])
    }
    pixel_formats = subprocess.run(
        [_tool("ffprobe"), "-v", "error", "-show_pixel_formats", "-of", "json"],
        capture_output=True,
        text=True,
        timeout=10,
        check=False,
    )
    formats = {
        item["name"]: item
        for item in json.loads(pixel_formats.stdout or "{}").get("pixel_formats", [])
    }
    streams = []
    for s in data.get("streams", []):
        item = {
            "index": s["index"],
            "pid": (
                int(s["id"], 16)
                if str(s.get("id", "")).startswith("0x")
                else s.get("id")
            ),
            "type": s.get("codec_type"),
            "codec": s.get("codec_name"),
            "profile": s.get("profile"),
            "language": s.get("tags", {}).get("language"),
            "program": programs.get(s["index"]),
            "start_time": (
                float(s["start_time"]) - start if s.get("start_time") else None
            ),
        }
        if s.get("codec_type") == "video":
            pixel = formats.get(s.get("pix_fmt"), {})
            chroma = {
                (0, 0): "4:4:4",
                (1, 0): "4:2:2",
                (1, 1): "4:2:0",
                (2, 0): "4:1:1",
                (0, 1): "4:4:0",
            }.get((pixel.get("log2_chroma_w"), pixel.get("log2_chroma_h")), "unknown")
            if pixel.get("flags", {}).get("rgb"):
                chroma = "RGB"
            elif pixel.get("nb_components") == 1:
                chroma = "monochrome"
            depths = [
                component["bit_depth"]
                for component in pixel.get("components", [])
                if "bit_depth" in component
            ]
            item.update(
                {
                    "width": s.get("width"),
                    "height": s.get("height"),
                    "pix_fmt": s.get("pix_fmt"),
                    "chroma_sampling": chroma,
                    "bit_depth": max(depths) if depths else None,
                    "field_order": s.get("field_order"),
                    "fps": _rate(s.get("r_frame_rate")),
                    "avg_fps": _rate(s.get("avg_frame_rate")),
                    "level": s.get("level"),
                    "color_space": s.get("color_space"),
                    "sar": s.get("sample_aspect_ratio"),
                    "dar": s.get("display_aspect_ratio"),
                }
            )
            item["color"] = color_info(
                s, _hdr_frames(path, s["index"], cache_dir), item["bit_depth"]
            )
        elif s.get("codec_type") == "audio":
            item.update(
                {
                    "channels": s.get("channels"),
                    "layout": s.get("channel_layout"),
                    "sample_rate": s.get("sample_rate"),
                    "language": s.get("tags", {}).get("language"),
                }
            )
        streams.append(item)
        if cache_dir is not None and item["type"] == "video":
            cached = (
                cache_dir
                / "index"
                / f"{_index_key(path, item['index'])}.json"
            )
            if cached.is_file():
                item["gop"] = (
                    json.loads(cached.read_text()).get("stream", {}).get("gop")
                )
    return {
        "path": str(path),
        "start_time": start,
        "duration": float(data.get("format", {}).get("duration") or 0),
        "streams": streams,
    }


def _ue(data: bytes, bit: int) -> tuple[int | None, int]:
    zeros = 0
    while bit < len(data) * 8 and not (data[bit >> 3] >> (7 - (bit & 7))) & 1:
        zeros += 1
        bit += 1
    if bit >= len(data) * 8 or zeros > 31:
        return None, bit
    bit += 1
    value = 0
    for _ in range(zeros):
        if bit >= len(data) * 8:
            return None, bit
        value = (value << 1) | ((data[bit >> 3] >> (7 - (bit & 7))) & 1)
        bit += 1
    return (1 << zeros) - 1 + value, bit


def _rbsp(data: bytes) -> bytes:
    return data.replace(b"\x00\x00\x03", b"\x00\x00")


def _picture_type(es: bytes, codec: str) -> str | None:
    """Picture type of the access unit starting at the beginning of `es` (Annex B / MPEG-2 ES)."""
    pos = es.find(b"\x00\x00\x01")
    closed_gop = None
    while 0 <= pos and pos + 4 <= len(es):
        header = es[pos + 3 : pos + 40]
        if codec == "h264":
            kind = header[0] & 0x1F
            if kind == 5:
                return "IDR"
            if kind == 1:
                _, bit = _ue(_rbsp(header[1:]), 0)
                slice_type, _ = _ue(_rbsp(header[1:]), bit)
                return (
                    {0: "P", 1: "B", 2: "I", 3: "P", 4: "I"}.get((slice_type or 0) % 5)
                    if slice_type is not None
                    else None
                )
        elif codec == "hevc":
            kind = (header[0] >> 1) & 0x3F
            if kind in (19, 20):
                return "IDR"
            if kind == 21:
                return "CRA"
            if 16 <= kind <= 18:
                return "BLA"
            if kind <= 9:
                return "P/B"
        elif codec == "vvc" and len(header) >= 2 and not header[0] & 0x80:
            kind = header[1] >> 3
            if kind in (7, 8):
                return "IDR"
            if kind == 9:
                return "CRA"
            if kind == 10:
                return "GDR"
            if kind <= 3:
                return "P/B"
        elif codec in ("mpeg2video", "mpeg1video"):
            if header[0] == 0xB8 and len(header) >= 5:
                closed_gop = bool(header[4] & 0x40)
            elif header[0] == 0x00 and len(header) >= 3:
                kind = {1: "I", 2: "P", 3: "B", 4: "D"}.get((header[2] >> 3) & 7)
                return "I(closed)" if kind == "I" and closed_gop else kind
        pos = es.find(b"\x00\x00\x01", pos + 3)
    return None


def _picture_types(
    path: Path, pid: int, codec: str, positions: list[int], metadata: bool = False
) -> list[Any]:
    if codec not in ("h264", "hevc", "vvc", "mpeg2video", "mpeg1video"):
        return [None] * len(positions)
    types: list[str | None] = []
    with path.open("rb") as handle:
        for pos in positions:
            found = None
            es = bytearray()
            for size in (16 << 10, 128 << 10):
                handle.seek(pos)
                chunk = handle.read(size)
                es.clear()
                started = False
                for offset in range(0, len(chunk) - 187, 188):
                    packet = chunk[offset : offset + 188]
                    if (
                        packet[0] != 0x47
                        or ((packet[1] & 0x1F) << 8 | packet[2]) != pid
                        or not packet[3] & 0x10
                    ):
                        continue
                    if packet[1] & 0x40:
                        if started:
                            break
                        started = True
                    if not started:
                        continue
                    start = 4 + (packet[4] + 1 if packet[3] & 0x20 else 0)
                    payload = packet[start:]
                    if packet[1] & 0x40 and payload[:3] == b"\x00\x00\x01":
                        payload = payload[9 + payload[8] :]
                    es += payload
                found = _picture_type(bytes(es), codec)
                if found:
                    if metadata:
                        traits = {
                            "access": found,
                            "reference_b": False,
                            "temporal_id": None,
                            "gop_closed": None,
                        }
                        if codec in ("mpeg2video", "mpeg1video"):
                            gop = es.find(b"\x00\x00\x01\xb8")
                            if gop >= 0 and gop + 7 < len(es):
                                traits["gop_closed"] = bool(es[gop + 7] & 0x40)
                        for match in re.finditer(b"\x00\x00\x01", es):
                            header = es[match.end() : match.end() + 2]
                            if not header:
                                continue
                            if codec == "h264" and header[0] & 31 in (1, 5):
                                traits["reference_b"] = found == "B" and bool(
                                    header[0] & 0x60
                                )
                                break
                            if (
                                codec == "hevc"
                                and len(header) > 1
                                and (header[0] >> 1) & 63 <= 31
                            ):
                                traits["temporal_id"] = (header[1] & 7) - 1
                                break
                            if codec == "vvc" and len(header) > 1 and not header[0] & 0x80 and header[1] >> 3 <= 11:
                                traits["temporal_id"] = (header[1] & 7) - 1
                                break
                        found = traits
                    break
            types.append(found)
    return types


def frame_index(path: Path, stream: int, cache_dir: Path) -> dict[str, Any]:
    cache = cache_dir / "index" / f"{_index_key(path, stream)}.json"
    if cache.is_file():
        return json.loads(cache.read_text())
    # Building the index parses the whole file; keep that out of the live process.
    return run_job(
        "frame_index",
        {"path": str(path), "stream": stream, "cache_dir": str(cache_dir)},
        timeout=1800,
    )


def build_frame_index(path: Path, stream: int, cache_dir: Path) -> dict[str, Any]:
    cache = cache_dir / "index" / f"{_index_key(path, stream)}.json"
    info = probe(path)
    video = next((s for s in info["streams"] if s["index"] == stream), None)
    if not video or video["type"] != "video":
        raise ValueError("selected stream is not video")
    process = subprocess.run(
        _low(
            [
                _tool("ffprobe"),
                "-threads",
                str(DECODE_THREADS),
                "-v",
                "error",
                "-select_streams",
                str(stream),
                "-show_frames",
                "-show_entries",
                "frame=pts,best_effort_timestamp,pkt_pos,pkt_size,key_frame,pict_type",
                "-of",
                "compact=p=0",
                str(path),
            ]
        ),
        capture_output=True,
        text=True,
        timeout=600,
        check=False,
    )
    if process.returncode:
        raise ValueError(process.stderr.strip() or "ffprobe failed")
    decode: list[dict[str, Any]] = []
    for line in process.stdout.splitlines():
        fields = dict(item.split("=", 1) for item in line.split("|") if "=" in item)
        pts_value = fields.get("pts", fields.get("best_effort_timestamp", ""))
        if not pts_value.lstrip("-").isdigit():
            continue
        pts = int(pts_value)
        position = fields.get("pkt_pos", "0")
        size = fields.get("pkt_size", "0")
        decode.append(
            {
                "pts": pts,
                "dts": pts,
                "pos": int(position) if position.isdigit() else 0,
                "size": int(size) if size.isdigit() else 0,
                "key": fields.get("key_frame") == "1",
                "type": fields.get("pict_type", "?"),
            }
        )
    if not decode:
        raise ValueError(
            "FFmpeg did not output any decoded frames for this video stream"
        )
    traits = _picture_types(
        path, video["pid"], video["codec"], [f["pos"] for f in decode], metadata=True
    )
    for frame, detail in zip(decode, traits):
        frame["access"] = detail.get("access") if isinstance(detail, dict) else None
        frame["gop_closed"] = (
            detail.get("gop_closed") if isinstance(detail, dict) else None
        )
    access = [frame.get("access") for frame in decode]
    closed = sum(value in ("IDR", "BLA", "I(closed)") for value in access)
    open_headers = sum(
        item.get("gop_closed") is False for item in traits if isinstance(item, dict)
    )
    reference_b = sum(
        bool(item.get("reference_b")) for item in traits if isinstance(item, dict)
    )
    temporal_ids = sorted(
        {
            item["temporal_id"]
            for item in traits
            if isinstance(item, dict) and item.get("temporal_id") is not None
        }
    )
    video["gop"] = {
        "closed_entries": closed,
        "open_headers": open_headers,
        "cra_entries": access.count("CRA"),
        "status": (
            "mixed open and closed GOP headers"
            if open_headers and closed
            else (
                "open GOP headers"
                if open_headers
                else (
                    "closed random-access entries present; other GOPs not proven"
                    if closed
                    else (
                        "non-IDR I pictures; closed GOP not established"
                        if "I" in access
                        else "unknown"
                    )
                )
            )
        ),
        "hierarchy": (
            (
                "reference B pictures observed; field/frame hierarchy not proven"
                if video.get("field_order") not in (None, "progressive", "unknown")
                else "reference B pictures observed"
            )
            if reference_b
            else (
                "temporal layers observed"
                if len(temporal_ids) > 1
                else "not established"
            )
        ),
        "reference_b_frames": reference_b,
        "temporal_ids": temporal_ids,
    }
    segments: list[list[dict[str, Any]]] = []
    keys: list[int] = []
    previous = None
    for frame in decode:
        if previous is None or not 0 < frame["dts"] - previous <= 2 * 90000:
            segments.append([])
        previous = frame["dts"]
        if frame["key"]:
            keys.append(frame["pos"])
        frame["seek"] = keys[-2] if len(keys) >= 2 else (keys[-1] if keys else 0)
        segments[-1].append(frame)
    duration = 1001 / 60000 / 90000
    frames: list[dict[str, Any]] = []
    base = 0.0
    first_key_pts = next((f["pts"] for f in decode if f["key"]), None)
    for number, segment in enumerate(segments):
        segment.sort(key=lambda f: f["pts"])
        first = segment[0]["pts"]
        steps = [
            b["pts"] - a["pts"]
            for a, b in zip(segment, segment[1:])
            if b["pts"] > a["pts"]
        ]
        duration = min(steps) / 90000 if steps else duration
        for frame in segment:
            frames.append(
                {
                    **frame,
                    "t": round(base + (frame["pts"] - first) / 90000, 6),
                    "segment": number,
                }
            )
        base = frames[-1]["t"] + duration
    result = {
        "stream": video,
        "count": len(frames),
        "segments": len(segments),
        "decoded_index": True,
        "version": INDEX_VERSION,
        "decoder_warnings": process.stderr.strip()[-4000:],
        "access": [f.get("access") for f in frames],
        "gop_closed": [f.get("gop_closed") for f in frames],
        "bytes_per_second": path.stat().st_size / max(info["duration"], 0.001),
        "t": [f["t"] for f in frames],
        "pts": [f["pts"] for f in frames],
        "seek": [f["seek"] for f in frames],
        "pos": [f["pos"] for f in frames],
        "types": [f["type"] for f in frames],
        "size": [f["size"] for f in frames],
        "key": [i for i, f in enumerate(frames) if f["key"]],
        "leading": [],
        "segment_starts": [
            i
            for i, f in enumerate(frames)
            if i == 0 or f["segment"] != frames[i - 1]["segment"]
        ],
    }
    cache.parent.mkdir(parents=True, exist_ok=True)
    cache.write_text(json.dumps(result))
    return result


SHOWINFO = re.compile(r"pts:\s*(-?\d+).*?iskey:(\d).*?type:(\w).*?checksum:(\w+)", re.S)


def _slice(
    path: Path, index: dict[str, Any], n: int, backoff_s: float, workdir: Path
) -> Path:
    # Byte slices keep raw timestamps intact; time seeks are unreliable across PTS discontinuities.
    seek = index["seek"][n]
    start = max(
        seek - (int(index["bytes_per_second"] * backoff_s) // 188) * 188, seek % 188
    )
    length = int(index["bytes_per_second"] * (backoff_s + 4)) + (
        index["pos"][n] - start if "pos" in index else 0
    )
    target = workdir / f"slice-{n}-{backoff_s}.ts"
    with path.open("rb") as source, target.open("wb") as out:
        source.seek(start)
        out.write(source.read(max(length, 4 << 20)))
    return target


def _input(slice_path: Path) -> list[str]:
    return ["-copyts", "-i", str(slice_path)]


def _decoded_slice(
    path: Path,
    index: dict[str, Any],
    numbers: list[int],
    backoff_s: float,
    workdir: Path,
) -> Path | None:
    """Copy the bytes from two keyframes before the window to just past its last frame."""
    positions = [index["pos"][k] for k in numbers]
    if not any(positions) and min(numbers) > 0:
        return None  # the index has no byte positions
    seek = min(index["seek"][k] for k in numbers)
    rate = index["bytes_per_second"]
    # The backoff picks up PAT/PMT and parameter sets sent ahead of the keyframe.
    start = max(seek - (int(rate * backoff_s) // 188) * 188, seek % 188)
    end = max(p + index["size"][k] for p, k in zip(positions, numbers))
    # Margin covers reordering delay, the second field and packets interleaved after the frame.
    end += max(int(rate), 2 << 20)
    target = workdir / f"window-{numbers[0]}-{backoff_s}.ts"
    with path.open("rb") as source, target.open("wb") as out:
        source.seek(start)
        remaining = end - start
        while remaining > 0:
            chunk = source.read(min(remaining, 8 << 20))
            if not chunk:
                break
            out.write(chunk)
            remaining -= len(chunk)
    return target


def _window(index: dict[str, Any], n: int, before: int, after: int) -> list[int]:
    """Display-order frames around n in the same PTS segment without a 33-bit wrap."""
    starts = index.get("segment_starts") or [0]
    seg_lo = max(s for s in starts if s <= n)
    seg_hi = min([s for s in starts if s > n] + [index["count"]])
    pts = [p % PTS_WRAP for p in index["pts"]]
    lo = n
    while lo > max(seg_lo, n - before) and pts[lo - 1] < pts[lo]:
        lo -= 1
    hi = n
    while hi + 1 < min(seg_hi, n + after + 1) and pts[hi + 1] > pts[hi]:
        hi += 1
    return list(range(lo, hi + 1))


def _select(
    index: dict[str, Any],
    n: int,
    deint: str = "off",
    parity: str = "auto",
    by_pts: bool = False,
    last: int | None = None,
) -> str:
    # Deinterlace first: the filter needs the neighbouring fields/frames that select would discard.
    if index.get("decoded_index") and not by_pts:
        chain = f"select='eq(n,{n})'"  # decoding from the file start: count frames
    else:
        lo = index["pts"][n] % PTS_WRAP
        hi = index["pts"][last if last is not None else n] % PTS_WRAP
        chain = (
            f"select='between(mod(pts,{PTS_WRAP}),{lo},{hi})'"
            if hi != lo
            else f"select='eq(mod(pts,{PTS_WRAP}),{lo})'"
        )
    prefix = _deint_filter(deint, parity)
    # Deinterlacers halve the timebase (output PTS doubles), so restore 1/90000 before matching the raw PTS.
    return f"{prefix},settb=1/90000,{chain}" if prefix else chain


_CACHE_LOCK = threading.Lock()
_FRAME_LOCKS = [threading.Lock() for _ in range(32)]


def _frame_cache_dir(
    cache_dir: Path,
    path: Path,
    index: dict[str, Any],
    fmt: str,
    deint: str,
    parity: str,
) -> Path:
    return (
        cache_dir
        / "frames"
        / _file_key(
            path, index["stream"]["index"], index.get("version"), _decoder_revision(), fmt, deint, parity
        )
    )


def _cache_get(folder: Path, n: int, fmt: str) -> tuple[bytes, dict[str, Any]] | None:
    try:
        data = (folder / f"{n}.{fmt}").read_bytes()
        info = json.loads((folder / f"{n}.json").read_text())
    except (OSError, ValueError):
        return None
    try:
        os.utime(folder)  # least-recently-used pruning works on folder mtimes
    except OSError:
        pass
    return data, {**info, "cached": True}


def _cache_put(
    folder: Path, frames: dict[int, tuple[bytes, dict[str, Any]]], fmt: str
) -> None:
    try:
        folder.mkdir(parents=True, exist_ok=True)
        for n, (data, info) in frames.items():
            # Image first, info last: _cache_get only trusts a frame once its info exists.
            for name, payload in (
                (f"{n}.{fmt}", data),
                (f"{n}.json", json.dumps(info).encode()),
            ):
                temp = folder / f".{name}.{os.getpid()}.{threading.get_ident()}"
                temp.write_bytes(payload)
                temp.replace(folder / name)
        _cache_prune(folder.parent)
    except OSError:
        pass  # the cache only saves time; a full disk must not fail the request


def _cache_prune(root: Path, limit: int = FRAME_CACHE_BYTES) -> None:
    with _CACHE_LOCK:
        folders = []
        total = 0
        for entry in os.scandir(root):
            if not entry.is_dir():
                continue
            size = sum(f.stat().st_size for f in os.scandir(entry.path) if f.is_file())
            folders.append((entry.stat().st_mtime, size, entry.path))
            total += size
        for _, size, folder in sorted(folders):
            if total <= limit:
                break
            shutil.rmtree(folder, ignore_errors=True)
            total -= size


def _encode_args(fmt: str) -> tuple[str, list[str]]:
    if fmt == "jpg":
        return "format=yuvj444p", ["-c:v", "mjpeg", "-q:v", "2"]
    return "format=rgb24", ["-c:v", "png", "-compression_level", "1"]


def _decode_window(
    path: Path,
    index: dict[str, Any],
    numbers: list[int],
    fmt: str,
    deint: str,
    parity: str,
    backoff_s: float,
) -> dict[int, tuple[bytes, dict[str, Any]]]:
    """Decode a keyframe-aligned byte slice and return the window frames matched by PTS."""
    pixel, codec = _encode_args(fmt)
    filters = (["showinfo@src"] if deint != "off" else []) + [
        _select(index, numbers[0], deint, parity, by_pts=True, last=numbers[-1]),
        "showinfo@out",
        "scale=flags=accurate_rnd+full_chroma_int:in_color_matrix=auto:out_range=full",
        pixel,
    ]
    wanted = {index["pts"][k] % PTS_WRAP: k for k in numbers}
    with tempfile.TemporaryDirectory(prefix="streamscope-") as workdir:
        source = _decoded_slice(path, index, numbers, backoff_s, Path(workdir))
        if source is None:
            return {}
        process = subprocess.run(
            _low(
                [
                    _tool("ffmpeg"),
                    "-hide_banner",
                    "-nostdin",
                    "-threads",
                    str(DECODE_THREADS),
                    *_input(source),
                    "-map",
                    f"0:{index['stream']['index']}",
                    "-an",
                    "-sn",
                    "-dn",
                    "-frames:v",
                    str(len(numbers)),
                    "-fps_mode",
                    "passthrough",
                    "-vf",
                    ",".join(filters),
                    *codec,
                    "-f",
                    "image2",
                    str(Path(workdir) / f"f-%05d.{fmt}"),
                ]
            ),
            capture_output=True,
            timeout=120,
            check=False,
        )
        outputs = _showinfo(process.stderr.decode(errors="replace"))
        seen = [item["pts"] for item in outputs]
        if process.returncode or len(set(seen)) != len(seen):
            return {}  # duplicate PTS means another PTS segment leaked into the slice
        frames: dict[int, tuple[bytes, dict[str, Any]]] = {}
        for number, item in enumerate(outputs, 1):
            k = wanted.get(item["pts"])
            image = Path(workdir) / f"f-{number:05d}.{fmt}"
            if k is None or not image.is_file():
                continue
            info = {
                "n": k,
                "t": index["t"][k],
                "pts": index["pts"][k],
                "size": index["size"][k],
                "decoded_pts": item["pts"],
                "key": item["key"],
                "pict_type": item["pict_type"],
                "checksum": item["checksum"],
                "exact": True,
                "interlace": item["interlace"],
                # Decoding starts two keyframes back, so every reference of the window is present;
                # errors from the first GOP's leading pictures are expected and not reported.
                "reference_warning": False,
                "preview_bit_depth": 8,
                "decode_from_start": False,
                "decode_window": len(numbers),
                "deinterlacer": (
                    deint if deint == "off" else f"{deint} ({parity} field order)"
                ),
            }
            frames[k] = (image.read_bytes(), info)
        return frames


def extract_frame(
    path: Path,
    index: dict[str, Any],
    n: int,
    fmt: str = "png",
    deint: str = "off",
    parity: str = "auto",
    cache_dir: Path | None = None,
) -> tuple[bytes, dict[str, Any]]:
    lock = _FRAME_LOCKS[hash((str(path), index["stream"]["index"], fmt, deint, parity)) % len(_FRAME_LOCKS)]
    with lock:
        return _extract_frame(path, index, n, fmt, deint, parity, cache_dir)


def _extract_frame(
    path: Path,
    index: dict[str, Any],
    n: int,
    fmt: str = "png",
    deint: str = "off",
    parity: str = "auto",
    cache_dir: Path | None = None,
) -> tuple[bytes, dict[str, Any]]:
    if not 0 <= n < index["count"]:
        raise ValueError("frame number out of range")
    if not index.get("decoded_index") and n in index.get("leading", []):
        raise ValueError(
            f"frame {n} precedes the first keyframe of the capture and cannot be decoded"
        )
    deint, parity = deint_settings(deint, parity)
    fmt = "jpg" if fmt == "jpg" else "png"
    if index.get("decoded_index"):
        folder = (
            _frame_cache_dir(cache_dir, path, index, fmt, deint, parity)
            if cache_dir
            else None
        )
        if folder:
            hit = _cache_get(folder, n, fmt)
            if hit:
                return hit
        size = FRAME_WINDOW[fmt] if folder else 1
        # Stepping backwards (next frame already cached) decodes the frames before n instead.
        backwards = bool(folder and (folder / f"{n + 1}.json").is_file())
        numbers = _window(
            index, n, size - 1 if backwards else 0, 0 if backwards else size - 1
        )
        for backoff in (0.5, 3.0):
            frames = _decode_window(path, index, numbers, fmt, deint, parity, backoff)
            if n in frames:
                if folder:
                    _cache_put(folder, frames, fmt)
                return frames[n][0], {**frames[n][1], "cached": False}
        # Fall back to decoding from the start of the file (slow but always exact).
    stream = index["stream"]["index"]
    # showinfo@src sees the decoder's own interlace flags before any deinterlacing.
    pixel, codec = _encode_args(fmt)
    filters = (["showinfo@src"] if deint != "off" else []) + [
        # Frame counting drifts when FFmpeg emits pictures ffprobe did not index (seen on PAFF H.264),
        # so match the PTS whenever it is unique, i.e. the file has a single PTS segment.
        _select(index, n, deint, parity, by_pts=index.get("segments", 1) == 1),
        "showinfo@out",
        "scale=flags=accurate_rnd+full_chroma_int:in_color_matrix=auto:out_range=full",
        pixel,
    ]
    error = "decode failed"
    with tempfile.TemporaryDirectory(prefix="streamscope-") as workdir:
        for backoff in ((None,) if index.get("decoded_index") else (1.5, 6.0)):
            source = (
                path
                if backoff is None
                else _slice(path, index, n, backoff, Path(workdir))
            )
            command = _low(
                [
                    _tool("ffmpeg"),
                    "-hide_banner",
                    "-nostdin",
                    "-threads",
                    str(DECODE_THREADS),
                    *_input(source),
                    "-map",
                    f"0:{stream}",
                    "-an",
                    "-sn",
                    "-dn",
                    "-frames:v",
                    "1",
                    "-fps_mode",
                    "passthrough",
                    "-vf",
                    ",".join(filters),
                    *codec,
                    "-f",
                    "image2pipe",
                    "pipe:1",
                ]
            )
            process = subprocess.run(
                command, capture_output=True, timeout=120, check=False
            )
            stderr = process.stderr.decode(errors="replace")
            if process.returncode == 0 and process.stdout:
                info = _frame_info(stderr, index, n)
                info["reference_warning"] = bool(
                    re.search(
                        r"missing reference|reference picture missing|error while decoding|mmco",
                        stderr,
                        re.I,
                    )
                )
                info["preview_bit_depth"] = 8
                info["decode_from_start"] = bool(index.get("decoded_index"))
                info["deinterlacer"] = (
                    deint if deint == "off" else f"{deint} ({parity} field order)"
                )
                return process.stdout, info
            error = stderr.strip().splitlines()[-1] if stderr.strip() else error
    raise ValueError(f"frame {n} could not be decoded: {error}")


def _showinfo(stderr: str) -> list[dict[str, Any]]:
    """Output frames in order; interlace flags come from the decoder side when present."""
    names = {"P": "progressive", "T": "top field first", "B": "bottom field first"}
    source: dict[int, str] = {}
    outputs: list[dict[str, Any]] = []
    for line in stderr.splitlines():
        if "showinfo@" not in line or "checksum:" not in line:
            continue
        match = SHOWINFO.search(line)
        if not match:
            continue
        interlace = re.search(r" i:(\w)", line)
        flag = names.get(interlace.group(1) if interlace else "", "unknown")
        pts = int(match.group(1)) % PTS_WRAP
        if "showinfo@src" in line:
            source.setdefault(pts, flag)
            continue
        outputs.append(
            {
                "pts": pts,
                "key": match.group(2) == "1",
                "pict_type": match.group(3),
                "checksum": match.group(4),
                "interlace": flag,
            }
        )
    for item in outputs:
        item["interlace"] = source.get(item["pts"], item["interlace"])
    return outputs


def _frame_info(stderr: str, index: dict[str, Any], n: int) -> dict[str, Any]:
    info: dict[str, Any] = {
        "n": n,
        "t": index["t"][n],
        "pts": index["pts"][n],
        "size": index["size"][n],
    }
    outputs = _showinfo(stderr)
    if outputs:
        first = outputs[0]
        info.update(
            {
                "decoded_pts": first["pts"],
                "key": first["key"],
                "pict_type": first["pict_type"],
                "checksum": first["checksum"],
                "exact": first["pts"] == index["pts"][n] % PTS_WRAP,
                "interlace": first["interlace"],
            }
        )
    return info


def _metric_slice(path: Path, index: dict[str, Any], n: int, workdir: Path) -> Path:
    if index.get("decoded_index"):
        return _decoded_slice(path, index, [n], 0.5, workdir) or path
    return _slice(path, index, n, 1.5, workdir)


def compare_metrics(
    a: Path,
    a_index: dict[str, Any],
    a_n: int,
    b: Path,
    b_index: dict[str, Any],
    b_n: int,
    deint: str = "off",
    parity: str = "auto",
) -> dict[str, Any]:
    deint, parity = deint_settings(deint, parity)
    width, height = a_index["stream"]["width"], a_index["stream"]["height"]
    # Slices start at a keyframe, so frames are matched by PTS rather than by count.
    graph = (
        f"[0:{a_index['stream']['index']}]{_select(a_index, a_n, deint, parity, by_pts=True)},setpts=PTS-STARTPTS,format=yuv420p,split[a1][a2];"
        f"[1:{b_index['stream']['index']}]{_select(b_index, b_n, deint, parity, by_pts=True)},setpts=PTS-STARTPTS,"
        f"scale={width}:{height}:flags=bicubic,format=yuv420p,split[b1][b2];"
        "[a1][b1]psnr[p];[a2][b2]ssim[s]"
    )
    with tempfile.TemporaryDirectory(prefix="streamscope-") as workdir:
        a_dir, b_dir = Path(workdir) / "a", Path(workdir) / "b"
        a_dir.mkdir()
        b_dir.mkdir()
        a_src = _metric_slice(a, a_index, a_n, a_dir)
        b_src = _metric_slice(b, b_index, b_n, b_dir)
        command = _low(
            [
                _tool("ffmpeg"),
                "-hide_banner",
                "-nostdin",
                "-threads",
                str(DECODE_THREADS),
                *_input(a_src),
                *_input(b_src)[1:],
                "-filter_complex",
                graph,
                "-map",
                "[p]",
                "-map",
                "[s]",
                "-frames:v",
                "1",
                "-f",
                "null",
                "-",
            ]
        )
        process = subprocess.run(
            command, capture_output=True, text=True, timeout=120, check=False
        )
    if process.returncode:
        raise ValueError(
            process.stderr.strip().splitlines()[-1]
            if process.stderr
            else "metric failed"
        )
    result: dict[str, Any] = {}
    psnr = re.search(
        r"PSNR y:([\d.inf]+) u:([\d.inf]+) v:([\d.inf]+) average:([\d.inf]+)",
        process.stderr,
    )
    ssim = re.search(
        r"SSIM Y:([\d.]+).*?U:([\d.]+).*?V:([\d.]+).*?All:([\d.]+)", process.stderr
    )
    if psnr:
        result["psnr"] = dict(
            zip(("y", "u", "v", "average"), (float(v) for v in psnr.groups()))
        )
    if ssim:
        result["ssim"] = dict(
            zip(("y", "u", "v", "all"), (float(v) for v in ssim.groups()))
        )
    return result


class ProxyManager:
    """Builds browser-playable MP4 proxies in the background."""

    def __init__(self, cache_dir: Path) -> None:
        self.dir = cache_dir / "proxy"
        self.jobs: dict[str, dict[str, Any]] = {}
        self.lock = threading.Lock()

    def path_for(self, key: str) -> Path:
        if not re.fullmatch(r"[0-9a-f]{40}", key):
            raise ValueError("invalid proxy key")
        return self.dir / f"{key}.mp4"

    def status(self, key: str) -> dict[str, Any]:
        if self.path_for(key).is_file():
            meta = self.dir / f"{key}.json"
            return {
                "key": key,
                "status": "complete",
                "progress": 1.0,
                **(json.loads(meta.read_text()) if meta.is_file() else {}),
            }
        return self.jobs.get(key, {"key": key, "status": "missing"})

    def request(
        self, path: Path, stream: int, deint: str = "off", parity: str = "auto", width: int = 1280
    ) -> dict[str, Any]:
        if width not in (0, 960, 1280):
            raise ValueError("Playback width must be 960, 1280 or 0 (original)")
        deint, parity = deint_settings(deint, parity)
        key = _file_key(path, stream, deint, parity, width, _index_key(path, stream), "proxy-v5")
        with self.lock:
            current = self.status(key)
            if current["status"] in ("complete", "running"):
                return current
            self.jobs[key] = {"key": key, "status": "running", "progress": 0.0}
        threading.Thread(
            target=self._build, args=(key, path, stream, deint, parity, width), daemon=True
        ).start()
        return self.jobs[key]

    def _build(
        self, key: str, path: Path, stream: int, deint: str, parity: str, width: int = 1280
    ) -> None:
        job = self.jobs[key]
        try:
            info = probe(path)
            index = frame_index(path, stream, self.dir.parent)
            video = next(s for s in info["streams"] if s["index"] == stream)
            program_audio = next(
                (
                    s
                    for s in info["streams"]
                    if s["type"] == "audio" and s["program"] == video["program"]
                ),
                None,
            )
            interlaced = video.get("field_order") not in (
                None,
                "progressive",
                "unknown",
            )
            # Browsers cannot display interlaced video, so flagged-interlaced sources are always deinterlaced.
            effective = deint if deint != "off" else ("auto" if interlaced else "off")
            copy = (
                video["codec"] == "h264"
                and width == 0
                and effective == "off"
                and video.get("pix_fmt") == "yuv420p"
            )
            video_args = (
                ["-c:v", "copy"]
                if copy
                else [
                    "-vf",
                    (
                        _deint_filter(effective, parity) + ","
                        if effective != "off"
                        else ""
                    )
                    + (f"scale=w='min(iw,{width})':h=-2," if width else "") + "format=yuv420p",
                    "-c:v",
                    "libx264",
                    "-preset",
                    "veryfast",
                    "-crf",
                    "20" if width else "16",
                    "-tune",
                    "fastdecode",
                    "-g",
                    "30",
                ]
            )
            self.dir.mkdir(parents=True, exist_ok=True)
            temporary = self.dir / f"{key}.tmp.mp4"
            command = _low(
                [
                    _tool("ffmpeg"),
                    "-hide_banner",
                    "-nostdin",
                    "-threads",
                    str(DECODE_THREADS),
                    "-filter_threads",
                    "2",
                    "-y",
                    "-i",
                    str(path),
                    "-map",
                    f"0:{stream}",
                ]
            )
            if program_audio:
                command += [
                    "-map",
                    f"0:{program_audio['index']}",
                    "-c:a",
                    "aac",
                    "-b:a",
                    "160k",
                    "-ac",
                    "2",
                ]
            command += [
                *video_args,
                "-fps_mode",
                "passthrough",
                "-threads:v",
                str(DECODE_THREADS),
                "-movflags",
                "+faststart",
                "-progress",
                "pipe:1",
                "-nostats",
                str(temporary),
            ]
            process = subprocess.Popen(
                command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
            )
            assert process.stdout is not None
            duration = info["duration"] or 1
            for line in process.stdout:
                if line.startswith("out_time_us="):
                    try:
                        job["progress"] = min(
                            int(line.split("=")[1]) / 1e6 / duration, 0.99
                        )
                    except ValueError:
                        pass
            stderr = process.stderr.read() if process.stderr else ""
            if process.wait():
                raise ValueError(
                    stderr.strip().splitlines()[-1]
                    if stderr.strip()
                    else "proxy encode failed"
                )
            proxy = probe(temporary)
            proxy_video = next(s for s in proxy["streams"] if s["type"] == "video")
            meta = {
                "source_first_frame": index["t"][0],
                "source_picture_count": index["count"],
                "proxy_video_start": proxy_video.get("start_time") or 0.0,
                "copied": copy,
                "preview_width": width,
                "created": time.time(),
            }
            (self.dir / f"{key}.json").write_text(json.dumps(meta))
            temporary.replace(self.path_for(key))
            job.update({"status": "complete", "progress": 1.0, **meta})
        except Exception as exc:
            job.update({"status": "failed", "error": str(exc)})
