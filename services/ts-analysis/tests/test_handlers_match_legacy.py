"""The service handler against the BASELINE ApiHandler with a real baseline Store on a temporary SQLite and a stub manager.

The same request matrix goes to both servers; status and body must be equal (volatile fields are identical because the same
rows are seeded on both sides; service IDs start at 1 here so the IDs are comparable). Legacy-forward paths are not involved
(TA_LEGACY_URL empty)."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from streamscope.analyzer import analyze_file
from streamscope.app import ApiHandler
from streamscope.monitor import MonitorManager
from streamscope.store import Store

from ts_analysis.adapters import MetaCache
from ts_analysis.api import make_context, make_handler
from ts_analysis.config import Config

from .helpers import http, make_store, serve, store_kinds
from .ts_fixture import write_ts

OUTSIDE = "path is outside the configured media directories"


class StubManager:
    """What the legacy handler reads from MonitorManager for the analysis routes."""
    resolve_media = MonitorManager.resolve_media

    def __init__(self, roots, store, database):
        self.media_roots = [Path(r).resolve() for r in roots]
        self.store = store
        self.progress = {}
        # as in the monolith: pq_dir unset -> <dirname(database)>/pq; cache_dir = <dirname(database)>/cache
        self.settings = {"database": str(database)}
        self.cache_dir = Path(database).parent / "cache"

    def analyze_async(self, path):
        file_path = self.resolve_media(path)
        i = self.store.create_analysis(str(file_path))
        self.progress[i] = 0.0
        return i


class Matrix:
    kind = ""

    @classmethod
    def setUpClass(cls):
        cls.tmp = Path(tempfile.mkdtemp(prefix="ta-legacy-")).resolve()
        (cls.tmp / "captures").mkdir()
        (cls.tmp / "elsewhere").mkdir()
        cls.ts = write_ts(cls.tmp / "captures" / "a.ts", two_events=True)
        (cls.tmp / "elsewhere" / "x.ts").write_bytes(b"x")
        for folder in ("references", "other"):
            (cls.tmp / "pq" / folder).mkdir(parents=True)
        write_ts(cls.tmp / "pq" / "references" / "ref.ts")
        (cls.tmp / "pq" / "references" / "notes.txt").write_bytes(b"x")
        (cls.tmp / "pq" / "other" / "x.ts").write_bytes(b"x")
        cls.report = json.dumps(analyze_file(cls.ts))

    def setUp(self):
        roots = [str(self.tmp / "captures")]
        # ---- legacy side
        self.legacy_store = Store(self.tmp / f"legacy-{id(self)}.db")
        self.legacy_mgr = StubManager(roots, self.legacy_store, self.tmp / "streamscope.db")
        handler = type("LegacyHandler", (ApiHandler,), {"manager": self.legacy_mgr})
        self.lhttpd, self.lport = serve(handler)
        # ---- service side
        self.store = make_store(self.kind, id_base=1)
        self.store.migrate()
        cfg = Config.from_env({"TA_DB_URL": "x", "TA_LEGACY_URL": "", "TA_MEDIA_ROOTS": json.dumps(roots), "TA_ID_BASE": "1",
                               "TA_PQ_DIR": str(self.tmp / "pq"), "TA_CACHE_DIR": str(self.tmp / "cache")})
        self.meta = MetaCache("x", fetch=self.legacy_store.capture_meta)
        self.ctx = make_context(cfg, self.store, self.meta)
        self.phttpd, self.pport = serve(make_handler(self.ctx))
        self.seed()

    def tearDown(self):
        for h in (self.lhttpd, self.phttpd):
            h.shutdown()
            h.server_close()
        if hasattr(self.store, "drop"):
            self.store.drop()

    def seed(self):
        path = str(self.ts)
        rows = [(1, 100.0, "complete", self.report, None), (2, 200.5, "failed", None, "boom: bad things"),
                (3, 300.25, "complete", None, None), (4, 400.0, "running", None, None), (5, 500.0, "running", None, None)]
        for i, ts, status, result, error in rows:
            self.legacy_store.db.execute("INSERT INTO analyses(id,ts,path,status,result,error) VALUES(?,?,?,?,?,?)",
                                         (i, ts, path, status, result, error))
        self.legacy_store.db.commit()
        self.legacy_store.set_capture_meta(path, "Title", "Ref", "Desc", "Uploaded file")
        self.legacy_mgr.progress.update({4: 0.5, 5: 0.0})
        self.store.seed(100.0, path, "complete", self.report)
        self.store.seed(200.5, path, "failed", None, "boom: bad things")
        self.store.seed(300.25, path, "complete", None)
        self.store.seed(400.0, path, "running", None, None, 0.5)
        self.store.seed(500.0, path, "queued")          # a queued row is shown as running with progress 0.0

    def same(self, method, path, body=None, raw=None, headers=None, drop=()):
        ls, lh, lb = http(self.lport, method, path, body, raw, headers)
        ps, ph, pb = http(self.pport, method, path, body, raw, headers)
        if drop:
            lb = json.dumps({k: v for k, v in json.loads(lb).items() if k not in drop}).encode()
            pb = json.dumps({k: v for k, v in json.loads(pb).items() if k not in drop}).encode()
        self.assertEqual((ps, pb), (ls, lb), f"{method} {path}")
        self.assertEqual(ph.get("x-served-by"), "ts-analysis")
        self.assertEqual(ph.get("cache-control"), lh.get("cache-control"))
        self.assertEqual(ph.get("content-type"), lh.get("content-type"))
        if "content-disposition" in lh or "content-disposition" in ph:
            self.assertEqual(ph.get("content-disposition"), lh.get("content-disposition"))
        return ls, lb

    # ---- list
    def test_list_matrix(self):
        for q in ("", "?limit=x", "?since=x", "?limit=0", "?limit=-1", "?limit=2", "?limit=99999", "?since=0", "?since=300.25",
                  "?since=300.26&limit=1", "?stream_id=foo", "?limit=1&since=100", "?since=", "?limit="):
            self.same("GET", "/api/analyses" + q)

    def test_list_content(self):
        _, body = self.same("GET", "/api/analyses")
        rows = json.loads(body)
        self.assertEqual([r["id"] for r in rows], [5, 4, 3, 2, 1])
        self.assertEqual(list(rows[0]), ["id", "ts", "path", "status", "error", "capture", "progress"])
        self.assertEqual((rows[0]["status"], rows[0]["progress"], rows[1]["progress"]), ("running", 0.0, 0.5))
        self.assertNotIn("progress", rows[2])
        self.assertEqual(rows[4]["capture"]["title"], "Title")

    # ---- detail
    def test_detail_matrix(self):
        for p in ("/api/analysis/1", "/api/analysis/2", "/api/analysis/3", "/api/analysis/4", "/api/analysis/5",
                  "/api/analysis/999999999", "/api/analysis/x", "/api/analysis/", "/api/analysis/5/foo", "/api/analysis/1?x=1"):
            self.same("GET", p)

    def test_detail_is_byte_equal_with_key_order(self):
        _, body = self.same("GET", "/api/analysis/1")
        self.assertEqual(list(json.loads(body)), ["id", "ts", "path", "status", "result", "error", "capture"])
        self.assertEqual(body, json.dumps(json.loads(self.report and body), separators=(",", ":")).encode())

    # ---- PSI
    def test_psi_matrix(self):
        for ext in ("psi.xml", "psi.bin"):
            for q in ("", "?mode=generic", "?index=0", "?index=999", "?pid=0&table_id=0", "?pid=0x1FFF", "?pid=zz",
                      "?pid=0x1F4&table_id=0xFC", "?table_id=0x02&index=0"):
                self.same("GET", f"/api/analysis/1/{ext}{q}")
        for p in ("/api/analysis/2/psi.xml", "/api/analysis/3/psi.bin", "/api/analysis/999/psi.xml", "/api/analysis/x/psi.xml"):
            self.same("GET", p)
        status, _ = self.same("GET", "/api/analysis/1/psi.xml")
        self.assertEqual(status, 200)

    # ---- 404s and POST
    def test_unrouted_get_and_post(self):
        for p in ("/api/analyze", "/api/analysis", "/api/database"):
            ps = http(self.pport, "GET", p)[0]
            self.assertEqual(ps, 404)
        self.same("POST", "/api/analyses", {})
        self.same("POST", "/api/nothing", {})

    def test_post_analyze(self):
        for body in ({}, {"path": "/etc/passwd"}, {"path": str(self.tmp / "captures" / "missing.ts")},
                     {"path": str(self.tmp / "elsewhere" / "x.ts")}, {"path": str(self.tmp / "pq" / "other" / "x.ts")},
                     {"path": str(self.tmp / "pq" / "references" / "notes.txt")}):
            self.same("POST", "/api/analyze", body)
        self.same("POST", "/api/analyze", raw="not json")
        self.same("POST", "/api/analyze", raw=b"{}", headers={"Content-Length": str((1 << 20) + 1)})
        s, b = self.same("POST", "/api/analyze", {"path": str(self.ts)})
        self.assertEqual((s, b), (202, b'{"analysis_id":6}'))
        s, b = self.same("POST", "/api/analyze", {"path": str(self.tmp / "pq" / "references" / "ref.ts")})   # monolith 0.16: PQ media
        self.assertEqual((s, b), (202, b'{"analysis_id":7}'))

    # ---- DELETE /api/database
    def test_delete_validation_and_analysis_scope(self):
        for body in ({}, {"confirmation": "no"}, {"confirmation": "DELETE"}, {"confirmation": "DELETE", "scope": "x"},
                     {"confirmation": "DELETE", "scope": "analysis"}, {"confirmation": "DELETE", "scope": "analysis", "analysis_id": "1"},
                     {"confirmation": "DELETE", "scope": "analysis", "analysis_id": 0},
                     {"confirmation": "DELETE", "scope": "analysis", "analysis_id": True},
                     {"confirmation": "DELETE", "scope": "analysis", "analysis_id": 99},
                     {"confirmation": "DELETE", "scope": "analysis", "analysis_id": 4},
                     {"confirmation": "DELETE", "scope": "analysis", "analysis_id": 5},
                     {"confirmation": "DELETE", "scope": "all"}):
            self.same("DELETE", "/api/database", body)
        self.same("DELETE", "/api/nothing", {})

    def test_delete_one_and_all(self):
        # legacy's success answer may carry a VACUUM warning that does not apply to PostgreSQL
        for aid in (1, 2):
            ls, lb, = http(self.lport, "DELETE", "/api/database", {"confirmation": "DELETE", "scope": "analysis", "analysis_id": aid})[::2]
            ps, pb = http(self.pport, "DELETE", "/api/database", {"confirmation": "DELETE", "scope": "analysis", "analysis_id": aid})[::2]
            self.assertEqual((ls, ps), (200, 200))
            self.assertEqual(json.loads(pb), {"deleted": {"analyses": 1}})
            self.assertEqual(json.loads(lb)["deleted"], {"analyses": 1})
        self.same("GET", "/api/analyses")
        self.same("GET", "/api/analysis/1")


for _kind in store_kinds():
    globals()[f"Handlers_{_kind}"] = type(f"Handlers_{_kind}", (Matrix, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
