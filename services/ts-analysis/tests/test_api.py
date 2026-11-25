"""Merge with legacy-core, forwarding for IDs below the base, degraded modes, the DELETE fan-out and the /v1 subset.
legacy-core is a stub HTTP server."""
from __future__ import annotations

import json
import socket
import tempfile
import threading
import time
import unittest
from http.server import BaseHTTPRequestHandler
from pathlib import Path

from ts_analysis.adapters import MetaCache
from ts_analysis.api import IN_USE_REASON, make_context, make_handler
from ts_analysis.config import Config

from .helpers import http, make_store, serve, store_kinds
from .ts_fixture import write_ts


class LegacyStub:
    """Records requests; answers from `self.routes[(method, path)] -> (status, headers, body)`."""

    def __init__(self):
        self.calls = []
        self.request_headers = []
        self.routes = {}
        outer = self

        class H(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def log_message(self, *a):
                pass

            def _do(self):
                length = int(self.headers.get("Content-Length", "0"))
                body = self.rfile.read(length) if length else b""
                outer.calls.append((self.command, self.path, body))
                outer.request_headers.append(dict(self.headers))
                key = (self.command, self.path.split("?")[0])
                status, headers, payload = outer.routes.get(key, (404, {}, b'{"error":"not found"}'))
                self.send_response(status)
                self.send_header("Content-Type", headers.get("Content-Type", "application/json"))
                self.send_header("Content-Length", str(len(payload)))
                for k, v in headers.items():
                    if k != "Content-Type":
                        self.send_header(k, v)
                self.end_headers()
                if self.command != "HEAD":
                    self.wfile.write(payload)

            do_GET = do_DELETE = do_POST = do_HEAD = _do

        self.httpd, self.port = serve(H)

    @property
    def url(self):
        return f"http://127.0.0.1:{self.port}"


def closed_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


LEG_ROWS = [{"id": 29, "ts": 900.0, "path": "/p/old.ts", "status": "complete", "error": None, "capture": None},
            {"id": 28, "ts": 100.0, "path": "/p/older.ts", "status": "failed", "error": "x", "capture": None}]


class ApiBase:
    kind = ""
    legacy_url = None          # None: stub

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="ta-api-")).resolve()
        (self.tmp / "captures").mkdir()
        self.ts = write_ts(self.tmp / "captures" / "a.ts")
        self.stub = LegacyStub()
        self.stub.routes[("GET", "/api/analyses")] = (200, {}, json.dumps(LEG_ROWS, separators=(",", ":")).encode())
        self.store = make_store(self.kind)
        self.store.migrate()
        self.start(self.stub.url)

    def start(self, legacy_url, store=None):
        env = {"TA_DB_URL": "x", "TA_LEGACY_URL": legacy_url, "TA_MEDIA_ROOTS": json.dumps([str(self.tmp / "captures")]),
               "TA_PQ_DIR": str(self.tmp / "pq"), "TA_CACHE_DIR": str(self.tmp / "cache")}
        self.cfg = Config.from_env(env)
        self.meta = MetaCache("x", fetch=lambda: {str(self.ts): {"title": "T"}})
        self.ctx = make_context(self.cfg, store or self.store, self.meta)
        self.httpd, self.port = serve(make_handler(self.ctx))

    def tearDown(self):
        self.httpd.shutdown(); self.httpd.server_close()
        self.stub.httpd.shutdown(); self.stub.httpd.server_close()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def req(self, method, path, body=None, **kw):
        return http(self.port, method, path, body, **kw)

    def j(self, method, path, body=None):
        s, h, b = self.req(method, path, body)
        return s, json.loads(b), h

    def finish(self, i, result=None):
        job = self.store.claim("pod")
        self.assertEqual(job["id"], i)
        self.store.complete(i, "pod", json.dumps(result) if result is not None else None, [])


class MergeTests(ApiBase):
    def test_empty_own_table_gives_legacy_bytes(self):
        raw = self.stub.routes[("GET", "/api/analyses")][2]
        s, h, b = self.req("GET", "/api/analyses?limit=200")
        self.assertEqual((s, b), (200, raw))
        self.assertEqual(self.stub.calls[-1][1], "/api/analyses?limit=200")           # original query string forwarded
        self.assertEqual(h["x-served-by"], "ts-analysis")
        self.assertNotIn("x-si-partial", h)

    def test_merge_sorted_by_ts_and_truncated(self):
        a = self.store.create(str(self.ts), ts=500.0)
        b = self.store.create(str(self.ts), ts=1000.0)
        s, rows, _ = self.j("GET", "/api/analyses")
        self.assertEqual([r["id"] for r in rows], [b, 29, a, 28])
        self.assertEqual(rows[0]["capture"], {"title": "T"})
        self.assertEqual(rows[0]["progress"], 0.0)                                      # queued shown as running
        self.assertEqual(rows[1], LEG_ROWS[0])                                          # legacy rows as returned
        _, rows, _ = self.j("GET", "/api/analyses?limit=2")
        self.assertEqual([r["id"] for r in rows], [b, 29])
        self.assertEqual(self.store.rows(None, 0), [])          # limit=0 on the legacy side is legacy's own answer

    def test_equal_ts_puts_the_higher_id_first(self):
        a = self.store.create(str(self.ts), ts=900.0)
        _, rows, _ = self.j("GET", "/api/analyses")
        self.assertEqual([r["id"] for r in rows][:2], [a, 29])

    def test_bad_query_is_a_400_before_legacy_is_asked(self):
        n = len(self.stub.calls)
        s, body, _ = self.j("GET", "/api/analyses?limit=x")
        self.assertEqual((s, body), (400, {"error": "invalid literal for int() with base 10: 'x'"}))
        self.assertEqual(len(self.stub.calls), n)

    def test_legacy_unreachable_gives_own_rows_and_partial_header(self):
        self.httpd.shutdown(); self.httpd.server_close()
        self.start(f"http://127.0.0.1:{closed_port()}")
        a = self.store.create(str(self.ts), ts=500.0)
        s, rows, h = self.j("GET", "/api/analyses")
        self.assertEqual((s, [r["id"] for r in rows], h["x-si-partial"]), (200, [a], "legacy-core"))

    def test_legacy_error_status_counts_as_unreachable(self):
        self.stub.routes[("GET", "/api/analyses")] = (500, {}, b"{}")
        s, rows, h = self.j("GET", "/api/analyses")
        self.assertEqual((s, rows, h["x-si-partial"]), (200, [], "legacy-core"))

    def test_both_unreachable_is_503(self):
        class Down:
            def rows(self, *a): import psycopg; raise psycopg.OperationalError("down")
            get = ping = active_count = create = rows
        self.httpd.shutdown(); self.httpd.server_close()
        self.start(f"http://127.0.0.1:{closed_port()}", Down())
        s, body, _ = self.j("GET", "/api/analyses")
        self.assertEqual((s, body), (503, {"error": "database unavailable"}))

    def test_database_down_gives_legacy_rows_and_partial_header(self):
        class Down:
            def rows(self, *a): import psycopg; raise psycopg.OperationalError("down")
            get = ping = active_count = create = rows
        self.httpd.shutdown(); self.httpd.server_close()
        self.start(self.stub.url, Down())
        s, rows, h = self.j("GET", "/api/analyses")
        self.assertEqual((s, rows, h["x-si-partial"]), (200, LEG_ROWS, "ts-analysis"))
        s, body, _ = self.j("POST", "/api/analyze", {"path": str(self.ts)})
        self.assertEqual((s, body), (503, {"error": "database unavailable"}))
        self.assertEqual(self.req("GET", "/readyz")[0], 503)
        self.assertEqual(self.req("GET", "/healthz")[0], 200)

    def test_no_legacy_url_disables_merge_and_forwarding(self):
        self.httpd.shutdown(); self.httpd.server_close()
        self.start("")
        a = self.store.create(str(self.ts))
        calls = len(self.stub.calls)
        _, rows, _ = self.j("GET", "/api/analyses")
        self.assertEqual([r["id"] for r in rows], [a])
        self.assertEqual(self.j("GET", "/api/analysis/5")[:2], (404, {"error": "not found"}))
        self.assertEqual(len(self.stub.calls), calls)


class GzipTests(ApiBase):
    """1.3.1: JSON answers go through the monolith's _send_json_bytes (cycle 23): gzip over GZIP_MIN_BYTES when accepted."""
    GZ = {"Accept-Encoding": "gzip"}

    def big_legacy(self):
        rows = [{**LEG_ROWS[0], "id": 100 + n, "path": f"/p/{'x' * 40}{n}.ts"} for n in range(200)]
        raw = json.dumps(rows, separators=(",", ":")).encode()
        self.stub.routes[("GET", "/api/analyses")] = (200, {}, raw)
        return raw

    def test_legacy_bytes_are_gzipped_like_the_monolith(self):
        import gzip
        from streamscope.app import GZIP_MIN_BYTES
        raw = self.big_legacy()
        self.assertGreater(len(raw), GZIP_MIN_BYTES)
        s, h, b = self.req("GET", "/api/analyses", headers=self.GZ)
        self.assertEqual((s, h["content-encoding"], h["vary"], h["cache-control"]), (200, "gzip", "Accept-Encoding", "no-store"))
        self.assertEqual(gzip.decompress(b), raw)
        s, h, b = self.req("GET", "/api/analyses")                                          # not accepted: plain, Vary kept
        self.assertEqual((s, b, h.get("content-encoding"), h["vary"]), (200, raw, None, "Accept-Encoding"))
        self.assertNotIn("accept-encoding", {k.lower() for k in self.stub.request_headers[-1]})  # the merge reads plain JSON

    def test_merged_and_partial_lists_are_gzipped(self):
        import gzip
        self.big_legacy()
        self.store.create(str(self.ts), ts=5000.0)
        s, h, b = self.req("GET", "/api/analyses", headers=self.GZ)
        self.assertEqual((s, h["content-encoding"], len(json.loads(gzip.decompress(b)))), (200, "gzip", 201))
        self.stub.httpd.shutdown(); self.stub.httpd.server_close()
        rows = [self.store.create(str(self.ts), ts=6000.0 + n) for n in range(60)]
        s, h, b = self.req("GET", "/api/analyses", headers=self.GZ)
        self.assertEqual((s, h["x-si-partial"], h["content-encoding"]), (200, "legacy-core", "gzip"))
        self.assertEqual(len(json.loads(gzip.decompress(b))), len(rows) + 1)
        self.stub = LegacyStub()                                                            # for tearDown

    def test_small_answers_stay_plain(self):
        s, h, b = self.req("GET", "/api/analyses", headers=self.GZ)
        self.assertEqual((s, h.get("content-encoding"), h.get("vary")), (200, None, None))
        self.assertEqual(json.loads(b), LEG_ROWS)

    def test_forward_passes_accept_encoding_and_relays_the_encoding(self):
        import gzip
        payload = gzip.compress(b'{"id":29}')
        self.stub.routes[("GET", "/api/analysis/29")] = (200, {"Content-Encoding": "gzip", "Vary": "Accept-Encoding"}, payload)
        s, h, b = self.req("GET", "/api/analysis/29", headers=self.GZ)
        self.assertEqual(self.stub.request_headers[-1].get("Accept-Encoding"), "gzip")
        self.assertEqual((s, h["content-encoding"], h["vary"], b), (200, "gzip", "Accept-Encoding", payload))
        self.req("GET", "/api/analysis/29")
        self.assertNotIn("Accept-Encoding", self.stub.request_headers[-1])


class ForwardTests(ApiBase):
    def test_detail_below_base_is_forwarded_verbatim(self):
        self.stub.routes[("GET", "/api/analysis/29")] = (200, {"Cache-Control": "no-store"}, b'{"id":29,"result":{"b":1,"a":2}}')
        s, h, b = self.req("GET", "/api/analysis/29")
        self.assertEqual((s, b), (200, b'{"id":29,"result":{"b":1,"a":2}}'))
        self.assertEqual((h["x-si-upstream"], h["x-served-by"], h["cache-control"]), ("legacy-core", "ts-analysis", "no-store"))
        s, _, b = self.req("GET", "/api/analysis/7")                                      # legacy 404 relayed
        self.assertEqual((s, b), (404, b'{"error":"not found"}'))

    def test_head_below_base_relays_the_advertised_length(self):
        # cycle 6 tester finding: HEAD to a forwarded id answered Content-Length 0 (no body is read for HEAD); legacy sends the real size
        payload = b'{"id":29,"result":{"b":1,"a":2}}'
        self.stub.routes[("HEAD", "/api/analysis/29")] = (200, {"Cache-Control": "no-store"}, payload)
        s, h, b = self.req("HEAD", "/api/analysis/29")
        self.assertEqual((s, b, h["content-length"], h["x-si-upstream"], h["cache-control"]), (200, b"", str(len(payload)), "legacy-core", "no-store"))

    def test_psi_below_base_is_forwarded_with_query_and_disposition(self):
        self.stub.routes[("GET", "/api/analysis/29/psi.xml")] = (
            200, {"Content-Type": "application/xml", "Content-Disposition": 'attachment; filename="x.xml"'}, b"<xml/>")
        s, h, b = self.req("GET", "/api/analysis/29/psi.xml?mode=generic&pid=0")
        self.assertEqual((s, b, h["content-type"], h["content-disposition"]), (200, b"<xml/>", "application/xml", 'attachment; filename="x.xml"'))
        self.assertEqual(self.stub.calls[-1][:2], ("GET", "/api/analysis/29/psi.xml?mode=generic&pid=0"))

    def test_ids_at_or_above_the_base_are_local(self):
        i = self.store.create(str(self.ts))
        self.assertEqual(i, 1_000_000)
        calls = len(self.stub.calls)
        s, item, _ = self.j("GET", f"/api/analysis/{i}")
        self.assertEqual((s, item["id"], item["status"], item["result"], item["capture"]), (200, i, "running", None, {"title": "T"}))
        self.assertEqual(self.j("GET", f"/api/analysis/{i + 5}")[:2], (404, {"error": "not found"}))
        self.assertEqual(len(self.stub.calls), calls)

    def test_legacy_connection_failure_is_a_502(self):
        self.httpd.shutdown(); self.httpd.server_close()
        self.start(f"http://127.0.0.1:{closed_port()}")
        s, body, _ = self.j("GET", "/api/analysis/29")
        self.assertEqual((s, body), (502, {"error": "legacy-core unavailable"}))

    def test_psi_of_a_local_report_runs_in_the_service(self):
        from streamscope.analyzer import analyze_file
        i = self.store.create(str(self.ts))
        self.store.claim("pod"); self.store.complete(i, "pod", json.dumps(analyze_file(self.ts)), [])
        s, h, b = self.req("GET", f"/api/analysis/{i}/psi.xml?mode=generic")
        self.assertEqual(s, 200)
        self.assertIn("a_psi_generic.xml", h["content-disposition"])
        self.assertNotIn("x-si-upstream", h)
        self.assertTrue(b.startswith(b"<?xml"))


class SubmitTests(ApiBase):
    def test_post_analyze_inserts_a_queued_row_with_the_legacy_shape(self):
        s, body, h = self.j("POST", "/api/analyze", {"path": str(self.ts)})
        self.assertEqual((s, list(body)), (202, ["analysis_id"]))
        row = self.store.get(body["analysis_id"])
        self.assertEqual((row["path"], self.store.status_of(body["analysis_id"])), (str(self.ts), "queued"))
        self.assertGreaterEqual(body["analysis_id"], 1_000_000)

    def test_post_analyze_resolves_the_path_like_legacy(self):
        link = self.tmp / "captures" / "link.ts"
        link.symlink_to(self.ts)
        _, body, _ = self.j("POST", "/api/analyze", {"path": str(link)})
        self.assertEqual(self.store.get(body["analysis_id"])["path"], str(self.ts))
        for payload, err in (({}, "'path'"), ({"path": "/etc/passwd"}, "path is outside the configured media directories"),
                             ({"path": str(self.tmp / "captures" / "nope.ts")}, "file does not exist")):
            self.assertEqual(self.j("POST", "/api/analyze", payload)[:2], (400, {"error": err}))

    def test_post_analyze_accepts_pq_video_files_like_the_monolith(self):
        """Monolith 0.16 resolve_media: video files in <pq_dir>/references|outputs|inbox are media too (1.3.0 answered "'database'")."""
        from streamscope.monitor import MonitorManager
        pq = self.tmp / "pq"
        for folder in ("references", "outputs", "inbox", "other"):
            (pq / folder).mkdir(parents=True)
        ok = [write_ts(pq / f / "clip.ts") for f in ("references", "outputs", "inbox")]
        (pq / "references" / "clip.mxf").write_bytes(b"x")
        bad = [pq / "other" / "clip.ts", pq / "references" / "notes.txt"]
        for path in bad:
            path.write_bytes(b"x")
        # the monolith's own answer: the unmodified resolve_media on a manager whose pq_dir is <dirname(database)>/pq
        legacy = type("M", (), {"media_roots": [(self.tmp / "captures").resolve()], "cache_dir": self.tmp / "cache",
                                "settings": {"database": str(self.tmp / "streamscope.db")}})()
        for path in ok:
            s, body, _ = self.j("POST", "/api/analyze", {"path": str(path)})
            self.assertEqual(s, 202, path)
            self.assertEqual(self.store.get(body["analysis_id"])["path"], str(MonitorManager.resolve_media(legacy, path)))
        for path in bad:
            with self.assertRaises(ValueError) as cm:
                MonitorManager.resolve_media(legacy, path)
            self.assertEqual(str(cm.exception), "path is outside the configured media directories")
            self.assertEqual(self.j("POST", "/api/analyze", {"path": str(path)})[:2], (400, {"error": str(cm.exception)}))

    def test_post_analyze_recognises_ts_by_content(self):
        """Cycle 27: TS is decided by content, not by extension; non-TS content is a 400 with the monolith's text, nothing queued."""
        from ts_analysis.api import NOT_TS_REASON
        self.assertEqual(NOT_TS_REASON, "Transport analysis needs an MPEG-TS file (a transport stream with 188- or 192-byte packets, "
                                        "whatever the file extension)")
        pq = self.tmp / "pq"
        (pq / "references").mkdir(parents=True)
        (pq / "outputs").mkdir(parents=True)
        refused = []
        for folder, name in (("references", "fake.ts"), ("outputs", "clip.mp4"), ("references", "clip.mxf")):
            (pq / folder / name).write_bytes(b"\x00\x00\x00\x18ftypisom" + b"\x00" * 4000)     # mp4/mxf-like content, even when named .ts
            refused.append(pq / folder / name)
        before = self.store.active_count()
        for path in refused:
            for route in ("/api/analyze", "/v1/analyses"):
                self.assertEqual(self.j("POST", route, {"path": str(path)})[:2], (400, {"error": NOT_TS_REASON}), (route, path))
        self.assertEqual(self.store.active_count(), before)
        # odd extensions: whatever resolve_media accepts (media roots take any name; pq/ takes video extensions) is judged by content
        for path in (self.tmp / "captures" / "stream.bin", self.tmp / "captures" / "noext", pq / "references" / "clip.mp4",
                     pq / "outputs" / "CLIP.TS"):
            s, body, _ = self.j("POST", "/api/analyze", {"path": str(write_ts(path))})
            self.assertEqual(s, 202, (path.name, body))

    def test_v1_post_returns_id(self):
        s, body, _ = self.j("POST", "/v1/analyses", {"path": str(self.ts)})
        self.assertEqual((s, list(body)), (202, ["id"]))


class DeleteTests(ApiBase):
    D = lambda self, **kw: {"confirmation": "DELETE", **kw}

    def setUp(self):
        super().setUp()
        self.stub.routes[("DELETE", "/api/database")] = (200, {}, b'{"deleted":{"analyses":2,"alarms":5},"warning":"w"}')

    def test_stream_and_low_analysis_ids_are_forwarded(self):
        s, h, b = self.req("DELETE", "/api/database", self.D(scope="analysis", analysis_id=29))
        self.assertEqual((s, h["x-si-upstream"]), (200, "legacy-core"))
        self.assertEqual(json.loads(self.stub.calls[-1][2]), self.D(scope="analysis", analysis_id=29))
        self.req("DELETE", "/api/database", self.D(scope="stream", stream_id="s1", reset_counters=True))
        self.assertEqual(json.loads(self.stub.calls[-1][2])["stream_id"], "s1")
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="stream"))[:2], (400, {"error": "select an input"}))

    def test_own_analysis_is_deleted_locally_unless_active(self):
        i = self.store.create(str(self.ts))
        calls = len(self.stub.calls)
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="analysis", analysis_id=i))[:2],
                         (400, {"error": "wait for this analysis to finish before deleting it"}))
        self.finish(i, {"x": 1})
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="analysis", analysis_id=i))[:2], (200, {"deleted": {"analyses": 1}}))
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="analysis", analysis_id=i))[:2],
                         (400, {"error": "analysis record does not exist"}))
        self.assertEqual(len(self.stub.calls), calls)

    def test_all_refused_while_own_work_is_active_without_forwarding(self):
        self.store.create(str(self.ts))
        calls = len(self.stub.calls)
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="all"))[:2],
                         (400, {"error": "wait for running analyses to finish before clearing the database"}))
        self.assertEqual(len(self.stub.calls), calls)

    def test_all_adds_the_own_count_and_keeps_the_legacy_warning(self):
        for _ in range(3):
            i = self.store.create(str(self.ts)); self.finish(i, {})
        s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual((s, body), (200, {"deleted": {"analyses": 5, "alarms": 5}, "warning": "w"}))
        self.assertEqual(self.store.rows(None, -1), [])

    def test_all_keeps_own_rows_when_legacy_refuses(self):
        i = self.store.create(str(self.ts)); self.finish(i, {})
        self.stub.routes[("DELETE", "/api/database")] = (400, {}, b'{"error":"wait for running analyses to finish before clearing the database"}')
        s, body, h = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual((s, body["error"][:8], h["x-si-upstream"]), (400, "wait for", "legacy-core"))
        self.assertEqual(len(self.store.rows(None, -1)), 1)

    def test_all_with_legacy_down_changes_nothing(self):
        i = self.store.create(str(self.ts)); self.finish(i, {})
        self.httpd.shutdown(); self.httpd.server_close()
        self.start(f"http://127.0.0.1:{closed_port()}")
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="all"))[0], 502)
        self.assertEqual(len(self.store.rows(None, -1)), 1)


class OwnerFanoutTests(ApiBase):
    """Cycle 8 (ts-analysis 1.1.0): TA_DB_OWNERS. After legacy answered 200 for scope=all the facade purges every history owner."""
    D = lambda self, **kw: {"confirmation": "DELETE", **kw}

    def setUp(self):
        super().setUp()
        self.stub.routes[("DELETE", "/api/database")] = (200, {}, b'{"deleted":{"analyses":2,"scte35":5,"alarms":4},"warning":"w"}')
        self.owner = LegacyStub()
        self.owner.routes[("POST", "/v1/admin/purge")] = (200, {}, b'{"deleted":{"scte35":7},"note":"only native rows are deleted"}')
        self.second = LegacyStub()
        self.second.routes[("POST", "/v1/admin/purge")] = (200, {}, b'{"deleted":{"alarms":3}}')
        self.restart([{"name": "scte35-service", "url": self.owner.url, "table": "scte35"}])

    def tearDown(self):
        super().tearDown()
        for stub in (self.owner, self.second):
            stub.httpd.shutdown(); stub.httpd.server_close()

    def restart(self, owners, legacy_url=None):
        self.httpd.shutdown(); self.httpd.server_close()
        env = {"TA_DB_URL": "x", "TA_LEGACY_URL": legacy_url if legacy_url is not None else self.stub.url,
               "TA_MEDIA_ROOTS": json.dumps([str(self.tmp / "captures")]), "TA_DB_OWNERS": json.dumps(owners)}
        self.cfg = Config.from_env(env)
        self.ctx = make_context(self.cfg, self.store, self.meta)
        self.httpd, self.port = serve(make_handler(self.ctx))

    def test_config_parsing(self):
        self.assertEqual(Config.from_env({"TA_DB_URL": "x"}).db_owners, ())
        self.assertEqual(Config.from_env({"TA_DB_URL": "x", "TA_DB_OWNERS": ""}).db_owners, ())
        for bad in ('{"name": "x"}', '[{"name": "x"}]', '[{"name": "x", "url": "u", "table": 5}]', "[1]", "nope"):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    Config.from_env({"TA_DB_URL": "x", "TA_DB_OWNERS": bad})

    def test_all_adds_the_owner_count_to_the_legacy_count(self):
        i = self.store.create(str(self.ts)); self.finish(i, {})
        before = time.time()
        s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual((s, body), (200, {"deleted": {"analyses": 3, "scte35": 12, "alarms": 4}, "warning": "w"}))
        [(method, path, raw)] = self.owner.calls
        sent = json.loads(raw)
        self.assertEqual((method, path, sent["confirmation"], sent["scope"]), ("POST", "/v1/admin/purge", "DELETE", "all"))
        self.assertTrue(before - 1 <= sent["before_ts"] <= time.time())
        self.assertEqual(self.store.rows(None, -1), [])

    def test_owner_is_called_after_legacy_and_the_own_rows(self):
        order = []
        real = self.store.delete_all
        self.store.delete_all = lambda: (order.append(("own", len(self.stub.calls))), real())[1]
        self.owner.routes[("POST", "/v1/admin/purge")] = (200, {}, b'{"deleted":{"scte35":0}}')
        self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual(order, [("own", 1)])                       # legacy had been called when the own rows went
        self.assertEqual(len(self.owner.calls), 1)

    def test_two_owners_are_called_in_order(self):
        self.restart([{"name": "scte35-service", "url": self.owner.url, "table": "scte35"},
                      {"name": "alarm-service", "url": self.second.url, "table": "alarms"}])
        s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual(body["deleted"], {"analyses": 2, "scte35": 12, "alarms": 7})
        self.assertEqual((len(self.owner.calls), len(self.second.calls)), (1, 1))

    def test_a_table_the_legacy_answer_lacks_is_created(self):
        self.stub.routes[("DELETE", "/api/database")] = (200, {}, b'{"deleted":{"analyses":0}}')
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="all"))[1]["deleted"], {"analyses": 0, "scte35": 7})

    def test_other_scopes_never_call_the_owners(self):
        i = self.store.create(str(self.ts)); self.finish(i, {})
        self.req("DELETE", "/api/database", self.D(scope="stream", stream_id="s1"))
        self.req("DELETE", "/api/database", self.D(scope="analysis", analysis_id=29))
        self.req("DELETE", "/api/database", self.D(scope="analysis", analysis_id=i))
        self.assertEqual(self.owner.calls, [])

    def test_owner_is_not_called_when_legacy_refuses_or_own_work_is_active(self):
        self.stub.routes[("DELETE", "/api/database")] = (400, {}, b'{"error":"wait for running analyses to finish before clearing the database"}')
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="all"))[0], 400)
        self.store.create(str(self.ts))
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="all"))[0], 400)
        self.assertEqual(self.owner.calls, [])

    def test_owner_down_gives_502_with_the_partial_counts_and_a_retry_is_safe(self):
        i = self.store.create(str(self.ts)); self.finish(i, {})
        self.restart([{"name": "scte35-service", "url": f"http://127.0.0.1:{closed_port()}", "table": "scte35"}])
        s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual(s, 502)
        self.assertEqual(body, {"error": "scte35-service is unavailable; records were partly deleted, retry",
                                "deleted": {"analyses": 3, "scte35": 5, "alarms": 4}})
        self.assertEqual(self.store.rows(None, -1), [])                         # the own rows are gone; legacy was told
        self.restart([{"name": "scte35-service", "url": self.owner.url, "table": "scte35"}])
        self.assertEqual(self.j("DELETE", "/api/database", self.D(scope="all"))[0], 200)

    def test_owner_error_status_or_garbage_gives_502(self):
        for route in ((500, {}, b'{"error":"x"}'), (200, {}, b"not json"), (200, {}, b"[1]"), (200, {}, b'{"deleted":{"scte35":"x"}}')):
            with self.subTest(route=route):
                self.owner.routes[("POST", "/v1/admin/purge")] = route
                s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
                self.assertEqual(s, 502)
                self.assertIn("scte35-service is unavailable", body["error"])

    def test_a_second_owner_failure_reports_what_the_first_deleted(self):
        self.restart([{"name": "scte35-service", "url": self.owner.url, "table": "scte35"},
                      {"name": "alarm-service", "url": f"http://127.0.0.1:{closed_port()}", "table": "alarms"}])
        s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual((s, body["deleted"]["scte35"]), (502, 12))
        self.assertIn("alarm-service is unavailable", body["error"])

    def test_without_legacy_the_owners_are_still_purged(self):
        self.restart([{"name": "scte35-service", "url": self.owner.url, "table": "scte35"}], legacy_url="")
        s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual((s, body), (200, {"deleted": {"analyses": 0, "scte35": 7}}))

    def test_no_owners_configured_changes_nothing(self):
        self.restart([])
        s, body, _ = self.j("DELETE", "/api/database", self.D(scope="all"))
        self.assertEqual((s, body), (200, {"deleted": {"analyses": 2, "scte35": 5, "alarms": 4}, "warning": "w"}))
        self.assertEqual(self.owner.calls, [])


class V1Tests(ApiBase):
    def test_list_stats_and_filters(self):
        a = self.store.create("/x/a.ts"); b = self.store.create("/x/b.ts")
        self.store.claim("pod")
        _, rows, _ = self.j("GET", "/v1/analyses")
        self.assertEqual(rows, [{"id": a, "path": "/x/a.ts", "status": "running"}, {"id": b, "path": "/x/b.ts", "status": "queued"}])
        self.assertEqual([r["id"] for r in self.j("GET", "/v1/analyses?status=queued")[1]], [b])
        self.assertEqual([r["id"] for r in self.j("GET", "/v1/analyses?path=/x/a.ts")[1]], [a])
        self.assertEqual(self.j("GET", "/v1/analyses?status=complete")[0], 400)
        self.assertEqual(self.j("GET", "/v1/analyses/stats")[:2], (200, {"running": 2}))
        self.store.complete(a, "pod", "{}", [])
        self.assertEqual(self.j("GET", "/v1/analyses/stats")[1], {"running": 1})

    def test_in_use(self):
        p = "/var/lib/streamscope/captures/a.ts"
        i = self.store.create(p)
        s, body, _ = self.j("GET", "/v1/in-use?path=" + p)
        self.assertEqual((s, body), (200, {"in_use": True, "reason": IN_USE_REASON}))
        self.assertEqual(IN_USE_REASON, "wait for the running analysis to finish before deleting this capture")
        self.store.claim("pod")                                                      # running
        self.assertTrue(self.j("GET", "/v1/in-use?path=" + p)[1]["in_use"])
        self.assertFalse(self.j("GET", "/v1/in-use?path=" + p + "x")[1]["in_use"])   # other path
        self.store.complete(i, "pod", "{}", [])
        self.assertFalse(self.j("GET", "/v1/in-use?path=" + p)[1]["in_use"])         # finished
        self.assertEqual(self.j("GET", "/v1/in-use")[:2], (400, {"error": "path is required"}))


class PurgeTests(ApiBase):
    """1.2.0: POST /v1/admin/purge (history-owner contract)."""
    P = {"confirmation": "DELETE", "scope": "all"}

    def test_confirmation_scope_and_before_ts_are_validated(self):
        self.assertEqual(self.j("POST", "/v1/admin/purge", {"scope": "all"})[:2], (400, {"error": "type DELETE to confirm purge"}))
        self.assertEqual(self.j("POST", "/v1/admin/purge", {**self.P, "scope": "stream"})[:2], (400, {"error": "scope must be all"}))
        self.assertEqual(self.j("POST", "/v1/admin/purge", {**self.P, "before_ts": "x"})[0], 400)
        self.assertEqual(self.j("POST", "/v1/admin/purge", {**self.P, "before_ts": True})[0], 400)

    def test_deletes_finished_rows_older_than_before_ts_and_is_idempotent(self):
        import time as _t
        now = _t.time()
        self.store.seed(now - 100, "/x/old.ts", "complete")
        self.store.seed(now + 100, "/x/new.ts", "complete")
        s, body, _ = self.j("POST", "/v1/admin/purge", {**self.P, "before_ts": now})
        self.assertEqual((s, body), (200, {"deleted": {"analyses": 1}}))
        self.assertEqual(self.j("POST", "/v1/admin/purge", {**self.P, "before_ts": now})[1], {"deleted": {"analyses": 0}})
        self.assertEqual(self.j("POST", "/v1/admin/purge", self.P)[1], {"deleted": {"analyses": 1}})

    def test_409_while_a_row_is_queued_or_running_and_nothing_is_deleted(self):
        self.store.seed(1.0, "/x/old.ts", "complete")
        self.store.create("/x/a.ts")
        s, body, _ = self.j("POST", "/v1/admin/purge", self.P)
        self.assertEqual((s, body), (409, {"error": "wait for running analyses to finish before clearing the database"}))
        self.assertEqual(len(self.store.rows(None, 100)), 2)


for _kind in store_kinds():
    for _cls in (MergeTests, ForwardTests, SubmitTests, DeleteTests, OwnerFanoutTests, V1Tests, PurgeTests):
        globals()[f"{_cls.__name__}_{_kind}"] = type(f"{_cls.__name__}_{_kind}", (_cls, unittest.TestCase), {"kind": _kind})
del _kind, _cls

if __name__ == "__main__":
    unittest.main()
