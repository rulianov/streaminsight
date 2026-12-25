"""Live adapters against simulated owners, the DB-down fallback and the /v1 API. Needs MS_TEST_DB_URL."""
from __future__ import annotations

import json
import random
import shutil
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from metrics_service.api import make_context, make_handler
from metrics_service.config import Config
from metrics_service.http_client import HttpClient

from .helpers import PG_URL, load, make_legacy, ops_from_sqlite, scratch_store
from .parity import FakeWorker, Pair, Workers, _serve, get

SECONDS = 2 * 3600
NAMES = {0: "PAT", 256: "Video", 257: "Audio"}


def req(base, path, method="GET", body=None):
    r = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode() if body is not None else None,
                               headers={"Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(r, timeout=30) as resp:
            return resp.status, dict(resp.headers), resp.read()
    except urllib.error.HTTPError as err:
        return err.code, dict(err.headers), err.read()


class FakeProbeGateway(BaseHTTPRequestHandler):
    calls: list[tuple[str, dict]] = []
    live = {"resolution_s": 1, "samples": [], "names": {"0": "PAT"}, "other_pids": []}
    present = True
    srt: tuple[int, dict] = (200, {"available": True, "tool": "ristreceiver"})

    def log_message(self, *a):
        pass

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers.get("Content-Length", "0"))) or b"{}")
        verb = self.path.rsplit("/", 1)[-1]
        type(self).calls.append((verb, body))
        if not type(self).present:
            status, doc = 409, {"error": "source is run by legacy-core"}
        elif verb == "state":
            status, doc = 200, {"id": "P1", "pid_names": {"0": "PAT", "256": "Video"}}
        elif verb == "bitrate_history":
            status, doc = 200, type(self).live
        else:
            status, doc = type(self).srt
        out = json.dumps(doc).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(out)))
        self.end_headers()
        self.wfile.write(out)


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class LiveAndV1(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ms-api-"))
        cls.base = float(int(time.time()) - SECONDS - 5)
        cls.meta = make_legacy(cls.tmp / "legacy.db", cls.base, SECONDS, streams=("A", "B"), srt_stream="SRT1")
        cls.store = scratch_store()
        load(cls.store, ops_from_sqlite(cls.tmp / "legacy.db"))
        cls.end = cls.base + SECONDS
        cls.workers = Workers()                       # the "legacy-core" simulator is R itself
        cls.pair = Pair(cls.tmp / "legacy.db", cls.store, cls.workers)
        r_manager = cls.pair.ref_httpd.RequestHandlerClass.manager
        r_manager.streams = lambda: [{"id": i, "enabled": True, "status": "running", **({"pid_names": NAMES} if i in cls.workers.items else {})}
                                     for i in ("A", "B", "SRT1")] + [{"id": "OFF", "enabled": False}]
        r_manager.status = lambda lite=False: {"streams": r_manager.streams()}     # the service reads live inputs from GET /api/status
        r_manager.store.retention_days = 30
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": cls.pair.ref, "MS_PROBE_URL": "", "MS_STATUS_CACHE_S": "0"})
        cls.p_ctx = make_context(cfg, cls.store)
        cls.p_httpd, cls.p = _serve(make_handler(cls.p_ctx))

    @classmethod
    def tearDownClass(cls):
        cls.p_httpd.shutdown()
        cls.pair.close()
        cls.store.close_pool()
        cls.store.drop_schema()
        shutil.rmtree(cls.tmp, ignore_errors=True)

    def test_live_bitrates_through_the_legacy_adapter_equal_legacy(self):
        t = self.end
        samples = [{"t": t - 40 + i, "ts": 1_000_000 + i, "pids": {256: 900_000, 257: 100_000 + i}} for i in range(41)]
        live = {"resolution_s": 1, "samples": samples, "names": {0: "PAT", 256: "Video", 257: "Audio"}, "other_pids": []}
        self.workers.items["B"] = FakeWorker(live, NAMES)
        try:
            for window in (60, 300, 900):
                path = f"/api/streams/B/bitrates?since={t - window}&until={t}"
                r, p = get(self.pair.ref, path), get(self.p, path)
                self.assertEqual(r, p, path)
                self.assertEqual(json.loads(p[2])["resolution_s"], 1)
            # a stored window with a worker: pid_names come back as ints in the owner's order
            path = f"/api/streams/B/bitrates?since={t - 7000}&until={t - 3700}"
            self.assertEqual(get(self.pair.ref, path), get(self.p, path))
        finally:
            self.workers.items.clear()

    def test_live_junction_after_a_receiver_restart_through_the_adapter_equals_legacy(self):
        """D2: the live history starts mid-window (restart), the stored fill before it has integer t; P reads the live part from legacy-core over HTTP."""
        rng = random.Random(5)
        for k in range(12):
            now = time.time()
            until = now - 60 - rng.random() * 600
            head = round(until - 20 - rng.random() * 30, 3)
            samples = [{"t": round(head + i * 1.0004, 3), "ts": 1_000_000 + i, "pids": {256: 900_000, 257: 100_000 + i}} for i in range(int(until - head) + 1)]
            live = {"resolution_s": 1, "samples": samples, "names": {0: "PAT", 256: "Video", 257: "Audio"}, "other_pids": []}
            self.workers.items["B"] = FakeWorker(live, NAMES)
            try:
                for window in (300, 600, 1800):
                    path = f"/api/streams/B/bitrates?since={until - window}&until={until}"
                    r, p = get(self.pair.ref, path), get(self.p, path)
                    self.assertEqual(r[0], 200)
                    self.assertEqual(r, p, (k, path))
                    stored = [x for x in json.loads(p[2])["samples"] if x.get("stored")]
                    self.assertTrue(all(isinstance(x["t"], int) for x in stored))
            finally:
                self.workers.items.clear()

    def test_stream_without_a_worker_or_disabled_takes_the_stored_branch(self):
        path = f"/api/streams/A/bitrates?since={self.end - 300}&until={self.end}"
        r, p = get(self.pair.ref, path), get(self.p, path)
        self.assertEqual(r, p)
        self.assertGreaterEqual(json.loads(p[2])["resolution_s"], 60)

    def test_srt_relays_the_owners_report_and_errors(self):
        self.workers.items["SRT1"] = FakeWorker({}, NAMES, {"available": True, "connected": True, "tool": "srt-live-transmit", "protocol": "SRT"})
        self.workers.items["A"] = FakeWorker({}, NAMES, ValueError("this input is not an SRT or RIST input"))
        try:
            for path in (f"/api/streams/SRT1/srt?since={self.end - 3600}&until={self.end}", f"/api/streams/A/srt?since={self.end - 900}&until={self.end}"):
                r, p = get(self.pair.ref, path), get(self.p, path)
                self.assertEqual(r, p, path)
            self.assertEqual(get(self.p, f"/api/streams/A/srt?since={self.end - 900}&until={self.end}")[0], 400)
        finally:
            self.workers.items.clear()

    def test_legacy_core_down_means_stored_branch_and_503_for_srt(self):
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "http://127.0.0.1:9", "MS_PROBE_URL": "", "MS_STATUS_CACHE_S": "0"})
        ctx = make_context(cfg, self.store)
        httpd, base = _serve(make_handler(ctx))
        try:
            status, _, body = req(base, f"/api/streams/A/bitrates?since={self.end - 300}&until={self.end}")
            self.assertEqual(status, 200)
            self.assertEqual(list(json.loads(body)["names"]), ["-1"])           # no names from the owner: every PID is "unlisted"
            status, _, body = req(base, f"/api/streams/SRT1/srt?since={self.end - 300}&until={self.end}")
            self.assertEqual(status, 400)           # no worker -> the baseline text
            self.assertEqual(json.loads(body), {"error": "input is not running"})
            self.assertIn("live_adapter_errors_total", ctx.metrics.render())
        finally:
            httpd.shutdown()

    def test_probe_owned_sources_are_answered_by_probe_gateway(self):
        FakeProbeGateway.calls = []
        FakeProbeGateway.present = True
        pg_httpd, pg = _serve(FakeProbeGateway)
        store2 = scratch_store()
        try:
            now = time.time()
            ops = [{"op": "sample", "seq": 1, "source_id": "P1", "origin": 2, "ts": now - 1, "row": {"bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0,
                                                                                                    "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0},
                    "srt": None, "active": True, "boot": "b"}]
            load(store2, ops)
            cfg = Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": pg, "MS_STATUS_CACHE_S": "0"})
            httpd, base = _serve(make_handler(make_context(cfg, store2)))
            try:
                status, _, body = req(base, f"/api/streams/P1/bitrates?since={now - 120}&until={now}")
                doc = json.loads(body)
                self.assertEqual((status, doc["resolution_s"]), (200, 1))
                self.assertIn(("bitrate_history", {"args": {"seconds": int(doc["until"] - doc["since"]) + 2}}), FakeProbeGateway.calls)
                status, _, body = req(base, f"/api/streams/P1/srt?since={now - 900}&until={now}")
                self.assertEqual((status, json.loads(body)["tool"]), (200, "ristreceiver"))
                FakeProbeGateway.srt = (503, {"error": "probe command bus is unavailable; try again"})
                status, _, body = req(base, f"/api/streams/P1/srt?since={now - 900}&until={now}")
                self.assertEqual((status, json.loads(body)["error"]), (503, "probe command bus is unavailable; try again"))
                FakeProbeGateway.present = False
                time.sleep(0.01)
                status, _, body = req(base, f"/api/streams/P1/srt?since={now - 900}&until={now}")
                self.assertEqual(status, 400)               # probe-gateway does not own it: stored branch/no worker
            finally:
                httpd.shutdown()
        finally:
            pg_httpd.shutdown()
            store2.close_pool()
            store2.drop_schema()

    # ------------------------------------------------------------------ DB down
    def _broken_ctx(self, fallback: bool):
        from metrics_service.store import PgStore
        bad = PgStore("postgresql://postgres@127.0.0.1:1/none", "public", connect_timeout=1, pool_size=1)
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": self.pair.ref, "MS_PROBE_URL": "", "MS_LEGACY_FALLBACK": "true" if fallback else "false"})
        return make_context(cfg, bad)

    def test_db_down_falls_back_to_legacy_core(self):
        httpd, base = _serve(make_handler(self._broken_ctx(True)))
        try:
            path = f"/api/streams/A/series?since={self.end - 600}&until={self.end}"
            status, headers, body = req(base, path)
            want = get(self.pair.ref, path)
            self.assertEqual((status, body), (200, want[2]))
            self.assertEqual(headers.get("X-SI-Upstream"), "legacy-core")
            status, headers, body = req(base, "/api/metrics?stream_id=A&limit=1")
            self.assertEqual((status, headers.get("X-SI-Upstream")), (200, "legacy-core"))
            status, _, body = req(base, "/v1/metrics/stats")
            self.assertEqual((status, json.loads(body)), (503, {"error": "database unavailable"}))        # /v1 never falls back
            self.assertEqual(req(base, "/readyz")[0], 503)
            self.assertEqual(req(base, "/healthz")[0], 200)
        finally:
            httpd.shutdown()

    def test_db_down_without_fallback_is_503(self):
        httpd, base = _serve(make_handler(self._broken_ctx(False)))
        try:
            status, _, body = req(base, f"/api/streams/A/series?since={self.end - 600}&until={self.end}")
            self.assertEqual((status, json.loads(body)), (503, {"error": "database unavailable"}))
        finally:
            httpd.shutdown()

    # ------------------------------------------------------------------ /v1
    def test_v1_series(self):
        status, _, body = req(self.p, f"/v1/metrics/sources/A/series?since={self.end - 1800}&until={self.end}&step=30&fields=bitrate_bps,df_ms")
        doc = json.loads(body)
        self.assertEqual((status, doc["source_id"], doc["step_s"], doc["fields"]), (200, "A", 30, ["bitrate_bps", "df_ms"]))
        want = self.pair.ref_store.metric_series("A", self.end - 1800, 30, self.end)
        self.assertEqual(doc["rows"], [[r["t"], r["bitrate_bps"], r["df_ms"]] for r in want])
        for bad, text in ((f"?since={self.end - 1800}&until={self.end}&step=0.5", "step"), (f"?since=0&until={self.end}&step=1", "30 days"),
                          (f"?since={self.end - 99999}&until={self.end}&step=1", "steps"), ("?fields=nope", "unknown field")):
            status, _, body = req(self.p, "/v1/metrics/sources/A/series" + bad)
            self.assertEqual(status, 400, bad)
            self.assertIn(text, json.loads(body)["error"])
        self.assertEqual(req(self.p, "/v1/metrics/sources/NOPE/series")[0], 404)

    def test_v1_stats_and_resync_and_unknown(self):
        status, _, body = req(self.p, "/v1/metrics/stats")
        doc = json.loads(body)
        self.assertEqual(status, 200)
        self.assertGreater(doc["sources"], 2)
        self.assertEqual(doc["ingest"]["status"], "unknown")
        self.assertEqual(req(self.p, "/v1/admin/resync", "POST", {})[0], 202)
        self.assertEqual(self.store.get_meta("resync_requested"), True)
        self.assertEqual(req(self.p, "/v1/nope")[0], 404)
        self.assertEqual(req(self.p, "/v1/admin/nope", "POST", {})[0], 404)
        self.assertEqual(req(self.p, "/nope")[0], 404)

    def test_purge_needs_confirmation_and_deletes_every_tier(self):
        store = scratch_store()
        try:
            load(store, ops_from_sqlite(self.tmp / "legacy.db")[:3000])
            ctx = make_context(Config.from_env({"MS_DB_URL": "x", "MS_LEGACY_URL": "", "MS_PROBE_URL": ""}), store)
            httpd, base = _serve(make_handler(ctx))
            try:
                self.assertEqual(req(base, "/v1/admin/purge", "POST", {"scope": "all"})[0], 400)
                self.assertEqual(req(base, "/v1/admin/purge", "POST", {"scope": "stream", "confirmation": "DELETE"})[0], 400)
                self.assertEqual(req(base, "/v1/admin/purge", "POST", {"scope": "x", "confirmation": "DELETE"})[0], 400)
                status, _, body = req(base, "/v1/admin/purge", "POST", {"scope": "stream", "stream_id": "A", "confirmation": "DELETE"})
                self.assertEqual(status, 200)
                self.assertGreater(json.loads(body)["deleted"]["samples_1s"], 0)
                with store._conn() as c:
                    self.assertEqual(c.execute("SELECT count(*) FROM samples_1s s JOIN sources o USING (source_key) WHERE o.source_id = 'A'").fetchone()[0], 0)
                    self.assertGreater(c.execute("SELECT count(*) FROM samples_1s").fetchone()[0], 0)
                req(base, "/v1/admin/purge", "POST", {"scope": "all", "confirmation": "DELETE"})
                with store._conn() as c:
                    self.assertEqual(c.execute("SELECT count(*) FROM samples_1s").fetchone()[0], 0)
            finally:
                httpd.shutdown()
        finally:
            store.close_pool()
            store.drop_schema()

    def test_health_and_metrics_endpoints(self):
        self.assertEqual(req(self.p, "/healthz")[0], 200)
        self.assertEqual(req(self.p, "/readyz")[0], 200)
        req(self.p, "/api/metrics?limit=1")
        status, headers, body = req(self.p, "/metrics")
        self.assertEqual(status, 200)
        self.assertIn(b"metrics_api_http_requests_total", body)
        self.assertEqual(headers.get("X-Served-By"), "metrics-service")


if __name__ == "__main__":
    unittest.main()
