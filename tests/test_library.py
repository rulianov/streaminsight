"""Cycle 20 W1: shared media metadata (capture_meta extension), unified library listing, deletes, job snapshots."""
import json
import sqlite3
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope.library import Library, LibraryRoots, pq_in_use
from streamscope.monitor import MonitorManager, clean_capture_meta, clean_media_meta
from streamscope.pq_jobs import clean_meta_snapshot
from streamscope.store import Store


def make_manager(root: Path, capture_dir: Path | None = None) -> MonitorManager:
    config = root / "config.json"
    config.write_text(json.dumps({"capture_dir": str(capture_dir or root / "captures"), "database": str(root / "db" / "t.db"),
                                  "streams": []}))
    return MonitorManager(config)


class FakePq:
    def __init__(self):
        self.jobs = []

    def list(self):
        return self.jobs


class MetadataTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_old_database_gets_new_columns_and_keeps_rows(self):
        path = self.root / "old.db"
        db = sqlite3.connect(path)
        db.execute("CREATE TABLE capture_meta (path TEXT PRIMARY KEY, title TEXT NOT NULL DEFAULT '', reference TEXT "
                   "NOT NULL DEFAULT '', description TEXT NOT NULL DEFAULT '', source TEXT NOT NULL DEFAULT '', "
                   "created REAL NOT NULL, updated REAL NOT NULL)")
        db.execute("INSERT INTO capture_meta VALUES('/x/a.ts','Old title','T-1','desc','Uploaded file',1,2)")
        db.commit()
        db.close()
        store = Store(path)
        row = store.media_meta("/x/a.ts")
        self.assertEqual(row["title"], "Old title")
        self.assertEqual((row["role"], row["tags"], row["settings"], row["raw"], row["origin"], row["sha256"]),
                         ("", [], [], {}, {}, ""))
        store.db.close()
        Store(path).db.close()  # second open: migration is idempotent

    def test_partial_update_and_legacy_setter_keep_new_fields(self):
        store = Store(self.root / "t.db")
        store.update_media_meta("/a.mov", {"title": "Master", "role": "reference", "tags": ["master", "HD"],
                                           "settings": [["encoder", "x264"]]})
        store.update_media_meta("/a.mov", {"description": "Studio master"})
        row = store.media_meta("/a.mov")
        self.assertEqual((row["title"], row["description"], row["role"]), ("Master", "Studio master", "reference"))
        store.set_capture_meta("/a.mov", "Renamed", "", "")
        row = store.capture_meta()["/a.mov"]
        self.assertEqual(row["title"], "Renamed")
        self.assertEqual(row["tags"], ["master", "HD"])
        self.assertEqual(row["settings"], [["encoder", "x264"]])
        with self.assertRaises(ValueError):
            store.update_media_meta("/a.mov", {"path": "/b"})
        store.db.close()

    def test_bulk_tags_case_insensitive_and_all_or_nothing(self):
        store = Store(self.root / "t.db")
        store.update_media_meta("/a", {"tags": ["Ladder"]})
        self.assertEqual(store.bulk_media_meta(["/a", "/b", "/a"], {"role": "encode"}, ["ladder", "x"], []), 2)
        self.assertEqual(store.media_meta("/a")["tags"], ["Ladder", "x"])
        self.assertEqual(store.media_meta("/b")["role"], "encode")
        store.bulk_media_meta(["/a"], {}, [], ["LADDER"])
        self.assertEqual(store.media_meta("/a")["tags"], ["x"])
        store.update_media_meta("/c", {"tags": [f"t{i}" for i in range(16)]})
        with self.assertRaisesRegex(ValueError, "at most 16 tags"):
            store.bulk_media_meta(["/a", "/c"], {}, ["new"], [])
        self.assertEqual(store.media_meta("/a")["tags"], ["x"])
        store.db.close()

    def test_clean_media_meta_messages(self):
        cases = [({"role": "master"}, "role must be one of: reference, encode, capture, other"),
                 ({"tags": [f"t{i}" for i in range(17)]}, "at most 16 tags"),
                 ({"tags": ["a<b"]}, 'tag "a<b" is not allowed'),
                 ({"tags": ["x" * 33]}, "is not allowed"),
                 ({"settings": [["k", "v"]] * 25}, "at most 24 encoder settings"),
                 ({"settings": [["", "v"]]}, "every encoder setting needs a name"),
                 ({"title": "x" * 121}, "title is longer than 120 characters"),
                 ({"raw": {"width": 1}}, "width and height"),
                 ({"color": "red"}, "unknown field color")]
        for data, message in cases:
            with self.subTest(data=str(data)[:40]), self.assertRaisesRegex(ValueError, message):
                clean_media_meta(data)
        clean = clean_media_meta({"title": " A\x07 ", "tags": ["HD", "hd", " ladder  2026 "],
                                  "settings": [{"key": "preset", "value": "medium"}, ["", ""]],
                                  "raw": {"width": 1920, "height": 1080, "pix_fmt": "yuv420p", "fps": "30000/1001"}})
        self.assertEqual(clean, {"title": "A", "tags": ["HD", "ladder 2026"], "settings": [["preset", "medium"]],
                                 "raw": {"width": 1920, "height": 1080, "pix_fmt": "yuv420p", "fps": "30000/1001",
                                         "scan": "progressive"}})
        self.assertEqual(set(clean_media_meta({}, partial=False)),
                         {"title", "reference", "description", "role", "tags", "settings", "raw"})
        # the legacy cleaner stays as it was (media-catalog pins it)
        self.assertEqual(clean_capture_meta({"title": "a"}), {"title": "a", "reference": "", "description": ""})

    def test_job_snapshot_cap(self):
        self.assertEqual(clean_meta_snapshot({"title": "A", "description": "dropped", "tags": ["x"]}),
                         {"title": "A", "tags": ["x"]})
        with self.assertRaisesRegex(ValueError, "metadata snapshot too large"):
            clean_meta_snapshot({"settings": [[f"k{i}", "v" * 200] for i in range(24)]})


class LibraryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        real_captures = self.root / "real-captures"
        real_captures.mkdir()
        (self.root / "captures").symlink_to(real_captures)        # a symlinked root: listing joins on resolved paths
        self.manager = make_manager(self.root, self.root / "captures")
        self.roots = LibraryRoots(self.manager, self.root / "pq")
        self.roots.ensure()
        self.library = Library(self.manager, self.roots)
        self.pq = FakePq()
        self.library.in_use.append(pq_in_use(self.pq))
        self.files = {}
        for key, relative, size in [("capture", "captures/rec.ts", 10), ("upload", "captures/uploads/up.ts", 20),
                                    ("ref", "pq/references/master.mov", 30), ("enc", "pq/outputs/enc.mp4", 40),
                                    ("inbox_enc", "pq/inbox/encodes/new.mxf", 50),
                                    ("inbox_top", "pq/inbox/loose.mov", 5),
                                    ("hidden", "pq/inbox/.x.mov", 1), ("part", "pq/inbox/other/y.mov.part", 1),
                                    ("staging", "pq/inbox/.staging/z.mov", 1), ("text", "pq/references/notes.txt", 1)]:
            path = self.root / relative
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"x" * size)
            self.files[key] = path.resolve()
            time.sleep(0.01)

    def tearDown(self):
        self.manager.store.db.close()
        self.tmp.cleanup()

    def test_listing_roles_kinds_and_resolved_join(self):
        # TS Analyzer stored the title under the resolved path; the listing walks the symlinked root.
        self.manager.store.set_capture_meta(str(self.files["capture"]), "Morning capture", "INC-1", "")
        listing = self.library.list()
        names = [item["name"] for item in listing["files"]]
        self.assertEqual(names, ["loose.mov", "new.mxf", "enc.mp4", "master.mov", "up.ts", "rec.ts"])
        by_name = {item["name"]: item for item in listing["files"]}
        self.assertEqual(by_name["rec.ts"]["meta"]["title"], "Morning capture")
        self.assertEqual(by_name["rec.ts"]["path"], str(self.files["capture"]))
        self.assertEqual({n: by_name[n]["meta"]["effective_role"] for n in by_name},
                         {"loose.mov": "", "new.mxf": "encode", "enc.mp4": "encode", "master.mov": "reference",
                          "up.ts": "", "rec.ts": "capture"})
        self.assertEqual(by_name["up.ts"]["root"], "uploads")             # most specific root wins
        self.assertEqual(by_name["rec.ts"]["delete_api"], "/api/capture")
        self.assertEqual(by_name["up.ts"]["delete_api"], "/api/library/file")
        self.assertEqual(by_name["master.mov"]["kinds"], {"ts": False, "pq": True})
        self.assertEqual(by_name["rec.ts"]["kinds"], {"ts": True, "pq": True})
        # cycle 27: pq/references and pq/outputs are TS roots (TS-family files there are TS-visible); the inbox too (2.8.2)
        self.assertEqual({r["id"]: r["kinds"]["ts"] for r in listing["roots"]},
                         {"captures": True, "uploads": True, "pq-references": True, "pq-outputs": True,
                          "pq-inbox": True})
        self.assertEqual([r["id"] for r in listing["roots"]],
                         ["captures", "uploads", "pq-references", "pq-outputs", "pq-inbox"])
        self.assertEqual(listing["facets"]["roles"]["capture"], 1)
        self.assertEqual([i["name"] for i in self.library.list(kind="ts")["files"]], ["up.ts", "rec.ts"])
        self.assertEqual(len(self.library.list(kind="pq")["files"]), 6)
        limited = self.library.list(limit=2)
        self.assertTrue(limited["truncated"])
        self.assertEqual(len(limited["files"]), 2)

    def test_filters_and_facets(self):
        self.library.put_meta({"path": str(self.files["enc"]), "title": "Ladder 8M", "tags": ["Ladder", "x264"],
                               "settings": [["preset", "veryslow"]]})
        self.library.bulk_meta({"paths": [str(self.files["inbox_enc"])], "tags_add": ["ladder"], "role": "other"})
        listing = self.library.list()
        self.assertEqual(listing["facets"]["tags"], [["Ladder", 2], ["x264", 1]])
        self.assertEqual([i["name"] for i in self.library.list(tag="LADDER")["files"]], ["new.mxf", "enc.mp4"])
        self.assertEqual([i["name"] for i in self.library.list(q="veryslow")["files"]], ["enc.mp4"])
        self.assertEqual([i["name"] for i in self.library.list(role="other")["files"]], ["new.mxf"])
        self.assertEqual([i["name"] for i in self.library.list(role="none")["files"]], ["loose.mov", "up.ts"])
        self.assertEqual([i["name"] for i in self.library.list(root_id="pq-outputs")["files"]], ["enc.mp4"])
        with self.assertRaisesRegex(ValueError, "unknown library location"):
            self.library.list(root_id="nowhere")
        meta = self.library.meta(str(self.files["enc"]))
        self.assertEqual((meta["title"], meta["effective_role"]), ("Ladder 8M", "encode"))
        self.assertIsNone(self.library.meta(str(self.files["ref"])))
        with self.assertRaisesRegex(ValueError, "unknown field color"):
            self.library.put_meta({"path": str(self.files["enc"]), "color": 1})
        with self.assertRaisesRegex(ValueError, "outside the media library"):
            self.library.put_meta({"path": "/etc/passwd", "title": "x"})
        with self.assertRaisesRegex(ValueError, "outside the media library"):
            self.library.put_meta({"path": str(self.root / "pq/inbox/.staging/z.mov"), "title": "x"})

    def test_delete_rules(self):
        with self.assertRaisesRegex(ValueError, "DELETE /api/capture"):
            self.library.delete(str(self.files["capture"]))
        with self.assertRaisesRegex(ValueError, "only media files"):
            self.library.delete(str(self.files["text"]))
        link = self.root / "pq/outputs/link.mp4"
        link.symlink_to(self.files["enc"])
        with self.assertRaisesRegex(ValueError, "links are not deleted"):
            self.library.delete(str(link))
        link.unlink()
        self.pq.jobs = [{"status": "running", "reference": {"path": str(self.files["ref"])},
                         "output": {"path": str(self.files["enc"])}}]
        with self.assertRaisesRegex(ValueError, "picture-quality comparison"):
            self.library.delete(str(self.files["enc"]))
        self.pq.jobs[0]["status"] = "complete"
        self.library.put_meta({"path": str(self.files["enc"]), "title": "gone soon"})
        result = self.library.delete(str(self.files["enc"]))
        self.assertEqual(result, {"deleted": True, "path": str(self.files["enc"]), "bytes": 40})
        self.assertFalse(self.files["enc"].exists())
        self.assertIsNone(self.manager.store.media_meta(str(self.files["enc"])))
        self.assertEqual(self.library.delete(str(self.files["upload"]))["bytes"], 20)

    def test_snapshot(self):
        self.library.put_meta({"path": str(self.files["ref"]), "title": "Master", "tags": ["m"]})
        self.assertEqual(self.library.snapshot(str(self.files["ref"])),
                         {"title": "Master", "role": "reference", "tags": ["m"], "settings": []})
        self.assertIsNone(self.library.snapshot("/nope.mov"))

    def test_http_routes(self):
        from streamscope.app import ApiHandler

        class Handler(ApiHandler):
            pass

        Handler.manager, Handler.library = self.manager, self.library
        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        connection = HTTPConnection("127.0.0.1", server.server_port, timeout=5)

        def call(method, path, body=None, content_type="application/json"):
            headers = {"Content-Type": content_type} if body is not None else {}
            connection.request(method, path, json.dumps(body) if body is not None else None, headers)
            response = connection.getresponse()
            return response.status, json.loads(response.read() or b"null")

        try:
            status, body = call("GET", "/api/library?kind=pq&limit=2")
            self.assertEqual((status, len(body["files"]), body["truncated"]), (200, 2, True))
            enc = str(self.files["enc"])
            status, body = call("PUT", "/api/library/meta", {"path": enc, "title": "Ladder", "role": "encode",
                                                             "tags": ["a"]})
            self.assertEqual((status, body["title"], body["tags"], body["path"]), (200, "Ladder", ["a"], enc))
            self.assertEqual(call("PUT", "/api/library/meta", {"path": enc, "title": "x"}, "text/plain")[0], 400)
            status, body = call("PUT", "/api/library/meta", {"path": enc, "role": "boss"})
            self.assertEqual((status, body["error"]), (400, "role must be one of: reference, encode, capture, other"))
            status, body = call("GET", "/api/library/meta?path=" + enc)
            self.assertEqual(body["title"], "Ladder")
            self.assertEqual(call("POST", "/api/library/meta/bulk", {"paths": [enc], "tags_add": ["b"]}),
                             (200, {"updated": 1}))
            # TS Analyzer's old endpoint edits the same row and never clears the new fields
            up = str(self.files["upload"])
            self.manager.store.update_media_meta(up, {"tags": ["keep"]})
            self.assertEqual(call("POST", "/api/capture/meta", {"path": up, "title": "From TS Analyzer"})[0], 200)
            listed = {i["path"]: i for i in call("GET", "/api/library")[1]["files"]}
            self.assertEqual((listed[up]["meta"]["title"], listed[up]["meta"]["tags"]), ("From TS Analyzer", ["keep"]))
            files = call("GET", "/api/files")[1]["files"]
            self.assertEqual(next(f for f in files if f["name"] == "up.ts")["meta"]["tags"], ["keep"])
            self.assertEqual(call("DELETE", "/api/library/file", {"path": enc})[1]["deleted"], True)
            self.assertEqual(call("DELETE", "/api/library/file", {"path": enc})[0], 400)
        finally:
            connection.close()
            server.shutdown()
            server.server_close()


if __name__ == "__main__":
    unittest.main()
