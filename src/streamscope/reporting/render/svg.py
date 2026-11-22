"""Server-side inline SVG charts for HTML, email preview and PDF (WeasyPrint renders inline SVG natively).

Pure functions, no dependencies, deterministic output (coordinates rounded to 0.1 px), so charts can be golden-tested.
Every chart returns `Markup` to pass to `html.figure()`. Colours are presentation attributes from the light print theme
plus `rc-*` classes that the screen dark block of `theme.stylesheet()` overrides. Each chart has a <title> and, for 2+
series, a legend; series 5+ are dashed as a second encoding. Bars and timeline segments carry a native <title> tooltip.

    line_chart(series, x_kind="time", tz="America/New_York", y_label="Mb/s", thresholds=[(93, "pass")])
    bar_chart(["in1", "in2"], [BarSeries("Availability", [99.9, 97.1])], horizontal=True, unit="%", digits=2)
    cdf_chart([("enc 1", vmaf_values), ("enc 2", other_values)], thresholds=[(93, "pass")])
    timeline_chart([("in1", [(t0, t1, "down")])], start, end, tz="UTC")
"""
from __future__ import annotations

import bisect
import datetime as _dt
import html as _html
import math
from dataclasses import dataclass
from typing import Any, Iterable, Sequence

from . import theme
from .html import Markup
from .model import clean_text, fmt_duration, local_dt, zone

FONT_PX = 11
CHAR_W = 6.2  # average advance at 11 px, for layout estimates
TIME_STEPS = (1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 604800)


@dataclass
class Series:
    name: str
    points: Sequence[tuple[float, float | None]]  # (x, y); y None breaks the line
    color: str | None = None  # default: palette slot by position


@dataclass
class BarSeries:
    name: str
    values: Sequence[float | None]
    color: str | None = None


def _e(text: Any) -> str:
    return _html.escape(clean_text("" if text is None else str(text)), quote=True)


def _n(value: float) -> str:
    """Compact deterministic coordinate."""
    text = f"{value:.1f}"
    return text[:-2] if text.endswith(".0") else ("0" if text == "-0" else text)


def _finite(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


# ---------------------------------------------------------------- scales and ticks


def nice_ticks(lo: float, hi: float, count: int = 5) -> list[float]:
    if not (_finite(lo) and _finite(hi)):
        return [0.0, 1.0]
    if hi < lo:
        lo, hi = hi, lo
    if hi == lo:
        pad = abs(lo) * 0.1 or 1.0
        lo, hi = lo - pad, hi + pad
    raw_step = (hi - lo) / max(1, count)
    mag = 10 ** math.floor(math.log10(raw_step))
    step = next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw_step)
    start = math.floor(lo / step + 1e-9) * step
    stop = math.ceil(hi / step - 1e-9) * step
    ticks, k = [], 0
    while start + k * step <= stop + step * 1e-6 and k < 50:
        ticks.append(round(start + k * step, 10))
        k += 1
    return ticks


def _tick_label(value: float, step: float) -> str:
    text = repr(round(step, 10))
    digits = 0 if "e" in text or text.endswith(".0") or "." not in text else len(text.split(".")[1])
    return f"{value:,.{digits}f}"


def time_ticks(lo: float, hi: float, tz: Any, count: int = 6) -> list[tuple[float, str]]:
    """Ticks on wall-clock boundaries in `tz` (DST aware), labels HH:MM, MM-DD HH:MM at day changes, MM-DD, or YYYY-MM."""
    tzinfo = tz if isinstance(tz, _dt.tzinfo) else zone(tz)
    span = max(1.0, hi - lo)
    if span > 120 * 86400:
        first = local_dt(lo, tzinfo)
        months = (local_dt(hi, tzinfo).year - first.year) * 12 + local_dt(hi, tzinfo).month - first.month + 1
        every = max(1, math.ceil(months / count))
        out, y, m = [], first.year, first.month
        for _ in range(months + 1):
            t = _dt.datetime(y, m, 1, tzinfo=tzinfo).timestamp()
            if lo <= t <= hi and (m - 1) % every == 0:
                out.append((t, f"{y}-{m:02d}"))
            m += 1
            if m > 12:
                y, m = y + 1, 1
        return out
    step = next((s for s in TIME_STEPS if span / s <= count), TIME_STEPS[-1])
    start_local = local_dt(lo, tzinfo).replace(tzinfo=None)
    if step >= 86400:
        cursor = _dt.datetime(start_local.year, start_local.month, start_local.day)
        if step == 604800:
            cursor -= _dt.timedelta(days=cursor.weekday())  # weeks start Monday
    else:
        day = _dt.datetime(start_local.year, start_local.month, start_local.day)
        secs = (start_local - day).total_seconds()
        cursor = day + _dt.timedelta(seconds=math.floor(secs / step) * step)
    out, last_day = [], None
    for _ in range(400):
        t = cursor.replace(tzinfo=tzinfo).timestamp()
        if t > hi:
            break
        if t >= lo and local_dt(t, tzinfo).replace(tzinfo=None) == cursor:  # skip wall times a DST jump removed
            if step >= 86400:
                label = cursor.strftime("%m-%d")
            elif step < 60:
                label = cursor.strftime("%H:%M:%S")
            elif last_day is not None and cursor.date() != last_day or (last_day is None and span > 86400):
                label = cursor.strftime("%m-%d %H:%M")
            else:
                label = cursor.strftime("%H:%M")
            last_day = cursor.date()
            out.append((t, label))
        cursor += _dt.timedelta(seconds=step)
    return out


def downsample_minmax(points: Sequence[tuple[float, float | None]], max_points: int = 1500) -> list[tuple[float, float | None]]:
    """Reduce to about `max_points` keeping each bucket's min and max (in x order), so drops stay visible. A gap
    (y None or not finite) splits the series into runs; each run is reduced on its own and the gaps are kept."""
    pts = list(points)
    if len(pts) <= max_points or max_points < 4:
        return pts
    runs: list[list[tuple[float, float]]] = [[]]
    gaps: list[tuple[float, None]] = []
    for x, y in pts:
        if _finite(y):
            runs[-1].append((x, y))
        elif runs[-1]:
            gaps.append((x, None))
            runs.append([])
    if not runs[-1]:
        runs.pop()
    total = sum(len(r) for r in runs) or 1
    out: list[tuple[float, float | None]] = []
    for index, run in enumerate(runs):
        budget = max(2, int(max_points * len(run) / total))
        if len(run) <= budget:
            out.extend(run)
        else:
            buckets = budget // 2
            size = len(run) / buckets
            for k in range(buckets):
                chunk = run[int(k * size):int((k + 1) * size)]
                if not chunk:
                    continue
                lo = min(chunk, key=lambda p: p[1])
                hi = max(chunk, key=lambda p: p[1])
                out.extend([lo] if lo is hi else sorted((lo, hi), key=lambda p: p[0]))
        if index < len(gaps):
            out.append(gaps[index])
    return out


# ---------------------------------------------------------------- frame pieces


def _svg_open(width: int, height: int, title: str) -> list[str]:
    return [f'<svg xmlns="http://www.w3.org/2000/svg" class="rc" width="{width}" height="{height}" '
            f'viewBox="0 0 {width} {height}" role="img" aria-label="{_e(title)}" '
            f'font-family="{_e(theme.FONT)}" font-size="{FONT_PX}">',
            f"<title>{_e(title)}</title>",
            f'<rect class="rc-bg" x="0" y="0" width="{width}" height="{height}" fill="#ffffff"/>']


def _legend_rows(names: Sequence[str], width: float) -> int:
    if len(names) < 2:
        return 0
    rows, x = 1, 0.0
    for name in names:
        w = 18 + min(len(name), 40) * CHAR_W + 14
        if x + w > width and x > 0:
            rows, x = rows + 1, 0.0
        x += w
    return rows


def _legend(items: Sequence[tuple[str, str, int | None, str]], x0: float, y0: float, width: float, kind: str) -> list[str]:
    """items: (name, colour, palette slot or None, dash). kind 'line' draws a short line, 'fill' a square."""
    if len(items) < 2:
        return []
    out, x, y = ['<g class="rc-legend">'], x0, y0
    for name, color, slot, dash in items:
        label = name if len(name) <= 40 else name[:39] + "…"
        w = 18 + len(label) * CHAR_W + 14
        if x + w > x0 + width and x > x0:
            x, y = x0, y + 16
        cls = f" rc-s{slot}" if slot is not None else ""
        if kind == "line":
            d = f' stroke-dasharray="{dash}"' if dash else ""
            out.append(f'<line class="rc-line{cls}" x1="{_n(x)}" y1="{_n(y)}" x2="{_n(x + 14)}" y2="{_n(y)}" '
                       f'stroke="{color}" stroke-width="2"{d}/>')
        else:
            out.append(f'<rect class="rc-fill{cls}" x="{_n(x + 2)}" y="{_n(y - 5)}" width="10" height="10" rx="2" fill="{color}"/>')
        out.append(f'<text class="rc-text" x="{_n(x + 18)}" y="{_n(y + 4)}" fill="{theme.INK}">{_e(label)}</text>')
        x += w
    out.append("</g>")
    return out


def _slot(color: str | None, index: int) -> tuple[str, int | None, str]:
    if color:
        return color, None, ""
    return theme.series_color(index), index % len(theme.SERIES), theme.DASHES[index % len(theme.DASHES)]


def _y_axis(ticks: Sequence[float], ys, left: float, right: float, label: str, fmt) -> list[str]:
    out = []
    for t in ticks:
        y = ys(t)
        out.append(f'<line class="rc-grid" x1="{_n(left)}" y1="{_n(y)}" x2="{_n(right)}" y2="{_n(y)}" stroke="{theme.GRID}"/>')
        out.append(f'<text class="rc-muted" x="{_n(left - 6)}" y="{_n(y + 4)}" text-anchor="end" fill="{theme.MUTED}">'
                   f"{_e(fmt(t))}</text>")
    if label:
        mid = (ys(ticks[0]) + ys(ticks[-1])) / 2
        out.append(f'<text class="rc-muted" x="12" y="{_n(mid)}" text-anchor="middle" fill="{theme.MUTED}" '
                   f'transform="rotate(-90 12 {_n(mid)})">{_e(label)}</text>')
    return out


def _x_ticks(xs, ticks: Sequence[tuple[float, str]], top: float, bottom: float, grid: bool) -> list[str]:
    out = []
    for value, label in ticks:
        x = xs(value)
        if grid:
            out.append(f'<line class="rc-grid" x1="{_n(x)}" y1="{_n(top)}" x2="{_n(x)}" y2="{_n(bottom)}" stroke="{theme.GRID}"/>')
        out.append(f'<line class="rc-axis" x1="{_n(x)}" y1="{_n(bottom)}" x2="{_n(x)}" y2="{_n(bottom + 4)}" stroke="{theme.AXIS}"/>')
        out.append(f'<text class="rc-muted" x="{_n(x)}" y="{_n(bottom + 16)}" text-anchor="middle" fill="{theme.MUTED}">{_e(label)}</text>')
    return out


def _empty(width: int, height: int, title: str, message: str) -> Markup:
    parts = _svg_open(width, height, title)
    parts.append(f'<text class="rc-muted" x="{width / 2:.0f}" y="{height / 2:.0f}" text-anchor="middle" fill="{theme.MUTED}">'
                 f"{_e(message)}</text></svg>")
    return Markup("".join(parts))


# ---------------------------------------------------------------- line chart


def line_chart(series: Sequence[Series], *, title: str = "", width: int = 720, height: int = 260, x_kind: str = "number",
               tz: Any = None, x_label: str = "", y_label: str = "", y_min: float | None = None, y_max: float | None = None,
               thresholds: Sequence[tuple[float, str]] = (), digits: int | None = None, max_points: int = 1500,
               x_min: float | None = None, x_max: float | None = None, step: bool = False,
               vlines: Sequence[tuple[float, str]] = ()) -> Markup:
    """Lines over a numeric or time x axis (`x_kind="time"`: x in epoch seconds, ticks in `tz`). One y axis only.
    `thresholds` draws dashed horizontal reference lines with a label, `vlines` vertical ones at x values.
    `step=True` draws a step-after line."""
    if x_kind not in ("number", "time"):
        raise ValueError("x_kind must be number or time")
    title = title or "Line chart"
    prepared = [(s, downsample_minmax(s.points, max_points)) for s in series]
    xs_all = [p[0] for _, pts in prepared for p in pts if _finite(p[0])]
    ys_all = [p[1] for _, pts in prepared for p in pts if _finite(p[1])]
    if not xs_all or not ys_all:
        return _empty(width, height, title, "No data")
    x0 = min(xs_all) if x_min is None else x_min
    x1 = max(xs_all) if x_max is None else x_max
    if x1 == x0:
        x1 = x0 + 1
    lo = min(ys_all + [t[0] for t in thresholds]) if y_min is None else y_min
    hi = max(ys_all + [t[0] for t in thresholds]) if y_max is None else y_max
    ticks = nice_ticks(lo, hi)
    if y_min is not None:
        ticks = [t for t in ticks if t >= y_min] or [y_min]
        if ticks[0] > y_min:
            ticks.insert(0, y_min)
    if y_max is not None:
        ticks = [t for t in ticks if t <= y_max]
        if not ticks or ticks[-1] < y_max:
            ticks.append(y_max)
    ylo, yhi = ticks[0], ticks[-1]
    if yhi == ylo:
        yhi = ylo + 1
    step_y = (ticks[1] - ticks[0]) if len(ticks) > 1 else 1
    fmt = (lambda v: f"{v:,.{digits}f}") if digits is not None else (lambda v: _tick_label(v, step_y))
    names = [s.name for s in series]
    label_w = max(len(fmt(t)) for t in ticks) * CHAR_W
    left = 14 + (16 if y_label else 0) + label_w
    right = width - 14
    leg_rows = _legend_rows(names, right - left)
    top = 10
    bottom = height - 26 - (16 if x_label else 0) - leg_rows * 16 - (6 if leg_rows else 0)
    xs = lambda v: left + (v - x0) / (x1 - x0) * (right - left)  # noqa: E731
    ys = lambda v: bottom - (min(max(v, ylo), yhi) - ylo) / (yhi - ylo) * (bottom - top)  # noqa: E731
    out = _svg_open(width, height, title)
    out += _y_axis(ticks, ys, left, right, y_label, fmt)
    if x_kind == "time":
        xt = time_ticks(x0, x1, tz)
    else:
        nt = [t for t in nice_ticks(x0, x1, 6) if x0 - 1e-9 <= t <= x1 + 1e-9]
        st = (nt[1] - nt[0]) if len(nt) > 1 else 1
        xt = [(t, _tick_label(t, st)) for t in nt]
    out += _x_ticks(xs, xt, top, bottom, grid=False)
    out.append(f'<line class="rc-axis" x1="{_n(left)}" y1="{_n(bottom)}" x2="{_n(right)}" y2="{_n(bottom)}" stroke="{theme.AXIS}"/>')
    for value, label in thresholds:
        if ylo <= value <= yhi:
            y = ys(value)
            out.append(f'<line class="rc-thr" x1="{_n(left)}" y1="{_n(y)}" x2="{_n(right)}" y2="{_n(y)}" stroke="{theme.STATUS["warn"][0]}" '
                       f'stroke-dasharray="4 3"/>')
            out.append(f'<text class="rc-thr-t" x="{_n(right - 2)}" y="{_n(y - 3)}" text-anchor="end" font-size="10" '
                       f'fill="{theme.STATUS["warn"][0]}">{_e(label)}</text>')
    for value, label in vlines:
        if x0 <= value <= x1:
            x = xs(value)
            out.append(f'<line class="rc-thr" x1="{_n(x)}" y1="{_n(top)}" x2="{_n(x)}" y2="{_n(bottom)}" '
                       f'stroke="{theme.STATUS["warn"][0]}" stroke-dasharray="4 3"/>')
            out.append(f'<text class="rc-thr-t" x="{_n(x + 3)}" y="{_n(top + 10)}" font-size="10" '
                       f'fill="{theme.STATUS["warn"][0]}">{_e(label)}</text>')
    items = []
    for index, (s, pts) in enumerate(prepared):
        color, slot, dash = _slot(s.color, index)
        items.append((s.name, color, slot, dash))
        segments, current = [], []
        prev_y = None
        for x, y in pts:
            if not (_finite(x) and _finite(y)):
                if current:
                    segments.append(current)
                current, prev_y = [], None
                continue
            if step and prev_y is not None:
                current.append(f"{_n(xs(x))},{_n(ys(prev_y))}")
            current.append(f"{_n(xs(x))},{_n(ys(y))}")
            prev_y = y
        if current:
            segments.append(current)
        cls = f" rc-s{slot}" if slot is not None else ""
        d = f' stroke-dasharray="{dash}"' if dash else ""
        for seg in segments:
            if len(seg) == 1:
                cx, cy = seg[0].split(",")
                out.append(f'<circle class="rc-fill{cls}" cx="{cx}" cy="{cy}" r="2" fill="{color}"/>')
            else:
                out.append(f'<polyline class="rc-line{cls}" fill="none" stroke="{color}" stroke-width="1.6" '
                           f'stroke-linejoin="round"{d} points="{" ".join(seg)}"/>')
    if x_label:
        out.append(f'<text class="rc-muted" x="{_n((left + right) / 2)}" y="{_n(bottom + 32)}" text-anchor="middle" '
                   f'fill="{theme.MUTED}">{_e(x_label)}</text>')
    out += _legend(items, left, height - leg_rows * 16 + 2, right - left, "line")
    out.append("</svg>")
    return Markup("".join(out))


# ---------------------------------------------------------------- bar chart


def bar_chart(categories: Sequence[str], series: Sequence[BarSeries], *, title: str = "", width: int = 720,
              height: int | None = None, horizontal: bool = False, unit: str = "", digits: int = 1,
              value_min: float | None = None, value_max: float | None = None, labels: bool = True,
              value_label: str = "") -> Markup:
    """Grouped bars. Vertical by default; `horizontal=True` for long category names (inputs). Values start at 0 unless
    `value_min` is set (e.g. 99 for availability; the chart then notes the cut axis in its title). `labels` prints each
    value at the bar end (turned off automatically when bars are too thin)."""
    title = title or "Bar chart"
    vals = [v for s in series for v in s.values if _finite(v)]
    if not categories or not series or not vals:
        return _empty(width, height or 200, title, "No data")
    for s in series:
        if len(s.values) != len(categories):
            raise ValueError(f"bar series {s.name!r} has {len(s.values)} values for {len(categories)} categories")
    lo = 0.0 if value_min is None else value_min
    hi = max(vals + [lo]) if value_max is None else value_max
    ticks = [t for t in nice_ticks(lo, hi) if t >= lo] or [lo]
    if value_max is not None:
        ticks = [t for t in ticks if t <= value_max]
        if ticks[-1] < value_max:
            ticks.append(value_max)
    if ticks[0] > lo:
        ticks.insert(0, lo)
    vlo, vhi = ticks[0], ticks[-1] if ticks[-1] > ticks[0] else ticks[0] + 1
    step_v = (ticks[1] - ticks[0]) if len(ticks) > 1 else 1
    tick_fmt = lambda v: _tick_label(v, step_v)  # noqa: E731
    val_fmt = lambda v: f"{v:,.{digits}f}{(' ' + unit) if unit and unit != '%' else unit}"  # noqa: E731
    if value_min is not None and value_min != 0:
        title = f"{title} (axis starts at {tick_fmt(value_min)})"
    groups, per = len(categories), len(series)
    names = [s.name for s in series]
    items = [(s.name, *_slot(s.color, i)) for i, s in enumerate(series)]
    if horizontal:
        cat_w = min(200.0, max(len(c) for c in categories) * CHAR_W + 8)
        left, right = 10 + cat_w, width - 14 - (8 * CHAR_W if labels else 0)
        bar_h = 14 if per == 1 else 10
        band = per * bar_h + 2 * (per - 1) + 8
        leg_rows = _legend_rows(names, right - left)
        top = 8
        plot_h = groups * band
        bottom = top + plot_h
        height = height or int(bottom + 26 + (16 if value_label else 0) + leg_rows * 16 + (6 if leg_rows else 0))
        xs = lambda v: left + (min(max(v, vlo), vhi) - vlo) / (vhi - vlo) * (right - left)  # noqa: E731
        out = _svg_open(width, height, title)
        for t in ticks:
            x = xs(t)
            out.append(f'<line class="rc-grid" x1="{_n(x)}" y1="{_n(top)}" x2="{_n(x)}" y2="{_n(bottom)}" stroke="{theme.GRID}"/>')
            out.append(f'<text class="rc-muted" x="{_n(x)}" y="{_n(bottom + 16)}" text-anchor="middle" fill="{theme.MUTED}">'
                       f"{_e(tick_fmt(t))}</text>")
        for gi, cat in enumerate(categories):
            gy = top + gi * band + 4
            short = cat if len(cat) * CHAR_W <= cat_w - 8 else cat[: max(1, int((cat_w - 8) / CHAR_W) - 1)] + "…"
            out.append(f'<text class="rc-text" x="{_n(left - 6)}" y="{_n(gy + (band - 8) / 2 + 4)}" text-anchor="end" '
                       f'fill="{theme.INK}"><title>{_e(cat)}</title>{_e(short)}</text>')
            for si, s in enumerate(series):
                v = s.values[gi]
                if not _finite(v):
                    continue
                color, slot, _dash = items[si][1:]
                y = gy + si * (bar_h + 2)
                x_end = xs(v)
                cls = f" rc-s{slot}" if slot is not None else ""
                out.append(f'<rect class="rc-fill{cls}" x="{_n(left)}" y="{_n(y)}" width="{_n(max(0.0, x_end - left))}" '
                           f'height="{bar_h}" rx="2" fill="{color}"><title>{_e(cat)} · {_e(s.name)}: {_e(val_fmt(v))}</title></rect>')
                if labels:
                    out.append(f'<text class="rc-text" x="{_n(x_end + 4)}" y="{_n(y + bar_h - 3)}" font-size="10" '
                               f'fill="{theme.INK}">{_e(val_fmt(v))}</text>')
        out.append(f'<line class="rc-axis" x1="{_n(left)}" y1="{_n(top)}" x2="{_n(left)}" y2="{_n(bottom)}" stroke="{theme.AXIS}"/>')
        if value_label:
            out.append(f'<text class="rc-muted" x="{_n((left + right) / 2)}" y="{_n(bottom + 32)}" text-anchor="middle" '
                       f'fill="{theme.MUTED}">{_e(value_label)}</text>')
        out += _legend(items, left, height - leg_rows * 16 + 2, right - left, "fill")
        out.append("</svg>")
        return Markup("".join(out))
    height = height or 260
    label_w = max(len(tick_fmt(t)) for t in ticks) * CHAR_W
    left = 14 + (16 if value_label else 0) + label_w
    right = width - 14
    leg_rows = _legend_rows(names, right - left)
    rotate = max(len(c) for c in categories) * CHAR_W > (right - left) / groups - 6
    cat_space = (min(90.0, max(len(c) for c in categories) * CHAR_W * 0.72) + 10) if rotate else 22
    top, bottom = 10 + (12 if labels else 0), height - cat_space - leg_rows * 16 - (6 if leg_rows else 0)
    ys = lambda v: bottom - (min(max(v, vlo), vhi) - vlo) / (vhi - vlo) * (bottom - top)  # noqa: E731
    band = (right - left) / groups
    gap = 2.0
    bar_w = max(1.0, min(40.0, (band * 0.75 - gap * (per - 1)) / per))
    show_labels = labels and bar_w >= 14
    out = _svg_open(width, height, title)
    out += _y_axis(ticks, ys, left, right, value_label, tick_fmt)
    for gi, cat in enumerate(categories):
        gx = left + gi * band + (band - (bar_w * per + gap * (per - 1))) / 2
        for si, s in enumerate(series):
            v = s.values[gi]
            if not _finite(v):
                continue
            color, slot, _dash = items[si][1:]
            x = gx + si * (bar_w + gap)
            y = ys(v)
            cls = f" rc-s{slot}" if slot is not None else ""
            out.append(f'<rect class="rc-fill{cls}" x="{_n(x)}" y="{_n(y)}" width="{_n(bar_w)}" height="{_n(max(0.0, bottom - y))}" '
                       f'rx="2" fill="{color}"><title>{_e(cat)} · {_e(s.name)}: {_e(val_fmt(v))}</title></rect>')
            if show_labels:
                out.append(f'<text class="rc-text" x="{_n(x + bar_w / 2)}" y="{_n(y - 3)}" text-anchor="middle" font-size="9" '
                           f'fill="{theme.INK}">{_e(f"{v:,.{digits}f}")}</text>')
        cx = left + gi * band + band / 2
        short = cat if len(cat) <= 24 else cat[:23] + "…"
        if rotate:
            out.append(f'<text class="rc-muted" x="{_n(cx)}" y="{_n(bottom + 12)}" text-anchor="end" fill="{theme.MUTED}" '
                       f'transform="rotate(-40 {_n(cx)} {_n(bottom + 12)})"><title>{_e(cat)}</title>{_e(short)}</text>')
        else:
            out.append(f'<text class="rc-muted" x="{_n(cx)}" y="{_n(bottom + 16)}" text-anchor="middle" fill="{theme.MUTED}">'
                       f"<title>{_e(cat)}</title>{_e(short)}</text>")
    out.append(f'<line class="rc-axis" x1="{_n(left)}" y1="{_n(bottom)}" x2="{_n(right)}" y2="{_n(bottom)}" stroke="{theme.AXIS}"/>')
    out += _legend(items, left, height - leg_rows * 16 + 2, right - left, "fill")
    out.append("</svg>")
    return Markup("".join(out))


# ---------------------------------------------------------------- CDF


def cdf_points(values: Iterable[float], max_points: int = 400) -> list[tuple[float, float]]:
    """Empirical CDF as (value, percent of samples <= value), reduced to about `max_points` evenly spaced ranks; the min
    and max are always kept."""
    data = sorted(v for v in values if _finite(v))
    n = len(data)
    if not n:
        return []
    if n <= max_points:
        ranks = range(n)
    else:
        ranks = sorted({round(i * (n - 1) / (max_points - 1)) for i in range(max_points)})
    out = []
    for r in ranks:
        v = data[r]
        upper = bisect.bisect_right(data, v)  # ties: the CDF jumps to the last equal value
        out.append((v, upper / n * 100.0))
    return out


def cdf_chart(cdf_values: Sequence[tuple[str, Iterable[float]]], *, title: str = "", width: int = 720, height: int = 260,
              x_label: str = "", x_min: float | None = None, x_max: float | None = None,
              thresholds: Sequence[tuple[float, str]] = (), colors: Sequence[str | None] = ()) -> Markup:
    """Cumulative distribution per series: x = metric value, y = % of samples at or below it (0-100). `thresholds`
    are vertical reference lines (e.g. VMAF pass/warn)."""
    series = []
    for i, (name, values) in enumerate(cdf_values):
        pts = cdf_points(values)
        color = colors[i] if i < len(colors) else None
        series.append(Series(name, pts, color))
    return line_chart(series, title=title or "Distribution (CDF)", width=width, height=height, x_label=x_label,
                       y_label="% of samples ≤ x", y_min=0, y_max=100, step=True, x_min=x_min, x_max=x_max,
                       digits=0, max_points=10 ** 9, vlines=thresholds)


# ---------------------------------------------------------------- timeline


TIMELINE_STATES = {  # state -> (class, colour, legend label)
    "down": ("rc-down", theme.STATUS["bad"][0], "Down"),
    "warn": ("rc-warn", "#c17a16", "Degraded"),
    "unknown": ("rc-unk", "#bfc8cd", "Unknown"),
    "maint": ("rc-maint", "#285ea8", "Maintenance"),
}


def timeline_chart(lanes: Sequence[tuple[str, Sequence[tuple[float, float, str]]]], start: float, end: float, *,
                   title: str = "", width: int = 720, tz: Any = None, lane_height: int = 14) -> Markup:
    """One lane per input over [start, end] (epoch s); segments (from, to, state) with state in TIMELINE_STATES.
    Segments shorter than one pixel are widened to 1 px so a short outage stays visible."""
    title = title or "Timeline"
    if end <= start:
        raise ValueError("end must be after start")
    if not lanes:
        return _empty(width, 80, title, "No inputs")
    cat_w = min(200.0, max(len(n) for n, _ in lanes) * CHAR_W + 8)
    left, right = 10 + cat_w, width - 14
    band = lane_height + 6
    top = 8
    bottom = top + len(lanes) * band
    used = [s for s in TIMELINE_STATES if any(seg[2] == s for _, segs in lanes for seg in segs)]
    height = int(bottom + 26 + (22 if used else 0))
    xs = lambda v: left + (min(max(v, start), end) - start) / (end - start) * (right - left)  # noqa: E731
    out = _svg_open(width, height, title)
    out += _x_ticks(xs, time_ticks(start, end, tz), top, bottom, grid=True)
    for li, (name, segs) in enumerate(lanes):
        y = top + li * band + 3
        short = name if len(name) * CHAR_W <= cat_w - 8 else name[: max(1, int((cat_w - 8) / CHAR_W) - 1)] + "…"
        out.append(f'<text class="rc-text" x="{_n(left - 6)}" y="{_n(y + lane_height - 3)}" text-anchor="end" '
                   f'fill="{theme.INK}"><title>{_e(name)}</title>{_e(short)}</text>')
        out.append(f'<rect class="rc-lane" x="{_n(left)}" y="{_n(y)}" width="{_n(right - left)}" height="{lane_height}" '
                   f'fill="#eef1f1"/>')
        for a, b, state in sorted(segs, key=lambda s: s[0]):
            if state not in TIMELINE_STATES:
                raise ValueError(f"unknown timeline state {state!r}")
            if b <= start or a >= end:
                continue
            cls, color, label = TIMELINE_STATES[state]
            x = xs(a)
            w = max(1.0, xs(b) - x)
            tip = f"{name}: {label} {local_dt(a, tz).strftime('%Y-%m-%d %H:%M:%S')} for {fmt_duration(b - a)}"
            out.append(f'<rect class="{cls}" x="{_n(x)}" y="{_n(y)}" width="{_n(w)}" height="{lane_height}" fill="{color}">'
                       f"<title>{_e(tip)}</title></rect>")
    out.append(f'<line class="rc-axis" x1="{_n(left)}" y1="{_n(bottom)}" x2="{_n(right)}" y2="{_n(bottom)}" stroke="{theme.AXIS}"/>')
    x = left
    for state in used:
        cls, color, label = TIMELINE_STATES[state]
        out.append(f'<rect class="{cls}" x="{_n(x)}" y="{_n(height - 14)}" width="10" height="10" rx="2" fill="{color}"/>'
                   f'<text class="rc-text" x="{_n(x + 14)}" y="{_n(height - 5)}" fill="{theme.INK}">{_e(label)}</text>')
        x += 14 + len(label) * CHAR_W + 16
    out.append("</svg>")
    return Markup("".join(out))
