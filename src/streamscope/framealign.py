"""Shared content-based picture alignment for picture quality (PQ) and the Video Inspector.

Pipeline (docs/cycle21-alignment-viewer-inspector.md section 2):
 1. signatures: small grey pictures of every decoded picture with a monotonic timeline (cached per file);
 2. active area: letterbox/pillarbox bars are cropped per file;
 3. features: spatial S (32x18 normalised luma), coarse Sc (16x9) and temporal T (16x9 |difference|);
 4. rate grid: equal rates, integer ratios <= 4 with a decimation phase search, or (opt-in) nearest-in-time
    resampling of the reference onto the output's time grid for non-integer ratios;
 5. coarse: 10 s output windows (50 % overlap) searched near the previous window's lag, widened to +-60 s
    and to the whole reference when nothing nearby matches;
 6. registration (only when the best window matches poorly): crop scale and centre shift of the reference;
 7. fine: Viterbi over candidate lags with a switch penalty on the normalised mismatch (1 - similarity divided by the
    local picture step plus match noise, so clean regular motion such as test patterns and pans weighs as much as
    detailed content); weak segments are merged into a neighbouring lag (first segment included): exact
    drop/repeat/jump positions;
 8. confidence: similarity and normalised margin per pair (per picture and over the segment), ambiguous and low
    pairs, a global verdict;
10. manual override: anchors pin the path.
"""
from __future__ import annotations

import functools
import hashlib
import re
import subprocess
import threading
import warnings
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import numpy as np

SIG_W, SIG_H = 64, 36  # stored signature size (2.3 KB per picture)
S_W, S_H = 32, 18
C_W, C_H = 16, 9
T_W, T_H = 16, 9
REG_W, REG_H = 48, 27
SIG_VERSION = "sig-v3"
SHORTLIST = 4  # crops of the registration step that are tried with a full solve
SCORE_WINDOWS = 12  # windows, spread over the file, on which the registration crops are compared
SCORE_REACH_S = 10  # seconds searched around a window's lag in that comparison
SCORE_MARGIN = .05  # crops scoring this far below the best one are not solved in full
WHOLE_REF = 3600  # up to this many pictures the registration scales the whole reference once per crop
FLAT_STD = 2.0  # per-pixel standard deviation below which a picture is "flat" (black, single colour)
MOVING_STD = 2.0  # per-pixel mean |difference| above which a picture "moves"
OUTSIDE_COST = 3.0
SWITCH_COST = 1.5
SWITCH_PER_FRAME = 0.02
FLAT_COST = 0.35
WINDOW_S = 10.0
LOW_SIMILARITY = 0.8
AMBIGUOUS_MARGIN = 0.02  # normalised cost units (a one-picture offset on moving content costs ~1)
AMBIGUOUS_RATIO = 1.2
WEAK_RATIO = 1.3
EXCURSION_RATIO = 2.0  # cycle 34: a short excursion that returns to the same lag needs this much evidence
EXCURSION_S = 2.0
NORM_WINDOW = 15  # pictures in the running median of the local picture step and match noise
NORM_CAP = 3.0  # cap of the normalised mismatch (a picture never weighs more than one outside the reference)
NORM_FLOOR = 1e-6


# ------------------------------------------------------------------------------------------- signatures
@dataclass
class Signatures:
    frames: np.ndarray  # (n, h, w) uint8 grey pictures
    times: np.ndarray  # monotonic timeline (s), segments rebased one after the other
    pts: np.ndarray  # absolute pts_time as decoded (s)
    fields: np.ndarray | None = None  # 0/1 per picture for field-rate (send_field) decodes, else None
    discontinuities: list[int] = field(default_factory=list)  # picture numbers that start a new PTS segment
    name: str = ""

    def __post_init__(self) -> None:
        self.times = np.asarray(self.times, dtype=np.float64)
        self.pts = np.asarray(self.pts, dtype=np.float64)

    def __len__(self) -> int:
        return len(self.frames)

    @property
    def rate(self) -> float:
        return picture_rate(self.times)

    @classmethod
    def from_frames(cls, frames: np.ndarray, width: int, height: int, times: Any, pts: Any = None,
                    fields: Any = None, name: str = "") -> "Signatures":
        times = np.asarray(times, dtype=np.float64)
        monotonic, starts = monotonic_timeline(times)
        return cls(np.asarray(frames, dtype=np.uint8).reshape(-1, height, width), monotonic,
                   times if pts is None else np.asarray(pts, dtype=np.float64),
                   None if fields is None else np.asarray(fields, dtype=np.int8), starts, name)


def picture_rate(times: np.ndarray) -> float:
    steps = np.diff(np.asarray(times, dtype=np.float64))
    steps = steps[(steps > 1e-4) & (steps < 1)]
    if len(steps) < 10:
        raise ValueError("not enough pictures to measure the frame rate")
    return float(1 / np.median(steps))


def monotonic_timeline(pts: np.ndarray) -> tuple[np.ndarray, list[int]]:
    """Rebase each PTS segment after the previous one; a segment starts where the step is <= 0 or > 2 s."""
    pts = np.asarray(pts, dtype=np.float64)
    if not len(pts):
        return pts, []
    steps = np.diff(pts)
    good = steps[(steps > 1e-4) & (steps <= 2)]
    step = float(np.median(good)) if len(good) else 1 / 25
    breaks = np.flatnonzero((steps <= 0) | (steps > 2)) + 1
    out = np.empty_like(pts)
    bounds = [0, *breaks.tolist(), len(pts)]
    base = 0.0
    for lo, hi in zip(bounds, bounds[1:]):
        out[lo:hi] = base + (pts[lo:hi] - pts[lo])
        base = out[hi - 1] + step
    return out, breaks.tolist()


def _decoder_revision() -> str:
    from . import media
    return repr(media._decoder_revision())


def signatures(path: Path, stream: int, *, mode: str, scan: dict[str, Any] | None = None,
               max_seconds: float | None = None, cache_dir: Path | None = None,
               progress: Callable[[float], None] = lambda value: None, expected: float | None = None,
               max_frames: int | None = None, map_spec: str | None = None) -> Signatures:
    """Decode grey SIG_WxSIG_H pictures with showinfo timestamps (one decode per file, cached).

    mode "pq": bwdif send_field at field rate when `scan` says interlaced (pictures as PQ scores them);
    mode "coded": coded frames in display order (the Inspector's numbering).
    """
    from . import media
    if mode not in ("pq", "coded"):
        raise ValueError("signature mode must be pq or coded")
    scan = scan or {}
    interlaced = mode == "pq" and bool(scan.get("interlaced"))
    parity = scan.get("parity", "auto") if interlaced else "auto"
    from . import cachectl
    cache = None
    if cache_dir is not None:
        key = media._file_key(path, stream, SIG_VERSION, "copyts", mode, interlaced, parity, max_seconds, max_frames,
                              SIG_W, SIG_H, _decoder_revision())
        cache = Path(cache_dir) / "align" / f"{key}-{SIG_VERSION}.npz"
        rel = f"align/{cache.name}"
        # Inside a PQ/alignment job the read takes a job lease (pinned when the comparison finishes, cycle 24);
        # any failure (missing, removed meanwhile, ESTALE, damaged) is a miss and the signatures are decoded again.
        if cachectl.use(cache_dir, rel, "read", "signature"):
            try:
                with np.load(cache, allow_pickle=False) as data:
                    fields = data["fields"] if data["fields"].size else None
                    result = Signatures.from_frames(data["frames"], SIG_W, SIG_H, data["pts"], fields=fields,
                                                    name=path.name)
                progress(1)
                return result
            except (OSError, ValueError, KeyError):
                pass
    chain = [f"bwdif=mode=send_field:parity={parity}:deint=all"] if interlaced else []
    chain += ["showinfo", f"scale={SIG_W}:{SIG_H}:flags=area", "format=gray"]
    command = [media._tool("ffmpeg"), "-hide_banner", "-nostdin", "-loglevel", "info",
               "-threads", str(media.DECODE_THREADS)]
    # -copyts: pts_time stays the file's own presentation time, so pairs can be fetched from the frame API by t=.
    # The duration limit is applied on the monotonic timeline (input -t would read past a PTS reset).
    command += ["-copyts", "-i", str(path), "-map", map_spec or f"0:{stream}", "-an", "-sn", "-dn", "-vf", ",".join(chain)]
    if max_frames:
        command += ["-frames:v", str(max_frames)]
    command += ["-fps_mode", "passthrough", "-f", "rawvideo", "pipe:1"]
    process = subprocess.Popen(media._low(command), stdout=subprocess.PIPE, stderr=subprocess.PIPE)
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
    size = SIG_W * SIG_H
    data = bytearray()
    limited = None
    while chunk := process.stdout.read(size * 512):
        data += chunk
        if expected:
            progress(min(len(data) / size / expected, 1))
        if max_seconds and len(times) > 1:
            timeline, _ = monotonic_timeline(np.asarray(times[: len(data) // size]))
            if len(timeline) and timeline[-1] >= max_seconds:
                limited = int(np.searchsorted(timeline, max_seconds))  # pictures before max_seconds, like -t
                process.kill()
                break
    process.wait()
    reader.join()
    if (process.returncode and limited is None) or not data:
        raise ValueError(f"cannot decode {path.name}: {tail[-1] if tail else 'no pictures'}")
    frames = np.frombuffer(bytes(data[: len(data) // size * size]), dtype=np.uint8).reshape(-1, SIG_H, SIG_W)
    if limited is not None:
        frames, times = frames[:limited], times[:limited]
    elif max_seconds and len(times) == len(frames):
        timeline, _ = monotonic_timeline(np.asarray(times))
        keep = int(np.searchsorted(timeline, max_seconds))
        frames, times = frames[:keep], times[:keep]
    if len(times) != len(frames):
        raise ValueError(f"{path.name}: {len(frames)} pictures but {len(times)} timestamps; "
                         "the decode is not deterministic enough to pair frames")
    pts = np.asarray(times)
    fields = (np.arange(len(frames)) % 2).astype(np.int8) if interlaced else None
    result = Signatures.from_frames(frames, SIG_W, SIG_H, pts, fields=fields, name=path.name)
    if cache is not None and cachectl.writes_allowed(cache_dir, "signature", int(frames.nbytes))[0]:
        try:
            cache.parent.mkdir(parents=True, exist_ok=True)
            temporary = cache.with_suffix(".tmp.npz")
            np.savez(temporary, frames=frames, pts=pts,
                     fields=fields if fields is not None else np.zeros(0, np.int8))
            temporary.replace(cache)
            cachectl.note(cache_dir, rel, path, _decoder_revision())
            cachectl.use(cache_dir, rel, "read", "signature")  # inside a job: leased and pinned like a hit
        except OSError:
            pass
    progress(1)
    return result


# --------------------------------------------------------------------------------------------- features
def _area_matrix(size_in: int, size_out: int) -> np.ndarray:
    """(size_out, size_in) averaging weights of an exact area resample."""
    edges = np.linspace(0, size_in, size_out + 1)
    weights = np.zeros((size_out, size_in), np.float32)
    for o in range(size_out):
        lo, hi = edges[o], edges[o + 1]
        for i in range(int(np.floor(lo)), min(int(np.ceil(hi)), size_in)):
            weights[o, i] = min(hi, i + 1) - max(lo, i)
        weights[o] /= max(weights[o].sum(), 1e-9)
    return weights


def resize(frames: np.ndarray, width: int, height: int) -> np.ndarray:
    n, h, w = frames.shape
    rows, cols = _area_matrix(h, height), _area_matrix(w, width)
    out = np.empty((n, height, width), np.float32)
    for lo in range(0, n, 8192):
        part = frames[lo:lo + 8192].astype(np.float32)
        out[lo:lo + 8192] = np.matmul(rows, part @ cols.T)
    return out


def active_area(frames: np.ndarray) -> tuple[int, int, int, int]:
    """(top, bottom, left, right) of rows/columns brighter than black + 24 in ~300 sampled pictures."""
    sample = frames[:: max(1, len(frames) // 300)]
    peak = sample.max(axis=0).astype(np.float32)
    black = max(float(np.percentile(sample.min(axis=0), 5)), 0.0)
    rows = np.flatnonzero(peak.max(axis=1) > black + 24)
    cols = np.flatnonzero(peak.max(axis=0) > black + 24)
    h, w = frames.shape[1:]
    if len(rows) < h // 4 or len(cols) < w // 4:
        return 0, h, 0, w
    return int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1


def _unit(values: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    values = values.reshape(len(values), -1).astype(np.float32)
    values = values - values.mean(axis=1, keepdims=True)
    norm = np.linalg.norm(values, axis=1)
    return values / np.maximum(norm, 1e-3)[:, None], norm / np.sqrt(values.shape[1])


@dataclass
class Features:
    s: np.ndarray
    c: np.ndarray
    t: np.ndarray
    valid: np.ndarray
    moving: np.ndarray

    def __len__(self) -> int:
        return len(self.s)


def features(frames: np.ndarray) -> Features:
    s, energy = _unit(resize(frames, S_W, S_H))
    c, _ = _unit(resize(frames, C_W, C_H))
    small = resize(frames, T_W, T_H)
    diff = np.abs(np.diff(small, axis=0, prepend=small[:1]))
    motion = diff.reshape(len(diff), -1).mean(axis=1)
    t, _ = _unit(diff)
    return Features(s, c, t, energy > FLAT_STD, motion > MOVING_STD)


def _crop(frames: np.ndarray, box: tuple[int, int, int, int]) -> np.ndarray:
    top, bottom, left, right = box
    return frames[:, top:bottom, left:right]


def pair_similarity(ref: Features, out: Features, rows: np.ndarray, lag: int) -> np.ndarray:
    """0.6 S + 0.4 T per output row against reference row + lag; NaN outside the reference; flat output -> -2."""
    pos = rows + lag
    inside = (pos >= 0) & (pos < len(ref))
    result = np.full(len(rows), np.nan, np.float32)
    r, p = rows[inside], pos[inside]
    spatial = np.einsum("ij,ij->i", out.s[r], ref.s[p])
    both = out.moving[r] & ref.moving[p]
    temporal = np.where(both, np.einsum("ij,ij->i", out.t[r], ref.t[p]), spatial)
    value = 0.6 * spatial + 0.4 * temporal
    value = np.where(ref.valid[p], value, 0.0)
    value = np.where(out.valid[r], value, -2.0)
    result[inside] = value
    return result


# ----------------------------------------------------------------------------------------------- coarse
def _search(ref: Features, out: Features, rows: np.ndarray, lo: int, hi: int) -> tuple[int, float, float]:
    """Best lag in [lo, hi] for output rows by mean coarse similarity: (lag, score, separation)."""
    lo = max(lo, -int(rows.max()))
    hi = min(hi, len(ref) - 1 - int(rows.min()))
    if hi < lo:
        return 0, -1.0, 0.0
    first, last = int(rows.min()) + lo, int(rows.max()) + hi
    first, last = max(first, 0), min(last, len(ref) - 1)
    span = ref.c[first:last + 1]
    mask = ref.valid[first:last + 1].astype(np.float32)
    total = np.zeros(hi - lo + 1, np.float64)
    count = np.zeros(hi - lo + 1, np.float64)
    sims = (out.c[rows] @ span.T) * mask
    for row, r in zip(sims, rows):
        # lag l uses ref index r + l -> column r + l - first; l in [lo, hi]
        a, b = int(r) + lo - first, int(r) + hi - first
        ca, cb = max(a, 0), min(b, len(span) - 1)
        if cb < ca:
            continue
        total[ca - a:cb - a + 1] += row[ca:cb + 1]
        count[ca - a:cb - a + 1] += mask[ca:cb + 1]
    score = np.where(count >= max(4, len(rows) * .6), total / np.maximum(count, 1), -1.0)
    best = int(np.argmax(score))
    lags = np.arange(lo, hi + 1)
    rate_guard = max(2, len(rows) // 8)
    far = np.abs(lags - lags[best]) > rate_guard
    competing = float(score[far].max()) if far.any() else -1.0
    return int(lags[best]), float(score[best]), float(score[best] - competing)


def coarse(ref: Features, out: Features, rate: float, centre: int | None = None,
           radius: int | None = None) -> list[dict[str, Any]]:
    """Per 10 s output window (50 % overlap): best lag, similarity and separation."""
    size = max(int(round(WINDOW_S * rate)), 8)
    windows = []
    previous: dict[str, Any] | None = None
    stride = max(1, int(round(rate / 8)))
    for start in range(0, max(len(out) - size // 4, 1), max(size // 2, 1)):
        rows = np.arange(start, min(start + size, len(out)), stride)
        rows = rows[out.valid[rows]]
        if len(rows) > 64:
            rows = rows[np.linspace(0, len(rows) - 1, 64).astype(int)]
        if len(rows) < 4:
            continue
        attempts = []
        if centre is not None:
            attempts.append((centre - (radius or 0), centre + (radius or 0)))
        else:
            if previous is not None:
                for reach in (WINDOW_S, 60.0):
                    r = int(round(reach * rate))
                    attempts.append((previous["lag"] - r, previous["lag"] + r))
            attempts.append((-int(rows.max()), len(ref) - 1 - int(rows.min())))
        found = None
        for lo, hi in attempts:
            lag, score, separation = _search(ref, out, rows, lo, hi)
            candidate = {"start": int(start), "end": int(min(start + size, len(out))), "lag": lag,
                         "similarity": score, "separation": separation, "rows": len(rows)}
            if found is None or score > found["similarity"]:
                found = candidate
            if score >= .75 and (previous is None or score >= previous["similarity"] - .15):
                break
        assert found is not None
        windows.append(found)
        if found["similarity"] >= .6:
            previous = found
    return windows


# ---------------------------------------------------------------------------------------- registration
def _crop_box(h: int, w: int, scale: float, dx: float, dy: float) -> tuple[int, int, int, int]:
    ch, cw = max(4, int(round(h * scale))), max(4, int(round(w * scale)))
    y0 = int(np.clip(round((h - ch) / 2 + dy * h), 0, h - ch))
    x0 = int(np.clip(round((w - cw) / 2 + dx * w), 0, w - cw))
    return y0, y0 + ch, x0, x0 + cw


class _Coarse:
    """Coarse-search view (c, valid) of reference pictures inside a crop."""

    def __init__(self, frames: np.ndarray) -> None:
        self.c, energy = _unit(resize(frames, C_W, C_H))
        self.valid = energy > FLAT_STD

    def part(self, first: int, stop: int) -> "_Coarse":
        view = object.__new__(_Coarse)
        view.c, view.valid = self.c[first:stop], self.valid[first:stop]
        return view

    def __len__(self) -> int:
        return len(self.c)


def register(ref_frames: np.ndarray, out: Features, windows: list[dict[str, Any]], rate: float) -> dict[str, Any]:
    """Crop scale (0.70-1.00) and centre shift (+-5 %) of the reference that best explain the output.

    Searched jointly with the lag on a few windows (the best one and the poorest ones): a zooming picture matches
    a later reference picture at full size, so the crop can only be found together with its own lag.

    The candidates (every centred crop and the best shifted crop of each picked window) are compared on windows spread
    over the file; `shortlist` holds the best ones for the caller to solve in full. Taking the crop with the largest gain
    of one window favoured the poorest window (it has the most to gain) and could pick a crop shifted by some pixels,
    with a wrong lag for the whole programme.
    """
    h, w = ref_frames.shape[1:]
    usable = [win for win in windows if win["rows"] >= 4]
    if not usable:
        return {"scale": 1.0, "dx": 0.0, "dy": 0.0, "score": None, "gain": 0.0, "shortlist": []}
    picks = [max(usable, key=lambda win: win["similarity"] + win["separation"])]
    picks += [win for win in sorted(usable, key=lambda win: win["similarity"]) if win not in picks][:2]
    # plus the window nearest the median similarity: the poorest windows can be pathological texture (scrolling
    # 1-pixel detail) and the best one may match without a crop (a zoom matches a later picture uncropped)
    middle = float(np.median([win["similarity"] for win in usable]))
    picks += [win for win in sorted(usable, key=lambda win: abs(win["similarity"] - middle)) if win not in picks][:1]
    stride = max(1, int(round(rate / 8)))

    @functools.lru_cache(maxsize=64)
    def whole(crop: tuple[float, float, float]) -> _Coarse:
        return _Coarse(_crop(ref_frames, _crop_box(h, w, *crop)))

    def scorer(win: dict[str, Any], reach: int) -> Callable[[tuple[float, float, float]], float] | None:
        rows = np.arange(win["start"], win["end"], stride)
        rows = rows[out.valid[rows]]
        if len(rows) > 40:
            rows = rows[np.linspace(0, len(rows) - 1, 40).astype(int)]
        if len(rows) < 4:
            return None
        first = max(0, int(rows.min()) + win["lag"] - reach)
        stop = min(len(ref_frames) - 1, int(rows.max()) + win["lag"] + reach) + 1

        @functools.lru_cache(maxsize=None)
        def trial(crop: tuple[float, float, float]) -> float:
            if len(ref_frames) <= WHOLE_REF:  # short files: one scaled copy per crop serves every window
                view = whole(crop).part(first, stop)
            else:
                view = _Coarse(_crop(ref_frames[first:stop], _crop_box(h, w, *crop)))
            return _search(view, out, rows, -10 ** 9, 10 ** 9)[1]  # clamped to the span

        return trial

    sizes = [(float(scale), 0.0, 0.0) for scale in np.round(np.arange(.70, .99, .02), 2)]
    proposals = list(sizes)  # every centred crop, plus the best shifted crop of each picked window
    for trial in filter(None, (scorer(win, int(round(60 * rate))) for win in picks)):
        scale = max(sizes, key=trial)[0]
        shifts = [(scale, dx, dy) for dx in (-.05, -.025, 0.0, .025, .05) for dy in (-.05, -.025, 0.0, .025, .05)]
        proposals.append(max([*sizes, *shifts], key=trial))
    spread = np.unique(np.linspace(0, len(usable) - 1, SCORE_WINDOWS).round().astype(int))  # bounds long files
    trials = list(filter(None, (scorer(usable[i], int(round(SCORE_REACH_S * rate))) for i in spread)))
    base = float(np.mean([trial((1.0, 0.0, 0.0)) for trial in trials]))
    ranked = sorted(((float(np.mean([trial(crop) for trial in trials])), crop) for crop in dict.fromkeys(proposals)),
                    reverse=True)
    found = [{"scale": c[0], "dx": c[1], "dy": c[2], "score": round(score, 4), "gain": round(score - base, 4)}
             for score, c in ranked[:SHORTLIST] if score > base and score >= ranked[0][0] - SCORE_MARGIN]
    best = found[0] if found else {"scale": 1.0, "dx": 0.0, "dy": 0.0, "score": None, "gain": 0.0}
    return {**best, "shortlist": found}


# --------------------------------------------------------------------------------------------- viterbi
def viterbi(cost: np.ndarray, lags: np.ndarray, pins: dict[int, int] | None = None) -> np.ndarray:
    """Minimum-cost path over lag states; switching costs SWITCH_COST + SWITCH_PER_FRAME * |change|."""
    n, count = cost.shape
    trans = SWITCH_COST + SWITCH_PER_FRAME * np.abs(lags[:, None] - lags[None, :]).astype(np.float64)
    np.fill_diagonal(trans, 0.0)
    cost = cost.astype(np.float64)
    if pins:
        for row, state in pins.items():
            if 0 <= row < n:
                pinned = np.full(count, np.inf)
                pinned[state] = 0.0
                cost[row] = pinned
    back = np.zeros((n, count), np.int32)
    acc = cost[0].copy()
    columns = np.arange(count)
    for j in range(1, n):
        total = acc[:, None] + trans
        back[j] = np.argmin(total, axis=0)
        acc = total[back[j], columns] + cost[j]
    path = np.zeros(n, np.int32)
    path[-1] = int(np.argmin(acc))
    for j in range(n - 1, 0, -1):
        path[j - 1] = back[j, path[j]]
    return path


# ---------------------------------------------------------------------------------------------- result
@dataclass
class Alignment:
    rate: float
    ref_step: int
    dis_step: int
    phase: int
    lag: int
    similarity: float
    separation: float
    manual: bool
    offset_s: float | None
    events: list[dict[str, Any]]
    outside_reference: int
    ref_frames: list[int]
    dis_frames: list[int]
    pair_similarity: list[float]
    pair_low: list[bool]
    pair_ambiguous: list[bool]
    confidence: str
    registration: dict[str, Any] | None
    segments: list[dict[str, Any]]
    rate_conversion: dict[str, Any] | None
    method: str = "framealign-v2.1: active area, S+T features, windowed coarse search, Viterbi, excursion guard"
    audio_offset_s: float | None = None
    windows: list[dict[str, Any]] = field(default_factory=list)

    def to_json(self) -> dict[str, Any]:
        low = int(sum(self.pair_low))
        return {"rate": self.rate, "ref_step": self.ref_step, "dis_step": self.dis_step, "phase": self.phase,
                "lag": self.lag, "similarity": round(self.similarity, 4), "separation": round(self.separation, 4),
                "manual": self.manual, "offset_s": round(self.offset_s, 4) if self.offset_s is not None else None,
                "events": self.events, "outside_reference": self.outside_reference,
                "ref_frames": self.ref_frames, "dis_frames": self.dis_frames,
                "version": 2, "method": self.method, "confidence": self.confidence,
                "registration": self.registration, "segments": self.segments,
                "low_pairs": low, "ambiguous_pairs": int(sum(self.pair_ambiguous)),
                "rate_conversion": self.rate_conversion, "audio_offset_s": self.audio_offset_s}


def _grid(ref: Signatures, out: Signatures, allow_rate_conversion: bool) -> tuple[float, int, int, str]:
    rate_ref, rate_out = ref.rate, out.rate
    rate = min(rate_ref, rate_out)
    steps = {}
    integer = True
    for name, value in (("reference", rate_ref), ("output", rate_out)):
        ratio = value / rate
        if abs(ratio - round(ratio)) > .005 * ratio or round(ratio) > 4:
            integer = False
        steps[name] = round(ratio)
    if integer:
        return rate, steps["reference"], steps["output"], "integer"
    if not allow_rate_conversion:
        raise ValueError(
            f"frame rates {rate_ref:.3f} and {rate_out:.3f} fps (after deinterlacing) are not integer multiples. "
            "Frame-by-frame metrics cannot compare across a frame-rate conversion such as 25 to 29.97 fps or "
            "telecine; compare against a source at the output's rate, or allow rate conversion (nearest picture)")
    return rate_out, 1, 1, "convert"


def _confidence(similarity: np.ndarray, low: np.ndarray, windows: list[dict[str, Any]]) -> str:
    matched = similarity[np.isfinite(similarity) & (similarity > -1.5)]
    if not len(matched):
        return "low"
    median = float(np.median(matched))
    separation = max((w["separation"] for w in windows if w["similarity"] >= .6), default=0.0)
    low_share = float(np.mean(low)) if len(low) else 1.0
    if median >= .9 and separation >= .05 and low_share <= .01:
        return "high"
    if median >= .8 and low_share <= .2:
        return "medium"
    return "low"


def _span_rate(times: np.ndarray) -> float:
    """Picture rate from the longest regular run (more precise than the median step for rate conversion)."""
    times = np.asarray(times, dtype=np.float64)
    steps = np.diff(times)
    breaks = np.flatnonzero((steps <= 1e-4) | (steps > 1)) + 1
    bounds = [0, *breaks.tolist(), len(times)]
    lo, hi = max(zip(bounds, bounds[1:]), key=lambda b: b[1] - b[0])
    if hi - lo < 10 or times[hi - 1] <= times[lo]:
        return picture_rate(times)
    return float((hi - 1 - lo) / (times[hi - 1] - times[lo]))


def _prune_weak_switches(path: np.ndarray, cost: np.ndarray, valid: np.ndarray, pinned: set[int],
                         max_excursion: int = 0) -> np.ndarray:
    """Merge a segment into a neighbouring segment's lag when that lag matches it almost as well (relative evidence
    < WEAK_RATIO), weakest segment first; the first segment is tested too (a weak bias at the start must not shift
    every picture before the first real drop or repeat).

    Sub-frame motion (deinterlaced field pictures of scrolling detail, slow pans) makes the neighbouring lag look
    marginally better for long stretches; the switch penalty alone is outweighed by many tiny gains. `cost` is the
    normalised mismatch (section 2.1 step 7), so the test is scale free: on clean, regularly moving content (test
    patterns, pans) the wrong lag mismatches ~20-50x more than the right one even though both similarities are
    > 0.999, and the switch is kept.
    """
    path = path.copy()

    def weakness(lo: int, hi: int, own: int, other: int, ratio: float = WEAK_RATIO) -> float | None:
        """< 1 when lag `other` explains pictures lo..hi almost as well as their own lag."""
        both = valid[lo:hi, own] & valid[lo:hi, other]
        if both.sum() < max(1, (hi - lo) // 2):
            return None
        mine, alt = float(cost[lo:hi, own][both].mean()), float(cost[lo:hi, other][both].mean())
        return alt / (ratio * mine + .05)

    for _ in range(64):
        cuts = np.flatnonzero(np.diff(path)) + 1
        if not len(cuts):
            break
        bounds = [0, *cuts.tolist(), len(path)]
        segments = list(zip(bounds, bounds[1:]))
        weakest: tuple[float, int, int] | None = None
        for index, (lo, hi) in enumerate(segments):
            if any(lo <= p < hi for p in pinned):
                continue
            for neighbour in (index - 1, index + 1):  # the first segment can be the weak one too
                if not 0 <= neighbour < len(segments):
                    continue
                excursion = (0 < index < len(segments) - 1 and hi - lo <= max_excursion
                             and path[segments[index - 1][0]] == path[segments[index + 1][0]])
                value = weakness(lo, hi, path[lo], path[segments[neighbour][0]],
                                 EXCURSION_RATIO if excursion else WEAK_RATIO)
                if value is not None and value < 1 and (weakest is None or value < weakest[0]):
                    weakest = (value, index, neighbour)
        if weakest is None:
            break
        _, index, neighbour = weakest
        (lo, hi), (nlo, nhi) = segments[index], segments[neighbour]
        own, other = int(path[lo]), int(path[nlo])
        back = weakness(nlo, nhi, other, own)
        if back is not None and back < 1 and not any(nlo <= p < nhi for p in pinned):
            # mutually weak (both stretches barely tell the two lags apart): the lag with the lower total cost over
            # both wins, so a weak bias at the start cannot drag a long, slightly better stretch along
            first, last = min(lo, nlo), max(hi, nhi)
            span = valid[first:last, own] & valid[first:last, other]
            totals = {lag: float(cost[first:last, lag][span].sum()) for lag in (own, other)}
            path[first:last] = min(totals, key=totals.get)
        else:
            path[lo:hi] = other
    return path


def _segment_mean(cost: np.ndarray, path: np.ndarray, half: int) -> np.ndarray:
    """Running mean (+-half pictures) of every lag's cost, not crossing a lag change of the path."""
    out = np.empty(cost.shape, np.float64)
    cuts = np.flatnonzero(np.diff(path)) + 1
    for lo, hi in zip([0, *cuts.tolist()], [*cuts.tolist(), len(path)]):
        part = np.nan_to_num(cost[lo:hi].astype(np.float64), nan=OUTSIDE_COST)
        total = np.vstack([np.zeros((1, part.shape[1])), np.cumsum(part, axis=0)])
        index = np.arange(hi - lo)
        first, last = np.maximum(index - half, 0), np.minimum(index + half + 1, hi - lo)
        out[lo:hi] = (total[last] - total[first]) / (last - first)[:, None]
    return out


def _running_median(values: np.ndarray, size: int) -> np.ndarray:
    """Centred running median ignoring NaN (edges use the available neighbours)."""
    n = len(values)
    if n == 0:
        return values
    half = size // 2
    padded = np.concatenate([np.full(half, np.nan), values.astype(np.float64), np.full(half, np.nan)])
    view = np.lib.stride_tricks.sliding_window_view(padded, size)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)  # all-NaN windows (flat or outside) give NaN
        return np.nanmedian(view, axis=1)


def _normalised_cost(b: Features, sims: np.ndarray) -> np.ndarray:
    """Mismatch (1 - similarity) divided by the local picture step plus the local match noise, capped at NORM_CAP.

    Similarity saturates on clean, regularly moving content: with a test pattern, colour bars that scroll or a slow
    pan, the right lag scores 0.99999 and the neighbouring lag 0.9996, so 1 - similarity differs by ~3e-4 per picture
    and hundreds of pictures do not pay for one switch (the drop or repeat was then placed at the first picture or not
    at all). Dividing by the local scale (how much consecutive output pictures differ, plus how well the best lag
    matches) makes a one-picture offset cost ~1 per picture on any moving content, while static content (step ~ noise)
    stays near-equal for every lag and is still reported ambiguous.
    """
    n = len(b)
    rows = np.arange(n)
    mismatch = np.where(np.isfinite(sims) & (sims > -1.5), np.clip(1 - sims, 0, None), np.nan)
    if n > 1:
        step_sim = pair_similarity(b, b, rows, 1)  # output picture j against j + 1
        step = np.where(np.isfinite(step_sim) & (step_sim > -1.5), np.clip(1 - step_sim, 0, None), np.nan)
    else:
        step = np.full(n, np.nan)
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", RuntimeWarning)
        best = np.nanmin(mismatch, axis=1) if mismatch.shape[1] else np.full(n, np.nan)
    scale = _running_median(step, NORM_WINDOW) + _running_median(best, NORM_WINDOW)
    fallback = float(np.nanmedian(scale)) if np.isfinite(scale).any() else 1.0
    scale = np.where(np.isfinite(scale), scale, fallback)
    return np.minimum(mismatch / np.maximum(scale, NORM_FLOOR)[:, None], NORM_CAP)


def _solve(a: Features, b: Features, windows: list[dict[str, Any]], length_ref: int,
           anchor_grid: list[tuple[int, int]], min_similarity: float, rate: float = 0.0) -> dict[str, Any] | None:
    good = [w for w in windows if w["similarity"] >= min_similarity]
    candidates = {w["lag"] + d for w in good for d in range(-6, 7)}
    for o, r in anchor_grid:
        candidates.update(range(r - o - 2, r - o + 3))
    if not candidates:
        return None
    lags = np.asarray(sorted(candidates), dtype=np.int64)
    state = {int(lag): i for i, lag in enumerate(lags)}
    pins = {o: state[r - o] for o, r in anchor_grid}
    rows = np.arange(len(b))
    sims = np.stack([pair_similarity(a, b, rows, int(lag)) for lag in lags], axis=1)  # n x L
    norm = _normalised_cost(b, sims)
    cost = np.where(np.isnan(sims), OUTSIDE_COST, norm)
    cost = np.where(sims <= -1.5, FLAT_COST, cost)  # flat output picture: every lag looks the same
    path = _prune_weak_switches(viterbi(cost, lags, pins), cost, np.isfinite(sims) & (sims > -1.5), set(pins),
                                int(round(EXCURSION_S * rate)))
    chosen = lags[path]
    # Phases and registration are compared on the absolute mismatch: the normalised cost is ~1 for the best lag of
    # any noisy pairing, so it cannot tell a better crop or phase from a worse one.
    raw = np.where(sims <= -1.5, FLAT_COST, 1 - sims)
    chosen_cost = raw[rows, path]
    inside = ~np.isnan(sims[rows, path])
    total = float(chosen_cost[inside].mean()) if inside.any() else OUTSIDE_COST
    return {"lags": lags, "sims": sims, "cost": cost, "path": path, "chosen": chosen, "mean_cost": total,
            "windows": windows, "good": good}


def align(ref: Signatures, out: Signatures, *, manual_offset_s: float | None = None,
          anchors: list[tuple[int, int]] | None = None, search_s: float | None = None,
          allow_rate_conversion: bool = False, min_similarity: float = .6) -> Alignment:
    """Pair every output picture with a reference picture (reference index = output index + lag per picture)."""
    rate, k_ref, k_out, kind = _grid(ref, out, allow_rate_conversion)
    ref_box, out_box = active_area(ref.frames), active_area(out.frames)
    ref_active, out_active = _crop(ref.frames, ref_box), _crop(out.frames, out_box)
    options = []
    if kind == "integer":
        for phase in range(max(k_ref, k_out)):
            options.append((phase, np.arange(phase if k_ref > 1 else 0, len(ref), k_ref),
                            np.arange(phase if k_out > 1 else 0, len(out), k_out), None))
    else:
        out_rate = _span_rate(out.times)
        rel = ref.times - ref.times[0]
        count = int(rel[-1] * out_rate) + 2
        for quarter in range(4):
            target = (np.arange(count) + quarter / 4) / out_rate
            grid = np.clip(np.searchsorted(rel, target), 1, len(rel) - 1)
            grid = np.where(np.abs(rel[grid - 1] - target) <= np.abs(rel[grid] - target), grid - 1, grid)
            grid = grid[target <= rel[-1] + .5 / out_rate]
            options.append((quarter, grid, np.arange(len(out)), quarter / 4))
        rate = out_rate
    centre = radius = None
    if manual_offset_s is not None:
        centre, radius = int(round(manual_offset_s * rate)), max(2, int(round(rate)))
    elif search_s is not None:
        centre, radius = 0, max(2, int(round(search_s * rate)))
    best: dict[str, Any] | None = None
    top_any = -1.0
    for phase, r_idx, o_idx, sub in options:
        a, b = features(ref_active[r_idx]), features(out_active[o_idx])
        windows = coarse(a, b, rate, centre, radius)
        top_any = max([top_any] + [w["similarity"] for w in windows])
        anchor_grid = []
        for out_frame, ref_frame in anchors or []:
            o = int(np.argmin(np.abs(o_idx - int(out_frame))))
            r = int(np.argmin(np.abs(r_idx - int(ref_frame))))
            anchor_grid.append((o, r))
        solved = _solve(a, b, windows, len(r_idx), anchor_grid, min_similarity, rate)
        if solved is None:
            continue
        solved.update(phase=phase, r_idx=r_idx, o_idx=o_idx, sub=sub, a=a, b=b, anchor_grid=anchor_grid)
        if best is None or solved["mean_cost"] < best["mean_cost"] - 1e-6:
            best = solved
    if best is None:
        raise ValueError(
            f"automatic alignment is not reliable (match {top_any:.3f}): the content is static, repetitive or not "
            "the same programme. Check that the output was encoded from this source, or enter the offset manually")
    r_idx, o_idx, b = best["r_idx"], best["o_idx"], best["b"]
    registration = None
    every = [w["similarity"] for w in best["windows"]]
    poor = float(np.mean(np.asarray(every) < min_similarity)) if every else 1.0
    if every and (float(np.median(every)) < .9 or poor > .1):
        reg = register(ref_active[r_idx], b, best["windows"], rate)
        shortlist = reg.pop("shortlist", [])
        reg["applied"] = False
        uncropped = best
        for crop in shortlist:  # the windows choose their lags freely; only the full solve ties a crop to one path
            if crop["gain"] <= .03:
                continue
            box = _crop_box(*ref_active.shape[1:], crop["scale"], crop["dx"], crop["dy"])
            a2 = features(_crop(ref_active[r_idx], box))
            solved = _solve(a2, b, coarse(a2, b, rate, centre, radius), len(r_idx), uncropped["anchor_grid"],
                            min_similarity, rate)
            if solved and solved["mean_cost"] < min(uncropped["mean_cost"] - .01, best["mean_cost"]):
                solved.update({k: uncropped[k] for k in ("phase", "r_idx", "o_idx", "sub", "b", "anchor_grid")}, a=a2)
                best, reg = solved, {**crop, "applied": True}
        registration = reg
    windows, good, lags, sims, cost, path, chosen = (best[k] for k in ("windows", "good", "lags", "sims", "cost",
                                                                         "path", "chosen"))
    rows = np.arange(len(b))
    pair_sim = sims[rows, path]
    # Ambiguous: another lag explains the picture nearly as well, on the normalised cost (scale free, so a test
    # pattern one picture off is NOT ambiguous even though both similarities are > 0.999): per picture (repeats,
    # static and flat pictures) or over the surrounding pictures of the same segment (weak, biased evidence such as
    # sub-pixel pans or noisy low-detail content).
    mine = path[:, None] == np.arange(len(lags))[None, :]
    if len(lags) > 1:
        runner_up = np.where(mine, np.inf, cost).min(axis=1)
        smooth = _segment_mean(cost, path, NORM_WINDOW // 2)
        smooth_runner = np.where(mine, np.inf, smooth).min(axis=1)
        unsure = ((runner_up < AMBIGUOUS_RATIO * cost[rows, path] + AMBIGUOUS_MARGIN)
                  | (smooth_runner < WEAK_RATIO * smooth[rows, path] + .05))
    else:
        unsure = np.zeros(len(rows), bool)
    ref_grid = rows + chosen
    keep = (ref_grid >= 0) & (ref_grid < len(r_idx))
    dis_native = o_idx[rows[keep]]
    ref_native = r_idx[ref_grid[keep]]
    sim_kept = pair_sim[keep]
    flat = sim_kept <= -1.5
    ambiguous = flat | unsure[keep]
    low = ~flat & (np.nan_to_num(sim_kept, nan=-1) < LOW_SIMILARITY)
    events = []
    out_times = out.times
    discontinuity_at = {int(np.searchsorted(o_idx, d)) for d in out.discontinuities}
    cuts = np.flatnonzero(np.diff(chosen)) + 1
    for cut in cuts:
        delta = int(chosen[cut] - chosen[cut - 1])
        native = int(o_idx[cut])
        # FFmpeg itself smooths large TS timestamp resets, so an outage is also recognised by its size (>= 1 s).
        if delta > 0 and (delta >= rate or any(abs(cut - d) <= 1 for d in discontinuity_at)):
            kind_name, text = "jump", f"output resumes {delta} picture(s) later in the reference (outage)"
        else:
            kind_name = "missing" if delta > 0 else "repeated"
            text = f"{abs(delta)} picture(s) {'missing from' if delta > 0 else 'repeated in'} the output"
        events.append({"output_frame": native, "time": round(float(out_times[native] - out_times[0]), 3),
                       "frames": abs(delta), "kind": kind_name, "text": text})
    for d in sorted(discontinuity_at):
        if 0 < d < len(chosen) and not any(abs(d - int(c)) <= 1 for c in cuts):
            native = int(o_idx[d])
            events.append({"output_frame": native, "time": round(float(out_times[native] - out_times[0]), 3),
                           "frames": 0, "kind": "discontinuity",
                           "text": "timestamp discontinuity in the output (no picture missing)"})
    best_any = np.max(np.where(np.isnan(sims), -1, sims), axis=1)
    bad = (best_any < .5) & (best_any > -1.5)
    start = None
    for j in range(len(bad) + 1):
        if j < len(bad) and bad[j]:
            start = j if start is None else start
        elif start is not None:
            if j - start >= max(1, int(round(rate))):
                native = int(o_idx[start])
                events.append({"output_frame": native, "time": round(float(out_times[native] - out_times[0]), 3),
                               "frames": j - start, "kind": "unmatched",
                               "text": f"{j - start} output picture(s) not found in the reference"})
            start = None
    events.sort(key=lambda e: e["output_frame"])
    segments = []
    bounds = [0, *cuts.tolist(), len(chosen)]
    for lo, hi in zip(bounds, bounds[1:]):
        part = pair_sim[lo:hi]
        part = part[np.isfinite(part) & (part > -1.5)]
        inside = keep[lo:hi]
        segments.append({"out_from": int(o_idx[lo]), "out_to": int(o_idx[hi - 1]), "lag": int(chosen[lo]),
                         "kind": "match" if inside.any() else "outside",
                         "similarity": round(float(np.median(part)), 4) if len(part) else None,
                         "ambiguous_pct": round(100 * float(np.mean(unsure[lo:hi])), 2)})
    offset = None
    if len(ref_native):
        offset = float(ref.times[ref_native[0]] - ref.times[0] - (out.times[dis_native[0]] - out.times[0]))
    top = max(windows, key=lambda w: w["similarity"])
    dominant = max(good, key=lambda w: w["similarity"] + w["separation"]) if good else top
    return Alignment(
        rate=rate, ref_step=k_ref, dis_step=k_out, phase=int(best["phase"]), lag=int(dominant["lag"]),
        similarity=float(top["similarity"]), separation=float(dominant["separation"]),
        manual=manual_offset_s is not None, offset_s=offset, events=events,
        outside_reference=int((~keep).sum()), ref_frames=ref_native.tolist(), dis_frames=dis_native.tolist(),
        pair_similarity=[round(float(v), 4) if np.isfinite(v) and v > -1.5 else None for v in sim_kept],
        pair_low=low.tolist(), pair_ambiguous=ambiguous.tolist(),
        confidence=_confidence(sim_kept, low, windows), registration=registration, segments=segments,
        rate_conversion=({"method": "nearest reference picture", "reference_rate": round(ref.rate, 4),
                          "output_rate": round(rate, 4), "phase": best["sub"]} if kind == "convert" else None),
        windows=[{k: (round(v, 4) if isinstance(v, float) else v) for k, v in w.items()} for w in windows])


def cache_key(*parts: Any) -> str:
    return hashlib.sha1("|".join(map(str, parts)).encode()).hexdigest()
