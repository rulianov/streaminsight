"""2.7.0 ad marker supervision over PostgreSQL: the round, the published alarm and GET /api/scte35/watch."""
from __future__ import annotations

import json
import unittest

from scte35_service.api import make_context, make_handler
from scte35_service.config import Config
from scte35_service.derive import derive
from scte35_service.watch import SUBJECT, PgWatch, look

from .helpers import check_schema, http_call, make_store, needs_pg, serve

T = 1_800_000_000.0
CFG = Config.from_env({"SC_DB_URL": "x", "SC_HEALTH_URL": "http://health.invalid", "SC_REGISTRY_URL": "http://registry.invalid/"})
MARKERS = {"v": 1, "no_marker_h": None, "no_return_s": 600, "overrun_s": None}


class Settings(unittest.TestCase):
    def test_off_without_urls(self):
        cfg = Config.from_env({"SC_DB_URL": "x"})
        self.assertEqual((cfg.health_url, cfg.registry_url), ("", ""))


@needs_pg
class Watch(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        self.sent: list = []
        self.watch = PgWatch(self.store, lambda *a: self.sent.append(a), "2.7.0")
        self.markers = {"ch-1": MARKERS}
        self.fail = False

    def get(self, url):
        if self.fail:
            raise OSError("unreachable")
        if url == "http://registry.invalid/api/channel-markers":
            return {"v": 1, "markers": self.markers}
        self.assertEqual(url, "http://health.invalid/api/status?lite=1")
        return {"streams": [{"id": "ch-1", "url": "udp://192.0.2.1:5000", "status": "running", "channel": {"state": "ok"}}]}

    def marker(self, ts, out=True):
        event = {"command": "splice_insert", "crc_ok": True, "detail": {"splice_event_id": 7, "out_of_network": out}, "summary": {}}
        row = {"ts": ts, "stream_id": "ch-1", "command": "splice_insert", "event_id": 7, "pts_time": None, "data": json.dumps(event),
               "origin": "probe", "kind": "live", "analysis_id": None, "path": None, "event_uuid": None}
        self.store.apply_batch([{"op": "native", "seq": self.store.last_seq() + 1, "row": row, "derived": derive(event)}],
                               self.store.last_seq() + 1)

    def test_one_alarm_published_once(self):
        self.assertTrue(look(self.watch, CFG, T, self.get))
        self.marker(T + 1)
        for now in (T + 5, T + 700, T + 705):
            look(PgWatch(self.store, lambda *a: self.sent.append(a), "2.7.0"), CFG, now, self.get)
        self.assertEqual(len(self.sent), 1)
        subject, data, msg_id = self.sent[0]
        env = json.loads(data)
        self.assertEqual((subject, env["source_id"], env["ts"], env["data"]["code"], env["data"]["priority"], env["data"]["origin"]),
                         (SUBJECT, "ch-1", T + 601, "SCTE35_NO_RETURN", 2, "probe"))
        self.assertEqual(msg_id, f"scte35-watch/ch-1/SCTE35_NO_RETURN/{T + 1!r}")
        schema = {"type": "object", "required": ["schema", "v", "id", "ts", "source_id", "producer", "data"]}
        self.assertEqual(check_schema(env, schema), [])

    def test_a_failed_publish_is_sent_again_with_the_same_id(self):
        look(self.watch, CFG, T, self.get)
        self.marker(T + 1)

        def lost(*a):
            self.sent.append(a)
            raise OSError("no ack")
        look(PgWatch(self.store, lost, "2.7.0"), CFG, T + 700, self.get)
        look(self.watch, CFG, T + 705, self.get)
        self.assertEqual([s[2] for s in self.sent], [self.sent[0][2]] * 2)
        self.assertEqual(self.sent[0][1], self.sent[1][1])

    def test_skipped_when_a_call_fails_or_the_ingest_is_behind(self):
        self.fail = True
        with self.assertRaises(OSError):
            look(self.watch, CFG, T, self.get)
        self.fail = False
        self.store.set_meta("ingest_status", json.dumps({"updated": T, "ingest_lag_s": 120}))
        self.assertFalse(look(self.watch, CFG, T, self.get))
        self.assertEqual(self.store.watch_states(), {})

    def test_route(self):
        look(self.watch, CFG, T, self.get)
        httpd, port = serve(make_handler(make_context(Config.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": ""}), self.store)))
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)
        status, _, body = http_call(port, "GET", "/api/scte35/watch")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["channels"][0], {"stream_id": "ch-1", "markers": MARKERS, "watched_since": T,
                                                           "last_marker_at": None, "break": None, "alarms": []})
        self.markers = {}
        look(self.watch, CFG, T + 5, self.get)
        self.assertEqual(json.loads(http_call(port, "GET", "/api/scte35/watch")[2]), {"v": 1, "channels": []})


if __name__ == "__main__":
    unittest.main()
