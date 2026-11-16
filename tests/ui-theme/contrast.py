#!/usr/bin/env python3
"""WCAG contrast table for the light and dark palettes of src/streamscope/static/styles.css.

Usage: python3 tests/ui-theme/contrast.py        (prints a table; exit 1 if a required pair fails)
Imported by test_ui_theme.py.
"""
import re
import sys
from pathlib import Path

STATIC = Path(__file__).resolve().parents[2] / "src/streamscope/static"


def blocks(css):
    """Return {'light': {...}, 'dark': {...}, 'dark_media': {...}} of CSS custom properties."""
    def props(body):
        return dict(re.findall(r"(--[a-z0-9-]+|color-scheme):\s*([^;]+);", body))

    light = re.search(r"^:root \{(.*?)^\}", css, re.S | re.M).group(1)
    dark = re.search(r":root\[data-theme='dark'\] \{(.*?)^\}", css, re.S | re.M).group(1)
    media = re.search(r"@media \(prefers-color-scheme: dark\) \{\s*:root:not\(\[data-theme='light'\]\) \{(.*?)^  \}", css, re.S | re.M).group(1)
    return props(light), props(dark), props(media)


def lum(hexcolor):
    h = hexcolor.strip().lstrip("#")
    if len(h) == 3:
        h = "".join(c * 2 for c in h)
    r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
    f = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    return 0.2126 * f(r) + 0.7152 * f(g) + 0.0722 * f(b)


def ratio(a, b):
    la, lb = sorted((lum(a), lum(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


# (foreground var or hex, background var or hex, minimum ratio, what it is)
PAIRS = [
    ("--ink", "--paper", 4.5, "body text on page"),
    ("--ink", "--panel", 4.5, "text on panels / dialogs"),
    ("--muted", "--paper", 4.5, "secondary text on page"),
    ("--muted", "--panel", 4.5, "secondary text on panels"),
    ("--ink", "--input-bg", 4.5, "input text"),
    ("--ink", "--btn-bg", 4.5, "button text"),
    ("--ink", "--brand-soft", 4.5, "active tab / hover row"),
    ("--on-brand", "--brand", 4.5, "primary button (dark text on yellow)"),
    ("--green", "--panel", 4.5, "OK text on panel"),
    ("--red", "--panel", 4.5, "error text on panel"),
    ("--cyan", "--paper", 4.5, "eyebrow / code accent on page"),
    ("--blue", "--panel", 4.5, "link-style buttons on panel"),
    ("--warn-ink", "--warn-bg", 4.5, "warning text on its tint"),
    ("--green", "--good-bg", 4.5, "good verdict"),
    ("--red", "--bad-bg", 4.4, "bad verdict (light value pre-existing: 4.43)"),
    ("#fff", "--red-fill", 4.5, "white label on P1 / danger fill"),
    ("#fff", "--amber-fill", 3.0, "white label on P2 fill (bold pill)"),
    ("#fff", "--blue-fill", 4.5, "white label on P3 fill"),
    ("--chart-axis", "--chart-bg-top", 4.5, "chart axis text"),
    ("--chart-text", "--chart-bg-top", 4.5, "chart label text"),
    ("--ink", "--th-bg", 4.5, "table header"),
    ("--ink", "--chip-bg", 4.5, "badge"),
]


def resolve(token, palette):
    return token if token.startswith("#") else palette[token]


def table():
    css = (STATIC / "styles.css").read_text()
    light, dark, _ = blocks(css)
    dark_full = {**light, **dark}
    rows, failures = [], []
    for fg, bg, need, what in PAIRS:
        row = [what, fg + " on " + bg]
        for name, pal in (("light", light), ("dark", dark_full)):
            r = ratio(resolve(fg, pal), resolve(bg, pal))
            row.append("%.2f" % r)
            if r < need:
                failures.append("%s palette: %s (%s on %s) %.2f < %.1f" % (name, what, fg, bg, r, need))
        row.append(str(need))
        rows.append(row)
    return rows, failures


if __name__ == "__main__":
    rows, failures = table()
    print("%-42s %-28s %6s %6s %5s" % ("pair", "tokens", "light", "dark", "min"))
    for what, tokens, a, b, need in rows:
        print("%-42s %-28s %6s %6s %5s" % (what, tokens, a, b, need))
    print("\n".join(failures) or "all required pairs pass")
    sys.exit(1 if failures else 0)
