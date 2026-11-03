"""DELETE /api/capture and DELETE /v1/files: validation as legacy, in-use checkers, delegation to legacy-core with its answer
passed through byte for byte, 503 when legacy-core is down."""
from __future__ import annotations

import json
import shutil
import tempfile
from pathlib import Path
from urllib.parse import quote, urlsplit, parse_qs

from .helpers import FakeHttp, PgCase, Service, dead_url, make_ts, new_store

RECORDING = {"error": "stop the active recording before deleting it"}


class DeleteTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-del-")).resolve()
        self.store = new_store()
        self.answer = None
        self.legacy = FakeHttp(self.legacy_handler)
        self.checkers = []
        self.svc = self.service()

    def service(self, **env):
        env = {"CAT_LEGACY_URL": self.legacy.url, **env}
        svc = Service(self.tmp, self.store, env)
        return svc

    def legacy_handler(self, method, path, body):
        if method == "DELETE" and path == "/api/capture":
            doc = json.loads(body)
            if self.answer:
                return self.answer
            p = Path(doc["path"])
            size = p.stat().st_size
            p.unlink()
            return 200, b'{"deleted":true,"path":' + json.dumps(str(p)).encode() + b',"bytes":' + str(size).encode() + b"}"
        return 404, {"error": "not found"}

    def tearDown(self):
        self.svc.stop()
        self.legacy.stop()
        for c in self.checkers:
            c.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def capture(self, name="a.ts", title="T"):
        p = make_ts(self.svc.captures / name)
        self.store.set_capture_meta(str(p), title, "", "", None)
        return p

    def delete(self, p, via="body"):
        if via == "body":
            return self.svc.req("DELETE", "/api/capture", {"path": str(p)})
        return self.svc.req("DELETE", "/v1/files?path=" + quote(str(p), safe=""))

    def test_delegated_delete_passes_legacy_answer_through_verbatim(self):
        p = self.capture()
        status, headers, body = self.delete(p)
        self.assertEqual(status, 200)
        self.assertEqual(body, b'{"deleted":true,"path":' + json.dumps(str(p)).encode() + b',"bytes":1880}')
        self.assertFalse(p.exists())
        self.assertIsNone(self.store.get_meta(str(p)))                       # catalog metadata removed after legacy's 200
        self.assertEqual(self.legacy.requests, [("DELETE", "/api/capture", json.dumps({"path": str(p)}).encode())])
        self.assertEqual(headers["x-served-by"], "media-catalog")

    def test_v1_delete_is_the_same(self):
        p = self.capture("v1.ts")
        status, _, body = self.delete(p, via="query")
        self.assertEqual((status, json.loads(body)["deleted"]), (200, True))
        self.assertFalse(p.exists())

    def test_legacy_400_is_passed_through_and_nothing_changes(self):
        p = self.capture()
        self.answer = (400, json.dumps(RECORDING).encode())
        status, _, body = self.delete(p)
        self.assertEqual((status, json.loads(body)), (400, RECORDING))
        self.assertTrue(p.exists())
        self.assertIsNotNone(self.store.get_meta(str(p)))
        self.answer = (400, b'{"error":"wait for the running analysis to finish before deleting this capture"}')
        self.assertEqual(json.loads(self.delete(p)[2])["error"], "wait for the running analysis to finish before deleting this capture")

    def test_validation_errors_do_not_reach_legacy(self):
        c = self.svc.captures
        make_ts(c / "sub" / "n.ts")
        make_ts(self.svc.uploads / "u.ts")
        (c / "notes.txt").write_text("x")
        real = self.capture("real.ts")
        (c / "link.ts").symlink_to(real)
        cases = {
            c / "sub" / "n.ts": "only files directly inside the capture directory can be deleted",
            self.svc.uploads / "u.ts": "only files directly inside the capture directory can be deleted",
            c / "link.ts": "only files directly inside the capture directory can be deleted",
            c / "notes.txt": "capture file does not exist or is not a transport stream",
            c / "gone.ts": "capture file does not exist or is not a transport stream",
        }
        for path, error in cases.items():
            for via in ("body", "query"):
                status, _, body = self.delete(path, via)
                self.assertEqual((status, json.loads(body)["error"]), (400, error), (path, via))
        status, _, body = self.svc.req("DELETE", "/api/capture", {})
        self.assertEqual((status, json.loads(body)), (400, {"error": "'path'"}))
        self.assertEqual(self.legacy.requests, [])

    def test_legacy_down_gives_503_and_deletes_nothing(self):
        p = self.capture()
        svc = self.service(CAT_LEGACY_URL=dead_url())
        try:
            status, _, body = svc.req("DELETE", "/api/capture", {"path": str(p)})
        finally:
            svc.stop()
        self.assertEqual((status, json.loads(body)), (503, {"error": "legacy-core is unavailable; try again"}))
        self.assertTrue(p.exists())
        self.assertIsNotNone(self.store.get_meta(str(p)))

    def test_legacy_5xx_gives_503(self):
        p = self.capture()
        self.answer = (500, b"boom")
        status, _, body = self.delete(p)
        self.assertEqual((status, json.loads(body)["error"]), (503, "legacy-core is unavailable; try again"))
        self.assertTrue(p.exists())

    def test_in_use_checkers(self):
        p = self.capture()
        seen = []

        def busy(method, path, body):
            seen.append(path)
            return 200, {"in_use": True, "reason": "wait for the running analysis to finish before deleting this capture"}

        def free(method, path, body):
            seen.append(path)
            return 200, {"in_use": False, "reason": ""}

        a, b = FakeHttp(free), FakeHttp(busy)
        self.checkers += [a, b]
        svc = self.service(CAT_INUSE_URLS=json.dumps([a.url, b.url]))
        try:
            status, _, body = svc.req("DELETE", "/api/capture", {"path": str(p)})
            self.assertEqual((status, json.loads(body)["error"]),
                             (400, "wait for the running analysis to finish before deleting this capture"))
            self.assertEqual(self.legacy.requests, [])
            self.assertTrue(p.exists())
            self.assertEqual(len(seen), 2)
            for path in seen:
                u = urlsplit(path)
                self.assertEqual((u.path, parse_qs(u.query)["path"]), ("/v1/in-use", [str(p)]))
        finally:
            svc.stop()
        svc = self.service(CAT_INUSE_URLS=json.dumps([a.url]))             # all free: the delete goes ahead
        try:
            self.assertEqual(svc.req("DELETE", "/api/capture", {"path": str(p)})[0], 200)
        finally:
            svc.stop()
        self.assertFalse(p.exists())

    def test_checker_unreachable_or_broken_gives_503(self):
        p = self.capture()
        svc = self.service(CAT_INUSE_URLS=json.dumps([dead_url()]))
        try:
            status, _, body = svc.req("DELETE", "/api/capture", {"path": str(p)})
        finally:
            svc.stop()
        self.assertEqual(status, 503)
        self.assertEqual(json.loads(body)["error"], "127.0.0.1 is unavailable; try again")
        bad = FakeHttp(lambda m, pth, b: (500, {"x": 1}))
        self.checkers.append(bad)
        svc = self.service(CAT_INUSE_URLS=json.dumps([bad.url]))
        try:
            self.assertEqual(svc.req("DELETE", "/api/capture", {"path": str(p)})[0], 503)
        finally:
            svc.stop()
        self.assertTrue(p.exists())
        self.assertEqual(self.legacy.requests, [])
