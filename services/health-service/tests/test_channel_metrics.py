"""2.6.0 `GET /metrics/channels` through the real handler. No PostgreSQL: it reads what /api/status reads."""
from __future__ import annotations

import contextlib
import threading
import time
import unittest
from http.client import HTTPConnection
from types import SimpleNamespace

from health_service.alarms import AlarmSource, RemovedSource
from health_service.api import Context, serve_http
from health_service.config import Config
from health_service.httpc import Unavailable
from health_service.kubecache import KubeCache
from health_service.metrics import Metrics
from health_service.nodes import NodeCache
from health_service.selection import SourceFeed
from health_service.tz import TimezoneProvider

from .fakes import cr

NOW = 1_700_000_000.0


class ChannelMetrics(unittest.TestCase):
    def start(self, answer, count=100, listed=True):
        clock = lambda: NOW                                                                     # noqa: E731
        feed, kcache = SourceFeed(clock=clock), KubeCache(clock=clock)
        feed.on_bridge({"ok": True, "polled_at": NOW})
        if listed:
            kcache.set_crs([cr(f"ls{n}", f"c{n}", position=n, record="probe", engine="probe") for n in range(count)])
        for n in range(count):
            feed.on_state(f"ls{n}", {"engine_hint": "probe", "active": True, "shadow": False, "published_at": NOW,
                                     "status": "running", "name": f"Ch {n}", "enabled": True, "last_packet_at": NOW,
                                     "url": "udp://192.0.2.9:5000", "active_alarms": [], "metrics": {"bitrate_bps": 4e6}})
        self.calls = []

        def fetch(base, path, timeout):
            self.calls.append(path)
            return answer()

        cfg = Config.from_env({"HS_DB_URL": "postgresql://127.0.0.1/unused", "POD_NAME": "p", "POD_NAMESPACE": "ns",
                               "HS_NATS_URL": "", "HS_DISKS": "[]"})
        ctx = Context(cfg, SimpleNamespace(api_scope=contextlib.nullcontext), None, Metrics(), NodeCache(clock=clock), feed,
                      kcache, AlarmSource("http://alarm", clock=clock, fetch=fetch), None,
                      TimezoneProvider("", "America/New_York", clock=clock), None, None, lambda: 0, clock, ready=lambda: [])
        self.httpd = serve_http(0, ctx)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def get(self):
        conn = HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=5)
        try:
            conn.request("GET", "/metrics/channels")
            response = conn.getresponse()
            return response.status, response.getheader("Content-Type"), response.read().decode()
        finally:
            conn.close()

    def test_100_channels_with_their_episodes(self):
        rows = [{"stream_id": "c1", "class": "viewer", "active": True}, {"stream_id": "c1", "class": "viewer", "active": False},
                {"stream_id": "c1", "class": "technical", "active": True}]
        self.start(lambda: {"v": 1, "rows": rows})
        started = time.monotonic()
        status, ctype, text = self.get()
        self.assertLess(time.monotonic() - started, 1.0)
        self.assertEqual(status, 200)
        self.assertTrue(ctype.startswith("text/plain; version=0.0.4"))
        self.assertIn('streaminsight_channel_state{channel="c1",name="Ch 1",state="ok"} 1', text)
        self.assertIn('streaminsight_channel_bitrate_bits_per_second{channel="c99",name="Ch 99"} 4000000', text)
        self.assertIn('streaminsight_channel_viewer_episodes_active{channel="c1",name="Ch 1"} 1', text)
        self.assertIn('streaminsight_channel_viewer_episodes_24h{channel="c1",name="Ch 1"} 2', text)
        self.assertNotIn("192.0.2", text)
        self.get()
        self.assertEqual(len(self.calls), 1)                                                    # kept for a while
        self.assertTrue(self.calls[0].startswith("/v1/alarms/episodes?since="))
        self.assertIn("NO_SIGNAL", self.calls[0])

    def test_without_alarm_service_the_states_are_served(self):
        def down():
            raise Unavailable("down")
        self.start(down, count=2)
        status, _, text = self.get()
        self.assertEqual(status, 200)
        self.assertIn('state="ok"} 1', text)
        self.assertIn("streaminsight_channel_alarm_data_up 0", text)
        self.assertNotIn("viewer_episodes", text)

    def test_no_source_list_is_not_an_empty_answer(self):
        self.start(lambda: {"rows": []}, count=0, listed=False)
        self.assertEqual(self.get()[0], 503)


class Removed(unittest.TestCase):
    def test_the_last_answer_is_kept_when_metrics_service_is_away(self):
        now = [100.0]
        answers = [{"removed": {"a": 5}}, Unavailable("down")]

        def fetch(*_):
            answer = answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer

        source = RemovedSource("http://metrics", clock=lambda: now[0], fetch=fetch)
        self.assertEqual(source.times(), {"a": 5.0})
        now[0] += 60
        self.assertEqual(source.times(), {"a": 5.0})
        self.assertEqual(RemovedSource("").times(), {})


if __name__ == "__main__":
    unittest.main()
