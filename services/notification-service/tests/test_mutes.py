"""2.3.0: /api/mutes on PostgreSQL, and what the dispatcher sends for a muted or planned input."""
from __future__ import annotations

import contextlib
import json
import threading
from http.client import HTTPConnection

from notification_service.api import Context, serve_http

from .helpers import SLACK, StackTest, needs_db


@needs_db
class Mutes(StackTest):
    def setUp(self) -> None:
        super().setUp()
        h = self.h
        h.notifier.save({"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
                         "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
                         "rules": [{"name": "Ops", "channels": ["aaaaaaaa"], "priorities": [1], "input_state": True,
                                    "health": False, "resolved": True, "repeat_window_s": 300}]})
        self.alive = True
        self.stream = {"id": "a", "name": "Example", "status": "running", "enabled": True}
        h.streams.append(self.stream)
        self.server = serve_http(0, Context(h.svc, h.store, h.metrics, lambda: [], lambda: h.now, known=lambda sid: sid == "a"))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.run_for(40)

    def run_for(self, seconds: int) -> None:
        for _ in range(seconds // 2):
            if self.alive:
                self.stream["last_packet_at"] = self.h.now + 2
            self.h.tick(2)

    def call(self, method: str, path: str, body=None):
        with contextlib.closing(HTTPConnection("127.0.0.1", self.server.server_port, timeout=10)) as c:
            c.request(method, path, None if body is None else json.dumps(body), {"Content-Type": "application/json"})
            r = c.getresponse()
            return r.status, json.loads(r.read())

    def test_routes(self) -> None:
        status, made = self.call("POST", "/api/mutes", {"stream_id": "a", "duration_s": 3600, "reason": "encoder restart"})
        self.assertEqual(status, 201)
        self.assertEqual(self.call("GET", "/api/mutes"), (200, {"v": 1, "mutes": [made]}))
        _, again = self.call("POST", "/api/mutes", {"stream_id": "a", "duration_s": 60})
        self.assertEqual(self.call("GET", "/api/mutes")[1]["mutes"], [again])
        self.assertEqual(self.call("DELETE", "/api/mutes/" + made["id"])[0], 404)
        self.assertEqual(self.call("DELETE", "/api/mutes/" + again["id"]), (200, {"deleted": True}))
        self.assertEqual(self.call("POST", "/api/mutes", {"stream_id": "zz", "duration_s": 60})[0], 404)
        self.assertEqual(self.call("POST", "/api/mutes", {"stream_id": "a", "duration_s": 700000}),
                         (400, {"error": "a mute lasts at most 7 days"}))
        self.assertEqual(self.call("DELETE", "/api/notifications")[0], 404)

    def test_muted_fault_is_announced_once_when_the_mute_ends(self) -> None:
        self.call("POST", "/api/mutes", {"stream_id": "a", "duration_s": 120})
        self.alive = False
        self.h.alarm(stream="a")
        self.run_for(100)
        self.assertEqual(self.h.sent, [])
        self.run_for(60)
        self.assertEqual(len(self.h.sent), 1)
        self.assertIn("Input down", self.h.texts()[0])

    def test_maintenance_window(self) -> None:
        end = self.h.now + 60
        self.h.dispatcher.engine.planned = lambda sid, now: {"name": "w", "until": end} if now < end else None
        self.alive = False
        self.h.alarm(stream="a")
        self.run_for(50)
        self.assertEqual(self.h.sent, [])
        self.run_for(20)
        self.assertEqual(len(self.h.sent), 1)
