"""Cycle 22 W2: report figures from aggregates (streamscope/reporting/compute.py) and their rendering (output.py)."""
import io
import unittest
import zipfile

from streamscope.reporting import compute as cp
from streamscope.reporting import output
from streamscope.reporting import render as r

T = 1_795_000_000 // 86400 * 86400  # a UTC midnight
DAY = 86400


def data(intervals, **extra):
    streams = {sid: {"id": sid, "name": sid.upper(), "removed": False, "protocol": "udp"} for sid in intervals}
    return {"now": T + 10 * DAY, "streams": streams, "intervals": intervals, "buckets": [], "codes": [], "history": {},
            "sets": [], "maintenance": [], "events": [], "host": {}, "coverage": {"tr101290_exact_from": T}, **extra}


def run(intervals, options=None, scope=None, **extra):
    # the figures of availability method 1 (2.1.0); method 2 is tested in tests/r2_2/reports
    d = {"name": "Test", "options": {"availability_method": 1, **(options or {})}, "scope": scope or {"all": True}}
    return cp.compute(d, {"from": T, "to": T + DAY, "label": "x", "preset": "custom"}, "UTC", data(intervals, **extra))


class Figures(unittest.TestCase):
    def test_availability_mtbf_mttr(self):
        rep = run({"a": [[T, T + 1000, "up", ""], [T + 1000, T + 1100, "no_signal", "no packets"],
                         [T + 1100, T + 5000, "up", ""], [T + 5000, T + 5004, "no_signal", ""],  # glitch
                         [T + 5004, T + 80000, "up", ""], [T + 80000, T + 80400, "unknown", ""],
                         [T + 80400, T + DAY, "up", ""]]})
        a = rep["inputs"][0]
        m = DAY - 400
        self.assertEqual(a["outages"], 1)
        self.assertEqual(a["glitches"], 1)
        self.assertAlmostEqual(a["down_s"], 100)
        self.assertAlmostEqual(a["availability_pct"], 100 * (m - 100) / m)
        self.assertAlmostEqual(a["mttr_s"], 100)
        self.assertAlmostEqual(a["mtbf_s"], m - 100)
        self.assertAlmostEqual(a["coverage_pct"], 100 * m / DAY)
        self.assertEqual(rep["outages"][0]["reason"], "no packets")

    def test_unknown_as_down_and_maintenance(self):
        ivs = {"a": [[T, T + 1000, "up", ""], [T + 1000, T + 2000, "no_signal", ""], [T + 2000, T + 3000, "unknown", ""],
                     [T + 3000, T + DAY, "up", ""]]}
        strict = run(ivs, {"unknown_as": "down"})["inputs"][0]
        self.assertAlmostEqual(strict["down_s"], 2000)
        self.assertAlmostEqual(strict["availability_pct"], 100 * (DAY - 2000) / DAY)
        win = [{"id": "w", "name": "x", "scope": {"all": True}, "recurrence": "none", "start": T + 900, "end": T + 2100}]
        planned = run(ivs, maintenance=win)
        a = planned["inputs"][0]
        self.assertEqual(a["outages"], 0)
        self.assertEqual(planned["outages"][0]["planned"], "yes")
        self.assertAlmostEqual(a["planned_s"], 1100)  # monitored seconds inside the window (unknown excluded)
        self.assertAlmostEqual(a["availability_pct"], 100.0)

    def test_weekly_maintenance_window(self):
        win = [{"id": "w", "name": "x", "scope": {"inputs": ["a"]}, "recurrence": "weekly", "zone": "UTC",
                "weekday": __import__("datetime").datetime.utcfromtimestamp(T).isoweekday(), "at": "01:00",
                "duration_s": 3600}]
        rep = run({"a": [[T, T + 3700, "up", ""], [T + 3700, T + 4000, "no_signal", ""], [T + 4000, T + DAY, "up", ""]]},
                  maintenance=win)
        self.assertEqual(rep["inputs"][0]["outages"], 0)
        self.assertAlmostEqual(rep["inputs"][0]["planned_s"], 3600)

    def test_disabled_history_turns_unknown_into_not_monitored(self):
        hist = {"a": [{"ts": T + 1000, "enabled": 0, "removed": 0, "name": "A"}, {"ts": T + 5000, "enabled": 1, "removed": 0}]}
        rep = run({"a": [[T, T + 1000, "up", ""], [T + 1000, T + 5000, "unknown", ""], [T + 5000, T + DAY, "up", ""]]},
                  history=hist)
        self.assertAlmostEqual(rep["inputs"][0]["unknown_raw_s"], 0)
        self.assertAlmostEqual(rep["inputs"][0]["coverage_pct"], 100)

    def test_incident_sets_and_aggregate(self):
        out = lambda s: [[T, T + s, "up", ""], [T + s, T + s + 600, "no_signal", ""], [T + s + 600, T + DAY, "up", ""]]  # noqa
        ivs = {"a": out(5000), "b": out(5030), "c": out(9000), "d": [[T, T + DAY, "up", ""]]}
        sets = [{"id": "s1", "name": "Sports", "inputs": ["a", "b", "d"]}]
        rep = run(ivs, scope={"all": False, "inputs": [], "sets": ["s1"]}, sets=sets)
        self.assertEqual([i["id"] for i in rep["inputs"]], ["a", "b", "d"])
        self.assertEqual(len(rep["incidents"]), 1)
        self.assertEqual(rep["incidents"][0]["inputs"], ["A", "B"])
        s = rep["summary"]
        self.assertAlmostEqual(s["availability_pct"], 100 * (3 * DAY - 1200) / (3 * DAY))
        self.assertEqual(s["inputs_meeting_sla"], 1)
        self.assertEqual(rep["sets"][0]["inputs"], 3)

    def test_counters_alarms_tr101290_bitrate(self):
        b = {"stream_id": "a", "bucket": T, "errored_s": 30.0, "br_n": 900, "br_sum": 900 * 5e6, "br_min": 4e6,
             "br_max": 6e6, "cc": 4, "loss_ts": 10, "srt_n": 0}
        codes = [("a", T, "alarm", "CC_ERROR", 1, 5), ("a", T + 900, "tr101290", "CC_ERROR", 1, 40),
                 ("a", T - 900 * 3, "alarm", "PTS_ERROR", 2, 9)]
        rep = cp.compute({"name": "x", "scope": {"all": True}},
                         {"from": T - 3600, "to": T + DAY, "label": "x"}, "UTC",
                         data({"a": [[T - 3600, T + DAY, "up", ""]]}, buckets=[b], codes=codes))
        self.assertAlmostEqual(rep["inputs"][0]["errored_s"], 30)
        self.assertAlmostEqual(rep["bitrate"][0]["mean_mbps"], 5.0)
        self.assertEqual(rep["alarms"]["by_severity"], {"p1": 5, "p2": 9, "p3": 0, "other": 0})
        tr = {row["code"]: row for row in rep["tr101290"]["rows"]}
        self.assertEqual(tr["CC_ERROR"]["exact"], 40)
        self.assertEqual(tr["CC_ERROR"]["approx_events"], 0)  # alarm rows after exact_from are not double counted
        self.assertEqual(tr["PTS_ERROR"]["approx_events"], 9)
        self.assertTrue(rep["tr101290"]["approximate"])


class Rendering(unittest.TestCase):
    def setUp(self):
        self.rep = run({"a": [[T, T + 1000, "up", ""], [T + 1000, T + 1100, "no_signal", ""], [T + 1100, T + DAY, "up", ""]],
                        "=HYPERLINK(\"x\")": [[T, T + DAY, "up", ""]]})

    def test_formats_agree(self):
        tables = [t for _, t in output.tables(self.rep)]
        res = r.build_outputs(["xlsx", "csv", "html"], html=output.document(self.rep), tables=tables, kind="report",
                              name="Test", period="x", tz="UTC")
        html = res.get("html").data.decode()
        self.assertIn("99.884 %", html)
        self.assertIn("&lt;" if "<" in "=HYPERLINK" else "HYPERLINK", html)
        with zipfile.ZipFile(io.BytesIO(res.get("csv").data)) as z:
            inputs = z.read(next(n for n in z.namelist() if n.lower().startswith("inputs"))).decode("utf-8-sig")
        self.assertIn("99.884", inputs)
        self.assertIn("'=HYPERLINK", inputs)  # formula injection neutralised
        import openpyxl
        wb = openpyxl.load_workbook(io.BytesIO(res.get("xlsx").data))
        self.assertIn("Inputs", wb.sheetnames)
        self.assertIn("Definitions", wb.sheetnames)
        view = output.view(self.rep)
        self.assertEqual(view["tiles"][0]["label"], "Availability")
        inputs_view = next(s for s in view["sections"] if s["id"] == "availability")["tables"][0]
        self.assertEqual(len(inputs_view["rows"]), 2)

    def test_email_summary(self):
        text, html = output.email(self.rep, "https://si.example/#reports/abc", ["a.xlsx"], ["a.pdf"])
        self.assertIn("Not attached", text)
        self.assertIn("https://si.example/#reports/abc", html)
        self.assertLess(len(html), 90_000)


if __name__ == "__main__":
    unittest.main()
