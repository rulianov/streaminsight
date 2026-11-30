from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
from collections import deque
import time
from pathlib import Path
from typing import Any

from . import cachectl, mpts
from .worker import run_job

FRAME_EPSILON_S = 0.002
INDEX_VERSION = 7
# TS indexes of v7 equal v6 ones, so proxy keys and TS frame-cache keys keep using 6 (compatible with 1.0.x caches).
KEY_INDEX_VERSION = 6
NICE = shutil.which("nice")
IONICE = shutil.which("ionice")
CPUS = os.cpu_count() or 2
# Per-job decoder threads and concurrent jobs scale with the host but leave most cores to the receivers.
DECODE_THREADS = max(2, min(8, CPUS // 4))
PROXY_STALL_S = 600.0  # a proxy encode that prints nothing for this long is stopped (it would otherwise hold the job forever)
DECODE_CONCURRENCY = max(2, min(6, CPUS // 5))
# Frames decoded per request; neighbours are cached so stepping does not decode again.
FRAME_WINDOW = {"jpg": 24, "png": 12}
FRAME_CACHE_BYTES = 2 << 30  # cycle 24: the frames budget of the cache cleaner (cachectl); no inline pruning any more
# Cycle 24 (Q5): the thread count in cache keys is fixed (config cache_key_threads, default 4) instead of the CPU-derived
# DECODE_THREADS, so hosts and pods with different CPU counts share indexes, frames and proxies. Decoding still uses
# DECODE_THREADS; FFmpeg output does not depend on the thread count.
KEY_THREADS = int(os.environ.get("STREAMSCOPE_CACHE_KEY_THREADS") or 4)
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
    return KEY_THREADS, tuple(tools)


def cache_revision() -> str:
    """Decoder revision as stored in the cache catalog (entries built with another one are orphans)."""
    return repr(_decoder_revision())


cachectl.set_revision(cache_revision)


def _rel(cache_dir: Path, path: Path) -> str:
    return path.relative_to(cache_dir).as_posix()


def _index_key(path: Path, stream: int, version: int = INDEX_VERSION) -> str:
    return _file_key(path, stream, f"v{version}-decoded", _decoder_revision())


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


def _hdr_frames(path: Path, stream: int, cache_dir: Path | None, select: str | None = None) -> dict[str, Any]:
    """Sample decoded key frames for SEI/OBU-derived HDR side data."""
    cached = None
    if cache_dir is not None:
        key = _file_key(path, stream, "hdr-v1", HDR_SAMPLE_SECONDS, _decoder_revision())
        cached = cache_dir / "hdr" / f"{key}.json"
        try:
            hit = json.loads(cached.read_text())
            cachectl.touch(cache_dir, f"hdr/{key}.json")
            return hit
        except (OSError, ValueError):  # missing, removed by the cleaner meanwhile (ESTALE on NFS) or damaged: rebuild
            cachectl.miss(cache_dir, f"hdr/{key}.json")
    try:
        process = subprocess.run(
            _low(
                [
                    _tool("ffprobe"),
                    "-v",
                    "error",
                    "-select_streams",
                    select or str(stream),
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
    if cached is not None and "error" not in result and cachectl.writes_allowed(cache_dir, "probe")[0]:
        try:
            cached.parent.mkdir(parents=True, exist_ok=True)
            tmp = cached.with_suffix(f".{os.getpid()}.tmp")
            tmp.write_text(json.dumps(result))
            tmp.replace(cached)
            cachectl.note(cache_dir, _rel(cache_dir, cached), path, cache_revision())
        except OSError:
            pass  # the cache only saves time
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
    # Default window first; a dense MPEG-TS whose pictures start mid-GOP needs the deep one (cycle 26).
    data, _deep = mpts.probe_raw(path)
    ts = mpts.is_ts(data.get("format", {}).get("format_name"))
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
                s, _hdr_frames(path, s["index"], cache_dir, mpts.select_spec(item, ts) if ts else None),
                item["bit_depth"]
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
            try:
                item["gop"] = json.loads(cached.read_text()).get("stream", {}).get("gop")
            except (OSError, ValueError):
                pass  # no index yet (or removed meanwhile): GOP is shown once the index exists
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


TS_FORMATS = ("mpegts",)


def _container(path: Path) -> str:
    """"ts" for MPEG-TS (byte slices, 90 kHz PTS), otherwise the demuxer name (MP4/MOV/MXF/MKV/Y4M...)."""
    result = subprocess.run([_tool("ffprobe"), "-v", "error", "-show_entries", "format=format_name", "-of",
                             "default=nw=1:nk=1", str(path)], capture_output=True, text=True, timeout=60, check=False)
    name = (result.stdout.strip().splitlines() or [""])[0]
    return "ts" if name in TS_FORMATS else (name or "unknown")


def _time_base(path: Path, stream: int) -> tuple[int, int]:
    result = subprocess.run([_tool("ffprobe"), "-v", "error", "-select_streams", str(stream), "-show_entries",
                             "stream=time_base", "-of", "default=nw=1:nk=1", str(path)],
                            capture_output=True, text=True, timeout=60, check=False)
    num, _, den = (result.stdout.strip().splitlines() or ["1/90000"])[0].partition("/")
    try:
        return int(num), int(den or 1)
    except ValueError:
        return 1, 90000


def _to_90k(value: int, time_base: tuple[int, int]) -> int:
    """av_rescale_q(value, time_base, 1/90000) with round-half-away-from-zero, as FFmpeg's settb does."""
    if time_base == (1, 90000):
        return value
    num = value * time_base[0] * 90000
    den = time_base[1]
    sign = -1 if num < 0 else 1
    return sign * ((abs(num) + den // 2) // den)


def frame_at_time(index: dict[str, Any], t: float, near: float | None = None) -> int:
    """Picture whose pts_time (90 kHz PTS / 90000) is nearest t, within half a picture; `near` (index timeline
    seconds) disambiguates repeated timestamps after a PTS reset."""
    pts = index["pts"]
    target = t * 90000
    steps = [b - a for a, b in zip(pts, pts[1:]) if b > a]
    half = (sorted(steps)[len(steps) // 2] if steps else 3003) / 2
    candidates = [i for i, value in enumerate(pts) if abs(value % PTS_WRAP - target % PTS_WRAP) <= half + 1]
    if not candidates:
        raise ValueError("no picture at t")
    if near is not None:
        return min(candidates, key=lambda i: (abs(index["t"][i] - near), abs(pts[i] - target)))
    return min(candidates, key=lambda i: abs(pts[i] % PTS_WRAP - target % PTS_WRAP))


def frame_index(path: Path, stream: int, cache_dir: Path) -> dict[str, Any]:
    rel = f"index/{_index_key(path, stream)}.json"
    # Read, do not check-then-read (cycle 24 W0): the cleaner may remove the file between the two; any failure is a
    # miss and the index is rebuilt.
    try:
        index = json.loads((cache_dir / rel).read_text())
        cachectl.touch(cache_dir, rel)
        return index
    except (OSError, ValueError):
        cachectl.miss(cache_dir, rel)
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
    container = _container(path)
    time_base = _time_base(path, stream) if container != "ts" else (1, 90000)
    process = subprocess.run(
        _low(
            [
                _tool("ffprobe"),
                "-threads",
                str(DECODE_THREADS),
                "-v",
                "error",
                "-select_streams",
                mpts.select_spec(video, container == "ts"),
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
        pts = _to_90k(int(pts_value), time_base)  # every container on the 90 kHz clock of TS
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
    traits = (
        _picture_types(path, video["pid"], video["codec"], [f["pos"] for f in decode], metadata=True)
        if container == "ts" and isinstance(video.get("pid"), int)
        else [None] * len(decode)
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
    keys: list[dict[str, Any]] = []
    previous = None
    for frame in decode:
        if previous is None or not 0 < frame["dts"] - previous <= 2 * 90000:
            segments.append([])
        previous = frame["dts"]
        if frame["key"]:
            keys.append(frame)
        frame["seek"] = keys[-2]["pos"] if len(keys) >= 2 else (keys[-1]["pos"] if keys else 0)
        frame["seek_pts"] = keys[-2]["pts"] if len(keys) >= 2 else (keys[-1]["pts"] if keys else frame["pts"])
        # A closed entry (IDR, BLA, closed MPEG-2 GOP) needs nothing before it: decode from one keyframe back.
        closed = bool(keys) and keys[-1].get("access") in ("IDR", "BLA", "I(closed)")
        frame["seek1"] = keys[-1]["pos"] if closed else None
        frame["seek1_pts"] = keys[-1]["pts"] if closed else None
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
        "seek1": [f["seek1"] for f in frames],
        "seek_t": [round(f["seek_pts"] / 90000, 6) for f in frames],
        "seek1_t": [round(f["seek1_pts"] / 90000, 6) if f["seek1_pts"] is not None else None for f in frames],
        "container": container,
        "time_base": f"{time_base[0]}/{time_base[1]}",
        "container_start": info.get("start_time") or 0.0,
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
    ok, _ = cachectl.writes_allowed(cache_dir, "index")
    if ok:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache.with_name(f".{cache.name}.{os.getpid()}.tmp")  # atomic: readers never see half a file
            temporary.write_text(json.dumps(result))
            temporary.replace(cache)
            cachectl.note(cache_dir, _rel(cache_dir, cache), path, cache_revision())
        except OSError:
            pass  # the index is still returned; it is rebuilt next time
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


def _decode_start(index: dict[str, Any], k: int, deint: str) -> int:
    """Byte position where decoding of picture k starts: its closed entry (IDR, BLA, closed GOP) when there is
    one, else two keyframes back (open GOPs need the previous GOP for leading pictures). A deinterlacer needs
    the picture before the keyframe itself, so that one keeps two keyframes back."""
    closed = (index.get("seek1") or [None] * index["count"])[k]
    if closed is not None and (deint == "off" or index["pos"][k] != closed):
        return closed
    return index["seek"][k]


def _decode_start_t(index: dict[str, Any], k: int, deint: str) -> float | None:
    closed = (index.get("seek1_t") or [None] * index["count"])[k]
    if closed is not None and (deint == "off" or (index.get("seek1") or [None] * index["count"])[k] != index["pos"][k]):
        return closed
    return (index.get("seek_t") or [None] * index["count"])[k]


def _slice_bounds(
    index: dict[str, Any], numbers: list[int], backoff_s: float, deint: str
) -> tuple[int, int]:
    """Byte range from the decode start of the window to just past its last frame."""
    seek = min(_decode_start(index, k, deint) for k in numbers)
    rate = index["bytes_per_second"]
    # The backoff picks up PAT/PMT and parameter sets sent ahead of the keyframe.
    start = max(seek - (int(rate * backoff_s) // 188) * 188, seek % 188)
    positions = [index["pos"][k] for k in numbers]
    end = max(p + index["size"][k] for p, k in zip(positions, numbers))
    # Margin covers reordering delay, the second field and packets interleaved after the frame.
    end += max(int(rate), 2 << 20)
    return start, end


def _decoded_slice(
    path: Path,
    index: dict[str, Any],
    numbers: list[int],
    backoff_s: float,
    workdir: Path,
    deint: str = "auto",
) -> Path | None:
    """Copy the bytes from the decode start to just past the window's last frame (TS only)."""
    if index.get("container", "ts") != "ts":
        return None
    positions = [index["pos"][k] for k in numbers]
    if not any(positions) and min(numbers) > 0:
        return None  # the index has no byte positions
    start, end = _slice_bounds(index, numbers, backoff_s, deint)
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
    pts = index["pts"]
    lo = n
    while lo > max(seg_lo, n - before) and pts[lo - 1] % PTS_WRAP < pts[lo] % PTS_WRAP:
        lo -= 1
    hi = n
    while hi + 1 < min(seg_hi, n + after + 1) and pts[hi + 1] % PTS_WRAP > pts[hi] % PTS_WRAP:
        hi += 1
    return list(range(lo, hi + 1))


def _field_filter(parity: str) -> str:
    """The picture-quality comparison's deinterlacer: both fields of every frame as pictures (field rate)."""
    return f"bwdif=mode=send_field:parity={parity}:deint=all"


def _select(
    index: dict[str, Any],
    n: int,
    deint: str = "off",
    parity: str = "auto",
    by_pts: bool = False,
    last: int | None = None,
    field_mode: bool = False,
) -> str:
    # Deinterlace first: the filter needs the neighbouring fields/frames that select would discard.
    if index.get("decoded_index") and not by_pts:
        chain = f"select='eq(n,{n})'"  # decoding from the file start: count frames
    else:
        lo = index["pts"][n] % PTS_WRAP
        end = last if last is not None else n
        hi = index["pts"][end] % PTS_WRAP
        if field_mode:  # the second field of the last frame lies half a picture later
            step = (index["pts"][end + 1] - index["pts"][end]) if end + 1 < index["count"] else 0
            hi += (step if 0 < step <= 9000 else 3003) - 1
        chain = (
            f"select='between(mod(pts,{PTS_WRAP}),{lo},{hi})'"
            if hi != lo
            else f"select='eq(mod(pts,{PTS_WRAP}),{lo})'"
        )
    prefix = _field_filter(parity) if field_mode else _deint_filter(deint, parity)
    # Deinterlacers halve the timebase (output PTS doubles), so restore 1/90000 before matching the raw PTS;
    # other containers than TS run on their own time base and are put on the same 90 kHz clock.
    if index.get("container", "ts") != "ts":
        return f"settb=1/90000,{prefix + ',' if prefix else ''}settb=1/90000,{chain}"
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
    # TS indexes v7 equal v6: keep the 1.0.x folder names, so caches survive the upgrade.
    version = KEY_INDEX_VERSION if index.get("container", "ts") == "ts" and index.get("version") == INDEX_VERSION \
        else index.get("version")
    # TS frames are decoded by PID since cycle 26 (slices of an MPTS were mapped by a number that could differ).
    extra = ("map-pid",) if index.get("container", "ts") == "ts" else ()
    return (
        cache_dir
        / "frames"
        / _file_key(
            path, index["stream"]["index"], version, _decoder_revision(), fmt, deint, parity, *extra
        )
    )


def _map(index: dict[str, Any]) -> str:
    """-map argument for the stream of a frame index: by PID for MPEG-TS (a slice numbers streams by its own PMT
    order), by index otherwise."""
    return mpts.map_spec(index["stream"], index.get("container", "ts") == "ts", always=True)


def _pad(position: int, index: dict[str, Any]) -> str:
    return mpts.filter_pad(position, index["stream"], index.get("container", "ts") == "ts")


def _frames_root(folder: Path) -> tuple[Path, str]:
    """(cache dir, catalog key) of a frame folder <cache>/frames/<name>."""
    return folder.parent.parent, f"frames/{folder.name}"


def _cache_get(folder: Path, n: int, fmt: str) -> tuple[bytes, dict[str, Any]] | None:
    root, key = _frames_root(folder)
    # A session lease (renewed by every request, cycle 24) keeps the cleaner away from the folder of an open viewer;
    # a refused lease (folder gone or being removed) is a miss and the picture is decoded again.
    if not os.path.isdir(folder) or not cachectl.use(root, key, "session", "viewer"):
        return None
    try:
        data = (folder / f"{n}.{fmt}").read_bytes()
        info = json.loads((folder / f"{n}.json").read_text())
    except (OSError, ValueError):
        return None
    return data, {**info, "cached": True}


def _cache_put(
    folder: Path, frames: dict[int, tuple[bytes, dict[str, Any]]], fmt: str, prune: bool = True,
    source: Path | None = None,
) -> None:
    root, key = _frames_root(folder)
    if not cachectl.writes_allowed(root, "frames")[0]:
        return  # emergency: the disk is kept for captures and the database
    try:
        new = not folder.is_dir()
        # The writer holds a session lease while it fills the folder (cycle 24).
        cachectl.use(root, key, "session", "decoder", must_exist=False)
        folder.mkdir(parents=True, exist_ok=True)
        if new:
            cachectl.note(root, key, source, cache_revision())
        for n, (data, info) in frames.items():
            # Image first, info last: _cache_get only trusts a frame once its info exists.
            for name, payload in (
                (f"{n}.{fmt}", data),
                (f"{n}.json", json.dumps(info).encode()),
            ):
                temp = folder / f".{name}.{os.getpid()}.{threading.get_ident()}"
                temp.write_bytes(payload)
                temp.replace(folder / name)
        if prune:
            cachectl.catalog_for(root).signal(key)  # the cleaner enforces the frames budget (debounced)
    except OSError:
        pass  # the cache only saves time; a full disk must not fail the request


def _cache_prune(root: Path, limit: int = FRAME_CACHE_BYTES) -> None:
    """Pre-cycle 24 LRU by folder mtime (kept for tools and tests; the service uses the cache cleaner)."""
    with _CACHE_LOCK:
        folders = []
        total = 0
        for entry in os.scandir(root):
            if not entry.is_dir():
                continue
            try:
                size = sum(f.stat().st_size for f in os.scandir(entry.path) if f.is_file())
                folders.append((entry.stat().st_mtime, size, entry.path))
            except FileNotFoundError:  # a background writer renamed or removed a temp file while we looked
                continue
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


def _images(stream: Any, fmt: str):
    """Split an image2pipe stream into JPEG (SOI..EOI) or PNG (signature..IEND) pictures."""
    buffer = bytearray()
    eof = False
    while True:
        if fmt == "jpg":
            end = buffer.find(b"\xff\xd9", 2)
            if buffer[:2] == b"\xff\xd8" and end >= 0:
                yield bytes(buffer[: end + 2])
                del buffer[: end + 2]
                continue
        else:
            position = 8
            complete = None
            while len(buffer) >= position + 12:
                length = int.from_bytes(buffer[position:position + 4], "big")
                kind = bytes(buffer[position + 4:position + 8])
                position += 12 + length
                if kind == b"IEND" and len(buffer) >= position:
                    complete = position
                    break
            if complete:
                yield bytes(buffer[:complete])
                del buffer[:complete]
                continue
        if eof:
            return
        chunk = stream.read1(1 << 20) if hasattr(stream, "read1") else stream.read(1 << 16)
        if not chunk:
            eof = True
            if not buffer:
                return
            continue
        buffer += chunk


SESSION_AHEAD = 48  # a session decodes at most this many pictures ahead of the last request
SESSION_SPAN = 1800  # pictures planned per session (it stops earlier at a PTS segment end)
SESSION_IDLE_S = 20.0
SESSION_RING = 64


class _Decoder:
    """One FFmpeg decode of display-order frames `numbers` (or both fields of each, field_mode) streamed as images.

    Returns each picture as soon as it is encoded (first frame first) and fills the frame cache. A session
    (open=True) keeps decoding forward with backpressure SESSION_AHEAD pictures ahead of the last request and ends
    after SESSION_IDLE_S without requests; a window (open=False) decodes its pictures and exits.
    """

    def __init__(self, key: tuple, path: Path, index: dict[str, Any], numbers: list[int], fmt: str, deint: str,
                 parity: str, folder: Path | None, backoff_s: float, open_session: bool,
                 field_mode: bool = False, cache_only: set[int] | None = None) -> None:
        self.key, self.path, self.index, self.numbers = key, path, index, numbers
        self.fmt, self.deint, self.parity, self.folder = fmt, deint, parity, folder
        self.open, self.field_mode, self.backoff_s = open_session, field_mode, backoff_s
        self.cache_only = cache_only
        # Waiting requests read the ring; without a cache it must hold the whole window.
        self.ring_size = len(numbers) * 2 if folder is None else (SESSION_RING if fmt == "jpg" else 16)
        self.wanted = {index["pts"][k] % PTS_WRAP: k for k in numbers}
        self.sorted_pts = sorted(self.wanted)
        self.cond = threading.Condition()
        self.ring: dict[tuple[int, int], tuple[bytes, dict[str, Any]]] = {}
        self.order: list[tuple[int, int]] = []
        self.next_n = numbers[0]
        self.last_request = numbers[0]
        self.last_used = time.monotonic()
        self.done = False
        self.failed = False
        self.produced = 0
        self.infos: list[dict[str, Any]] = []
        self.source_flags: dict[int, str] = {}
        self.stderr_tail: list[str] = []
        pixel, codec = _encode_args(fmt)
        filters = (["showinfo@src"] if (deint != "off" or field_mode) else []) + [
            _select(index, numbers[0], deint, parity, by_pts=True, last=numbers[-1], field_mode=field_mode),
            "showinfo@out",
            "scale=flags=accurate_rnd+full_chroma_int:in_color_matrix=auto:out_range=full",
            pixel,
        ]
        command = [_tool("ffmpeg"), "-hide_banner", "-nostdin", "-threads", str(DECODE_THREADS)]
        self.feed: tuple[int, int | None] | None = None
        if index.get("container", "ts") == "ts":
            start, end = _slice_bounds(index, numbers, backoff_s, deint if not field_mode else "field")
            self.feed = (start, None if open_session else end)
            command += ["-f", "mpegts", "-copyts", "-i", "pipe:0"]
        else:
            k = numbers[0]
            starts = [_decode_start_t(index, i, "field" if field_mode else deint) for i in numbers]
            seek_t = min((value for value in starts if value is not None), default=None)
            if seek_t is not None and k > 0:
                command += ["-noaccurate_seek", "-seek_timestamp", "1", "-ss", f"{seek_t + 0.0005:.6f}"]
            command += ["-copyts", "-i", str(path)]
        command += ["-map", _map(index), "-an", "-sn", "-dn"]
        if not open_session:
            command += ["-frames:v", str(len(numbers) * (2 if field_mode else 1))]
        command += ["-fps_mode", "passthrough", "-vf", ",".join(filters), *codec, "-f", "image2pipe", "pipe:1"]
        self.process = subprocess.Popen(_low(command), stdin=subprocess.PIPE if self.feed else subprocess.DEVNULL,
                                        stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        threads = [threading.Thread(target=self._stderr, daemon=True),
                   threading.Thread(target=self._stdout, daemon=True)]
        if self.feed:
            threads.append(threading.Thread(target=self._feeder, daemon=True))
        for thread in threads:
            thread.start()

    # ------------------------------------------------------------------ process I/O
    def _feeder(self) -> None:
        assert self.process.stdin is not None and self.feed is not None
        start, end = self.feed
        try:
            with self.path.open("rb") as source:
                source.seek(start)
                remaining = None if end is None else end - start
                while not self.done and (remaining is None or remaining > 0):
                    chunk = source.read(1 << 20 if remaining is None else min(remaining, 1 << 20))
                    if not chunk:
                        break
                    self.process.stdin.write(chunk)
                    if remaining is not None:
                        remaining -= len(chunk)
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                self.process.stdin.close()
            except OSError:
                pass

    def _stderr(self) -> None:
        names = {"P": "progressive", "T": "top field first", "B": "bottom field first"}
        assert self.process.stderr is not None
        for raw in self.process.stderr:
            line = raw.decode(errors="replace")
            if "showinfo@" in line and "checksum:" in line:
                match = SHOWINFO.search(line)
                if not match:
                    continue
                interlace = re.search(r" i:(\w)", line)
                flag = names.get(interlace.group(1) if interlace else "", "unknown")
                pts = int(match.group(1)) % PTS_WRAP
                if "showinfo@src" in line:
                    self.source_flags.setdefault(pts, flag)
                    continue
                with self.cond:
                    self.infos.append({"pts": pts, "key": match.group(2) == "1", "pict_type": match.group(3),
                                       "checksum": match.group(4), "interlace": flag})
                    self.cond.notify_all()
            elif line.strip() and "showinfo" not in line:
                self.stderr_tail = (self.stderr_tail + [line.strip()])[-5:]
        with self.cond:
            self.cond.notify_all()

    def _locate(self, pts: int) -> tuple[int, int] | None:
        if pts in self.wanted:
            return self.wanted[pts], 0
        if not self.field_mode:
            return None
        import bisect
        position = bisect.bisect_left(self.sorted_pts, pts) - 1
        if position < 0:
            return None
        return self.wanted[self.sorted_pts[position]], 1

    def _stdout(self) -> None:
        assert self.process.stdout is not None
        count = 0
        last_prune = 0
        try:
            for image in _images(self.process.stdout, self.fmt):
                with self.cond:
                    while len(self.infos) <= count and self.process.poll() is None:
                        self.cond.wait(0.5)
                    if len(self.infos) <= count:
                        self.cond.wait(1)
                    if len(self.infos) <= count:
                        break
                    item = self.infos[count]
                count += 1
                found = self._locate(item["pts"])
                if found is None:
                    continue
                k, field = found
                info = {
                    "n": k,
                    "t": self.index["t"][k],
                    "pts": self.index["pts"][k],
                    "pts_time": round((self.index["pts"][k] % PTS_WRAP) / 90000, 6),
                    "size": self.index["size"][k],
                    "decoded_pts": item["pts"],
                    "key": item["key"],
                    "pict_type": item["pict_type"],
                    "checksum": item["checksum"],
                    "exact": True,
                    "interlace": self.source_flags.get(self.index["pts"][k] % PTS_WRAP, item["interlace"]),
                    # Decoding starts at a closed entry or two keyframes back, so every reference is present;
                    # errors from the first GOP's leading pictures are expected and not reported.
                    "reference_warning": False,
                    "preview_bit_depth": 8,
                    "decode_from_start": False,
                    "decode_window": "session" if self.open else len(self.numbers),
                    "deinterlacer": (
                        f"bwdif send_field ({self.parity} field order), field {field}" if self.field_mode
                        else self.deint if self.deint == "off" else f"{self.deint} ({self.parity} field order)"
                    ),
                }
                if self.field_mode:
                    info["field"] = field
                if self.folder is not None and (self.cache_only is None or k in self.cache_only):
                    target = self.folder if not self.field_mode else self.folder.with_name(
                        self.folder.name + f"-f{field}")
                    _cache_put(target, {k: (image, info)}, self.fmt, prune=count - last_prune >= 32, source=self.path)
                    if count - last_prune >= 32:
                        last_prune = count
                with self.cond:
                    self.ring[(k, field)] = (image, info)
                    self.order.append((k, field))
                    while len(self.order) > self.ring_size:
                        self.ring.pop(self.order.pop(0), None)
                    self.produced += 1
                    if not self.field_mode or field == 1:
                        self.next_n = k + 1
                    self.cond.notify_all()
                    if k >= self.numbers[-1] and (not self.field_mode or field == 1):
                        break
                    # Backpressure: stop reading (FFmpeg blocks) far enough ahead of the last request.
                    while self.open and self.next_n > self.last_request + SESSION_AHEAD and not self.done:
                        self.cond.wait(1)
                        if time.monotonic() - self.last_used > SESSION_IDLE_S:
                            self.done = True
                    if self.done:
                        break
        except (OSError, ValueError):
            self.failed = True
        finally:
            self.close()

    # ------------------------------------------------------------------ requests
    def close(self) -> None:
        with self.cond:
            self.done = True
            self.cond.notify_all()
        if self.process.poll() is None:
            try:
                self.process.kill()
            except OSError:
                pass
        try:
            self.process.wait(5)
        except subprocess.TimeoutExpired:
            pass

    def covers(self, n: int) -> bool:
        return (not self.done and self.numbers[0] <= n <= self.numbers[-1] and n >= self.next_n
                and (not self.open or n - self.next_n <= SESSION_AHEAD))

    def get(self, n: int, field: int, timeout: float = 120.0) -> tuple[bytes, dict[str, Any]] | None:
        deadline = time.monotonic() + timeout
        with self.cond:
            self.last_request = max(self.last_request, n)
            self.last_used = time.monotonic()
            self.cond.notify_all()
            while (n, field) not in self.ring and not self.done and time.monotonic() < deadline:
                if self.next_n > n and (n, field) not in self.ring:
                    break  # passed without producing it
                self.cond.wait(0.5)
            return self.ring.get((n, field))


_DECODERS: dict[tuple, list[_Decoder]] = {}
_DECODERS_LOCK = threading.Lock()


def _sessions() -> list[_Decoder]:
    return [d for items in _DECODERS.values() for d in items if d.open and not d.done]


def _register(decoder: _Decoder) -> None:
    with _DECODERS_LOCK:
        for key in list(_DECODERS):
            _DECODERS[key] = [d for d in _DECODERS[key] if not d.done]
            if not _DECODERS[key]:
                del _DECODERS[key]
        _DECODERS.setdefault(decoder.key, []).append(decoder)
        sessions = sorted(_sessions(), key=lambda d: d.last_used)
        while len(sessions) > DECODE_CONCURRENCY:
            sessions.pop(0).close()


def reset_sessions() -> None:
    """Stop every running decoder (tests, benchmarks, shutdown)."""
    with _DECODERS_LOCK:
        decoders = [d for items in _DECODERS.values() for d in items]
        _DECODERS.clear()
    for decoder in decoders:
        decoder.close()


def session_status() -> dict[str, Any]:
    with _DECODERS_LOCK:
        live = [d for items in _DECODERS.values() for d in items if not d.done]
    return {"sessions": sum(d.open for d in live), "windows": sum(not d.open for d in live),
            "pictures": sum(d.produced for d in live)}


def cached_frame(
    path: Path,
    index: dict[str, Any],
    n: int,
    fmt: str = "png",
    deint: str = "off",
    parity: str = "auto",
    cache_dir: Path | None = None,
    field: int | None = None,
) -> tuple[bytes, dict[str, Any]] | None:
    """A cached picture without decoding (and without taking a decode slot)."""
    if cache_dir is None or not index.get("decoded_index") or not 0 <= n < index["count"]:
        return None
    deint, parity = deint_settings(deint, parity)
    fmt = "jpg" if fmt == "jpg" else "png"
    folder = _frame_cache_dir(cache_dir, path, index, fmt, "field" if field is not None else deint, parity)
    if field is not None:
        folder = folder.with_name(folder.name + f"-f{field}")
    return _cache_get(folder, n, fmt)


def extract_frame(
    path: Path,
    index: dict[str, Any],
    n: int,
    fmt: str = "png",
    deint: str = "off",
    parity: str = "auto",
    cache_dir: Path | None = None,
    field: int | None = None,
    window: int | None = None,
    slots: Any = None,
) -> tuple[bytes, dict[str, Any]]:
    """Decode picture n (display order) as JPEG/PNG; `field` 0/1 returns that bwdif send_field picture (as the
    PQ comparison scores it); `window=1` decodes only n. `slots` (a semaphore) is taken only for new decodes,
    inside the per-file lock, so waiting requests and cache hits never hold one."""
    if not 0 <= n < index["count"]:
        raise ValueError("frame number out of range")
    deint, parity = deint_settings(deint, parity)
    fmt = "jpg" if fmt == "jpg" else "png"
    if field not in (None, 0, 1):
        raise ValueError("field must be 0 or 1")
    hit = cached_frame(path, index, n, fmt, deint, parity, cache_dir, field)
    if hit:
        return hit
    if cache_dir is not None and index.get("decoded_index") and not cachectl.writes_allowed(cache_dir, "frames")[0]:
        # Emergency (cycle 24): no cache writes; decode this picture alone from a nearby keyframe.
        return _with_slot(slots, lambda: _locked_legacy(path, index, n, fmt, deint, parity, None, field))
    if not index.get("decoded_index") or cache_dir is None:
        return _with_slot(slots, lambda: _locked_legacy(path, index, n, fmt, deint, parity, cache_dir, field))
    lock_key = (str(path), index["stream"]["index"], fmt, deint if field is None else "field", parity)
    lock = _FRAME_LOCKS[hash(lock_key) % len(_FRAME_LOCKS)]
    folder = _frame_cache_dir(cache_dir, path, index, fmt, "field" if field is not None else deint, parity)
    target = folder if field is None else folder.with_name(folder.name + f"-f{field}")
    for backoff in (0.5, 3.0):
        decoder = None
        with lock:
            hit = _cache_get(target, n, fmt)
            if hit:
                return hit
            with _DECODERS_LOCK:
                running = [d for d in _DECODERS.get(lock_key, []) if d.covers(n)]
            if running:
                decoder = running[0]
            else:
                if field is not None:
                    size = FRAME_WINDOW[fmt] // 2 if window != 1 else 1
                    numbers = _window(index, n, 0, size - 1)
                    session = False
                elif window == 1:
                    numbers, session = [n], False
                elif (folder / f"{n + 1}.json").is_file():
                    # Stepping backwards: decode the frames before n (n comes last anyway).
                    numbers, session = _window(index, n, FRAME_WINDOW[fmt] - 1, 0), False
                else:
                    numbers, session = _window(index, n, 0, SESSION_SPAN - 1), True
                    with _DECODERS_LOCK:
                        ahead = [d for d in _DECODERS.get(lock_key, []) if d.open and not d.done
                                 and n < d.next_n <= n + SESSION_AHEAD]
                    if ahead:  # a session is just ahead (parallel prefetch arrived out of order): fill the gap
                        numbers = [k for k in numbers if k < ahead[0].next_n]
                        session = False

                def start() -> _Decoder:
                    if session:  # the user moved elsewhere: the previous session of this view is not needed
                        with _DECODERS_LOCK:
                            stale = [d for d in _DECODERS.get(lock_key, []) if d.open]
                        for old in stale:
                            old.close()
                    created = _Decoder(lock_key, path, index, numbers, fmt, deint, parity, folder, backoff,
                                       session, field_mode=field is not None)
                    _register(created)
                    return created

                if slots is not None:
                    slots.acquire()
                    try:
                        decoder = start()
                        result = decoder.get(n, field or 0)
                    finally:
                        slots.release()
                    if result:
                        return result[0], {**result[1], "cached": False}
                    continue
                decoder = start()
        result = decoder.get(n, field or 0)
        if result:
            return result[0], {**result[1], "cached": False}
        hit = _cache_get(target, n, fmt)
        if hit:
            return hit
    # Fall back to decoding from the start of the file (slow but always exact).
    return _with_slot(slots, lambda: _locked_legacy(path, index, n, fmt, deint, parity, None, field))


def _with_slot(slots: Any, work):
    if slots is None:
        return work()
    with slots:
        return work()


def _locked_legacy(path, index, n, fmt, deint, parity, cache_dir, field):
    lock = _FRAME_LOCKS[hash((str(path), index["stream"]["index"], fmt, deint, parity)) % len(_FRAME_LOCKS)]
    with lock:
        return _extract_frame(path, index, n, fmt, deint, parity, cache_dir, field)


def _decode_window(
    path: Path,
    index: dict[str, Any],
    numbers: list[int],
    fmt: str,
    deint: str,
    parity: str,
    backoff_s: float,
    field_mode: bool = False,
) -> dict[Any, tuple[bytes, dict[str, Any]]]:
    """Decode a window completely (no cache): {n: picture} or {(n, field): picture} in field mode."""
    decoder = _Decoder(("window",), path, index, numbers, fmt, deint, parity, None, backoff_s, False,
                       field_mode=field_mode)
    decoder.process.wait(120)
    deadline = time.monotonic() + 10
    while not decoder.done and time.monotonic() < deadline:
        time.sleep(0.01)
    with decoder.cond:
        ring = dict(decoder.ring)
    return ring if field_mode else {k: v for (k, _), v in ring.items()}


def _extract_frame(
    path: Path,
    index: dict[str, Any],
    n: int,
    fmt: str = "png",
    deint: str = "off",
    parity: str = "auto",
    cache_dir: Path | None = None,
    field: int | None = None,
) -> tuple[bytes, dict[str, Any]]:
    if not 0 <= n < index["count"]:
        raise ValueError("frame number out of range")
    if not index.get("decoded_index") and n in index.get("leading", []):
        raise ValueError(
            f"frame {n} precedes the first keyframe of the capture and cannot be decoded"
        )
    deint, parity = deint_settings(deint, parity)
    fmt = "jpg" if fmt == "jpg" else "png"
    if index.get("decoded_index") and cache_dir is None:
        # Single picture without a cache: decode a window of one from a nearby keyframe.
        for backoff in (0.5, 3.0):
            frames = _decode_window(path, index, [n], fmt, deint, parity, backoff, field_mode=field is not None)
            key = (n, field) if field is not None else n
            if key in frames:
                return frames[key][0], {**frames[key][1], "cached": False}
    if field is not None:
        raise ValueError(f"field {field} of frame {n} could not be decoded")
    stream = _map(index)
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
                    stream,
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


def thumbnail(image: bytes, width: int) -> bytes:
    """JPEG of `image` (JPEG or PNG) scaled to `width` (aspect kept), for reports and lists."""
    process = subprocess.run(
        _low([_tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "image2pipe", "-i", "pipe:0",
              "-vf", f"scale={int(width)}:-2:flags=area,format=yuvj420p", "-c:v", "mjpeg", "-q:v", "3",
              "-frames:v", "1", "-f", "image2pipe", "pipe:1"]),
        input=image, capture_output=True, timeout=30, check=False)
    if process.returncode or not process.stdout:
        raise ValueError("thumbnail failed: " + process.stderr.decode(errors="replace").strip()[-200:])
    return process.stdout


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
        return _decoded_slice(path, index, [n], 0.5, workdir, "auto") or path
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
        f"[{_pad(0, a_index)}]{_select(a_index, a_n, deint, parity, by_pts=True)},setpts=PTS-STARTPTS,format=yuv420p,split[a1][a2];"
        f"[{_pad(1, b_index)}]{_select(b_index, b_n, deint, parity, by_pts=True)},setpts=PTS-STARTPTS,"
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


class NoSpace(ValueError):
    """A cache write refused because the disk is almost full (cycle 24 emergency floor): HTTP 503."""


def _proxy_map(item: dict[str, Any], by_pid: bool) -> str:
    """Whole-file map of a proxy: by PID when the file has several programs, else by index (unchanged)."""
    return f"0:i:{item['pid']}" if by_pid and type(item.get("pid")) is int else f"0:{item['index']}"



def run_progress(command: list[str], on_progress: Any, every: Any, stall_s: float | None = None) -> tuple[int | None, str, bool]:
    """Run ffmpeg with `-progress pipe:1`; (exit code, last stderr line, stalled).

    stderr is drained on its own thread: a full 64 KB stderr pipe (decoder warnings on a damaged capture) used to block
    ffmpeg for good while the half-written temp file aged past the cache cleaner's 1 h limit and was trashed under the
    running job. A process that prints nothing for `stall_s` is killed. `every()` runs about every 5 s and returns
    (ok, why); not ok kills the process and returns exit code None with `why` in place of the stderr line."""
    stall_s = PROXY_STALL_S if stall_s is None else stall_s
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert process.stdout is not None and process.stderr is not None
    err_tail: deque[str] = deque(maxlen=20)
    last_output = [time.monotonic()]
    stalled = [False]
    done = threading.Event()

    def drain_stderr() -> None:
        for raw in process.stderr:  # type: ignore[union-attr]
            if raw.strip():
                err_tail.append(raw.strip())

    def watchdog() -> None:
        while not done.wait(min(15.0, max(0.05, stall_s / 4))) and process.poll() is None:
            if time.monotonic() - last_output[0] > stall_s:
                stalled[0] = True
                process.kill()
                return

    threading.Thread(target=drain_stderr, daemon=True).start()
    threading.Thread(target=watchdog, daemon=True).start()
    stopped = ""
    checked = time.monotonic()
    for line in process.stdout:
        last_output[0] = time.monotonic()
        if line.startswith("out_time_us="):
            try:
                on_progress(int(line.split("=")[1]) / 1e6)
            except ValueError:
                pass
        if time.monotonic() - checked > 5:
            checked = time.monotonic()
            ok, why = every()
            if not ok:
                stopped = why
                process.kill()
    code = process.wait()
    done.set()
    process.stdout.close()
    if stopped:
        return None, stopped, False
    return code, (err_tail[-1] if err_tail else ""), stalled[0]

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
            try:
                meta = json.loads((self.dir / f"{key}.json").read_text())
            except (OSError, ValueError):
                meta = {}
            return {"key": key, "status": "complete", "progress": 1.0, **meta}
        job = self.jobs.get(key)
        if job and job.get("status") == "complete":
            # Published earlier, removed by the cache cleaner since: a new request rebuilds it (cycle 24).
            return {"key": key, "status": "missing"}
        return job or {"key": key, "status": "missing"}

    def open(self, key: str) -> Any:
        """The proxy file opened for playback, or None (not built, or removed by the cache cleaner: the player asks
        for it again). The playback session lease is renewed by every range request (cycle 24)."""
        path = self.path_for(key)
        if not cachectl.use(self.dir.parent, f"proxy/{key}.mp4", "session", "playback"):
            return None
        try:
            return path.open("rb")
        except OSError:  # removed meanwhile (or ESTALE): a miss, the player rebuilds
            return None

    def request(
        self, path: Path, stream: int, deint: str = "off", parity: str = "auto", width: int = 1280
    ) -> dict[str, Any]:
        if width not in (0, 960, 1280):
            raise ValueError("Playback width must be 960, 1280 or 0 (original)")
        deint, parity = deint_settings(deint, parity)
        key = _file_key(path, stream, deint, parity, width, _index_key(path, stream, KEY_INDEX_VERSION), "proxy-v5")
        with self.lock:
            current = self.status(key)
            if current["status"] in ("complete", "running"):
                return current
            ok, why = cachectl.writes_allowed(self.dir.parent, "proxy", path.stat().st_size)
            if not ok:
                raise NoSpace(why.replace("mp4 playback proxies cache", "playback proxy"))
            self.jobs[key] = {"key": key, "status": "running", "progress": 0.0}
        threading.Thread(
            target=self._build, args=(key, path, stream, deint, parity, width), daemon=True
        ).start()
        return self.jobs[key]

    def _build(
        self, key: str, path: Path, stream: int, deint: str, parity: str, width: int = 1280
    ) -> None:
        job = self.jobs[key]
        root, entry = self.dir.parent, f"proxy/{key}.mp4"
        holder = f"proxy:{key[:8]}"
        temporary = self.dir / f"{key}.tmp.mp4"
        # A build lease keeps the cleaner away from the target and its temporary file (cycle 24).
        cachectl.use(root, entry, "build", holder, must_exist=False)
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
            many = len({s["program"] for s in info["streams"] if s["program"] is not None}) > 1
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
                    _proxy_map(video, many),
                ]
            )
            if program_audio:
                command += [
                    "-map",
                    _proxy_map(program_audio, many),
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
            def progress(seconds: float) -> None:
                job["progress"] = min(seconds / duration, 0.99)

            duration = info["duration"] or 1
            stopped = ""
            code, err_last, stalled = run_progress(
                command, progress,
                lambda: (cachectl.use(root, entry, "build", holder, must_exist=False),  # renew the build lease
                         cachectl.writes_allowed(root, "proxy"))[1],
            )
            if code is None:
                stopped = err_last
            if stopped:
                raise NoSpace(f"proxy stopped: {stopped}")
            if stalled:
                raise ValueError(f"proxy encode made no progress for {int(PROXY_STALL_S)} s and was stopped")
            if code:
                raise ValueError(err_last or "proxy encode failed")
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
            cachectl.note(root, entry, path, cache_revision())
            job.update({"status": "complete", "progress": 1.0, **meta})
        except Exception as exc:
            job.update({"status": "failed", "error": str(exc)})
            try:
                temporary.unlink()  # no stray *.tmp.mp4 after a failed build (cycle 24)
            except OSError:
                pass
        finally:
            cachectl.release(root, entry, holder)
