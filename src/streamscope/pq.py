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
from .pq_jobs import MAX_SECONDS, MODELS, exclude_regions, probe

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


# ---------------------------------------------------------------------------------------------- cycle 35
# Fixed overlays (burned-in timecode, logo) that only one side has. docs/design/cycle35-vmaf-low-range.md 6.1, 6.2.
OVERLAY_SAMPLES = 60       # aligned pairs inspected (evenly spread over the scored pictures)
OVERLAY_MIN_SAMPLES = 8    # fewer pairs: no verdict
OVERLAY_RATIO = 25.0       # a block is "far above" the picture's median block MSE at this multiple...
OVERLAY_FLOOR = 16.0       # ...and above this MSE in 8-bit code values (RMS 4), so near-identical pairs stay quiet
OVERLAY_PERSIST = 0.9      # of the sampled pictures
OVERLAY_SHARE = 0.5        # the persistent blocks must hold this share of the total squared error
OVERLAY_MIN_RECT_SHARE = 0.05
OVERLAY_MAX_AREA = 0.25    # an area larger than this is not an overlay (and cannot be excluded)
OVERLAY_MAX_REGIONS_FOUND = 4
OVERLAY_PAD = 2            # compare pixels added around the refined rectangle


def _plane_layout(width: int, height: int) -> list[tuple[int, int, int, int]]:
    """(sample offset, plane width, plane height, subsampling) of the planes of a planar 4:2:0 picture."""
    cw, ch = width // 2, height // 2
    return [(0, width, height, 1), (width * height, cw, ch, 2), (width * height + cw * ch, cw, ch, 2)]


def compare_rects(rects: list[dict[str, int]], ref: dict[str, Any], compare: dict[str, Any]) -> list[tuple[int, int, int, int]]:
    """Reference-pixel rectangles as (x0, y0, x1, y1) in compare pixels: rounded outwards, even (4:2:0), clipped."""
    sx, sy = compare["width"] / ref["width"], compare["height"] / ref["height"]
    out = []
    for r in rects:
        x0 = max(0, int(r["x"] * sx) // 2 * 2)
        y0 = max(0, int(r["y"] * sy) // 2 * 2)
        x1 = min(compare["width"], -(-int(np.ceil((r["x"] + r["w"]) * sx)) // 2) * 2)
        y1 = min(compare["height"], -(-int(np.ceil((r["y"] + r["h"]) * sy)) // 2) * 2)
        if x1 > x0 and y1 > y0:
            out.append((x0, y0, x1, y1))
    return out


def mask_output(output: bytes, reference: bytes, rects: list[tuple[int, int, int, int]], width: int, height: int,
                bytes_per_sample: int) -> bytes:
    """The output picture with `rects` copied from the reference picture (all planes): the area is identical on both
    sides, so it adds no error and no bias towards a perfect score beyond the identical-area effect on the features."""
    if not rects:
        return output
    buffer = bytearray(output)
    for x0, y0, x1, y1 in rects:
        for offset, plane_w, _plane_h, div in _plane_layout(width, height):
            for row in range(y0 // div, y1 // div):
                start = (offset + row * plane_w + x0 // div) * bytes_per_sample
                end = (offset + row * plane_w + x1 // div) * bytes_per_sample
                buffer[start:end] = reference[start:end]
    return bytes(buffer)


class OverlayProbe:
    """Finds fixed areas where the output differs strongly from the reference on (almost) every picture.

    Fed with raw aligned compare-size pairs (luma only is read). A block (picture height / 18) is persistent when its
    mean squared error is far above the picture's median block error in at least 90 % of the sampled pairs; the
    persistent blocks must hold most of the total squared error. Rectangles are refined to pixels from the summed
    error map. Reads the frames only: it cannot change a score."""

    def __init__(self, width: int, height: int, bytes_per_sample: int) -> None:
        self.width, self.height, self.bps = width, height, bytes_per_sample
        self.block = max(8, int(round(height / 18)))
        self.rows, self.cols = height // self.block, width // self.block
        self.dtype = np.dtype("<u2") if bytes_per_sample == 2 else np.dtype("u1")
        self.scale = 0.25 if bytes_per_sample == 2 else 1.0   # squared errors in 8-bit code values
        self.sse = np.zeros((height, width), np.float32)
        self.block_mse: list[np.ndarray] = []

    def add(self, reference: bytes, output: bytes) -> None:
        count = self.width * self.height
        a = np.frombuffer(reference, self.dtype, count).reshape(self.height, self.width).astype(np.float32)
        b = np.frombuffer(output, self.dtype, count).reshape(self.height, self.width).astype(np.float32)
        diff = (a - b) * self.scale
        diff *= diff
        self.sse += diff
        used = diff[:self.rows * self.block, :self.cols * self.block]
        self.block_mse.append(used.reshape(self.rows, self.block, self.cols, self.block).mean(axis=(1, 3)))

    @staticmethod
    def _components(mask: np.ndarray) -> list[list[tuple[int, int]]]:
        seen, found = np.zeros_like(mask, bool), []
        for r0, c0 in zip(*np.nonzero(mask)):
            if seen[r0, c0]:
                continue
            stack, cells = [(int(r0), int(c0))], []
            seen[r0, c0] = True
            while stack:
                r, c = stack.pop()
                cells.append((r, c))
                for nr, nc in ((r + 1, c), (r - 1, c), (r, c + 1), (r, c - 1)):
                    if 0 <= nr < mask.shape[0] and 0 <= nc < mask.shape[1] and mask[nr, nc] and not seen[nr, nc]:
                        seen[nr, nc] = True
                        stack.append((nr, nc))
            found.append(cells)
        return found

    def _span(self, profile: np.ndarray, floor: float) -> tuple[int, int] | None:
        hot = np.nonzero(profile > max(0.02 * float(profile.max()), floor))[0]
        return (int(hot[0]), int(hot[-1]) + 1) if len(hot) else None

    def regions(self) -> list[dict[str, Any]]:
        """[{x, y, w, h, share_of_error, coverage_pct, area_pct, samples}] in compare pixels, strongest first."""
        n = len(self.block_mse)
        total = float(self.sse.sum())
        if n < OVERLAY_MIN_SAMPLES or total <= 0 or not self.rows or not self.cols:
            return []
        mse = np.stack(self.block_mse)
        median = np.median(mse.reshape(n, -1), axis=1)
        far = mse > np.maximum(OVERLAY_RATIO * median, OVERLAY_FLOOR)[:, None, None]
        persistence = far.mean(axis=0)
        persistent = persistence >= OVERLAY_PERSIST
        if not persistent.any():
            return []
        bs = self.block
        block_sse = self.sse[:self.rows * bs, :self.cols * bs].reshape(self.rows, bs, self.cols, bs).sum(axis=(1, 3))
        if float(block_sse[persistent].sum()) / total < OVERLAY_SHARE:
            return []
        base = float(np.median(self.sse))   # typical per-pixel error summed over the samples
        found = []
        for cells in self._components(persistent):
            rs, cs = [r for r, _ in cells], [c for _, c in cells]
            y0, y1 = max(0, (min(rs) - 1) * bs), min(self.height, (max(rs) + 2) * bs)
            x0, x1 = max(0, (min(cs) - 1) * bs), min(self.width, (max(cs) + 2) * bs)
            window = self.sse[y0:y1, x0:x1]
            rows = self._span(window.sum(axis=1), base * 4 * window.shape[1])
            if rows is None:
                continue
            cols = self._span(window[rows[0]:rows[1]].sum(axis=0), base * 4 * (rows[1] - rows[0]))
            if cols is None:
                continue
            ry0, ry1 = max(0, y0 + rows[0] - OVERLAY_PAD), min(self.height, y0 + rows[1] + OVERLAY_PAD)
            rx0, rx1 = max(0, x0 + cols[0] - OVERLAY_PAD), min(self.width, x0 + cols[1] + OVERLAY_PAD)
            share = float(self.sse[ry0:ry1, rx0:rx1].sum()) / total
            if share < OVERLAY_MIN_RECT_SHARE:
                continue
            found.append({"x": rx0, "y": ry0, "w": rx1 - rx0, "h": ry1 - ry0, "share_of_error": share,
                          "coverage_pct": float(np.mean([persistence[r, c] for r, c in cells])) * 100,
                          "area_pct": (rx1 - rx0) * (ry1 - ry0) * 100 / (self.width * self.height), "samples": n})
        found.sort(key=lambda item: -item["share_of_error"])
        found = found[:OVERLAY_MAX_REGIONS_FOUND]
        if sum(item["area_pct"] for item in found) > OVERLAY_MAX_AREA * 100:
            return []
        return found



def overlay_regions(found: list[dict[str, Any]], ref: dict[str, Any], compare: dict[str, Any]) -> list[dict[str, Any]]:
    """Detected rectangles in reference pixel coordinates (rounded outwards), numbers rounded for the result file."""
    sx, sy = ref["width"] / compare["width"], ref["height"] / compare["height"]
    result = []
    for item in found:
        x0, y0 = int(np.floor(item["x"] * sx)), int(np.floor(item["y"] * sy))
        x1 = min(ref["width"], int(np.ceil((item["x"] + item["w"]) * sx)))
        y1 = min(ref["height"], int(np.ceil((item["y"] + item["h"]) * sy)))
        result.append({"x": x0, "y": y0, "w": x1 - x0, "h": y1 - y0,
                       "share_of_error": round(item["share_of_error"], 4),
                       "coverage_pct": round(item["coverage_pct"], 1),
                       "area_pct": round(item["area_pct"], 2), "samples": item["samples"]})
    return result


def _region_text(r: dict[str, Any]) -> str:
    return f"x={r['x']}, y={r['y']}, {r['w']}x{r['h']}"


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
            extended: bool = False, report: Callable[[str, int, int], None] | None = None,
            exclude: list[tuple[int, int, int, int]] | None = None,
            overlay: OverlayProbe | None = None) -> dict[str, list]:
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

    bps = 2 if pix.endswith("le") else 1
    sample_at = (set(int(i) for i in np.linspace(0, len(pairs) - 1, min(len(pairs), OVERLAY_SAMPLES)))
                 if overlay and pairs else set())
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
            scored = mask_output(dis_frame, cache[ref_index], exclude, width, height, bps) if exclude else dis_frame
            if number in sample_at:
                overlay.add(cache[ref_index], scored)
            put("output", scored)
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
    excluded = exclude_regions(params.get("exclude_regions"), ref["width"], ref["height"])
    masks = compare_rects(excluded, ref, compare)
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
    probe_overlay = OverlayProbe(compare["width"], compare["height"], 2 if compare["pix_fmt"].endswith("le") else 1)
    with tempfile.TemporaryDirectory(dir=params.get("work_dir")) as work:
        scores = measure(ref, dis, kept, compare, model, threads, Path(work), lambda v: progress(.45 + v * .55),
                         extended, detail if getattr(progress, "detail", None) else None, masks, probe_overlay)
    overlays = overlay_regions(probe_overlay.regions(), ref, compare)
    for item in overlays:
        warnings.append(f"A fixed overlay was found in the output at {_region_text(item)} (reference pixels): it differs "
                        f"strongly from the reference on {item['coverage_pct']:.0f} % of the sampled pictures and holds "
                        f"{item['share_of_error'] * 100:.0f} % of the picture error (for example a burned-in timecode, logo "
                        "or watermark). It is scored as delivered; re-run without this area to score the encode alone.")
    if excluded:
        warnings.append("Scores exclude the area " + "; ".join(_region_text(r) for r in excluded) + " (reference pixels): "
                        "the output picture there is replaced by the reference picture before scoring, so it adds no error. "
                        "Scores are not comparable with comparisons that include the area.")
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
        **({"overlay_regions": overlays} if overlays else {}),
        **({"excluded_regions": excluded, "compare_excluded": [{"x": a, "y": b, "w": c - a, "h": d - b} for a, b, c, d in masks]} if excluded else {}),
        "summary": {name: summary(values, harmonic=name.startswith("vmaf")) for name, values in scores.items()},
        "frames": frames,
    }
