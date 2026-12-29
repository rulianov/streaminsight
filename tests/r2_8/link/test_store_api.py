"""2.8.0 link counters in the SQLite store, `GET /api/link-loss` of the single application, and the RTP reconnect."""
from __future__ import annotations

import json
import sqlite3
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import app, link_loss as ll, service_state as ss
from streamscope.analyzer import TsAnalyzer
from streamscope.store import Store

SAMPLE = {"bitrate_bps": 1e6, "packets": 100, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
          "pcr_interval_max_ms": 10.0, "loss_ts_packets": 0, "socket_drops": 0, "ses_flags": 0}
# `metrics` as 2.7.1 left it, and its insert
OLD_COLUMNS = ("ts,stream_id,bitrate_bps,packets,cc_errors,tei_errors,sync_errors,rtp_loss,pcr_interval_max_ms,ses_flags,"
               + ",".join(Store.NETWORK_COLUMNS))
OLD_INSERT = f"INSERT INTO metrics({OLD_COLUMNS}) VALUES({','.join('?' * len(OLD_COLUMNS.split(',')))})"


def point(t, dropped=0, lost=0, rtt=20.0, **over):
    return {"t": t, "connected": True, "stale": False, "rtt_ms": rtt, "buffer_ms": 100, "latency_ms": 120, "rate_mbps": 5,
            "packetsUnique": 100, "packetsLost": lost, "packetsDropped": dropped, "packetsRetransmitted": 0,
            "packetsBelated": 0, **over}


def fill(store, channel, base, seconds, errors=(), dropped=(), stats=True):
    cc = 0
    for i in range(seconds):
        cc += i in errors
        sample = {**SAMPLE, "sampled_at": base + i, "cc_errors": cc, "loss_ts_packets": 14 if i in errors else 0,
                  "ses_flags": ss.ERRORED if i in errors else 0}
        if stats:
            sample["srt"] = point(base + i, dropped=2 if i in dropped else 0, lost=3 if i in dropped else 0)
        store.metric(channel, sample)


class Temp(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.path = Path(self.tmp.name) / "a.db"

    def open(self) -> Store:
        store = Store(self.path)
        self.addCleanup(store.db.close)
        return store


class Sqlite(Temp):
    def columns(self, db):
        return [row[1] for row in db.execute("PRAGMA table_info(metrics)")]

    def test_new_database(self) -> None:
        store = self.open()
        self.assertEqual(self.columns(store.db)[-3:], list(ll.COLUMNS))
        store.metric("ch-a", {**SAMPLE, "sampled_at": 1000.0, "srt": point(1000.0, dropped=2, lost=3)})
        store.metric("ch-a", {**SAMPLE, "sampled_at": 1001.0, "srt": point(1001.0, stale=True)})
        store.metric("ch-a", {**SAMPLE, "sampled_at": 1002.0, "srt": None})
        self.assertEqual([tuple(r) for r in store.db.execute("SELECT link_lost,link_dropped,link_rtt_ms FROM metrics ORDER BY ts")],
                         [(3, 2, 20.0), (None, None, None), (None, None, None)])
        self.assertFalse(set(store.rows("metrics")[0]) & {"ses_flags", *ll.COLUMNS})

    def test_a_2_7_1_database_and_back(self) -> None:
        old = sqlite3.connect(self.path)
        old.execute("CREATE TABLE metrics (ts REAL NOT NULL, stream_id TEXT NOT NULL, bitrate_bps REAL NOT NULL, "
                    "packets INTEGER NOT NULL, cc_errors INTEGER NOT NULL, tei_errors INTEGER NOT NULL, "
                    "sync_errors INTEGER NOT NULL, rtp_loss INTEGER NOT NULL, pcr_interval_max_ms REAL NOT NULL, "
                    + ",".join(f"{c} REAL" for c in Store.NETWORK_COLUMNS) + ", ses_flags INTEGER)")
        values = lambda ts: (ts, "ch-a", 1.0, 1, 0, 0, 0, 0, 1.0, 0, *[None] * len(Store.NETWORK_COLUMNS))
        old.execute(OLD_INSERT, values(1000.0))
        old.commit()
        old.close()
        store = self.open()
        store.metric("ch-a", {**SAMPLE, "sampled_at": 1001.0, "srt": point(1001.0)})
        with store.db:
            store.db.execute(OLD_INSERT, values(1002.0))            # rolled back to 2.7.1: its statement still works
        self.assertEqual([tuple(r) for r in store.db.execute("SELECT ts,link_dropped FROM metrics ORDER BY ts")],
                         [(1000.0, None), (1001.0, 0), (1002.0, None)])
        self.assertEqual(len(self.open().rows("metrics")), 3)       # opening it again changes nothing


class Api(Temp):
    def setUp(self) -> None:
        super().setUp()
        self.store = self.open()
        streams = [{"id": "ch-a", "url": "srt://192.0.2.1:9000"}, {"id": "ch-u", "url": "udp://239.0.0.1:1234"},
                   {"id": "ch-f", "url": "srt://192.0.2.2:9000"}]
        manager = SimpleNamespace(store=self.store, settings={"streams": streams})
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        self.url = f"http://127.0.0.1:{server.server_port}"
        self.base = float(int(time.time()) - 900)

    def get(self, query):
        try:
            with urllib.request.urlopen(f"{self.url}{ll.PATH}?{query}", timeout=30) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as err:
            with err:
                return err.code, json.loads(err.read())

    def window(self, channel="ch-a", seconds=600, **over):
        query = {"channel": channel, "since": self.base, "until": self.base + seconds, "step": 1, **over}
        return self.get("&".join(f"{k}={v}" for k, v in query.items()))

    def test_errors_and_causes_by_second(self) -> None:
        fill(self.store, "ch-a", self.base, 600, errors=(100, 300, 301), dropped=(100,))
        status, doc = self.window()
        self.assertEqual(status, 200)
        self.assertEqual(set(doc), {"v", "channel", "protocol", "since", "until", "t0", "step", "resolution", "columns", "causes"})
        self.assertEqual((doc["protocol"], doc["resolution"], doc["step"], doc["t0"]), ("srt", "second", 1, int(self.base)))
        self.assertEqual(set(doc["columns"]), {"lost", "dropped", "rtt_ms", "buffer_ms", "latency_ms"})
        self.assertIsNone(doc["columns"]["buffer_ms"])
        self.assertEqual((doc["columns"]["lost"][100], doc["columns"]["dropped"][100], sum(filter(None, doc["columns"]["dropped"]))),
                         (3, 2, 2))
        causes = doc["causes"]
        self.assertEqual((causes["available"], causes["truncated"]), (True, False))
        self.assertEqual(causes["totals"], {**dict.fromkeys(ll.CAUSES, 0), "link": 1, "source": 2})
        self.assertEqual([(e["cause"], e["seconds"], e["start"] - self.base, e["end"] - self.base) for e in causes["events"]],
                         [("link", 1, 99, 100), ("source", 2, 299, 301)])

    def test_minute_steps_and_long_windows(self) -> None:
        fill(self.store, "ch-a", self.base, 600, errors=(100,), dropped=(100,))
        status, doc = self.window(step=60)
        self.assertEqual((status, doc["resolution"], doc["step"], doc["t0"]), (200, "minute", 60, int(self.base // 60) * 60))
        self.assertEqual(sum(filter(None, doc["columns"]["dropped"])), 2)
        self.assertIn(120.0, doc["columns"]["latency_ms"])
        for days, available in ((7, True), (30, False)):
            status, doc = self.get(f"channel=ch-a&since={self.base + 600 - days * 86400}&until={self.base + 600}")
            self.assertEqual((status, doc["causes"]["available"], doc["causes"]["reason"]),
                             (200, available, "" if available else "range"))
            self.assertEqual(doc["causes"]["totals"]["link"], int(available))
            self.assertEqual(sum(filter(None, doc["columns"]["dropped"])), 2)

    def test_data_without_link_seconds(self) -> None:
        """As after an upgrade: no 1 s values, only the minute rows."""
        fill(self.store, "ch-a", self.base, 600, errors=(100,), stats=False)
        for i in range(600):
            self.store.srt_metric("ch-a", point(self.base + i))
        status, doc = self.window()
        self.assertEqual((status, doc["resolution"], doc["step"], doc["causes"]["totals"]["source"]), (200, "minute", 60, 1))

    def test_udp_and_no_statistics(self) -> None:
        fill(self.store, "ch-u", self.base, 60, errors=(30,), stats=False)
        fill(self.store, "ch-f", self.base, 60, errors=(30,), stats=False)        # SRT received with FFmpeg
        for channel, reason in (("ch-u", "plain_udp"), ("ch-f", "no_statistics")):
            status, doc = self.window(channel, 60)
            self.assertEqual((status, doc["resolution"]), (200, "none"))
            self.assertEqual(set(doc["columns"].values()), {None})
            self.assertEqual([(e["cause"], e["reason"]) for e in doc["causes"]["events"]], [("unknown", reason)])

    def test_newest_events_only(self) -> None:
        errors = range(10, 10 + 20 * 600, 20)
        with self.store.db:
            for i in range(20 * 601):
                self.store.db.execute("INSERT INTO metrics(ts,stream_id,bitrate_bps,packets,cc_errors,tei_errors,sync_errors,"
                                      "rtp_loss,pcr_interval_max_ms,loss_ts_packets) VALUES(?,'ch-u',1,1,0,0,0,0,1,?)",
                                      (self.base - 20000 + i, 7 if i in errors else 0))
        status, doc = self.get(f"channel=ch-u&since={self.base - 20000}&until={self.base}")
        causes = doc["causes"]
        self.assertEqual((status, causes["truncated"], len(causes["events"]), causes["totals"]["unknown"]), (200, True, 500, 600))
        self.assertEqual(causes["events"][-1]["end"], self.base - 20000 + errors[-1])

    def test_bad_window_and_unknown_channel(self) -> None:
        for query in ("channel=ch-a&since=5&until=5", "channel=ch-a&since=x", "channel=ch-a&until=nan",
                      f"channel=ch-a&since=0&until={31 * 86400}", "channel=ch-a&step=0", "channel=ch-a&step=1.5", "since=1&until=2"):
            status, doc = self.get(query)
            self.assertEqual((status, list(doc)), (400, ["error"]), query)
        self.assertEqual(self.get("channel=ch-z"), (404, {"error": "unknown input"}))

    def test_many_points_are_bounded(self) -> None:
        status, doc = self.get(f"channel=ch-a&since={self.base - 7 * 86400}&until={self.base}&step=1")
        self.assertEqual((status, doc["step"]), (200, 61))


class RtpReconnect(unittest.TestCase):
    @staticmethod
    def datagram(seq):
        packet = bytes((0x47, 0x1F, 0xFF, 0x10)) + bytes(184)
        return bytes((0x80, 33)) + seq.to_bytes(2, "big") + bytes(4) + b"\x00\x00\x00\x01" + packet * 7

    def test_the_outage_is_not_rtp_loss(self) -> None:
        analyzer = TsAnalyzer()
        analyzer.feed_datagram(self.datagram(100))
        analyzer.reconnected()
        analyzer.feed_datagram(self.datagram(40_000))
        self.assertEqual(analyzer.snapshot()["rtp_loss"], 0)
        analyzer.feed_datagram(self.datagram(40_003))                              # a real gap still counts
        self.assertEqual(analyzer.snapshot()["rtp_loss"], 2)


if __name__ == "__main__":
    unittest.main()
