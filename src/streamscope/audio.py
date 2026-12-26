"""Audio level analysis: per-channel peak and RMS, EBU R128 loudness, silence and clipping, for every audio stream."""
from __future__ import annotations

import json
import math
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any, Callable

FRAME_S = 0.1
FLOOR_DB = -120.0
SILENCE_DB = -60.0
CLIP_DB = -0.1
MAX_POINTS = 1500

CHANNEL_NAMES = {
    "mono": ["C"], "stereo": ["L", "R"], "2.1": ["L", "R", "LFE"], "3.0": ["L", "R", "C"],
    "quad": ["L", "R", "Ls", "Rs"], "4.0": ["L", "R", "C", "Cs"], "5.0": ["L", "R", "C", "Ls", "Rs"],
    "5.0(side)": ["L", "R", "C", "Ls", "Rs"], "5.1": ["L", "R", "C", "LFE", "Ls", "Rs"],
    "5.1(side)": ["L", "R", "C", "LFE", "Ls", "Rs"], "6.1": ["L", "R", "C", "LFE", "Cs", "Ls", "Rs"],
    "7.1": ["L", "R", "C", "LFE", "Lb", "Rb", "Ls", "Rs"],
}


def _tool(name: str) -> str:
    path = shutil.which(name)
    if not path:
        raise ValueError(f"{name} is not installed")
    return path


def _db(value: str | None) -> float:
    try:
        return max(float(value), FLOOR_DB)  # "-inf" for digital silence
    except (TypeError, ValueError):
        return FLOOR_DB


def _peak_db(value: str | None) -> float:
    """A linear peak as printed by ebur128 ("0.000" for silence) in dB, never below the floor."""
    try:
        peak = float(value)
    except (TypeError, ValueError):
        return FLOOR_DB
    return max(round(20 * math.log10(peak), 2), FLOOR_DB) if peak > 0 else FLOOR_DB


def _mean_db(values: list[float]) -> float:
    power = sum(10 ** (v / 10) for v in values) / len(values)
    return round(max(10 * math.log10(power), FLOOR_DB) if power > 0 else FLOOR_DB, 2)


def probe_audio(path: Path) -> list[dict[str, Any]]:
    process = subprocess.run(
        [_tool("ffprobe"), "-v", "error", "-select_streams", "a", "-show_entries",
         "stream=index,id,codec_name,channels,channel_layout,sample_rate:format=duration", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120, check=False)
    if process.returncode:
        raise ValueError(process.stderr.strip() or "ffprobe failed")
    data = json.loads(process.stdout)
    duration = float(data.get("format", {}).get("duration") or 0)
    return [{"index": s["index"], "pid": int(s["id"], 16) if str(s.get("id", "")).startswith("0x") else None,
             "codec": s.get("codec_name"), "channels": int(s.get("channels") or 0), "layout": s.get("channel_layout"),
             "sample_rate": int(s.get("sample_rate") or 0), "duration_s": duration} for s in data.get("streams", [])]


def analyze_audio(path: Path, progress: Callable[[float], None] | None = None) -> dict[str, Any]:
    streams = probe_audio(path)
    result = []
    for number, stream in enumerate(streams):
        base = number / max(len(streams), 1)
        share = 1 / max(len(streams), 1)
        try:
            result.append(_analyze_stream(path, stream, (lambda f: progress(base + f * share)) if progress else None))
        except ValueError as exc:
            result.append({**stream, "error": str(exc)})
    if progress:
        progress(1.0)
    return {"path": str(path), "generated": time.time(), "streams": result,
            "thresholds": {"silence_dbfs": SILENCE_DB, "clip_dbfs": CLIP_DB}}


def _analyze_stream(path: Path, stream: dict[str, Any], progress: Callable[[float], None] | None) -> dict[str, Any]:
    # 100 ms frames: astats resets per frame, so each frame carries that window's peak and RMS per channel.
    graph = ("aresample=48000,asetnsamples=n=4800:p=0,ebur128=metadata=1:peak=true:framelog=quiet,"
             "astats=metadata=1:reset=1:measure_perchannel=Peak_level+RMS_level:measure_overall=none,"
             "ametadata=mode=print:file=-")
    command = [_tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(path),
               "-map", f"0:{stream['index']}", "-vn", "-sn", "-dn", "-af", graph, "-f", "null", "-"]
    process = subprocess.Popen(command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)
    assert process.stdout is not None and process.stderr is not None
    frames: list[dict[str, Any]] = []
    current: dict[str, Any] | None = None
    last_report = 0.0
    for line in process.stdout:
        if line.startswith("frame:"):
            current = {"t": float(line.split("pts_time:")[1]), "peak": {}, "rms": {}}
            frames.append(current)
            if progress and stream["duration_s"] and current["t"] - last_report > 5:
                last_report = current["t"]
                progress(min(current["t"] / stream["duration_s"], 0.99))
        elif current is not None and line.startswith("lavfi."):
            key, _, value = line.strip().partition("=")
            parts = key.split(".")
            if parts[1] == "astats" and parts[-1] in ("Peak_level", "RMS_level"):
                current["peak" if parts[-1] == "Peak_level" else "rms"][int(parts[2])] = _db(value)
            elif parts[1] == "r128":
                current[".".join(parts[2:])] = value
    errors = process.stderr.read()
    if process.wait() and not frames:
        raise ValueError(errors.strip().splitlines()[-1] if errors.strip() else "audio decode failed")
    return _summarize(stream, frames)


def _summarize(stream: dict[str, Any], all_frames: list[dict[str, Any]]) -> dict[str, Any]:
    frames = [f for f in all_frames if f["peak"]]  # the final partial frame can arrive without channel data
    if not frames:
        raise ValueError("no decodable audio")
    count = max(max(f["peak"]) for f in frames) or stream["channels"]
    names = CHANNEL_NAMES.get(stream.get("layout") or "", [])
    names = (names + [f"Ch{i}" for i in range(len(names) + 1, count + 1)])[:count]
    duration = frames[-1]["t"] + FRAME_S
    per = max(1, math.ceil(len(frames) / MAX_POINTS))
    last = next((f for f in reversed(all_frames) if "I" in f), all_frames[-1])  # R128 values settle at the end
    true_peaks = [float(last.get(f"true_peaks_ch{i}", 0) or 0) for i in range(count)]
    channels = []
    for ch in range(1, count + 1):
        peaks = [f["peak"].get(ch, FLOOR_DB) for f in frames]
        rms = [f["rms"].get(ch, FLOOR_DB) for f in frames]
        peak = max(peaks)
        silent = sum(1 for v in rms if v < SILENCE_DB) * FRAME_S
        channels.append({
            "channel": ch, "name": names[ch - 1], "peak_dbfs": round(peak, 2), "rms_dbfs": _mean_db(rms),
            "true_peak_dbtp": round(20 * math.log10(true_peaks[ch - 1]), 2) if true_peaks[ch - 1] > 0 else FLOOR_DB,
            "silent_s": round(silent, 1), "silent_percent": round(silent * 100 / duration, 1),
            "clipped_frames": sum(1 for v in peaks if v >= CLIP_DB), "dead": peak < SILENCE_DB,
        })
    series: dict[str, Any] = {"x": [], "peak": {n: [] for n in names}, "rms": {n: [] for n in names},
                              "momentary": [], "short_term": []}
    for start in range(0, len(frames), per):
        chunk = frames[start:start + per]
        series["x"].append(round(chunk[0]["t"], 2))
        for ch in range(1, count + 1):
            series["peak"][names[ch - 1]].append(round(max(f["peak"].get(ch, FLOOR_DB) for f in chunk), 1))
            series["rms"][names[ch - 1]].append(_mean_db([f["rms"].get(ch, FLOOR_DB) for f in chunk]))
        series["momentary"].append(round(max(_db(f.get("M")) for f in chunk), 1))
        series["short_term"].append(round(max(_db(f.get("S")) for f in chunk), 1))
    settled = [f for f in frames if f["t"] >= 3.0]  # momentary/short-term need 0.4 s / 3 s to fill
    return {
        **stream, "channel_names": names, "duration_s": round(duration, 2), "resolution_s": round(per * FRAME_S, 2),
        "loudness": {
            "integrated_lufs": round(_db(last.get("I")), 1) if last.get("I") else None,
            "range_lu": round(float(last.get("LRA", 0) or 0), 1),
            "true_peak_dbtp": _peak_db(last.get("true_peak")),
            "momentary_max_lufs": round(max((_db(f.get("M")) for f in settled), default=FLOOR_DB), 1),
            "short_term_max_lufs": round(max((_db(f.get("S")) for f in settled), default=FLOOR_DB), 1),
        },
        "channel_levels": channels, "series": series,
    }
