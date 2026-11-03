"""Janitor: expiry, finishing stuck uploads, orphan and legacy `.part` sweeps, row retention, one replica per tick."""
from __future__ import annotations

import os
import shutil
import tempfile
import time
import uuid
from pathlib import Path

from media_catalog.config import Config
from media_catalog.janitor import Janitor
from media_catalog.store import PgStore

from .helpers import PgCase, Service, new_store, pg_url

TUS = {"Tus-Resumable": "1.0.0"}


class JanitorTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-jan-")).resolve()
        self.store = new_store()
        self.svc = Service(self.tmp, self.store)
        self.j = Janitor(self.store, self.svc.app.tus)
        self.staging = self.svc.mount / ".staging"

    def tearDown(self):
        self.svc.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def new_upload(self, length, filename="j.ts", **meta):
        import base64
        md = ", ".join(f"{k} {base64.b64encode(v.encode()).decode()}" for k, v in {"filename": filename, **meta}.items())
        status, headers, body = self.svc.req("POST", "/v1/uploads", headers={**TUS, "Upload-Length": str(length), "Upload-Metadata": md})
        assert status == 201, body
        return headers["location"].rsplit("/", 1)[1]

    def row(self, uid):
        return self.store.get_upload(uid)

    def backdate(self, uid, seconds=120):
        self.store.sql("UPDATE uploads SET updated = now() - make_interval(secs => %s) WHERE id=%s", (seconds, uid))

    def test_expires_receiving_rows_and_unlinks_parts(self):
        uid = self.new_upload(100)
        self.store.sql("UPDATE uploads SET expires = now() - interval '1 minute' WHERE id=%s", (uid,))
        self.assertEqual(self.j.run_once()["expired"], 1)
        self.assertEqual(self.row(uid)["status"], "terminated")
        self.assertFalse((self.staging / f"{uid}.part").exists())
        self.assertEqual(self.j.run_once()["expired"], 0)                              # idempotent

    def test_finishes_an_upload_stuck_after_the_rename(self):
        """Crash between `stored` and the end of finalise: the janitor completes it (the part may or may not have been renamed)."""
        for renamed in (False, True):
            name = f"stuck{int(renamed)}.ts"
            uid = self.new_upload(188, filename=name, title="Stuck")
            part = self.staging / f"{uid}.part"
            part.write_bytes(b"\x47" * 188)
            self.store.set_stored(uid, str(self.svc.uploads / name), 188)
            if renamed:
                os.replace(part, self.svc.uploads / name)
            self.backdate(uid)
            self.assertEqual(self.j.run_once()["finalised"], 1, name)
            self.assertEqual(self.row(uid)["status"], "complete")
            self.assertEqual((self.svc.uploads / name).read_bytes(), b"\x47" * 188)
            self.assertEqual(self.store.get_meta(str(self.svc.uploads / name))["source"], "Uploaded file")
            self.assertEqual(self.j.run_once()["finalised"], 0)                         # nothing left to do
        self.assertEqual(list(self.staging.iterdir()), [])

    def test_stored_row_with_no_file_anywhere_is_failed(self):
        uid = self.new_upload(188, filename="lost.ts")
        self.store.set_stored(uid, str(self.svc.uploads / "lost.ts"), 188)
        os.unlink(self.staging / f"{uid}.part")
        self.backdate(uid)
        self.j.run_once()
        self.assertEqual(self.row(uid)["status"], "failed")

    def test_finishes_a_complete_receiving_upload_without_lease_and_leaves_partial_ones(self):
        full, partial = self.new_upload(188, filename="full.ts"), self.new_upload(188, filename="half.ts")
        (self.staging / f"{full}.part").write_bytes(b"\x47" * 188)
        (self.staging / f"{partial}.part").write_bytes(b"\x47" * 100)
        self.backdate(full), self.backdate(partial)
        self.assertEqual(self.j.run_once()["finalised"], 1)
        self.assertEqual((self.row(full)["status"], self.row(partial)["status"]), ("complete", "receiving"))
        # a live lease protects a receiving row
        leased = self.new_upload(188, filename="leased.ts")
        (self.staging / f"{leased}.part").write_bytes(b"\x47" * 188)
        self.store.lease(leased, "pod:x", 60)
        self.backdate(leased)
        self.assertEqual(self.j.run_once()["finalised"], 0)

    def test_orphan_parts(self):
        live = self.new_upload(100)
        old_orphan, young_orphan = uuid.uuid4(), uuid.uuid4()
        for name in (f"{live}.part", f"{old_orphan}.part", f"{young_orphan}.part", "notes.txt", "not-a-uuid.part"):
            (self.staging / name).write_bytes(b"x")
        long_ago = time.time() - 2 * 3600
        for name in (f"{live}.part", f"{old_orphan}.part", "notes.txt", "not-a-uuid.part"):
            os.utime(self.staging / name, (long_ago, long_ago))
        self.assertEqual(self.j.run_once()["orphans"], 1)
        self.assertEqual(sorted(p.name for p in self.staging.iterdir()),
                         sorted([f"{live}.part", f"{young_orphan}.part", "notes.txt", "not-a-uuid.part"]))

    def test_legacy_part_files_in_uploads(self):
        old, young, real = (self.svc.uploads / ".a.ts.part"), (self.svc.uploads / ".b.ts.part"), (self.svc.uploads / "c.ts")
        for p in (old, young, real):
            p.write_bytes(b"x")
        long_ago = time.time() - 25 * 3600
        os.utime(old, (long_ago, long_ago))
        os.utime(real, (long_ago, long_ago))
        self.assertEqual(self.j.run_once()["legacy_parts"], 1)
        self.assertEqual(sorted(p.name for p in self.svc.uploads.iterdir()), [".b.ts.part", "c.ts"])

    def test_old_final_rows_are_purged_after_seven_days(self):
        done, live = self.new_upload(100, filename="p.ts"), self.new_upload(100, filename="q.ts")
        self.svc.req("DELETE", f"/v1/uploads/{done}", headers=TUS)
        self.store.sql("UPDATE uploads SET updated = now() - interval '8 days' WHERE id IN (%s, %s)", (done, live))
        self.assertEqual(self.j.run_once()["purged"], 1)
        self.assertIsNone(self.row(done))
        self.assertIsNotNone(self.row(live))

    def test_one_replica_per_tick(self):
        with self.store.advisory("media-catalog:janitor") as got:
            self.assertTrue(got)
            self.assertIsNone(self.j.tick())
        self.assertIsNotNone(self.j.tick())
