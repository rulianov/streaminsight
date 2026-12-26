"""Muting a channel (2.3.0 package 3B): the routes of the single application, mutes.json, and what the notifier sends."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import app, mutes
from streamscope.notify import Notifier

FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "mute_maintenance.json").read_text())
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
NOW = 1_798_000_000.0


class Harness:
    """A Notifier on a fake clock over one input whose packets the test stops and starts."""

    def __init__(self, directory: str) -> None:
        self.now, self.sent, self.path = NOW, [], Path(directory) / "notifications.json"
        self.stream = {"id": "a", "name": "Example", "status": "running", "enabled": True, "last_packet_at": NOW}
        self.alive = True
        self.notifier = Notifier(self.path, self.streams, send=lambda url, payload: self.sent.append(payload) or "ok",
                                 clock=lambda: self.now, threaded=False)
        self.notifier.save({"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
                            "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
                            "rules": [{"name": "Ops", "channels": ["aaaaaaaa"], "priorities": [1], "input_state": True,
                                       "health": False, "resolved": True, "repeat_window_s": 300}]})
        self.run(40)

    def streams(self) -> list[dict]:
        if self.alive:
            self.stream["last_packet_at"] = self.now
        return [self.stream]

    def run(self, seconds: int) -> None:
        for _ in range(seconds // 2):
            self.now += 2
            self.notifier.tick()

    def mute(self, seconds: float) -> None:
        self.notifier.mutes.add_mute(mutes.new_mute({"stream_id": "a", "duration_s": seconds}, self.now), self.now)

    def texts(self) -> list[str]:
        return [p["attachments"][0]["blocks"][0]["text"]["text"] for p in self.sent]

    def alarm(self) -> None:
        self.notifier.submit("alarm", {"ts": self.now, "stream_id": "a", "priority": 1, "code": "CC_ERROR", "message": "x",
                                       "pid": 256, "value": None})


class NotifierTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.h = Harness(tmp.name)

    def test_a_muted_fault_sends_nothing_and_one_message_when_the_mute_ends(self) -> None:
        self.h.mute(120)
        self.h.alive = False
        self.h.alarm()
        self.h.run(100)
        self.assertEqual(self.h.texts(), [])
        self.h.run(60)
        self.assertEqual(len(self.h.sent), 1)
        self.assertIn("Input down", self.h.texts()[0])

    def test_a_fault_that_ends_while_muted_is_never_mentioned(self) -> None:
        self.h.mute(120)
        self.h.alive = False
        self.h.run(60)
        self.h.alive = True
        self.h.run(120)
        self.assertEqual(self.h.sent, [])

    def test_muting_a_reported_fault_reminds_once_despite_the_repeat_window(self) -> None:
        self.h.alive = False
        self.h.run(20)
        self.assertEqual(len(self.h.sent), 1)
        self.h.mute(60)
        self.h.run(50)
        self.assertEqual(len(self.h.sent), 1)
        self.h.run(20)
        self.assertEqual(len(self.h.sent), 2)
        self.assertIn("Input down", self.h.texts()[1])
        self.h.alive = True
        self.h.run(20)
        self.assertIn("Input restored", self.h.texts()[2])

    def test_maintenance_silences_like_a_mute(self) -> None:
        end = self.h.now + 60
        self.h.notifier.planned = lambda sid, now: {"name": "w", "until": end} if now < end else None
        self.h.alive = False
        self.h.alarm()
        self.h.run(50)
        self.assertEqual(self.h.sent, [])
        self.h.run(20)
        self.assertEqual(len(self.h.sent), 1)

    def test_mutes_survive_a_restart_outside_the_settings_documents(self) -> None:
        self.h.mute(600)
        again = Notifier(self.h.path, lambda: [], clock=lambda: self.h.now, threaded=False)
        self.assertTrue(again.mutes.muted("a", self.h.now))
        self.assertNotIn("mute", self.h.path.read_text())
        self.assertTrue((self.h.path.parent / "mutes.json").is_file())

    def test_an_unreadable_file_mutes_nothing(self) -> None:
        for text in ("{", "[1]", '{"mutes":[{"id":"x"}]}'):
            (self.h.path.parent / "mutes.json").write_text(text)
            with self.assertLogs("streamscope.mutes", "WARNING"):
                self.assertEqual(mutes.FileMutes(self.h.path.parent / "mutes.json").list_mutes(NOW), [])


class RouteTest(unittest.TestCase):
    """The handler the server runs (app.ExtApiHandler)."""

    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        notifier = SimpleNamespace(mutes=mutes.FileMutes(Path(tmp.name) / "mutes.json"))
        manager = SimpleNamespace(settings={"streams": [{"id": "a"}]}, notifier=notifier)
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def call(self, method, path, body=None, content_type="application/json"):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": content_type} if data is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_create_list_delete_as_in_the_fixture(self) -> None:
        status, made = self.call("POST", "/api/mutes", FIXTURE["mute_request"])
        self.assertEqual(status, 201)
        self.assertEqual(set(made), set(FIXTURE["mute_201"]))
        self.assertEqual((made["end"] - made["start"], made["reason"]), (3600, "encoder restart"))
        self.assertEqual(self.call("GET", "/api/mutes"), (200, {"v": 1, "mutes": [made]}))
        status, again = self.call("POST", "/api/mutes", {"stream_id": "a", "duration_s": 60})
        self.assertEqual(self.call("GET", "/api/mutes")[1]["mutes"], [again])         # one per channel
        self.assertEqual(self.call("DELETE", "/api/mutes/" + made["id"])[0], 404)
        self.assertEqual(self.call("DELETE", "/api/mutes/" + again["id"]), (200, FIXTURE["unmute_200"]))
        self.assertEqual(self.call("GET", "/api/mutes")[1]["mutes"], [])

    def test_refusals(self) -> None:
        over = {"stream_id": "a", "duration_s": 7 * 86400 + 1}
        self.assertEqual(self.call("POST", "/api/mutes", over), (400, FIXTURE["refused_400"]))
        for body in ({"stream_id": "a"}, {"stream_id": "a", "duration_s": True}, {"stream_id": "a", "duration_s": 0},
                     {"stream_id": "a", "duration_s": 60, "reason": "x\n"}, {"duration_s": 60}, []):
            self.assertEqual(self.call("POST", "/api/mutes", body)[0], 400, body)
        self.assertEqual(self.call("POST", "/api/mutes", FIXTURE["mute_request"], "text/plain")[0], 400)
        self.assertEqual(self.call("POST", "/api/mutes", {"stream_id": "zz", "duration_s": 60})[0], 404)


if __name__ == "__main__":
    unittest.main()
