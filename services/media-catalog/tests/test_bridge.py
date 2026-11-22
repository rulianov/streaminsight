"""capture_meta bridge until cycle 12: importer from legacy-core GET /api/files, on-demand import, write-through, and /v1 reads."""
from __future__ import annotations

import json
import os
import shutil
import tempfile
import time
from pathlib import Path
from urllib.parse import quote

from media_catalog.legacy import Counters, Importer, LegacyClient, WriteThrough

from .helpers import FakeHttp, PgCase, Service, dead_url, make_ts, new_store, wait_for


def meta(path, title="", reference="", description="", source="", created=100.0, updated=100.0):
    return {"path": str(path), "title": title, "reference": reference, "description": description, "source": source,
            "created": created, "updated": updated}


class ImporterRulesTest(PgCase):
    def setUp(self):
        self.store = new_store()

    def tearDown(self):
        self.store.drop()

    def test_newer_wins_older_is_ignored(self):
        self.assertEqual(self.store.import_meta([meta("/p/a.ts", "v1", updated=100.0)]), 1)
        self.assertEqual(self.store.import_meta([meta("/p/a.ts", "v2", updated=200.0)]), 1)
        self.assertEqual(self.store.get_meta("/p/a.ts")["title"], "v2")
        self.assertEqual(self.store.import_meta([meta("/p/a.ts", "old", updated=150.0)]), 0)
        self.assertEqual(self.store.import_meta([meta("/p/a.ts", "same", updated=200.0)]), 0)
        self.assertEqual(self.store.get_meta("/p/a.ts")["title"], "v2")

    def test_empty_source_keeps_and_created_keeps_the_earliest(self):
        self.store.import_meta([meta("/p/u.ts", "t", source="Uploaded file", created=50.0, updated=100.0)])
        self.store.import_meta([meta("/p/u.ts", "t2", source="", created=300.0, updated=200.0)])
        row = self.store.get_meta("/p/u.ts")
        self.assertEqual((row["title"], row["source"], row["created"], row["updated"]), ("t2", "Uploaded file", 50.0, 200.0))
        self.store.import_meta([meta("/p/u.ts", "t3", source="Recording", created=10.0, updated=300.0)])
        row = self.store.get_meta("/p/u.ts")
        self.assertEqual((row["source"], row["created"]), ("Recording", 10.0))

    def test_key_set_equals_legacy_row_shape(self):
        self.store.import_meta([meta("/p/a.ts", "t")])
        self.assertEqual(list(self.store.get_meta("/p/a.ts")), ["path", "title", "reference", "description", "source", "created", "updated",
                                                              "role", "tags", "settings", "raw", "origin", "sha256", "sha256_size", "sha256_mtime"])


class BridgeTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-br-")).resolve()
        self.store = new_store()
        self.files = []                  # what the fake legacy-core lists
        self.posts = []
        self.post_status = [200]
        self.legacy = FakeHttp(self.handler)
        self.svc = Service(self.tmp, self.store, {"CAT_LEGACY_URL": self.legacy.url, "CAT_IMPORT_INTERVAL_S": "10"}, start_threads=True)
        self.svc.app.writethrough.backoff = (0.05, 0.05, 0.05)

    def handler(self, method, path, body):
        if method == "GET" and path == "/api/files":
            return 200, {"roots": [], "files": self.files}
        if method == "POST" and path == "/api/capture/meta":
            self.posts.append(json.loads(body))
            return (self.post_status.pop(0) if len(self.post_status) > 1 else self.post_status[0]), {"ok": True}
        return 404, {}

    def tearDown(self):
        self.svc.stop()
        self.legacy.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_import_once_upserts_only_files_with_meta(self):
        a = make_ts(self.svc.captures / "a.ts")
        self.files = [{"path": str(a), "meta": meta(a, "from legacy", "R")}, {"path": "/x/b.ts", "meta": None}]
        self.assertEqual(self.svc.app.importer.import_once(), 1)
        self.assertEqual(self.store.get_meta(str(a))["title"], "from legacy")
        self.assertIsNone(self.store.get_meta("/x/b.ts"))
        self.assertEqual(self.store.sync_state()["rows"], 1)
        self.assertEqual(self.svc.app.counters.snapshot()["import_ok"], 1)

    def test_import_failure_is_counted_and_never_raises(self):
        svc = Service(self.tmp / "other", self.store, {"CAT_LEGACY_URL": dead_url(), "CAT_IMPORT_INTERVAL_S": "10"})
        try:
            self.assertIsNone(svc.app.importer.import_once())
            self.assertEqual(svc.app.counters.snapshot()["import_fail"], 1)
        finally:
            svc.stop()

    def test_first_listing_shows_a_fresh_titled_recording(self):
        """Legacy-core titled a recording that the catalog has never seen: on-demand import before answering."""
        a = make_ts(self.svc.captures / "fresh.ts")
        self.files = [{"path": str(a), "meta": meta(a, "Fresh recording", "REC-1", updated=time.time())}]
        status, doc, _ = self.svc.j("GET", "/api/files")
        item = doc["files"][0]
        self.assertEqual((status, item["name"], item["meta"]["title"]), (200, "fresh.ts", "Fresh recording"))
        self.assertEqual([r for r in self.legacy.requests if r[1] == "/api/files"].__len__(), 1)
        # not due again until a newer file shows up (same mtime < last_ok): no extra legacy call
        os.utime(a, (time.time() - 100, time.time() - 100))
        self.svc.j("GET", "/api/files")
        self.assertEqual(len([r for r in self.legacy.requests if r[1] == "/api/files"]), 1)

    def test_dead_legacy_does_not_slow_or_fail_listings(self):
        svc = Service(self.tmp / "dead", self.store, {"CAT_LEGACY_URL": dead_url(), "CAT_IMPORT_INTERVAL_S": "10"})
        try:
            make_ts(svc.captures / "a.ts")
            started = time.monotonic()
            for _ in range(5):
                status, doc, _ = svc.j("GET", "/api/files")
                self.assertEqual((status, len(doc["files"])), (200, 1))
            self.assertLess(time.monotonic() - started, 3.0)
            self.assertEqual(svc.app.counters.snapshot()["import_fail"], 1)       # backoff: only the first listing tried
        finally:
            svc.stop()

    def test_catalog_write_is_written_through(self):
        a = make_ts(self.svc.captures / "a.ts")
        status, row, _ = self.svc.j("POST", "/api/capture/meta", {"path": str(a), "title": "T", "reference": "R", "description": "D"})
        self.assertEqual(status, 200)
        self.assertTrue(wait_for(lambda: len(self.posts) == 1))
        self.assertEqual(self.posts[0], {"path": str(a), "title": "T", "reference": "R", "description": "D"})

    def test_write_through_retries_then_gives_up(self):
        a = make_ts(self.svc.captures / "a.ts")
        self.post_status[:] = [500, 500, 200]
        self.svc.j("POST", "/api/capture/meta", {"path": str(a), "title": "T"})
        self.assertTrue(wait_for(lambda: len(self.posts) == 3))
        self.assertTrue(wait_for(lambda: self.svc.app.counters.snapshot().get("writethrough_ok") == 1))
        self.post_status[:] = [500]
        self.svc.j("POST", "/api/capture/meta", {"path": str(a), "title": "T2"})
        self.assertTrue(wait_for(lambda: self.svc.app.counters.snapshot().get("writethrough_fail") == 1, timeout=8))
        self.assertEqual(len(self.posts), 3 + 4)                              # first try + 3 retries
        self.assertEqual(self.store.get_meta(str(a))["title"], "T2")           # the catalog keeps its own value

    def test_import_never_writes_through(self):
        a = make_ts(self.svc.captures / "a.ts")
        self.files = [{"path": str(a), "meta": meta(a, "x", updated=time.time())}]
        self.svc.app.importer.import_once()
        time.sleep(0.3)
        self.assertEqual(self.posts, [])

    def test_upload_metadata_is_written_through_too(self):
        self.svc.req("POST", "/api/upload", raw=b"\x47" * 188, headers={"X-Filename": "up.ts", "X-Capture-Title": "Up"})
        self.assertTrue(wait_for(lambda: len(self.posts) == 1))
        self.assertEqual(self.posts[0]["title"], "Up")

    def test_periodic_tick_takes_the_advisory_lock(self):
        a = make_ts(self.svc.captures / "a.ts")
        self.files = [{"path": str(a), "meta": meta(a, "t")}]
        with self.store.advisory("media-catalog:import") as got:
            self.assertTrue(got)
            self.svc.app.importer.tick()                                      # another replica holds the lock
            self.assertIsNone(self.store.get_meta(str(a)))
        self.svc.app.importer.tick()
        self.assertEqual(self.store.get_meta(str(a))["title"], "t")

    def test_legacy_client_surfaces_bad_answers(self):
        client = LegacyClient(self.legacy.url)
        self.assertEqual(client.files(), {"roots": [], "files": []})
        bad = FakeHttp(lambda m, p, b: (200, {"nope": 1}))
        try:
            with self.assertRaises(OSError):
                LegacyClient(bad.url).files()
        finally:
            bad.stop()


class V1ReadTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-v1-")).resolve()
        self.store = new_store()
        self.svc = Service(self.tmp, self.store)
        make_ts(self.svc.captures / "a.ts")
        make_ts(self.svc.captures / "sub" / "n.ts")
        make_ts(self.svc.uploads / "u.ts")
        (self.svc.captures / "a.pcap").write_bytes(b"P" * 10)

    def tearDown(self):
        self.svc.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def test_v1_files_keys_and_root_filter(self):
        status, doc, _ = self.svc.j("GET", "/v1/files")
        keys = sorted(f["key"] for f in doc["files"])
        self.assertEqual((status, keys), (200, ["captures/a.ts", "captures/sub/n.ts", "uploads/u.ts"]))
        _, doc, _ = self.svc.j("GET", "/v1/files?root=uploads")
        self.assertEqual([f["key"] for f in doc["files"]], ["uploads/u.ts"])
        self.assertEqual(sorted(doc["files"][0]),
                         sorted(["deletable", "key", "mtime", "meta", "name", "path", "pcap_available", "root", "size"]))
        status, doc, _ = self.svc.j("GET", "/v1/files?root=nope")
        self.assertEqual((status, doc["error"]), (400, "root must be captures or uploads"))

    def test_v1_meta_get_put_and_resolve_and_content(self):
        p = str(self.svc.captures / "a.ts")
        q = quote(p, safe="")
        self.assertEqual(self.svc.j("GET", f"/v1/files/meta?path={q}")[:2], (200, None))
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": p, "title": "Via v1", "reference": "R"})
        self.assertEqual((status, row["title"]), (200, "Via v1"))
        self.assertEqual(row["source"], "")
        # 1.1.0: optional `source`; empty or absent keeps the stored value; bad types are a 400
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": p, "title": "Via v1", "source": "Live recording of input X (x)"})
        self.assertEqual((status, row["source"]), (200, "Live recording of input X (x)"))
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": p, "title": "Via v1"})
        self.assertEqual(row["source"], "Live recording of input X (x)")
        status, row, _ = self.svc.j("PUT", "/v1/files/meta", {"path": p, "title": "Via v1", "source": ""})
        self.assertEqual(row["source"], "Live recording of input X (x)")
        self.assertEqual(self.svc.j("PUT", "/v1/files/meta", {"path": p, "source": 5})[:2], (400, {"error": "source must be text"}))
        self.assertEqual(self.svc.j("PUT", "/v1/files/meta", {"path": p, "source": "x" * 8193})[0], 400)
        # the legacy POST ignores a `source` key (unchanged behaviour)
        status, row, _ = self.svc.j("POST", "/api/capture/meta", {"path": p, "title": "Via v1", "reference": "R", "source": "ignored"})
        self.assertEqual(row["source"], "Live recording of input X (x)")
        self.assertEqual(self.svc.j("GET", f"/v1/files/meta?path={q}")[1]["title"], "Via v1")
        status, doc, _ = self.svc.j("GET", f"/v1/resolve?path={q}")
        self.assertEqual((status, doc["key"], doc["path"], doc["size"]), (200, "captures/a.ts", p, 1880))
        self.assertIn("mtime_ns", doc)
        status, headers, body = self.svc.req("GET", f"/v1/files/content?path={q}&format=pcap")
        self.assertEqual((status, body, headers["content-type"]), (200, b"P" * 10, "application/vnd.tcpdump.pcap"))
        self.assertEqual(self.svc.j("GET", "/v1/files/meta?path=/etc/hostname")[0], 400)
        self.assertEqual(self.svc.j("GET", "/v1/resolve")[1]["error"], "path is required")
