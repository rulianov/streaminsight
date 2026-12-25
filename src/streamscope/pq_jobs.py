"""Picture-quality comparison jobs: queued, run one at a time in a low-priority worker process, kept on disk."""
from __future__ import annotations

import csv
import io
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid
from collections import deque
from pathlib import Path
from typing import Any, Callable

from . import media, mpts

VIDEO_EXTENSIONS = (".mov", ".mxf", ".mp4", ".m4v", ".mkv", ".avi", ".y4m", ".webm", ".ts", ".m2ts", ".mts",
                    ".mpg", ".mpeg", ".trp", ".264", ".h264", ".265", ".hevc", ".266", ".vvc", ".ivf", ".obu")
MODELS = {
    "hd": {"label": "HD TV: 1080p display at 3 picture heights (vmaf_v0.6.1)", "size": (1920, 1080),
           "version": "vmaf_v0.6.1", "neg": "vmaf_v0.6.1neg"},
    "4k": {"label": "4K TV: 2160p display at 1.5 picture heights (vmaf_4k_v0.6.1)", "size": (3840, 2160),
           "version": "vmaf_4k_v0.6.1", "neg": "vmaf_4k_v0.6.1neg"},
    "phone": {"label": "Phone (vmaf_v0.6.1 phone model)", "size": (1920, 1080),
              "version": "vmaf_v0.6.1", "neg": "vmaf_v0.6.1neg", "transform": True},
}
SCANS = ("auto", "progressive", "tff", "bff")
MAX_SECONDS = 3600
MAX_OUTPUTS = 12
MAX_QUEUED = 40
JOB_TIMEOUT_S = 12 * 3600
CSV_COLUMNS = {"t": "output_time_s", "ref_t": "reference_time_s", "output_frame": "output_picture",
               "reference_frame": "reference_picture", "vmaf": "vmaf", "vmaf_neg": "vmaf_neg", "psnr_y": "psnr_y_db",
               "psnr_cb": "psnr_cb_db", "psnr_cr": "psnr_cr_db", "ssim": "ssim", "ms_ssim": "ms_ssim",
               "similarity": "alignment_similarity"}
MAX_ANCHORS = 50


class FileInUse(ValueError):
    """The file cannot be moved now (a running comparison decodes it)."""


def _ratio(value: Any) -> float | None:
    match = re.fullmatch(r"(\d+)[:/](\d+)", str(value or ""))
    if not match or not int(match.group(1)) or not int(match.group(2)):
        return None
    return int(match.group(1)) / int(match.group(2))


def _depth(stream: dict[str, Any]) -> int:
    raw = str(stream.get("bits_per_raw_sample") or "")
    if raw.isdigit() and int(raw) >= 8:
        return int(raw)
    match = re.search(r"p(\d{2})", stream.get("pix_fmt") or "")
    return int(match.group(1)) if match else 8


def probe(path: Path) -> dict[str, Any]:
    try:
        data, deep = mpts.probe_raw(path)
    except ValueError as exc:
        raise ValueError(f"cannot read {path.name}: {str(exc)[-300:] or 'ffprobe failed'}") from None
    is_ts = mpts.is_ts((data.get("format") or {}).get("format_name"))
    first_program: dict[int, Any] = {}
    for program in data.get("programs", []):
        for item in program.get("streams", []):
            first_program.setdefault(item.get("index"), program.get("program_id"))
    streams = []
    for item in data.get("streams", []):
        if item.get("codec_type") != "video" or (item.get("disposition") or {}).get("attached_pic"):
            continue
        width, height = int(item.get("width") or 0), int(item.get("height") or 0)
        if not width or not height:
            continue
        sar = _ratio(item.get("sample_aspect_ratio")) or 1.0
        streams.append({
            "index": item["index"], "codec": item.get("codec_name"), "profile": item.get("profile"),
            "width": width, "height": height, "sar": sar, "dar": round(width * sar / height, 4),
            "pix_fmt": item.get("pix_fmt"), "bit_depth": _depth(item),
            "field_order": item.get("field_order") or "unknown",
            "fps": media._rate(item.get("avg_frame_rate")) or media._rate(item.get("r_frame_rate")),
            "color_range": item.get("color_range"), "color_space": item.get("color_space"),
            "color_transfer": item.get("color_transfer"), "color_primaries": item.get("color_primaries"),
            "pid": mpts.parse_pid(item.get("id")) if is_ts else None,
            "program": first_program.get(item["index"]) if is_ts else None,
        })
    duration = (data.get("format") or {}).get("duration")
    programs = mpts.programs(data) if is_ts else []
    return {"path": str(path), "name": path.name, "format": (data.get("format") or {}).get("format_name"),
            "duration": float(duration) if duration not in (None, "N/A") else None, "streams": streams,
            "mpts": is_ts and len(programs) > 1, "probe": "deep" if deep else "default", "programs": programs,
            "audio": mpts.audio_streams(data, first_program) if is_ts else []}


def _anchors(value: Any) -> list[dict[str, int]]:
    """Manual alignment anchors: [{output_frame, reference_frame}] in native (as scored) picture numbers."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_ANCHORS:
        raise ValueError(f"anchors must be a list of up to {MAX_ANCHORS} picture pairs")
    result = []
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each anchor needs output_frame and reference_frame")
        pair = {key: item.get(key) for key in ("output_frame", "reference_frame")}
        if any(type(v) is not int or v < 0 for v in pair.values()):
            raise ValueError("anchor picture numbers must be whole numbers >= 0")
        result.append(pair)
    return sorted(result, key=lambda a: a["output_frame"])


MAX_EXCLUDE_REGIONS = 4
MAX_EXCLUDE_AREA = 0.25   # of the reference picture, all rectangles together
MAX_PIXELS = 16384        # sanity bound when the frame size is not known


def exclude_regions(value: Any, width: int | None = None, height: int | None = None) -> list[dict[str, int]]:
    """Areas of the reference picture left out of scoring (cycle 35): [{x, y, w, h}] in reference pixels, whole numbers.

    With the reference frame size known, each rectangle must lie inside it and together they may cover at most 25 %."""
    if value is None:
        return []
    if not isinstance(value, list) or len(value) > MAX_EXCLUDE_REGIONS:
        raise ValueError(f"exclude_regions must be a list of up to {MAX_EXCLUDE_REGIONS} rectangles {{x, y, w, h}}")
    known = type(width) is int and type(height) is int and width > 0 and height > 0
    result, area = [], 0
    for item in value:
        if not isinstance(item, dict):
            raise ValueError("each excluded region needs x, y, w and h")
        rect = {key: item.get(key) for key in ("x", "y", "w", "h")}
        if any(type(v) is not int for v in rect.values()):
            raise ValueError("excluded region x, y, w and h must be whole numbers of reference pixels")
        if rect["x"] < 0 or rect["y"] < 0 or rect["w"] < 2 or rect["h"] < 2:
            raise ValueError("an excluded region needs x and y >= 0 and a width and height of at least 2 pixels")
        if rect["x"] + rect["w"] > (width if known else MAX_PIXELS) or rect["y"] + rect["h"] > (height if known else MAX_PIXELS):
            raise ValueError("an excluded region lies outside the reference picture" +
                             (f" ({width}x{height})" if known else ""))
        area += rect["w"] * rect["h"]
        result.append(rect)
    if known and area > MAX_EXCLUDE_AREA * width * height:
        raise ValueError(f"the excluded regions cover more than {int(MAX_EXCLUDE_AREA * 100)} % of the picture")
    return sorted(result, key=lambda r: (r["y"], r["x"]))


def _frame_size(manager: Any, side: dict[str, Any]) -> tuple[int | None, int | None]:
    """Picture size of the chosen video stream (None, None when the probe has none: only basic checks then)."""
    try:
        stream = next(s for s in manager.probe(side["path"])["streams"] if s["index"] == side["stream"])
        return int(stream["width"]), int(stream["height"])
    except Exception:
        return None, None


# Comparison sets (cycle 20 D8). Per-side metadata snapshots (D9) are cleaned in _side (clean_meta_snapshot).
JOB_ID_RE = re.compile(r"[0-9]{10}-[0-9a-f]{8}")
MAX_BATCH_NAME = 120
IN_USE_REASON = "wait for the picture-quality comparison that uses this file"


def _plain(value: Any, limit: int, label: str) -> str:
    """One line of text: control characters dropped, trimmed, at most `limit` characters."""
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    value = "".join(c for c in value if c.isprintable()).strip()
    if len(value) > limit:
        raise ValueError(f"{label} is longer than {limit} characters")
    return value


def clean_batch_name(value: Any) -> str:
    return _plain(value, MAX_BATCH_NAME, "comparison set name")


def _slug(text: str) -> str:
    return re.sub(r"-{2,}", "-", re.sub(r"[^A-Za-z0-9._+-]", "-", text)).strip("-.")[:80]


def csv_name(job: dict[str, Any]) -> str:
    """vmaf-<output>-vs-<reference>.csv: snapshot title (slugified) when present, else the file stem as before."""
    def label(side: dict[str, Any]) -> str:
        title = _slug((side.get("meta") or {}).get("title") or "")
        text = title or Path(side["name"]).stem
        selection = side.get("selection") or {}
        if selection.get("service_id") is not None:
            return f"{text}-s{selection['service_id']}"
        if selection.get("video_pid") is not None:
            return f"{text}-pid{selection['video_pid']}"
        return text
    return f"vmaf-{label(job['output'])}-vs-{label(job['reference'])}.csv"


def _summary_line(result: dict[str, Any]) -> dict[str, Any]:
    summary, alignment = result["summary"], result["alignment"]
    output = result["output"]
    line = {
        "vmaf": summary["vmaf"].get("mean"), "vmaf_harmonic": summary["vmaf"].get("harmonic_mean"),
        "vmaf_min": summary["vmaf"].get("min"), "vmaf_p5": summary["vmaf"].get("p5"),
        "vmaf_neg": summary.get("vmaf_neg", {}).get("mean"), "psnr_y": summary["psnr_y"].get("mean"),
        "ssim": summary["ssim"].get("mean"), "ms_ssim": summary.get("ms_ssim", {}).get("mean"),
        "frames": result["compare"]["frames"], "offset_s": alignment.get("offset_s"),
        "events": len(alignment.get("events", [])), "warnings": len(result.get("warnings", [])),
        "output_format": f"{output['width']}x{output['height']}{'i' if output['interlaced'] else 'p'} "
                         f"{output['rate'] / (2 if output['interlaced'] else 1):.3f} fps {output['codec']}",
    }
    if result.get("overlay_regions"):
        line["overlay_regions"] = len(result["overlay_regions"])
    if result.get("excluded_regions"):
        line["excluded_regions"] = len(result["excluded_regions"])
    if output.get("selection"):
        line["service"] = mpts.label(output["selection"])
    return line


MAX_SNAPSHOT_BYTES = 4096


def clean_meta_snapshot(meta: Any) -> dict[str, Any]:
    """Names of a file at submit time (cycle 20 D9): job history stays readable after a rename or delete."""
    from .monitor import clean_media_meta

    if not isinstance(meta, dict):
        raise ValueError("metadata snapshot must be an object")
    keep = {key: meta[key] for key in ("title", "role", "tags", "settings") if key in meta}
    clean = clean_media_meta(keep)
    if len(json.dumps(clean)) > MAX_SNAPSHOT_BYTES:
        raise ValueError("metadata snapshot too large")
    return clean


# Cycle 28 B/C: stages published by the worker ("PROGRESS p stage done total"), timings kept on finished jobs.
STAGES = ("signatures_reference", "signatures_output", "align", "score", "finalize")
STAGE_KEYS = ("stage", "stage_started", "frames_done", "frames_total")   # cleared when a run ends
LIVE_KEYS = STAGE_KEYS + ("attempt", "eta_hint")                          # also cleared by the monolith loop
HISTORY_JOBS = 20
HISTORY_MIN = 2


def parse_progress(line: str) -> dict[str, Any] | None:
    """`PROGRESS 0.5315` or `PROGRESS 0.5315 score 3412 6190` -> {"progress", ["stage", "done", "total"]}.

    The 2-token form (old workers) parses to the progress alone; a malformed extension is ignored, not an error.
    """
    parts = line.split()
    if len(parts) < 2 or parts[0] != "PROGRESS":
        return None
    try:
        parsed: dict[str, Any] = {"progress": float(parts[1])}
    except ValueError:
        return None
    if len(parts) >= 5 and parts[2] in STAGES:
        try:
            done, total = int(parts[3]), int(parts[4])
        except ValueError:
            return parsed
        if done >= 0 and total >= 0:
            parsed.update(stage=parts[2], done=done, total=total)
    return parsed


def _median(values: list[float]) -> float:
    ordered = sorted(values)
    middle = len(ordered) // 2
    return ordered[middle] if len(ordered) % 2 else (ordered[middle - 1] + ordered[middle]) / 2


def eta_hint(jobs: Any, model: str, extended: bool, threads: int | None, frames: int | None = None,
             width: int | None = None, height: int | None = None) -> dict[str, Any] | None:
    """History estimate from the last 20 finished jobs with the same key (model, extended, threads and, when
    given, scoring size); None when fewer than 2 match. `jobs` are job dicts (any order); only those carrying
    `timings` count. Result: {"samples", "s_per_frame" (median scoring s/picture), "pre_s" (median seconds before
    scoring), "tail_s" (median finalize), and "seconds" (total, when `frames` is given)}."""
    matching = []
    for job in jobs:
        t = job.get("timings") if isinstance(job, dict) else None
        if not isinstance(t, dict) or job.get("status") != "complete":
            continue
        if t.get("model") != model or bool(t.get("extended")) != bool(extended):
            continue
        if threads is not None and t.get("threads") != threads:
            continue
        if (width and t.get("width") != width) or (height and t.get("height") != height):
            continue
        if not (isinstance(t.get("score_fps"), (int, float)) and t["score_fps"] > 0):
            continue
        matching.append((job.get("finished") or job.get("created") or 0, t))
    matching = [t for _, t in sorted(matching, key=lambda item: item[0], reverse=True)[:HISTORY_JOBS]]
    if len(matching) < HISTORY_MIN:
        return None
    pre = [sum(t.get(stage) or 0 for stage in STAGES[:3]) for t in matching]
    tail = [t.get("finalize") or 0 for t in matching]
    hint = {"samples": len(matching), "s_per_frame": round(_median([1 / t["score_fps"] for t in matching]), 6),
            "pre_s": round(_median(pre), 1), "tail_s": round(_median(tail), 1)}
    if frames:
        hint["seconds"] = round(hint["pre_s"] + hint["s_per_frame"] * frames + hint["tail_s"], 1)
    return hint


def stage_timings(starts: dict[str, float], ended: float) -> dict[str, float]:
    """Seconds per stage from the time each stage was first seen; a stage ends where the next one starts."""
    order = sorted(starts.items(), key=lambda item: item[1])
    seconds = {}
    for index, (stage, began) in enumerate(order):
        end = order[index + 1][1] if index + 1 < len(order) else ended
        seconds[stage] = round(max(end - began, 0.0), 2)
    return seconds


def _note_stage(job: dict[str, Any], starts: dict[str, float], stage: str, done: int, total: int) -> None:
    if job.get("stage") != stage:
        now = time.time()
        starts.setdefault(stage, now)
        job["stage_started"] = now
        if stage == "score" and total and isinstance(job.get("eta_hint"), dict):
            hint = job["eta_hint"]
            hint["seconds"] = round(hint["pre_s"] + hint["s_per_frame"] * total + hint["tail_s"], 1)
    job["stage"] = stage
    if total > 0:
        job["frames_done"], job["frames_total"] = min(done, total), total
    else:
        job.pop("frames_done", None)
        job.pop("frames_total", None)

def _job_timings(job: dict[str, Any], starts: dict[str, float], result: dict[str, Any]) -> dict[str, Any]:
    seconds = stage_timings(starts, job["finished"])
    compare = result.get("compare") or {}
    frames = int(compare.get("frames") or 0)
    timings: dict[str, Any] = dict(seconds)
    if frames and seconds.get("score", 0) > 0:
        timings["score_fps"] = round(frames / seconds["score"], 3)
    timings.update(frames=frames, model=job["model"], extended=bool(job.get("extended")),
                   width=compare.get("width"), height=compare.get("height"),
                   threads=compare.get("threads"), cpus=os.cpu_count(),
                   # decode of a signature cache hit takes no time: both stages ended almost at once
                   cache_hit=all(seconds.get(stage, 0) < 1.0 for stage in STAGES[:2]))
    return timings


class PqJobs:
    def __init__(self, cache_dir: Path, roots: dict[str, Path], threads: int | None = None) -> None:
        self.root = cache_dir / "pq-jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.roots = {label: path.resolve() for label, path in roots.items()}
        self.cache_dir = cache_dir.resolve()
        self.threads = threads
        self.cache_pin_days: float = 14     # cycle 24: signatures of a finished comparison stay this long (settings)
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.process: subprocess.Popen | None = None
        self.current: str | None = None
        self.probes: dict[tuple[str, int, int], dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        # old path -> current path of files moved out of the PQ inbox (stale selections and links still resolve)
        self.moved: Callable[[str], Path | None] | None = None
        shutil.rmtree(self.root / "work", ignore_errors=True)  # FIFOs and logs of a run that was killed
        for path in self.root.glob("*.meta.json"):
            try:
                job = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if job.get("status") == "running":
                job.update(status="queued", progress=0.0)  # interrupted by a restart: run it again
                for key in LIVE_KEYS:
                    job.pop(key, None)
                self._save(job)
            self.jobs[job["id"]] = job
        threading.Thread(target=self._loop, name="pq-jobs", daemon=True).start()

    def _save(self, job: dict[str, Any]) -> None:
        temporary = self.root / f"{job['id']}.meta.tmp"
        temporary.write_text(json.dumps(job))
        temporary.replace(self.root / f"{job['id']}.meta.json")

    def _job(self, job_id: str) -> dict[str, Any]:
        if not re.fullmatch(r"[0-9]{10}-[0-9a-f]{8}", job_id) or job_id not in self.jobs:
            raise ValueError("comparison not found")
        return self.jobs[job_id]

    # ---------------------------------------------------------------- files
    def resolve(self, value: Any) -> Path:
        if not isinstance(value, str) or not value:
            raise ValueError("choose a file")
        path = Path(value).expanduser().resolve()
        if not path.is_file() and self.moved is not None:
            path = self.moved(str(path)) or path
        if not any(path.is_relative_to(root) for root in self.roots.values()) or path.is_relative_to(self.cache_dir):
            raise ValueError("the file is outside the picture-quality, capture and upload folders")
        if path.suffix.lower() not in VIDEO_EXTENSIONS or not path.is_file():
            raise ValueError(f"{path.name} is not a supported video file")
        return path

    def files(self, limit: int = 3000) -> dict[str, Any]:
        seen, result = set(), []
        for label, root in self.roots.items():
            if not root.is_dir():
                continue
            for path in root.rglob("*"):
                if path.suffix.lower() not in VIDEO_EXTENSIONS or path.is_relative_to(self.cache_dir):
                    continue
                try:
                    real, stat = path.resolve(), path.stat()
                except OSError:
                    continue
                if real in seen or not path.is_file():
                    continue
                seen.add(real)
                result.append({"path": str(path), "name": path.name, "size": stat.st_size, "mtime": stat.st_mtime,
                               "root": label, "relative": str(path.relative_to(root))})
                if len(result) >= limit:
                    break
        return {"roots": [{"label": label, "path": str(path)} for label, path in self.roots.items()],
                "files": sorted(result, key=lambda item: item["mtime"], reverse=True),
                "models": {key: model["label"] for key, model in MODELS.items()},
                "max_seconds": MAX_SECONDS, "max_outputs": MAX_OUTPUTS}

    def probe(self, value: Any) -> dict[str, Any]:
        path = self.resolve(value)
        stat = path.stat()
        key = (str(path), stat.st_size, stat.st_mtime_ns)
        if key not in self.probes:
            self.probes[key] = probe(path)
        return self.probes[key]

    # ---------------------------------------------------------------- jobs
    def _side(self, data: Any, label: str) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise ValueError(f"choose the {label}")
        path = self.resolve(data.get("path"))
        info = self.probe(str(path))
        if not info["streams"]:
            raise ValueError(f"{path.name} has no video stream")
        stream, selection = mpts.resolve(info, data, label)
        scan = data.get("scan", "auto")
        if scan not in SCANS:
            raise ValueError(f"scan type must be one of: {', '.join(SCANS)}")
        side = {"path": str(path), "name": path.name, "stream": stream, "scan": scan}
        if selection is not None:
            side["selection"] = selection
        if data.get("meta") is not None:
            side["meta"] = clean_meta_snapshot(data["meta"])
        return side

    def submit(self, data: dict[str, Any]) -> list[dict[str, Any]]:
        reference = self._side(data.get("reference"), "reference")
        outputs = data.get("outputs")
        if not isinstance(outputs, list) or not 1 <= len(outputs) <= MAX_OUTPUTS:
            raise ValueError(f"choose 1 to {MAX_OUTPUTS} outputs")
        outputs = [self._side(item, "output") for item in outputs]
        model = data.get("model", "hd")
        if model not in MODELS:
            raise ValueError("unknown VMAF model")
        duration = data.get("max_duration_s", MAX_SECONDS)
        if type(duration) not in (int, float) or not 5 <= duration <= MAX_SECONDS:
            raise ValueError(f"maximum duration must be 5 to {MAX_SECONDS} seconds")
        offset = data.get("manual_offset_s")
        if offset is not None and (type(offset) not in (int, float) or abs(offset) > 2 * MAX_SECONDS):
            raise ValueError("manual offset must be a number of seconds")
        extended = data.get("extended", False)
        if type(extended) is not bool:
            raise ValueError("extended must be true or false")
        convert = data.get("allow_rate_conversion", False)
        if type(convert) is not bool:
            raise ValueError("allow_rate_conversion must be true or false")
        anchors = _anchors(data.get("anchors"))
        excluded = exclude_regions(data.get("exclude_regions"), *_frame_size(self, reference))
        batch_name = clean_batch_name(data.get("batch_name"))
        batch = data.get("batch")
        if batch is not None and (not isinstance(batch, str) or not JOB_ID_RE.fullmatch(batch)):
            raise ValueError("comparison set not found")
        created = []
        with self.lock:
            if sum(job["status"] in ("queued", "running") for job in self.jobs.values()) + len(outputs) > MAX_QUEUED:
                raise ValueError("too many comparisons are waiting; wait for some to finish")
            if batch is not None:
                batch_name = self._batch_name(batch)  # appended jobs take the set's current name
                if batch_name is None:
                    raise ValueError("comparison set not found")
            for output in outputs:
                job = {"id": f"{int(time.time())}-{uuid.uuid4().hex[:8]}", "status": "queued", "progress": 0.0,
                       "created": time.time(), "reference": reference, "output": output, "model": model,
                       "max_duration_s": duration, "manual_offset_s": offset, "extended": extended,
                       "allow_rate_conversion": convert, "anchors": anchors}
                if excluded:
                    job["exclude_regions"] = excluded
                batch = batch or job["id"]
                job.update(batch=batch, batch_name=batch_name)
                self.jobs[job["id"]] = job
                self._save(job)
                created.append(job)
        self.wake.set()
        return created

    def list(self) -> list[dict[str, Any]]:
        with self.lock:
            return sorted((dict(job) for job in self.jobs.values()), key=lambda job: job["created"], reverse=True)

    def get(self, job_id: str) -> dict[str, Any]:
        job = dict(self._job(job_id))
        path = self.root / f"{job_id}.result.json"
        if job["status"] == "complete" and path.is_file():
            job["result"] = json.loads(path.read_text())
        return job

    def csv(self, job_id: str) -> tuple[str, bytes]:
        job = self.get(job_id)
        if "result" not in job:
            raise ValueError("the comparison has no results yet")
        frames = job["result"]["frames"]
        buffer = io.StringIO()
        writer = csv.writer(buffer)
        columns = [column for column in CSV_COLUMNS if column in frames]
        writer.writerow([CSV_COLUMNS[column] for column in columns])
        writer.writerows(zip(*(frames[column] for column in columns)))
        return csv_name(job), buffer.getvalue().encode()

    def delete(self, job_id: str) -> dict[str, Any]:
        with self.lock:
            job = self._job(job_id)
            if job["status"] == "running" and self.current == job_id:
                job["cancel"] = True
                self._kill()
            self.jobs.pop(job_id)
        for suffix in (".meta.json", ".result.json"):
            (self.root / f"{job_id}{suffix}").unlink(missing_ok=True)
        return {"deleted": job_id}

    # ---------------------------------------------------------------- comparison sets, in-use check
    def _batch_name(self, batch: str) -> str | None:
        """Name of an existing set, None when no job has this batch id (caller holds self.lock)."""
        for job in self.jobs.values():
            if job.get("batch") == batch:
                return job.get("batch_name") or ""
        return None

    def _batch_jobs(self, batch: Any) -> list[dict[str, Any]]:
        if not isinstance(batch, str) or not JOB_ID_RE.fullmatch(batch):
            raise ValueError("comparison set not found")
        found = [job for job in self.jobs.values() if job.get("batch") == batch]
        if not found:
            raise ValueError("comparison set not found")
        return found

    def rename_batch(self, batch: Any, data: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(data, dict) or "name" not in data:
            raise ValueError("name is required")
        name = clean_batch_name(data["name"])
        with self.lock:
            found = self._batch_jobs(batch)
            for job in found:  # the run loop holds the same dict, so a running job keeps the new name
                job["batch_name"] = name
                self._save(job)
        return {"batch": batch, "batch_name": name, "jobs": sorted(job["id"] for job in found)}

    def delete_batch(self, batch: Any) -> dict[str, Any]:
        with self.lock:
            ids = sorted(job["id"] for job in self._batch_jobs(batch))
        deleted = []
        for job_id in ids:
            try:
                deleted.append(self.delete(job_id)["deleted"])
            except ValueError:  # deleted meanwhile
                pass
        return {"batch": batch, "deleted": deleted}

    def in_use(self, value: Any) -> dict[str, Any]:
        """Contract of `GET /v1/in-use?path=` (media-catalog InUseChecker): queued or running jobs using the file."""
        if not isinstance(value, str) or not value:
            raise ValueError("path is required")
        paths = {value, str(Path(value).expanduser().resolve())}
        with self.lock:
            ids = sorted(job["id"] for job in self.jobs.values() if job["status"] in ("queued", "running")
                         and (job["reference"]["path"] in paths or job["output"]["path"] in paths))
        return {"in_use": bool(ids), "reason": IN_USE_REASON if ids else "", "jobs": ids}

    def relocate(self, old: Path, move: Callable[[], Path]) -> Path:
        """Move a file that comparisons may reference (inbox pick-up) and rewrite every job that uses it.

        Under the queue lock, so no job starts on the old path in between: refused (FileInUse) while a running job
        decodes the file; queued, finished and failed jobs (and their result files, which reports and the frame
        viewer read) get the new path, so existing results stay viewable after the move.
        """
        old_text = str(Path(old).resolve())
        with self.lock:
            running = sorted(job["id"] for job in self.jobs.values() if job["status"] == "running"
                             and old_text in (job["reference"]["path"], job["output"]["path"]))
            if running:
                raise FileInUse(f"used by the running picture-quality comparison {', '.join(running)}")
            new = Path(move()).resolve()
            for job in self.jobs.values():
                sides = [side for side in ("reference", "output") if job[side]["path"] == old_text]
                if not sides:
                    continue
                for side in sides:
                    job[side] = {**job[side], "path": str(new), "name": new.name}
                self._save(job)
                result_path = self.root / f"{job['id']}.result.json"
                try:
                    result = json.loads(result_path.read_text())
                except (OSError, ValueError):
                    continue
                for side in sides:
                    if isinstance(result.get(side), dict) and result[side].get("path") == old_text:
                        result[side] = {**result[side], "path": str(new), "name": new.name}
                temporary = result_path.with_suffix(".tmp")
                temporary.write_text(json.dumps(result))
                temporary.replace(result_path)
        return new

    def _kill(self) -> None:
        if self.process and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            except PermissionError:  # macOS answers this while the group is exiting
                self.process.kill()

    def stop(self) -> None:
        self.stopping.set()
        self.wake.set()
        with self.lock:
            self._kill()

    def _loop(self) -> None:
        while not self.stopping.is_set():
            with self.lock:
                queued = sorted((job for job in self.jobs.values() if job["status"] == "queued"),
                                key=lambda job: job["created"])
                job = queued[0] if queued else None
                if job:
                    job.update(status="running", started=time.time(), progress=0.0)
                    for key in LIVE_KEYS:
                        job.pop(key, None)
                    job["attempt"] = 1
                    hint = eta_hint(self.jobs.values(), job["model"], bool(job.get("extended")), self.threads)
                    if hint:
                        job["eta_hint"] = hint
                    self.current = job["id"]
                    self._save(job)
            if not job:
                self.wake.wait(5)
                self.wake.clear()
                continue
            self._run(job)
            with self.lock:
                self.current = None
                if job["id"] in self.jobs and job["status"] != "running":  # attempt / eta_hint only describe a run in progress
                    job.pop("attempt", None)
                    job.pop("eta_hint", None)
                    self._save(job)

    def _run(self, job: dict[str, Any]) -> None:
        output = self.root / f"{job['id']}.result.json"
        work = self.root / "work"
        work.mkdir(exist_ok=True)
        params = {"reference": job["reference"], "output": job["output"], "model": job["model"],
                  "max_duration_s": job["max_duration_s"], "manual_offset_s": job["manual_offset_s"],
                  "extended": job.get("extended", False),
                  "allow_rate_conversion": job.get("allow_rate_conversion", False),
                  "anchors": job.get("anchors") or [], "exclude_regions": job.get("exclude_regions") or [],
                  "cache_dir": str(self.cache_dir),
                  "threads": self.threads, "work_dir": str(work),
                  "cache_job": {"holder": f"pq:{job['id']}", "pin_days": getattr(self, "cache_pin_days", 14),
                                "reason": f"PQ comparison {job['id']}"}}
        tail: deque[str] = deque(maxlen=12)
        try:
            with self.lock:
                if job.get("cancel") or self.stopping.is_set():
                    return
                # Own process group, so cancelling also stops its FFmpeg decoders and scorer.
                self.process = subprocess.Popen(
                    [sys.executable, "-m", "streamscope.worker", "pq", json.dumps(params), str(output)],
                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, text=True, start_new_session=True)
            timer = threading.Timer(JOB_TIMEOUT_S, self._kill)
            timer.start()
            assert self.process.stderr is not None
            starts: dict[str, float] = {}
            for line in self.process.stderr:
                if line.startswith("PROGRESS "):
                    parsed = parse_progress(line)
                    if parsed:
                        job["progress"] = parsed["progress"]
                        if "stage" in parsed:
                            _note_stage(job, starts, parsed["stage"], parsed["done"], parsed["total"])
                elif line.strip():
                    tail.append(line.rstrip())
            code = self.process.wait()
            timer.cancel()
            if code:
                message = next((line[7:] for line in reversed(tail) if line.startswith("ERROR: ")), None)
                raise ValueError(message or ("cancelled" if job.get("cancel") else
                                             tail[-1] if tail else f"the comparison stopped (exit {code})"))
            result = json.loads(output.read_text())
            job.update(status="complete", progress=1.0, finished=time.time(), summary=_summary_line(result))
            if starts:
                job["timings"] = _job_timings(job, starts, result)
        except Exception as exc:
            output.unlink(missing_ok=True)
            if self.stopping.is_set() and not job.get("cancel"):
                job.update(status="queued", progress=0.0)  # service stopping: resume after the restart
            else:
                job.update(status="failed", finished=time.time(), error=str(exc))
        finally:
            self.process = None
            for key in STAGE_KEYS:  # no stale stage on a finished, failed or re-queued job
                job.pop(key, None)
            with self.lock:
                if job["id"] in self.jobs:
                    self._save(job)
