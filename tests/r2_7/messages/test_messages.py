"""2.7.0 package 7C on the single application: incident messages through notify.Notifier and the webhooks. Everything is sent
to fakes or to a receiver on loopback."""
from __future__ import annotations

import functools
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import alarm_catalog, incident_messages, incidents, notify, webhooks
from streamscope.app import ApiHandler

FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "incident_messages.json").read_text())
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
SECRET = "example-signing-secret-1234"
T = 1_800_000_000.0


class Base(unittest.TestCase):
    def setUp(self):
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "notifications.json"
        self.now = T
        self.state = {"ch-1": "ok", "ch-2": "ok", "ch-3": "ok"}
        self.since = {}
        self.stored: list[dict] = []
        self.pending: dict = {}
        self.broken = False
        self.sent: list[tuple[str, str]] = []

    # ------------------------------------------------------------ the world
    def streams(self):
        return [{"id": sid, "name": f"Channel {sid[-1]}", "status": "running", "url": f"udp://239.0.0.{sid[-1]}:5000",
                 "interface": "eth1", "enabled": True,
                 "channel": {"state": state, "since": self.since.get(sid), "causes": ["NO_SIGNAL"] if state == "down" else [],
                             "sentence": "No signal" if state == "down" else "OK", "code": "NO_SIGNAL", "basis": "flags"}}
                for sid, state in self.state.items()]

    def set(self, sid, state, lag=0):
        self.state[sid], self.since[sid] = state, self.now - lag      # lag: a state reported later than it began

    def write(self):
        """The writer of package 7A: one look."""
        changed, self.pending = incidents.step([i for i in self.stored if i["state"] == "open"],
                                               incidents.channels_from_status(self.streams()), {}, self.now, self.pending)
        for incident in changed:
            if incident["id"] is None:
                incident["id"] = len(self.stored) + 1
                self.stored.append(incident)
            else:
                self.stored[incident["id"] - 1] = incident

    def read(self):
        if self.broken:
            raise OSError("database is locked")
        return json.loads(json.dumps(self.stored))

    def make(self, rules=("aaaaaaaa",), hooks=()):
        notifier = notify.Notifier(self.path, self.streams, send=self.send, clock=lambda: self.now, threaded=False)
        notifier.incidents = self.read
        if not notifier.settings["rules"]:
            rule = {"priorities": [1], "repeat_window_s": 0, "input_state": True, "alarms": False}
            notifier.save({"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 5,
                           "channels": [{"id": c, "type": "slack", "name": c, "url": f"{SLACK}{c}"} for c in ("11111111", "22222222")],
                           "rules": [{**rule, "id": "aaaaaaaa", "name": "incidents", "channels": ["11111111"]},
                                     {**rule, "id": "bbbbbbbb", "name": "separate", "channels": ["22222222"]}]})
            notifier.incident_store.save_incident_settings({"v": 1, "rules": list(rules), "webhooks": list(hooks)})
        return notifier

    def send(self, url, payload):
        self.sent.append((url[-8:], payload["attachments"][0]["blocks"][0]["text"]["text"]))
        return "ok"

    def run_for(self, notifier, seconds, writer=True):
        for n in range(int(seconds)):
            self.now += 1
            if writer and n % 5 == 4:
                self.write()
            notifier.tick()

    def got(self, destination):
        return [text for d, text in self.sent if d == destination]


class Notifications(Base):
    def test_one_message_per_incident_updates_and_cleared(self):
        notifier = self.make()
        self.run_for(notifier, 40)                      # past the start-up grace
        self.set("ch-1", "down")
        self.set("ch-3", "down")
        self.run_for(notifier, 30)
        first, separate = self.got("11111111"), self.got("22222222")
        self.assertEqual(len(first), 1, first)
        self.assertIn("Incident #1 — 2 channels: No signal", first[0])
        self.assertIn("Affected: Channel 1, Channel 3. Possibly related: same network interface.", first[0])
        self.assertEqual(sum(t.count("Input down") for t in separate), 2, separate)
        self.assertFalse([t for t in separate if "Incident" in t])

        self.stored[0] = incidents.own(self.stored[0], {"name": "Alex"}, self.now)
        self.run_for(notifier, 40)
        self.assertIn("updated: 2 channels", self.got("11111111")[-1])
        self.assertIn("Alex is on it.", self.got("11111111")[-1])

        self.set("ch-1", "ok")
        self.set("ch-3", "ok")
        self.run_for(notifier, 330)
        texts = self.got("11111111")
        self.assertEqual(len(texts), 3, texts)
        self.assertIn("cleared: 2 channels", texts[-1])
        self.assertEqual(sum(t.count("Input restored") for t in self.got("22222222")), 2)
        self.assertEqual(notifier.incident_store.load_sent(), {})        # closed and done: nothing left to remember

    def test_a_restart_sends_nothing_twice(self):
        notifier = self.make()
        self.run_for(notifier, 40)
        self.set("ch-1", "down")
        self.run_for(notifier, 30)
        self.assertEqual(len(self.got("11111111")), 1)
        again = self.make()
        self.run_for(again, 60)
        self.assertEqual(len(self.got("11111111")), 1)

    def test_a_failed_read_sends_no_incident_message_and_keeps_the_memory(self):
        notifier = self.make()
        self.run_for(notifier, 40)
        self.set("ch-1", "down")
        self.run_for(notifier, 30)
        memory = notifier.incident_store.load_sent()
        self.broken = True
        self.stored[0] = incidents.own(self.stored[0], {"name": "Alex"}, self.now)
        self.run_for(notifier, 200)
        self.assertEqual(len(self.got("11111111")), 1)
        self.assertEqual(notifier.incident_store.load_sent(), memory)
        self.set("ch-2", "down")                        # the last list is too old to hide anything behind
        self.run_for(notifier, 30, writer=False)
        self.assertIn("Input down", self.got("11111111")[-1])
        self.broken = False
        self.run_for(notifier, 40)
        after = "".join(self.got("11111111"))
        self.assertIn("Incident #1 — updated", after)
        self.assertEqual((after.count("Incident #2 —"), after.count("Input down")), (1, 1))

    def test_without_an_incident_the_down_message_only_waits(self):
        notifier = self.make()
        self.run_for(notifier, 40)
        self.set("ch-1", "down")
        self.run_for(notifier, 12, writer=False)
        self.assertEqual((len(self.got("11111111")), len(self.got("22222222"))), (0, 1))
        self.run_for(notifier, 10, writer=False)
        self.assertIn("Input down", self.got("11111111")[0])

    def test_a_late_reported_down_still_waits_for_its_incident(self):
        notifier = self.make()
        self.run_for(notifier, 40)
        self.set("ch-1", "down", lag=14)
        self.run_for(notifier, 30)
        self.assertFalse([t for t in self.got("11111111") if "Input down" in t])

    def test_a_down_sent_on_its_own_gets_its_restored(self):
        notifier = self.make()
        self.run_for(notifier, 40)
        self.set("ch-1", "down")
        self.run_for(notifier, 25, writer=False)        # no incident yet: the Down goes out on its own
        self.run_for(notifier, 20)                      # now there is one
        self.set("ch-1", "ok")
        self.run_for(notifier, 30)
        texts = "".join(self.got("11111111"))
        self.assertEqual((texts.count("Input down"), texts.count("Input restored")), (1, 1), texts)

    def test_off_by_default(self):
        notifier = self.make(rules=())
        self.run_for(notifier, 40)
        self.set("ch-1", "down")
        self.run_for(notifier, 30)
        self.assertEqual([t.count("Incident") for _, t in self.sent], [0, 0])
        self.assertEqual(incident_messages.FileStore(self.path.with_name("none.json")).get_incident_settings(),
                         {"v": 1, "rules": [], "webhooks": []})
        self.assertNotIn("webhooks", json.loads(self.path.read_text()))     # never in the notification settings

    def test_a_muted_channel_is_left_out(self):
        notifier = self.make()
        self.run_for(notifier, 40)
        notifier.mutes.add_mute({"id": "1", "stream_id": "ch-1", "start": self.now, "end": self.now + 3600, "reason": ""}, self.now)
        self.set("ch-1", "down")
        self.run_for(notifier, 40)
        self.assertEqual(self.sent, [])


class Destinations(unittest.TestCase):
    def test_channels_of_the_switched_on_rules(self):
        cfg = {"channels": [{"id": "a", "enabled": True}, {"id": "b", "enabled": True}, {"id": "c", "enabled": False}],
               "rules": [{"id": "1", "enabled": True, "channels": ["a", "b", "c"], "inputs": ["x"]},
                         {"id": "2", "enabled": True, "channels": ["a"], "inputs": ["y"]},
                         {"id": "3", "enabled": True, "channels": ["b"], "inputs": []},
                         {"id": "4", "enabled": False, "channels": ["a"], "inputs": []}]}
        self.assertEqual(incident_messages.destinations(cfg, {"1", "2", "3", "4"}), {"a": {"x", "y"}, "b": None})
        self.assertEqual(incident_messages.destinations(cfg, set()), {})


class Receiver(BaseHTTPRequestHandler):
    def do_POST(self):
        body = self.rfile.read(int(self.headers["Content-Length"]))
        self.server.got.append((dict(self.headers), body))
        self.send_response(204)
        self.end_headers()

    def log_message(self, *args):
        pass


class Webhooks(Base):
    def test_the_payload_is_signed_and_replaces_the_state_messages(self):
        server = ThreadingHTTPServer(("127.0.0.1", 0), Receiver)
        server.got = []
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))
        notifier = self.make(rules=(), hooks=("wh00000001",))
        notifier.save({"enabled": False})               # webhooks work without notifications
        notifier.webhooks.transport = functools.partial(webhooks.post, refused=lambda address: False)
        for hid, inputs in (("wh00000001", []), ("wh00000002", ["ch-1"])):
            notifier.webhooks.store.save_hook({"id": hid, "name": hid, "url": f"http://127.0.0.1:{server.server_port}/{hid}",
                                               "secret": SECRET, "enabled": True, "inputs": inputs, "degraded": False, "delay_s": 0})

        def run(seconds):
            for n in range(seconds):
                self.now += 1
                if n % 5 == 4:
                    self.write()
                notifier.webhooks.tick()

        run(40)
        self.set("ch-1", "down")
        run(30)
        self.set("ch-1", "ok")
        run(330)
        by_type = {"incident": [], "state": []}
        for headers, body in server.got:
            data = json.loads(body)
            self.assertEqual(headers["X-StreamInsight-Signature"], webhooks.sign(SECRET, headers["X-StreamInsight-Timestamp"], body))
            self.assertEqual(headers["X-StreamInsight-Event"], data["id"])
            by_type["incident" if data.get("type") == "incident" else "state"].append(data)
        self.assertEqual([d["event"] for d in by_type["incident"]], ["opened", "cleared"])
        self.assertEqual(set(by_type["incident"][0]), set(FIXTURE["opened"]))
        self.assertEqual([d["state"] for d in by_type["state"]], ["down", "ok"])       # only the webhook that is not switched on
        self.assertNotIn("wh00000001", notifier.webhooks.store.load_trackers())


    def hooked(self):
        notifier = self.make(rules=(), hooks=("wh00000001",))
        notifier.save({"enabled": False})
        got = []
        notifier.webhooks.transport = lambda url, body, headers, **_: got.append(json.loads(body)) or "200"
        notifier.webhooks.store.save_hook({"id": "wh00000001", "name": "w", "url": "http://192.0.2.1/", "secret": SECRET,
                                           "enabled": True, "inputs": [], "degraded": False, "delay_s": 15})

        def run(seconds, writer=True):
            for n in range(seconds):
                self.now += 1
                if writer and n % 5 == 4:
                    self.write()
                notifier.webhooks.tick()

        return run, lambda: [d["state"] for d in got if d.get("type") != "incident"]

    def test_a_late_reported_down_is_left_to_its_incident(self):
        run, states = self.hooked()
        run(40)
        self.set("ch-1", "down", lag=14)
        run(30)
        self.set("ch-1", "ok")
        run(30)
        self.assertEqual(states(), [])

    def test_a_down_that_went_out_is_followed_by_its_ok(self):
        run, states = self.hooked()
        run(40)
        self.set("ch-1", "down")
        run(30, writer=False)                           # no incident yet
        run(30)
        self.set("ch-1", "ok")
        run(30)
        self.assertEqual(states(), ["down", "ok"])


class Text(unittest.TestCase):
    def test_release_is_said_and_a_self_link_is_refused(self):
        from streamscope import channel_settings
        member = {"id": "a", "name": "A", "state": "down", "cause": "NO_SIGNAL", "sentence": "No signal", "began": T, "ok_since": None}
        incident = {"id": 1, "revision": 2, "state": "open", "severity": "down", "started": T, "opened": T, "closed": None,
                    "related": [], "owner": None, "channels": [member]}
        sent = {"n": 1, "at": T, "severity": "down", "owner": "Alex", "done": False, "channels": ["a"]}
        payload, _ = incidents.message(incident, sent, T + 60)
        self.assertIn("Alex is no longer on it.", payload["text"])
        change = {"links": {"items": [{"stream_id": "a", "relation": "backup"}]}}
        with self.assertRaises(ValueError):
            channel_settings.merge(channel_settings.empty(), change, "a")
        channel_settings.merge(channel_settings.empty(), change, "b")


class Api(Base):
    def test_get_and_put(self):
        notifier = self.make(rules=())
        notifier.webhooks.store.save_hook({"id": "wh1a2b3c4d", "name": "n", "url": "http://192.0.2.1/", "secret": SECRET,
                                           "enabled": True, "inputs": [], "degraded": False, "delay_s": 0})

        class Handler(ApiHandler):
            manager = SimpleNamespace(notifier=notifier, settings={"access_log": False})

            def _serve(self):
                path, query = self._query()
                try:
                    if not incident_messages.handle(self, self.command, path, query):
                        self._json({"error": "not found"}, 404)
                except ValueError as exc:
                    self._json({"error": str(exc)}, 400)

            do_GET = do_PUT = _serve

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(lambda: (server.shutdown(), server.server_close()))

        def call(method, body=None, content_type="application/json"):
            request = urllib.request.Request(f"http://127.0.0.1:{server.server_port}{incident_messages.PATH}", method=method,
                                             data=None if body is None else json.dumps(body).encode(),
                                             headers={"Content-Type": content_type})
            try:
                with urllib.request.urlopen(request, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as exc:
                return exc.code, json.load(exc)

        example = FIXTURE["settings"]
        self.assertEqual(call("GET"), (200, example["get"]["response"]))
        good = {"rules": ["aaaaaaaa"], "webhooks": ["wh1a2b3c4d"]}
        self.assertEqual(call("PUT", good), (200, {"v": 1, **good}))
        self.assertEqual(call("GET"), (200, {"v": 1, **good}))
        for bad in ({"rules": ["nothing"], "webhooks": []}, {"rules": []}, {"rules": [], "webhooks": [], "x": 1}, []):
            self.assertEqual(call("PUT", bad)[0], 400, bad)
        self.assertEqual(call("PUT", good, "text/plain")[0], 400)
        notifier.webhooks.store.delete_hook("wh1a2b3c4d")
        self.assertEqual(call("GET")[1]["webhooks"], [])


class Codes(unittest.TestCase):
    def test_marker_codes_are_technical_draft_and_priority_2(self):
        for code in ("SCTE35_MISSING", "SCTE35_NO_RETURN", "SCTE35_BREAK_LONG"):
            self.assertEqual(notify.ALARMS[code][0], 2)
            entry = alarm_catalog.entry(code)
            self.assertEqual((entry["class"], entry["reviewed"]), ("technical", False))
            self.assertIn(entry["tell"], alarm_catalog.load()["roles"])


if __name__ == "__main__":
    unittest.main()
