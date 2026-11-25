"""Cycle 16a: legacy off (CAT_LEGACY_URL empty). DELETE /api/capture unlinks in the catalog with legacy's answer shape;
the importer and the metadata write-through do nothing and never open a connection."""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote

from .helpers import FakeHttp, PgCase, Service, dead_url, make_ts, new_store


class LegacyOffTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-off-")).resolve()
        self.store = new_store()
        self.legacy = FakeHttp(lambda m, p, b: (500, {"error": "must not be called"}))
        self.checkers = []
        self.svc = self.service()

    def service(self, **env):
        return Service(self.tmp, self.store, {"CAT_LEGACY_URL": "", **env})

    def tearDown(self):
        self.svc.stop()
        self.legacy.stop()
        for c in self.checkers:
            c.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def capture(self, name="a.ts"):
        p = make_ts(self.svc.captures / name)
        self.store.set_capture_meta(str(p), "T", "", "", None)
        return p

    def test_legacy_client_is_disabled(self):
        self.assertFalse(self.svc.app.legacy.enabled)
        self.assertFalse(self.svc.app.importer.enabled)

    def test_delete_unlinks_and_answers_like_legacy(self):
        for via in ("body", "query"):
            p = self.capture(f"{via}.ts")
            if via == "body":
                status, headers, body = self.svc.req("DELETE", "/api/capture", {"path": str(p)})
            else:
                status, headers, body = self.svc.req("DELETE", "/v1/files?path=" + quote(str(p), safe=""))
            self.assertEqual(status, 200)
            self.assertEqual(body, b'{"deleted":true,"path":' + json.dumps(str(p)).encode() + b',"bytes":1880}')
            self.assertFalse(p.exists())
            self.assertIsNone(self.store.get_meta(str(p)))
            self.assertEqual(headers["x-served-by"], "media-catalog")

    def test_validation_errors_unchanged(self):
        c = self.svc.captures
        make_ts(c / "sub" / "n.ts")
        (c / "notes.txt").write_text("x")
        real = self.capture("real.ts")
        (c / "link.ts").symlink_to(real)
        cases = {
            c / "sub" / "n.ts": "only files directly inside the capture directory can be deleted",
            c / "link.ts": "only files directly inside the capture directory can be deleted",
            c / "notes.txt": "capture file does not exist or is not a transport stream",
            c / "gone.ts": "capture file does not exist or is not a transport stream",
        }
        for path, error in cases.items():
            status, _, body = self.svc.req("DELETE", "/api/capture", {"path": str(path)})
            self.assertEqual((status, json.loads(body)["error"]), (400, error), path)
        self.assertEqual(self.svc.req("DELETE", "/api/capture", {})[0], 400)
        self.assertTrue(real.exists())

    def test_in_use_checker_still_blocks(self):
        reason = "wait for the running analysis to finish before deleting this capture"
        busy = FakeHttp(lambda m, p, b: (200, {"in_use": True, "reason": reason}))
        self.checkers.append(busy)
        svc = self.service(CAT_INUSE_URLS=json.dumps([busy.url]))
        try:
            p = self.capture()
            status, _, body = svc.req("DELETE", "/api/capture", {"path": str(p)})
        finally:
            svc.stop()
        self.assertEqual((status, json.loads(body)), (400, {"error": reason}))
        self.assertTrue(p.exists())
        self.assertIsNotNone(self.store.get_meta(str(p)))

    def test_checker_down_is_503_and_keeps_file(self):
        svc = self.service(CAT_INUSE_URLS=json.dumps([dead_url()]))
        try:
            p = self.capture()
            status, _, body = svc.req("DELETE", "/api/capture", {"path": str(p)})
        finally:
            svc.stop()
        self.assertEqual((status, json.loads(body)["error"]), (503, "127.0.0.1 is unavailable; try again"))
        self.assertTrue(p.exists())

    def test_importer_does_nothing(self):
        self.assertFalse(self.svc.app.importer.due_on_demand(1e12))
        svc = self.service(CAT_IMPORT_INTERVAL_S="10")          # a positive interval alone must not enable it
        try:
            self.assertFalse(svc.app.importer.enabled)
            svc.app.importer.start()
            self.assertIsNone(svc.app.importer.thread)
        finally:
            svc.stop()

    def test_write_through_does_nothing(self):
        wt = self.svc.app.writethrough
        wt.start()
        self.assertIsNone(wt.thread)
        p = self.capture()
        status, _, _ = self.svc.req("POST", "/api/capture/meta",
                                    {"path": str(p), "title": "new", "reference": "", "description": ""})
        self.assertEqual(status, 200)
        self.assertEqual(wt.pending(), 0)
        self.assertEqual(self.store.get_meta(str(p))["title"], "new")
        self.assertEqual(self.legacy.requests, [])

    def test_legacy_set_keeps_delegation(self):
        """Control: with a URL the unlink is still delegated (the fake answers 500 -> 503, file stays)."""
        svc = self.service(CAT_LEGACY_URL=self.legacy.url)
        try:
            p = self.capture()
            status, _, body = svc.req("DELETE", "/api/capture", {"path": str(p)})
        finally:
            svc.stop()
        self.assertEqual((status, json.loads(body)["error"]), (503, "legacy-core is unavailable; try again"))
        self.assertTrue(p.exists())
