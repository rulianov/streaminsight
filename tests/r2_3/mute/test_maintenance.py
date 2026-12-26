"""One maintenance calendar for messages and status (2.3.0 package 3B)."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from zoneinfo import ZoneInfo

from streamscope import channel_status
from streamscope.reporting import maintenance
from streamscope.reporting.api import ReportService
from streamscope.store import Store

FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "mute_maintenance.json").read_text())
ZONE = ZoneInfo("Europe/Berlin")
ALL = {"inputs": [], "sets": [], "all": True}


def at(*parts: int) -> float:
    return datetime(*parts, tzinfo=ZONE).timestamp()


def once(name: str, start: float, end: float, **scope) -> dict:
    return {"name": name, "recurrence": "none", "start": start, "end": end, "scope": {**ALL, "all": not scope, **scope}}


class CalendarTest(unittest.TestCase):
    def test_scope_sets_and_touching_windows(self) -> None:
        start = at(2027, 1, 4, 1)
        calendar = maintenance.Calendar([once("first", start, start + 600, inputs=["a"]),
                                         once("second", start + 600, start + 900, sets=["s"])],
                                        [{"id": "s", "inputs": ["a", "b"]}])
        self.assertEqual(calendar.planned("a", start + 1), {"name": "first", "until": start + 900})
        self.assertIsNone(calendar.planned("b", start + 1))
        self.assertEqual(calendar.planned("b", start + 600), {"name": "second", "until": start + 900})
        self.assertIsNone(calendar.planned("a", start + 900))
        self.assertIsNone(calendar.planned("c", start + 700))

    def test_weekly_window_across_the_clock_changes(self) -> None:
        window = {"name": "Weekly", "recurrence": "weekly", "zone": "Europe/Berlin", "weekday": 7, "at": "01:30",
                  "duration_s": 3600, "scope": ALL}
        calendar = maintenance.Calendar([window], [])
        for day in ((2027, 3, 28), (2027, 4, 4), (2027, 10, 31), (2027, 11, 7)):     # the change is at 02:00 or 03:00
            start = at(*day, 1, 30)
            self.assertIsNone(calendar.planned("a", start - 1), day)
            self.assertEqual(calendar.planned("a", start + 1), {"name": "Weekly", "until": start + 3600}, day)
            self.assertIsNone(calendar.planned("a", start + 3600), day)

    def test_a_broken_window_does_not_break_the_others(self) -> None:
        calendar = maintenance.Calendar([{"recurrence": "weekly", "at": "xx", "scope": ALL}, once("ok", 100, 200)], [])
        with self.assertLogs("streamscope.maintenance", "WARNING"):
            self.assertEqual(calendar.planned("a", 150), {"name": "ok", "until": 200})

    def test_status_keeps_its_state_and_gets_the_label(self) -> None:
        item = {"status": "failed", "enabled": True, "active_alarms": [], "last_packet_at": 100.0}
        planned = FIXTURE["status_channel_planned"]["planned"]
        plain = channel_status.derive(item, 200.0)
        self.assertNotIn("planned", plain)
        self.assertEqual(channel_status.derive(item, 200.0, planned=planned), {**plain, "planned": planned})


class FeedTest(unittest.TestCase):
    def test_keeps_the_last_copy_and_plans_nothing_before_the_first(self) -> None:
        docs = {"maintenance": [once("w", 100, 200)], "sets": []}
        broken = []

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                kind = self.path.rsplit("/", 1)[1]
                body = json.dumps({kind: docs[kind]}).encode()
                self.send_response(503 if broken else 200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        feed = maintenance.Feed(f"http://127.0.0.1:{server.server_port}")
        self.assertIsNone(feed.planned("a", 150))
        broken.append(True)
        with self.assertLogs("streamscope.maintenance", "WARNING"):
            self.assertFalse(feed.refresh())
        self.assertIsNone(feed.planned("a", 150))
        broken.clear()
        self.assertTrue(feed.refresh())
        broken.append(True)
        with self.assertLogs("streamscope.maintenance", "WARNING"):
            self.assertFalse(feed.refresh())
        self.assertEqual(feed.planned("a", 150), {"name": "w", "until": 200})


class DockerTest(unittest.TestCase):
    def test_the_report_store_feeds_messages_at_once(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            store = Store(Path(directory) / "a.db")
            notifier = SimpleNamespace(planned=None)
            manager = SimpleNamespace(store=store, notifier=notifier, lock=threading.RLock(),
                                      settings={"database": str(Path(directory) / "a.db"), "streams": [{"id": "a"}]})
            service = ReportService(manager)
            self.assertIsNone(notifier.planned("a", at(2026, 12, 28, 2)))
            window = {**FIXTURE["maintenance_window_once"], "zone": "Europe/Berlin"}
            _, _, saved, _ = service.handle("POST", "/api/reports/maintenance", {}, {"window": window})
            self.assertEqual(notifier.planned("a", at(2026, 12, 28, 2)),
                             {"name": "Head-end work", "until": at(2026, 12, 28, 3)})
            service.handle("DELETE", f"/api/reports/maintenance/{saved['id']}", {}, None)
            self.assertIsNone(notifier.planned("a", at(2026, 12, 28, 2)))
            store.db.close()


if __name__ == "__main__":
    unittest.main()
