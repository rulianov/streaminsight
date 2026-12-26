"""2.6.0 `GET /metrics/channels`: the text, the single application, and the history of a deleted and re-created channel.
The Kubernetes form is tested in services/health-service/tests/test_channel_metrics.py."""
from __future__ import annotations

import json
import re
import shutil
import tempfile
import threading
import time
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import app, channel_metrics as cm
from streamscope.reporting import channel_history as ch
from streamscope.reporting.api import ReportService
from streamscope.store import Store

from tests.r2_2.reports.test_docker import Manager, samples

SAMPLE = re.compile(r'^streaminsight_channel_[a-z0-9_]+(\{([a-z]+="(\\["\\n]|[^"\\\n])*",?)+\})? -?[0-9.]+$')


def item(sid, state="ok", cause="", since=1_000.5, bitrate=5e6, status="running", **kw):
    return {"id": sid, "name": kw.get("name", sid), "status": status, "url": "udp://192.0.2.9:5000", "interface": "eth7",
            "metrics": {"bitrate_bps": bitrate}, "channel": {"state": state, "cause": cause, "since": since}}


def value(text, metric, channel, **labels):
    want = [f'channel="{channel}"', *(f'{k}="{v}"' for k, v in labels.items())]
    found = [line.rsplit(" ", 1)[1] for line in text.splitlines()
             if line.startswith(f"streaminsight_channel_{metric}{{") and all(w in line for w in want)]
    return found[0] if found else None


class Text(unittest.TestCase):
    def test_states_cause_bitrate_episodes_and_no_addresses(self):
        text = cm.render([item("a"), item("b", "down", "NO_SIGNAL", bitrate=0.0), item("c", "not_monitored", since=None),
                          item("d", name='x "y"\\\nz')], {"b": [1, 3]})
        self.assertEqual(value(text, "state", "a", state="ok"), "1")
        self.assertEqual(value(text, "state", "a", state="down"), "0")
        self.assertEqual(value(text, "state", "b", state="down"), "1")
        self.assertEqual(value(text, "cause_info", "b", cause="NO_SIGNAL"), "1")
        self.assertIsNone(value(text, "cause_info", "a"))
        self.assertEqual(value(text, "state_since_timestamp_seconds", "a"), "1000.500")
        self.assertIsNone(value(text, "state_since_timestamp_seconds", "c"))
        self.assertEqual(value(text, "bitrate_bits_per_second", "a"), "5000000")
        self.assertIsNone(value(text, "bitrate_bits_per_second", "c"))
        self.assertEqual(value(text, "viewer_episodes_active", "b"), "1")
        self.assertEqual(value(text, "viewer_episodes_24h", "b"), "3")
        self.assertEqual(value(text, "viewer_episodes_24h", "a"), "0")
        self.assertIn('name="x \\"y\\"\\\\\\nz"', text)
        self.assertNotIn("192.0.2", text)
        self.assertNotIn("eth7", text)
        self.assertIn("streaminsight_channel_alarm_data_up 1\n", text)
        for line in text.splitlines():
            if not line.startswith("#"):
                self.assertRegex(line, SAMPLE)
        names = [line.split()[2] for line in text.splitlines() if line.startswith("# TYPE")]
        self.assertEqual(len(names), len(set(names)))

    def test_unreadable_alarms_are_not_zero_episodes(self):
        text = cm.render([item("a")], None)
        self.assertNotIn("viewer_episodes", text)
        self.assertIn("streaminsight_channel_alarm_data_up 0\n", text)
        self.assertIn("alarm_data_up 1", cm.render([], {}))

    def test_count_runs(self):
        now = 200_000.0
        run = lambda sid, first, last: {"stream_id": sid, "first_ts": first, "last_ts": last}   # noqa: E731
        runs = [run("a", now - 50, now - 1), run("a", now - 9000, now - 8000), run("a", now - 100_000, now - 90_000)]
        self.assertEqual(cm.count_runs(runs, now), {"a": [1, 2]})
        self.assertEqual(cm.count_runs(runs, now, {"a": now - 100}), {"a": [1, 1]})

    def test_viewer_codes_leave_out_timing_noise(self):
        self.assertIn("NO_SIGNAL", cm.viewer_codes())
        self.assertNotIn("PTS_ERROR", cm.viewer_codes())


def serve(test, manager):
    handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
    server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
    threading.Thread(target=server.serve_forever, args=(0.02,), daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return f"http://127.0.0.1:{server.server_address[1]}"


class Docker(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="si-6b-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.store = Store(self.tmp / "a.db")
        self.addCleanup(self.store.db.close)
        self.ids = [f"ch{n}" for n in range(100)]
        items = [item(sid) for sid in self.ids]
        self.manager = type("M", (), {"store": self.store, "status": lambda self, lite=False: {"streams": items}})()

    def test_100_channels_with_a_day_of_alarms_answer_under_a_second(self):
        now = time.time()
        rows = [(now - 86_000 + k * 400 + n % 7, sid, 1, code, "m", None, None)
                for n, sid in enumerate(self.ids) for k in range(200) for code in ("NO_SIGNAL", "PTS_ERROR")]
        rows.append((now - 1, "ch0", 1, "NO_SIGNAL", "m", None, None))
        with self.store.lock, self.store.db:
            self.store.db.executemany("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) "
                                      "VALUES(?,?,?,?,?,?,?)", rows)
        url = serve(self, self.manager) + cm.PATH
        started = time.monotonic()
        with urllib.request.urlopen(url) as response:
            text = response.read().decode()
            self.assertEqual(response.headers["Content-Type"], cm.CONTENT_TYPE)
        took = time.monotonic() - started
        self.assertLess(took, 1.0)
        self.assertEqual(value(text, "viewer_episodes_active", "ch0"), "1")
        self.assertEqual(value(text, "viewer_episodes_24h", "ch1"), "200")
        self.assertIn("alarm_data_up 1", text)

    def test_states_are_served_when_the_alarms_cannot_be_read(self):
        self.manager.store = None
        with urllib.request.urlopen(serve(self, self.manager) + cm.PATH) as response:
            text = response.read().decode()
        self.assertEqual(value(text, "state", "ch0", state="ok"), "1")
        self.assertIn("alarm_data_up 0", text)


class Recreated(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="si-6b-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.manager = Manager(self.tmp)
        self.addCleanup(self.manager.store.db.close)
        self.manager.settings["streams"] = [{"id": "a", "name": "A"}]
        self.now = float(int(time.time()))
        samples(self.manager, self.now - 3000, 3000, silent=range(100, 160))
        self.manager.reports = ReportService(self.manager)

        def delete_stream(sid):
            before = len(self.manager.settings["streams"])
            self.manager.settings["streams"] = [s for s in self.manager.settings["streams"] if s["id"] != sid]
            return len(self.manager.settings["streams"]) != before

        self.manager.delete_stream = delete_stream
        self.url = serve(self, self.manager)

    def history(self):
        with urllib.request.urlopen(self.url + ch.PATH + "?hours=1") as response:
            return json.load(response)

    def test_a_new_channel_with_the_same_id_does_not_inherit_the_bar(self):
        self.assertTrue(any(p[2] == "down" for p in self.history()["channels"]["a"]))
        with urllib.request.urlopen(urllib.request.Request(self.url + "/api/streams/a", method="DELETE")):
            pass
        self.assertEqual(self.history()["channels"], {})
        self.manager.settings["streams"] = [{"id": "a", "name": "new A"}]
        self.assertEqual(self.history()["channels"], {})
        self.assertIn("a", ch.removed(self.manager))

    def test_forget_before_keeps_the_bar_covering_the_window(self):
        doc = {"since": 100.0, "until": 200.0, "coarsened": [],
               "channels": {"a": [[100.0, 130.0, "down", "NO_SIGNAL"], [130.0, 200.0, "ok", ""]], "b": [[100.0, 200.0, "ok", ""]]}}
        out = ch.forget_before(doc, {"a": 120.0})
        self.assertEqual(out["channels"]["a"], [[100.0, 120.0, "unknown", ""], [120.0, 130.0, "down", "NO_SIGNAL"],
                                               [130.0, 200.0, "ok", ""]])
        self.assertEqual(out["channels"]["b"], doc["channels"]["b"])
        self.assertEqual(ch.forget_before(doc, {"a": 50.0}), doc)
        self.assertNotIn("a", ch.forget_before(doc, {"a": 500.0})["channels"])


if __name__ == "__main__":
    unittest.main()
