"""Full-reference picture quality of encodes against their source: VMAF (and NEG), PSNR, SSIM, MS-SSIM.

Method: interlaced pictures are deinterlaced with bwdif at field rate; the comparison runs at the lower frame
rate (the other must be an integer multiple, its decimation phase is chosen from content); both sides are scaled
with bicubic to the display resolution of the VMAF viewing model in limited range; frames are paired by content
(global offset, then tracking so frames lost or repeated in a capture re-synchronise); libvmaf scores every pair.
"""
from __future__ import annotations

import json
import os
import queue
import re
import subprocess
import tempfile
import threading
import time
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import framealign, media, mpts
from .pq_jobs import MAX_SECONDS, MODELS, probe

METRICS = {"vmaf": "vmaf", "vmaf_neg": "vmaf_neg", "psnr_y": "psnr_y", "psnr_cb": "psnr_cb",
           "psnr_cr": "psnr_cr", "ssim": "float_ssim", "ms_ssim": "float_ms_ssim"}
FP_W, FP_H = 48, 27
REF_BUFFER_BYTES = 384 << 20
PROGRESS_INTERVAL_S = 2.0   # cycle 28 D: scoring progress is published at most this often
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
# Matrices that the colorspace filter converts between; 601 variants share one matrix.
MATRIX_GROUP = {"bt709": "bt709", "smpte170m": "601", "bt470bg": "601", "bt2020nc": "bt2020", "bt2020c": "bt2020"}
MATRIX_FILTER = {"bt709": "bt709", "601": "smpte170m", "bt2020": "bt2020"}
# Intra/uncompressed formats whose files may carry no interlace flag; bitstream codecs signal it per picture.
INTRA_CODECS = {"prores", "dnxhd", "v210", "v410", "r210", "rawvideo", "ffv1", "jpeg2000", "mjpeg", "cfhd", "dvvideo"}


def scan_type(path: Path, stream: dict[str, Any], override: str, map_spec: str | None = None) -> dict[str, Any]:
    """Scan and field order from the decoded pictures' flags, cross-checked with picture analysis (idet).

    Container field-order tags are often wrong (MOV/MXF), and idet can mistake aliasing for combing, so the
    per-picture flags decide; idet only overrides "progressive" flags of intra/uncompressed formats, which
    some tools write without interlace information.
    """
    if override == "progressive":
        return {"interlaced": False, "parity": "auto", "source": "set by user"}
    if override in ("tff", "bff"):
        return {"interlaced": True, "parity": override, "source": "set by user"}
    # showinfo before idet: idet rewrites the frame flags with its own verdict.
    result = subprocess.run(media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-i", str(path),
                                        "-map", map_spec or f"0:{stream['index']}", "-an", "-sn", "-dn", "-vf", "showinfo,idet",
                                        "-frames:v", "500", "-f", "null", "-"]),
                            capture_output=True, text=True, timeout=600)
    match = re.findall(r"Multi frame detection: TFF:\s*(\d+) BFF:\s*(\d+) Progressive:\s*(\d+)", result.stderr)
    flags = re.findall(r"showinfo.* i:([TBP])", result.stderr)
    tff, bff, progressive = map(int, match[-1]) if match else (0, 0, 0)
    decided = tff + bff + progressive
    analysis = f"idet over {len(flags) or 500} pictures: TFF {tff}, BFF {bff}, progressive {progressive}"
    top, bottom, plain = flags.count("T"), flags.count("B"), flags.count("P")
    if top + bottom > plain:
        return {"interlaced": True, "parity": "tff" if top >= bottom else "bff",
                "source": f"decoded picture flags ({top} top first, {bottom} bottom first; {analysis})"}
    combed = decided >= 100 and tff + bff >= .8 * decided
    if plain and not (combed and stream.get("codec") in INTRA_CODECS):
        return {"interlaced": False, "parity": "auto", "source": f"decoded picture flags: progressive ({analysis})"}
    if combed or (decided >= 50 and max(tff, bff, progressive) >= .6 * decided):
        interlaced = tff + bff > progressive
        return {"interlaced": interlaced, "parity": ("tff" if tff >= bff else "bff") if interlaced else "auto",
                "source": f"picture analysis, {'flags say progressive but pictures are combed: ' if plain else ''}{analysis}"}
    order = stream["field_order"]
    if order in ("tt", "bt", "bb", "tb"):
        return {"interlaced": True, "parity": "tff" if order[1] == "t" else "bff", "source": f"stream field order {order}"}
    if order == "progressive":
        return {"interlaced": False, "parity": "auto", "source": "stream field order progressive"}
    raise ValueError(f"cannot determine the scan type of {path.name}; set it manually")


def _matrix(stream: dict[str, Any]) -> str | None:
    return MATRIX_GROUP.get(stream.get("color_space") or "")


def _filters(side: dict[str, Any], compare: dict[str, Any] | None) -> str:
    chain = [f"bwdif=mode=send_field:parity={side['parity']}:deint=all"] if side["interlaced"] else []
    if compare is None:
        return ",".join(chain + ["showinfo", "crop=iw*.9:ih*.8:iw*.05:ih*.1", f"scale={FP_W}:{FP_H}:flags=area",
                                 "format=gray"])
    if side.get("convert_matrix"):
        chain.append(f"colorspace=all={MATRIX_FILTER[compare['matrix']]}:iall={MATRIX_FILTER[side['matrix']]}:fast=0")
    in_range = {"pc": "full", "tv": "limited"}.get(side.get("color_range") or "", "auto")
    chain += [f"scale={compare['width']}:{compare['height']}:flags=bicubic:in_range={in_range}:out_range=limited",
              f"format={compare['pix_fmt']}", "setsar=1"]
    return ",".join(chain)


def _decoder(side: dict[str, Any], compare: dict[str, Any] | None, loglevel: str = "error") -> list[str]:
    # Same picture sequence as the signatures (-copyts, no -t): the duration limit is applied there, and the
    # decoders are stopped after the last pair.
    return media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", loglevel,
                       "-threads", str(media.DECODE_THREADS), "-copyts", "-i", side["path"],
                       "-map", side.get("map") or f"0:{side['index']}", "-an", "-sn", "-dn", "-vf", _filters(side, compare),
                       "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"])


def _expected_pictures(side: dict[str, Any]) -> float:
    """Pictures the signature decode is expected to produce (0 when the duration is unknown)."""
    expected = (side.get("duration") or 0) * (side.get("fps") or 25) * (2 if side["interlaced"] else 1)
    return min(expected, side["max_seconds"] * (side.get("fps") or 25) * (2 if side["interlaced"] else 1))


def signatures(side: dict[str, Any], progress: Callable[[float], None],
               cache_dir: Path | None = None) -> framealign.Signatures:
    """Grey signatures of every decoded picture as scored (field rate for interlaced sources), cached per file."""
    expected = _expected_pictures(side)
    return framealign.signatures(Path(side["path"]), int(side["index"]), mode="pq", scan=side,
                                 max_seconds=side["max_seconds"], cache_dir=cache_dir, progress=progress,
                                 expected=expected or None, map_spec=side.get("map"))


def fingerprints(side: dict[str, Any], progress: Callable[[float], None]) -> tuple[np.ndarray, np.ndarray]:
    """Compatibility: (pictures, timestamps) of the shared signatures (pictures flattened per row)."""
    sig = signatures(side, progress)
    return sig.frames.reshape(len(sig), -1), sig.pts


def picture_rate(times: np.ndarray) -> float:
    return framealign.picture_rate(times)


def _signature(side: dict[str, Any]) -> framealign.Signatures:
    if isinstance(side.get("sig"), framealign.Signatures):
        return side["sig"]
    frames = np.asarray(side["fp"])
    if frames.ndim == 3:
        height, width = frames.shape[1:]
    else:
        width, height = FP_W, FP_H
    return framealign.Signatures.from_frames(frames, width, height, side["times"])


def align(ref: dict[str, Any], dis: dict[str, Any], manual_offset_s: float | None,
          anchors: list[tuple[int, int]] | None = None, allow_rate_conversion: bool = False) -> dict[str, Any]:
    """Comparison grid and frame pairs in native (post-deinterlace) picture indices (framealign v2)."""
    found = framealign.align(_signature(ref), _signature(dis), manual_offset_s=manual_offset_s, anchors=anchors,
                             allow_rate_conversion=allow_rate_conversion)
    result = found.to_json()
    result["pair_similarity"] = found.pair_similarity
    result["pair_low"] = found.pair_low
    return result


def _escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace(":", "\\:").replace("'", "\\'")


def _vmaf_filter(model: dict[str, Any], threads: int, log: Path, extended: bool = False) -> str:
    # Model options sit inside a filter option inside a filtergraph: two escaping levels, so "\\:".
    sep = "\\\\:"
    main = f"version={model['version']}{sep}name=vmaf" + (f"{sep}enable_transform=true" if model.get("transform") else "")
    models = main + (f"|version={model['neg']}{sep}name=vmaf_neg" if extended else "")
    # MS-SSIM and the NEG model cost about 5x the scoring time (measured on this class of server), so opt-in.
    features = "name=psnr|name=float_ssim" + ("|name=float_ms_ssim" if extended else "")
    return (f"[0:v][1:v]libvmaf=model={models}:feature={features}:n_threads={threads}"
            f":log_fmt=json:log_path={_escape(str(log))}")


def measure(ref: dict[str, Any], dis: dict[str, Any], pairs: list[tuple[int, int]], compare: dict[str, Any],
            model: dict[str, Any], threads: int, work: Path, progress: Callable[[float], None],
            extended: bool = False, report: Callable[[str, int, int], None] | None = None) -> dict[str, list]:
    """Decode both sides at the comparison size and stream the aligned pairs into libvmaf through FIFOs."""
    width, height, pix = compare["width"], compare["height"], compare["pix_fmt"]
    frame_bytes = width * height * 3 // 2 * (2 if pix.endswith("le") else 1)
    log = work / "libvmaf.json"
    fifo_dis, fifo_ref = work / "output.fifo", work / "reference.fifo"
    os.mkfifo(fifo_dis)
    os.mkfifo(fifo_ref)
    raw = ["-f", "rawvideo", "-pix_fmt", pix, "-s", f"{width}x{height}", "-framerate", f"{compare['rate']:.6f}"]
    logs = {name: open(work / f"{name}.log", "w+b") for name in ("scorer", "reference", "output")}

    def tail(name: str) -> str:
        logs[name].flush()
        return (work / f"{name}.log").read_bytes().decode(errors="replace").strip()[-300:]

    scorer = subprocess.Popen(media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error",
                                          *raw, "-i", str(fifo_dis), *raw, "-i", str(fifo_ref),
                                          "-lavfi", _vmaf_filter(model, threads, log, extended), "-f", "null", "-"]),
                              stdout=subprocess.DEVNULL, stderr=logs["scorer"])
    # Lossy captures make decoders log continuously; files, not pipes, so a full pipe can never stall them.
    decoders = {name: subprocess.Popen(_decoder(side, compare), stdout=subprocess.PIPE, stderr=logs[name],
                                       bufsize=frame_bytes * 2)
                for name, side in (("reference", ref), ("output", dis))}
    failed = threading.Event()
    queues = {"output": queue.Queue(6), "reference": queue.Queue(6)}

    def write(path: Path, items: queue.Queue) -> None:
        try:
            with open(path, "wb", buffering=0) as handle:
                while (item := items.get()) is not None:
                    handle.write(item)
        except OSError:
            failed.set()

    writers = [threading.Thread(target=write, args=(fifo_dis, queues["output"]), daemon=True),
               threading.Thread(target=write, args=(fifo_ref, queues["reference"]), daemon=True)]
    for writer in writers:
        writer.start()

    def put(name: str, item: bytes | None) -> None:
        while True:
            if failed.is_set() or scorer.poll() is not None:
                raise ValueError("the libvmaf scorer stopped: " + tail("scorer"))
            try:
                queues[name].put(item, timeout=1)
                return
            except queue.Full:
                continue

    def read(name: str) -> bytes:
        data = decoders[name].stdout.read(frame_bytes)
        if len(data) != frame_bytes:
            decoders[name].wait(5)
            raise ValueError(f"the {name} decoder ended early, so pictures would be mis-paired. {tail(name)}")
        return data

    cache: OrderedDict[int, bytes] = OrderedDict()
    limit = max(4, REF_BUFFER_BYTES // frame_bytes)
    ref_read = dis_read = -1
    dis_frame = b""
    last_report = 0.0
    try:
        for number, (ref_index, dis_index) in enumerate(pairs):
            while dis_read < dis_index:
                dis_frame = read("output")
                dis_read += 1
            while ref_read < ref_index:
                cache[ref_read + 1] = read("reference")
                ref_read += 1
                while len(cache) > limit:
                    cache.popitem(last=False)
            put("output", dis_frame)
            put("reference", cache[ref_index])
            now = time.monotonic()
            if number == 0 or now - last_report >= PROGRESS_INTERVAL_S:  # cycle 28 D: by time, not every 25 pairs
                last_report = now
                progress(number / len(pairs))
                if report:
                    report("score", number, len(pairs))
        if report:
            report("finalize", len(pairs), len(pairs))
        put("output", None)
        put("reference", None)
        for writer in writers:
            writer.join()
        scorer.wait()
        if scorer.returncode:
            raise ValueError("libvmaf failed: " + tail("scorer"))
    finally:
        for process in decoders.values():
            process.kill()
            process.wait()
        if scorer.poll() is None:
            scorer.kill()
            scorer.wait()
        for writer in writers:
            if writer.is_alive():
                try:  # unblock a writer stuck on a FIFO nobody reads any more
                    os.close(os.open(fifo_dis if writer is writers[0] else fifo_ref, os.O_RDONLY | os.O_NONBLOCK))
                except OSError:
                    pass
        for handle in logs.values():
            handle.close()
    frames = json.loads(log.read_text())["frames"]
    if len(frames) != len(pairs):
        raise ValueError(f"libvmaf scored {len(frames)} pictures for {len(pairs)} pairs")
    names = {name: key for name, key in METRICS.items() if key in frames[0]["metrics"]} if frames else {}
    return {name: [round(float(frame["metrics"][key]), 5) for frame in frames] for name, key in names.items()}


def summary(values: list[float], harmonic: bool = False) -> dict[str, float]:
    data = np.asarray(values, dtype=np.float64)
    data = data[np.isfinite(data)]
    if not len(data):
        return {}
    result = {"mean": float(data.mean()), "min": float(data.min()), "max": float(data.max()),
              "p1": float(np.percentile(data, 1)), "p5": float(np.percentile(data, 5)),
              "median": float(np.median(data)), "std": float(data.std())}
    if harmonic:
        result["harmonic_mean"] = float(len(data) / np.sum(1 / (1 + np.maximum(data, 0))) - 1)
    return {key: round(value, 4) for key, value in result.items()}


def _side(spec: dict[str, Any], label: str) -> dict[str, Any]:
    path = Path(spec["path"])
    info = probe(path)
    stream = next((s for s in info["streams"] if s["index"] == int(spec["stream"])), None)
    if stream is None:
        raise ValueError(f"{label} {path.name} has no video stream #{spec['stream']}")
    selection = spec.get("selection") if isinstance(spec.get("selection"), dict) else None
    ts = mpts.is_ts(info["format"])
    side_map = mpts.map_spec({**stream, "selection": selection}, ts) if selection else None
    scan = scan_type(path, stream, spec.get("scan", "auto"), map_spec=side_map)
    side = {**stream, **scan, "path": str(path), "name": path.name, "duration": info["duration"],
            "format": info["format"], "label": label, "matrix": _matrix(stream),
            "max_seconds": float(spec.get("max_seconds", MAX_SECONDS))}
    if selection:
        side["selection"] = selection
        side["map"] = side_map
        side["mpts"] = bool(info.get("mpts"))
        side["program_pids"] = next((p["pids"] for p in info.get("programs", [])
                                     if p["service_id"] == selection.get("service_id")), None)
    return side


def compare_settings(ref: dict[str, Any], dis: dict[str, Any], model: dict[str, Any]) -> tuple[dict[str, Any], list[str]]:
    warnings = []
    if abs(ref["dar"] - dis["dar"]) > .015 * ref["dar"]:
        raise ValueError(f"display aspect ratios differ (reference {ref['dar']:.3f}, output {dis['dar']:.3f}): "
                         "letterboxed, pillarboxed or cropped outputs cannot be compared picture-to-picture")
    hdr_ref, hdr_dis = ref.get("color_transfer") in HDR_TRANSFERS, dis.get("color_transfer") in HDR_TRANSFERS
    if hdr_ref != hdr_dis:
        raise ValueError("one side is HDR and the other SDR: the scores would measure the tone mapping, "
                         "for which VMAF/PSNR/SSIM have no standard; compare outputs with the same dynamic range")
    if hdr_ref:
        warnings.append("HDR content: the VMAF models are trained on SDR viewing; treat VMAF as indicative, "
                        "PSNR and SSIM are computed on the PQ/HLG code values")
    display_w, display_h = model["size"]
    height = display_h
    width = round(height * ref["dar"] / 2) * 2
    if width > display_w:
        width, height = display_w, round(display_w / ref["dar"] / 2) * 2
    depth = 10 if max(ref["bit_depth"], dis["bit_depth"]) > 8 else 8
    compare = {"width": width, "height": height, "pix_fmt": "yuv420p10le" if depth > 8 else "yuv420p",
               "bit_depth": depth, "matrix": ref["matrix"]}
    # Scaling tools keep the source's YUV values without retagging, so only convert explicit, differing tags.
    dis["convert_matrix"] = bool(ref["matrix"] and dis["matrix"] and dis["matrix"] != ref["matrix"])
    if dis["convert_matrix"]:
        warnings.append(f"colour matrix converted from {dis['matrix']} (output) to {ref['matrix']} (reference)")
    elif not (ref["matrix"] and dis["matrix"]):
        missing = " and ".join(side["label"] for side in (ref, dis) if not side["matrix"])
        warnings.append(f"no colour matrix tag on the {missing}: both are compared as coded, without conversion")
    if dis["width"] * dis["height"] > ref["width"] * ref["height"] * 1.01:
        warnings.append("the output has more pixels than the reference: it is an upscale, scores cannot exceed "
                        "the reference's own detail")
    return compare, warnings


def side_bitrates(side: dict[str, Any]) -> dict[str, Any]:
    """Selected program's bitrate (all its PIDs) and its video PID alone, in kbit/s over the file's duration."""
    selection = side["selection"]
    pids = set(side.get("program_pids") or ())
    for key in ("pmt_pid", "pcr_pid"):
        if type(selection.get(key)) is int:
            pids.add(selection[key])
    if type(selection.get("video_pid")) is int:
        pids.add(selection["video_pid"])
    duration = side.get("duration")
    if not duration or not pids:
        return {}
    sizes = mpts.pid_bytes(Path(side["path"]), pids)
    rate = lambda total: round(total * 8 / duration / 1000, 3)
    result = {"program_bitrate_kbps": rate(sum(sizes.values()))}
    if type(selection.get("video_pid")) is int:
        result["video_bitrate_kbps"] = rate(sizes[selection["video_pid"]])
    return result


def run(params: dict[str, Any], progress: Callable[[float], None]) -> dict[str, Any]:
    model = MODELS[params["model"]]
    threads = int(params.get("threads") or max(2, min(8, (os.cpu_count() or 2) // 3)))
    extended = bool(params.get("extended"))
    ref = _side({**params["reference"], "max_seconds": MAX_SECONDS}, "reference")
    dis = _side({**params["output"], "max_seconds": params.get("max_duration_s", MAX_SECONDS)}, "output")
    compare, warnings = compare_settings(ref, dis, model)
    cache_dir = Path(params["cache_dir"]) if params.get("cache_dir") else None
    # cycle 28 B: the worker's progress callable may carry .detail(stage, done, total); plain callables still work
    detail = getattr(progress, "detail", None) or (lambda stage, done, total: None)

    def decoding(stage: str, side: dict[str, Any], base: float, span: float) -> Callable[[float], None]:
        total = int(_expected_pictures(side))
        detail(stage, 0, total)

        def update(v: float) -> None:
            detail(stage, int(min(max(v, 0.0), 1.0) * total), total)
            progress(base + v * span)
        return update

    ref["sig"] = signatures(ref, decoding("signatures_reference", ref, 0, .25), cache_dir)
    dis["sig"] = signatures(dis, decoding("signatures_output", dis, .25, .15), cache_dir)
    ref["times"], dis["times"] = ref["sig"].times, dis["sig"].times
    ref["rate"], dis["rate"] = ref["sig"].rate, dis["sig"].rate
    anchors = [(int(a["output_frame"]), int(a["reference_frame"])) for a in params.get("anchors") or []]
    detail("align", 0, 0)
    alignment = align(ref, dis, params.get("manual_offset_s"), anchors or None,
                      bool(params.get("allow_rate_conversion")))
    compare["rate"] = alignment["rate"]
    progress(.45)
    similarity = dict(zip(alignment["dis_frames"], alignment.pop("pair_similarity")))
    alignment.pop("pair_low")
    pairs = list(zip(alignment.pop("ref_frames"), alignment.pop("dis_frames")))
    if len(pairs) < 10:
        raise ValueError("fewer than 10 output pictures overlap the reference")
    limit = max(4, REF_BUFFER_BYTES // (compare["width"] * compare["height"] * 3))
    furthest, kept, dropped = -1, [], 0
    for ref_index, dis_index in pairs:
        if ref_index < furthest - limit:
            dropped += 1  # an output repeat reaching further back than the decoded-picture buffer
            continue
        furthest = max(furthest, ref_index)
        kept.append((ref_index, dis_index))
    if dropped:
        warnings.append(f"{dropped} output picture(s) repeat content too far back to pair and were not scored")
    if alignment["outside_reference"]:
        warnings.append(f"{alignment['outside_reference']} output picture(s) lie outside the reference and were not scored")
    registration = alignment.get("registration") or {}
    if registration.get("applied"):
        warnings.append(f"the output looks like a {registration['scale'] * 100:.0f} % crop of the reference; "
                        "pictures are compared uncropped, so scores include the crop")
    if alignment.get("rate_conversion"):
        warnings.append("frame-rate conversion: each output picture is paired with the nearest reference picture "
                        "in time, so scores include the judder of the conversion")
    if alignment.get("low_pairs"):
        warnings.append(f"{alignment['low_pairs']} picture pair(s) match with low confidence (similarity < 0.8); "
                        "they are scored and marked in the chart")
    detail("score", 0, len(kept))
    with tempfile.TemporaryDirectory(dir=params.get("work_dir")) as work:
        scores = measure(ref, dis, kept, compare, model, threads, Path(work), lambda v: progress(.45 + v * .55),
                         extended, detail if getattr(progress, "detail", None) else None)
    # Monotonic timelines (PTS resets rebased), absolute pts_time and field numbers per pair.
    dis_times = dis["times"] - dis["times"][0]
    ref_times = ref["times"] - ref["times"][0]

    def coded(sig: framealign.Signatures, picture: int) -> tuple[float, int | None]:
        if sig.fields is None:
            return round(float(sig.pts[picture]), 6), None
        field = int(sig.fields[picture])
        return round(float(sig.pts[picture - field]), 6), field  # the coded frame's own timestamp

    ref_coded = [coded(ref["sig"], r) for r, _ in kept]
    out_coded = [coded(dis["sig"], d) for _, d in kept]
    frames = {"t": [round(float(dis_times[d]), 4) for _, d in kept],
              "ref_t": [round(float(ref_times[r]), 4) for r, _ in kept],
              "output_frame": [d for _, d in kept], "reference_frame": [r for r, _ in kept],
              "similarity": [similarity.get(d) for _, d in kept],
              "ref_pts": [p for p, _ in ref_coded], "out_pts": [p for p, _ in out_coded],
              "ref_field": [f for _, f in ref_coded], "out_field": [f for _, f in out_coded], **scores}
    def describe(side: dict[str, Any]) -> dict[str, Any]:
        described = describe_base(side)
        if side.get("selection"):
            described["selection"] = side["selection"]
            if side.get("mpts"):
                described.update(side_bitrates(side))
        return described

    describe_base = lambda side: {key: side.get(key) for key in (
        "name", "path", "index", "codec", "profile", "width", "height", "sar", "dar", "pix_fmt", "bit_depth",
        "field_order", "interlaced", "parity", "source", "color_range", "color_space", "color_transfer",
        "color_primaries", "matrix", "duration", "format")} | {"rate": round(side["rate"], 4),
                                                                "pictures": int(len(side["times"])),
                                                                "filters": _filters(side, compare)}
    for side in (ref, dis):
        choice = (side.get("selection") or {}).get("video_choice")
        if choice:
            warnings.append(f"the {side['label']} service {side['selection']['service_id']} has several video "
                            f"streams ({choice}); video PID {side['selection']['video_pid']} was used")
    progress(1)
    return {
        "version": 1, "model": params["model"], "model_label": model["label"],
        "reference": describe(ref), "output": describe(dis),
        "compare": {**compare, "frames": len(kept), "threads": threads, "extended": extended,
                    "vmaf_filter": _vmaf_filter(model, threads, Path("libvmaf.json"), extended)},
        "alignment": alignment, "warnings": warnings,
        "summary": {name: summary(values, harmonic=name.startswith("vmaf")) for name, values in scores.items()},
        "frames": frames,
    }
