"""PQ reports (cycle 20 W6): model, worst segments, outputs, templates, queue and routes. No FFmpeg needed.

Goldens: tests/goldens/pq-report/*.html (fixed clock, fixed ids). Accept intended changes with
UPDATE_GOLDEN=1 PYTHONPATH=src python -m unittest tests.test_pq_report
"""
from __future__ import annotations

import csv
import http.client
import io
import json
import math
import os
import shutil
import tempfile
import threading
import time
import unittest
import zipfile
from html.parser import HTMLParser
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from streamscope import pq, pq_report, pq_reports
from streamscope.pq_jobs import CSV_COLUMNS
from streamscope.reporting import render as r

GOLDEN = Path(__file__).parent / "goldens" / "pq-report"
CREATED = 1795300000.0          # 2026-11-21, fixed clock for goldens
HOSTILE = "<img src=x onerror=alert(1)>‮evil"


def wave(n: int, base: float, drop_at: int | None = None, depth: float = 30.0) -> list[float]:
    values = [round(base + 3 * math.sin(i / 7.0), 4) for i in range(n)]
    if drop_at is not None:
        values[drop_at] = round(base - depth, 4)
    return values


def make_result(ref: str, out: str, n: int = 300, rate: float = 29.97, base: float = 90.0,
                interlaced_ref: bool = False, extended: bool = False, drop_at: int | None = None,
                offset: float = 1.0) -> dict:
    step = 2 if interlaced_ref else 1
    frames = {"t": [round(i / rate, 4) for i in range(n)], "ref_t": [round(offset + i / rate, 4) for i in range(n)],
              "output_frame": list(range(n)), "reference_frame": [int(offset * rate * step) + i * step for i in range(n)],
              "similarity": [0.97] * n, "ref_pts": [round(10 + offset + i / rate, 6) for i in range(n)],
              "out_pts": [round(1.4 + i / rate, 6) for i in range(n)],
              "ref_field": [0 if interlaced_ref else None] * n, "out_field": [None] * n,
              "vmaf": wave(n, base, drop_at), "psnr_y": wave(n, base / 2, drop_at, 10),
              "psnr_cb": wave(n, base / 2 + 2), "psnr_cr": wave(n, base / 2 + 1),
              "ssim": [round(0.99 - 0.0001 * (i % 9), 5) for i in range(n)]}
    if extended:
        frames["vmaf_neg"] = wave(n, base - 2, drop_at)
        frames["ms_ssim"] = [round(0.985 - 0.0001 * (i % 5), 5) for i in range(n)]
    metrics = [k for k in pq.METRICS if k in frames]
    side = lambda path, w, h, inter, r_: {"name": Path(path).name, "path": path, "index": 0, "codec": "h264",
                                          "width": w, "height": h, "pix_fmt": "yuv420p", "interlaced": inter,
                                          "rate": r_, "duration": n / rate + 0.5, "format": "mpegts",
                                          "filters": "scale=1920:1080:flags=bicubic", "parity": "tff" if inter else None}
    return {"version": 1, "model": "hd", "model_label": "HD TV: 1080p display at 3 picture heights (vmaf_v0.6.1)",
            "reference": side(ref, 1920, 1080, interlaced_ref, rate * step), "output": side(out, 1280, 720, False, rate),
            "compare": {"width": 1920, "height": 1080, "pix_fmt": "yuv420p", "frames": n, "extended": extended,
                        "vmaf_filter": "libvmaf=model=version=vmaf_v0.6.1"},
            "alignment": {"offset_s": offset, "manual": False, "ref_step": step, "dis_step": 1, "similarity": 0.97,
                          "confidence": "high", "low_pairs": 0, "outside_reference": 0,
                          "events": [{"output_frame": 120, "time": 4.004, "frames": 2, "kind": "missing",
                                      "text": "2 picture(s) missing from the output"}] if drop_at else []},
            "warnings": ["no colour matrix tag on the reference: both are compared as coded, without conversion"],
            "summary": {m: pq.summary(frames[m], harmonic=m.startswith("vmaf")) for m in metrics}, "frames": frames}


def make_job(job_id: str, ref: str, out: str, batch: str = "1795290000-aaaaaaaa", batch_name: str = "Ladder A",
             out_meta: dict | None = None, ref_meta: dict | None = None) -> dict:
    side = lambda path, meta: {"path": path, "name": Path(path).name, "stream": 0, "scan": "auto",
                               **({"meta": meta} if meta else {})}
    return {"id": job_id, "status": "complete", "progress": 1.0, "created": 1795290000.0, "model": "hd",
            "reference": side(ref, ref_meta), "output": side(out, out_meta), "batch": batch, "batch_name": batch_name}


REF_A, REF_B = "/media/pq/references/master-1080i.mov", "/media/pq/references/sports-720p.mxf"
OUT = ["/media/pq/outputs/ladder-1080p-6M.ts", "/media/pq/outputs/ladder-720p-3M.ts", "/media/pq/outputs/sports-720p.ts"]


def fixture_entries() -> list[tuple[dict, dict]]:
    return [
        (make_job("1795290000-00000001", REF_A, OUT[0], out_meta={"title": "Top rung", "settings": [["crf", "18"]]},
                  ref_meta={"title": "Master snapshot"}),
         make_result(REF_A, OUT[0], base=94, interlaced_ref=True, extended=True)),
        (make_job("1795290000-00000002", REF_A, OUT[1], out_meta={"title": "720p rung"}),
         make_result(REF_A, OUT[1], base=86, interlaced_ref=True, extended=True, drop_at=150)),
        (make_job("1795290000-00000003", REF_B, OUT[2], batch="1795290000-bbbbbbbb", batch_name="Sports"),
         make_result(REF_B, OUT[2], base=80, drop_at=0)),
    ]


LIVE = {REF_A: {"title": "Master 1080i", "description": "Studio master, 59.94i", "effective_role": "reference",
                "tags": ["master", "studio"], "settings": [], "origin": {"source": "SFTP lab-nas"}, "sha256": "ab" * 32},
        OUT[1]: {"title": "Rung 720p", "tags": ["ladder"], "settings": [["preset", "slow"], ["bitrate", "3M"]]}}
SIZES = {OUT[0]: 6_000_000 * 10 // 8, OUT[1]: 3_000_000 * 10 // 8, OUT[2]: 2_000_000 * 10 // 8}
THUMB = b"\xff\xd8\xff\xe0fake-jpeg\xff\xd9"


def model():
    return pq_report.build_model(fixture_entries(), LIVE.get, SIZES.get)


class _Balance(HTMLParser):
    VOID = {"br", "hr", "img", "meta", "link", "col", "wbr", "input", "source"}

    def __init__(self):
        super().__init__()
        self.stack, self.errors, self.tags = [], [], []

    def handle_starttag(self, tag, attrs):
        self.tags.append((tag, dict(attrs)))
        if tag not in self.VOID and tag not in ("path", "line", "rect", "circle", "polyline", "text", "tspan", "title",
                                                "g", "svg"):
            self.stack.append(tag)

    def handle_endtag(self, tag):
        if tag in ("path", "line", "rect", "circle", "polyline", "text", "tspan", "title", "g", "svg"):
            return
        if not self.stack or self.stack[-1] != tag:
            self.errors.append(tag)
        else:
            self.stack.pop()


class ModelTests(unittest.TestCase):
    def test_names_groups_bitrate_and_metadata(self):
        m = model()
        self.assertEqual([j["name"] for j in m["jobs"]], ["Top rung", "Rung 720p", "sports-720p"])
        self.assertEqual(m["jobs"][0]["reference"]["name"], "Master 1080i")            # live beats the snapshot
        self.assertEqual(m["jobs"][2]["reference"]["name"], "sports-720p")            # no metadata: file stem
        self.assertEqual([g["jobs"] for g in m["groups"]], [[0, 1], [2]])
        self.assertAlmostEqual(m["jobs"][0]["bitrate_kbps"], 6_000_000 * 10 / 8 * 8 / (300 / 29.97 + .5) / 1000)
        self.assertEqual(m["set_names"], ["Ladder A", "Sports"])
        self.assertEqual(m["jobs"][1]["meta"]["settings"], [["preset", "slow"], ["bitrate", "3M"]])
        self.assertEqual(m["jobs"][0]["reference"]["meta"]["role"], "reference")
        self.assertEqual(pq_report.resolve_title("{set name}", "", m["set_names"]), "Ladder A + Sports")
        self.assertEqual(pq_report.resolve_title("{set name}", "", []), "Picture quality report")
        self.assertEqual(pq_report.resolve_title("{set name}", "Mine", ["x"]), "Mine")

    def test_metadata_lookup_failure_falls_back_to_snapshot(self):
        def broken(path):
            raise OSError("catalog down")
        m = pq_report.build_model(fixture_entries(), broken, None)
        self.assertEqual(m["jobs"][0]["reference"]["name"], "Master snapshot")
        self.assertIsNone(m["jobs"][0]["bitrate_kbps"])

    def test_duplicate_names_get_the_file_name(self):
        entries = fixture_entries()[:2]
        for job, _ in entries:
            job["output"]["meta"] = {"title": "Same"}
        m = pq_report.build_model(entries)
        self.assertEqual([j["name"] for j in m["jobs"]], ["Same (ladder-1080p-6M.ts)", "Same (ladder-720p-3M.ts)"])


class WorstSegmentTests(unittest.TestCase):
    def test_non_overlapping_lowest_windows(self):
        t = [i / 10 for i in range(100)]
        v = [90.0] * 100
        v[50] = 10.0
        v[20:25] = [80.0] * 5
        found = pq_report.worst_segments(t, v, 1.0, 5)
        self.assertEqual(len(found), 5)
        for a in found:
            for b in found:
                if a is not b:
                    self.assertTrue(a["end"] < b["start"] or b["end"] < a["start"])
        self.assertEqual(found[0]["min_index"], 50)
        self.assertEqual(found[0]["min"], 10.0)
        self.assertEqual(found[1]["min_index"], 20)
        self.assertEqual([f["end"] - f["start"] + 1 for f in found], [10] * 5)
        self.assertLessEqual(found[0]["mean"], found[1]["mean"])

    def test_edge_windows_and_short_series(self):
        t = [i / 10 for i in range(50)]
        v = [90.0] * 50
        v[0], v[49] = 1.0, 2.0
        found = pq_report.worst_segments(t, v, 1.0, 2)
        self.assertEqual({(f["start"], f["min_index"]) for f in found}, {(0, 0), (40, 49)})
        short = pq_report.worst_segments([0, .1, .2], [5, 4, None], 10.0, 3)
        self.assertEqual(len(short), 1)
        self.assertEqual((short[0]["start"], short[0]["end"], short[0]["min"]), (0, 2, 4))
        self.assertEqual(pq_report.worst_segments([], [], 1, 3), [])
        self.assertEqual(pq_report.worst_segments([0, 1], [None, None], 1, 3), [])

    def test_smoothing_and_downsampling_keep_the_drop(self):
        m = model()
        job = m["jobs"][1]
        points = list(zip(job["frames"]["t"] * 20, job["frames"]["vmaf"] * 20))   # 6000 points, drop repeated
        reduced = r.downsample_minmax(points, 1500)
        self.assertLessEqual(len(reduced), 1500)
        self.assertEqual(min(y for _, y in reduced), min(job["frames"]["vmaf"]))
        import numpy as np
        t = np.arange(100) / 10
        smoothed = pq_report.smooth(t, np.full(100, 50.0), 1.0)
        self.assertTrue(np.allclose(smoothed[np.isfinite(smoothed)], 50.0))
        self.assertIs(pq_report.smooth(t, t, 0), t)


class TemplateTests(unittest.TestCase):
    def test_defaults_and_builtins(self):
        doc = pq_report.clean_template({"name": "Mine"})
        self.assertEqual((doc["paper"], doc["orientation"], doc["title"], doc["formats"]),
                         ("letter", "portrait", "{set name}", ["html"]))
        self.assertEqual(doc["sections"][1], {"type": "summary_table", **pq_report.SECTIONS["summary_table"][1]})
        for item in pq_reports.builtin_templates(pdf_ok=False):
            self.assertTrue(item["builtin"])
            self.assertNotIn("pdf", item["formats"])
            self.assertEqual(pq_report.clean_template(pq_reports.template_body(item))["name"], item["name"])
        full = next(t for t in pq_reports.builtin_templates(True) if t["id"] == "builtin-full")
        self.assertEqual([s["type"] for s in full["sections"]], list(pq_report.SECTIONS))
        self.assertIn("pdf", full["formats"])

    def test_refusals(self):
        bad = [({"version": 2}, "version"), ({"paper": "legal"}, "paper"), ({"metrics": []}, "at least one"),
               ({"metrics": ["vmaf", "bogus"]}, "bogus"), ({"sections": []}, "1 to 20"),
               ({"sections": [{"type": "nope"}]}, "type"), ({"sections": [{"type": "cover", "x": 1}]}, "no option"),
               ({"sections": [{"type": "worst_segments", "count": 0}]}, "count"),
               ({"sections": [{"type": "worst_segments", "window_s": "2"}]}, "window_s"),
               ({"sections": [{"type": "thresholds", "pass": 80, "warn": 90}]}, "warn"),
               ({"sections": [{"type": "per_frame", "metric": "psnr"}]}, "metric"),
               ({"formats": ["docx"]}, "docx"), ({"title": "x" * 201}, "longer"), ({"extra": 1}, "unknown"),
               ({"sections": [{"type": "cover", "notes": "yes"}]}, "true or false")]
        for data, text in bad:
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, text):
                pq_report.clean_template(data)
        with self.assertRaisesRegex(ValueError, "name"):
            pq_report.clean_template({}, require_name=True)

    def test_request(self):
        ok = pq_report.clean_request({"template_id": "builtin-full", "job_ids": ["1795290000-00000001"],
                                      "notes": "a\r\nb\x07", "formats": ["xlsx", "html"]})
        self.assertEqual((ok["notes"], ok["formats"]), ("a\nb", ["html", "xlsx"]))
        for data, text in [({"job_ids": ["1795290000-00000001"]}, "not both"),
                           ({"template_id": "x", "template": {}, "job_ids": []}, "not both"),
                           ({"template_id": "../x", "job_ids": ["1795290000-00000001"]}, "template not found"),
                           ({"template_id": "builtin-full", "job_ids": []}, "1 to 48"),
                           ({"template_id": "builtin-full", "job_ids": ["1795290000-00000001"] * 2}, "twice"),
                           ({"template_id": "builtin-full", "job_ids": ["../../etc"]}, "comparison not found"),
                           ({"template_id": "builtin-full", "job_ids": ["1795290000-00000001"], "notes": "x" * 4001},
                            "longer"),
                           ({"template_id": "builtin-full", "job_ids": [str(i) for i in range(49)]}, "1 to 48")]:
            with self.subTest(data=data), self.assertRaisesRegex(ValueError, text):
                pq_report.clean_request(data)


def full_template(**extra) -> dict:
    sections = [{"type": t} for t in pq_report.SECTIONS]
    sections.append({"type": "per_frame", "metric": "psnr_y", "smoothing_s": 0.5, "one_chart_per_encode": True})
    return pq_report.clean_template({"name": "Golden", "metrics": ["vmaf", "vmaf_neg", "psnr_y", "ssim"],
                                     "sections": sections, "formats": ["html", "csv", "xlsx"], **extra})


class OutputTests(unittest.TestCase):
    maxDiff = None

    def render(self, template=None, title="Ladder A + Sports", notes="Run for the November ladder.\n\nSecond paragraph.",
               thumbnails=lambda doc, result, picture: (THUMB, THUMB)):
        warnings = []
        html = pq_report.render_html(model(), template or full_template(), title=title, notes=notes, created=CREATED,
                                     tz="America/New_York", thumbnails=thumbnails, warnings=warnings)
        return html, warnings

    def check_golden(self, name: str, text: str) -> None:
        path = GOLDEN / name
        if os.environ.get("UPDATE_GOLDEN") or not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
        self.assertEqual(text, path.read_text(), f"golden {name} differs (UPDATE_GOLDEN=1 to accept)")

    def test_golden_full_html(self):
        html, warnings = self.render()
        self.assertEqual(warnings, [])
        self.check_golden("full.html", html)
        parser = _Balance()
        parser.feed(html)
        self.assertEqual((parser.stack, parser.errors), ([], []))
        windows = sum(len(pq_report.worst_segments(j["frames"]["t"], j["frames"]["vmaf"], 2.0, 5)) for j in model()["jobs"])
        self.assertEqual(sum(1 for tag, _ in parser.tags if tag == "img"), 2 * windows)  # reference + output per window
        self.assertGreaterEqual(windows, 6)
        self.assertNotIn("<script", html)
        self.assertIn("Studio master, 59.94i", html)
        self.assertIn("preset=slow; bitrate=3M", html)
        self.assertIn("2 picture(s) missing from the output", html)
        self.assertIn("Reference: Master 1080i", html)

    def test_golden_summary_html(self):
        item = next(t for t in pq_reports.builtin_templates(False) if t["id"] == "builtin-summary")
        html, _ = self.render(pq_report.clean_template(pq_reports.template_body(item)), notes="")
        self.check_golden("summary.html", html)

    def test_hostile_text_is_escaped(self):
        entries = fixture_entries()
        entries[0][0]["output"]["meta"] = {"title": HOSTILE, "settings": [[HOSTILE, HOSTILE]]}
        m = pq_report.build_model(entries, {REF_A: {"title": HOSTILE, "description": HOSTILE}}.get)
        html = pq_report.render_html(m, full_template(), title=HOSTILE, notes=HOSTILE, created=CREATED,
                                     thumbnails=None)
        self.assertNotIn("<img src=x", html)
        self.assertNotIn("‮", html)
        self.assertIn("&lt;img src=x onerror=alert(1)&gt;", html)
        outputs, _, _ = pq_report.generate(m, full_template(), ["csv", "xlsx"], title=HOSTILE, created=CREATED)
        for out in outputs:
            self.assertNotIn("‮".encode(), out.data)
            self.assertTrue(out.filename.startswith("pq-report-img-src-x-onerror-alert-1-evil-"))

    def test_thumbnail_failure_is_a_warning(self):
        def fail(doc, result, picture):
            raise ValueError("file is gone")
        html, warnings = self.render(thumbnails=fail)
        self.assertEqual(warnings, [f"thumbnails unavailable for {n}: file is gone"
                                    for n in ("Top rung", "Rung 720p", "sports-720p")])
        self.assertNotIn("<img", html)
        self.assertIn("thumbnails unavailable for Top rung", html)

    def test_csv_xlsx_and_pdf_fallback(self):
        progress = []
        outputs, unavailable, warnings = pq_report.generate(
            model(), full_template(), ["csv", "xlsx", "pdf"], title="Ladder", created=CREATED, tz="America/New_York",
            progress=lambda f, phase: progress.append((f, phase)))
        self.assertEqual([o.format for o in outputs], ["csv", "xlsx"] + (["pdf"] if r.pdf_available() else []))
        if not r.pdf_available():
            self.assertEqual(unavailable, {"pdf": r.PDF_UNAVAILABLE})
        self.assertEqual(progress[-1], (1.0, ""))
        self.assertEqual([f for f, _ in progress], sorted(f for f, _ in progress))
        csv_out = outputs[0]
        self.assertEqual(csv_out.filename, "pq-report-Ladder-2026-11-21.zip")
        archive = zipfile.ZipFile(io.BytesIO(csv_out.data))
        self.assertEqual(archive.namelist(), ["summary.csv", "frames-1-Top-rung.csv", "frames-2-Rung-720p.csv",
                                              "frames-3-sports-720p.csv"])
        summary = list(csv.reader(io.StringIO(archive.read("summary.csv").decode("utf-8-sig"))))
        self.assertEqual(summary[0][:8], ["#", "Encode", "File", "Reference", "Comparison set", "Bitrate (kb/s)",
                                          "Pictures", "VMAF mean"])
        self.assertEqual([row[1] for row in summary[1:]], ["Top rung", "Rung 720p", "sports-720p"])  # sorted by VMAF
        frames = list(csv.reader(io.StringIO(archive.read("frames-3-sports-720p.csv").decode("utf-8-sig"))))
        self.assertEqual(frames[0], [CSV_COLUMNS[k] for k in CSV_COLUMNS
                                     if k in fixture_entries()[2][1]["frames"]])
        self.assertEqual(len(frames), 301)
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(outputs[1].data))
        self.assertEqual(wb.sheetnames, ["Summary", "Chart", "Metadata", "Frames 1", "Frames 2", "Frames 3"])
        self.assertEqual(len(wb["Chart"]._charts), 1)
        self.assertEqual(wb["Frames 2"].max_row, 301)
        self.assertEqual(wb["Metadata"].cell(2, 2).value, "Master 1080i")
        self.assertIsInstance(wb["Summary"].cell(2, 8).value, float)

    @unittest.skipIf(r.pdf_available(), "WeasyPrint is installed: the real PDF path is used")
    def test_pdf_unavailable_is_refused_at_create(self):
        with self.assertRaisesRegex(ValueError, "PDF output is not available"):
            pq_reports.check_pdf(["html", "pdf"], r.pdf_available())

    @unittest.skipUnless(r.pdf_available(), "WeasyPrint/Pango not installed")
    def test_real_pdf(self):
        outputs, unavailable, _ = pq_report.generate(model(), full_template(), ["pdf"], title="Ladder", created=CREATED)
        self.assertEqual(unavailable, {})
        self.assertTrue(outputs[0].data.startswith(b"%PDF"))


class FakePq:
    """The part of PqJobs the report queue uses: get(), _job() and root (result files)."""

    def __init__(self, root: Path, entries):
        self.root = root
        self.jobs = {}
        for doc, result in entries:
            self.jobs[doc["id"]] = doc
            (root / f"{doc['id']}.result.json").write_text(json.dumps(result))

    def _job(self, job_id):
        if job_id not in self.jobs:
            raise ValueError("comparison not found")
        return self.jobs[job_id]

    def get(self, job_id):
        doc = dict(self._job(job_id))
        if doc["status"] == "complete":
            doc["result"] = json.loads((self.root / f"{job_id}.result.json").read_text())
        return doc


class QueueTests(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="pq-reports-"))
        (self.tmp / "pq-jobs").mkdir()
        entries = fixture_entries()
        queued = make_job("1795290000-00000009", REF_A, OUT[0])
        queued["status"] = "running"
        self.pq = FakePq(self.tmp / "pq-jobs", entries)
        self.pq.jobs[queued["id"]] = queued
        self.ids = [doc["id"] for doc, _ in entries]

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def reports(self, **extra) -> pq_reports.PqReports:
        return pq_reports.PqReports(self.tmp, self.pq, LIVE.get, self.tmp / "cache", **extra)

    def wait(self, reports, report_id, timeout=120):
        deadline = time.time() + timeout
        while reports.get(report_id)["status"] in ("queued", "running") and time.time() < deadline:
            time.sleep(.1)
        return reports.get(report_id)

    def test_templates_crud(self):
        reports = self.reports(start=False)
        item = reports.save_template({"name": "Ladder", "metrics": ["vmaf"], "formats": ["xlsx"]})
        self.assertRegex(item["id"], r"^tpl-[0-9a-f]{8}$")
        self.assertFalse(item["builtin"])
        with self.assertRaisesRegex(ValueError, 'a template named "ladder" already exists'):
            reports.save_template({"name": "ladder"})
        with self.assertRaisesRegex(ValueError, "already exists"):
            reports.save_template({"name": "Summary"})
        updated = reports.save_template({**item, "name": "Ladder v2"}, item["id"])
        self.assertEqual((updated["id"], updated["name"], updated["created"]), (item["id"], "Ladder v2", item["created"]))
        names = [t["name"] for t in reports.templates()["templates"]]
        self.assertEqual(names, ["Summary", "Full technical", "Data only", "Ladder v2"])
        with self.assertRaisesRegex(ValueError, "read-only"):
            reports.save_template({"name": "X"}, "builtin-full")
        with self.assertRaisesRegex(ValueError, "read-only"):
            reports.delete_template("builtin-full")
        self.assertEqual(reports.delete_template(item["id"]), {"deleted": item["id"]})
        with self.assertRaisesRegex(ValueError, "template not found"):
            reports.delete_template(item["id"])
        with mock.patch.object(pq_reports, "MAX_TEMPLATES", 1):
            reports.save_template({"name": "One"})
            with self.assertRaisesRegex(ValueError, "at most 1 templates"):
                reports.save_template({"name": "Two"})

    def test_create_refusals(self):
        reports = self.reports(start=False)
        with self.assertRaisesRegex(ValueError, "comparison not found"):
            reports.create({"template_id": "builtin-full", "job_ids": ["1795290000-0000000a"]})
        with self.assertRaisesRegex(ValueError, "comparison 1795290000-00000009 is not complete"):
            reports.create({"template_id": "builtin-full", "job_ids": ["1795290000-00000009"]})
        with self.assertRaisesRegex(ValueError, "template not found"):
            reports.create({"template_id": "tpl-00000000", "job_ids": self.ids})
        with mock.patch.object(pq_reports.PqReports, "pdf_ok", staticmethod(lambda: False)):
            with self.assertRaisesRegex(ValueError, "PDF output is not available"):
                reports.create({"template_id": "builtin-full", "job_ids": self.ids, "formats": ["pdf"]})
            doc = reports.create({"template_id": "builtin-summary", "job_ids": self.ids})  # builtin drops pdf
            self.assertEqual(doc["formats"], ["html"])
        with mock.patch.object(pq_reports, "MAX_ACTIVE", 1):
            with self.assertRaisesRegex(ValueError, "too many reports"):
                reports.create({"template_id": "builtin-data", "job_ids": self.ids})
        with self.assertRaisesRegex(ValueError, "at most 12"):
            reports.preview({"template_id": "builtin-full", "job_ids": [f"1795290000-{i:08x}" for i in range(13)]})

    def test_generate_in_child_process_pin_prune_delete(self):
        reports = self.reports()
        try:
            doc = reports.create({"template_id": "builtin-full", "job_ids": self.ids, "formats": ["html", "csv", "xlsx"],
                                  "notes": "hello"})
            self.assertEqual((doc["status"], doc["title"], doc["jobs"]), ("queued", "Ladder A + Sports", 3))
            self.assertNotIn("title_override", doc)
            done = self.wait(reports, doc["id"])
            self.assertEqual(done["status"], "complete", done.get("error"))
            self.assertEqual([f["format"] for f in done["files"]], ["html", "csv", "xlsx"])
            # thumbnails: the media files do not exist, so the report notes it and carries on
            self.assertTrue(done["warnings"] and all("thumbnails unavailable" in w for w in done["warnings"]))
            path, item = reports.file(doc["id"], "html")
            self.assertEqual(path.stat().st_size, item["size"])
            self.assertIn(b"hello", path.read_bytes())
            self.assertEqual(sorted(p.name for p in path.parent.iterdir()),
                             sorted([f["name"] for f in done["files"]] + ["report.json"]))
            with self.assertRaisesRegex(FileNotFoundError, "no pdf file"):
                reports.file(doc["id"], "pdf")
            with self.assertRaisesRegex(ValueError, "format must be"):
                reports.file(doc["id"], "exe")
            self.assertTrue(reports.pin(doc["id"], {"pinned": True})["pinned"])
            with self.assertRaisesRegex(ValueError, "pinned"):
                reports.pin(doc["id"], {"pinned": 1})
            second = self.wait(reports, reports.create({"template_id": "builtin-data", "job_ids": self.ids[:1]})["id"])
            self.assertRegex(" ".join(f["name"] for f in second["files"]),
                             r"^pq-report-Ladder-A-\d{4}-\d\d-\d\d\.zip pq-report-Ladder-A-\d{4}-\d\d-\d\d\.xlsx$")
            # limits: one report allowed -> the unpinned one goes, the pinned one stays
            reports.max_reports = 1
            self.assertEqual(reports.prune(), [second["id"]])
            listing = reports.list()
            self.assertEqual([d["id"] for d in listing["reports"]], [doc["id"]])
            self.assertIn("deleted automatically", listing["warning"])
            self.assertEqual(listing["total_bytes"], done["size"])
            # restart: state reloads from disk
            again = self.reports(start=False)
            self.assertEqual(again.get(doc["id"])["files"], done["files"])
            self.assertTrue(again.last_pruned)
            self.assertEqual(reports.delete(doc["id"]), {"deleted": doc["id"]})
            self.assertFalse((self.tmp / "reports" / doc["id"]).exists())
            with self.assertRaisesRegex(ValueError, "report not found"):
                reports.get(doc["id"])
        finally:
            reports.stop()

    def test_failed_child_reports_error(self):
        reports = self.reports()
        try:
            (self.pq.root / f"{self.ids[0]}.result.json").write_text("{broken")
            doc = reports.create({"template_id": "builtin-data", "job_ids": self.ids[:1]})
            done = self.wait(reports, doc["id"])
            self.assertEqual(done["status"], "failed")
            self.assertTrue(done["error"])
        finally:
            reports.stop()

    def test_prune_plan_and_listing_warning(self):
        docs = [{"id": str(i), "created": i, "size": 10, "status": "complete", "pinned": i == 0} for i in range(5)]
        docs.append({"id": "run", "created": -1, "size": 10, "status": "running"})
        self.assertEqual(pq_reports.prune_plan(docs, 3, 10**9), ["1", "2", "3"])
        self.assertEqual(pq_reports.prune_plan(docs, 100, 35), ["1", "2", "3"])
        self.assertEqual(pq_reports.listing(docs, 6, 10**9)["warning"][:24], "Reports are close to the")
        self.assertEqual(pq_reports.listing(docs[:1], 200, 10**9)["warning"], "")


class RouteTests(unittest.TestCase):
    """The /api/pq/report* block in app.py."""

    def test_routes(self):
        from http.server import ThreadingHTTPServer
        from streamscope.app import ApiHandler

        tmp = Path(tempfile.mkdtemp(prefix="pq-report-routes-"))
        (tmp / "pq-jobs").mkdir()
        entries = fixture_entries()
        fake = FakePq(tmp / "pq-jobs", entries)
        ids = [doc["id"] for doc, _ in entries]
        reports = pq_reports.PqReports(tmp, fake, LIVE.get, tmp / "cache")
        with mock.patch.object(ApiHandler, "pq_reports", reports, create=True), \
                mock.patch.object(ApiHandler, "manager", SimpleNamespace(settings={}), create=True):
            server = ThreadingHTTPServer(("127.0.0.1", 0), ApiHandler)
            threading.Thread(target=server.serve_forever, daemon=True).start()

            def call(method, path, body=None):
                conn = http.client.HTTPConnection("127.0.0.1", server.server_port, timeout=30)
                conn.request(method, path, body=json.dumps(body) if body is not None else None,
                             headers={"Content-Type": "application/json"})
                response = conn.getresponse()
                data = response.read()
                conn.close()
                kind = response.getheader("Content-Type") or ""
                return response.status, (json.loads(data) if kind.startswith("application/json") else data), response
            try:
                status, caps, _ = call("GET", "/api/pq/reports/capabilities")
                self.assertEqual((status, caps["thumbnails"], caps["max_jobs"]), (200, True, 48))
                status, item, _ = call("POST", "/api/pq/report-templates", {"name": "Mine", "formats": ["html"]})
                self.assertEqual(status, 201)
                self.assertEqual(call("PUT", f"/api/pq/report-templates/{item['id']}", {"name": "Mine 2"})[1]["name"],
                                 "Mine 2")
                self.assertEqual(len(call("GET", "/api/pq/report-templates")[1]["templates"]), 4)
                self.assertEqual(call("DELETE", f"/api/pq/report-templates/{item['id']}")[1], {"deleted": item["id"]})
                self.assertEqual(call("DELETE", "/api/pq/report-templates/builtin-full")[:2],
                                 (400, {"error": "built-in templates are read-only"}))
                status, page, response = call("POST", "/api/pq/reports/preview",
                                              {"template_id": "builtin-summary", "job_ids": ids})
                self.assertEqual(status, 200)
                self.assertTrue(page.startswith(b"<!doctype html>"))
                self.assertIn("default-src 'none'", response.getheader("Content-Security-Policy"))
                status, doc, _ = call("POST", "/api/pq/reports", {"template_id": "builtin-data", "job_ids": ids})
                self.assertEqual((status, doc["status"]), (202, "queued"))
                deadline = time.time() + 60
                while call("GET", f"/api/pq/reports/{doc['id']}")[1]["status"] != "complete" and time.time() < deadline:
                    time.sleep(.1)
                status, body, response = call("GET", f"/api/pq/reports/{doc['id']}/download?format=xlsx")
                self.assertEqual(status, 200)
                self.assertTrue(body.startswith(b"PK"))
                self.assertRegex(response.getheader("Content-Disposition"), r"^attachment; filename\*=UTF-8''pq-report-")
                self.assertEqual(call("GET", f"/api/pq/reports/{doc['id']}/download?format=html")[:2],
                                 (404, {"error": "this report has no html file"}))
                self.assertEqual(call("GET", f"/api/pq/reports/{doc['id']}/download?format=exe")[0], 400)
                self.assertEqual(call("PUT", f"/api/pq/reports/{doc['id']}", {"pinned": True})[1]["pinned"], True)
                self.assertEqual(call("GET", "/api/pq/reports")[1]["reports"][0]["id"], doc["id"])
                self.assertEqual(call("DELETE", f"/api/pq/reports/{doc['id']}")[1], {"deleted": doc["id"]})
                self.assertEqual(call("GET", f"/api/pq/reports/{doc['id']}")[:2], (400, {"error": "report not found"}))
            finally:
                server.shutdown()
                server.server_close()
                reports.stop()
                shutil.rmtree(tmp, ignore_errors=True)


if __name__ == "__main__":
    unittest.main()
