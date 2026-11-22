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
from typing import Any

from . import media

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
    result = subprocess.run(
        [media._tool("ffprobe"), "-v", "error", "-show_entries",
         "format=format_name,duration:stream=index,codec_type,codec_name,profile,width,height,sample_aspect_ratio,"
         "pix_fmt,field_order,r_frame_rate,avg_frame_rate,color_range,color_space,color_transfer,color_primaries,"
         "bits_per_raw_sample:stream_disposition=attached_pic", "-of", "json", str(path)],
        capture_output=True, text=True, timeout=120)
    if result.returncode:
        raise ValueError(f"cannot read {path.name}: {result.stderr.strip()[-300:] or 'ffprobe failed'}")
    data = json.loads(result.stdout or "{}")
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
        })
    duration = (data.get("format") or {}).get("duration")
    return {"path": str(path), "name": path.name, "format": (data.get("format") or {}).get("format_name"),
            "duration": float(duration) if duration not in (None, "N/A") else None, "streams": streams}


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


def _summary_line(result: dict[str, Any]) -> dict[str, Any]:
    summary, alignment = result["summary"], result["alignment"]
    output = result["output"]
    return {
        "vmaf": summary["vmaf"].get("mean"), "vmaf_harmonic": summary["vmaf"].get("harmonic_mean"),
        "vmaf_min": summary["vmaf"].get("min"), "vmaf_p5": summary["vmaf"].get("p5"),
        "vmaf_neg": summary.get("vmaf_neg", {}).get("mean"), "psnr_y": summary["psnr_y"].get("mean"),
        "ssim": summary["ssim"].get("mean"), "ms_ssim": summary.get("ms_ssim", {}).get("mean"),
        "frames": result["compare"]["frames"], "offset_s": alignment.get("offset_s"),
        "events": len(alignment.get("events", [])), "warnings": len(result.get("warnings", [])),
        "output_format": f"{output['width']}x{output['height']}{'i' if output['interlaced'] else 'p'} "
                         f"{output['rate'] / (2 if output['interlaced'] else 1):.3f} fps {output['codec']}",
    }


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


class PqJobs:
    def __init__(self, cache_dir: Path, roots: dict[str, Path], threads: int | None = None) -> None:
        self.root = cache_dir / "pq-jobs"
        self.root.mkdir(parents=True, exist_ok=True)
        self.roots = {label: path.resolve() for label, path in roots.items()}
        self.cache_dir = cache_dir.resolve()
        self.threads = threads
        self.lock = threading.Lock()
        self.wake = threading.Event()
        self.stopping = threading.Event()
        self.process: subprocess.Popen | None = None
        self.current: str | None = None
        self.probes: dict[tuple[str, int, int], dict[str, Any]] = {}
        self.jobs: dict[str, dict[str, Any]] = {}
        shutil.rmtree(self.root / "work", ignore_errors=True)  # FIFOs and logs of a run that was killed
        for path in self.root.glob("*.meta.json"):
            try:
                job = json.loads(path.read_text())
            except (OSError, ValueError):
                continue
            if job.get("status") == "running":
                job.update(status="queued", progress=0.0)  # interrupted by a restart: run it again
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
        stream = data.get("stream", None)
        info = self.probe(str(path))
        if not info["streams"]:
            raise ValueError(f"{path.name} has no video stream")
        if stream is None:
            stream = info["streams"][0]["index"]
        if type(stream) is not int or not any(s["index"] == stream for s in info["streams"]):
            raise ValueError(f"{path.name} has no video stream #{stream}")
        scan = data.get("scan", "auto")
        if scan not in SCANS:
            raise ValueError(f"scan type must be one of: {', '.join(SCANS)}")
        side = {"path": str(path), "name": path.name, "stream": stream, "scan": scan}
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
        created = []
        with self.lock:
            if sum(job["status"] in ("queued", "running") for job in self.jobs.values()) + len(outputs) > MAX_QUEUED:
                raise ValueError("too many comparisons are waiting; wait for some to finish")
            for output in outputs:
                job = {"id": f"{int(time.time())}-{uuid.uuid4().hex[:8]}", "status": "queued", "progress": 0.0,
                       "created": time.time(), "reference": reference, "output": output, "model": model,
                       "max_duration_s": duration, "manual_offset_s": offset, "extended": extended,
                       "allow_rate_conversion": convert, "anchors": anchors}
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
        name = f"vmaf-{Path(job['output']['name']).stem}-vs-{Path(job['reference']['name']).stem}.csv"
        return name, buffer.getvalue().encode()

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

    def _kill(self) -> None:
        if self.process and self.process.poll() is None:
            try:
                os.killpg(self.process.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass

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
                    self.current = job["id"]
                    self._save(job)
            if not job:
                self.wake.wait(5)
                self.wake.clear()
                continue
            self._run(job)
            with self.lock:
                self.current = None

    def _run(self, job: dict[str, Any]) -> None:
        output = self.root / f"{job['id']}.result.json"
        work = self.root / "work"
        work.mkdir(exist_ok=True)
        params = {"reference": job["reference"], "output": job["output"], "model": job["model"],
                  "max_duration_s": job["max_duration_s"], "manual_offset_s": job["manual_offset_s"],
                  "extended": job.get("extended", False),
                  "allow_rate_conversion": job.get("allow_rate_conversion", False),
                  "anchors": job.get("anchors") or [], "cache_dir": str(self.cache_dir),
                  "threads": self.threads, "work_dir": str(work)}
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
            for line in self.process.stderr:
                if line.startswith("PROGRESS "):
                    try:
                        job["progress"] = float(line.split()[1])
                    except ValueError:
                        pass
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
        except Exception as exc:
            output.unlink(missing_ok=True)
            if self.stopping.is_set() and not job.get("cancel"):
                job.update(status="queued", progress=0.0)  # service stopping: resume after the restart
            else:
                job.update(status="failed", finished=time.time(), error=str(exc))
        finally:
            self.process = None
            with self.lock:
                if job["id"] in self.jobs:
                    self._save(job)
