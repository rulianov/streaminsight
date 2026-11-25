"""1.2.0 (cycle 20 W1c): /api/library* parity with the REAL monolith (ApiHandler + Library on SQLite) on the same directories,
schema v2 migration, extended metadata on PUT /v1/files/meta, importer and write-through of the extended fields, and the
PQ tus targets (role, tags, settings, collision, quota, free space)."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import threading
import time
import uuid
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest import mock
from urllib.parse import quote

from streamscope import app
from streamscope.library import Library, LibraryRoots

from .helpers import FakeHttp, PgCase, Service, http_req, make_ts, new_store, pg_url, wait_for
from .test_parity import legacy_for
from .test_tus import TUS, md

PQ_HEAD = b"\x00\x00\x00\x18ftypmp42" + b"\x00" * 100


def strip(doc):
    """Remove wall-clock fields (created/updated, origin.imported_at) recursively."""
    if isinstance(doc, dict):
        return {k: strip(v) for k, v in doc.items() if k not in ("created", "updated", "imported_at")}
    if isinstance(doc, list):
        return [strip(v) for v in doc]
    return doc


class LibraryParityBase(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-lib-")).resolve()
        self.store = new_store()
        self.inuse_answer = {"in_use": False, "reason": ""}
        self.checker = FakeHttp(lambda m, p, b: (200, self.inuse_answer))
        self.svc = Service(self.tmp, self.store, {"CAT_INUSE_URLS": json.dumps([self.checker.url])})
        self.svc.app.library.roots.ensure()
        self.legacy, self.lhttpd = legacy_for(self.svc.mount, self.tmp)
        roots = LibraryRoots(self.legacy, self.svc.mount / "pq")
        self.lhttpd.RequestHandlerClass.library = Library(self.legacy, roots)
        self.lport = self.lhttpd.server_address[1]
        self.pq = self.svc.mount / "pq"

    def tearDown(self):
        self.svc.stop()
        self.lhttpd.shutdown()
        self.lhttpd.server_close()
        self.checker.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def both(self, method, path, body=None):
        (ls, _, lb) = http_req(self.lport, method, path, body)
        (cs, _, cb) = self.svc.req(method, path, body)
        return (ls, json.loads(lb) if lb else None), (cs, json.loads(cb) if cb else None)

    def same(self, method, path, body=None):
        legacy, ours = self.both(method, path, body)
        self.assertEqual((ours[0], strip(ours[1])), (legacy[0], strip(legacy[1])), f"{method} {path} {body}")
        return legacy

    def tree(self):
        c, u = self.svc.captures, self.svc.uploads
        make_ts(c / "a.ts")
        make_ts(c / "sub" / "b.ts")
        (c / "a.pcap").write_bytes(b"p")
        make_ts(u / "up.ts")
        (self.pq / "references" / "master.mov").write_bytes(PQ_HEAD)
        (self.pq / "outputs" / "enc1.mp4").write_bytes(PQ_HEAD)
        (self.pq / "outputs" / "enc2.mkv").write_bytes(PQ_HEAD)
        (self.pq / "inbox" / "encodes" / "in1.mp4").write_bytes(PQ_HEAD)
        (self.pq / "inbox" / "loose.mp4").write_bytes(PQ_HEAD)
        (self.pq / "inbox" / "encodes" / ".hidden.mp4").write_bytes(PQ_HEAD)
        (self.pq / "outputs" / "x.mp4.part").write_bytes(PQ_HEAD)
        (self.svc.mount / ".staging" / "s.ts").write_bytes(b"x")
        (self.pq / "outputs" / "link.mp4").symlink_to(self.pq / "outputs" / "enc1.mp4")
        for i, f in enumerate(sorted(p for p in self.svc.mount.rglob("*") if p.is_file() and not p.is_symlink())):
            os.utime(f, (1_700_000_000 + i, 1_700_000_000 + i))

    def copy_meta(self):
        self.store.import_meta(list(self.legacy.store.capture_meta().values()))


class ListingParityTest(LibraryParityBase):
    def test_listing_filters_and_facets_equal_the_monolith(self):
        self.tree()
        lib = self.lhttpd.RequestHandlerClass.library
        lib.put_meta({"path": str(self.pq / "outputs" / "enc1.mp4"), "title": "Ladder 1", "tags": ["ladder", "HEVC"],
                      "settings": [["encoder", "x265"], ["bitrate", "6M"]]})
        lib.put_meta({"path": str(self.svc.captures / "a.ts"), "title": "Capture A", "role": "reference", "tags": ["Ladder"]})
        self.copy_meta()
        for query in ("", "?kind=ts", "?kind=pq", "?kind=all&q=ladder", "?q=x265", "?role=encode", "?role=none",
                      "?tag=LADDER", "?root=pq-inbox", "?limit=2", "?kind=bad", "?root=nope", "?limit=x"):
            self.same("GET", "/api/library" + query)
        status, doc = self.same("GET", "/api/library")
        names = [f["name"] for f in doc["files"]]
        self.assertNotIn(".hidden.mp4", names)
        self.assertNotIn("x.mp4.part", names)
        self.assertNotIn("s.ts", names)
        self.assertIn("in1.mp4", names)
        roles = {f["name"]: f["meta"]["effective_role"] for f in doc["files"]}
        self.assertEqual((roles["master.mov"], roles["enc2.mkv"], roles["in1.mp4"], roles["loose.mp4"], roles["a.ts"]),
                         ("reference", "encode", "encode", "", "reference"))

    def test_meta_get_put_bulk_equal_the_monolith(self):
        self.tree()
        enc = str(self.pq / "outputs" / "enc1.mp4")
        cases = [
            ("PUT", "/api/library/meta", {"path": enc, "title": "T", "role": "encode", "tags": ["a", "A", " b  c "],
                                         "settings": [{"key": "codec", "value": "hevc"}]}),
            ("PUT", "/api/library/meta", {"path": enc, "description": "only this"}),
            ("PUT", "/api/library/meta", {"path": enc, "role": "boss"}),
            ("PUT", "/api/library/meta", {"path": enc, "tags": [f"t{i}" for i in range(17)]}),
            ("PUT", "/api/library/meta", {"path": enc, "tags": ["<b>"]}),
            ("PUT", "/api/library/meta", {"path": enc, "settings": [["k", "v"]] * 25}),
            ("PUT", "/api/library/meta", {"path": enc, "origin": {}}),
            ("PUT", "/api/library/meta", {"path": "/etc/hostname", "title": "x"}),
            ("PUT", "/api/library/meta", {"path": str(self.pq / "outputs" / "missing.mp4"), "title": "x"}),
            ("PUT", "/api/library/meta", {"path": enc, "raw": {"width": 1920, "height": 1080, "pix_fmt": "yuv420p",
                                                               "fps": 25, "scan": "progressive"}}),
            ("GET", "/api/library/meta?path=" + quote(enc, safe=""), None),
            ("GET", "/api/library/meta?path=" + quote(str(self.pq / "outputs" / "enc2.mkv"), safe=""), None),
            ("GET", "/api/library/meta", None),
            ("POST", "/api/library/meta/bulk", {"paths": [enc, str(self.pq / "outputs" / "enc2.mkv")], "role": "other",
                                                "tags_add": ["set1"], "tags_remove": ["A"]}),
            ("POST", "/api/library/meta/bulk", {"paths": [enc], "tags_add": [f"n{i}" for i in range(16)]}),
            ("POST", "/api/library/meta/bulk", {"paths": []}),
            ("POST", "/api/library/meta/bulk", {"paths": [enc], "title": "no"}),
            ("GET", "/api/library/meta?path=" + quote(enc, safe=""), None),
            ("GET", "/api/library?kind=pq", None),
        ]
        for method, path, body in cases:
            self.same(method, path, body)
        # the old endpoint never clears the extended fields, in both runtimes
        self.same("POST", "/api/capture/meta", {"path": str(self.svc.captures / "a.ts"), "title": "x"})
        row = self.store.get_meta(enc)
        self.assertEqual((row["role"], row["tags"], row["settings"]), ("other", ["b c", "set1"], [["codec", "hevc"]]))

    def test_content_type_is_required_like_the_monolith(self):
        self.tree()
        enc = str(self.pq / "outputs" / "enc1.mp4")
        for path, method in (("/api/library/meta", "PUT"), ("/api/library/meta/bulk", "POST")):
            raw = json.dumps({"path": enc, "paths": [enc], "title": "x"}).encode()
            ls, _, lb = http_req(self.lport, method, path, raw=raw, headers={"Content-Type": "text/plain"})
            cs, _, cb = self.svc.req(method, path, raw=raw, headers={"Content-Type": "text/plain"})
            self.assertEqual((cs, json.loads(cb)), (ls, json.loads(lb)), path)


class DeleteTest(LibraryParityBase):
    def test_rules_equal_the_monolith(self):
        self.tree()
        for value in (str(self.svc.captures / "a.ts"), str(self.pq / "outputs" / "link.mp4"), "/etc/hostname", "",
                      str(self.pq / "outputs" / "missing.mp4"), str(self.pq / "outputs" / "x.mp4.part")):
            self.same("DELETE", "/api/library/file", {"path": value})

    def test_delete_asks_the_checkers_then_unlinks_and_drops_the_row(self):
        self.tree()
        enc = self.pq / "outputs" / "enc1.mp4"
        self.svc.j("PUT", "/api/library/meta", {"path": str(enc), "title": "T"})
        self.inuse_answer = {"in_use": True, "reason": "wait for the picture-quality comparison that uses this file"}
        status, doc, _ = self.svc.j("DELETE", "/api/library/file", {"path": str(enc)})
        self.assertEqual((status, doc), (400, {"error": "wait for the picture-quality comparison that uses this file"}))
        self.assertTrue(enc.is_file())
        self.assertIn("/v1/in-use?path=" + quote(str(enc), safe=""), [r[1] for r in self.checker.requests])
        self.inuse_answer = {"in_use": False, "reason": ""}
        status, doc, _ = self.svc.j("DELETE", "/api/library/file?path=" + quote(str(enc), safe=""))
        self.assertEqual((status, doc), (200, {"deleted": True, "path": str(enc), "bytes": len(PQ_HEAD)}))
        self.assertFalse(enc.exists())
        self.assertIsNone(self.store.get_meta(str(enc)))

    def test_unavailable_checker_is_a_503(self):
        self.tree()
        self.checker.stop()
        status, doc, _ = self.svc.j("DELETE", "/api/library/file", {"path": str(self.pq / "outputs" / "enc1.mp4")})
        self.assertEqual(status, 503)
        self.assertTrue(doc["error"].endswith("is unavailable; try again"))
        self.assertTrue((self.pq / "outputs" / "enc1.mp4").is_file())
        self.checker = FakeHttp(lambda m, p, b: (200, {"in_use": False}))      # for tearDown


class SchemaV2Test(PgCase):
    def test_v1_database_is_migrated_in_place(self):
        from media_catalog import store as pg
        schema = "test_" + uuid.uuid4().hex[:10]
        s = pg.PgStore(pg_url(), schema)
        conn = s._connect()
        try:
            conn.execute(f'CREATE SCHEMA "{schema}"')
            conn.execute(pg.SCHEMA_SQL)                     # exactly what 1.1.0 created
            conn.execute("INSERT INTO capture_meta(path,title,created,updated) VALUES ('/m/a.ts','old',1,2)")
            self.assertEqual(s.migrate(), 2)
            self.assertEqual(s.migrate(), 2)                # idempotent
            row = s.get_meta("/m/a.ts")
            self.assertEqual({k: row[k] for k in pg.MEDIA_COLUMNS},
                             {"role": "", "tags": [], "settings": [], "raw": {}, "origin": {}, "sha256": "", "sha256_size": 0,
                              "sha256_mtime": 0.0})
            # what 1.1.0 runs keeps working on the v2 table (rollback)
            conn.execute(pg.SET_META_SQL, ("/m/a.ts", "t", "r", "d", "", 3.0, 3.0))
            conn.execute("UPDATE capture_meta SET tags='{\"bad\":1}' WHERE path='/m/a.ts'")
            self.assertEqual(s.get_meta("/m/a.ts")["tags"], [])            # a damaged value reads as the default
        finally:
            s.close()
            conn.execute(f'DROP SCHEMA "{schema}" CASCADE')
            conn.close()

    def test_rows_equal_the_monolith_store(self):
        """update/bulk on PostgreSQL give the same rows as the monolith's SQLite Store."""
        from streamscope.store import Store
        tmp = Path(tempfile.mkdtemp(prefix="cat-v2-"))
        sqlite = Store(tmp / "s.db")
        store = new_store()
        try:
            steps = [("update", "/m/a.ts", {"title": "A", "tags": ["x"], "settings": [["k", "v"]]}),
                     ("update", "/m/a.ts", {"role": "encode", "origin": {"kind": "upload"}}),
                     ("update", "/m/b.ts", {"sha256": "ab" * 32, "sha256_size": 5, "sha256_mtime": 1.5}),
                     ("bulk", ["/m/a.ts", "/m/b.ts", "/m/c.ts"], ({"role": "reference"}, ["y", "X"], ["x"])),
                     ("set", "/m/a.ts", ("T", "R", "D", "")),
                     ("bulk", ["/m/a.ts"], ({}, [f"t{i}" for i in range(20)], []))]
            for kind, path, arg in steps:
                results = []
                for st in (sqlite, store):
                    try:
                        if kind == "update":
                            st.update_media_meta(path, arg)
                        elif kind == "bulk":
                            results.append(st.bulk_media_meta(path, *arg))
                        else:
                            st.set_capture_meta(path, *arg)
                    except ValueError as exc:
                        results.append(str(exc))
                self.assertEqual(len(set(map(str, results))), len(results) and 1 or 0, (kind, results))
            for path in ("/m/a.ts", "/m/b.ts", "/m/c.ts"):
                self.assertEqual(strip(store.media_meta(path)), strip(sqlite.media_meta(path)), path)
            self.assertEqual(list(store.media_meta("/m/a.ts")), list(sqlite.media_meta("/m/a.ts")))
            with self.assertRaises(ValueError):
                store.update_media_meta("/m/a.ts", {"bogus": 1})
        finally:
            store.drop()
            shutil.rmtree(tmp, ignore_errors=True)


class V1MetaAndBridgeTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-v1x-")).resolve()
        self.store = new_store()
        self.files, self.puts, self.posts = [], [], []
        self.legacy = FakeHttp(self.handler)
        self.svc = Service(self.tmp, self.store, {"CAT_LEGACY_URL": self.legacy.url, "CAT_IMPORT_INTERVAL_S": "10"},
                           start_threads=True)
        self.svc.app.library.roots.ensure()

    def handler(self, method, path, body):
        if method == "GET" and path == "/api/files":
            return 200, {"roots": [], "files": self.files}
        if method == "PUT" and path == "/api/library/meta":
            self.puts.append(json.loads(body))
            return 200, {}
        if method == "POST" and path == "/api/capture/meta":
            self.posts.append(json.loads(body))
            return 200, {}
        return 404, {"error": "not found"}

    def tearDown(self):
        self.svc.stop()
        self.legacy.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_v1_put_extended_is_partial_and_validated(self):
        p = self.svc.mount / "pq" / "inbox" / "references" / "m.mov"
        p.write_bytes(PQ_HEAD)
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(p), "title": "M", "role": "reference",
                                                              "origin": {"kind": "inbox"}, "source": "Uploaded over SFTP"})
        self.assertEqual((status, row["title"], row["role"], row["origin"], row["source"], row["effective_role"]),
                         (200, "M", "reference", {"kind": "inbox"}, "Uploaded over SFTP", "reference"))
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(p), "sha256": "0f" * 32, "sha256_size": len(PQ_HEAD),
                                                              "sha256_mtime": p.stat().st_mtime})
        self.assertEqual((status, row["title"], row["sha256_verified"]), (200, "M", True))
        status, got, _ = self.svc.j("GET", "/v1/files/meta?path=" + quote(str(p), safe=""))
        self.assertEqual((got["title"], got["sha256"]), ("M", "0f" * 32))
        for body, error in (({"origin": []}, "origin must be an object of at most 4096 bytes"),
                            ({"sha256": "XYZ"}, "sha256 must be 64 lowercase hex digits"),
                            ({"sha256_size": -1}, "sha256_size must be a byte count"),
                            ({"role": "x"}, "role must be one of: reference, encode, capture, other"),
                            ({"tags": ["ok"], "evil": 1}, "unknown field evil")):
            status, doc, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(p), **body})
            self.assertEqual((status, doc), (400, {"error": error}), body)
        # the 1.1.0 body still replaces the three texts
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(p), "title": "only"})
        self.assertEqual((status, row["title"], row["reference"], row["role"]), (200, "only", "", "reference"))   # resolve_media serves the inbox since da0966d; extended fields kept
        c = make_ts(self.svc.captures / "c.ts")
        self.svc.j("PUT", "/v1/files/meta", {"path": str(c), "title": "C", "reference": "R", "description": "D"})
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(c), "title": "C2"})
        self.assertEqual((status, row["title"], row["reference"]), (200, "C2", ""))

    def test_v1_put_capture_origin_round_trip_and_limits(self):
        c = make_ts(self.svc.captures / "g.ts")
        origin = {"kind": "capture", "v": 1, "group": {"id": "g7f3a9c", "name": "n", "index": 1, "size": 2,
                                                       "members": [{"index": 0, "stream_id": "la", "name": "a.ts"}]}}
        body = {"path": str(c), "title": "T", "reference": "", "description": "D", "source": "Live recording of input LA (la)",
                "origin": origin}
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", body)
        self.assertEqual((status, row["origin"], row["title"], row["source"]), (200, origin, "T", "Live recording of input LA (la)"))
        status, got, _ = self.svc.j("GET", "/v1/files/meta?path=" + quote(str(c), safe=""))
        self.assertEqual(got["origin"], origin)
        _, files, _ = self.svc.j("GET", "/api/files")
        self.assertEqual([f["meta"]["origin"] for f in files["files"] if f["path"] == str(c)], [origin])
        _, lib, _ = self.svc.j("GET", "/api/library")
        self.assertEqual([f["meta"]["origin"] for f in lib["files"] if f["path"] == str(c)], [origin])
        # a second write (finish) replaces the origin; the 1.1.0 body without origin keeps it
        origin2 = {**origin, "group": {**origin["group"], "t_end": 1.5}}
        self.svc.j("PUT", "/v1/files/meta", {**body, "origin": origin2})
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(c), "title": "T3", "reference": "", "description": ""})
        self.assertEqual((status, row["origin"]), (200, origin2))
        # limits: capture origins up to 16 KiB, others 4 KiB; non-object group refused
        big = {"kind": "capture", "pad": "x" * 10000}
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(c), "origin": big})
        self.assertEqual((status, row["origin"]), (200, big))
        for bad, error in (({"kind": "capture", "pad": "x" * 17000}, "origin must be an object of at most 16384 bytes"),
                           ({"kind": "upload", "pad": "x" * 5000}, "origin must be an object of at most 4096 bytes"),
                           ({"kind": "capture", "group": []}, "origin.group must be an object"),
                           ("text", "origin must be an object of at most 4096 bytes")):
            status, doc, _ = self.svc.j("PUT", "/v1/files/meta", {"path": str(c), "origin": bad})
            self.assertEqual((status, doc), (400, {"error": error}), bad)

    def test_importer_carries_extended_fields_and_write_through_uses_put(self):
        a = make_ts(self.svc.captures / "a.ts")
        now = time.time()
        old = {"path": str(a), "title": "t", "reference": "", "description": "", "source": "", "created": 1.0, "updated": now}
        self.files = [{"path": str(a), "meta": old}]
        self.svc.app.importer.import_once()
        self.assertFalse(self.svc.app.legacy.extended)
        self.svc.j("POST", "/api/capture/meta", {"path": str(a), "title": "T1"})
        self.assertTrue(wait_for(lambda: len(self.posts) == 1))
        self.assertEqual(self.puts, [])
        new = {**old, "updated": now + 10, "role": "capture", "tags": ["x"], "settings": [["k", "v"]], "raw": {},
               "origin": {"kind": "capture"}, "sha256": "", "sha256_size": 0, "sha256_mtime": 0.0}
        self.files = [{"path": str(a), "meta": new}]
        self.svc.app.importer.import_once()
        self.assertTrue(self.svc.app.legacy.extended)
        row = self.store.get_meta(str(a))
        self.assertEqual((row["role"], row["tags"], row["origin"]), ("capture", ["x"], {"kind": "capture"}))
        self.svc.j("PUT", "/api/library/meta", {"path": str(a), "tags": ["y"]})
        self.assertTrue(wait_for(lambda: len(self.puts) == 1))
        self.assertEqual(self.puts[0], {"path": str(a), "title": "t", "reference": "", "description": "", "role": "capture",
                                        "tags": ["y"], "settings": [["k", "v"]], "raw": {}})
        # checksum-only updates are not written through
        self.svc.j("PUT", "/v1/files/meta", {"path": str(a), "sha256": "", "sha256_size": 0})
        time.sleep(0.3)
        self.assertEqual(len(self.puts), 1)
        # an older legacy row (no role) never clears the extended columns
        self.files = [{"path": str(a), "meta": {**old, "updated": now + 100}}]
        self.svc.app.importer.import_once()
        self.assertEqual(self.store.get_meta(str(a))["tags"], ["y"])


class TusTargetTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-tgt-")).resolve()
        self.store = new_store()
        self.analyze = FakeHttp(lambda m, p, b: (202, {"analysis_id": 9}))
        self.svc = Service(self.tmp, self.store, {"CAT_ANALYZE_URL": self.analyze.url + "/api/analyze",
                                                  "CAT_UPLOAD_QUOTAS": json.dumps({"pq-outputs": 3000})})
        self.pq = self.svc.mount / "pq"

    def tearDown(self):
        self.svc.stop()
        self.analyze.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def create(self, length, **meta):
        return self.svc.req("POST", "/v1/uploads", headers={**TUS, "Upload-Length": str(length), "Upload-Metadata": md(**meta)})

    def put(self, uid, data, offset=0):
        return self.svc.req("PATCH", f"/v1/uploads/{uid}", raw=data,
                            headers={**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": str(offset)})

    def test_reference_upload_with_metadata(self):
        data = os.urandom(2000)
        status, headers, body = self.create(len(data), filename="Master.MOV", target="pq-references", title="Master",
                                            tags=json.dumps(["ladder"]), settings=json.dumps([["codec", "prores"]]))
        self.assertEqual((status, json.loads(body)["target"]), (201, "pq-references"))
        uid = headers["location"].rsplit("/", 1)[1]
        status, headers, _ = self.put(uid, data)
        final = self.pq / "references" / "Master.MOV"
        self.assertEqual((status, headers["x-si-path"], final.read_bytes()), (204, str(final), data))
        self.assertNotIn("x-si-analysis-id", headers)                     # only TS uploads are analysed
        self.assertEqual(self.analyze.requests, [])
        row = self.store.get_meta(str(final))
        self.assertEqual((row["title"], row["tags"], row["settings"], row["source"], row["origin"]["kind"],
                          row["origin"]["target"]), ("Master", ["ladder"], [["codec", "prores"]], "Uploaded file", "upload",
                                                     "pq-references"))
        info = self.svc.j("GET", f"/v1/uploads/{uid}")[1]
        self.assertEqual((info["target"], info["status"], info["path"]), ("pq-references", "complete", str(final)))
        # the background checksum (Checksums.record) fills sha256 for the library
        self.svc.app.tus.checksums.record(final, "ab" * 32)
        lib = self.svc.j("GET", "/api/library/meta?path=" + quote(str(final), safe=""))[1]
        self.assertEqual((lib["sha256"], lib["sha256_verified"], lib["effective_role"]), ("ab" * 32, True, "reference"))

    def test_inbox_folder_follows_the_role(self):
        status, headers, _ = self.create(10, filename="e.mp4", target="pq-inbox", role="encode")
        uid = headers["location"].rsplit("/", 1)[1]
        self.assertEqual(self.put(uid, b"x" * 10)[1]["x-si-path"], str(self.pq / "inbox" / "encodes" / "e.mp4"))
        status, headers, _ = self.create(10, filename="o.mp4", target="pq-inbox")
        uid = headers["location"].rsplit("/", 1)[1]
        self.assertEqual(self.put(uid, b"x" * 10)[1]["x-si-path"], str(self.pq / "inbox" / "other" / "o.mp4"))

    def test_validation_and_collisions(self):
        (self.pq / "outputs").mkdir(parents=True, exist_ok=True)
        (self.pq / "outputs" / "taken.mp4").write_bytes(b"x")
        cases = [((10, dict(filename="a.mp4", target="nope")), 400,
                  "target must be one of: uploads, pq-references, pq-outputs, pq-inbox"),
                 ((10, dict(filename="a.ts.part", target="pq-outputs")), 400, "unsupported file name"),
                 ((10, dict(filename="a.txt", target="pq-outputs")), 400, None),
                 ((10, dict(filename="taken.mp4", target="pq-outputs")), 409, "a file named taken.mp4 already exists in PQ outputs"),
                 ((10, dict(filename="a.mp4", target="pq-outputs", role="boss")), 400,
                  "role must be one of: reference, encode, capture, other"),
                 ((10, dict(filename="a.mp4", target="pq-outputs", tags="[not json")), 400, "tags and settings must be JSON"),
                 ((5000, dict(filename="big.mp4", target="pq-outputs")), 507, None)]
        for (length, meta), status, error in cases:
            got, _, body = self.create(length, **meta)
            self.assertEqual(got, status, meta)
            if error:
                self.assertEqual(json.loads(body)["error"], error)
        got, _, body = self.create(5000, filename="big.mp4", target="pq-outputs")
        self.assertIn("upload quota of PQ outputs exceeded", json.loads(body)["error"])
        # a second upload of the same name while the first is receiving
        self.assertEqual(self.create(10, filename="dup.mp4", target="pq-outputs")[0], 201)
        got, _, body = self.create(10, filename="dup.mp4", target="pq-outputs")
        self.assertEqual((got, json.loads(body)["error"]), (409, "another upload of dup.mp4 to PQ outputs is in progress"))

    def test_name_taken_while_uploading_fails_and_never_overwrites(self):
        status, headers, _ = self.create(10, filename="race.mp4", target="pq-outputs")
        uid = headers["location"].rsplit("/", 1)[1]
        (self.pq / "outputs" / "race.mp4").write_bytes(b"theirs")
        status, headers, body = self.put(uid, b"y" * 10)
        self.assertEqual((status, json.loads(body)["error"]), (409, "a file named race.mp4 already exists in PQ outputs"))
        self.assertEqual((self.pq / "outputs" / "race.mp4").read_bytes(), b"theirs")
        self.assertEqual(self.store.get_upload(uid)["status"], "failed")
        self.assertFalse((self.svc.mount / ".staging" / f"{uid}.part").exists())

    def test_free_space_reserve(self):
        usage = shutil.disk_usage(self.tmp)
        fake = type(usage)(usage.total, usage.used, (2 << 30) + 100)
        with mock.patch("shutil.disk_usage", return_value=fake):
            got, _, body = self.create(1000, filename="a.mp4", target="pq-references")
            self.assertEqual(got, 507)
            self.assertTrue(json.loads(body)["error"].startswith("not enough free space on PQ references"))
            self.assertEqual(self.create(50, filename="a.mp4", target="pq-references")[0], 201)

    def test_legacy_target_keeps_overwrite_and_analysis(self):
        make_ts(self.svc.uploads / "u.ts")
        status, headers, _ = self.create(188, filename="u.ts", title="New")
        uid = headers["location"].rsplit("/", 1)[1]
        status, headers, _ = self.put(uid, b"\x47" * 188)
        self.assertEqual((status, headers["x-si-analysis-id"]), (204, "9"))
        self.assertEqual(self.store.get_meta(str(self.svc.uploads / "u.ts"))["title"], "New")
