"""Package 7A: the incident store, the writer and /api/incidents of the single application."""
from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
from email.message import Message
from pathlib import Path

from streamscope import incident_api, incidents
from streamscope.store import INCIDENT_KEEP_S, Store

T = 1800000000.0
FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "incidents.json").read_text())


def stream(n: int, state: str = "down", since: float = T, interface: str = "eth1") -> dict:
    return {"id": f"ch-{n}", "name": f"Channel {n}", "status": "running", "url": f"udp://239.0.0.{n}:5000", "interface": interface,
            "channel": {"state": state, "since": since if state == "down" else None, "causes": ["NO_SIGNAL"] if state == "down" else []}}


class Handler:
    def __init__(self, body: object = None, content_type: str = "application/json") -> None:
        raw = json.dumps(body).encode() if body is not None else b""
        self.headers = Message()
        self.headers["Content-Length"] = str(len(raw))
        self.headers["Content-Type"] = content_type
        self.rfile, self.close_connection, self.sent = io.BytesIO(raw), False, None

    def _request_json(self) -> dict:
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])) or b"{}")

    def _json(self, data: object, status: int = 200) -> None:
        self.sent = (status, json.loads(json.dumps(data)))


class StoreCase(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.path = Path(folder.name) / "s.db"
        self.store = self.make()

    def make(self) -> Store:
        store = Store(self.path)
        self.addCleanup(store.db.close)
        return store

    def look(self, streams: list, now: float, pending=None, links=None):
        return incident_api.look(self.store, {"streams": streams}, links or {}, pending, now)

    def call(self, method: str, path: str, body: object = None, query=None, **kw):
        handler = Handler(body, **kw)
        self.assertTrue(incident_api.serve(handler, self.store, lambda: ({}, {}), method, path, query or {}, lambda: T + 60))
        return handler.sent

    def test_eight_channels_on_one_interface_are_one_incident(self) -> None:
        self.look([stream(n) for n in range(1, 9)], T + 1)
        [incident] = self.store.open_incidents()
        self.assertEqual((len(incident["channels"]), incident["revision"], incident["related"]), (8, 1, ["interface"]))
        self.assertEqual([m["id"] for m in incident["channels"]], [f"ch-{n}" for n in range(1, 9)])

    def test_an_unchanged_incident_is_not_written_and_a_restart_makes_no_duplicate(self) -> None:
        streams = [stream(1), stream(2)]
        self.look(streams, T + 1)
        first = self.store.open_incidents()
        self.look(streams, T + 6)
        self.assertEqual(self.store.open_incidents(), first)
        self.store = self.make()                        # restart: same file, no pending
        self.look(streams, T + 30)
        self.assertEqual(self.store.open_incidents(), first)
        self.assertEqual(self.store.open_incident_count(), 1)

    def test_notes_and_owner_survive_the_writer_and_an_upgrade(self) -> None:
        self.look([stream(1)], T + 1)
        number = self.store.open_incidents()[0]["id"]
        status, body = self.call("POST", f"/api/incidents/{number}/own", {"name": "Alex"})
        self.assertEqual((status, body["owner"]["name"], body["revision"]), (200, "Alex", 2))
        status, body = self.call("POST", f"/api/incidents/{number}/notes", {"text": "one\ntwo", "name": "Alex"})
        self.assertEqual((status, body["note_count"], body["revision"]), (201, 1, 3))
        stale = self.store.open_incidents()[0]          # the writer read before a second note
        self.call("POST", f"/api/incidents/{number}/notes", {"text": "second"})
        stale["updated"] = T + 70
        self.assertEqual(self.store.save_step(stale)["revision"], 5)
        self.store = self.make()
        incident = self.store.get_incident(number)
        self.assertEqual([n["text"] for n in incident["notes"]], ["one\ntwo", "second"])
        self.assertEqual(incident["owner"], {"name": "Alex", "at": T + 60})

    def test_api_answers_have_the_fields_of_the_contract(self) -> None:
        self.look([stream(1), stream(3)], T + 1)
        status, body = self.call("GET", "/api/incidents")
        example = FIXTURE["list"]["response"]
        self.assertEqual((status, set(body), body["open"]), (200, set(example), 1))
        self.assertEqual(set(body["incidents"][0]), set(example["incidents"][0]))
        status, body = self.call("GET", f"/api/incidents/{body['incidents'][0]['id']}")
        self.assertEqual(set(body), set(FIXTURE["detail"]["response"]))

    def test_errors(self) -> None:
        errors = FIXTURE["errors"]
        self.look([stream(1)], T + 1)
        number = self.store.open_incidents()[0]["id"]
        for method, path, body in (("GET", "/api/incidents/99", None), ("GET", "/api/incidents/x", None),
                                   ("POST", "/api/incidents/99/own", {"name": "A"})):
            self.assertEqual(self.call(method, path, body)[0], 404)
        self.assertEqual(self.call("GET", "/api/incidents/99")[1], errors["unknown_id"]["response"])
        with self.assertRaisesRegex(ValueError, errors["bad_body"]["response"]["error"]):
            self.call("POST", f"/api/incidents/{number}/own", {"who": "A"})
        with self.assertRaisesRegex(ValueError, "application/json"):
            self.call("POST", f"/api/incidents/{number}/own", {"name": "A"}, content_type="text/plain")
        with self.assertRaises(ValueError):
            self.call("GET", "/api/incidents", query={"state": "x"})
        self.assertEqual(self.store.get_incident(number)["revision"], 1)        # nothing was written
        ok = [stream(1, "ok")]
        self.look(ok, T + 10)
        self.look(ok, T + 10 + incidents.CLOSE_AFTER_S)
        self.assertEqual(self.call("POST", f"/api/incidents/{number}/own", {"name": "A"}),
                         (409, errors["own_closed"]["response"]))
        self.assertEqual(self.call("POST", f"/api/incidents/{number}/notes", {"text": "after"})[0], 201)
        self.assertEqual(self.store.open_incidents(), [])
        self.assertEqual([i["state"] for i in self.store.list_incidents("closed", 10)], ["closed"])
        self.assertFalse(incident_api.serve(Handler(), self.store, lambda: ({}, {}), "GET", "/api/mutes", {}))

    def test_list_order_and_closed_are_kept_90_days_and_numbers_are_not_reused(self) -> None:
        self.look([stream(1)], T + 1)
        self.look([stream(1, "ok")], T + 2)
        self.look([stream(1, "ok")], T + 400)                                    # closed
        self.look([stream(2, since=T + 1000)], T + 1001)
        listed = self.store.list_incidents("all", 10)
        self.assertEqual([i["state"] for i in listed], ["open", "closed"])
        self.assertEqual(len(self.store.list_incidents("all", 1)), 1)
        self.assertEqual(self.store.prune_incidents(T + 400 + INCIDENT_KEEP_S - 1), 0)
        self.assertEqual(self.store.prune_incidents(T + 401 + INCIDENT_KEEP_S), 1)
        self.assertEqual(self.store.db.execute("SELECT COUNT(*) FROM incident_channels").fetchone()[0], 1)
        newest = listed[0]["id"]
        self.store.db.execute("DELETE FROM incidents")
        self.store.db.commit()
        self.look([stream(3, since=T + 2000)], T + 2001)
        self.assertGreater(self.store.open_incidents()[0]["id"], newest)

    def test_the_writer_skips_a_failed_read_and_stops(self) -> None:
        stop, failures, calls = threading.Event(), [], []

        def sources():
            calls.append(1)
            if len(calls) <= 2:
                raise OSError("no status")
            if len(calls) == 4:
                stop.set()                              # stopped while reading: nothing is written
                return {"streams": [stream(1), stream(2, interface="eth2")]}, {}
            return {"streams": [stream(1, since=time.time())]}, {}

        incident_api.write(self.store, sources, stop, failures.append, every=0.001)
        self.assertEqual((len(calls), len(failures)), (4, 1))
        self.assertEqual([len(i["channels"]) for i in self.store.open_incidents()], [1])


class ApplicationTest(unittest.TestCase):
    def test_app_starts_the_writer_and_the_marker_supervision(self) -> None:
        source = (Path(__file__).resolve().parents[3] / "src" / "streamscope" / "app.py").read_text()
        self.assertEqual(source.count("incident_api.start(manager)"), 1)
        self.assertEqual(source.count("scte35_watch.start(manager)"), 1)


if __name__ == "__main__":
    unittest.main()
