"""Multi-program transport stream (MPTS) helpers for the picture-quality tool (cycle 26).

The programs of a file come from ffprobe (`-show_programs`), the same view FFmpeg decodes with. A side of a
comparison is chosen by service_id (`program`) or by video PID; both resolve to the ffprobe stream index, which
stays the identity and cache key of the pipeline. Decoders map MPEG-TS streams by PID (`0:i:<pid>`) because the
stream index of a byte slice or of a probe with another window can differ from the one of the whole file.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

import numpy as np

DEEP_PROBE_ARGS = ["-probesize", "50M", "-analyzeduration", "30000000"]
MAX_LISTED = 12
CHUNK_BYTES = 8 << 20


def is_ts(format_name: Any) -> bool:
    return "mpegts" in str(format_name or "").split(",")


def ffprobe_programs(path: Path, deep: bool = False) -> dict[str, Any]:
    """Raw ffprobe JSON (format, streams, programs). Raises ValueError with ffprobe's message."""
    from . import media
    command = [media._tool("ffprobe"), "-v", "error", *(DEEP_PROBE_ARGS if deep else []),
               "-show_programs", "-show_streams", "-show_format", "-of", "json", str(path)]
    result = subprocess.run(command, capture_output=True, text=True, timeout=300 if deep else 120)
    if result.returncode:
        raise ValueError(result.stderr.strip() or "ffprobe failed")
    return json.loads(result.stdout or "{}")


def needs_deep(raw: dict[str, Any]) -> bool:
    """An MPEG-TS whose video streams are not yet fully described (probe window ended before a picture)."""
    if not is_ts((raw.get("format") or {}).get("format_name")):
        return False
    return any(s.get("codec_type") == "video" and not (s.get("disposition") or {}).get("attached_pic")
               and not (s.get("width") and s.get("height")) for s in raw.get("streams", []))


def probe_raw(path: Path) -> tuple[dict[str, Any], bool]:
    """(raw ffprobe JSON, deep): the default window first, the large one only when a TS video has no size."""
    raw = ffprobe_programs(path, deep=False)
    if needs_deep(raw):
        return ffprobe_programs(path, deep=True), True
    return raw, False


def parse_pid(value: Any) -> int | None:
    if type(value) is int:
        return value
    if isinstance(value, str):
        try:
            return int(value, 16) if value.lower().startswith("0x") else int(value)
        except ValueError:
            return None
    return None


def _plain(value: Any, limit: int = 120) -> str | None:
    text = "".join(c for c in str(value or "") if c.isprintable()).strip()[:limit]
    return text or None


def _rate(value: Any) -> float | None:
    from . import media
    return media._rate(value)


def programs(raw: dict[str, Any], dimensioned: set[int] | None = None) -> list[dict[str, Any]]:
    """Programs in PAT order. `video` lists the video streams that have a picture size (section 3.1 of the design)."""
    from . import pq_jobs
    streams = {s["index"]: s for s in raw.get("streams", [])}
    result = []
    for program in raw.get("programs", []):
        video, audio, pids = [], [], []
        for item in program.get("streams", []):
            s = streams.get(item.get("index"), item)
            pid = parse_pid(s.get("id"))
            kind = s.get("codec_type")
            if pid is not None:
                pids.append(pid)
            if kind == "video" and not (s.get("disposition") or {}).get("attached_pic") \
                    and s.get("width") and s.get("height"):
                video.append({"index": s["index"], "pid": pid, "codec": s.get("codec_name"),
                              "width": int(s["width"]), "height": int(s["height"]),
                              "fps": _rate(s.get("avg_frame_rate")) or _rate(s.get("r_frame_rate")),
                              "field_order": s.get("field_order") or "unknown", "bit_depth": pq_jobs._depth(s)})
            elif kind == "audio":
                audio.append(audio_entry(s))
        if not pids:
            continue
        tags = program.get("tags") or {}
        result.append({"service_id": program.get("program_id"), "name": _plain(tags.get("service_name")),
                       "provider": _plain(tags.get("service_provider")), "pmt_pid": program.get("pmt_pid"),
                       "pcr_pid": program.get("pcr_pid"), "video": video, "audio": audio, "pids": pids})
    return result


def audio_entry(s: dict[str, Any]) -> dict[str, Any]:
    return {"index": s["index"], "pid": parse_pid(s.get("id")), "codec": s.get("codec_name"),
            "language": (s.get("tags") or {}).get("language"), "channels": s.get("channels")}


def audio_streams(raw: dict[str, Any], program_of: dict[int, Any]) -> list[dict[str, Any]]:
    return [{**audio_entry(s), "program": program_of.get(s["index"])} for s in raw.get("streams", [])
            if s.get("codec_type") == "audio"]


# ------------------------------------------------------------------ resolution

def _whole(value: Any, lo: int, hi: int, name: str) -> int | None:
    if value is None:
        return None
    if type(value) is not int or not lo <= value <= hi:
        raise ValueError(f"{name} must be a whole number from {lo} to {hi}")
    return value


def _hex(pid: int) -> str:
    return f"0x{pid:04X}"


def _service_text(program: dict[str, Any]) -> str:
    text = str(program["service_id"])
    return f'{text} "{program["name"]}"' if program.get("name") else text


def _services_with_video(info: dict[str, Any]) -> list[dict[str, Any]]:
    return [p for p in info.get("programs", []) if p["video"]]


def _file_name(info: dict[str, Any]) -> str:
    return info.get("name") or Path(info.get("path") or "the file").name


def _refusal(info: dict[str, Any], label: str) -> ValueError:
    services = _services_with_video(info)
    parts = []
    for program in services[:MAX_LISTED]:
        video = program["video"][0]
        parts.append(f"{_service_text(program)} ({video['codec']} {video['width']}x{video['height']})")
    more = f", and {len(services) - MAX_LISTED} more" if len(services) > MAX_LISTED else ""
    return ValueError(f"{_file_name(info)} carries {len(services)} services with video: {', '.join(parts)}{more}; "
                      f"choose the {label} service or video PID")


def resolve(info: dict[str, Any], data: dict[str, Any], label: str) -> tuple[int, dict[str, Any] | None]:
    """(stream index, selection) of one side. `info` is `pq_jobs.probe`; precedence video_pid > program > stream."""
    name = _file_name(info)
    streams = info["streams"]
    ts = is_ts(info.get("format"))
    program_id = _whole(data.get("program"), 1, 65535, "program")
    video_pid = _whole(data.get("video_pid"), 16, 8190, "video_pid")
    audio_pid = _whole(data.get("audio_pid"), 16, 8190, "audio_pid")
    stream = data.get("stream")
    echoed = data.get("selection")
    if program_id is None and video_pid is None and stream is None and isinstance(echoed, dict):
        echoed_pid = echoed.get("video_pid")
        if type(echoed_pid) is int and 16 <= echoed_pid <= 8190:
            video_pid = echoed_pid
            if audio_pid is None and type(echoed.get("audio_pid")) is int and 16 <= echoed["audio_pid"] <= 8190:
                audio_pid = echoed["audio_pid"]
    if (program_id, video_pid, audio_pid) != (None, None, None) and not ts:
        raise ValueError(f"{name} is not an MPEG transport stream: choose a stream instead")
    if not streams:
        raise ValueError(f"{name} has no video stream")
    by_index = {s["index"]: s for s in streams}
    plist = info.get("programs", [])
    by_service = {p["service_id"]: p for p in plist}
    mpts = bool(info.get("mpts"))
    mode = None
    program: dict[str, Any] | None = None
    chosen: dict[str, Any] | None = None
    choice = None

    def check_stream(found: dict[str, Any]) -> None:
        if stream is not None and stream != found["index"]:
            raise ValueError(f"stream #{stream} is not video PID {found['pid']} ({_hex(found['pid'])}) of {name}")

    if video_pid is not None:
        chosen = next((s for s in streams if s.get("pid") == video_pid), None)
        if chosen is None:
            if any(a["pid"] == video_pid for a in info.get("audio", [])):
                raise ValueError(f"PID {video_pid} ({_hex(video_pid)}) in {name} is not a video stream")
            raise ValueError(f"{name} has no PID {video_pid} ({_hex(video_pid)})")
        if program_id is not None:
            program = by_service.get(program_id)
            if program is None:
                raise ValueError(f"{name} has no service {program_id}")
            if video_pid not in program["pids"]:
                raise ValueError(f"PID {video_pid} ({_hex(video_pid)}) is not in service {program_id} of {name}")
        check_stream(chosen)
        mode = "pid"
    elif program_id is not None:
        program = by_service.get(program_id)
        if program is None:
            raise ValueError(f"{name} has no service {program_id}")
        if not program["video"]:
            shown = f' "{program["name"]}"' if program.get("name") else ""
            raise ValueError(f"service {program_id}{shown} in {name} has no video stream")
        chosen = by_index[program["video"][0]["index"]]
        if len(program["video"]) > 1:
            choice = f"first of {len(program['video'])}"
        if stream is not None:
            if type(stream) is not int or stream not in {v["index"] for v in program["video"]}:
                raise ValueError(f"stream #{stream} is not a video stream of service {program_id} of {name}")
            chosen = by_index[stream]
            choice = None
        mode = "program"
    elif stream is not None:
        if type(stream) is not int or stream not in by_index:
            raise ValueError(f"{name} has no video stream #{stream}")
        chosen = by_index[stream]
        mode = "stream"
    else:
        if mpts:
            services = _services_with_video(info)
            if len(services) > 1:
                raise _refusal(info, label)
            if services:
                chosen = by_index[services[0]["video"][0]["index"]]
                mode = "auto"
        if chosen is None:
            chosen = streams[0]
    if program is None and chosen is not None and plist:
        program = next((p for p in plist if chosen.get("pid") in p["pids"]), None)
    if audio_pid is not None:
        audio = next((a for a in info.get("audio", []) if a["pid"] == audio_pid), None)
        if audio is None:
            raise ValueError(f"audio PID {audio_pid} ({_hex(audio_pid)}) in {name} is not an audio stream")
        if program is not None and audio_pid not in program["pids"]:
            raise ValueError(f"audio PID {audio_pid} ({_hex(audio_pid)}) is not in service "
                             f"{program['service_id']} of {name}")
    asked = (data.get("program"), data.get("video_pid"), data.get("audio_pid")) != (None, None, None) or \
        mode == "pid" or mode == "program"
    if not (mpts or asked):
        return chosen["index"], None
    if mode is None:
        mode = "stream"
    selection = {
        "mode": mode, "service_id": program["service_id"] if program else None,
        "service_name": program.get("name") if program else None,
        "provider": program.get("provider") if program else None,
        "pmt_pid": program.get("pmt_pid") if program else None,
        "pcr_pid": program.get("pcr_pid") if program else None,
        "video_pid": chosen.get("pid"), "audio_pid": audio_pid, "programs": len(plist),
        "video_choice": choice}
    return chosen["index"], selection


# ------------------------------------------------------------------ decoder arguments

def map_spec(side: dict[str, Any], ts: bool, always: bool = False) -> str:
    """-map argument: 0:i:<pid> for an MPEG-TS stream with a selection (or always), else 0:<index>."""
    pid = side.get("pid")
    if side.get("selection") and isinstance(side["selection"], dict) and side["selection"].get("video_pid") is not None:
        pid = side["selection"]["video_pid"]
    if ts and type(pid) is int and (always or side.get("selection")):
        return f"0:i:{pid}"
    return f"0:{side.get('index')}"


def select_spec(stream: dict[str, Any], ts: bool) -> str:
    """-select_streams argument for ffprobe: i:<pid> for MPEG-TS, else the index."""
    pid = stream.get("pid")
    return f"i:{pid}" if ts and type(pid) is int else str(stream["index"])


def filter_pad(index: int, stream: dict[str, Any], ts: bool) -> str:
    """Input pad of a filtergraph: [0:i:<pid>] or [0:<index>]."""
    pid = stream.get("pid")
    return f"{index}:i:{pid}" if ts and type(pid) is int else f"{index}:{stream['index']}"


# ------------------------------------------------------------------ bitrate

def packet_size(head: bytes) -> int | None:
    for size in (188, 192, 204):
        offset = 4 if size == 192 else 0
        count = min(5, (len(head) - offset) // size)
        if count >= 2 and all(head[offset + k * size] == 0x47 for k in range(count)):
            return size
    return None


def pid_bytes(path: Path, pids: set[int]) -> dict[int, int]:
    """Bytes of the transport packets of each PID (packet size times packet count), one numpy pass."""
    totals = {pid: 0 for pid in pids}
    with open(path, "rb") as handle:
        head = handle.read(64 * 1024)
        size = packet_size(head)
        if size is None:
            return totals
        offset = 4 if size == 192 else 0
        handle.seek(0)
        chunk = (CHUNK_BYTES // size) * size
        while data := handle.read(chunk):
            rows = len(data) // size
            if not rows:
                break
            packets = np.frombuffer(data, dtype=np.uint8, count=rows * size).reshape(rows, size)
            ids = ((packets[:, offset + 1].astype(np.uint16) & 0x1F) << 8) | packets[:, offset + 2]
            counts = np.bincount(ids, minlength=8192)
            for pid in pids:
                totals[pid] += int(counts[pid]) * size
            if len(data) % size:  # a short tail: the next read would be misaligned
                break
    return totals


def label(selection: dict[str, Any] | None) -> str:
    if not isinstance(selection, dict):
        return ""
    if selection.get("service_id") is not None:
        name = selection.get("service_name")
        return f'service {selection["service_id"]} "{name}"' if name else f'service {selection["service_id"]}'
    if selection.get("video_pid") is not None:
        return f"video PID {_hex(selection['video_pid'])}"
    return ""
