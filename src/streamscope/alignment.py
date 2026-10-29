"""Content-based frame alignment with independent temporal confirmation."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import media

WIDTH, HEIGHT = 48, 27
MAX_FRAMES = 18000


def frame_rate(index: dict[str, Any]) -> float:
    intervals = np.diff(np.asarray(index["t"], dtype=np.float64))
    intervals = intervals[(intervals > .0001) & (intervals < 1)]
    if not len(intervals):
        raise ValueError("Not enough presentation timestamps to establish picture rate")
    return float(1 / np.median(intervals))


def match_sequences(a: np.ndarray, b: np.ndarray, max_offset: int, fps: float) -> dict[str, Any]:
    def normalize(images):
        values = images.astype(np.float32)
        values -= values.mean(axis=1, keepdims=True)
        norm = np.linalg.norm(values, axis=1, keepdims=True)
        return values / np.maximum(norm, 1), norm[:, 0] > 80

    a, valid_a = normalize(a)
    b, valid_b = normalize(b)
    if min(len(a), len(b)) < max(30, int(fps * 4)):
        return {"reliable": False, "reason": "At least four seconds of overlapping video are required"}
    stride = max(1, round(fps / 4))
    anchors = np.arange(0, len(a), stride)

    def score(lag, positions):
        other = positions + lag
        keep = (other >= 0) & (other < len(b))
        positions, other = positions[keep], other[keep]
        keep = valid_a[positions] & valid_b[other]
        positions, other = positions[keep], other[keep]
        if len(positions) < 12:
            return -1.0
        similarities = np.sum(a[positions] * b[other], axis=1)
        return float(np.mean(np.sort(similarities)[len(similarities) // 10:]))

    candidates = [(score(lag, anchors), lag) for lag in range(-max_offset, max_offset + 1)]
    best, lag = max(candidates)
    competing = max((value for value, offset in candidates if abs(offset - lag) > max(2, round(fps))), default=-1)
    overlap = anchors[(anchors + lag >= 0) & (anchors + lag < len(b))]
    confirmations = []
    for window in np.array_split(overlap, 3):
        if len(window) < 12:
            continue
        motion = float(np.mean(np.linalg.norm(np.diff(a[window], axis=0), axis=1)))
        if motion < .025:
            continue
        local = max((score(offset, window), offset) for offset in range(lag - stride, lag + stride + 1) if abs(offset) <= max_offset)
        confirmations.append({"a_frame": int(window[len(window) // 2]), "offset_frames": local[1], "similarity": round(local[0], 4), "motion": round(motion, 4)})
    reliable = best >= .85 and best - competing >= .025 and len(confirmations) >= 2 and all(abs(row["offset_frames"] - lag) <= 1 and row["similarity"] >= .8 for row in confirmations)
    return {"reliable": reliable, "reason": "Consistent visual match across independent moving regions" if reliable else "Ambiguous, static, repeated or inconsistent content; offsets were not changed",
            "offset_frames": lag, "offset_seconds": lag / fps, "similarity": round(best, 4),
            "separation": round(best - competing, 4), "confirmations": confirmations,
            "overlap_frames": int(min(len(a), len(b) - lag) - max(0, -lag))}


def align(params: dict[str, Any], progress: Callable[[float], None]) -> dict[str, Any]:
    signatures, indexes = [], []
    for number, side in enumerate(("a", "b")):
        path, stream = Path(params[side]), int(params[side + "s"])
        index = media.frame_index(path, stream, Path(params["cache_dir"]))
        indexes.append(index)
        cache = Path(params["cache_dir"]) / "alignment"
        cache.mkdir(parents=True, exist_ok=True)
        fingerprint = cache / (media._file_key(path, stream, "fingerprint-v2", media._decoder_revision()) + ".npy")
        command = media._low([media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "error",
                              "-threads", str(media.DECODE_THREADS), "-i", str(path), "-map", f"0:{stream}",
                              "-an", "-sn", "-vf", f"crop=iw*.9:ih*.8:iw*.05:ih*.1,scale={WIDTH}:{HEIGHT}:flags=area,format=gray",
                              "-frames:v", str(MAX_FRAMES), "-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"])
        if fingerprint.is_file():
            frames = np.load(fingerprint, allow_pickle=False)
        else:
            result = subprocess.run(command, capture_output=True, timeout=600)
            if result.returncode or not result.stdout:
                raise ValueError(f"Cannot decode source {side.upper()} for alignment")
            frames = np.frombuffer(result.stdout, dtype=np.uint8).reshape(-1, WIDTH * HEIGHT)
        if len(frames) != min(index["count"], MAX_FRAMES):
            raise ValueError(f"Source {side.upper()} decoded frame count differs from the Inspector index; refusing an unsafe offset")
        if not fingerprint.is_file():
            temporary = fingerprint.with_suffix(".tmp")
            with temporary.open("wb") as handle:
                np.save(handle, frames, allow_pickle=False)
            temporary.replace(fingerprint)
        signatures.append(frames)
        progress((number + 1) * .4)
    rates = [frame_rate(index) for index in indexes]
    if not all(rates) or abs(rates[0] - rates[1]) > .01:
        raise ValueError("Automatic constant-frame alignment requires matching frame rates; use manual offsets for rate-converted sources")
    maximum = min(round(float(params.get("search_s", 60)) * rates[0]), min(map(len, signatures)) - round(rates[0] * 4))
    result = match_sequences(*signatures, maximum, rates[0])
    result.update({"fps": rates[0], "a_frames": len(signatures[0]), "b_frames": len(signatures[1]),
                   "a": params["a"], "b": params["b"], "as": params["as"], "bs": params["bs"]})
    progress(1)
    return result