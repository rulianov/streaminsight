"""Shared renderer (cycle 22 W0): HTML builder, components, escaping, value formatting, golden document.

Run:            PYTHONPATH=src:tests python -m unittest discover -s tests -t tests -p 'test_render_*.py'
Update goldens: UPDATE_GOLDEN=1 PYTHONPATH=src:tests python -m unittest cycle22.test_render_html
"""
from __future__ import annotations

import os
import re
import unittest
from html.parser import HTMLParser
from pathlib import Path

from streamscope.reporting import render as r
from streamscope.reporting.render import theme
from streamscope.reporting.render.html import Markup

GOLDEN = Path(__file__).resolve().parent / "golden" / "render"
TZ = "America/New_York"
T0 = 1_793_505_600.0  # 2026-11-01 00:00 America/New_York (EDT), the 25-hour DST day
HOSTILE = '<img src=x onerror="alert(1)">‮"\'&</style><script>x</script>'


def golden(test: unittest.TestCase, name: str, text: str) -> None:
    path = GOLDEN / name
    if os.environ.get("UPDATE_GOLDEN") == "1" or not path.exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(text.encode("utf-8"))
        if os.environ.get("UPDATE_GOLDEN") != "1":
            test.fail(f"golden {name} was missing and has been written; re-run")
    test.assertEqual(path.read_bytes().decode("utf-8"), text, f"golden {name} differs (UPDATE_GOLDEN=1 to accept)")


def sample_table() -> r.Table:
    cols = [r.Column("name", "Input"), r.Column("avail", "Availability", "pct", 3), r.Column("down", "Downtime", "duration"),
            r.Column("outages", "Outages", "int"), r.Column("bitrate", "Mean bitrate", "float", 2, unit="Mb/s"),
            r.Column("first", "First outage", "datetime"), r.Column("sla", "SLA met", "bool")]
    rows = [
        {"name": "SPORTS1-VVC", "avail": r.Cell(99.981, "ok"), "down": 16.4, "outages": 1, "bitrate": 4.912,
         "first": T0 + 3600 + 1800, "sla": True},
        {"name": "=HYPERLINK(\"http://x\")", "avail": r.Cell(97.25, "bad", "97.250 % (missed)"), "down": 3 * 86400 + 3725,
         "outages": 12345, "bitrate": float("nan"), "first": T0 + 2 * 3600 + 1800, "sla": False},
        {"name": HOSTILE, "avail": None, "down": None, "outages": None, "bitrate": None, "first": None, "sla": None},
    ]
    return r.Table("Inputs", cols, rows, title="Per input", note="Unknown time excluded.")


def sample_document() -> str:
    tbl = sample_table()
    return r.document(
        "NOC daily " + HOSTILE,
        r.title_block("NOC daily " + HOSTILE, "Live-stream health",
                      [("Period", "2026-11-01 00:00 to 2026-11-02 00:00"), ("Zone", TZ)]),
        r.kpi_tiles([
            {"label": "Availability", "value": 99.95, "column": r.Column("a", "", "pct", 3), "status": "ok"},
            {"label": "Outages", "value": 3, "status": "bad", "note": "2 inputs"},
            {"label": "MTTR", "value": 125, "column": r.Column("d", "", "duration")},
            {"label": "Bitrate", "value": 4.5, "unit": "Mb/s"},
        ]),
        r.notes(["Rounded custom edges.", HOSTILE]),
        r.section("Inputs", r.table(tbl, TZ, max_rows=2)),
        r.section("About", r.paragraph("First line\nsecond <line>\n\nNew paragraph"), page_break=True, id="about"),
        r.definitions([("Availability", "Up / (period - unknown)")]),
        paper=theme.paper_for_zone(TZ), header_right="2026-11-01, " + TZ, footer_left="lab-ny-01",
    )


class Balance(HTMLParser):
    VOID = {"meta", "br", "img", "hr", "link", "input", "col", "wbr", "source"}

    def __init__(self) -> None:
        super().__init__()
        self.stack: list[str] = []
        self.errors: list[str] = []
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag, attrs):
        self.tags.append(tag)
        self.attrs.extend(attrs)
        if tag not in self.VOID:
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(f"unexpected </{tag}> with stack {self.stack[-3:]}")
        else:
            self.stack.pop()


class BuilderTests(unittest.TestCase):
    def test_escapes_text_and_attributes(self):
        out = r.h("a", {"href": "https://e.example/?a=1&b=2", "title": '"><x>'}, "<b>&")
        self.assertEqual(out, '<a href="https://e.example/?a=1&amp;b=2" title="&quot;&gt;&lt;x&gt;">&lt;b&gt;&amp;</a>')
        self.assertIsInstance(out, Markup)

    def test_markup_children_are_not_escaped_twice(self):
        self.assertEqual(r.h("p", None, r.h("b", None, "x"), "&"), "<p><b>x</b>&amp;</p>")

    def test_rejects_event_handlers_and_script(self):
        for bad in ({"onclick": "x"}, {"OnLoad": "x"}, {"a b": "x"}, {'x"': "y"}):
            with self.assertRaises(ValueError):
                r.h("div", bad)
        for tag in ("script", "style", "iframe", "Div", "a b"):
            with self.assertRaises(ValueError):
                r.h(tag)

    def test_unsafe_urls_neutralised(self):
        for url in ("javascript:alert(1)", " JaVaScRiPt:x", "file:///etc/passwd", "data:text/html;base64,PHNjcmlwdD4=",
                    "vbscript:x"):
            self.assertEqual(r.h("a", {"href": url}, "x"), '<a href="#">x</a>', url)
        self.assertIn('src="data:image/png;base64,', r.image(b"\x89PNG", "image/png", alt="t"))
        with self.assertRaises(ValueError):
            r.image(b"x", "image/svg+xml")

    def test_boolean_and_none_attributes_and_children(self):
        self.assertEqual(r.h("td", {"hidden": True, "id": None, "class_": "x", "data-n": 0}, None, False, 0, [1, (2,)]),
                         '<td hidden class="x" data-n="0">012</td>')

    def test_paragraph(self):
        self.assertEqual(r.paragraph("a\n<b>\n\nc"), "<p>a<br>&lt;b&gt;</p><p>c</p>")

    def test_figure_requires_markup(self):
        with self.assertRaises(TypeError):
            r.figure("<svg onload=x>")


class FormatTests(unittest.TestCase):
    def test_kinds(self):
        f = r.format_value
        self.assertEqual(f(1234567, r.Column("x", "", "int")), "1,234,567")
        self.assertEqual(f(3.14159, r.Column("x", "", "float", 3)), "3.142")
        self.assertEqual(f(99.9504, r.Column("x", "", "pct", 2)), "99.95 %")
        self.assertEqual(f(59.6, r.Column("x", "", "duration")), "0:01:00")
        self.assertEqual(f(86400 * 2 + 3 * 3600 + 4 * 60 + 5, r.Column("x", "", "duration")), "2 d 03:04:05")
        self.assertEqual(f(-61, r.Column("x", "", "duration")), "-0:01:01")
        self.assertEqual(f(True, r.Column("x", "", "bool")), "yes")
        for empty in (None, "", float("nan"), float("inf"), r.Cell(None)):
            self.assertEqual(f(empty, r.Column("x", "", "float")), "–")
        self.assertEqual(f("n/a", r.Column("x", "", "float")), "n/a")  # odd input never raises

    def test_datetime_in_zone_across_dst(self):
        col = r.Column("t", "", "datetime")
        # 2026-11-01: 01:30 happens twice in New York (EDT then EST)
        self.assertEqual(r.format_value(T0 + 5400, col, TZ), "2026-11-01 01:30:00")
        self.assertEqual(r.format_value(T0 + 9000, col, TZ), "2026-11-01 01:30:00")
        self.assertEqual(r.iso_local(T0 + 5400, TZ), "2026-11-01T01:30:00-04:00")
        self.assertEqual(r.iso_local(T0 + 9000, TZ), "2026-11-01T01:30:00-05:00")
        self.assertEqual(r.iso_local(T0, "Asia/Kathmandu"), "2026-11-01T09:45:00+05:45")
        self.assertEqual(r.iso_local(T0, None), "2026-11-01T04:00:00+00:00")
        with self.assertRaises(ValueError):
            r.iso_local(T0, "Mars/Olympus")

    def test_column_validation(self):
        with self.assertRaises(ValueError):
            r.Column("x", "", "money")
        with self.assertRaises(ValueError):
            r.Cell(1, "red")


class ComponentTests(unittest.TestCase):
    def test_table_truncation_note_and_empty(self):
        out = r.table(sample_table(), TZ, max_rows=1)
        self.assertEqual(out.count("<tr>"), 2)  # header + 1 row
        self.assertIn("Showing 1 of 3 rows; the CSV and XLSX files contain all rows.", out)
        empty = r.table(r.Table("E", [r.Column("a", "A"), r.Column("b", "B")], []), TZ)
        self.assertIn('<td class="rp-empty" colspan="2">No data for this period.</td>', empty)

    def test_status_cells_carry_text(self):
        out = r.table(r.Table("S", [r.Column("s", "State")], [[r.Cell(None, "bad")], [r.Cell("Met", "ok")]]))
        self.assertIn('<td class="rp-st-bad">Fail</td>', out)
        self.assertIn('<td class="rp-st-ok">Met</td>', out)

    def test_datetime_cells_have_machine_time(self):
        out = r.table(sample_table(), TZ)
        self.assertIn('<time datetime="2026-11-01T01:30:00-04:00">2026-11-01 01:30:00</time>', out)
        self.assertIn('<time datetime="2026-11-01T01:30:00-05:00">2026-11-01 01:30:00</time>', out)

    def test_kpi_status_has_label(self):
        out = r.kpi_tiles([{"label": "A", "value": 1, "status": "warn", "note": "n"}])
        self.assertIn("Warning · n", out)
        with self.assertRaises(ValueError):
            r.kpi_tiles([{"label": "A", "value": 1, "status": "red"}])

    def test_rows_must_match_columns(self):
        with self.assertRaises(ValueError):
            r.table(r.Table("x", [r.Column("a", "A")], [[1, 2]]))

    def test_generator_rows_render_in_every_format(self):
        tbl = r.Table("G", [r.Column("a", "A", "int")], ([i] for i in range(3)))
        self.assertEqual(r.table(tbl).count("<tr>"), 4)
        self.assertEqual(r.to_csv(tbl).decode("utf-8-sig").splitlines(), ["A", "0", "1", "2"])


class DocumentTests(unittest.TestCase):
    def test_golden_document(self):
        golden(self, "document.html", sample_document())

    def test_document_is_balanced_and_safe(self):
        doc = sample_document()
        parser = Balance()
        parser.feed(doc)
        parser.close()
        self.assertEqual(parser.errors, [])
        self.assertEqual(parser.stack, [])
        self.assertNotIn("script", parser.tags)
        self.assertNotIn("img", parser.tags)
        self.assertFalse([a for a, _ in parser.attrs if a.startswith("on")])
        self.assertEqual(doc.count("</style>"), 1)
        self.assertEqual(doc.count("<style>"), 1)
        style = doc[doc.index("<style>"): doc.index("</style>")]
        self.assertNotIn("<", style[1:])
        self.assertNotIn("‮", doc)  # bidi overrides cannot reorder the visible text
        self.assertIn("�", doc)
        self.assertNotRegex(doc, r'(src|href)="(?!#|data:)')  # self-contained: no external resource or link

    def test_page_setup(self):
        css = theme.stylesheet("a4", "landscape", 'x"; } body { display:none } /*', "", "")
        self.assertIn("size: A4 landscape;", css)
        self.assertIn('content: "x\\22 ; } body { display:none } /*";', css)
        self.assertIn("size: letter portrait;", theme.stylesheet())
        self.assertEqual(theme.paper_for_zone("America/Chicago"), "letter")
        self.assertEqual(theme.paper_for_zone("Europe/Paris"), "a4")
        self.assertEqual(theme.paper_for_zone(None), "a4")
        with self.assertRaises(ValueError):
            theme.stylesheet("legal")
        with self.assertRaises(ValueError):
            theme.stylesheet("letter", "sideways")

    def test_css_string_escapes(self):
        self.assertEqual(theme.css_string('a"b\\c\n</style>'), '"a\\22 b\\5c c\\a \\3c \\2f style\\3e "'.replace("\\2f ", "/"))
        self.assertTrue(re.fullmatch(r'"[^"<>\n]*"', theme.css_string("é<>\"\n" * 5)))

    def test_dark_screen_block_only_for_screen(self):
        css = theme.stylesheet()
        self.assertIn("@media screen and (prefers-color-scheme: dark)", css)
        self.assertNotIn("@media print and (prefers-color-scheme", css)


if __name__ == "__main__":
    unittest.main()
