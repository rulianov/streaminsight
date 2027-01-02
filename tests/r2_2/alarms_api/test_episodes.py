"""GET /api/alarms/episodes (2.2.0, docs/design/product-implementation-plan.md 3.4): the report over the SQLite store,
the Docker handler, and the Kubernetes route that must reach alarm-service."""
from __future__ import annotations

import json
import random
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import alarm_catalog, api_ext, app, history
from streamscope.store import Store

ROOT = Path(__file__).resolve().parents[3]
DAY = 86400.0
T = 1_798_000_000.0
FIXTURE = json.loads((ROOT / "tests/r2_2/fixtures/episodes.json").read_text())


def add(store: Store, events: list[tuple]) -> None:
    """events: (ts, stream_id, code, pid[, priority[, message]])"""
    rows = [(e[0], e[1], e[4] if len(e) > 4 else 2, e[2], e[5] if len(e) > 5 else f"{e[2]} at {e[0]:.1f}", e[3], None)
            for e in events]
    with store.lock:
        store.db.executemany("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)", rows)
        store.db.commit()


def every(first: float, last: float, stream: str, code: str, pid, step: float = 10.0, priority: int = 2) -> list[tuple]:
    return [(first + i * step, stream, code, pid, priority) for i in range(int((last - first) / step) + 1)]


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "a.db")

    def tearDown(self) -> None:
        self.store.db.close()
        self.tmp.cleanup()

    def report(self, since: float, until: float, now: float | None = None, limit: int = 500, **filters):
        return history.episodes_report(self.store, {"since": since, "until": until, **filters}, until if now is None else now,
                                       limit)


class EpisodeTest(StoreCase):
    def test_exact_gap_of_25_seconds_and_no_joining(self) -> None:
        add(self.store, [(T + t, "a", "CC_ERROR", 256) for t in (0, 25, 50, 75.5, 85)])
        rows = self.report(T - 100, T + 1000)["rows"]
        self.assertEqual([(r["start"], r["end"], r["records"]) for r in rows],
                         [(T + 75.5, T + 95, 2), (T, T + 60, 3)])

    def test_shape_classes_totals_and_message(self) -> None:
        add(self.store, every(T - 600, T, "a", "PTS_ERROR", 257) + every(T - 900, T - 300, "a", "PID_ERROR", 258, priority=1)
            + [(T - 200, "b", "RECEIVER_DROPS", None, 1, "first"), (T - 190, "b", "RECEIVER_DROPS", None, 1, "last")])
        report = self.report(T - 3600, T)
        self.assertEqual(set(report), set(FIXTURE))
        self.assertEqual(set(report["totals"]), set(FIXTURE["totals"]))
        for row in report["rows"]:
            self.assertEqual(set(row), set(FIXTURE["rows"][0]) | {"group", "tr"})   # 2.10.0
        self.assertEqual(report["totals"], {"viewer": 1, "technical": 1, "monitor": 1, "records": 61 + 61 + 2})
        self.assertEqual([r["class"] for r in report["rows"]], ["viewer", "monitor", "technical"])
        viewer, monitor, technical = report["rows"]
        self.assertEqual((viewer["end"], viewer["active"], viewer["duration_s"], viewer["priority"]), (T - 290, False, 610, 1))
        self.assertEqual((monitor["pid"], monitor["last_message"]), (None, "last"))
        self.assertEqual((technical["end"], technical["active"], technical["duration_s"]), (None, True, 600))
        self.assertEqual(technical["last_message"], f"PTS_ERROR at {T:.1f}")

    def test_same_time_and_code_on_two_pids_keeps_each_message(self) -> None:
        add(self.store, [(T, "a", "CC_ERROR", 1, 2, "one"), (T, "a", "CC_ERROR", None, 2, "none"), (T, "a", "CC_ERROR", 2, 2, "two")])
        self.assertEqual({r["pid"]: r["last_message"] for r in self.report(T - 60, T + 60)["rows"]},
                         {1: "one", 2: "two", None: "none"})

    def test_active_follows_now_and_the_end_of_the_window(self) -> None:
        add(self.store, [(T, "a", "CC_ERROR", 1)])
        for until, now, active in ((T + 25, T + 25, True), (T + 26, T + 26, False), (T + 900, T + 5, True), (T + 5, T + 900, True)):
            self.assertIs(self.report(T - 60, until, now)["rows"][0]["active"], active, (until, now))

    def test_window_edges(self) -> None:
        add(self.store, [(T - 10, "a", "CC_ERROR", 1), (T - 10.5, "a", "CC_ERROR", 2), (T + 100.5, "a", "CC_ERROR", 3)])
        self.assertEqual([r["pid"] for r in self.report(T, T + 100)["rows"]], [1])

    def test_followed_back_to_the_real_start(self) -> None:
        for days in (0.01, 0.5, 6):
            with self.subTest(days=days):
                self.store.db.execute("DELETE FROM alarms")
                add(self.store, every(T - days * DAY, T, "a", "PTS_ERROR", 257, 20))
                add(self.store, every(T - days * DAY - 500, T - days * DAY - 100, "a", "PTS_ERROR", 257, 20))  # an earlier one
                (row,) = self.report(T - 900, T)["rows"]
                self.assertEqual((row["start"], row["duration_s"]), (round(T - days * DAY, 1), round(days * DAY, 1)))
                self.assertEqual(row["records"], int(days * DAY / 20) + 1)

    def test_followed_back_at_most_7_days(self) -> None:
        add(self.store, every(T - 9 * DAY, T, "a", "PTS_ERROR", 257, 25))
        since = T - 900
        (row,) = self.report(since, T)["rows"]
        self.assertEqual(row["start"], since - 7 * DAY)
        self.assertGreaterEqual(row["duration_s"], 7 * DAY)

    def test_follow_back_keeps_the_filters(self) -> None:
        add(self.store, every(T - 7200, T, "a", "PTS_ERROR", 257, 20, 2) + every(T - 7200, T, "a", "CC_ERROR", 256, 20, 1)
            + every(T - 7200, T, "b", "CC_ERROR", 256, 20, 1))
        rows = self.report(T - 60, T, priorities=[1], codes=["PTS_ERROR"], stream_ids=["a"])["rows"]
        self.assertEqual({(r["stream_id"], r["code"], r["duration_s"]) for r in rows},
                         {("a", "PTS_ERROR", 7200), ("a", "CC_ERROR", 7200)})
        self.assertEqual([r["code"] for r in self.report(T - 60, T, code="CC_ERROR", stream_id="b")["rows"]], ["CC_ERROR"])

    def test_limit_keeps_totals_and_viewer_alarms(self) -> None:
        add(self.store, [(T - 100 * i, "a", "PTS_ERROR", 1) for i in range(1, 8)] + [(T - 5000, "a", "CC_ERROR", 1)])
        report = self.report(T - 6000, T, limit=3)
        self.assertTrue(report["truncated"])
        self.assertEqual(report["totals"], {"viewer": 1, "technical": 7, "monitor": 0, "records": 8})
        self.assertEqual([r["code"] for r in report["rows"]], ["CC_ERROR", "PTS_ERROR", "PTS_ERROR"])
        self.assertEqual(self.report(T - 6000, T, limit=0)["rows"], [])
        self.assertFalse(self.report(T - 6000, T, limit=8)["truncated"])

    def test_random_events_against_a_plain_reference(self) -> None:
        rng = random.Random(22)
        for _ in range(20):
            self.store.db.execute("DELETE FROM alarms")
            events = []
            for key in (("a", "CC_ERROR", 1), ("a", "PTS_ERROR", None), ("b", "CC_ERROR", 1)):
                t = T - 5000
                while t < T:
                    t += rng.choice((1, 10, 10, 10, 24, 25, 26, 300))
                    events.append((t, *key))
            add(self.store, events)
            since = T - rng.uniform(0, 3000)
            until = since + rng.uniform(1, 2000)
            runs: list[list] = []
            last: dict[tuple, list] = {}
            for ts, *key in sorted(events, key=lambda e: e[0]):
                if ts > until:
                    continue
                run = last.get(tuple(key))
                if run and ts - run[2] <= 25:
                    run[2], run[3] = ts, run[3] + 1
                else:
                    last[tuple(key)] = run = [tuple(key), ts, ts, 1]
                    runs.append(run)
            expected = sorted((k, round(a, 1), n) for k, a, b, n in runs if b + 10 >= since)
            got = sorted(((r["stream_id"], r["code"], r["pid"]), r["start"], r["records"])
                         for r in self.report(since, until, limit=5000)["rows"])
            self.assertEqual(got, expected)

    def test_unknown_code_is_viewer(self) -> None:
        add(self.store, [(T, "a", "NEW_CODE", None)])
        self.assertEqual(self.report(T - 60, T)["rows"][0]["class"], alarm_catalog.alarm_class("NEW_CODE"))


class HandlerTest(StoreCase):
    def setUp(self) -> None:
        super().setUp()
        manager = SimpleNamespace(store=self.store, settings={})
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        super().tearDown()

    def get(self, path: str, method: str = "GET"):
        request = urllib.request.Request(f"http://127.0.0.1:{self.server.server_address[1]}{path}", method=method)
        try:
            with urllib.request.urlopen(request) as reply:
                return reply.status, reply.read()
        except urllib.error.HTTPError as error:
            return error.code, error.read()

    def test_both_paths_and_head(self) -> None:
        add(self.store, [(T, "a", "CC_ERROR", 1)])
        for path in ("/api/alarms/episodes", "/v1/alarms/episodes"):
            status, body = self.get(f"{path}?since={T - 60}&until={T + 60}")
            self.assertEqual((status, json.loads(body)["totals"]["viewer"]), (200, 1))
            self.assertEqual(self.get(path, "HEAD"), (200, b""))

    def test_defaults_to_the_last_15_minutes(self) -> None:
        report = json.loads(self.get("/api/alarms/episodes")[1])
        self.assertEqual(round(report["until"] - report["since"]), 900)

    def test_errors(self) -> None:
        for query, text in (("since=5&until=5", "time range is empty"), ("limit=-1", "limit must not be negative"),
                            ("limit=x", "invalid literal"), ("pid=x", "invalid literal"), ("until=nan", "not a number")):
            status, body = self.get(f"/api/alarms/episodes?{query}")
            self.assertEqual(status, 400, query)
            self.assertIn(text, json.loads(body)["error"])

    def test_other_routes_reach_the_old_handler(self) -> None:
        self.assertEqual(self.get("/api/alarms/spans")[0], 200)
        self.assertEqual(self.get("/api/alarms/list")[0], 200)

    def test_the_server_runs_this_handler(self) -> None:
        self.assertEqual(app.ExtApiHandler.__mro__[1:3], (api_ext.ExtRoutes, app.GroupApiHandler))
        self.assertIn("        ExtApiHandler,\n", Path(app.__file__).read_text())


class RoutingTest(unittest.TestCase):
    """On Kubernetes the Gateway sends both paths to alarm-service: its prefix rules cover them and no other chart does."""

    def test_alarm_service_owns_the_paths(self) -> None:
        template = (ROOT / "deploy/alarm-service/templates/httproute.yaml").read_text()
        for prefix in ("/api/alarms", "/v1/alarms"):
            self.assertIn(f"type: PathPrefix, value: {prefix} }}", template)
        for path in api_ext.EPISODE_PATHS:
            self.assertTrue(path.startswith(("/api/alarms/", "/v1/alarms/")))
        installer = (ROOT / "deploy/si-release.sh").read_text()
        self.assertIn('"alarm-service|alarm-service|$STG|alarm-service|y|--set route.enabled=true', installer)
        for other in (ROOT / "deploy").glob("*/templates/httproute.yaml"):
            if other.parent.parent.name != "alarm-service":
                self.assertNotIn("/api/alarms/episodes", other.read_text())


if __name__ == "__main__":
    unittest.main()
