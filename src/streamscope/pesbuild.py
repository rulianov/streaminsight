"""Cycle 25: builds the PES timing table and runs the offline PES timing checks (one pass over the PES records).

Called by `analyze_file` after `graphs()` (so EB_UNDERFLOW is known) and before `timing.report()`. The pass:
  * judges every PES of every PID against the interpolated STC (the offline DTS - PCR lead checks, PTS_PCR_TIMEBASE),
  * for the video and audio PIDs builds the row columns (packet, PTS, DTS, STC, flags, picture type, audio frames),
  * runs the checks that need the whole PID (display order, duplicates, audio continuity, drift, frame rate, reorder depth).
"""
from __future__ import annotations

import statistics
from bisect import bisect_left, bisect_right
from collections import Counter
from typing import Any

from . import pestable
from .timing import AUDIO_JITTER_MIN_TICKS, CHECKS, DRIFT_LIMIT_PPM, DRIFT_MIN_SPAN_S, DTS_TIMEBASE_LIMIT_S

PES_TABLE_VERSION = 1
PES_TABLE_MAX_ROWS = 100_000            # rows stored per PID, in decode order
PES_TABLE_MAX_PROBLEM_ROWS = 20_000     # after that: only rows with a code (plus one neighbour each side)
MAX_FIRST_PROBLEMS = 200
TIMED = ("video", "audio")
MAX_PTS_JUMP = 90000                    # 1 s: a larger PTS step starts a new display-order segment


def join_access_units(au_log: list[tuple[int, str, str | None]], offsets: list[tuple[int, int]]) -> dict[int, list[Any]]:
    """Assign each logged access unit to the PES whose ES byte range contains its first byte.

    offsets: [(ES offset at the PES start, PUSI packet index)] in stream order. Returns packet -> [type of the first AU that
    starts in the PES or "", structure, AUs started, frames started (a field pair is one frame), decode-order number of the
    first AU]."""
    rows: dict[int, list[Any]] = {packet: ["", None, 0, 0, None] for _, packet in offsets}
    starts = [o for o, _ in offsets]
    pending: dict[int, str] = {}
    for ordinal, (offset, kind, structure) in enumerate(au_log):
        k = bisect_right(starts, offset) - 1
        if k < 0:
            continue
        packet = offsets[k][1]
        row = rows[packet]
        if not row[2]:
            row[0], row[1], row[4] = kind, structure, ordinal
        row[2] += 1
        other = {"T": "B", "B": "T"}.get(structure or "")
        if other and pending.get(packet) == other:
            pending.pop(packet)                 # the second field of a complementary pair: the same frame
        else:
            row[3] += 1
            if structure in ("T", "B"):
                pending[packet] = structure
            else:
                pending.pop(packet, None)
    return rows


def _signed33(value: int) -> int:
    value &= (1 << 33) - 1
    return value - (1 << 33) if value > 1 << 32 else value


def _median(values: list[float]) -> float | None:
    return round(statistics.median(values), 3) if values else None


def _summary(values: list[float]) -> dict[str, float] | None:
    if not values:
        return None
    return {"min": round(min(values), 3), "median": round(statistics.median(values), 3), "max": round(max(values), 3)}


def build_pes_table(analyzer: Any, au_info: dict[int, dict[int, list[Any]]], audio_rows: dict[int, dict[int, tuple[int, int, int | None]]],
                    video_scan: dict[int, dict[str, Any]], reorder: dict[int, int | None]) -> dict[str, Any]:
    from .analyzer import PCR_WRAP  # local: analyzer imports this module lazily
    pids: dict[str, Any] = {}
    stats_by_pid: dict[int, dict[str, Any]] = {}
    for pid in sorted(analyzer.pes_records):
        stream = analyzer.streams.get(pid)
        records = analyzer.pes_records[pid]
        if not stream or not records:
            continue
        collect = stream["kind"] in TIMED
        info = _pass(analyzer, pid, stream, records, collect, au_info.get(pid), audio_rows.get(pid), video_scan.get(pid) or {},
                     reorder.get(pid), PCR_WRAP)
        if collect and info is not None:
            pids[str(pid)] = info["meta"]
            stats_by_pid[pid] = info
    return {"version": PES_TABLE_VERSION, "max_rows_per_pid": PES_TABLE_MAX_ROWS, "pids": pids,
            "av": _av_block(analyzer, stats_by_pid)}


def _av_block(analyzer: Any, infos: dict[int, dict[str, Any]]) -> list[dict[str, Any]]:
    out = []
    programs: dict[Any, dict[str, int]] = {}
    for pid, info in infos.items():
        meta = info["meta"]
        slot = programs.setdefault(meta["program_number"], {})
        slot.setdefault(meta["kind"], pid)
    for number, slot in programs.items():
        if "video" not in slot or "audio" not in slot:
            continue
        video, audio = infos[slot["video"]], infos[slot["audio"]]
        offset = None
        if video["first_pts"] is not None and audio["first_pts"] is not None:
            offset = round(_signed33(audio["first_pts"] - video["first_pts"]) / 90, 3)
        skew = None
        a, v = audio["meta"]["dts_stc_ms"], video["meta"]["dts_stc_ms"]
        if a and v:
            skew = round(a["median"] - v["median"], 3)
        out.append({"program_number": number, "video_pid": slot["video"], "audio_pid": slot["audio"],
                    "start_offset_ms": offset, "lead_skew_ms": skew, "audio_drift_ppm": audio["meta"]["drift_ppm"]})
    return out


def _pass(analyzer: Any, pid: int, stream: dict[str, Any], records: list[list[Any]], collect: bool, au: dict[int, list[Any]] | None,
          arows: dict[int, tuple[int, int, int | None]] | None, scan: dict[str, Any], declared: int | None,
          wrap: int) -> dict[str, Any] | None:
    record_code = analyzer.timing.record
    clock = analyzer._stream_clock(pid)
    kind = stream["kind"]
    half_wrap = wrap // 2
    n = len(records)
    frame_rate = scan.get("frame_rate") if kind == "video" else None
    frame_ticks = round(90000 / frame_rate) if frame_rate else None

    pkts: list[int] = []
    sizes: list[int] = []
    pts_col: list[Any] = []
    dts_col: list[Any] = []
    stc_col: list[Any] = []
    t_col: list[Any] = []
    flags_col: list[int] = []
    lead_ms: list[float] = []
    pts_stc_ms: list[float] = []
    pd_ms: list[float] = []
    first_pts = None
    pts_coded = dts_coded = 0
    prev_seg = None
    seg_drift: dict[int, list[float]] = {}   # segment -> [n, sx, sy, sxx, sxy, x_first, x_last, y0, last_row]
    # video
    type_col: list[str] = []
    st_col: list[Any] = []
    aus_col: list[int] = []
    dec_col: list[Any] = []
    types: Counter[str] = Counter()
    aus_total = 0
    prev_row_started = False
    prev_pts = None
    prev_field: str | None = None
    max_pd, max_pd_row = None, 0
    # audio
    frames_col: list[Any] = []
    samples_col: list[Any] = []
    prev_audio: tuple[int, int, int, float] | None = None   # (pts, samples, rate, frame duration in ticks)
    frames_hist: Counter[int] = Counter()
    rates: Counter[int] = Counter()
    spf: Counter[int] = Counter()
    video_stream = kind == "video"

    for i, r in enumerate(records):
        packet, size, pts, dtsc = r[0], r[2], r[3], r[4]
        hit = clock.at(packet) if clock else None
        flags = r[5]
        stc27 = None
        if hit is not None:
            stc27, t, seg = hit
            if prev_seg is not None and seg != prev_seg:
                flags |= 8
            prev_seg = seg
        dts = pts if dtsc is None else dtsc
        if pts is not None:
            if first_pts is None:
                first_pts = pts
            if stc27 is not None:
                delta = (dts * 300 - stc27) % wrap
                if delta > half_wrap:
                    delta -= wrap
                delay = delta / 27_000_000
                if abs(delay) > DTS_TIMEBASE_LIMIT_S:
                    record_code("PTS_PCR_TIMEBASE", pid, packet, t, delay * 1000)
                else:
                    analyzer._lead_check(pid, delay, packet, t)
                if collect:
                    lead_ms.append(delay * 1000)
                    p = (pts * 300 - stc27) % wrap
                    pts_stc_ms.append((p - wrap if p > half_wrap else p) / 27_000)
                    # drift accumulators: PTS - STC (ticks, relative to the segment's first row) against stream time
                    y = _signed33(pts - stc27 // 300)
                    acc = seg_drift.get(seg)
                    if acc is None:
                        acc = seg_drift[seg] = [0, 0.0, 0.0, 0.0, 0.0, t, t, y, i]
                    x, yy = t - acc[5], y - acc[7]
                    acc[0] += 1
                    acc[1] += x
                    acc[2] += yy
                    acc[3] += x * x
                    acc[4] += x * yy
                    acc[6], acc[8] = t, i
        if not collect:
            continue
        pkts.append(packet)
        sizes.append(max(size - r[6], 0) if r[6] else max(size - 9, 0))
        pts_col.append(pts)
        dts_col.append(dtsc)
        stc_col.append(None if stc27 is None else stc27 // 300)
        t_col.append(None if stc27 is None else round(t, 4))
        flags_col.append(flags)
        if pts is not None:
            pts_coded += 1
        if dtsc is not None:
            dts_coded += 1
            pd = _signed33(pts - dtsc) if pts is not None else None
            if pd is not None:
                pd_ms.append(pd / 90)
                if max_pd is None or pd > max_pd:
                    max_pd, max_pd_row = pd, i
        if video_stream:
            a = au.get(packet) if au is not None else None
            if a is not None:
                type_col.append(a[0])
                st_col.append(a[1])
                aus_col.append(a[2])
                dec_col.append(a[4])
                if a[2]:
                    types[a[0]] += 1
                    aus_total += a[2]
                if pts is None and a[2] and "PES_HEADER_ERROR" not in analyzer.row_codes.get((pid, packet), ()):
                    record_code("PES_NO_PTS", pid, packet, None if stc27 is None else t, 0)
                if pts is not None and not a[2]:
                    record_code("PTS_WITHOUT_AU", pid, packet, None if stc27 is None else t, 0)
                if a[3] > 1:
                    record_code("MULTIPLE_AU_PER_PES", pid, packet, None if stc27 is None else t, a[3], expected=1)
                if (a[2] and prev_row_started and pts is not None and pts == prev_pts
                        and not (a[1] in ("T", "B") and prev_field in ("T", "B") and a[1] != prev_field)):
                    record_code("PTS_DUPLICATE", pid, packet, None if stc27 is None else t, 0)
                prev_row_started = bool(a[2])
                prev_pts = pts
                prev_field = a[1]
        elif arows is not None:
            a = arows.get(packet)
            if a is not None:
                frames_col.append(a[0])
                samples_col.append(a[1])
                frames_hist[a[0]] += 1
                if a[2]:
                    rates[a[2]] += 1
                if a[0]:
                    spf[a[1] // a[0]] += 1
            else:
                frames_col.append(None)
                samples_col.append(None)
            if a is not None and a[0] and a[1] and a[2] and pts is not None:
                if prev_audio is not None:
                    ppts, psamples, prate, pdur = prev_audio
                    err = _signed33(pts - ppts) - psamples * 90000 / prate
                    half = pdur / 2
                    ts = None if stc27 is None else t
                    if abs(err) < 90000:
                        if err >= half:
                            record_code("AUDIO_PTS_GAP", pid, packet, ts, err / 90)
                        elif err <= -half:
                            record_code("AUDIO_PTS_OVERLAP", pid, packet, ts, err / 90, higher_is_worse=False)
                        elif abs(err) > AUDIO_JITTER_MIN_TICKS:
                            record_code("AUDIO_PTS_JITTER", pid, packet, ts, err / 90)
                prev_audio = (pts, a[1], a[2], a[1] / a[0] * 90000 / a[2])
            else:
                prev_audio = None
    if not collect:
        return {}
    codec = stream["stream_type_name"]
    meta: dict[str, Any] = {
        "pid": pid, "kind": kind, "codec": codec, "program_number": stream.get("program_number"),
        "pcr_pid": (analyzer.pmts.get(stream.get("program_number")) or {}).get("pcr_pid", analyzer.pcr_pid),
        "stc_source": "interpolated" if clock else "none",
        "rows_total": n, "pts_coded": pts_coded, "dts_coded": dts_coded,
        "dts_stc_ms": _summary(lead_ms), "pts_stc_ms": _summary(pts_stc_ms),
        "pts_dts_ms": ({"min": round(min(pd_ms), 3), "max": round(max(pd_ms), 3)} if pd_ms else None),
        "lead_median_out_of_range": bool(lead_ms) and not 0 <= statistics.median(lead_ms) <= 10_000,
    }
    # --- drift: slope of (PTS - STC) over the stream time of each PCR segment of at least 60 s
    drift_ppm = None
    for acc in seg_drift.values():
        count, sx, sy, sxx, sxy, x0, x1, _y0, last_row = acc
        if x1 - x0 < DRIFT_MIN_SPAN_S or count < 3:
            continue
        denom = count * sxx - sx * sx
        if denom <= 0:
            continue
        ppm = (count * sxy - sx * sy) / denom / 90000 * 1e6
        if drift_ppm is None or abs(ppm) > abs(drift_ppm):
            drift_ppm = ppm
        if kind == "audio" and abs(ppm) > DRIFT_LIMIT_PPM:
            record_code("TIMESTAMP_STC_DRIFT", pid, pkts[last_row], t_col[last_row], ppm, expected=0)
    meta["drift_ppm"] = None if drift_ppm is None else round(drift_ppm, 3)

    if video_stream:
        _video_checks(analyzer, pid, scan, meta, pkts, pts_col, dts_col, t_col, au is not None, types, aus_total, frame_rate,
                      frame_ticks, max_pd, max_pd_row, declared, aus_col, record_code)
    else:
        rate = rates.most_common(1)[0][0] if rates else None
        meta.update({"sample_rate": rate, "samples_per_frame": spf.most_common(1)[0][0] if spf else None,
                     "frames_per_pes": {str(k): v for k, v in sorted(frames_hist.items(), key=lambda kv: (kv[0] is None, kv[0]))
                                        if k is not None}})
    # --- row codes
    codes: dict[int, list[str]] = {}
    problems: Counter[str] = Counter()
    first_problems: list[dict[str, Any]] = []
    rc = analyzer.row_codes
    for (cpid, packet), listed in rc.items():
        if cpid != pid:
            continue
        i = bisect_left(pkts, packet)
        if i < n and pkts[i] == packet:
            codes[i] = listed
            problems.update(listed)
    for i in sorted(codes):
        for code in codes[i]:
            if len(first_problems) < MAX_FIRST_PROBLEMS:
                first_problems.append({"n": i, "packet": pkts[i], "code": code, "p": _priority(code)})
    meta["problems"] = dict(problems)
    meta["first_problems"] = first_problems
    # --- display order (video): rank of the unwrapped PTS inside each timestamp segment
    disp = _display_order(pts_col, aus_col if video_stream and au is not None else None) if video_stream else None
    # --- rows to store
    if n <= PES_TABLE_MAX_ROWS:
        keep = list(range(n))
    else:
        extra: set[int] = set()
        for i in sorted(codes):
            if i >= PES_TABLE_MAX_ROWS:
                extra.update(j for j in (i - 1, i, i + 1) if PES_TABLE_MAX_ROWS <= j < n)
                if len(extra) >= PES_TABLE_MAX_PROBLEM_ROWS:
                    break
        keep = list(range(PES_TABLE_MAX_ROWS)) + sorted(extra)[:PES_TABLE_MAX_PROBLEM_ROWS]
    meta["rows_stored"] = len(keep)
    meta["truncated"] = len(keep) < n

    def pick(column: list[Any]) -> list[Any]:
        return column if len(keep) == n else [column[i] for i in keep]

    columns: dict[str, Any] = {"n": keep if len(keep) != n else list(range(n)), "packet": pick(pkts), "bytes": pick(sizes),
                               "pts": pick(pts_col), "dts": pick(dts_col), "stc": pick(stc_col), "t": pick(t_col),
                               "f": pick(flags_col)}
    packets_per = [r[7] for r in records]
    columns["pkts"] = pick(packets_per)
    if video_stream:
        if au is not None:
            columns.update({"type": pick(type_col), "st": pick(st_col), "aus": pick(aus_col), "dec": pick(dec_col)})
        columns["disp"] = pick(disp)
    elif arows is not None:
        columns.update({"frames": pick(frames_col), "samples": pick(samples_col)})
    position = {i: p for p, i in enumerate(keep)}
    columns["codes"] = {str(position[i]): v for i, v in codes.items() if i in position}
    meta["data"] = pestable.encode(columns)
    return {"first_pts": first_pts, "meta": meta}


def _priority(code: str) -> int:
    return CHECKS[code][0]


def _display_order(pts_col: list[Any], aus: list[int] | None) -> list[Any]:
    """Display number of each row: rank of its unwrapped PTS inside a timestamp segment, plus the rows of earlier segments."""
    n = len(pts_col)
    disp: list[Any] = [None] * n
    base = 0
    segment: list[tuple[int, int]] = []   # (unwrapped PTS, row)
    previous = None
    unwrapped = 0

    def flush() -> None:
        nonlocal base
        for rank, (_, row) in enumerate(sorted(segment)):
            disp[row] = base + rank
        base += len(segment)
        segment.clear()

    for i in range(n):
        pts = pts_col[i]
        if pts is None or (aus is not None and not aus[i]):
            continue
        if previous is None:
            unwrapped = pts
        else:
            step = _signed33(pts - previous)
            if abs(step) > MAX_PTS_JUMP:
                flush()
                unwrapped = pts
            else:
                unwrapped += step
        previous = pts
        segment.append((unwrapped, i))
    flush()
    return disp


def _video_checks(analyzer: Any, pid: int, scan: dict[str, Any], meta: dict[str, Any], pkts: list[int], pts_col: list[Any],
                  dts_col: list[Any], t_col: list[Any], has_au: bool, types: Counter[str], aus_total: int,
                  frame_rate: float | None, frame_ticks: int | None, max_pd: int | None, max_pd_row: int,
                  declared: int | None, aus_col: list[int], record_code: Any) -> None:
    field_coded = bool(scan.get("field_pictures"))
    meta.update({"frame_rate": frame_rate, "frame_ticks": frame_ticks, "field_coded": field_coded,
                 "scan_type": scan.get("scan_type"), "reorder_declared": declared,
                 "reorder_max_frames": round(max_pd / frame_ticks, 3) if max_pd is not None and frame_ticks else None,
                 "types": dict(types), "aus": aus_total if has_au else None})
    steps = analyzer.video_steps.get(pid) or []
    if frame_ticks and len(steps) >= 3:
        counts = Counter(step for _, _, step in steps)
        frequent = [s for s, c in counts.items() if c >= len(steps) * 0.1]
        expected = [frame_ticks, 1.5 * frame_ticks]
        if field_coded or scan.get("scan_type") == "interlaced":
            expected.append(frame_ticks / 2)
        if not any(abs(f - e) <= 1.5 for f in frequent for e in expected):
            common, (index, now, _) = counts.most_common(1)[0][0], steps[0]
            record_code("FRAME_RATE_MISMATCH", pid, index, now, common / 90, expected=frame_ticks / 90)
    if declared is not None and frame_ticks and max_pd is not None and max_pd > (declared + 1) * frame_ticks + 1:
        record_code("REORDER_DEPTH", pid, pkts[max_pd_row], t_col[max_pd_row], max_pd / frame_ticks, expected=declared)
