"""report-service with stub upstreams (design 11.3): store (claim uniqueness, revisions, limits, retention), the PostgreSQL lease, the
leader-only scheduler and a single send across a leader change, the deliver call shape, an upstream without the new endpoint -> a data
note instead of a failure, unknown time of a removed input dropped, source-history sync, the /api/reports and /v1/reports routes.
Needs RP_TEST_DB_URL."""
from __future__ import annotations

import base64
import json
import shutil
import tempfile
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from report_service.api import make_handler
from report_service.metrics import Metrics
from report_service.run import LeaderLoop
from report_service.service import ClusterReportService, assign_reasons
from streamscope.reporting.store import ConflictError

from .helpers import PG_URL, Stub, config, scratch_store, serve

T0 = 1_794_873_600.0          # 2026-11-17 00:00 UTC (a Tuesday)
DAY = 86400


def upstreams(t0: float = T0) -> dict[str, Stub]:
    """metrics/alarms/scte35/health/notify/sources stubs with one day of data for inputs A (up, one outage) and OLD (removed, unknown)."""
    s = {k: Stub() for k in ("metrics", "alarms", "scte35", "health", "notify", "sources")}
    s["sources"].routes[("GET", "/v1/sources")] = lambda q, b: (200, {"sources": [{"id": "A", "name": "Alpha", "url": "srt://192.0.2.1:9000",
                                                                                    "enabled": True, "expected_bitrate_bps": 5e6}]})
    s["metrics"].routes[("GET", "/v1/reports/sources")] = lambda q, b: (200, {"sources": ["A", "OLD"]})
    s["metrics"].routes[("GET", "/v1/reports/status")] = lambda q, b: (200, {"backfill": {"done": True, "pct": 100.0}, "data_from": t0 - 5 * DAY})

    def states(q, b):
        a, e = float(q["from"]), float(q["to"])
        ivs = {"A": [[a, t0 + 3600, "up", ""], [t0 + 3600, t0 + 3900, "no_signal", ""], [t0 + 3900, e, "up", ""]],
               "OLD": [[a, e, "unknown", ""]]}
        wanted = set((q.get("sources") or "A,OLD").split(","))
        return 200, {"intervals": {k: v for k, v in ivs.items() if k in wanted}, "last_sample": {"A": e - 1, "OLD": a},
                     "coverage": {"data_from": t0 - 5 * DAY, "backfill": {"done": True}, "tail_from": None}}
    s["metrics"].routes[("GET", "/v1/reports/states")] = states
    s["metrics"].routes[("GET", "/v1/reports/aggregates")] = lambda q, b: (200, {"buckets": [
        {"stream_id": "A", "bucket": T0, "up_s": 900.0, "no_signal_s": 0.0, "unknown_s": 0.0, "errored_s": 3.0, "br_n": 900, "br_sum": 4.5e9,
         "br_min": 4e6, "br_max": 6e6, "loss_ts": 2, "cc": 3, "tei": 0, "sync": 0, "socket_drops": 0, "df_max": 4.0, "mlr_max": 0.0,
         "pcr_oj_max": 1.0, "srt_n": 15, "srt_unique": 1000, "srt_lost": 5, "srt_dropped": 1, "srt_retx": 4, "srt_belated": 0,
         "rtt_sum": 300.0, "rtt_n": 15, "rtt_min": 18.0, "rtt_max": 25.0}]})

    def counts(q, b):
        doc = {"rows": [["A", T0, "CC_ERROR", 1, 4], ["A", T0 + 900, "PTS_ERROR", 2, 2]]}
        if q.get("reasons") == "1":
            doc["reasons"] = [[T0 + 3601, "A", "INPUT_RECONNECT", "SRT input lost"]]
        return 200, doc
    s["alarms"].routes[("GET", "/v1/alarms/counts")] = counts
    s["scte35"].routes[("GET", "/v1/scte35/counts")] = lambda q, b: (200, {"rows": [["A", T0, "splice_insert", 3]]})
    s["health"].routes[("GET", "/v1/health/coverage")] = lambda q, b: (200, {
        "events": [{"ts": T0 + 10, "severity": "info", "source": "service", "code": "SERVICE_START", "message": "x", "node": "n"}],
        "host": {"cpu_p95": 30.0, "cpu_max": 40.0, "memory_max": 50.0, "n": 100}, "nodes": []})
    s["notify"].routes[("GET", "/v1/notifications/settings")] = lambda q, b: (200, {
        "timezone": {"effective": "America/New_York"}, "instance_name": "lab", "public_url": "https://si.example",
        "email_destinations": [{"id": "mail0001", "name": "NOC", "enabled": True}]})
    s["notify"].routes[("POST", "/v1/notifications/deliver")] = lambda q, b: (200, {"results": [{"destination": b["destinations"][0], "ok": True,
                                                                                                   "detail": "Accepted"}]})
    return s


@unittest.skipUnless(PG_URL, "RP_TEST_DB_URL is not set")
class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="rp-"))
        self.addCleanup(shutil.rmtree, self.tmp, True)
        self.now = T0 + 2 * DAY
        self.store = scratch_store(clock=lambda: self.now)
        self.addCleanup(self.store.close)
        self.addCleanup(self.store.drop_schema)
        self.stubs = upstreams()
        for stub in self.stubs.values():
            self.addCleanup(stub.close)
        self.cfg = config(str(self.tmp / "files"), **{k: v.url for k, v in self.stubs.items()})
        self.svc = ClusterReportService(self.cfg, self.store, clock=lambda: self.now)
        self.svc.start()
        self.addCleanup(self.svc.stop)


class StoreTests(Base):
    def test_migrate_twice_and_documents(self):
        self.assertEqual((self.store.migrate(), self.store.migrate()), (1, 1))
        doc = self.store.save_doc("sets", {"id": "s1", "name": "x", "inputs": ["A"]}, None, 2)
        self.store.save_doc("sets", {"id": "s1", "name": "y", "inputs": ["A"]}, doc["revision"], 2)
        with self.assertRaises(ConflictError):
            self.store.save_doc("sets", {"id": "s1", "name": "z", "inputs": ["A"]}, doc["revision"], 2)
        self.store.save_doc("sets", {"id": "s2", "name": "x", "inputs": ["A"]}, None, 2)
        with self.assertRaises(ValueError):
            self.store.save_doc("sets", {"id": "s3", "name": "x", "inputs": ["A"]}, None, 2)
        self.assertEqual([d["name"] for d in self.store.docs("sets")], ["y", "x"])
        self.assertTrue(self.store.delete_doc("sets", "s2"))
        self.assertFalse(self.store.delete_doc("sets", "s2"))

    def test_schedule_claim_is_unique(self):
        run = {"id": "a" * 16, "definition_id": "d1", "name": "n", "trigger": "schedule", "period_start": T0, "period_end": T0 + DAY,
               "zone": "UTC", "status": "queued", "created": self.now}
        self.assertTrue(self.store.add_run(run))
        self.assertFalse(self.store.add_run({**run, "id": "b" * 16}))                     # same definition and period: claimed
        self.assertTrue(self.store.add_run({**run, "id": "c" * 16, "trigger": "manual"}))  # send-now is never blocked
        other = scratch_store(owner="pod-b", schema=self.store.schema)
        self.addCleanup(other.close)
        self.assertFalse(other.add_run({**run, "id": "d" * 16}))
        self.assertEqual(self.store.scheduled_periods("d1", 0), {T0})

    def test_stale_runs_and_retention(self):
        run = {"id": "e" * 16, "definition_id": "", "name": "n", "trigger": "ui", "period_start": T0, "period_end": T0 + DAY, "zone": "UTC",
               "status": "running", "created": self.now}
        self.store.add_run(run)
        self.assertEqual(self.store.fail_stale_runs(60), 0)
        self.now += 120
        self.assertEqual(self.store.fail_stale_runs(60), 1)
        self.assertEqual(self.store.run("e" * 16)["status"], "failed")
        self.store.append_history([(T0 - 500 * DAY, "A", "Alpha", True, False, "srt"), (T0 - 499 * DAY, "A", "Alpha 2", True, False, "srt"),
                                   (T0 - 500 * DAY, "B", "Beta", True, False, "udp")])
        out = self.store.prune(T0 - 400 * DAY, self.now + 1)
        self.assertEqual(out, {"runs": 1, "source_history": 1})
        self.assertEqual({k: v["name"] for k, v in self.store.latest_history().items()}, {"A": "Alpha 2", "B": "Beta"})

    def test_lease(self):
        other = scratch_store(owner="pod-b", schema=self.store.schema)
        self.addCleanup(other.close)
        self.assertEqual(self.store.try_lead("pod-a", 0.5), (True, 1))
        self.assertEqual(other.try_lead("pod-b", 0.5), (False, 1))
        self.assertEqual(self.store.try_lead("pod-a", 0.5), (True, 1))                     # renew keeps the epoch
        time.sleep(0.6)
        self.assertEqual(other.try_lead("pod-b", 30), (True, 2))
        self.assertEqual(self.store.try_lead("pod-a", 30), (False, 2))
        other.release_lead("pod-b")
        self.assertEqual(self.store.try_lead("pod-a", 30), (True, 3))


class ServiceTests(Base):
    def definition(self, **kw: Any) -> dict[str, Any]:
        return {"name": "Daily", "scope": {"all": True}, "range": {"preset": "custom", "from": "2026-11-17T00:00", "to": "2026-11-18T00:00"},
                "timezone": "utc", **kw}

    def test_report_composes_the_owners(self):
        rep = self.svc.report(self.svc.resolve({"definition": self.definition()}), self.now)
        self.assertEqual([i["id"] for i in rep["inputs"]], ["A"])                        # OLD: removed, only unknown time -> not listed
        a = rep["inputs"][0]
        self.assertEqual((a["outages"], a["down_s"]), (1, 300.0))
        self.assertEqual(rep["outages"][0]["reason"], "SRT/RIST reconnecting")
        self.assertEqual(rep["alarms"]["by_severity"], {"p1": 4, "p2": 2, "p3": 0, "other": 0})
        self.assertEqual(rep["scte35"]["total"], 3)
        self.assertEqual(rep["transport"][0]["lost"], 5)
        self.assertEqual(rep["monitoring"]["starts"], 1)
        self.assertEqual(rep["meta"]["instance"], "lab")
        self.assertEqual(rep["meta"]["served_by"], "report-service")
        calls = {path for _, path, _, _ in self.stubs["metrics"].calls}
        self.assertEqual(calls, {"/v1/reports/sources", "/v1/reports/states", "/v1/reports/aggregates"})
        states = next(q for _, p, q, _ in self.stubs["metrics"].calls if p == "/v1/reports/states")
        self.assertEqual(float(states["from"]), T0 - DAY)                                 # one day of lead for the outage reasons

    def test_removed_input_with_history_keeps_its_figures(self):
        self.svc.rs.append_history([(T0 - 10 * DAY, "OLD", "Old one", True, False, "udp"), (T0 + 12 * 3600, "OLD", "Old one", False, True, "udp")])
        rep = self.svc.report(self.svc.resolve({"definition": self.definition()}), self.now)
        old = next(i for i in rep["inputs"] if i["id"] == "OLD")
        self.assertEqual(old["unknown_raw_s"], 12 * 3600)                                   # unknown until it was removed, nothing after
        self.assertTrue(old["removed"])

    def test_missing_endpoint_is_a_data_note(self):
        self.stubs["alarms"].routes.clear()
        rep = self.svc.report(self.svc.resolve({"definition": self.definition()}), self.now)
        self.assertEqual(rep["alarms"]["total"], 0)
        self.assertEqual(rep["outages"][0]["reason"], "no packets")
        self.assertTrue(any("not available from alarm-service (HTTP 404" in n for n in rep["meta"]["data_notes"]), rep["meta"]["data_notes"])

    def test_assign_reasons_rule(self):
        ivs = [[100.0, 200.0, "no_signal", ""], [300.0, 400.0, "no_signal", ""], [500.0, 600.0, "up", ""], [700.0, 800.0, "no_signal", ""]]
        assign_reasons(ivs, [[95.0, "A", "INPUT_RECONNECT", "r"], [110.0, "A", "INPUT_FAILED", "boom " * 40], [310.0, "A", "RECEIVER_RESTART", ""]])
        self.assertEqual([iv[3] for iv in ivs], [f"input failed: {('boom ' * 40)[:80]}", "receiver restarted", "", "no packets"])

    def test_sync_sources(self):
        self.assertEqual(self.svc.sync_sources(T0), 1)
        self.assertEqual(self.svc.sync_sources(T0 + 60), 0)
        self.stubs["sources"].routes.clear()                                                 # registry down: never "removed"
        self.svc.up._cache.clear()
        with self.assertRaises(Exception):
            self.svc.sync_sources(T0 + 120)
        self.assertFalse(self.store.latest_history()["A"]["removed"])

    def test_scheduler_runs_in_the_leader_only_and_sends_once(self):
        saved = self.svc.save("definitions", self.definition(range={"preset": "yesterday"},
                                                              schedule={"enabled": True, "freq": "daily", "at": "07:00", "destinations": ["mail0001"],
                                                                        "attach": ["xlsx"]}))
        with self.store.conn() as c:                                                           # enabled three days ago: 3 periods due
            stored = self.store.doc("definitions", saved["id"])
            stored["schedule"]["since"] = self.now - 3 * DAY
            c.execute("UPDATE definitions SET data = %s WHERE id = %s", (json.dumps({k: v for k, v in stored.items()
                                                                                     if k not in ("revision", "created", "updated")}), saved["id"]))
        other_store = scratch_store(owner="pod-b", schema=self.store.schema, clock=lambda: self.now)
        self.addCleanup(other_store.close)
        cfg_b = config(str(self.tmp / "files"), pod="pod-b", **{k: v.url for k, v in self.stubs.items()})
        svc_b = ClusterReportService(cfg_b, other_store, clock=lambda: self.now)
        a = LeaderLoop(self.svc, self.store, self.cfg, Metrics(), clock=lambda: self.now)
        b = LeaderLoop(svc_b, other_store, cfg_b, Metrics(), clock=lambda: self.now)
        a.step()
        b.step()
        self.assertTrue(a.leader)
        self.assertFalse(b.leader)
        delivers = [c for c in self.stubs["notify"].calls if c[1] == "/v1/notifications/deliver"]
        self.assertEqual(len(delivers), 3)
        body = delivers[0][3]
        self.assertEqual(body["destinations"], ["mail0001"])
        self.assertTrue(body["subject"].startswith("[StreamInsight] Daily: "))
        self.assertEqual(sorted(x["filename"].rsplit(".", 1)[1] for x in body["attachments"]), ["xlsx"])
        self.assertEqual(base64.b64decode(body["attachments"][0]["data"])[:2], b"PK")
        runs = [r for r in self.store.runs(50) if r["trigger"] == "schedule"]
        self.assertEqual(sorted(r["status"] for r in runs), ["done"] * 3)
        # leader change: B takes over (A's lease expires) and must not send the same periods again
        with self.store.conn() as c:
            c.execute("UPDATE leader SET until = 0")
        b.last["lease"] = -1e9
        b.step()
        self.assertTrue(b.leader)
        self.assertEqual(len([c for c in self.stubs["notify"].calls if c[1] == "/v1/notifications/deliver"]), 3)
        self.now += DAY                                                                         # the next day: one new period, sent once
        b.last["tick"] = -1e9
        b.step()
        a.last["lease"], a.last["tick"] = -1e9, -1e9
        a.step()
        self.assertFalse(a.leader)
        self.assertEqual(len([c for c in self.stubs["notify"].calls if c[1] == "/v1/notifications/deliver"]), 4)

    def test_delivery_failure_marks_the_run_failed(self):
        self.stubs["notify"].routes[("POST", "/v1/notifications/deliver")] = lambda q, b: (200, {"results": [
            {"destination": "mail0001", "ok": False, "error": "SMTP 550"}]})
        saved = self.svc.save("definitions", self.definition(schedule={"enabled": False, "destinations": ["mail0001"], "attach": ["html"]}))
        out = self.svc.send_now(saved["id"])
        self.assertFalse(out["ok"])
        self.assertEqual(self.store.run(out["run_id"])["error"], "SMTP 550")


class HttpTests(Base):
    def setUp(self):
        super().setUp()
        self.httpd, self.base = serve(make_handler(self.svc, self.store, Metrics("report_"), lambda: [], lambda: {"leader": True}))
        self.addCleanup(self.httpd.shutdown)

    def call(self, method: str, path: str, body: Any = None, ctype: str = "application/json") -> tuple[int, dict[str, str], Any]:
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method, headers={"Content-Type": ctype} if data else {})
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                raw = resp.read()
                return resp.status, dict(resp.headers), json.loads(raw) if resp.headers.get_content_type() == "application/json" else raw
        except urllib.error.HTTPError as exc:
            return exc.code, dict(exc.headers), json.loads(exc.read() or b"{}")

    def test_routes(self):
        status, headers, doc = self.call("GET", "/api/reports/capabilities")
        self.assertEqual(status, 200)
        self.assertEqual(headers["X-Served-By"], "report-service")
        self.assertEqual(doc["timezone"]["effective"], "America/New_York")
        self.assertEqual(doc["destinations"], [{"id": "mail0001", "name": "NOC", "enabled": True}])
        self.assertEqual(self.call("POST", "/api/reports/sets", {"name": "x", "inputs": ["A"]}, ctype="text/plain")[2],
                         {"error": "send report requests as application/json"})
        status, _, saved = self.call("POST", "/v1/reports/sets", {"name": "Set", "inputs": ["A"]})
        self.assertEqual(status, 200)
        self.assertEqual([s["id"] for s in self.call("GET", "/api/reports/sets")[2]["sets"]], [saved["id"]])
        self.assertEqual(self.call("POST", "/api/reports/sets", {"set": {**saved, "name": "New"}, "revision": "stale"})[0], 409)
        self.assertEqual(self.call("DELETE", f"/api/reports/sets/{saved['id']}")[0], 200)
        self.assertEqual(self.call("DELETE", f"/api/reports/sets/{saved['id']}")[0], 404)
        status, _, doc = self.call("POST", "/api/reports/run", {"definition": {"name": "x", "range": {"preset": "custom", "from": "2026-11-17T00:00",
                                                                                                         "to": "2026-11-18T00:00"}, "timezone": "utc"}})
        self.assertEqual(status, 200, doc)
        self.assertEqual(doc["report"]["summary"]["inputs"], 1)
        self.assertIn("view", doc)
        status, _, run = self.call("GET", f"/api/reports/runs/{doc['run_id']}?report=1")
        self.assertEqual(run["report"]["meta"]["name"], "x")
        self.assertEqual(self.call("GET", "/api/reports/inputs")[2]["inputs"][0]["id"], "A")
        self.assertEqual(self.call("GET", "/api/reports/nope")[0], 404)
        self.assertEqual(self.call("GET", "/elsewhere")[0], 404)
        self.assertEqual(self.call("GET", "/v1/reports/status")[2]["leader"], {"leader": True})
        self.assertEqual(self.call("GET", "/healthz")[0], 200)
        self.assertEqual(self.call("GET", "/readyz")[0], 200)
        self.assertIn(b"report_http_requests_total", self.call("GET", "/metrics")[2])


if __name__ == "__main__":
    unittest.main()
