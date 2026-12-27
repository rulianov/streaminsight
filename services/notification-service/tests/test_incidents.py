"""2.7.0: incident messages on PostgreSQL: the engine, the route, webhooks and the reading of alarm-service. Sends go to fakes;
alarm-service is a server on loopback."""
from __future__ import annotations

import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from streamscope import incident_messages, incidents, webhooks

from notification_service import incident_feed
from notification_service.api import Context, serve_http
from notification_service.dispatcher import Dispatcher
from notification_service.runtime import webhook_incidents
from notification_service.webhook_store import PgWebhooks

from .helpers import Harness, needs_db, settings
from .test_api import request

SECRET = "example-signing-secret-1234"
WANTED = {"v": 1, "rules": ["cccccccc"], "webhooks": []}


@needs_db
class IncidentTests(unittest.TestCase):
    def setUp(self):
        self.state = "ok"
        self.since = None
        self.stored: list[dict] = []
        self.pending: dict = {}
        self.h = Harness()
        self.addCleanup(self.h.close)
        self.source = incident_messages.Source(lambda: json.loads(json.dumps(self.stored)), lambda: self.h.now)
        self.h.dispatcher.incidents = self.source
        self.h.dispatcher.reset()
        rule = settings(input_state=True, alarms=False)
        rule["rules"][0]["id"] = "cccccccc"
        self.h.notifier.save(rule)
        self.h.store.save_incident_settings(WANTED)
        self.streams()

    def streams(self):
        self.h.streams[:] = [{"id": "one", "name": "Channel 1", "status": "running", "url": "udp://239.0.0.1:5000", "enabled": True,
                              "channel": {"state": self.state, "since": self.since, "basis": "flags", "code": "NO_SIGNAL",
                                          "causes": ["NO_SIGNAL"] if self.state == "down" else [], "sentence": "No signal"}}]

    def set(self, state):
        self.state, self.since = state, self.h.now
        self.streams()

    def run_for(self, seconds):
        for n in range(seconds):
            if n % 5 == 4:
                changed, self.pending = incidents.step([i for i in self.stored if i["state"] == "open"],
                                                       incidents.channels_from_status(self.h.streams), {}, self.h.now, self.pending)
                for incident in changed:
                    if incident["id"] is None:
                        incident["id"] = len(self.stored) + 1
                        self.stored.append(incident)
                    else:
                        self.stored[incident["id"] - 1] = incident
                self.source.poll(self.h.now)
            self.h.tick(1)

    def test_messages_survive_a_take_over(self):
        self.run_for(40)
        self.set("down")
        self.run_for(30)
        self.assertEqual(len(self.h.sent), 1, self.h.texts())
        self.assertIn("Incident #1", self.h.texts()[0])
        self.assertEqual(self.h.store.q("SELECT destination, incident FROM incident_sent"), [("aaaaaaaa", "1")])
        other = Dispatcher(self.h.cfg, self.h.store, self.h.sources, self.h.feeds, self.h.secrets, self.h.metrics,
                           lambda: self.h.now, self.h.make_sender, incidents=self.source)
        other.takeover()
        self.h.dispatcher, self.h.sender = other, other.sender
        self.run_for(30)
        self.assertEqual(len(self.h.sent), 1, self.h.texts())
        self.set("ok")
        self.run_for(330)
        self.assertEqual(len(self.h.sent), 2, self.h.texts())
        self.assertIn("cleared", self.h.texts()[1])
        self.assertEqual(self.h.store.q("SELECT * FROM incident_sent"), [])

    def test_switched_off_the_messages_are_as_before(self):
        self.h.store.save_incident_settings(dict(incident_messages.EMPTY))
        self.h.dispatcher.last_settings_poll = 0.0
        self.run_for(40)
        self.set("down")
        self.run_for(30)
        self.assertEqual(len(self.h.sent), 1)
        self.assertIn("Input down", self.h.texts()[0])

    def test_webhook(self):
        got = []
        hooks = PgWebhooks(self.h.store, self.h.webhooks, lambda: self.h.now)
        hooks.save_hook({"id": "wh00000001", "name": "n", "url": "https://alarms.example.org/x", "secret": SECRET, "enabled": True,
                         "inputs": [], "degraded": False, "delay_s": 0})
        self.h.store.save_incident_settings({"v": 1, "rules": [], "webhooks": ["wh00000001"]})

        def transport(url, body, headers):
            got.append(json.loads(body))
            return "HTTP 204"

        dispatch = webhooks.Dispatch(hooks, lambda: self.h.streams, lambda sid, now: False, clock=lambda: self.h.now,
                                     threaded=False, transport=transport)
        dispatch.incidents = webhook_incidents(self.h.store, self.source)

        def run(seconds):
            for _ in range(seconds):
                self.run_for_writer()
                dispatch.tick()

        self.count = 0
        run(40)
        self.set("down")
        run(30)
        self.set("ok")
        run(330)
        self.assertEqual([(d.get("type"), d["event"]) for d in got], [("incident", "opened"), ("incident", "cleared")])

    def run_for_writer(self):
        self.h.now += 1
        self.count += 1
        if self.count % 5 == 0:
            changed, self.pending = incidents.step([i for i in self.stored if i["state"] == "open"],
                                                   incidents.channels_from_status(self.h.streams), {}, self.h.now, self.pending)
            for incident in changed:
                if incident["id"] is None:
                    incident["id"] = len(self.stored) + 1
                    self.stored.append(incident)
                else:
                    self.stored[incident["id"] - 1] = incident
            self.source.poll(self.h.now)

    def test_route(self):
        server = serve_http(0, Context(self.h.svc, self.h.store, self.h.metrics, lambda: []))
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        port = server.server_port
        status, _, body = request(port, "GET", "/api/incident-messages")
        self.assertEqual((status, body), (200, WANTED))
        status, _, body = request(port, "PUT", "/api/incident-messages", {"rules": [], "webhooks": []})
        self.assertEqual((status, body), (200, dict(incident_messages.EMPTY)))
        self.assertEqual(request(port, "PUT", "/api/incident-messages", {"rules": ["nothing"], "webhooks": []})[0], 400)
        self.assertNotIn("incident", json.dumps(self.h.store.get_settings()["cfg"]["channels"]))

    def test_reading_alarm_service(self):
        paths = []

        class Alarms(BaseHTTPRequestHandler):
            def do_GET(self):
                paths.append(self.path)
                data = json.dumps(incidents.list_body([], 0)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Alarms)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        source = incident_messages.Source(lambda: incident_feed.fetch(f"http://127.0.0.1:{server.server_port}"))
        incident_feed.poll_if_wanted(source, self.h.store)
        self.assertEqual(paths, ["/api/incidents?state=all&limit=200"])
        self.h.store.save_incident_settings(dict(incident_messages.EMPTY))
        incident_feed.poll_if_wanted(source, self.h.store)
        self.assertEqual(len(paths), 1)


if __name__ == "__main__":
    unittest.main()
