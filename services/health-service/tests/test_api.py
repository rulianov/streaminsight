"""The HTTP API through the real handler on PostgreSQL (needs HS_TEST_DB_URL): legacy shapes and texts, partial answers, v1, settings, clean-database."""
from __future__ import annotations

import json
import threading
import unittest
from http.client import HTTPConnection

from health_service.api import serve_http

from .fakes import cr, node_obj, node_value, nic, disk
from .helpers import T0, Stack, enc, needs_db

LEG, TA = "http://legacy-core.streaminsight-ingest.svc.cluster.local", "http://ts-analysis-api.streaminsight-ingest.svc"


class Client:
    def __init__(self, port):
        self.port = port

    def call(self, method, path, body=None, ctype="application/json"):
        conn = HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            headers = {"Content-Type": ctype} if body is not None else {}
            conn.request(method, path, json.dumps(body) if isinstance(body, (dict, list)) else body, headers)
            r = conn.getresponse()
            raw = r.read()
            try:
                doc = json.loads(raw)
            except ValueError:
                doc = raw
            return r.status, doc, dict(r.getheaders())
        finally:
            conn.close()


@needs_db
class ApiTests(unittest.TestCase):
    def setUp(self):
        self.s = Stack()
        self.s.activate()
        self.s.kube.nodes = [node_obj("tsanalyzer", True, {"streaminsight.io/multicast": "true"}), node_obj("other", True)]
        self.s.kube.livesources = [cr("ls-b", "B", record="probe", engine="probe", position=2, status={"phase": "Running", "podName": "p-b", "nodeName": "tsanalyzer",
                                                                                                  "restarts": {"count": 1}}),
                                   cr("ls-a", "A", position=1), cr("ls-c", "C", enabled=False, position=3)]
        self.s.sync_kube()
        self.s.feed.on_bridge({"ok": True, "polled_at": self.s.clock()})
        self.s.feed.on_state("ls-a", {"engine_hint": "legacy", "polled_at": self.s.clock(), "status": "running", "name": "A", "enabled": True, "metrics": {"bitrate_bps": 7},
                                      "receiver_pid": 99, "receiver_restarts": 2})
        self.s.feed.on_state("ls-b", {"engine_hint": "probe", "active": True, "shadow": False, "published_at": self.s.clock(), "status": "running", "pod": "p-b", "node": "tsanalyzer",
                                      "pod_uid": "u", "boot": "b", "cr_name": "ls-b", "metrics": {"bitrate_bps": 5, "receiver_lag_ms": 3}, "receiver_restarts": 1})
        ctx = self.s.context()
        self.server = serve_http(0, ctx)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.c = Client(self.server.server_port)
        for i in range(8):
            self.s.sample(node_value("tsanalyzer", self.s.clock() - 100 + 5 * i, i + 1, cpu=95.0 if i < 5 else 10.0, nics=[nic("bond0")],
                                     disks=[disk("Database", 40.0)]))

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.s.close()

    # ------------------------------------------------------------------ legacy /api/health
    def test_api_health_has_the_monolith_keys_in_the_monolith_order(self):
        status, body, headers = self.c.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(list(body), ["at", "hostname", "platform", "version", "deployment", "image", "uptime_s", "service_uptime_s", "cpu", "memory", "swap", "process", "disks", "interfaces",
                                      "storage", "history", "events", "range_s", "server_time_zone", "receivers", "telemetry_window_s", "inputs"])
        # cycle 19: storage, telemetry_window_s; cycle 23 U4a: server_time_zone
        self.assertEqual(body["version"], "9.9.9")
        self.assertEqual(list(body["process"]), ["cpu_percent", "rss_bytes", "threads", "pid", "tree_cpu_percent", "tree_rss_bytes", "tree_processes"])
        self.assertEqual(body["range_s"], 900.0)
        self.assertEqual(headers["X-Served-By"], "health-service")
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("X-SI-Partial", headers)
        self.assertGreaterEqual(len(body["history"]), 1)
        self.assertEqual([e["code"] for e in body["events"]], ["HIGH_CPU_OK", "HIGH_CPU"])                      # newest first
        self.assertEqual(list(body["events"][0]), ["ts", "severity", "source", "code", "message"])
        self.assertEqual([r["id"] for r in body["receivers"]], ["A", "B"])
        self.assertEqual(body["receivers"][0]["restarts"], 2)                                                 # legacy bridge value
        self.assertEqual(body["receivers"][1]["restarts"], 2)                                                 # KV 1 + container restarts 1
        self.assertEqual(body["inputs"]["configured"], 3)
        self.assertEqual(body["inputs"]["enabled"], 2)
        self.assertEqual((body["receivers"][0]["telemetry_drops_recent"], body["receivers"][0]["telemetry_drops_last_at"]), (0, None))   # cycle 19
        self.assertEqual(body["telemetry_window_s"], 600.0)
        self.assertEqual(body["storage"]["state"], "pending")                                                 # no leader scan yet

    def test_range_is_clamped_like_the_monolith_and_garbage_is_a_400(self):
        self.assertEqual(self.c.call("GET", "/api/health?range=10")[1]["range_s"], 300.0)
        self.assertEqual(self.c.call("GET", "/api/health?range=99999999999")[1]["range_s"], 30 * 86400.0)
        status, body, _ = self.c.call("GET", "/api/health?range=abc")
        self.assertEqual(status, 400)
        self.assertIn("error", body)

    def test_alarm_service_down_gives_events_without_alarms_and_the_partial_header(self):
        self.s.alarm_rows = [{"ts": self.s.clock() - 10, "stream_id": "A", "code": "RECEIVER_DROPS", "message": "drops"}]
        _, body, headers = self.c.call("GET", "/api/health")
        self.assertEqual(body["events"][0]["source"], "input A")
        self.assertEqual(body["events"][0]["severity"], "critical")
        self.s.alarm_rows = None
        _, body, headers = self.c.call("GET", "/api/health")
        self.assertEqual(headers["X-SI-Partial"], "alarm-service")
        self.assertEqual([e["code"] for e in body["events"]], ["HIGH_CPU_OK", "HIGH_CPU"])

    def test_postgresql_down_serves_the_latest_report_from_memory(self):
        real = self.s.store.host_series
        self.s.store.host_series = lambda *a, **k: (_ for _ in ()).throw(__import__("psycopg").OperationalError("down"))
        try:
            status, body, headers = self.c.call("GET", "/api/health")
        finally:
            self.s.store.host_series = real
        self.assertEqual(status, 200)
        self.assertEqual((body["history"], body["events"], headers["X-SI-Partial"]), ([], [], "health-db"))
        self.assertIn("cpu", body)
        self.assertEqual(len(body["receivers"]), 2)

    def test_before_the_first_sample_the_body_has_no_cpu_so_the_ui_says_waiting(self):
        self.s.nodes.state.clear()
        status, body, _ = self.c.call("GET", "/api/health")
        self.assertEqual(status, 200)
        self.assertNotIn("cpu", body)
        self.assertEqual(list(body)[-5:], ["range_s", "server_time_zone", "receivers", "telemetry_window_s", "inputs"])
        self.assertNotIn("storage", body)                                                                   # no sample: no report, as legacy

    def test_a_stale_sample_is_still_served(self):
        self.s.clock.t += 600
        self.assertIn("cpu", self.c.call("GET", "/api/health")[1])

    def test_primary_node_selection_and_additive_node_parameter(self):
        self.s.put(node_value("other", T0, 1, cpu=1.0))
        self.assertEqual(self.c.call("GET", "/api/health")[1]["hostname"], "tsanalyzer")           # the multicast node
        self.assertEqual(self.c.call("GET", "/api/health?node=other")[1]["hostname"], "other")
        self.assertEqual(self.c.call("GET", "/api/health?node=nope")[0], 400)

    # ------------------------------------------------------------------ interfaces and status
    def test_interfaces_is_the_ipv4_list_of_the_primary_node(self):
        self.assertEqual(self.c.call("GET", "/api/interfaces")[1], [{"name": "bond0", "address": "203.0.113.28"}])

    def test_status_streams_in_position_order_with_internal_fields_stripped(self):
        status, body, _ = self.c.call("GET", "/api/status")
        self.assertEqual(status, 200)
        # cycle 23 W4 (the monolith's MonitorManager.status) + server_time_zone
        self.assertEqual(list(body), ["streams", "retention_days", "server_time", "server_time_zone", "telemetry_window_s", "error_window_s", "lite"])
        self.assertFalse(body["lite"])
        self.assertEqual(body["error_window_s"], 900.0)
        self.assertEqual([s["id"] for s in body["streams"]], ["A", "B", "C"])
        self.assertEqual(body["retention_days"], 30)
        a, b, c = body["streams"]
        self.assertEqual((a["status"], a["receiver_pid"]), ("running", 99))
        for key in ("pod", "pod_uid", "node", "engine_hint", "published_at", "cr_name", "shadow", "active", "boot"):
            self.assertNotIn(key, b)
        self.assertEqual(c["status"], "disabled")
        self.assertIn("passphrase_set", c)

    def test_status_is_503_before_the_first_cr_list(self):
        self.s.kcache.crs_at = 0.0
        self.assertEqual(self.c.call("GET", "/api/status")[:2], (503, {"error": "live source is unavailable; try again"}))

    # ------------------------------------------------------------------ v1
    def test_v1_health_adds_node_nodes_pod_and_phase(self):
        status, body, _ = self.c.call("GET", "/v1/health")
        self.assertEqual(status, 200)
        self.assertEqual(body["node"], "tsanalyzer")
        self.assertEqual({n["name"] for n in body["nodes"]}, {"tsanalyzer", "other"})
        b = next(r for r in body["receivers"] if r["id"] == "B")
        self.assertEqual((b["pod"], b["node"], b["phase"], b["container_restarts"]), ("p-b", "tsanalyzer", "Running", 1))
        self.assertEqual(body["events"][0]["node"], "tsanalyzer")
        self.assertEqual(body["events"][0]["origin"], "health-service")

    def test_v1_nodes_events_interfaces_status_and_dead_letter(self):
        self.assertEqual({n["name"] for n in self.c.call("GET", "/v1/health/nodes")[1]["items"]}, {"tsanalyzer", "other"})
        detail = self.c.call("GET", "/v1/health/nodes/tsanalyzer")[1]
        self.assertEqual(detail["sample"]["kernel"]["udp"]["RcvbufErrors"], 0)
        self.assertEqual(self.c.call("GET", "/v1/health/nodes/nope")[0], 404)
        self.assertEqual([e["code"] for e in self.c.call("GET", "/v1/health/events?code=HIGH_CPU")[1]["items"]], ["HIGH_CPU"])
        self.assertEqual(self.c.call("GET", "/v1/health/events?limit=0")[0], 400)
        self.assertEqual(self.c.call("GET", "/v1/interfaces?node=tsanalyzer")[1], {"tsanalyzer": [{"name": "bond0", "address": "203.0.113.28"}]})
        items = self.c.call("GET", "/v1/status")[1]["items"]
        b = next(i for i in items if i["id"] == "B")
        self.assertEqual((b["pod"], b["cr_name"], b["kind"], b["phase"]), ("p-b", "ls-b", "probe", "Running"))
        self.s.nodes.on_entry("tsanalyzer", b"junk")
        self.s.runtime.tick()
        dl = self.c.call("GET", "/v1/health/dead-letter")[1]
        self.assertEqual(dl["count"], 1)
        self.assertEqual(dl["items"][0]["head"], "junk")

    def test_settings_get_post_validation_and_effect_without_restart(self):
        status, body, _ = self.c.call("GET", "/v1/health/settings")
        self.assertEqual((body["event_subject"], body["subject"]), ("shadow", "si.v1.health.shadow.event"))
        self.assertEqual(body["rules"], {"rmem_max_low": True, "node_stale": True, "source_unschedulable": False, "service_crash": True})
        status, body, _ = self.c.call("POST", "/v1/health/settings", {"event_subject": "live", "rule_node_stale": False})
        self.assertEqual((status, body["event_subject"], body["subject"], body["rules"]["node_stale"]), (200, "live", "si.v1.health.event", False))
        for bad, text in (({"event_subject": "x"}, 'event_subject must be "shadow" or "live"'), ({"nonsense": 1}, "unknown setting(s) ['nonsense']"),
                          ({"rule_node_stale": "yes"}, "rule_node_stale must be true or false"), ({}, "nothing to change")):
            status, body, _ = self.c.call("POST", "/v1/health/settings", bad)
            self.assertEqual(status, 400, bad)
            self.assertTrue(body["error"].startswith(text[:20]), body)
        self.assertEqual(self.c.call("POST", "/v1/health/settings", b'{"event_subject":"shadow"}', "text/plain")[0], 400)           # JSON-only
        self.assertEqual(self.c.call("POST", "/v1/health/settings", [1])[0], 400)

    # ------------------------------------------------------------------ clean database
    def stub_owners(self):
        o = self.s.owners
        o.routes[("GET", TA, "/v1/analyses/stats")] = (200, {"running": 0})
        o.routes[("DELETE", LEG, "/api/database")] = (200, {"deleted": {"analyses": 1, "alarms": 2, "scte35": 3, "metrics": 4, "pid_metrics": 5, "srt_metrics": 6}})
        for name, url, doc in (("ts", TA, {"analyses": 1}), ("alarm", "http://alarm-service-api.streaminsight-staging.svc", {"alarms": 1}),
                               ("scte", "http://scte35-service-api.streaminsight-staging.svc", {"scte35": 1}),
                               ("metrics", "http://metrics-service-api.streaminsight-staging.svc", {"samples_1s": 1, "pid_1m": 1, "srt_1m": 1})):
            o.routes[("POST", url, "/v1/admin/purge")] = (200, {"deleted": doc})

    def test_delete_api_database_legacy_status_and_texts(self):
        self.stub_owners()
        self.assertEqual(self.c.call("DELETE", "/api/database", {"scope": "all"})[:2], (400, {"error": "type DELETE to confirm database cleanup"}))
        self.assertEqual(self.c.call("DELETE", "/api/database", {"confirmation": "DELETE", "scope": "nope"})[:2], (400, {"error": "scope must be all, analysis or stream"}))
        self.assertEqual(self.c.call("DELETE", "/api/database", {"confirmation": "DELETE", "scope": "stream"})[:2], (400, {"error": "select an input"}))
        status, body, _ = self.c.call("DELETE", "/api/database", {"confirmation": "DELETE", "scope": "all"})
        self.assertEqual((status, body), (200, {"deleted": {"analyses": 2, "alarms": 3, "scte35": 4, "metrics": 5, "pid_metrics": 6, "srt_metrics": 7}}))
        self.assertEqual(self.c.call("DELETE", "/api/other", {})[0], 404)

    def test_v1_clean_adds_run_id_and_owners_and_the_run_is_audited(self):
        self.stub_owners()
        status, body, _ = self.c.call("POST", "/v1/maintenance/clean", {"confirmation": "DELETE", "scope": "all"})
        self.assertEqual(status, 200)
        self.assertEqual([o["name"] for o in body["owners"]], ["legacy-core", "ts-analysis", "alarm-service", "scte35-service", "metrics-service"])
        run = self.c.call("GET", f"/v1/maintenance/runs/{body['run_id']}")[1]
        self.assertEqual((run["scope"], run["status"]), ("all", 200))
        self.assertEqual(len(self.c.call("GET", "/v1/maintenance/runs")[1]["items"]), 1)
        self.assertEqual(self.c.call("GET", "/v1/maintenance/runs/999")[0], 404)

    def test_owner_down_is_a_502_naming_it_and_a_concurrent_clean_is_409(self):
        self.stub_owners()
        self.s.owners.routes[("POST", "http://scte35-service-api.streaminsight-staging.svc", "/v1/admin/purge")] = None
        status, body, _ = self.c.call("DELETE", "/api/database", {"confirmation": "DELETE", "scope": "all"})
        self.assertEqual((status, body["error"]), (502, "scte35-service is unavailable; records were partly deleted, retry"))
        with self.s.store.maintenance():
            status, body, _ = self.c.call("DELETE", "/api/database", {"confirmation": "DELETE", "scope": "all"})
        self.assertEqual((status, body), (409, {"error": "a database cleanup is already running"}))

    # ------------------------------------------------------------------ probes
    def test_healthz_readyz_metrics(self):
        self.assertEqual(self.c.call("GET", "/healthz")[:2], (200, {"status": "ok", "problems": []}))
        self.assertEqual(self.c.call("GET", "/readyz")[0], 200)
        text = self.c.call("GET", "/metrics")[1].decode()
        for needle in ('pg_pool_max{pool="api"} 2', 'pg_pool_max{pool="bg"} 3', "health_samples_total 8", "health_leader 1", 'health_node_sample_age_seconds{node="tsanalyzer"}',
                       "health_outbox_pending"):
            self.assertIn(needle, text)

    def test_draining_fails_readiness_closes_connections_and_still_answers(self):          # D-5
        ctx = self.s.api_ctx
        self.assertNotIn("Connection", self.c.call("GET", "/api/status")[2])
        ctx.draining.set()
        status, doc, headers = self.c.call("GET", "/readyz")
        self.assertEqual((status, doc["status"], doc["problems"]), (503, "unavailable", ["draining"]))
        self.assertEqual(headers.get("Connection"), "close")
        status, _, headers = self.c.call("GET", "/api/status")                                       # new requests during the grace period still succeed
        self.assertEqual((status, headers.get("Connection")), (200, "close"))

    def test_a_request_in_flight_finishes_while_the_server_shuts_down(self):                       # D-5
        ctx = self.s.api_ctx
        entered, result = threading.Event(), []
        orig = ctx.rows

        def slow(include_shadow=False):
            entered.set()
            threading.Event().wait(0.6)
            return orig(include_shadow)
        ctx.rows = slow
        t = threading.Thread(target=lambda: result.append(self.c.call("GET", "/api/status")[0]))
        t.start()
        self.assertTrue(entered.wait(5))
        ctx.draining.set()
        self.server.shutdown()
        self.server.server_close()
        self.assertFalse(ctx.wait_idle(0.05))                                                        # still being handled
        self.assertTrue(ctx.wait_idle(5))
        t.join(5)
        self.assertEqual(result, [200])

    def test_readyz_and_status_do_not_depend_on_postgresql(self):
        def down(*a, **k):
            raise __import__("psycopg").OperationalError("down")
        self.s.store.q = self.s.store.qd = down
        self.assertEqual(self.c.call("GET", "/readyz")[0], 200)
        self.assertEqual(self.c.call("GET", "/api/status")[0], 200)                                  # served from memory without any database
        self.assertEqual(self.c.call("GET", "/api/health")[0], 200)
        self.assertEqual(self.c.call("GET", "/v1/maintenance/runs")[:2], (503, {"error": "database unavailable"}))


if __name__ == "__main__":
    unittest.main()
