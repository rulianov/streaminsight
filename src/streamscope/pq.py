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
from collections import OrderedDict
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import media
from .pq_jobs import MAX_SECONDS, MODELS, probe

METRICS = {"vmaf": "vmaf", "vmaf_neg": "vmaf_neg", "psnr_y": "psnr_y", "psnr_cb": "psnr_cb",
           "psnr_cr": "psnr_cr", "ssim": "float_ssim", "ms_ssim": "float_ms_ssim"}
FP_W, FP_H = 48, 27
REF_BUFFER_BYTES = 384 << 20
HDR_TRANSFERS = {"smpte2084", "arib-std-b67"}
# Matrices that the colorspace filter converts between; 601 variants share one matrix.
MATRIX_GROUP = {"bt709": "bt709", "smpte170m": "601", "bt470bg": "601", "bt2020nc": "bt2020", "bt2020c": "bt2020"}
MATRIX_FILTER = {"bt709": "bt709", "601": "smpte170m", "bt2020": "bt2020"}
# Intra/uncompressed formats whose files may carry no interlace flag; bitstream codecs signal it per picture.
INTRA_CODECS = {"prores", "dnxhd", "v210", "v410", "r210", "rawvideo", "ffv1", "jpeg2000", "mjpeg", "cfhd", "dvvideo"}


def scan_type(path: Path, stream: dict[str, Any], override: str) -> dict[str, Any]:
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
                                        "-map", f"0:{stream['index']}", "-an", "-sn", "-dn", "-vf", "showinfo,idet",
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
    return media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", loglevel,
                       "-threads", str(media.DECODE_THREADS), "-t", str(side["max_seconds"]), "-i", side["path"],
                       "-map", f"0:{side['index']}", "-an", "-sn", "-dn", "-vf", _filters(side, compare),
                       "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"])


def fingerprints(side: dict[str, Any], progress: Callable[[float], None]) -> tuple[np.ndarray, np.ndarray]:
    """Small grey thumbnails of every decoded (deinterlaced) picture, with presentation times."""
    process = subprocess.Popen(_decoder(side, None, "info"), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    times: list[float] = []
    tail: list[str] = []

    def read_log() -> None:
        assert process.stderr is not None
        for raw in process.stderr:
            line = raw.decode(errors="replace")
            if "showinfo" in line and "pts_time:" in line:
                match = re.search(r"pts_time:\s*(-?[\d.]+)", line)
                if match:
                    times.append(float(match.group(1)))
            elif line.strip():
                tail[:] = (tail + [line.strip()])[-5:]

    reader = threading.Thread(target=read_log, daemon=True)
    reader.start()
    assert process.stdout is not None
    data = bytearray()
    size = FP_W * FP_H
    expected = (side.get("duration") or 0) * (side.get("fps") or 25) * (2 if side["interlaced"] else 1)
    while chunk := process.stdout.read(size * 256):
        data += chunk
        if expected:
            progress(min(len(data) / size / expected, 1))
    process.wait()
    reader.join()
    if process.returncode or not data:
        raise ValueError(f"cannot decode {Path(side['path']).name}: {tail[-1] if tail else 'no pictures'}")
    frames = np.frombuffer(bytes(data[: len(data) // size * size]), dtype=np.uint8).reshape(-1, size)
    if len(times) != len(frames):
        raise ValueError(f"{Path(side['path']).name}: {len(frames)} pictures but {len(times)} timestamps; "
                         "the decode is not deterministic enough to pair frames")
    return frames, np.asarray(times)


def picture_rate(times: np.ndarray) -> float:
    steps = np.diff(times)
    steps = steps[(steps > 1e-4) & (steps < 1)]
    if len(steps) < 10:
        raise ValueError("not enough pictures to measure the frame rate")
    return float(1 / np.median(steps))


def _unit(rows: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    values = rows.astype(np.float32)
    values -= values.mean(axis=1, keepdims=True)
    norm = np.linalg.norm(values, axis=1, keepdims=True)
    return values / np.maximum(norm, 1), norm[:, 0] > 80


def _pooled(frames: np.ndarray) -> np.ndarray:
    """2x2 average of the 48x27 thumbnails (26 rows used): a compact vector for the exhaustive offset search."""
    grid = frames.reshape(-1, FP_H, FP_W)[:, :26].astype(np.float32)
    return grid.reshape(-1, 13, 2, 24, 2).mean(axis=(2, 4)).reshape(len(frames), -1)


def global_offset(ref: np.ndarray, dis: np.ndarray, fps: float, centre: int | None = None,
                  radius: int | None = None) -> dict[str, Any]:
    """Offset (reference index = output index + lag) that best matches the output inside the reference."""
    a, valid_a = _unit(_pooled(ref))
    b, valid_b = _unit(_pooled(dis))
    anchors = np.arange(0, len(b), max(1, min(round(fps / 4), len(b) // 40)))
    anchors = anchors[valid_b[anchors]]
    if len(anchors) > 2400:
        anchors = anchors[np.linspace(0, len(anchors) - 1, 2400).astype(int)]
    if len(anchors) < 12:
        raise ValueError("the output has too few non-black pictures to align")
    low, high = -(len(b) - 1), len(a) - 1
    total = np.zeros(high - low + 1)
    count = np.zeros(high - low + 1)
    mask = valid_a.astype(np.float32)
    for chunk in np.array_split(anchors, max(1, len(anchors) // 64)):
        similarity = (b[chunk] @ a.T) * mask
        for row, position in zip(similarity, chunk):
            start = -position - low
            total[start:start + len(a)] += row
            count[start:start + len(a)] += mask
    need = max(12, len(anchors) // 2)
    lags = np.arange(low, high + 1)
    allowed = count >= need
    if centre is not None:
        allowed &= np.abs(lags - centre) <= (radius or 0)
    score = np.where(allowed, total / np.maximum(count, 1), -1.0)
    best = int(np.argmax(score))
    if score[best] < 0:
        raise ValueError("the output and the reference do not overlap enough to align")
    far = np.abs(lags - lags[best]) > max(2, round(fps))
    competing = float(score[far].max()) if far.any() else -1.0
    return {"lag": int(lags[best]), "similarity": float(score[best]), "separation": float(score[best] - competing)}


def first_offset(ref: np.ndarray, dis: np.ndarray, fps: float, centre: int | None = None,
                 radius: int | None = None) -> dict[str, Any]:
    """Offset from the first 10 s window that matches reliably: a capture with an outage has two offsets."""
    size = max(round(10 * fps), 1)
    best, error = None, "the output is too short to align"
    for start in range(0, max(len(dis) - round(4 * fps), 1), size):
        last = len(dis) - start < size * 1.5
        part = dis[start:] if last else dis[start:start + size]
        try:
            found = global_offset(ref, part, fps, None if centre is None else centre + start, radius)
        except ValueError as exc:
            error = str(exc)
            if last:
                break
            continue
        found["lag"] -= start
        if best is None or found["similarity"] > best["similarity"]:
            best = found
        if found["similarity"] >= .85 and found["separation"] >= .02:
            return found
        if last:
            break
    if best is None:
        raise ValueError(error)
    return best


def _window_offsets(ref_unit: np.ndarray, ref_valid: np.ndarray, rows_unit: np.ndarray,
                    rows: np.ndarray) -> np.ndarray:
    """Mean similarity of a run of output pictures against every reference position (index = lag - low)."""
    low = -int(rows[-1])
    total = np.zeros(len(ref_unit) + int(rows[-1]) + 1)
    count = np.zeros_like(total)
    mask = ref_valid.astype(np.float32)
    for row, position in zip(rows_unit @ ref_unit.T * mask, rows):
        start = -int(position) - low
        total[start:start + len(ref_unit)] += row
        count[start:start + len(ref_unit)] += mask
    return np.where(count >= len(rows) * .6, total / np.maximum(count, 1), -1.0), low


def track(ref: np.ndarray, dis: np.ndarray, lag: int, fps: float) -> np.ndarray:
    """Per-output-picture lag: follows frames lost or repeated in the output, decided on moving content only."""
    width, step, reach = max(8, round(2 * fps)), max(1, round(fps / 2)), max(2, round(fps))
    lags = np.full(len(dis), lag, dtype=np.int64)
    current, switched_at = lag, 0
    wide: tuple[np.ndarray, np.ndarray, np.ndarray] | None = None
    for start in range(0, len(dis), step):
        rows = np.arange(start, min(start + width, len(dis)))
        b, valid = _unit(dis[rows])
        if valid.sum() < len(rows) * .6 or float(np.mean(np.linalg.norm(np.diff(b, axis=0), axis=1))) < .02:
            continue  # flat or static: every nearby lag looks the same, keep the current one
        scores = {}
        for candidate in range(current - reach, current + reach + 1):
            positions = rows + candidate
            keep = (positions >= 0) & (positions < len(ref)) & valid
            if keep.sum() >= len(rows) * .6:
                a, _ = _unit(ref[positions[keep]])
                scores[candidate] = float(np.mean(np.sum(a * b[keep], axis=1)))
        if max(scores.values(), default=-1.0) < .8 and len(rows) == width:
            # Nothing nearby matches: the output jumped further (an outage in a live capture). Search everywhere.
            if wide is None:
                wide = (*_unit(_pooled(ref)), _unit(_pooled(dis))[0])
            offsets, low = _window_offsets(wide[0], wide[1], wide[2][rows], rows)
            found = int(np.argmax(offsets))
            far = np.abs(np.arange(len(offsets)) - found) > reach
            if offsets[found] >= .85 and offsets[found] - (offsets[far].max() if far.any() else -1) >= .02:
                scores[found + low] = float(offsets[found])
        if not scores:
            continue
        best = max(scores, key=scores.get)
        here = scores.get(current, -1.0)
        # Relative evidence: the current offset must mismatch at least 3x more than the best one.
        if best == current or scores[best] < .8 or (1 - here) < 3 * (1 - scores[best]) + 1e-4:
            continue
        # The switch lies between the last confirmed position and the end of this window: pick the frame
        # that maximises old-lag similarity before it and new-lag similarity after it.
        span = np.arange(switched_at, rows[-1] + 1)
        old = _pair_similarity(ref, dis, span, current)
        new = _pair_similarity(ref, dis, span, best)
        gain = np.concatenate([[0], np.cumsum(old)]) + np.concatenate([np.cumsum(new[::-1])[::-1], [0]])
        cut = int(span[0] + np.argmax(gain))
        lags[cut:] = best
        current, switched_at = best, cut
    return refine(ref, dis, lags)


def refine(ref: np.ndarray, dis: np.ndarray, lags: np.ndarray) -> np.ndarray:
    """Re-check each constant-offset segment over all its pictures: one-frame errors hide in coding noise per window."""
    bounds = [0, *(np.flatnonzero(np.diff(lags)) + 1).tolist(), len(lags)]
    for start, end in zip(bounds, bounds[1:]):
        rows = np.arange(start, end)
        if len(rows) > 900:
            rows = rows[np.linspace(0, len(rows) - 1, 900).astype(int)]
        lag = int(lags[start])
        scores = {candidate: float(np.mean(values[values > -1]))
                  for candidate in range(lag - 2, lag + 3)
                  if ((values := _pair_similarity(ref, dis, rows, candidate)) > -1).sum() >= len(rows) * .6}
        if scores:
            lags[start:end] = max(scores, key=scores.get)
    return lags


def _pair_similarity(ref: np.ndarray, dis: np.ndarray, rows: np.ndarray, lag: int) -> np.ndarray:
    positions = rows + lag
    keep = (positions >= 0) & (positions < len(ref))
    result = np.full(len(rows), -1.0)
    if keep.any():
        a, _ = _unit(ref[positions[keep]])
        b, _ = _unit(dis[rows[keep]])
        result[keep] = np.sum(a * b, axis=1)
    return result


def align(ref: dict[str, Any], dis: dict[str, Any], manual_offset_s: float | None) -> dict[str, Any]:
    """Comparison grid and frame pairs in native (post-deinterlace) picture indices."""
    rate_ref, rate_dis = ref["rate"], dis["rate"]
    rate = min(rate_ref, rate_dis)
    steps = {}
    for name, value in (("reference", rate_ref), ("output", rate_dis)):
        ratio = value / rate
        if abs(ratio - round(ratio)) > .005 * ratio or round(ratio) > 4:
            raise ValueError(
                f"frame rates {rate_ref:.3f} and {rate_dis:.3f} fps (after deinterlacing) are not integer multiples. "
                "Frame-by-frame metrics cannot compare across a frame-rate conversion such as 25 to 29.97 fps or "
                "telecine; compare against a source at the output's rate")
        steps[name] = round(ratio)
    k_ref, k_dis = steps["reference"], steps["output"]
    best = None
    for phase in range(max(k_ref, k_dis)):
        a = ref["fp"][phase::k_ref] if k_ref > 1 else ref["fp"]
        b = dis["fp"][phase::k_dis] if k_dis > 1 else dis["fp"]
        if manual_offset_s is not None:
            found = first_offset(a, b, rate, round(manual_offset_s * rate), max(2, round(rate)))
        else:
            found = first_offset(a, b, rate)
        if best is None or found["similarity"] > best["similarity"]:
            best = {**found, "phase": phase, "a": a, "b": b}
    reliable = best["similarity"] >= .85 and (manual_offset_s is not None or best["separation"] >= .02)
    if not reliable:
        raise ValueError(
            f"automatic alignment is not reliable (match {best['similarity']:.3f}, separation from the next "
            f"candidate {best['separation']:.3f}): the content is static, repetitive or not the same programme. "
            "Check that the output was encoded from this source, or enter the offset manually")
    lags = track(best["a"], best["b"], best["lag"], rate)
    phase = best["phase"]
    out_index = np.arange(len(best["b"]))
    ref_index = out_index + lags
    keep = (ref_index >= 0) & (ref_index < len(best["a"]))
    dis_native = (out_index * k_dis + (phase if k_dis > 1 else 0))[keep]
    ref_native = (ref_index * k_ref + (phase if k_ref > 1 else 0))[keep]
    events = []
    for cut in np.flatnonzero(np.diff(lags)) + 1:
        delta = int(lags[cut] - lags[cut - 1])
        native = int(cut * k_dis + (phase if k_dis > 1 else 0))
        events.append({"output_frame": native, "time": round(float(dis["times"][native] - dis["times"][0]), 3),
                       "frames": abs(delta), "kind": "missing" if delta > 0 else "repeated",
                       "text": f"{abs(delta)} picture(s) {'missing from' if delta > 0 else 'repeated in'} the output"})
    offset = (float(ref["times"][ref_native[0]] - ref["times"][0] - (dis["times"][dis_native[0]] - dis["times"][0]))
              if len(ref_native) else None)
    return {"rate": rate, "ref_step": k_ref, "dis_step": k_dis, "phase": phase,
            "lag": best["lag"], "similarity": round(best["similarity"], 4),
            "separation": round(best["separation"], 4), "manual": manual_offset_s is not None,
            "offset_s": round(offset, 4) if offset is not None else None, "events": events,
            "outside_reference": int((~keep).sum()), "ref_frames": ref_native.tolist(), "dis_frames": dis_native.tolist()}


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
            extended: bool = False) -> dict[str, list]:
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
            if number % 25 == 0:
                progress(number / len(pairs))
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
    scan = scan_type(path, stream, spec.get("scan", "auto"))
    return {**stream, **scan, "path": str(path), "name": path.name, "duration": info["duration"],
            "format": info["format"], "label": label, "matrix": _matrix(stream),
            "max_seconds": float(spec.get("max_seconds", MAX_SECONDS))}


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


def run(params: dict[str, Any], progress: Callable[[float], None]) -> dict[str, Any]:
    model = MODELS[params["model"]]
    threads = int(params.get("threads") or max(2, min(8, (os.cpu_count() or 2) // 3)))
    extended = bool(params.get("extended"))
    ref = _side({**params["reference"], "max_seconds": MAX_SECONDS}, "reference")
    dis = _side({**params["output"], "max_seconds": params.get("max_duration_s", MAX_SECONDS)}, "output")
    compare, warnings = compare_settings(ref, dis, model)
    ref["fp"], ref["times"] = fingerprints(ref, lambda v: progress(v * .25))
    dis["fp"], dis["times"] = fingerprints(dis, lambda v: progress(.25 + v * .15))
    ref["rate"], dis["rate"] = picture_rate(ref["times"]), picture_rate(dis["times"])
    alignment = align(ref, dis, params.get("manual_offset_s"))
    compare["rate"] = alignment["rate"]
    progress(.45)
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
    with tempfile.TemporaryDirectory(dir=params.get("work_dir")) as work:
        scores = measure(ref, dis, kept, compare, model, threads, Path(work), lambda v: progress(.45 + v * .55),
                         extended)
    dis_times = dis["times"] - dis["times"][0]
    ref_times = ref["times"] - ref["times"][0]
    frames = {"t": [round(float(dis_times[d]), 4) for _, d in kept],
              "ref_t": [round(float(ref_times[r]), 4) for r, _ in kept],
              "output_frame": [d for _, d in kept], "reference_frame": [r for r, _ in kept], **scores}
    describe = lambda side: {key: side.get(key) for key in (
        "name", "path", "index", "codec", "profile", "width", "height", "sar", "dar", "pix_fmt", "bit_depth",
        "field_order", "interlaced", "parity", "source", "color_range", "color_space", "color_transfer",
        "color_primaries", "matrix", "duration", "format")} | {"rate": round(side["rate"], 4),
                                                                "pictures": int(len(side["times"])),
                                                                "filters": _filters(side, compare)}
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
