"""/v1 API (ack, unack, list, stats, admin), the report round trip, the DB-down fallback and the HTTP basics."""
from __future__ import annotations

import io
import json
import time
import unittest
from http.server import BaseHTTPRequestHandler

import openpyxl
import psycopg
import xlrd

from alarm_service import report
from alarm_service.api import make_context, make_handler
from alarm_service.config import Config
from alarm_service.ingest import Delivered, decode
from alarm_service.store import PgStore

from .helpers import http_call, make_store, needs_pg, raised_env, serve


def op(seq, rid, ts, **kw):
    return decode(Delivered("si.v1.alarm.raised", seq, raised_env(rid, ts, **kw)), 0.0)


class LegacyStub:
    def __init__(self):
        self.calls = []
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def do_GET(self):
                outer.calls.append(self.path)
                body = b'[{"from":"legacy"}]'
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

        self.httpd, self.port = serve(H)


@needs_pg
class ApiTest(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        now = time.time()
        self.now = now
        ops = [op(1, 1, now - 100, stream_id="A", code="NO_SIGNAL", priority=1),
               op(2, 2, now - 90, stream_id="A", code="CC", priority=2, pid=256, value=2.5),
               op(3, 3, now - 80, stream_id="B", code="NO_SIGNAL", priority=1),
               op(4, 0, now - 70, stream_id="P", code="PROBE", priority=3, origin="probe")]
        self.store.apply_batch(ops, 4)
        self.stub = LegacyStub()
        cfg = Config.from_env({"AL_DB_URL": "x", "AL_LEGACY_URL": f"http://127.0.0.1:{self.stub.port}", "AL_NATS_URL": ""})
        self.ctx = make_context(cfg, self.store)
        self.httpd, self.port = serve(make_handler(self.ctx))

    def tearDown(self):
        for h in (self.httpd, self.stub.httpd):
            h.shutdown()
            h.server_close()
        self.store.drop()

    def call(self, method, path, body=None, **kw):
        status, headers, payload = http_call(self.port, method, path, body, **kw)
        return status, headers, (json.loads(payload) if payload[:1] in (b"{", b"[") else payload)

    @property
    def win(self):
        return f"since={self.now - 1000}&until={self.now + 10}"

    # ------------------------------------------------------------------ basics
    def test_health_ready_metrics_and_served_by(self):
        s, h, b = self.call("GET", "/healthz")
        self.assertEqual((s, b, h["x-served-by"]), (200, {"status": "ok"}, "alarm-service"))
        self.assertEqual(self.call("GET", "/readyz")[:1], (200,))
        self.call("GET", "/api/alarms/facets")
        s, _, text = self.call("GET", "/metrics")
        self.assertEqual(s, 200)
        self.assertIn(b"alarms_api_http_requests_total", text)

    def test_oversized_body_is_rejected(self):
        s, _, b = self.call("POST", "/v1/alarms/ack", raw=b"x", headers={"Content-Length": str(2 << 20)})
        self.assertEqual(s, 400)

    # ------------------------------------------------------------------ /v1 reads
    def test_v1_list_shape_filters_and_paging(self):
        s, _, b = self.call("GET", f"/v1/alarms?{self.win}&limit=2")
        self.assertEqual(s, 200)
        self.assertEqual([i["id"] for i in b["items"]], [1000000000, 3])          # newest first; the probe row has a native id
        self.assertEqual(list(b["items"][1]), ["id", "ts", "stream_id", "priority", "code", "message", "pid", "value", "acknowledged", "origin", "group", "tr"])
        self.assertEqual(b["next_before_id"], 3)
        s, _, b2 = self.call("GET", f"/v1/alarms?{self.win}&limit=2&before_id=3")
        self.assertEqual([i["id"] for i in b2["items"]], [2, 1])
        s, _, b3 = self.call("GET", f"/v1/alarms?{self.win}&origin=probe")
        self.assertEqual(len(b3["items"]), 1)
        self.assertIsNone(b3["next_before_id"])

    def test_v1_list_validation(self):
        for q in ("acknowledged=2", "origin=x", "limit=-1", "before_id=x", "limit=x"):
            self.assertEqual(self.call("GET", f"/v1/alarms?{self.win}&{q}")[0], 400, q)

    def test_v1_summary_timeline_facets_use_the_legacy_shapes(self):
        s, _, summary = self.call("GET", f"/v1/alarms/summary?{self.win}")
        self.assertEqual(sorted(summary), ["rows", "since", "until"])
        s, _, tl = self.call("GET", f"/v1/alarms/timeline?{self.win}")
        self.assertEqual(sorted(tl), ["bucket_s", "rows", "since", "until"])
        s, _, facets = self.call("GET", "/v1/alarms/facets")
        self.assertEqual(sorted(facets), ["codes", "p1_last_hour", "pids", "streams"])

    def test_stats(self):
        self.store.set_meta("ingest_status", json.dumps({"stream_last_seq": 9, "ingest_lag_messages": 0, "ingest_lag_s": 0.2,
                                                          "updated": time.time(), "mismatched_blocks": 0}))
        self.store.set_meta("window_start_ts", "123.5")
        s, _, b = self.call("GET", "/v1/alarms/stats")
        self.assertEqual((s, b["rows"], b["legacy_rows"], b["window_start_ts"], b["last_seq"], b["stream_last_seq"], b["ingest_lag_s"],
                          b["ingest_status_stale"], b["mismatched_blocks"]), (200, 4, 3, 123.5, 4, 9, 0.2, False, 0))

    # ------------------------------------------------------------------ ack
    def acked(self):
        return {i["id"]: i["acknowledged"] for i in self.call("GET", f"/api/alarms/list?{self.win}")[2]}

    def test_ack_by_ids_then_unack(self):
        s, _, b = self.call("POST", "/v1/alarms/ack", {"ids": [1, 2, 424242], "by": "ann"})
        self.assertEqual((s, b), (200, {"acknowledged": 2}))
        self.assertEqual(self.acked(), {1: 1, 2: 1, 3: 0, 1000000000: 0})
        s, _, b = self.call("POST", "/v1/alarms/unack", {"ids": [1]})
        self.assertEqual((s, b), (200, {"unacknowledged": 1}))
        self.assertEqual(self.acked()[1], 0)

    def test_bulk_ack_requires_until_and_never_touches_later_alarms(self):
        s, _, b = self.call("POST", "/v1/alarms/ack", {"filter": {"code": "NO_SIGNAL"}})
        self.assertEqual(s, 400)
        self.assertIn("until", b["error"])
        s, _, b = self.call("POST", "/v1/alarms/ack", {"filter": {"code": "NO_SIGNAL", "since": self.now - 1000}, "until": self.now - 95})
        self.assertEqual((s, b), (200, {"acknowledged": 1}))          # only alarm 1 (ts now-100) is before the click
        self.assertEqual(self.acked()[3], 0)

    def test_ack_body_validation(self):
        bad = [{}, {"ids": []}, {"ids": [0]}, {"ids": ["1"]}, {"ids": [True]}, {"ids": [1], "filter": {}, "until": 1}, {"ids": [1], "by": 5},
               {"filter": {"nope": 1}, "until": 1}, {"filter": [], "until": 1}, {"filter": {}, "until": "x"}, {"ids": list(range(1, 10002))}]
        for body in bad:
            self.assertEqual(self.call("POST", "/v1/alarms/ack", body)[0], 400, body if len(str(body)) < 80 else "big")
        self.assertEqual(self.call("POST", "/v1/alarms/ack", raw=b"[1]")[0], 400)

    def test_acked_events_go_to_the_outbox(self):
        self.call("POST", "/v1/alarms/ack", {"ids": [1], "by": "ann"})
        self.assertEqual(self.store.outbox_count(), 1)

    # ------------------------------------------------------------------ admin
    def test_admin_resync_sets_the_flag_the_ingest_polls(self):
        s, _, b = self.call("POST", "/v1/admin/resync", {})
        self.assertEqual((s, b), (202, {"requested": True}))
        self.assertTrue(self.store.get_meta("resync_requested"))

    def test_admin_purge_deletes_native_rows_only(self):
        self.assertEqual(self.call("POST", "/v1/admin/purge", {"scope": "all"})[0], 400)                        # confirmation missing
        self.assertEqual(self.call("POST", "/v1/admin/purge", {"scope": "x", "confirmation": "DELETE"})[0], 400)
        self.assertEqual(self.call("POST", "/v1/admin/purge", {"scope": "stream", "confirmation": "DELETE"})[0], 400)
        s, _, b = self.call("POST", "/v1/admin/purge", {"scope": "all", "confirmation": "DELETE"})
        self.assertEqual((s, b["deleted"]), (200, {"alarms": 1}))
        self.assertEqual(self.store.stats()["legacy_rows"], 3)

    def test_unknown_post_and_delete_are_404_json(self):
        for method, path in (("POST", "/api/alarms/ack"), ("POST", "/api/alarms"), ("DELETE", "/v1/alarms/ack"), ("DELETE", "/api/alarms")):
            self.assertEqual(self.call(method, path, {})[:1], (404,), path)

    # ------------------------------------------------------------------ report
    def test_report_csv_xlsx_xls_round_trip(self):
        n = len(self.call("GET", f"/v1/alarms?{self.win}")[2]["items"])
        s, h, body = self.call("GET", f"/v1/alarms/report?{self.win}&format=csv")
        self.assertEqual((s, h["content-type"]), (200, "text/csv; charset=utf-8"))
        self.assertRegex(h["content-disposition"], r'attachment; filename="streaminsight-alarms-\d{8}T\d{6}Z-\d{8}T\d{6}Z\.csv"')
        lines = body.decode().strip().split("\n")
        self.assertEqual(lines[0], '"time","priority","input","alarm","pid","message","value"')
        self.assertEqual(len(lines) - 1, n)
        self.assertRegex(lines[1], r'^"\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{3}Z","(P[123]|Other)"')
        s, h, body = self.call("GET", f"/v1/alarms/report?{self.win}&format=xlsx")
        wb = openpyxl.load_workbook(io.BytesIO(body))
        self.assertEqual(wb.sheetnames, ["Alarms", "Summary"])
        self.assertEqual(wb["Alarms"].max_row - 1, n)
        self.assertEqual([c.value for c in wb["Alarms"][1]], report.HEADER)
        self.assertEqual(wb["Alarms"].freeze_panes, "A2")
        self.assertEqual([c.value for c in wb["Summary"][1]], report.SUMMARY_HEADER)
        s, h, body = self.call("GET", f"/v1/alarms/report?{self.win}&format=xls")
        book = xlrd.open_workbook(file_contents=body)
        self.assertEqual(book.sheet_names(), ["Alarms", "Summary"])
        self.assertEqual(book.sheet_by_name("Alarms").nrows - 1, n)

    def test_report_row_limits(self):
        alarms = [{"ts": 1.0, "priority": 1, "stream_id": "S", "code": "C", "pid": None, "message": "m", "value": None}] * (report.XLS_MAX_ROWS)
        with self.assertRaises(report.TooManyRows) as ctx:
            report.build("xls", alarms, [])
        self.assertIn("use xlsx", str(ctx.exception))
        report.build("csv", alarms, [])                                   # csv and xlsx allow more
        self.assertEqual(self.call("GET", f"/v1/alarms/report?{self.win}&format=pdf")[0], 400)

    def test_report_iso_time_matches_the_ui_csv(self):
        self.assertEqual(report.iso(0.0), "1970-01-01T00:00:00.000Z")
        self.assertEqual(report.iso(1700000000.5), "2023-11-14T22:13:20.500Z")

    # ------------------------------------------------------------------ DB-down fallback
    def break_db(self):
        self.ctx.store = PgStore("postgresql://nobody@127.0.0.1:1/none", connect_timeout=1)
        self.ctx.manager.store = self.ctx.store

    def test_db_down_forwards_legacy_paths_to_legacy_core(self):
        self.break_db()
        s, h, b = self.call("GET", f"/api/alarms/list?{self.win}")
        self.assertEqual((s, b, h["x-si-upstream"], h["x-served-by"]), (200, [{"from": "legacy"}], "legacy-core", "alarm-service"))
        self.assertEqual(self.stub.calls, [f"/api/alarms/list?{self.win}"])
        self.assertEqual(self.call("GET", "/api/alarms/facets")[0], 200)
        self.assertEqual(self.call("GET", "/api/alarms")[0], 200)

    def test_db_down_v1_and_without_fallback_is_503(self):
        self.break_db()
        s, _, b = self.call("GET", f"/v1/alarms?{self.win}")
        self.assertEqual((s, b), (503, {"error": "database unavailable"}))
        self.ctx.fallback = False
        s, _, b = self.call("GET", f"/api/alarms/list?{self.win}")
        self.assertEqual((s, b), (503, {"error": "database unavailable"}))
        self.assertEqual(self.call("GET", "/readyz")[0], 503)
        self.assertEqual(self.call("GET", "/healthz")[0], 200)              # liveness never depends on the database

    def test_db_down_and_legacy_down_is_503(self):
        self.break_db()
        self.stub.httpd.shutdown()
        self.stub.httpd.server_close()
        s, _, b = self.call("GET", f"/api/alarms/list?{self.win}")
        self.assertEqual((s, b), (503, {"error": "database unavailable"}))
        self.stub.httpd = self.httpd                                       # keep tearDown happy


if __name__ == "__main__":
    unittest.main()
