"""Light print theme: palette, paper sizes and the report stylesheet (CSS lives here as a string, so no package data).

PDF and email are always light. Exported HTML read on screen also gets a `prefers-color-scheme: dark` block (screen media
only, so printing from a dark browser stays light). The in-app report view (cycle 22 W3) uses the app's own CSS variables.
"""
from __future__ import annotations

import re

from .model import clean_text

# Categorical order, all colours taken from the UI chart palette (app.js COLORS). Order chosen with the dataviz validator:
# adjacent pairs separate under deutan/protan simulation; status red (#c33d32) is not a series colour.
SERIES = ("#285ea8", "#c17a16", "#7b4fb0", "#167b5b", "#b5542a", "#4f9a8c", "#a0447a", "#8a6d3b")
# Same mapping as app.js DARK_SERIES, used only by the screen dark block.
DARK_SERIES = {
    "#285ea8": "#6eabf2", "#c17a16": "#e8a53c", "#7b4fb0": "#b48cf0", "#167b5b": "#3fcf9e",
    "#b5542a": "#f08a5d", "#4f9a8c": "#62cdb9", "#a0447a": "#e27cb8", "#8a6d3b": "#cfa862",
}
DASHES = ("", "", "", "", "6 3", "2 3", "8 3 2 3", "4 4")  # slots 5+ get a dash pattern as a second encoding

INK = "#202020"
MUTED = "#60636a"
LINE = "#d8dadd"
GRID = "#e6eaec"
AXIS = "#66717d"
TH_BG = "#eef1f1"
STATUS = {  # (ink, background, border): the app's good/warn/bad tokens
    "ok": ("#167b5b", "#e9f6f1", "#9fd3bf"),
    "warn": ("#8a4b00", "#fbf3e6", "#e7c48d"),
    "bad": ("#c33d32", "#fae9e7", "#e4a59f"),
    "unknown": ("#60636a", "#edf0f1", "#d8dadd"),
    "neutral": ("#202020", "#ffffff", "#d8dadd"),
}
STATUS_LABEL = {"ok": "OK", "warn": "Warning", "bad": "Fail", "unknown": "Unknown", "neutral": ""}
FONT = "'DejaVu Sans', 'Helvetica Neue', Helvetica, Arial, sans-serif"
MONO = "'DejaVu Sans Mono', 'IBM Plex Mono', Menlo, monospace"

PAPERS = {"letter": "letter", "a4": "A4"}
ORIENTATIONS = ("portrait", "landscape")


def series_color(index: int) -> str:
    return SERIES[index % len(SERIES)]


def paper_for_zone(zone_name: str | None) -> str:
    """Cycle 22 rule: US Letter for America/* zones, A4 otherwise. (Cycle 20 templates choose explicitly, default letter.)"""
    return "letter" if (zone_name or "").startswith("America/") else "a4"


_CSS_UNSAFE = re.compile(r'[^A-Za-z0-9 _.,:;!?()+=%#@/\[\]{}|~^$*&\'-]')


def css_string(text: str, limit: int = 120) -> str:
    """A double-quoted CSS string literal that cannot break out of the string or the <style> element."""
    text = clean_text(text or "")[:limit]
    return '"' + _CSS_UNSAFE.sub(lambda m: "\\%x " % ord(m.group()), text) + '"'


def stylesheet(paper: str = "letter", orientation: str = "portrait", header_left: str = "", header_right: str = "",
               footer_left: str = "") -> str:
    if paper not in PAPERS:
        raise ValueError("paper must be letter or a4")
    if orientation not in ORIENTATIONS:
        raise ValueError("orientation must be portrait or landscape")
    series_dark = "".join(
        f".rc-line.rc-s{i}{{stroke:{DARK_SERIES[c]}}}.rc-fill.rc-s{i}{{fill:{DARK_SERIES[c]}}}" for i, c in enumerate(SERIES)
    )
    status_rules = "".join(
        f".rp-st-{name}{{color:{ink};background:{bg}}}.rp-tile.rp-st-{name}{{border-color:{border};border-left-color:{ink}}}"
        for name, (ink, bg, border) in STATUS.items()
    )
    return f"""@page {{
  size: {PAPERS[paper]} {orientation};
  margin: 16mm 13mm 17mm 13mm;
  @top-left {{ content: {css_string(header_left)}; font: 7.5pt {FONT}; color: {MUTED}; }}
  @top-right {{ content: {css_string(header_right)}; font: 7.5pt {FONT}; color: {MUTED}; }}
  @bottom-left {{ content: {css_string(footer_left)}; font: 7.5pt {FONT}; color: {MUTED}; }}
  @bottom-right {{ content: "Page " counter(page) " of " counter(pages); font: 7.5pt {FONT}; color: {MUTED}; }}
}}
html {{ background: #ffffff; }}
body {{ margin: 0; color: {INK}; background: #ffffff; font: 9.5pt/1.4 {FONT}; }}
.rp-doc {{ max-width: 1100px; margin: 0 auto; padding: 18px 16px; }}
.rp-title {{ border-bottom: 2px solid {INK}; padding-bottom: 8px; margin-bottom: 14px; }}
.rp-title h1 {{ font-size: 18pt; line-height: 1.2; margin: 0 0 4px; overflow-wrap: anywhere; }}
.rp-title .rp-sub {{ color: {MUTED}; font-size: 10pt; margin: 0 0 6px; }}
.rp-meta {{ margin: 0; display: block; font-size: 8.5pt; }}
.rp-meta div {{ display: inline-block; margin: 0 18px 2px 0; }}
.rp-meta dt {{ display: inline; color: {MUTED}; }}
.rp-meta dd {{ display: inline; margin: 0 0 0 4px; font-weight: bold; }}
h2 {{ font-size: 13pt; margin: 18px 0 8px; break-after: avoid; }}
h3 {{ font-size: 10.5pt; margin: 12px 0 6px; break-after: avoid; }}
p {{ margin: 0 0 8px; }}
.rp-section {{ margin: 0 0 14px; }}
.rp-break {{ break-before: page; }}
.rp-tiles {{ margin: 0 0 10px; break-inside: avoid; }}
.rp-tile {{ display: inline-block; vertical-align: top; box-sizing: border-box; width: 23.5%; min-width: 130px; margin: 0 1% 8px 0;
  padding: 7px 9px; border: 1px solid {LINE}; border-left-width: 4px; border-radius: 4px; background: #ffffff; break-inside: avoid; }}
.rp-tile .rp-k {{ display: block; color: {MUTED}; font-size: 8pt; }}
.rp-tile .rp-v {{ display: block; font-size: 15pt; font-weight: bold; line-height: 1.25; color: {INK}; }}
.rp-tile .rp-u {{ font-size: 9pt; font-weight: normal; margin-left: 2px; }}
.rp-tile .rp-n {{ display: block; color: {MUTED}; font-size: 7.5pt; }}
.rp-tile.rp-st-ok, .rp-tile.rp-st-warn, .rp-tile.rp-st-bad, .rp-tile.rp-st-unknown, .rp-tile.rp-st-neutral {{ background: #ffffff; color: {INK}; }}
.rp-table-wrap {{ margin: 0 0 10px; overflow-x: auto; }}
table.rp-table {{ border-collapse: collapse; width: 100%; font-size: 8.5pt; }}
.rp-table caption {{ text-align: left; font-weight: bold; padding: 0 0 4px; }}
.rp-table thead {{ display: table-header-group; }}
.rp-table th {{ background: {TH_BG}; text-align: left; font-weight: bold; padding: 4px 6px; border-bottom: 1px solid {AXIS}; }}
.rp-table td {{ padding: 3px 6px; border-bottom: 1px solid {GRID}; vertical-align: top; overflow-wrap: anywhere; }}
.rp-table tr {{ break-inside: avoid; }}
.rp-table .rp-num {{ text-align: right; font-variant-numeric: tabular-nums; white-space: nowrap; }}
.rp-table td.rp-st-ok, .rp-table td.rp-st-warn, .rp-table td.rp-st-bad, .rp-table td.rp-st-unknown {{ font-weight: bold; }}
.rp-table .rp-empty {{ color: {MUTED}; text-align: center; font-style: italic; }}
.rp-note {{ color: {MUTED}; font-size: 8pt; margin: 2px 0 10px; }}
.rp-notes {{ border-left: 3px solid {STATUS['warn'][2]}; background: {STATUS['warn'][1]}; padding: 6px 10px; margin: 0 0 12px;
  font-size: 8.5pt; break-inside: avoid; }}
.rp-notes ul {{ margin: 0; padding-left: 16px; }}
.rp-figure {{ margin: 0 0 12px; break-inside: avoid; }}
.rp-figure svg {{ display: block; width: 100%; max-width: 820px; height: auto; }}
.rp-figure figcaption {{ color: {MUTED}; font-size: 8pt; margin-top: 2px; }}
.rp-defs dt {{ font-weight: bold; margin-top: 4px; }}
.rp-defs dd {{ margin: 0 0 4px 0; }}
.rp-mono {{ font-family: {MONO}; }}
.rp-thumb {{ max-width: 100%; height: auto; border: 1px solid {LINE}; }}
{status_rules}
@media print {{
  .rp-doc {{ max-width: none; padding: 0; }}
  .rp-table-wrap {{ overflow: visible; }}
  a {{ color: {INK}; text-decoration: none; }}
}}
@media screen and (max-width: 560px) {{
  .rp-tile {{ width: 48%; min-width: 0; }}
}}
@media screen and (prefers-color-scheme: dark) {{
  html, body {{ background: #15181b; color: #e6e8eb; }}
  .rp-title {{ border-bottom-color: #e6e8eb; }}
  .rp-title .rp-sub, .rp-meta dt, .rp-note, .rp-tile .rp-k, .rp-tile .rp-n, .rp-figure figcaption {{ color: #a3a9b1; }}
  .rp-tile, .rp-tile.rp-st-ok, .rp-tile.rp-st-warn, .rp-tile.rp-st-bad, .rp-tile.rp-st-unknown, .rp-tile.rp-st-neutral {{
    background: #1d2125; border-color: #3a4048; color: #e6e8eb; }}
  .rp-tile .rp-v {{ color: #e6e8eb; }}
  .rp-table th {{ background: #23282d; border-bottom-color: #9aa3ad; }}
  .rp-table td {{ border-bottom-color: #2f353c; }}
  .rp-st-ok {{ color: #3fcf9e; background: #123127; }}
  .rp-st-warn {{ color: #f0b35a; background: #35280f; }}
  .rp-st-bad {{ color: #f0746a; background: #3a1b19; }}
  .rp-st-unknown {{ color: #a3a9b1; background: #23282d; }}
  .rp-st-neutral {{ color: #e6e8eb; background: transparent; }}
  .rp-tile.rp-st-ok {{ border-left-color: #3fcf9e; }} .rp-tile.rp-st-warn {{ border-left-color: #f0b35a; }}
  .rp-tile.rp-st-bad {{ border-left-color: #f0746a; }}
  .rp-notes {{ background: #35280f; border-left-color: #7a5a22; }}
  .rc-bg {{ fill: #15181b; }} .rc-grid {{ stroke: #2f353c; }} .rc-axis {{ stroke: #9aa3ad; }}
  .rc-text {{ fill: #e6e8eb; }} .rc-muted {{ fill: #a3a9b1; }} .rc-thr {{ stroke: #f0b35a; }} .rc-thr-t {{ fill: #f0b35a; }}
  .rc-lane {{ fill: #23282d; }} .rc-down {{ fill: #f0746a; }} .rc-warn {{ fill: #f0b35a; }} .rc-unk {{ fill: #4b535d; }}
  {series_dark}
}}
"""
