"""nats-py wiring against the in-process fake (publish + Nats-Msg-Id + duplicate handling) and the status HTTP server."""
from __future__ import annotations

import http.client
import json
import threading
import unittest
from http.server import ThreadingHTTPServer

from legacy_bridge.envelopes import Message
from legacy_bridge.http import make_handler
from legacy_bridge.nats_io import NatsIO

from .fake_nats import FakeNats
from .helpers import Clock, LegacyDb, make_bridge


class PublishWiring(unittest.TestCase):
    def setUp(self):
        self.nats = FakeNats()
        self.io = NatsIO(self.nats.url, publish_timeout=2.0)

    def tearDown(self):
        self.io.close()
        self.nats.stop()

    def test_batch_is_published_with_msg_id_and_deduplicated(self):
        msgs = [Message("si.v1.alarm.raised", f"legacy-core/alarms/{i}/1.0", b'{"a":%d}' % i) for i in range(5)]
        self.io.publish(msgs)
        self.io.publish(msgs[:2] + [Message("si.v1.alarm.sync", "legacy-core/alarms/sync/r/0", b"{}")])      # 2 duplicates + 1 new
        self.assertEqual(len(self.nats.messages), 6)
        self.assertEqual(self.nats.messages[0]["msg_id"], "legacy-core/alarms/0/1.0")

    def test_missing_stream_raises_so_the_pass_is_dropped(self):
        self.nats.no_stream = True
        with self.assertRaises(Exception):
            self.io.publish([Message("si.v1.alarm.raised", "x/1", b"{}")])

    def test_a_subject_outside_the_stream_raises(self):
        with self.assertRaises(Exception):
            self.io.publish([Message("si.v1.legacy.bridge.resync.alarms", "x/2", b"{}")])


class StatusServer(unittest.TestCase):
    def test_endpoints(self):
        legacy = LegacyDb()
        bridge, *_ = make_bridge(legacy, Clock(1000.0))
        clock = Clock(1000.0)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(bridge, bridge.metrics, clock))
        threading.Thread(target=httpd.serve_forever, args=(0.02,), daemon=True).start()
        port = httpd.server_address[1]

        def get(path):
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=5)
            conn.request("GET", path)
            r = conn.getresponse()
            body = r.read()
            conn.close()
            return r.status, body

        try:
            self.assertEqual(get("/healthz")[0], 200)           # young process: grace window
            self.assertEqual(get("/readyz")[0], 503)            # no successful pass yet
            bridge.run_pass()
            self.assertEqual(get("/readyz")[0], 200)
            status, body = get("/status")
            self.assertEqual(status, 200)
            self.assertEqual(set(json.loads(body)), {"window_start_ts", "cursor_id", "cursor_ts", "legacy_max_id", "lag_s", "last_pass_at",
                                                     "published_total", "sync_published_total", "tail_resets_total", "last_error", "version"})
            self.assertIn(b"bridge_read_txn_seconds_count", get("/metrics")[1])
            clock.t = 2000.0                                    # the loop stalled
            self.assertEqual(get("/healthz")[0], 503)
            self.assertEqual(get("/nope")[0], 404)
        finally:
            httpd.shutdown()
            httpd.server_close()


if __name__ == "__main__":
    unittest.main()
