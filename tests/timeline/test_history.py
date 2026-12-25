"""Timeline server side (docs/design/timeline-graphs.md): column builder, span merge, SQLite store and the HTTP API of the single-process app."""
from __future__ import annotations

import gzip
import json
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import history
from streamscope.app import ApiHandler
from streamscope.monitor import MonitorManager, condense_pids
from streamscope.store import Store

BASE = 1_800_000_000          # a whole number of hours


def add_metric(store: Store, t: float, rate: float, stream: str = "A", df: float | None = None) -> None:
    store.db.execute("INSERT INTO metrics(ts,stream_id,bitrate_bps,packets,cc_errors,tei_errors,sync_errors,rtp_loss,pcr_interval_max_ms,df_ms,"
                     "loss_ts_packets) VALUES(?,?,?,1,0,0,0,0,40,?,2)", (t, stream, rate, df))
    store.db.commit()


def add_alarm(store: Store, t: float, code: str = "CC", pid: int | None = 256, stream: str = "A", priority: int = 1) -> None:
    store.db.execute("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value,acknowledged) VALUES(?,?,?,?,?,?,NULL,0)",
                     (t, stream, priority, code, "synthetic", pid))
    store.db.commit()


class Steps(unittest.TestCase):
    def test_choose_step(self):
        self.assertEqual(history.choose_step(0, 900), 1)
        self.assertEqual(history.choose_step(0, 3600), 5)
        self.assertEqual(history.choose_step(0, 3600, 3), 5)
        self.assertEqual(history.choose_step(0, 30 * 86400), 3600)
        self.assertEqual(history.choose_step(0, 30 * 86400, 1), 1800)          # never more than 2000 buckets

    def test_grid_is_epoch_aligned(self):
        self.assertEqual(history.grid(BASE + 7, BASE + 61, 10), (BASE, 7))
        self.assertEqual(history.grid(BASE + 10, BASE + 60, 10), (BASE + 10, 5))

    def test_parameters(self):
        for bad in ({"step": "x"}, {"step": "-1"}, {"step": "nan"}):
            with self.assertRaises(ValueError):
                history.parse_step(bad)
        with self.assertRaises(ValueError):
            history.parse_fields({"fields": "df_ms,drop table"})
        self.assertEqual(history.parse_fields({"fields": "df_ms"}), ["df_ms"])


class Columns(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "t.db")

    def manager(self, workers=None):
        m = MonitorManager.__new__(MonitorManager)
        m.store, m.workers = self.store, workers or {}
        return m

    def test_gaps_zero_and_min_max_at_every_step(self):
        for i in range(600):
            if not 100 <= i < 190:                          # a gap
                add_metric(self.store, BASE + i + 0.5, 0.0 if i == 300 else 1000.0, df=float(i % 7))
        for step in (1, 10, 60):
            out = self.manager().bitrate_columns("A", BASE, BASE + 600, step)
            ts = out["ts"]
            self.assertEqual((ts["t0"], ts["step"], len(ts["avg"])), (BASE, step, 600 // step))
            self.assertIsNone(ts["avg"][120 // step], step)          # gap
            low = ts["min"] if ts["min"] is not None else ts["avg"]
            self.assertEqual(low[300 // step], 0, step)             # a one second dropout stays visible
        self.assertIsNone(self.manager().bitrate_columns("A", BASE, BASE + 600, 1)["ts"]["min"])

    def test_series_fields(self):
        for i in range(120):
            add_metric(self.store, BASE + i + 0.5, 100.0, df=float(i))
        rows = self.store.column_rows("A", BASE, BASE + 120, 60, ["df_ms", "loss_ts_packets", "bitrate_bps"])
        out = history.series_columns(rows, BASE, BASE + 120, 60, ["df_ms", "loss_ts_packets", "bitrate_bps"])
        self.assertEqual(out["fields"]["df_ms"], {"avg": None, "min": None, "max": [59.0, 119.0]})
        self.assertEqual(out["fields"]["loss_ts_packets"]["sum"], [120.0, 120.0])
        self.assertEqual(out["fields"]["bitrate_bps"]["avg"], [100, 100])

    def test_live_memory_pid_appears_midway_and_absent_counts_zero(self):
        now = int(time.time())
        samples = [{"t": now - 100 + i + 0.2, "ts": 1000, "pids": {256: 900, **({257: 50} if i >= 50 else {})}} for i in range(100)]
        worker = SimpleNamespace(bitrate_history=lambda seconds: condense_pids(samples, {256: "Video", 257: "Audio"}, 1),
                                 pid_names=lambda: {256: "Video", 257: "Audio"})
        out = self.manager({"A": worker}).bitrate_columns("A", now - 100, now, 1)
        pids = out["pids"]
        self.assertEqual(pids["source"], "live")
        video, audio = pids["series"]
        self.assertEqual((video["pid"], video["name"], audio["pid"]), (256, "Video", 257))
        self.assertEqual(video["avg"][:100], [900] * 100)
        self.assertEqual((audio["avg"][10], audio["avg"][60]), (0, 50))
        self.assertEqual(out["ts"]["avg"][10], 1000)                  # nothing stored yet: the live samples

    def test_partly_covered_window_uses_stored_minutes(self):
        now = int(time.time())
        for i in range(1800):
            add_metric(self.store, now - 1800 + i + 0.1, 500.0)
        for i in range(30):
            self.store.pid_metrics("A", now - 1800 + 60 * i + 59.5, {256: 450.0, 999: 1.0, 998: 2.0})
        worker = SimpleNamespace(bitrate_history=lambda seconds: {"resolution_s": 1, "names": {},
                                                                  "samples": [{"t": now - 20 + i, "ts": 500, "pids": {256: 450}} for i in range(20)]},
                                 pid_names=lambda: {256: "Video"})
        out = self.manager({"A": worker}).bitrate_columns("A", now - 1800, now, 2)
        self.assertEqual((out["pids"]["source"], out["pids"]["step"], out["ts"]["step"]), ("minute", 60, 2))
        names = [(s["pid"], s["name"]) for s in out["pids"]["series"]]
        self.assertEqual(names, [(256, "Video"), (-1, "Other PIDs")])
        self.assertEqual(max(v for v in out["pids"]["series"][1]["avg"] if v is not None), 3)

    def test_one_hour_preset_still_uses_the_live_memory(self):
        now = time.time()
        asked = []
        worker = SimpleNamespace(bitrate_history=lambda seconds: asked.append(seconds) or {
            "resolution_s": 1, "names": {}, "samples": [{"t": now - 3599 + i, "ts": 1, "pids": {256: 1}} for i in range(3599)]},
            pid_names=lambda: {256: "Video"})
        out = self.manager({"A": worker}).bitrate_columns("A", now - 3600.2, now, None)
        self.assertEqual((out["pids"]["source"], asked), ("live", [3600]))

    def test_condensed_probe_reply_gives_the_same_columns_and_fits_a_message(self):
        now = int(time.time())
        samples = [{"t": now - 3600 + i + 0.3, "ts": 20_000_000 + i, "pids": {p: 100_000 + i + p for p in range(60)}} for i in range(3600)]
        names = {p: f"stream {p}" for p in range(60)}
        live = condense_pids(samples, names, 1)
        condensed = history.condense_live(live, 2)
        self.assertLessEqual(len(json.dumps(condensed)), history.LIVE_REPLY_LIMIT)
        step = condensed["resolution_s"]

        def columns(reply):
            return history.bitrate_columns(self.store, "A", now - 3600, now, step, lambda s, st: reply, names, now)
        self.assertEqual(columns(condensed), columns(live))          # an older probe sends samples: same answer


class Spans(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.store = Store(Path(self.tmp.name) / "t.db")

    def spans(self, since, until, step=1, limit=history.MAX_SPANS, **filters):
        f = {"since": since, "until": until, **filters}
        return history.spans_report(self.store.alarm_spans(f), since, until, step, limit)

    def test_25_second_rule_pid_null_and_active_time(self):
        for t in (10, 20, 45, 71, 81):               # 25 s joins, 26 s splits
            add_alarm(self.store, BASE + t)
        add_alarm(self.store, BASE + 12, pid=None)
        add_alarm(self.store, BASE + 50, pid=257, priority=2)
        rows = self.spans(BASE, BASE + 100)["rows"]
        self.assertEqual([(r["pid"], r["start"] - BASE, r["end"] - BASE, r["count"], r["active_s"]) for r in rows],
                         [(None, 12, 22, 1, 10), (256, 10, 55, 3, 45), (256, 71, 91, 2, 20), (257, 50, 60, 1, 10)])

    def test_event_before_the_window_still_draws_into_it(self):
        add_alarm(self.store, BASE - 5)
        self.assertEqual(len(self.spans(BASE, BASE + 100)["rows"]), 1)
        self.assertEqual(len(self.spans(BASE + 20, BASE + 100)["rows"]), 0)

    def test_long_windows_merge_and_nothing_is_cut(self):
        for i in range(200):
            add_alarm(self.store, BASE + i * 100)
        out = self.spans(BASE, BASE + 20000, step=60)
        self.assertEqual(len(out["rows"]), 1)                        # 90 s apart, under 2 steps
        self.assertEqual((out["rows"][0]["count"], out["rows"][0]["active_s"]), (200, 2000))
        few = self.spans(BASE, BASE + 20000, step=1, limit=10)
        self.assertLessEqual(len(few["rows"]), 10)
        self.assertEqual(sum(r["count"] for r in few["rows"]), 200)


class Http(unittest.TestCase):
    """The single-process (Docker) app: new paths, and unchanged bytes without the new parameters."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Store(Path(cls.tmp.name) / "t.db")
        cls.now = int(time.time())
        for i in range(900):
            add_metric(cls.store, cls.now - 900 + i + 0.5, 1_000_000.0 + i, df=1.5)
        add_alarm(cls.store, cls.now - 100)
        manager = MonitorManager.__new__(MonitorManager)
        manager.store, manager.workers, manager.settings = cls.store, {}, {"access_log": False}
        handler = type("H", (ApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def get(self, path, gz=False):
        request = urllib.request.Request(f"http://127.0.0.1:{self.httpd.server_address[1]}{path}",
                                         headers={"Accept-Encoding": "gzip"} if gz else {})
        with urllib.request.urlopen(request, timeout=10) as r:
            body = r.read()
            return json.loads(gzip.decompress(body) if r.headers.get("Content-Encoding") == "gzip" else body)

    def test_columns_and_spans(self):
        window = f"since={self.now - 900}&until={self.now}"
        rates = self.get(f"/api/streams/A/bitrates?{window}&format=columns&step=5", gz=True)
        self.assertEqual((rates["v"], rates["ts"]["step"]), (2, 5))
        self.assertIn(len(rates["ts"]["avg"]), (180, 181))          # epoch aligned buckets
        series = self.get(f"/api/streams/A/series?{window}&format=columns&fields=df_ms&step=15")
        self.assertEqual(list(series["fields"]), ["df_ms"])
        self.assertEqual(max(v for v in series["fields"]["df_ms"]["max"] if v is not None), 1.5)
        spans = self.get(f"/api/alarms/spans?{window}&stream_ids=A")
        self.assertEqual((spans["v"], len(spans["rows"]), spans["rows"][0]["code"]), (1, 1, "CC"))

    def test_old_answers_are_unchanged(self):
        window = f"since={self.now - 900}&until={self.now}"
        old = self.get(f"/api/streams/A/series?{window}")
        self.assertEqual(sorted(old), ["bucket_s", "rows"])
        self.assertEqual(old, self.get(f"/api/streams/A/series?{window}&step=60&fields=df_ms"))
        rates = self.get(f"/api/streams/A/bitrates?{window}")
        self.assertNotIn("v", rates)
        self.assertIn("samples", rates)


if __name__ == "__main__":
    unittest.main()
