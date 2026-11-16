#!/usr/bin/env python3
"""Generate the StreamInsight icon set into src/streamscope/static/ (pure Python, no dependencies).

Usage: python3 tests/ui-theme/make_icons.py [OUT_DIR]      (default: src/streamscope/static)

Design (64x64 grid): near-black rounded square (#181818, the header colour) with a yellow (#ffdb1c, the
brand colour) signal waveform of five rounded bars. Shapes are simple on purpose so the glyph stays
legible at 16 px. The same geometry drives the SVG and the rasterised PNG/ICO files, so they cannot drift.

Outputs: favicon.svg, favicon.ico (16/32/48, PNG-compressed), apple-touch-icon.png (180, full-bleed square:
iOS rounds it itself), icon-192.png, icon-512.png, site.webmanifest.
This script and icon.svg are NOT shipped in any image; only its outputs (in static/) are.
"""
import json
import math
import struct
import sys
import zlib
from pathlib import Path

BG = (0x18, 0x18, 0x18)
EDGE = (0x3a, 0x3a, 0x3a)
YELLOW = (0xff, 0xdb, 0x1c)
RADIUS = 14.0
# (x centre, half height) on the 64 grid; bar width 6, vertical centre 32
BARS = [(12, 7), (22, 15), (32, 23), (42, 12), (52, 6)]
BAR_W = 6.0

SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64" width="64" height="64">
  <title>StreamInsight</title>
  <rect x="0.5" y="0.5" width="63" height="63" rx="%(r)s" fill="#181818" stroke="#3a3a3a"/>
  <g fill="#ffdb1c">
%(bars)s
  </g>
</svg>
"""


def svg_text():
    bars = "\n".join(
        '    <rect x="%g" y="%g" width="%g" height="%g" rx="3"/>' % (cx - BAR_W / 2, 32 - hh, BAR_W, 2 * hh)
        for cx, hh in BARS
    )
    return SVG % {"r": RADIUS, "bars": bars}


def sd_round_rect(px, py, cx, cy, hw, hh, r):
    qx, qy = abs(px - cx) - (hw - r), abs(py - cy) - (hh - r)
    return math.hypot(max(qx, 0), max(qy, 0)) + min(max(qx, qy), 0) - r


def cover(d):  # signed distance -> pixel coverage (1 px antialias ramp, applied after supersampling too)
    return 1.0 if d <= -0.5 else 0.0 if d >= 0.5 else 0.5 - d


def render(size, full_bleed=False, ss=3):
    scale = 64.0 / size
    rows = []
    for j in range(size):
        row = bytearray()
        for i in range(size):
            acc = [0.0, 0.0, 0.0, 0.0]
            for sy in range(ss):
                for sx in range(ss):
                    x = (i + (sx + 0.5) / ss) * scale
                    y = (j + (sy + 0.5) / ss) * scale
                    if full_bleed:
                        a, col = 1.0, BG
                    else:
                        d = sd_round_rect(x, y, 32, 32, 31.5, 31.5, RADIUS)
                        a = cover(d / scale)
                        col = EDGE if d > -1.0 else BG
                    if a <= 0:
                        continue
                    r, g, b = col
                    # glyph (shrunk a little when full bleed so it survives the OS corner mask)
                    gx, gy = (x, y) if not full_bleed else ((x - 32) / 0.86 + 32, (y - 32) / 0.86 + 32)
                    for cx, hh in BARS:
                        d2 = sd_round_rect(gx, gy, cx, 32, BAR_W / 2, hh, 3.0)
                        c2 = cover(d2 / scale)
                        if c2 > 0:
                            r, g, b = (r + (YELLOW[0] - r) * c2, g + (YELLOW[1] - g) * c2, b + (YELLOW[2] - b) * c2)
                    acc[0] += r * a; acc[1] += g * a; acc[2] += b * a; acc[3] += a
            n = ss * ss
            a = acc[3] / n
            if acc[3] > 0:
                row += bytes([round(acc[0] / acc[3]), round(acc[1] / acc[3]), round(acc[2] / acc[3]), round(255 * a)])
            else:
                row += bytes([0, 0, 0, 0])
        rows.append(bytes(row))
    return rows


def png(size, rows):
    raw = b"".join(b"\x00" + r for r in rows)

    def chunk(tag, data):
        c = struct.pack(">I", len(data)) + tag + data
        return c + struct.pack(">I", zlib.crc32(tag + data) & 0xFFFFFFFF)

    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">IIBBBBB", size, size, 8, 6, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(raw, 9)) + chunk(b"IEND", b""))


def ico(images):
    head = struct.pack("<HHH", 0, 1, len(images))
    offset = 6 + 16 * len(images)
    entries, blobs = b"", b""
    for size, data in images:
        entries += struct.pack("<BBBBHHII", size % 256, size % 256, 0, 0, 1, 32, len(data), offset)
        blobs += data
        offset += len(data)
    return head + entries + blobs


def main():
    out = Path(sys.argv[1]) if len(sys.argv) > 1 else Path(__file__).resolve().parents[2] / "src/streamscope/static"
    out.mkdir(parents=True, exist_ok=True)
    (out / "favicon.svg").write_text(svg_text())
    (Path(__file__).parent / "icon.svg").write_text(svg_text())
    pngs = {n: png(n, render(n)) for n in (16, 32, 48, 192, 512)}
    pngs[180] = png(180, render(180, full_bleed=True))
    (out / "favicon.ico").write_bytes(ico([(n, pngs[n]) for n in (16, 32, 48)]))
    (out / "apple-touch-icon.png").write_bytes(pngs[180])
    (out / "icon-192.png").write_bytes(pngs[192])
    (out / "icon-512.png").write_bytes(pngs[512])
    manifest = {
        "name": "StreamInsight",
        "short_name": "StreamInsight",
        "description": "Transport assurance for MPEG-TS, SRT and RIST streams",
        "start_url": "/",
        "scope": "/",
        "display": "browser",
        "theme_color": "#181818",
        "background_color": "#181818",
        "icons": [
            {"src": "/icon-192.png", "sizes": "192x192", "type": "image/png", "purpose": "any"},
            {"src": "/icon-512.png", "sizes": "512x512", "type": "image/png", "purpose": "any"},
            {"src": "/favicon.svg", "sizes": "any", "type": "image/svg+xml", "purpose": "any"},
        ],
    }
    (out / "site.webmanifest").write_text(json.dumps(manifest, indent=2) + "\n")
    print("wrote icons to", out)


if __name__ == "__main__":
    main()
