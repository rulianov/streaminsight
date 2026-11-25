"""Video Inspector auto-align job: the shared content alignment (framealign) on coded frames in display order."""
from __future__ import annotations

from collections import Counter
from pathlib import Path
from typing import Any, Callable

import numpy as np

from . import framealign, media

MAX_FRAMES = 108000  # one hour at 30 fps per side (signatures take 2.3 KB per picture)


RATE_WINDOW = 120  # pictures per window of the rate estimate (cycle 29)


def frame_rate(index: dict[str, Any]) -> float:
    """Picture rate from the presentation times of the Inspector index.

    The times sit on the 90 kHz clock and are whole ticks, so at 59.94 fps (1501.5 ticks) single intervals alternate 1501 and 1502
    and the median of single intervals jumps between 59.92, 59.94 and 59.96 with the phase and length of the file: two files with the
    same 60000/1001 rate then looked like different rates. The rate is therefore the median over windows of RATE_WINDOW pictures of
    (time spanned / pictures), which averages the rounding out (error below 1e-5), and only windows without a gap or repeat count."""
    times = np.asarray(index["t"], dtype=np.float64)
    steps = np.diff(times)
    good = (steps > .0001) & (steps < 1)
    spans: list[float] = []
    longest: tuple[int, int] = (0, 0)
    start = 0
    for end in range(len(good) + 1):
        if end < len(good) and good[end]:
            continue
        if end - start > longest[1] - longest[0]:
            longest = (start, end)
        for lo in range(start, end - RATE_WINDOW + 1, RATE_WINDOW):
            spans.append((times[lo + RATE_WINDOW] - times[lo]) / RATE_WINDOW)
        start = end + 1
    if spans:
        return float(1 / np.median(spans))
    lo, hi = longest
    if hi - lo >= 2:  # a short clean run: its mean interval
        return float((hi - lo) / (times[hi] - times[lo]))
    intervals = steps[good]
    if not len(intervals):
        raise ValueError("Not enough presentation timestamps to establish picture rate")
    return float(1 / np.median(intervals))


def match_sequences(a: np.ndarray, b: np.ndarray, max_offset: int, fps: float) -> dict[str, Any]:
    """Constant-offset matcher of streamscope <= 0.15 (kept for callers of the old API; the job uses framealign)."""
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


def _run_length(b_frames: list[int], offsets: list[int]) -> list[list[int]]:
    runs: list[list[int]] = []
    for b, offset in zip(b_frames, offsets):
        if runs and runs[-1][2] == offset and b == runs[-1][1] + 1:
            runs[-1][1] = b
        else:
            runs.append([b, b, offset])
    return runs


def summarise(found: framealign.Alignment, fps: float) -> dict[str, Any]:
    """Inspector result keys (v1 meaning kept) from a framealign result where reference = A and output = B."""
    offsets = [b - a for a, b in zip(found.ref_frames, found.dis_frames)]  # B frame = A frame + offset
    if not offsets:
        return {"reliable": False, "reason": "The two sources do not overlap", "offset_frames": 0,
                "offset_seconds": 0.0, "similarity": round(found.similarity, 4),
                "separation": round(found.separation, 4), "confirmations": [], "overlap_frames": 0,
                "version": 2, "confidence": "low", "segments": found.segments, "events": found.events, "map": []}
    dominant, count = Counter(offsets).most_common(1)[0]
    matches = [s for s in found.segments if s["kind"] == "match"]
    longest = max(matches, key=lambda s: s["out_to"] - s["out_from"], default=None)
    share = count / len(offsets)
    # The segment's lag is established when enough of its pictures discriminate it (at least 1 s or 5 %);
    # black, bars and slow content in the rest of it only inherit that lag.
    decisive = (longest["out_to"] - longest["out_from"] + 1) * (1 - longest["ambiguous_pct"] / 100) if longest else 0
    segment_ok = bool(longest and (longest["similarity"] or 0) >= .9
                      and decisive >= max(fps, .05 * (longest["out_to"] - longest["out_from"] + 1)))
    reliable = segment_ok and share >= .5 and found.separation >= .05
    confidence = "high" if reliable else ("medium" if segment_ok or found.confidence != "low" else "low")
    windows = [w for w in found.windows if w["similarity"] >= .6]
    picks = [windows[i] for i in sorted({0, len(windows) // 2, len(windows) - 1})] if windows else []
    confirmations = [{"a_frame": int(w["start"] + w["lag"]), "offset_frames": -int(w["lag"]),
                      "similarity": round(float(w["similarity"]), 4), "motion": None} for w in picks]
    if reliable:
        reason = "Consistent visual match" + (f" for {share * 100:.0f} % of the pictures" if share < .999 else "")
    elif share < .5:
        reason = "The offset changes along the file (drops, repeats or outages); see the per-frame map"
    else:
        reason = "Ambiguous, static, repeated or inconsistent content; offsets were not changed"
    return {"reliable": reliable, "reason": reason, "offset_frames": int(dominant),
            "offset_seconds": dominant / fps, "similarity": round(found.similarity, 4),
            "separation": round(found.separation, 4), "confirmations": confirmations, "overlap_frames": len(offsets),
            "version": 2, "confidence": confidence, "segments": found.segments, "events": found.events,
            "map": _run_length(found.dis_frames, offsets), "dominant_share": round(share, 4),
            "low_pairs": int(sum(found.pair_low)), "registration": found.registration,
            "rate_conversion": found.rate_conversion}


def align(params: dict[str, Any], progress: Callable[[float], None]) -> dict[str, Any]:
    sigs, indexes = [], []
    cache_dir = Path(params["cache_dir"])
    for number, side in enumerate(("a", "b")):
        path, stream = Path(params[side]), int(params[side + "s"])
        index = media.frame_index(path, stream, cache_dir)
        indexes.append(index)
        sig = framealign.signatures(path, stream, mode="coded", cache_dir=cache_dir, max_frames=MAX_FRAMES,
                                    progress=lambda v, n=number: progress((n + v) * .4))
        if len(sig) != min(index["count"], MAX_FRAMES):
            raise ValueError(f"Source {side.upper()} decoded frame count differs from the Inspector index; refusing an unsafe offset")
        sigs.append(sig)
        progress((number + 1) * .4)
    rates = [frame_rate(index) for index in indexes]
    convert = bool(params.get("allow_rate_conversion"))
    if not all(rates) or (abs(rates[0] - rates[1]) > .01 and not convert):
        raise ValueError("Automatic constant-frame alignment requires matching frame rates; allow rate conversion or "
                         "use manual offsets for rate-converted sources")
    if min(map(len, sigs)) < max(30, int(rates[0] * 4)):
        return {"reliable": False, "reason": "At least four seconds of overlapping video are required",
                "fps": rates[0], "a_frames": len(sigs[0]), "b_frames": len(sigs[1]),
                "a": params["a"], "b": params["b"], "as": params["as"], "bs": params["bs"], "version": 2,
                "confidence": "low"}
    # anchors: [{"a_frame", "b_frame"}] -> (output = B, reference = A)
    anchors = [(int(item["b_frame"]), int(item["a_frame"])) for item in params.get("anchors") or []]
    try:
        found = framealign.align(sigs[0], sigs[1], search_s=float(params.get("search_s", 60)),
                                 anchors=anchors or None, allow_rate_conversion=convert)
    except ValueError as exc:
        result = {"reliable": False, "reason": str(exc), "offset_frames": 0, "offset_seconds": 0.0,
                  "similarity": None, "separation": None, "confirmations": [], "overlap_frames": 0,
                  "version": 2, "confidence": "low", "segments": [], "events": [], "map": []}
    else:
        result = summarise(found, rates[0])
    result.update({"fps": rates[0], "a_frames": len(sigs[0]), "b_frames": len(sigs[1]),
                   "a": params["a"], "b": params["b"], "as": params["as"], "bs": params["bs"],
                   "allow_rate_conversion": convert})
    progress(1)
    return result
