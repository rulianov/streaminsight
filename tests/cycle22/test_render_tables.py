"""Shared renderer (cycle 22 W0): CSV (single and zip), XLSX read back with openpyxl, file names, outputs, attachments.

Update goldens: UPDATE_GOLDEN=1 PYTHONPATH=src:tests python -m unittest cycle22.test_render_tables
"""
from __future__ import annotations

import datetime as dt
import io
import unittest
import zipfile

import openpyxl

from streamscope.reporting import render as r
from streamscope.reporting.render import outputs

from .test_render_html import HOSTILE, TZ, golden, sample_document, sample_table

CREATED = dt.datetime(2026, 11, 2, 12, 0, 0)


class CsvTests(unittest.TestCase):
    def test_golden_csv(self):
        data = r.to_csv(sample_table(), TZ)
        self.assertTrue(data.startswith(b"\xef\xbb\xbf"))
        golden(self, "inputs.csv", data.decode("utf-8"))

    def test_formula_injection_neutralised(self):
        tbl = r.Table("t", [r.Column("a", "A")], [["=1+1"], ["+cmd"], ["-x"], ["@SUM(A1)"], ["\tx"], ["-"], ["ok"]])
        lines = r.to_csv(tbl).decode("utf-8-sig").splitlines()
        self.assertEqual(lines, ["A", "'=1+1", "'+cmd", "'-x", "'@SUM(A1)", "'\tx", "-", "ok"])

    def test_numbers_are_raw(self):
        tbl = r.Table("t", [r.Column("n", "N", "int"), r.Column("p", "P", "pct", 3), r.Column("d", "D", "duration"),
                            r.Column("f", "F", "float", 2)], [[1234567, 99.95, 3725.25, -0.001]])
        self.assertEqual(r.to_csv(tbl).decode("utf-8-sig").splitlines()[1], "1234567,99.95,3725.25,0")

    def test_datetime_columns_carry_offset_and_epoch(self):
        lines = r.to_csv(sample_table(), TZ).decode("utf-8-sig").splitlines()
        self.assertIn("First outage,First outage (epoch)", lines[0])
        self.assertIn("2026-11-01T01:30:00-04:00,1793511000", lines[1])
        self.assertIn("2026-11-01T01:30:00-05:00,1793514600", lines[2])

    def test_zip_bundle(self):
        t1 = sample_table()
        t2 = r.kv_table("Summary / <period>", [("Availability", 99.9), ("Inputs", 3)])
        t3 = r.kv_table("Summary : period", [("x", 1)])
        name, mime, data = r.csv_bundle([t1, t2, t3], TZ, "report-x.zip")
        self.assertEqual((name, mime), ("report-x.zip", "application/zip"))
        with zipfile.ZipFile(io.BytesIO(data)) as zf:
            self.assertEqual(zf.namelist(), ["Inputs.csv", "Summary-period.csv", "Summary-period-2.csv"])
            self.assertEqual(zf.read("Inputs.csv"), r.to_csv(t1, TZ))
            golden(self, "summary.csv", zf.read("Summary-period.csv").decode("utf-8"))
        self.assertEqual(r.csv_bundle([t1, t2, t3], TZ, "report-x.zip")[2], data)  # deterministic bytes
        single = r.csv_bundle([t1], TZ)
        self.assertEqual(single[:2], ("Inputs.csv", "text/csv; charset=utf-8"))
        with self.assertRaises(ValueError):
            r.csv_bundle([], TZ)


class XlsxTests(unittest.TestCase):
    def workbook(self, tbls):
        return openpyxl.load_workbook(io.BytesIO(r.to_xlsx(tbls, TZ, zone_label=TZ, created=CREATED)))

    def test_values_and_formats(self):
        wb = self.workbook([sample_table()])
        ws = wb["Inputs"]
        self.assertEqual([c.value for c in ws[1]], ["Input", "Availability", "Downtime", "Outages", "Mean bitrate (Mb/s)",
                                                   "First outage (America/New_York)", "SLA met"])
        self.assertEqual(ws.freeze_panes, "A2")
        self.assertEqual(ws.auto_filter.ref, "A1:G4")
        self.assertTrue(ws["A1"].font.b)
        self.assertAlmostEqual(ws["B2"].value, 0.99981)
        self.assertEqual(ws["B2"].number_format, "0.000%")
        self.assertAlmostEqual(ws["C2"].value.total_seconds(), 16.4, places=3)  # read back as an Excel time
        self.assertEqual(ws["C2"].number_format, "[h]:mm:ss")
        self.assertEqual(ws["D3"].value, 12345)
        self.assertEqual(ws["D3"].number_format, "#,##0")
        self.assertEqual(ws["E2"].value, 4.912)
        self.assertEqual(ws["E2"].number_format, "#,##0.00")
        self.assertIsNone(ws["E3"].value)  # NaN -> empty
        self.assertEqual(ws["F2"].value, dt.datetime(2026, 11, 1, 1, 30))
        self.assertEqual(ws["F2"].number_format, "yyyy-mm-dd hh:mm:ss")
        self.assertIs(ws["G2"].value, True)
        self.assertEqual(ws["A4"].value, HOSTILE.replace("\u202e", "\ufffd"))  # bidi override neutralised
        self.assertEqual(wb.properties.created, CREATED)

    def test_text_is_never_a_formula(self):
        wb = self.workbook([sample_table()])
        cell = wb["Inputs"]["A3"]
        self.assertEqual(cell.value, '=HYPERLINK("http://x")')
        self.assertEqual(cell.data_type, "s")

    def test_sheet_names(self):
        tbls = [r.kv_table(n, [("a", 1)]) for n in ("Frames: enc/1 [x]?*", "Frames: enc/1 [x]?*", "x" * 40, "'quoted'", "")]
        names = self.workbook(tbls).sheetnames
        self.assertEqual(names, ["Frames_ enc_1 _x___", "Frames_ enc_1 _x___ (2)", "x" * 31, "quoted", "Sheet"])
        self.assertTrue(all(len(n) <= 31 for n in names))

    def test_control_characters_dropped(self):
        wb = self.workbook([r.kv_table("c", [("bell\x07", "nul\x00x")])])
        self.assertEqual(wb["c"]["A2"].value, "bell")
        self.assertEqual(wb["c"]["B2"].value, "nulx")

    def test_empty_table_list(self):
        self.assertEqual(self.workbook([]).sheetnames, ["Empty"])


class FileNames(unittest.TestCase):
    def test_slug_and_names(self):
        self.assertEqual(r.slug("Ladder / summary <1>"), "Ladder-summary-1")
        self.assertEqual(r.slug("../../etc/passwd"), "etc-passwd")
        self.assertEqual(r.slug("‮файл"), "report")
        self.assertEqual(r.report_filename("report", "NOC daily", "2026-11-20", "PDF"), "report-NOC-daily-2026-11-20.pdf")
        self.assertEqual(r.report_filename("pq", 'a"b\r\nc', "", "xlsx"), "pq-a-b-c.xlsx")


class Outputs(unittest.TestCase):
    def test_build_all_formats(self):
        res = r.build_outputs(["html", "csv", "xlsx", "pdf", "csv"], html=sample_document(),
                              tables=[sample_table(), r.kv_table("Summary", [("a", 1)])], kind="report", name="NOC daily",
                              period="2026-11-01", tz=TZ, zone_label=TZ, created=CREATED)
        self.assertEqual([o.format for o in res.outputs if o.format != "pdf"], ["html", "csv", "xlsx"])
        self.assertEqual(res.get("csv").filename, "report-NOC-daily-2026-11-01.zip")
        self.assertEqual(res.get("xlsx").mime, outputs.MIME["xlsx"])
        self.assertEqual(res.get("html").attachment()[1], "text/html")
        if r.pdf_available():
            self.assertTrue(res.get("pdf").data.startswith(b"%PDF"))
        else:
            self.assertEqual(res.unavailable, {"pdf": r.PDF_UNAVAILABLE})
        with self.assertRaises(ValueError):
            r.build_outputs(["docx"], html="", tables=[], kind="r", name="n", period="")

    def test_single_table_csv_name(self):
        res = r.build_outputs(["csv"], html="", tables=[sample_table()], kind="pq", name="Ladder", period="", tz=TZ)
        self.assertEqual(res.get("csv").filename, "pq-Ladder.csv")

    def test_attachment_budget(self):
        mk = lambda fmt, n: r.Output(fmt, f"f.{fmt}", "x", b"0" * n)  # noqa: E731
        pdf_o, xlsx_o, csv_o = mk("pdf", 2_500_000), mk("xlsx", 700_000), mk("csv", 200_000)
        attached, left = r.fit_attachments([pdf_o, xlsx_o, csv_o])
        self.assertEqual([o.format for o in attached], ["pdf", "csv"])
        self.assertEqual([o.format for o in left], ["xlsx"])
        self.assertEqual(r.ATTACHMENT_BUDGET, 3 * 1024 * 1024)
        attached, left = r.fit_attachments([mk("pdf", 4_000_000)])
        self.assertEqual((attached, len(left)), ([], 1))


if __name__ == "__main__":
    unittest.main()
