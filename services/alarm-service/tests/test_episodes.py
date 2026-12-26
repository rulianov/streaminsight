"""2.2.0: /api/alarms/episodes. PostgreSQL must give the same answer as the monolith's SQLite store."""
from __future__ import annotations

import json
import random
import tempfile
import unittest
from pathlib import Path

from streamscope import history
from streamscope.store import Store

from alarm_service.api import make_context, make_handler
from alarm_service.config import Config

from .helpers import http_call, make_store, needs_pg, serve
from .test_store import op

T = 1_798_000_000.0


@needs_pg
class EpisodesTest(unittest.TestCase):
    def setUp(self) -> None:
        self.pg = make_store()
        self.tmp = tempfile.TemporaryDirectory()
        self.lite = Store(Path(self.tmp.name) / "a.db")

    def tearDown(self) -> None:
        self.lite.db.close()
        self.tmp.cleanup()
        self.pg.drop()

    def load(self, events: list[tuple]) -> None:
        """events: (ts, stream_id, code, pid, message), loaded into both stores with the same ids."""
        self.pg.apply_batch([op(i + 1, i + 1, ts, stream_id=s, code=c, pid=p, message=m)
                             for i, (ts, s, c, p, m) in enumerate(events)], len(events))
        with self.lite.lock:
            self.lite.db.executemany("INSERT INTO alarms(id,ts,stream_id,priority,code,message,pid) VALUES(?,?,?,2,?,?,?)",
                                     [(i + 1, ts, s, c, m, p) for i, (ts, s, c, p, m) in enumerate(events)])
            self.lite.db.commit()

    def events(self) -> list[tuple]:
        rng = random.Random(5)
        out = []
        for n, (stream, code, pid) in enumerate((("a", "CC_ERROR", 1), ("a", "PTS_ERROR", None), ("B", "CC_ERROR", 1),
                                                 ("b", "RECEIVER_DROPS", None))):
            t = T - 3 * 86400 if n == 1 else T - 20000
            while t < T:
                t += 20 if n == 1 else rng.choice((10, 10, 24, 25, 26, 900))
                out.append((t, stream, code, pid, f"{code} {stream} {len(out)}"))
        out += [(T, "a", "CC_ERROR", 2, "twin 2"), (T, "a", "CC_ERROR", None, "twin none")]
        return out

    def test_same_answer_as_sqlite(self) -> None:
        self.load(self.events())
        for filters in ({}, {"stream_id": "a"}, {"codes": ["CC_ERROR"]}, {"priorities": [2], "codes": ["PTS_ERROR"]}):
            for since, until, limit in ((T - 900, T, 500), (T - 30000, T - 1000, 500), (T - 30000, T, 7)):
                window = {"since": since, "until": until, **filters}
                self.assertEqual(history.episodes_report(self.pg, window, T + 3, limit),
                                 history.episodes_report(self.lite, window, T + 3, limit), (window, limit))
        report = history.episodes_report(self.pg, {"since": T - 900, "until": T}, T)
        long = next(r for r in report["rows"] if r["code"] == "PTS_ERROR")
        self.assertGreater(long["duration_s"], 2.9 * 86400)
        self.assertTrue(all(r["last_message"] for r in report["rows"]))

    def test_messages_in_the_order_asked(self) -> None:
        self.load([(T, "a", "X", 1, "one"), (T, "a", "X", None, "none")])
        self.assertEqual(self.pg.alarm_messages([("a", "X", None, T), ("a", "X", 1, T), ("a", "X", 9, T)]), ["none", "one", ""])
        self.assertEqual(self.pg.alarm_messages([]), [])


@needs_pg
class EpisodesHttpTest(unittest.TestCase):
    def test_both_paths(self) -> None:
        store = make_store()
        cfg = Config.from_env({"AL_LEGACY_URL": "", "AL_NATS_URL": ""})
        httpd, port = serve(make_handler(make_context(cfg, store)))
        try:
            store.apply_batch([op(1, 1, T, code="NO_SIGNAL", message="gone")], 1)
            for path in ("/api/alarms/episodes", "/v1/alarms/episodes"):
                status, headers, body = http_call(port, "GET", f"{path}?since={T - 60}&until={T + 60}")
                report = json.loads(body)
                self.assertEqual((status, headers["x-served-by"]), (200, "alarm-service"))
                self.assertEqual((report["totals"]["viewer"], report["rows"][0]["last_message"]), (1, "gone"))
            status, _, body = http_call(port, "GET", "/api/alarms/episodes?since=5&until=5")
            self.assertEqual((status, json.loads(body)), (400, {"error": "time range is empty"}))
        finally:
            httpd.shutdown()
            httpd.server_close()
            store.drop()


if __name__ == "__main__":
    unittest.main()
