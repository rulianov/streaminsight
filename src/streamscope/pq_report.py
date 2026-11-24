"""Picture-quality report generator (cycle 20 W6, design section 7): pure functions, no I/O of their own.

Inputs are PQ job documents and their `result.json`; live library metadata, file sizes and frame thumbnails come
from callables the caller passes in (monolith: store + pq_frames; pq-service: media-catalog + media-inspector).
Output files are built with the shared renderer `streamscope.reporting.render` (cycle 22 W0). The API contract is
docs/cycle20-w6-report-api.md.
"""
from __future__ import annotations

import io
import json
import math
import re
import time
from pathlib import Path
from typing import Any, Callable, Iterable, Sequence

import numpy as np

from . import mpts
from .reporting import render as r
from .reporting.render.model import clean_text, local_dt

# ---------------------------------------------------------------- vocabulary

METRICS = (("vmaf", "VMAF"), ("vmaf_neg", "VMAF NEG"), ("psnr_y", "PSNR Y"), ("psnr_cb", "PSNR Cb"),
           ("psnr_cr", "PSNR Cr"), ("ssim", "SSIM"), ("ms_ssim", "MS-SSIM"))
METRIC_LABEL = dict(METRICS)
METRIC_UNIT = {"psnr_y": "dB", "psnr_cb": "dB", "psnr_cr": "dB"}
METRIC_DIGITS = {"ssim": 4, "ms_ssim": 4}
METRIC_RANGE = {"vmaf": (0, 100), "vmaf_neg": (0, 100), "ssim": (None, 1), "ms_ssim": (None, 1)}
STATS = ("mean", "harmonic_mean", "median", "p1", "p5", "min", "max", "std")
STAT_LABEL = {"mean": "mean", "harmonic_mean": "harmonic mean", "median": "median", "p1": "1st pct", "p5": "5th pct",
              "min": "min", "max": "max", "std": "std dev"}
METADATA_FIELDS = ("title", "description", "reference", "role", "tags", "settings", "origin", "sha256", "format")
FORMATS = ("html", "pdf", "csv", "xlsx")
PAPERS = ("letter", "a4")
ORIENTATIONS = ("portrait", "landscape")
MAX_JOBS = 48
PREVIEW_MAX_JOBS = 12
MAX_NOTES = 4000
MAX_TITLE = 200
MAX_NAME = 80
MAX_SECTIONS = 20
THUMB_WIDTH = 400
DEFAULT_TITLE = "{set name}"
FALLBACK_TITLE = "Picture quality report"
# Same columns as GET /api/pq/jobs/{id}/csv (streamscope.pq_jobs.CSV_COLUMNS), kept here so the renderer stays importable
# without the job runner.
FRAME_COLUMNS = (("t", "output_time_s", "float", 4), ("ref_t", "reference_time_s", "float", 4),
                 ("output_frame", "output_picture", "int", 0), ("reference_frame", "reference_picture", "int", 0),
                 ("vmaf", "vmaf", "float", 5), ("vmaf_neg", "vmaf_neg", "float", 5), ("psnr_y", "psnr_y_db", "float", 5),
                 ("psnr_cb", "psnr_cb_db", "float", 5), ("psnr_cr", "psnr_cr_db", "float", 5),
                 ("ssim", "ssim", "float", 5), ("ms_ssim", "ms_ssim", "float", 5),
                 ("similarity", "alignment_similarity", "float", 4))

# Section types in display order, their labels and default options (design 7.1).
SECTIONS: dict[str, tuple[str, dict[str, Any]]] = {
    "cover": ("Cover", {"notes": True}),
    "metadata": ("Metadata and encoder settings", {"fields": list(METADATA_FIELDS)}),
    "summary_table": ("Summary table", {"stats": ["mean", "harmonic_mean", "p1", "p5", "min", "max"], "sort": "vmaf",
                                        "delta_to_best": True}),
    "rate_quality": ("Rate-quality", {"metric": "vmaf"}),
    "per_frame": ("Per-picture graphs", {"metric": "vmaf", "smoothing_s": 0, "one_chart_per_encode": False}),
    "distribution": ("Distribution", {"metric": "vmaf"}),
    "worst_segments": ("Worst segments", {"metric": "vmaf", "count": 5, "window_s": 2.0, "thumbnails": True}),
    "thresholds": ("Thresholds", {"metric": "vmaf", "pass": 93, "warn": 85}),
    "alignment": ("Alignment and warnings", {"warnings": True, "sync_events": True}),
    "method": ("Method", {}),
}

BUILTIN_TEMPLATES: dict[str, dict[str, Any]] = {
    "builtin-summary": {"version": 1, "name": "Summary", "paper": "letter", "orientation": "portrait",
                        "title": DEFAULT_TITLE, "metrics": ["vmaf", "psnr_y", "ssim"],
                        "sections": [{"type": t} for t in ("cover", "metadata", "summary_table", "rate_quality",
                                                           "thresholds")],
                        "formats": ["html", "pdf"]},
    "builtin-full": {"version": 1, "name": "Full technical", "paper": "letter", "orientation": "portrait",
                     "title": DEFAULT_TITLE, "metrics": ["vmaf", "vmaf_neg", "psnr_y", "psnr_cb", "psnr_cr", "ssim",
                                                         "ms_ssim"],
                     "sections": [{"type": t} for t in SECTIONS], "formats": ["html", "pdf", "xlsx", "csv"]},
    "builtin-data": {"version": 1, "name": "Data only", "paper": "letter", "orientation": "portrait",
                     "title": DEFAULT_TITLE, "metrics": ["vmaf", "vmaf_neg", "psnr_y", "psnr_cb", "psnr_cr", "ssim",
                                                         "ms_ssim"],
                     "sections": [{"type": "summary_table"}], "formats": ["csv", "xlsx"]},
}
TEMPLATE_ID_RE = re.compile(r"builtin-[a-z]+|tpl-[0-9a-f]{8}")
JOB_ID_RE = re.compile(r"[0-9]{10}-[0-9a-f]{8}")


# ---------------------------------------------------------------- validation

def _text(value: Any, limit: int, label: str, multiline: bool = False) -> str:
    if value is None:
        return ""
    if not isinstance(value, str):
        raise ValueError(f"{label} must be text")
    if multiline:
        value = "\n".join("".join(c for c in line if c.isprintable() or c == "\t") for line in
                          value.replace("\r\n", "\n").replace("\r", "\n").split("\n"))
    else:
        value = "".join(c for c in value if c.isprintable())
    value = value.strip()
    if len(value) > limit:
        raise ValueError(f"{label} is longer than {limit} characters")
    return value


def _bool(value: Any, label: str) -> bool:
    if type(value) is not bool:
        raise ValueError(f"{label} must be true or false")
    return value


def _number(value: Any, label: str, lo: float, hi: float) -> float:
    if type(value) not in (int, float) or not math.isfinite(value) or not lo <= value <= hi:
        raise ValueError(f"{label} must be a number from {lo:g} to {hi:g}")
    return value


def _metric(value: Any, label: str) -> str:
    if value not in METRIC_LABEL:
        raise ValueError(f"{label} must be one of: {', '.join(METRIC_LABEL)}")
    return value


def _subset(value: Any, allowed: Sequence[str], label: str, empty_ok: bool = False) -> list[str]:
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        raise ValueError(f"{label} must be a list")
    unknown = [v for v in value if v not in allowed]
    if unknown:
        raise ValueError(f"unknown {label} {unknown[0]!r}; choose from: {', '.join(allowed)}")
    if not value and not empty_ok:
        raise ValueError(f"choose at least one of the {label}")
    return [v for v in allowed if v in value]


def clean_section(data: Any) -> dict[str, Any]:
    if not isinstance(data, dict) or data.get("type") not in SECTIONS:
        raise ValueError(f"each section needs a type: {', '.join(SECTIONS)}")
    kind = data["type"]
    options = {**SECTIONS[kind][1], **{k: v for k, v in data.items() if k != "type"}}
    unknown = [k for k in options if k not in SECTIONS[kind][1]]
    if unknown:
        raise ValueError(f"section {kind} has no option {unknown[0]!r}")
    where = f"{kind}:"
    out: dict[str, Any] = {"type": kind}
    for key, value in options.items():
        if key in ("notes", "delta_to_best", "one_chart_per_encode", "thumbnails", "warnings", "sync_events"):
            out[key] = _bool(value, f"{where} {key}")
        elif key == "metric":
            out[key] = _metric(value, f"{where} metric")
        elif key == "fields":
            out[key] = _subset(value, METADATA_FIELDS, "metadata fields")
        elif key == "stats":
            out[key] = _subset(value, STATS, "statistics")
        elif key == "sort":
            if value not in ("", *METRIC_LABEL):
                raise ValueError(f"{where} sort must be a metric or empty")
            out[key] = value
        elif key == "smoothing_s":
            out[key] = _number(value, f"{where} smoothing_s", 0, 60)
        elif key == "count":
            if type(value) is not int or not 1 <= value <= 20:
                raise ValueError(f"{where} count must be a whole number from 1 to 20")
            out[key] = value
        elif key == "window_s":
            out[key] = _number(value, f"{where} window_s", 0.1, 60)
        elif key in ("pass", "warn"):
            out[key] = _number(value, f"{where} {key}", -1e6, 1e6)
    if kind == "thresholds" and out["warn"] > out["pass"]:
        raise ValueError("thresholds: warn must not be above pass")
    return out


def clean_template(data: Any, require_name: bool = False) -> dict[str, Any]:
    """Validated template document (design 7.1, contract 2.1) with defaults filled in."""
    if not isinstance(data, dict):
        raise ValueError("the template must be an object")
    allowed = ("version", "name", "paper", "orientation", "title", "metrics", "sections", "formats",
               "id", "builtin", "created", "updated")  # the last four are echoed by list items and ignored
    unknown = [k for k in data if k not in allowed]
    if unknown:
        raise ValueError(f"unknown template field {unknown[0]!r}")
    if data.get("version", 1) != 1:
        raise ValueError("unsupported template version")
    name = _text(data.get("name"), MAX_NAME, "template name")
    if require_name and not name:
        raise ValueError("give the template a name")
    paper = data.get("paper", "letter")
    if paper not in PAPERS:
        raise ValueError("paper must be letter or a4")
    orientation = data.get("orientation", "portrait")
    if orientation not in ORIENTATIONS:
        raise ValueError("orientation must be portrait or landscape")
    title = _text(data.get("title", DEFAULT_TITLE), MAX_TITLE, "title")
    metrics = _subset(data.get("metrics", ["vmaf", "psnr_y", "ssim"]), list(METRIC_LABEL), "metrics")
    sections = data.get("sections", [{"type": "cover"}, {"type": "summary_table"}])
    if not isinstance(sections, list) or not 1 <= len(sections) <= MAX_SECTIONS:
        raise ValueError(f"choose 1 to {MAX_SECTIONS} sections")
    formats = _subset(data.get("formats", ["html"]), FORMATS, "formats")
    return {"version": 1, "name": name or "Custom", "paper": paper, "orientation": orientation,
            "title": title or DEFAULT_TITLE, "metrics": metrics, "sections": [clean_section(s) for s in sections],
            "formats": formats}


def clean_request(data: Any, max_jobs: int = MAX_JOBS) -> dict[str, Any]:
    """POST /api/pq/reports body (contract 3.1). The template itself is resolved by the caller (`template_id`)."""
    if not isinstance(data, dict):
        raise ValueError("send a JSON object")
    unknown = [k for k in data if k not in ("template_id", "template", "job_ids", "title", "notes", "formats")]
    if unknown:
        raise ValueError(f"unknown field {unknown[0]!r}")
    if ("template_id" in data) == ("template" in data):
        raise ValueError("send template_id or template, not both")
    template_id = data.get("template_id")
    if "template_id" in data and (not isinstance(template_id, str) or not TEMPLATE_ID_RE.fullmatch(template_id)):
        raise ValueError("template not found")
    ids = data.get("job_ids")
    if not isinstance(ids, list) or not 1 <= len(ids) <= max_jobs or not all(isinstance(i, str) for i in ids):
        raise ValueError(f"choose 1 to {max_jobs} comparisons")
    if len(set(ids)) != len(ids):
        raise ValueError("a comparison is listed twice")
    for job_id in ids:
        if not JOB_ID_RE.fullmatch(job_id):
            raise ValueError("comparison not found")
    formats = None
    if data.get("formats") is not None:
        formats = _subset(data["formats"], FORMATS, "formats")
    return {"template_id": template_id, "template": clean_template(data["template"]) if "template" in data else None,
            "job_ids": ids, "title": _text(data.get("title"), MAX_TITLE, "title"),
            "notes": _text(data.get("notes"), MAX_NOTES, "notes", multiline=True), "formats": formats}


def capabilities(pdf_ok: bool, pdf_reason: str = "", thumbnails: bool = True) -> dict[str, Any]:
    return {"formats": [f for f in ("html", "csv", "xlsx", "pdf") if f != "pdf" or pdf_ok], "pdf": pdf_ok,
            "pdf_reason": "" if pdf_ok else pdf_reason, "thumbnails": thumbnails,
            "metrics": [{"key": k, "label": label} for k, label in METRICS], "stats": list(STATS),
            "metadata_fields": list(METADATA_FIELDS),
            "sections": [{"type": t, "label": label, "defaults": dict(d)} for t, (label, d) in SECTIONS.items()],
            "papers": list(PAPERS), "orientations": list(ORIENTATIONS), "max_jobs": MAX_JOBS,
            "preview_max_jobs": PREVIEW_MAX_JOBS, "max_templates": 50, "max_notes": MAX_NOTES, "max_title": MAX_TITLE}


# ---------------------------------------------------------------- model

def _stem(name: str) -> str:
    return Path(name or "").stem or name or "?"


def _format(side: dict[str, Any]) -> str:
    if not side:
        return ""
    interlaced = bool(side.get("interlaced"))
    rate = side.get("rate")
    fps = f" {rate / (2 if interlaced else 1):.3f} fps" if isinstance(rate, (int, float)) and rate else ""
    parts = [f"{side.get('width')}x{side.get('height')}{'i' if interlaced else 'p'}{fps}", side.get("codec") or "",
             side.get("pix_fmt") or ""]
    text = " ".join(p for p in parts if p)
    selection = side.get("selection")
    if selection:  # MPTS side (cycle 26)
        extra = [mpts.label(selection)]
        if selection.get("video_pid") is not None:
            extra.append(f"video PID {selection['video_pid']} (0x{selection['video_pid']:04X})")
        if selection.get("audio_pid") is not None:
            extra.append(f"audio PID {selection['audio_pid']}")
        if side.get("video_bitrate_kbps") is not None:
            extra.append(f"video {side['video_bitrate_kbps']:.0f} kbps")
        text = " · ".join(p for p in [text, *extra] if p)
    return text


def _named(name: str, side: dict[str, Any], doc_side: dict[str, Any]) -> str:
    """Side name with the service of an MPTS side appended (`encode · service 202 "Enc"`)."""
    tag = mpts.label(side.get("selection") or doc_side.get("selection"))
    return f"{name} · {tag}" if tag else name


def _merge_meta(live: dict[str, Any] | None, snapshot: dict[str, Any] | None) -> dict[str, Any]:
    """Live library metadata wins; the job's submit-time snapshot fills in (file renamed or deleted, design D9)."""
    meta = dict(snapshot or {})
    for key, value in (live or {}).items():
        if value not in (None, "", [], {}):
            meta[key] = value
    if (live or {}).get("effective_role"):
        meta["role"] = live["effective_role"]
    return meta


def build_model(entries: Sequence[tuple[dict[str, Any], dict[str, Any]]],
                meta_lookup: Callable[[str], dict[str, Any] | None] | None = None,
                size_lookup: Callable[[str], int | None] | None = None) -> dict[str, Any]:
    """Report data model from (job doc, result) pairs in request order.

    `meta_lookup(path)` returns live library metadata (or None), `size_lookup(path)` the file size in bytes (or None).
    Jobs are grouped by reference path (first appearance order)."""
    def lookup(path: str) -> dict[str, Any] | None:
        if not meta_lookup or not path:
            return None
        try:
            return meta_lookup(path)
        except Exception:  # metadata is decoration: a catalog outage must not fail the report
            return None

    jobs, groups, notes = [], {}, []
    for index, (doc, result) in enumerate(entries, 1):
        ref_side, out_side = result.get("reference") or {}, result.get("output") or {}
        ref_path = ref_side.get("path") or doc["reference"]["path"]
        out_path = out_side.get("path") or doc["output"]["path"]
        ref_meta = _merge_meta(lookup(ref_path), doc["reference"].get("meta"))
        out_meta = _merge_meta(lookup(out_path), doc["output"].get("meta"))
        size = None
        if size_lookup:
            try:
                size = size_lookup(out_path)
            except OSError:
                size = None
        duration = out_side.get("duration")
        bitrate = size * 8 / duration / 1000 if size and duration else None
        if out_side.get("program_bitrate_kbps") is not None:  # MPTS: the file holds every service (cycle 26)
            bitrate = out_side["program_bitrate_kbps"]
        frames = result.get("frames") or {}
        job = {
            "index": index, "id": doc["id"], "batch": doc.get("batch") or doc["id"],
            "batch_name": doc.get("batch_name") or "",
            "name": _named(out_meta.get("title") or _stem(doc["output"]["name"]), out_side, doc["output"]),
            "file": doc["output"]["name"],
            "path": out_path, "meta": out_meta, "side": out_side,
            "reference": {"name": _named(ref_meta.get("title") or _stem(doc["reference"]["name"]), ref_side,
                                         doc["reference"]),
                          "file": doc["reference"]["name"], "path": ref_path, "meta": ref_meta, "side": ref_side},
            "model": result.get("model") or doc.get("model"), "model_label": result.get("model_label") or "",
            "summary": result.get("summary") or {}, "frames": frames, "alignment": result.get("alignment") or {},
            "warnings": list(result.get("warnings") or []), "compare": result.get("compare") or {},
            "bitrate_kbps": bitrate, "size": size, "duration_s": duration,
            "pictures": len(frames.get("output_frame") or []), "doc": doc, "result": result,
        }
        jobs.append(job)
        ref_stream = ref_side.get("index", doc["reference"].get("stream"))
        groups.setdefault((ref_path, ref_stream), []).append(index - 1)
    if not jobs:
        raise ValueError("choose at least one comparison")
    names = [j["name"] for j in jobs]
    for job in jobs:  # the same title twice (two encodes of one master): add the file name so legends differ
        if names.count(job["name"]) > 1:
            job["name"] = f"{job['name']} ({job['file']})"
    return {"jobs": jobs, "groups": [{"reference": jobs[ix[0]]["reference"], "jobs": ix} for ix in groups.values()],
            "set_names": set_names(j["doc"] for j in jobs), "notes": notes,
            "models": list(dict.fromkeys(j["model_label"] or j["model"] or "" for j in jobs))}


def set_names(docs: Iterable[dict[str, Any]]) -> list[str]:
    return list(dict.fromkeys(d.get("batch_name") for d in docs if d.get("batch_name")))


def resolve_title(template_title: str, override: str, names: Sequence[str]) -> str:
    """Report title: the request's title, else the template's, with `{set name}` replaced by the set names."""
    title = override or template_title or DEFAULT_TITLE
    if "{set name}" in title:
        title = title.replace("{set name}", " + ".join(names) or FALLBACK_TITLE)
    return title.strip() or FALLBACK_TITLE


# ---------------------------------------------------------------- series maths

def _values(job: dict[str, Any], metric: str) -> np.ndarray | None:
    values = job["frames"].get(metric)
    if values is None:
        return None
    return np.asarray([np.nan if v is None else v for v in values], dtype=np.float64)


def _times(job: dict[str, Any], key: str = "t") -> np.ndarray:
    values = job["frames"].get(key)
    if values is None:
        return np.arange(job["pictures"], dtype=np.float64)
    return np.asarray(values, dtype=np.float64)


def _window_pictures(t: np.ndarray, window_s: float) -> int:
    if len(t) < 2:
        return 1
    steps = np.diff(t)
    steps = steps[np.isfinite(steps) & (steps > 0)]
    step = float(np.median(steps)) if len(steps) else 1.0
    return max(1, min(len(t), int(round(window_s / step))))


def _rolling(values: np.ndarray, n: int) -> tuple[np.ndarray, np.ndarray]:
    """Mean over every window of n pictures (NaN ignored) and the count of finite values per window."""
    finite = np.isfinite(values)
    sums = np.concatenate(([0.0], np.cumsum(np.where(finite, values, 0.0))))
    counts = np.concatenate(([0], np.cumsum(finite)))
    total, count = sums[n:] - sums[:-n], counts[n:] - counts[:-n]
    with np.errstate(invalid="ignore", divide="ignore"):
        return np.where(count > 0, total / np.maximum(count, 1), np.nan), count


def smooth(t: np.ndarray, values: np.ndarray, window_s: float) -> np.ndarray:
    """Centred rolling mean over `window_s` seconds (0 or one picture: unchanged)."""
    n = _window_pictures(t, window_s) if window_s > 0 else 1
    if n <= 1 or len(values) < n:
        return values
    means, _ = _rolling(values, n)
    out = np.full(len(values), np.nan)
    lead = (n - 1) // 2
    out[lead:lead + len(means)] = means
    return out


def worst_segments(t: Sequence[float], values: Sequence[float | None], window_s: float, count: int) -> list[dict[str, Any]]:
    """The `count` lowest non-overlapping windows of `window_s` seconds (rolling mean), worst first.

    Windows lie fully inside the series, so the first and last pictures are covered; a series shorter than the window
    is one window. Returns position indices: start, end (inclusive), the mean, and the position of the minimum."""
    v = np.asarray([np.nan if x is None else x for x in values], dtype=np.float64)
    times = np.asarray(t, dtype=np.float64)
    if not len(v) or not np.isfinite(v).any():
        return []
    n = _window_pictures(times, window_s)
    means, counts = _rolling(v, n)
    order = [int(i) for i in np.argsort(np.where(np.isfinite(means), means, np.inf), kind="stable")
             if np.isfinite(means[i]) and counts[i] > 0]
    chosen: list[int] = []
    for start in order:
        if all(start + n <= c or c + n <= start for c in chosen):
            chosen.append(start)
            if len(chosen) == count:
                break
    out = []
    for start in chosen:
        segment = v[start:start + n]
        low = start + int(np.nanargmin(segment))
        out.append({"start": start, "end": start + n - 1, "mean": float(means[start]), "min": float(v[low]),
                    "min_index": low})
    return out


def _stat(job: dict[str, Any], metric: str, stat: str) -> float | None:
    value = (job["summary"].get(metric) or {}).get(stat)
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) else None


def _below(job: dict[str, Any], metric: str, limit: float) -> float | None:
    v = _values(job, metric)
    if v is None or not np.isfinite(v).any():
        return None
    finite = v[np.isfinite(v)]
    return float(np.mean(finite < limit) * 100)


def _metric_column(key: str, metric: str, label: str, extra_digits: int = 0) -> r.Column:
    return r.Column(key, label, "float", METRIC_DIGITS.get(metric, 2) + extra_digits, unit=METRIC_UNIT.get(metric, ""))


def _status(value: float | None, passed: float, warn: float) -> str:
    if value is None:
        return "unknown"
    return "ok" if value >= passed else "warn" if value >= warn else "bad"


# ---------------------------------------------------------------- tables (shared by HTML, CSV and XLSX)

def summary_table(model: dict[str, Any], metrics: Sequence[str], stats: Sequence[str], sort: str = "",
                  delta_to_best: bool = False, jobs: Sequence[int] | None = None, name: str = "Summary") -> r.Table:
    selected = [model["jobs"][i] for i in (jobs if jobs is not None else range(len(model["jobs"])))]
    if sort:
        selected.sort(key=lambda j: (_stat(j, sort, "mean") is None, -(_stat(j, sort, "mean") or 0), j["index"]))
    best = max((v for v in (_stat(j, sort, "mean") for j in selected) if v is not None), default=None) if sort else None
    columns = [r.Column("n", "#", "int"), r.Column("encode", "Encode"), r.Column("file", "File"),
               r.Column("reference", "Reference"), r.Column("set", "Comparison set"),
               r.Column("bitrate", "Bitrate", "float", 0, unit="kb/s"), r.Column("pictures", "Pictures", "int")]
    for metric in metrics:
        for stat in stats:
            columns.append(_metric_column(f"{metric}.{stat}", metric, f"{METRIC_LABEL[metric]} {STAT_LABEL[stat]}"))
    if sort and delta_to_best:
        columns.append(_metric_column("delta", sort, f"{METRIC_LABEL[sort]} mean, delta to best"))
    rows = []
    for job in selected:
        row = {"n": job["index"], "encode": job["name"], "file": job["file"], "reference": job["reference"]["name"],
               "set": job["batch_name"], "bitrate": job["bitrate_kbps"], "pictures": job["pictures"]}
        for metric in metrics:
            for stat in stats:
                row[f"{metric}.{stat}"] = _stat(job, metric, stat)
        if sort and delta_to_best:
            mean = _stat(job, sort, "mean")
            row["delta"] = mean - best if mean is not None and best is not None else None
        rows.append(row)
    return r.Table(name, columns, rows)


def _join_settings(settings: Any) -> str:
    if not isinstance(settings, list):
        return ""
    return "; ".join(f"{k}={v}" if v != "" else str(k) for k, v in
                     (item if isinstance(item, (list, tuple)) and len(item) == 2 else (item, "") for item in settings))


def _origin(origin: Any) -> str:
    if not isinstance(origin, dict) or not origin:
        return ""
    return ", ".join(f"{k}: {v}" for k, v in origin.items() if v not in (None, "", [], {}))


def metadata_table(model: dict[str, Any], fields: Sequence[str], jobs: Sequence[int] | None = None,
                   name: str = "Metadata") -> r.Table:
    labels = {"title": "Title", "description": "Description", "reference": "Reference note", "role": "Role",
              "tags": "Tags", "settings": "Encoder settings", "origin": "Origin", "sha256": "SHA-256",
              "format": "Format"}
    columns = [r.Column("side", "Side"), r.Column("name", "Name"), r.Column("file", "File")]
    columns += [r.Column(f, labels[f]) for f in fields]
    rows, seen = [], set()
    for i in (jobs if jobs is not None else range(len(model["jobs"]))):
        job = model["jobs"][i]
        for side, item in (("Reference", job["reference"]), (f"Encode {job['index']}", job)):
            key = (side == "Reference", item["path"], (item["side"] or {}).get("index"))
            if key in seen:
                continue
            seen.add(key)
            meta, row = item["meta"], {"side": side, "name": item["name"], "file": item["file"]}
            for f in fields:
                if f == "tags":
                    row[f] = ", ".join(str(t) for t in meta.get("tags") or [])
                elif f == "settings":
                    row[f] = _join_settings(meta.get("settings"))
                elif f == "origin":
                    row[f] = _origin(meta.get("origin"))
                elif f == "format":
                    row[f] = _format(item["side"])
                else:
                    value = meta.get(f)
                    row[f] = value if isinstance(value, str) else ""
            rows.append(row)
    return r.Table(name, columns, rows)


def frames_table(job: dict[str, Any]) -> r.Table:
    frames = job["frames"]
    present = [c for c in FRAME_COLUMNS if c[0] in frames]
    columns = [r.Column(key, label, kind, digits) for key, label, kind, digits in present]
    rows = zip(*(frames[c[0]] for c in present)) if present else iter(())
    return r.Table(f"Frames {job['index']}", columns, rows)


# ---------------------------------------------------------------- HTML sections

def _metric_axis(metric: str) -> dict[str, Any]:
    lo, hi = METRIC_RANGE.get(metric, (None, None))
    return {"y_min": lo, "y_max": hi}


def _group_title(model: dict[str, Any], group: dict[str, Any]) -> str:
    return f"Reference: {group['reference']['name']}" if len(model["groups"]) > 1 else ""


def _per_group(model: dict[str, Any], render_one: Callable[[dict[str, Any]], list[Any]]) -> list[Any]:
    out = []
    for group in model["groups"]:
        title = _group_title(model, group)
        body = render_one(group)
        out.append(r.section(title, *body, level=3) if title else r.join(body))
    return out


def _thresholds_for(template: dict[str, Any], metric: str) -> list[tuple[float, str]]:
    for section in template["sections"]:
        if section["type"] == "thresholds" and section["metric"] == metric:
            return [(section["pass"], "pass"), (section["warn"], "warn")]
    return []


def _cover(model, template, section, ctx) -> list[Any]:
    jobs = model["jobs"]
    refs = list(dict.fromkeys(j["reference"]["name"] for j in jobs))
    meta = [("Created", r.fmt_datetime(ctx["created"], ctx["tz"])), ("Comparisons", str(len(jobs))),
            ("References", ", ".join(refs)), ("VMAF model", ", ".join(m for m in model["models"] if m))]
    if model["set_names"]:
        meta.insert(1, ("Comparison sets", " + ".join(model["set_names"])))
    first = template["metrics"][0]
    means = [(j, _stat(j, first, "mean")) for j in jobs]
    means = [(j, v) for j, v in means if v is not None]
    column = _metric_column("v", first, "")
    tiles = [{"label": "Encodes", "value": len(jobs)}]
    if means:
        best = max(means, key=lambda item: item[1])
        worst = min(means, key=lambda item: item[1])
        tiles += [{"label": f"Best {METRIC_LABEL[first]} mean", "value": best[1], "column": column,
                   "unit": METRIC_UNIT.get(first, ""), "note": best[0]["name"]},
                  {"label": f"Lowest {METRIC_LABEL[first]} mean", "value": worst[1], "column": column,
                   "unit": METRIC_UNIT.get(first, ""), "note": worst[0]["name"]}]
    body = [r.title_block(ctx["title"], "Picture quality report", meta), r.kpi_tiles(tiles)]
    if section["notes"] and ctx["notes"]:
        body.append(r.section("Notes", r.paragraph(ctx["notes"]), level=3))
    return body


def _metadata(model, template, section, ctx) -> list[Any]:
    return _per_group(model, lambda g: [r.table(metadata_table(model, section["fields"], g["jobs"]), ctx["tz"])])


def _summary(model, template, section, ctx) -> list[Any]:
    def one(group):
        # One table per metric keeps the page readable (CSV/XLSX get every metric in one wide Summary table). Columns
        # that repeat information shown elsewhere, and statistics no job has (harmonic mean of PSNR), are dropped.
        out = []
        for metric in template["metrics"]:
            delta = section["delta_to_best"] and section["sort"] == metric
            table = summary_table(model, [metric], section["stats"], section["sort"], delta, group["jobs"])
            rows = [{c.key: v for c, v in zip(table.columns, row)} for row in table.materialised()]
            keep = [c for c in table.columns if c.key not in ("file", "reference", "set") and
                    (c.key in ("n", "encode", "bitrate", "pictures") or any(row[c.key] is not None for row in rows))]
            if len(keep) > 4:
                out.append(r.table(r.Table(table.name, keep, rows, title=METRIC_LABEL[metric]), ctx["tz"]))
            else:
                out.append(r.paragraph(f"{METRIC_LABEL[metric]} was not measured for these comparisons."))
        return out
    return _per_group(model, one)


def _rate_quality(model, template, section, ctx) -> list[Any]:
    metric = section["metric"]
    series, rows = [], []
    for group in model["groups"]:
        points = sorted((model["jobs"][i]["bitrate_kbps"], _stat(model["jobs"][i], metric, "mean"))
                        for i in group["jobs"] if model["jobs"][i]["bitrate_kbps"] and
                        _stat(model["jobs"][i], metric, "mean") is not None)
        if points:
            series.append(r.Series(group["reference"]["name"], points))
        for i in group["jobs"]:
            job = model["jobs"][i]
            rows.append({"encode": job["name"], "reference": job["reference"]["name"], "bitrate": job["bitrate_kbps"],
                         "mean": _stat(job, metric, "mean")})
    chart = r.line_chart(series, title=f"{METRIC_LABEL[metric]} mean vs bitrate", x_label="Bitrate (kb/s)",
                         y_label=METRIC_LABEL[metric], thresholds=_thresholds_for(template, metric),
                         **_metric_axis(metric))
    table = r.Table("Rate-quality", [r.Column("encode", "Encode"), r.Column("reference", "Reference"),
                                     r.Column("bitrate", "Bitrate", "float", 0, unit="kb/s"),
                                     _metric_column("mean", metric, f"{METRIC_LABEL[metric]} mean")], rows,
                    note="Bitrate = output file size / output duration (whole file, all streams).")
    return [r.figure(chart, "One line per reference, through its encodes sorted by bitrate."), r.table(table, ctx["tz"])]


def _per_frame(model, template, section, ctx) -> list[Any]:
    metric, window = section["metric"], section["smoothing_s"]
    label = METRIC_LABEL[metric]
    caption = f"{label} per output picture over output time" + (f", {window:g} s rolling mean" if window else "")

    def series_for(i: int) -> r.Series | None:
        job = model["jobs"][i]
        values = _values(job, metric)
        if values is None:
            return None
        t = _times(job)
        values = smooth(t, values, window)
        return r.Series(job["name"], [(float(x), None if not math.isfinite(y) else float(y)) for x, y in zip(t, values)])

    def chart(items: list[r.Series], title: str) -> Any:
        return r.figure(r.line_chart(items, title=title, x_label="Output time (s)", y_label=label,
                                     thresholds=_thresholds_for(template, metric), **_metric_axis(metric)), caption)

    if section["one_chart_per_encode"]:
        out = []
        for job in model["jobs"]:
            s = series_for(job["index"] - 1)
            out.append(chart([s] if s else [], f"{label}: {job['name']}"))
        return out
    return _per_group(model, lambda g: [chart([s for s in (series_for(i) for i in g["jobs"]) if s], f"{label} per picture")])


def _distribution(model, template, section, ctx) -> list[Any]:
    metric = section["metric"]

    def one(group):
        data = []
        for i in group["jobs"]:
            v = _values(model["jobs"][i], metric)
            if v is not None:
                data.append((model["jobs"][i]["name"], [float(x) for x in v[np.isfinite(v)]]))
        chart = r.cdf_chart(data, title=f"{METRIC_LABEL[metric]} distribution", x_label=METRIC_LABEL[metric],
                            thresholds=_thresholds_for(template, metric))
        return [r.figure(chart, "Share of pictures at or below each value (lower curves to the right are better).")]
    return _per_group(model, one)


def _worst(model, template, section, ctx) -> list[Any]:
    metric = section["metric"]
    out = []
    for job in model["jobs"]:
        values = job["frames"].get(metric)
        if values is None:
            out.append(r.section(job["name"], r.paragraph(f"{METRIC_LABEL[metric]} was not measured."), level=3))
            continue
        t, ref_t = job["frames"].get("t") or [], job["frames"].get("ref_t") or []
        found = worst_segments(t, values, section["window_s"], section["count"])
        rows, pictures = [], []
        for rank, seg in enumerate(found, 1):
            s, e, low = seg["start"], seg["end"], seg["min_index"]
            out_picture = job["frames"]["output_frame"][low] if "output_frame" in job["frames"] else low
            rows.append({"rank": rank, "out": f"{t[s]:.2f}-{t[e]:.2f}" if t else "",
                         "ref": f"{ref_t[s]:.2f}-{ref_t[e]:.2f}" if ref_t else "",
                         "mean": seg["mean"], "min": seg["min"], "picture": out_picture,
                         "ref_picture": job["frames"].get("reference_frame", [None] * (low + 1))[low]})
            pictures.append((rank, out_picture, seg))
        table = r.Table(f"Worst {job['index']}", [
            r.Column("rank", "#", "int"), r.Column("out", "Output time", unit="s"),
            r.Column("ref", "Reference time", unit="s"), _metric_column("mean", metric, f"{METRIC_LABEL[metric]} mean"),
            _metric_column("min", metric, f"{METRIC_LABEL[metric]} min"), r.Column("picture", "Output picture", "int"),
            r.Column("ref_picture", "Reference picture", "int")], rows,
            note=f"Lowest non-overlapping {section['window_s']:g} s windows (rolling mean); "
                 "the pictures shown are the minimum of each window.")
        body = [r.table(table, ctx["tz"])]
        thumbs = ctx.get("thumbnails") if section["thumbnails"] else None
        if thumbs and pictures:
            cells = []
            for rank, picture, seg in pictures:
                try:
                    ref_jpeg, out_jpeg = thumbs(job["doc"], job["result"], picture)
                except Exception as exc:  # a missing file or decoder error costs the pictures, not the report
                    ctx["warnings"].append(f"thumbnails unavailable for {job['name']}: {str(exc)[:200]}")
                    break
                cells.append(r.h("div", {"class": "pq-thumb-row"},
                                 r.h("p", {"class": "rp-note"},
                                     f"#{rank}: output picture {picture}, {METRIC_LABEL[metric]} {seg['min']:.2f}"),
                                 r.h("div", {"class": "pq-thumb-pair"},
                                     r.h("figure", None, r.image(ref_jpeg, "image/jpeg", f"Reference picture for #{rank}"),
                                         r.h("figcaption", None, "Reference")),
                                     r.h("figure", None, r.image(out_jpeg, "image/jpeg", f"Output picture {picture}"),
                                         r.h("figcaption", None, "Output")))))
            body.extend(cells)
        out.append(r.section(job["name"], *body, level=3))
    return out


def _thresholds(model, template, section, ctx) -> list[Any]:
    metric, passed, warn = section["metric"], section["pass"], section["warn"]
    rows = []
    for job in model["jobs"]:
        mean = _stat(job, metric, "mean")
        status = _status(mean, passed, warn)
        rows.append({"encode": job["name"], "reference": job["reference"]["name"],
                     "mean": r.Cell(mean, status), "p5": _stat(job, metric, "p5"),
                     "below": _below(job, metric, warn),
                     "result": r.Cell({"ok": "Pass", "warn": "Warning", "bad": "Fail"}.get(status, "Not measured"),
                                      status)})
    label = METRIC_LABEL[metric]
    table = r.Table("Thresholds", [r.Column("encode", "Encode"), r.Column("reference", "Reference"),
                                   _metric_column("mean", metric, f"{label} mean"),
                                   _metric_column("p5", metric, f"{label} 5th pct"),
                                   r.Column("below", f"Pictures below {warn:g}", "pct", 1),
                                   r.Column("result", "Result")], rows,
                    note=f"Pass: mean >= {passed:g}; warning: mean >= {warn:g}; fail below.")
    return [r.table(table, ctx["tz"])]


def _alignment(model, template, section, ctx) -> list[Any]:
    out = []
    for job in model["jobs"]:
        a = job["alignment"]
        pairs = [("Offset", f"{a['offset_s']:+.3f} s" if isinstance(a.get("offset_s"), (int, float)) else "–"),
                 ("Manual offset", "yes" if a.get("manual") else "no"),
                 ("Picture steps (reference/output)", f"{a.get('ref_step', '–')}/{a.get('dis_step', '–')}"),
                 ("Similarity", f"{a['similarity']:.3f}" if isinstance(a.get("similarity"), (int, float)) else "–"),
                 ("Confidence", str(a.get("confidence") or "–")),
                 ("Pictures scored", f"{job['pictures']:,}"),
                 ("Low-confidence pairs", str(a.get("low_pairs", 0))),
                 ("Outside the reference", str(a.get("outside_reference", 0)))]
        body = [r.table(r.kv_table(f"Alignment {job['index']}", pairs), ctx["tz"])]
        if section["warnings"]:
            body.append(r.notes(job["warnings"], "Warnings"))
        events = a.get("events") or []
        if section["sync_events"]:
            if events:
                body.append(r.table(r.Table(f"Events {job['index']}", [
                    r.Column("time", "Output time", "float", 3, unit="s"), r.Column("picture", "Output picture", "int"),
                    r.Column("kind", "Kind"), r.Column("frames", "Pictures", "int"), r.Column("text", "Description")],
                    [{"time": e.get("time"), "picture": e.get("output_frame"), "kind": e.get("kind"),
                      "frames": e.get("frames"), "text": e.get("text")} for e in events], title="Sync events"),
                    ctx["tz"], max_rows=100))
            else:
                body.append(r.paragraph("No sync events: the output follows the reference picture for picture."))
        out.append(r.section(job["name"], *body, level=3))
    return out


def _method(model, template, section, ctx) -> list[Any]:
    job = model["jobs"][0]
    compare = job["compare"]
    pairs = [("VMAF model", ", ".join(m for m in model["models"] if m)),
             ("Scoring size", f"{compare.get('width')}x{compare.get('height')} {compare.get('pix_fmt', '')}"),
             ("Reference filters", job["reference"]["side"].get("filters") or ""),
             ("Output filters", job["side"].get("filters") or ""),
             ("libvmaf", compare.get("vmaf_filter") or "")]
    defs = [("VMAF", "Video Multi-Method Assessment Fusion, 0-100, trained on viewing at the model's distance."),
            ("VMAF NEG", "VMAF without gain from enhancement (sharpening/contrast), shown when measured."),
            ("PSNR", "Peak signal-to-noise ratio per plane, in dB."),
            ("SSIM / MS-SSIM", "Structural similarity (single and multi-scale), 0-1."),
            ("Harmonic mean", "Pools VMAF so that low pictures weigh more than in the plain mean."),
            ("Pictures", "Output pictures after deinterlacing: field rate for interlaced inputs."),
            ("Bitrate", "Output file size divided by output duration (all streams)."),
            ("Alignment", "Output pictures are paired with reference pictures by content (framealign v2); "
                          "missing or repeated pictures are re-synchronised and listed as events.")]
    services = list(dict.fromkeys(f"{side} {mpts.label(sel)} of {file}" for j in model["jobs"]
                                  for side, sel, file in (("reference", j["reference"]["side"].get("selection"),
                                                           j["reference"]["file"]),
                                                          ("output", j["side"].get("selection"), j["file"])) if sel))
    if services:
        pairs.append(("Services compared", "; ".join(services)))
        defs = [(term, text + (" For a service of a multi-program stream: the bytes of that service's PIDs divided by "
                               "the file duration." if term == "Bitrate" else "")) for term, text in defs]
    return [r.table(r.kv_table("Method", pairs, value_label="Setting"), ctx["tz"]), r.definitions(defs)]


RENDERERS = {"cover": _cover, "metadata": _metadata, "summary_table": _summary, "rate_quality": _rate_quality,
             "per_frame": _per_frame, "distribution": _distribution, "worst_segments": _worst,
             "thresholds": _thresholds, "alignment": _alignment, "method": _method}

EXTRA_CSS = (".pq-thumb-pair{display:flex;gap:8px;flex-wrap:wrap}.pq-thumb-pair figure{margin:0;flex:1 1 45%}"
             ".pq-thumb-pair img{width:100%;height:auto}.pq-thumb-pair figcaption{font-size:11px}"
             ".pq-thumb-row{break-inside:avoid;page-break-inside:avoid;margin:6px 0 12px}")


def render_html(model: dict[str, Any], template: dict[str, Any], *, title: str, notes: str = "", created: float,
                tz: Any = "UTC", thumbnails: Callable[[dict, dict, int], tuple[bytes, bytes]] | None = None,
                progress: Callable[[float, str], None] | None = None, warnings: list[str] | None = None,
                instance: str = "StreamInsight") -> str:
    """The report page. `thumbnails(job_doc, result, output_picture) -> (ref_jpeg, out_jpeg)` or None."""
    ctx = {"title": title, "notes": notes, "created": created, "tz": tz, "thumbnails": thumbnails,
           "warnings": warnings if warnings is not None else []}
    body: list[Any] = []
    total = len(template["sections"])
    for number, section in enumerate(template["sections"]):
        label = SECTIONS[section["type"]][0]
        if progress:
            progress(number / max(total, 1), label)
        parts = RENDERERS[section["type"]](model, template, section, ctx)
        heading = "" if section["type"] == "cover" else label
        if section["type"] in ("per_frame", "distribution", "worst_segments", "thresholds", "rate_quality") \
                and section.get("metric"):
            heading = f"{label}: {METRIC_LABEL[section['metric']]}"
        body.append(r.section(heading, *parts, page_break=number > 0 and section["type"] not in ("thresholds",),
                              id=f"s{number + 1}-{section['type'].replace('_', '-')}"))
    if not any(s["type"] == "cover" for s in template["sections"]):
        body.insert(0, r.title_block(title, "Picture quality report",
                                     [("Created", r.fmt_datetime(created, tz)), ("Comparisons", str(len(model["jobs"])))]))
    if ctx["warnings"]:
        body.append(r.notes(list(dict.fromkeys(ctx["warnings"])), "Report notes"))
    page = r.document(title, *body, paper=template["paper"], orientation=template["orientation"],
                      header_right=r.fmt_datetime(created, tz, seconds=False), footer_left=f"{instance} picture quality")
    return page.replace("</style>", EXTRA_CSS + "</style>", 1)


# ---------------------------------------------------------------- outputs

def data_tables(model: dict[str, Any], template: dict[str, Any]) -> tuple[r.Table, r.Table, list[r.Table]]:
    summary = next((s for s in template["sections"] if s["type"] == "summary_table"), SECTIONS["summary_table"][1])
    meta = next((s for s in template["sections"] if s["type"] == "metadata"), {"fields": list(METADATA_FIELDS)})
    return (summary_table(model, template["metrics"], summary["stats"], summary.get("sort", ""),
                          summary.get("delta_to_best", False)),
            metadata_table(model, meta["fields"]), [frames_table(job) for job in model["jobs"]])


def add_xlsx_chart(data: bytes, model: dict[str, Any], metric: str, max_series: int = 8,
                   max_rows: int = 100_000) -> bytes:
    """A native scatter-with-lines chart of `metric` per picture over output time on a `Chart` sheet (openpyxl)."""
    import openpyxl
    from openpyxl.chart import Reference, ScatterChart, Series
    from openpyxl.chart.series import SeriesLabel

    wb = openpyxl.load_workbook(io.BytesIO(data))
    chart = ScatterChart()
    chart.title = f"{METRIC_LABEL[metric]} per picture"
    chart.style = 13
    chart.x_axis.title = "Output time (s)"
    chart.y_axis.title = METRIC_LABEL[metric]
    chart.height, chart.width = 12, 26
    added = 0
    frames_sheets = [ws for ws in wb.worksheets if ws.title.startswith("Frames ")]
    for job, ws in zip(model["jobs"], frames_sheets):
        headers = [c.value for c in ws[1]]
        metric_head = dict((k, label) for k, label, _, _ in FRAME_COLUMNS).get(metric)
        if metric_head not in headers or "output_time_s" not in headers or ws.max_row < 3 or ws.max_row > max_rows:
            continue
        x_col, y_col = headers.index("output_time_s") + 1, headers.index(metric_head) + 1
        xs = Reference(ws, min_col=x_col, min_row=2, max_row=ws.max_row)
        ys = Reference(ws, min_col=y_col, min_row=1, max_row=ws.max_row)
        series = Series(ys, xs, title_from_data=True)
        series.marker.symbol = "none"
        series.smooth = False
        series.tx = SeriesLabel(v=clean_text(job["name"])[:120])
        chart.series.append(series)
        added += 1
        if added == max_series:
            break
    if not added:
        return data
    sheet = wb.create_sheet("Chart", 1)
    sheet.add_chart(chart, "A1")
    out = io.BytesIO()
    wb.save(out)
    return out.getvalue()


def generate(model: dict[str, Any], template: dict[str, Any], formats: Sequence[str], *, title: str, notes: str = "",
             created: float | None = None, tz: Any = "UTC",
             thumbnails: Callable[[dict, dict, int], tuple[bytes, bytes]] | None = None,
             progress: Callable[[float, str], None] | None = None) -> tuple[list[r.Output], dict[str, str], list[str]]:
    """Render the requested formats: (outputs in request order, {format: reason} unavailable, warnings)."""
    created = time.time() if created is None else created
    warnings: list[str] = []
    step = (lambda f, label: progress(f, label)) if progress else (lambda f, label: None)
    html = ""
    if any(f in ("html", "pdf") for f in formats):
        html = render_html(model, template, title=title, notes=notes, created=created, tz=tz, thumbnails=thumbnails,
                           progress=lambda f, label: step(f * 0.8, label), warnings=warnings)
    step(0.8, "Tables")
    tables: list[r.Table] = []
    summary, meta, frames = data_tables(model, template)
    period = local_dt(created, tz).strftime("%Y-%m-%d")
    outputs, unavailable = [], {}
    for fmt in dict.fromkeys(formats):
        if fmt == "pdf":
            step(0.85, "PDF")
        if fmt == "csv":
            tables = [r.Table("summary", summary.columns, summary.materialised())]
            tables += [r.Table(f"frames-{job['index']}-{r.slug(job['name'], 40)}", t.columns, t.rows)
                       for job, t in zip(model["jobs"], [frames_table(j) for j in model["jobs"]])]
        elif fmt == "xlsx":
            tables = [summary, meta, *frames]
        else:
            tables = [summary]
        result = r.build_outputs([fmt], html=html, tables=tables, kind="pq-report", name=title, period=period, tz=tz,
                                 zone_label=str(tz or "UTC"))
        unavailable.update(result.unavailable)
        for out in result.outputs:
            if out.format == "xlsx":
                out = r.Output(out.format, out.filename, out.mime, add_xlsx_chart(out.data, model, template["metrics"][0]))
            outputs.append(out)
    step(1.0, "")
    return outputs, unavailable, list(dict.fromkeys(warnings))


def dumps(data: Any) -> str:
    return json.dumps(data, separators=(",", ":"), default=str)
