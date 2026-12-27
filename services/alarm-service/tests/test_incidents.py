"""2.7.0: incidents on PostgreSQL, the writer's reads and the /api/incidents routes of alarm-service."""
from __future__ import annotations

import json
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler

from alarm_service import log as al_log
from alarm_service.api import make_context, make_handler
from alarm_service.channels import Channels
from alarm_service.config import Config
from alarm_service.ingest_app import start_incident_writer
from alarm_service.metrics import Metrics
from streamscope import incident_api
from streamscope.store import INCIDENT_KEEP_S

from .helpers import http_call, make_store, needs_pg, serve

al_log.QUIET = True


def stream(n: int, state: str = "down", since: float | None = None) -> dict:
    return {"id": f"ch-{n}", "name": f"Channel {n}", "status": "running", "url": f"udp://239.0.0.{n}:5000", "interface": "eth1",
            "channel": {"state": state, "since": since or time.time(), "causes": ["NO_SIGNAL"] if state == "down" else []}}


class Cluster:
    """health-service and source-registry in one."""

    def __init__(self, test: unittest.TestCase) -> None:
        self.streams, self.links, self.broken = [stream(1), stream(2, "ok")], [], set()
        cluster = self

        class Fake(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_GET(self):
                path = self.path.split("?")[0]
                body = {"/api/status": {"streams": cluster.streams}, "/api/channel-links": {"v": 1, "links": cluster.links}}.get(path)
                raw = json.dumps(body).encode()
                self.send_response(500 if path in cluster.broken else 200)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

        httpd, port = serve(Fake)
        test.addCleanup(httpd.server_close)
        test.addCleanup(httpd.shutdown)
        url = f"http://127.0.0.1:{port}"
        self.cfg = Config.from_env({"AL_HEALTH_URL": url, "AL_SOURCES_URL": url, "AL_LEGACY_URL": "", "AL_NATS_URL": ""})


class ChannelsTest(unittest.TestCase):
    def test_links_are_keyed_by_channel_and_a_failed_call_raises(self):
        cluster = Cluster(self)
        cluster.links = [{"stream_id": "ch-1", "other": "ch-2", "relation": "backup"}]
        channels = Channels(cluster.cfg)
        self.assertEqual(channels.read()[1], {"ch-1": [{"stream_id": "ch-2", "relation": "backup"}]})
        for path in ("/api/status", "/api/channel-links"):
            cluster.broken = {path}
            with self.assertRaises(OSError):
                channels.read()
            self.assertEqual(channels.context(), ({}, {}))

    def test_empty_settings_give_the_cluster_addresses(self):
        cfg = Config.from_env({"AL_HEALTH_URL": "", "AL_SOURCES_URL": ""})
        self.assertIn("health-service", cfg.health_url)
        self.assertIn("source-registry", cfg.sources_url)


@needs_pg
class PgIncidentTest(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        self.cluster = Cluster(self)
        httpd, self.port = serve(make_handler(make_context(self.cluster.cfg, self.store)))
        self.addCleanup(httpd.server_close)
        self.addCleanup(httpd.shutdown)

    def look(self, now=None):
        status, links = Channels(self.cluster.cfg).read()
        return incident_api.look(self.store, status, links, None, now or time.time())

    def call(self, method, path, body=None, **kw):
        status, _, raw = http_call(self.port, method, path, body, **kw)
        return status, json.loads(raw)

    def test_the_routes(self):
        self.cluster.links = [{"stream_id": "ch-1", "other": "ch-2", "relation": "backup"}]
        self.look()
        self.look()                                                     # no duplicate
        for path in ("/api/incidents", "/v1/incidents"):
            status, body = self.call("GET", path)
            self.assertEqual((status, body["open"], len(body["incidents"])), (200, 1, 1))
        number = body["incidents"][0]["id"]
        status, body = self.call("GET", f"/api/incidents/{number}")
        self.assertEqual((status, body["links"][0]["verdict"], body["notes"]), (200, "main_bad", []))
        self.assertEqual(self.call("POST", f"/api/incidents/{number}/own", {"name": "Alex"})[1]["owner"]["name"], "Alex")
        status, body = self.call("POST", f"/api/incidents/{number}/notes", {"text": "checked"})
        self.assertEqual((status, body["notes"][0]["id"], body["revision"]), (201, 1, 3))
        self.cluster.broken = {"/api/status"}
        status, body = self.call("GET", f"/v1/incidents/{number}")
        self.assertEqual((status, body["links"], body["note_count"]), (200, [], 1))
        self.assertEqual(self.call("GET", "/api/incidents/999999")[0], 404)
        self.assertEqual(self.call("POST", f"/api/incidents/{number}/own", {"x": 1})[0], 400)
        self.assertEqual(self.call("POST", f"/api/incidents/{number}/own", None, raw=b'{"name":"a"}',
                                   headers={"Content-Type": "text/plain"})[0], 400)
        self.assertEqual(self.call("GET", "/api/incidents?limit=0")[0], 400)
        self.assertEqual(self.call("POST", f"/v1/incidents/{number}/own", {"name": "a"})[0], 404)

    def test_close_conflict_and_90_days(self):
        self.look()
        self.cluster.streams = [stream(1, "ok")]
        now = time.time()
        self.look(now + 1)
        self.look(now + 400)
        [closed] = self.store.list_incidents("closed", 5)
        self.assertEqual(self.call("POST", f"/api/incidents/{closed['id']}/own", {"name": "A"}), (409, {"error": "the incident is closed"}))
        self.assertEqual(self.store.prune_incidents(now + INCIDENT_KEEP_S), 0)
        self.assertEqual(self.store.prune_incidents(now + 401 + INCIDENT_KEEP_S), 1)
        self.assertIsNone(self.store.get_incident(closed["id"]))

    def test_only_one_writer_at_a_time(self):
        inside, release, results = threading.Event(), threading.Event(), []

        def slow(open_now):
            inside.set()
            release.wait(10)
            return [], {"first": 1.0}

        first = threading.Thread(target=lambda: results.append(self.store.step_incidents(slow)))
        first.start()
        self.assertTrue(inside.wait(10))
        self.assertIsNone(self.look())                                  # skipped: pending unchanged
        self.assertEqual(self.store.open_incident_count(), 0)
        release.set()
        first.join(10)
        self.assertEqual(results, [{"first": 1.0}])

    def test_the_writer_thread_of_the_ingest_pod(self):
        stop = threading.Event()
        thread = start_incident_writer(self.cluster.cfg, self.store, Metrics("alarms_"), stop, every=0.02)
        deadline = time.time() + 10
        while not self.store.open_incident_count() and time.time() < deadline:
            time.sleep(0.02)
        stop.set()
        thread.join(10)
        self.assertEqual(self.store.open_incident_count(), 1)


if __name__ == "__main__":
    unittest.main()
