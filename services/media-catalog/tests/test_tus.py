"""tus 1.0.0 (core, creation, expiration, termination): the state machine, offset by fstat, the PATCH lease, the atomic finish."""
from __future__ import annotations

import base64
import hashlib
import json
import os
import shutil
import socket
import tempfile
import threading
import time
import uuid
from pathlib import Path

from media_catalog.tus import Throttle, parse_metadata

from .helpers import FakeHttp, PgCase, Service, make_ts, new_store, wait_for

TUS = {"Tus-Resumable": "1.0.0"}


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def md(**kw: str) -> str:
    return ", ".join(f"{k} {b64(v)}" for k, v in kw.items())


def ts_data(size: int, seed: int = 1) -> bytes:
    """A transport-stream-looking body (0x47 every 188 bytes, 1.5.0 content check) with pseudo-random payload."""
    import random
    rnd = random.Random(seed)
    return b"".join(b"\x47" + rnd.randbytes(187) for _ in range(size // 188 + 1))[:size]


class TusBase(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-tus-")).resolve()
        self.store = new_store()
        self.analyze = FakeHttp(lambda m, p, b: (202, {"analysis_id": 42}))
        self.svc = Service(self.tmp, self.store, {"CAT_ANALYZE_URL": self.analyze.url + "/api/analyze"})
        self.extra = []

    def tearDown(self):
        self.svc.stop()
        for s in self.extra:
            s.stop()
        self.analyze.stop()
        self.store.drop()
        shutil.rmtree(self.tmp, ignore_errors=True)

    def create(self, length, svc=None, **meta):
        meta = {"filename": "clip.ts", **meta}
        status, headers, body = (svc or self.svc).req("POST", "/v1/uploads", headers={**TUS, "Upload-Length": str(length), "Upload-Metadata": md(**meta)})
        return status, headers, body

    def new_upload(self, length, svc=None, **meta):
        status, headers, body = self.create(length, svc, **meta)
        assert status == 201, (status, body)
        return headers["location"].rsplit("/", 1)[1]

    def patch(self, uid, offset, data, svc=None, extra=None):
        return (svc or self.svc).req("PATCH", f"/v1/uploads/{uid}", raw=data,
                                     headers={**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": str(offset), **(extra or {})})

    def head(self, uid, svc=None):
        status, headers, _ = (svc or self.svc).req("HEAD", f"/v1/uploads/{uid}", headers=TUS)
        return status, headers

    def row(self, uid):
        return self.store.get_upload(uid)

    def raw_patch(self, svc, uid, offset, content_length, first: bytes):
        """Open a PATCH and send only part of the body; returns the socket."""
        s = socket.create_connection(("127.0.0.1", svc.port), timeout=10)
        s.sendall((f"PATCH /v1/uploads/{uid} HTTP/1.1\r\nHost: x\r\nTus-Resumable: 1.0.0\r\nContent-Type: application/offset+octet-stream\r\n"
                   f"Upload-Offset: {offset}\r\nContent-Length: {content_length}\r\n\r\n").encode() + first)
        return s


class CreationAndHeadTest(TusBase):
    def test_options(self):
        status, headers, body = self.svc.req("OPTIONS", "/v1/uploads")
        self.assertEqual(status, 204)
        self.assertEqual((headers["tus-version"], headers["tus-extension"], headers["tus-max-size"], headers["tus-resumable"]),
                         ("1.0.0", "creation,expiration,termination", str(2 << 40), "1.0.0"))
        self.assertEqual(headers["x-si-targets"],
                         f"uploads={50 << 30},pq-references={2 << 40},pq-outputs={2 << 40},pq-inbox={2 << 40}")
        self.assertEqual(body, b"")

    def test_tus_resumable_is_required_except_options_and_info(self):
        for method, path in (("POST", "/v1/uploads"), ("HEAD", f"/v1/uploads/{uuid.uuid4()}"), ("PATCH", f"/v1/uploads/{uuid.uuid4()}"),
                             ("DELETE", f"/v1/uploads/{uuid.uuid4()}")):
            status, headers, _ = self.svc.req(method, path, headers={"Tus-Resumable": "0.2.2", "Upload-Length": "1"})
            self.assertEqual((status, headers.get("tus-version")), (412, "1.0.0"), (method, path))
        self.assertEqual(self.svc.req("POST", "/v1/uploads", headers={"Upload-Length": "1"})[0], 412)
        self.assertEqual(self.svc.req("GET", f"/v1/uploads/{uuid.uuid4()}")[0], 404)       # JSON info is not part of tus

    def test_create(self):
        status, headers, body = self.create(5000, title="T", reference="R", description="D\nE")
        self.assertEqual(status, 201)
        uid = headers["location"].rsplit("/", 1)[1]
        self.assertRegex(headers["location"], r"^/v1/uploads/[0-9a-f-]{36}$")
        self.assertEqual((headers["tus-resumable"], "upload-expires" in headers), ("1.0.0", True))
        self.assertTrue((self.svc.mount / ".staging" / f"{uid}.part").is_file())
        self.assertEqual((self.svc.mount / ".staging" / f"{uid}.part").stat().st_size, 0)
        row = self.row(uid)
        self.assertEqual((row["status"], row["length"], row["filename"], row["offset"]), ("receiving", 5000, "clip.ts", 0))
        self.assertEqual(row["meta"], {"title": "T", "reference": "R", "description": "D\nE", "analyze": True})
        self.assertEqual(self.head(uid)[1]["upload-offset"], "0")
        self.assertEqual(self.head(uid)[1]["upload-length"], "5000")

    def test_create_validation(self):
        cases = [
            (dict(length="5000", meta=md(filename=".h.ts")), 400, "unsupported capture file name"),
            (dict(length="5000", meta=md(filename="a.txt")), 400, "\u201ca.txt\u201d is not a video file"),     # 1.5.0: content decides
            (dict(length="5000", meta=md(filename="")), 400, "unsupported capture file name"),
            (dict(length="0", meta=md(filename="a.ts")), 400, "invalid upload size"),
            (dict(length="-4", meta=md(filename="a.ts")), 400, "invalid upload size"),
            (dict(length="abc", meta=md(filename="a.ts")), 400, "invalid upload size"),
            (dict(length=None, meta=md(filename="a.ts")), 400, "invalid upload size"),
            (dict(length=str((50 << 30) + 1), meta=md(filename="a.ts")), 413,
             "the file is larger than the 50.0 GiB limit of Uploads"),
            (dict(length="10", meta=md(filename="a.ts", title="t" * 121)), 400, "title is longer than 120 characters"),
            (dict(length="10", meta=md(filename="a.ts", reference="r" * 65)), 400, "reference is longer than 64 characters"),
            (dict(length="10", meta="filename !!!notbase64"), 400, "invalid Upload-Metadata"),
            (dict(length="10", meta=md(filename="a.ts"), defer="1"), 400, "Upload-Defer-Length is not supported"),
        ]
        for case, status, error in cases:
            headers = dict(TUS)
            if case["length"] is not None:
                headers["Upload-Length"] = case["length"]
            headers["Upload-Metadata"] = case["meta"]
            if case.get("defer"):
                headers["Upload-Defer-Length"] = "1"
            got, _, body = self.svc.req("POST", "/v1/uploads", headers=headers)
            self.assertEqual((got, json.loads(body)["error"]), (status, error), case)
        self.assertEqual(list((self.svc.mount / ".staging").iterdir()), [])             # nothing was created

    def test_filename_is_reduced_to_its_name_and_defaults(self):
        uid = self.new_upload(10, filename="../../a.ts")
        self.assertEqual(self.row(uid)["filename"], "a.ts")
        status, headers, _ = self.svc.req("POST", "/v1/uploads", headers={**TUS, "Upload-Length": "10"})
        self.assertEqual(self.row(headers["location"].rsplit("/", 1)[1])["filename"], "capture.ts")

    def test_head_unknown_and_bad_ids(self):
        for path in ("/v1/uploads/not-a-uuid", f"/v1/uploads/{uuid.uuid4()}", "/v1/uploads/../x", "/v1/uploads/%2e%2e%2fx", "/v1/uploads/"):
            status, _, _ = self.svc.req("HEAD", path, headers=TUS)
            self.assertEqual(status, 404, path)
        self.assertEqual(self.svc.req("GET", "/v1/uploads/..%2f..%2fx")[0], 404)

    def test_offset_comes_from_fstat_not_from_the_database(self):
        uid = self.new_upload(5000)
        with open(self.svc.mount / ".staging" / f"{uid}.part", "r+b") as f:        # bytes that reached the file, DB never told
            f.write(b"x" * 1234)
        self.assertEqual(self.row(uid)["offset"], 0)
        self.assertEqual(self.head(uid)[1]["upload-offset"], "1234")
        self.assertEqual(self.patch(uid, 0, b"y" * 10)[0], 409)
        status, headers, _ = self.patch(uid, 0, b"y" * 10)
        self.assertEqual(headers["upload-offset"], "1234")


class PatchTest(TusBase):
    def test_full_upload_in_chunks_is_atomic_and_complete(self):
        data = ts_data(3000)
        uid = self.new_upload(len(data), title="Up title", reference="R9", description="desc")
        status, headers, _ = self.patch(uid, 0, data[:1000])
        self.assertEqual((status, headers["upload-offset"]), (204, "1000"))
        self.assertFalse((self.svc.uploads / "clip.ts").exists())                      # nothing visible before the end
        self.assertEqual(self.row(uid)["offset"], 1000)
        status, headers, _ = self.patch(uid, 1000, data[1000:2500])
        self.assertEqual((status, headers["upload-offset"]), (204, "2500"))
        status, headers, _ = self.patch(uid, 2500, data[2500:])
        self.assertEqual((status, headers["upload-offset"]), (204, "3000"))
        self.assertEqual(headers["x-si-path"], str(self.svc.uploads / "clip.ts"))
        self.assertEqual(headers["x-si-analysis-id"], "42")
        self.assertEqual((self.svc.uploads / "clip.ts").read_bytes(), data)
        self.assertEqual(list((self.svc.mount / ".staging").iterdir()), [])
        row = self.row(uid)
        self.assertEqual((row["status"], row["result"]), ("complete", {"path": str(self.svc.uploads / "clip.ts"), "analysis_id": 42, "sha256": None}))
        meta = self.store.get_meta(str(self.svc.uploads / "clip.ts"))
        self.assertEqual((meta["title"], meta["reference"], meta["description"], meta["source"]), ("Up title", "R9", "desc", "Uploaded file"))
        self.assertEqual(json.loads(self.analyze.requests[-1][2]), {"path": str(self.svc.uploads / "clip.ts")})
        # the same file is listed like a legacy upload
        _, doc, _ = self.svc.j("GET", "/api/files")
        item = next(f for f in doc["files"] if f["name"] == "clip.ts")
        self.assertEqual((item["meta"]["source"], item["deletable"], item["size"]), ("Uploaded file", False, 3000))
        # info, HEAD and PATCH after completion
        _, info, _ = self.svc.j("GET", f"/v1/uploads/{uid}")
        self.assertEqual((info["status"], info["offset"], info["length"], info["path"], info["analysis_id"]),
                         ("complete", 3000, 3000, str(self.svc.uploads / "clip.ts"), 42))
        self.assertEqual(self.head(uid)[1]["upload-offset"], "3000")
        self.assertEqual(self.patch(uid, 3000, b"")[0], 204)
        self.assertEqual(self.patch(uid, 0, b"x")[0], 409)

    def test_analyze_false_and_analysis_down(self):
        uid = self.new_upload(188, filename="n.ts", analyze="false")
        status, headers, _ = self.patch(uid, 0, b"\x47" * 188)
        self.assertEqual(status, 204)
        self.assertNotIn("x-si-analysis-id", headers)
        self.assertEqual(self.analyze.requests, [])
        self.svc.app.catalog.analyzer.url = "http://127.0.0.1:1/api/analyze"
        uid = self.new_upload(188, filename="d.ts")
        status, headers, _ = self.patch(uid, 0, b"\x47" * 188)
        self.assertEqual((status, "x-si-analysis-id" in headers, "x-si-path" in headers), (204, False, True))
        row = self.row(uid)
        self.assertEqual((row["status"], row["error"]), ("complete", "analysis: analysis service unavailable"))
        self.assertTrue((self.svc.uploads / "d.ts").is_file())

    def test_overwrite_like_legacy(self):
        make_ts(self.svc.uploads / "clip.ts", 188 * 3, b"\x01")
        uid = self.new_upload(188)
        self.patch(uid, 0, b"\x47" * 188)
        self.assertEqual((self.svc.uploads / "clip.ts").read_bytes(), b"\x47" * 188)

    def test_error_statuses(self):
        uid = self.new_upload(1000)
        S = self.svc
        status, _, body = S.req("PATCH", f"/v1/uploads/{uid}", raw=b"x", headers={**TUS, "Content-Type": "application/octet-stream", "Upload-Offset": "0"})
        self.assertEqual(status, 415)
        status, _, body = S.req("PATCH", f"/v1/uploads/{uid}", raw=b"x", headers={**TUS, "Content-Type": "application/offset+octet-stream"})
        self.assertEqual((status, json.loads(body)["error"]), (400, "invalid Upload-Offset"))
        status, headers, _ = self.patch(uid, 5, b"x")
        self.assertEqual((status, headers["upload-offset"]), (409, "0"))
        status, _, body = self.patch(uid, 0, b"x" * 1001)
        self.assertEqual(status, 413)
        self.assertEqual(self.head(uid)[1]["upload-offset"], "0")                  # nothing was written
        # chunked (no Content-Length) -> 411
        s = socket.create_connection(("127.0.0.1", S.port), timeout=10)
        s.sendall((f"PATCH /v1/uploads/{uid} HTTP/1.1\r\nHost: x\r\nTus-Resumable: 1.0.0\r\nContent-Type: application/offset+octet-stream\r\n"
                   "Upload-Offset: 0\r\nTransfer-Encoding: chunked\r\n\r\n0\r\n\r\n").encode())
        self.assertIn(b" 411 ", s.recv(4096).split(b"\r\n")[0])
        s.close()
        self.assertEqual(self.svc.req("PATCH", f"/v1/uploads/{uuid.uuid4()}", raw=b"x", headers={**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": "0"})[0], 404)

    def test_lease_gives_423_and_a_dead_lease_is_taken_over(self):
        uid = self.new_upload(1000)
        self.assertTrue(self.store.lease(uid, "other-pod:abc", 15))
        status, headers, _ = self.patch(uid, 0, b"x" * 10)
        self.assertEqual((status, headers["retry-after"]), (423, "5"))
        self.assertEqual(self.head(uid)[0], 200)                                       # HEAD works while the lease is held
        self.store.sql("UPDATE uploads SET lease_until = now() - interval '1 second' WHERE id=%s", (uid,))
        self.assertEqual(self.patch(uid, 0, b"x" * 10)[0], 204)                         # expired lease: taken over
        self.assertIsNone(self.row(uid)["lease_owner"])                                # released after the PATCH

    def test_a_running_patch_on_one_replica_locks_out_the_other(self):
        other = Service(self.tmp, self.store, {"POD_NAME": "pod-b"})
        self.extra.append(other)
        uid = self.new_upload(2000)
        data = ts_data(2000)
        s = self.raw_patch(self.svc, uid, 0, 1000, data[:100])                         # pod-a is mid-PATCH
        self.assertTrue(wait_for(lambda: self.row(uid)["lease_owner"] is not None))
        self.assertTrue(self.row(uid)["lease_owner"].startswith("pod-a:"))
        status, headers, _ = self.patch(uid, 0, b"b" * 10, svc=other)
        self.assertEqual((status, headers["retry-after"]), (423, "5"))
        s.close()                                                                       # client gone: 100 bytes are kept, lease released
        self.assertTrue(wait_for(lambda: self.row(uid)["lease_owner"] is None))
        self.assertEqual(self.head(uid, svc=other)[1]["upload-offset"], "100")
        self.assertEqual(self.row(uid)["offset"], 100)
        status, headers, _ = self.patch(uid, 100, data[100:], svc=other)               # the other replica resumes and finishes
        self.assertEqual((status, headers["upload-offset"]), (204, "2000"))
        self.assertEqual((self.svc.uploads / "clip.ts").read_bytes(), data)

    def test_short_body_keeps_what_was_written(self):
        uid = self.new_upload(5000)
        s = self.raw_patch(self.svc, uid, 0, 3000, b"z" * 700)
        s.shutdown(socket.SHUT_WR)
        s.close()
        self.assertTrue(wait_for(lambda: self.row(uid)["offset"] == 700))
        self.assertEqual(self.head(uid)[1]["upload-offset"], "700")
        self.assertEqual(self.row(uid)["status"], "receiving")

    def test_drain_over_stops_a_running_patch_at_a_chunk_boundary(self):
        mib = 1 << 20
        uid = self.new_upload(3 * mib)
        data = ts_data(3 * mib)
        s = self.raw_patch(self.svc, uid, 0, 3 * mib, data[:mib + 1])
        time.sleep(0.3)
        self.svc.app.tus.abort.set()                                                    # SIGTERM drain time is over
        s.sendall(data[mib + 1:2 * mib])
        s.settimeout(10)
        data = s.recv(4096).decode()
        s.close()
        self.assertIn("204", data.split("\r\n")[0])
        self.assertIn(f"Upload-Offset: {2 * mib}", data)
        self.assertEqual(self.head(uid)[1]["upload-offset"], str(2 * mib))
        self.assertIsNone(self.row(uid)["lease_owner"])

    def test_finalise_is_idempotent(self):
        uid = self.new_upload(188, filename="idem.ts")
        self.patch(uid, 0, b"\x47" * 188)
        again = self.svc.app.tus.finalise(self.row(uid))
        self.assertEqual(again, {"path": str(self.svc.uploads / "idem.ts"), "analysis_id": 42, "sha256": None})
        self.assertEqual(len(self.analyze.requests), 1)
        self.assertEqual(list(p.name for p in self.svc.uploads.iterdir()), ["idem.ts"])

    def test_head_finishes_an_upload_whose_last_patch_never_reported(self):
        """The pod died after the last fsync: bytes are all there, the row still says receiving, no lease."""
        data = b"\x47" * 376
        uid = self.new_upload(len(data), filename="late.ts")
        (self.svc.mount / ".staging" / f"{uid}.part").write_bytes(data)
        status, headers = self.head(uid)
        self.assertEqual((status, headers["upload-offset"]), (200, "376"))
        self.assertEqual(self.row(uid)["status"], "complete")
        self.assertEqual((self.svc.uploads / "late.ts").read_bytes(), data)
        self.assertFalse((self.svc.mount / ".staging" / f"{uid}.part").exists())


MP4_HEAD = b"\x00\x00\x00\x20ftypisom\x00\x00\x02\x00isomiso2avc1mp41" + b"\x00" * 4000
NOT_VIDEO = ("Picture quality needs a video file (MXF, MOV, MP4, MKV, AVI, Y4M, WebM, IVF, OBU, raw H.264/HEVC/VVC) "
             "or an MPEG transport stream")


class ContentCheckTest(TusBase):
    """1.5.0 (cycle 32 WP2): content decides; same rules and texts as the monolith (tests/cycle32/test_upload_content.py)."""

    def staged(self):
        return list((self.svc.mount / ".staging").iterdir())

    def test_options_announces_the_content_check(self):
        _, headers, _ = self.svc.req("OPTIONS", "/v1/uploads")
        self.assertEqual(headers["x-si-content-check"], "ts-head")

    def test_non_media_names_are_refused_at_creation(self):
        for target in ("uploads", "pq-references"):
            for name in ("notes.txt", "A.JSON", "dir/x.csv"):
                status, _, body = self.create(5000, filename=name, target=target)
                shown = name.rsplit("/", 1)[-1]
                self.assertEqual((status, json.loads(body)["error"]), (400, f"\u201c{shown}\u201d is not a video file"), (target, name))
        self.assertEqual(self.staged(), [])

    def test_mp4_named_ts_is_refused_after_the_first_2_kb(self):
        uid = self.new_upload(100_000)
        status, headers, body = self.patch(uid, 0, MP4_HEAD)
        self.assertEqual(status, 415)
        self.assertEqual(headers["connection"], "close")
        self.assertIn("Transport analysis needs an MPEG-TS file", json.loads(body)["error"])
        self.assertEqual(self.staged(), [])                                             # part deleted
        row = self.row(uid)
        self.assertEqual(row["status"], "failed")
        self.assertIn("MPEG-TS", row["error"])
        self.assertEqual(self.head(uid)[0], 410)
        self.assertFalse((self.svc.uploads / "clip.ts").exists())

    def test_ts_content_with_any_name_is_stored_and_analysed(self):
        for name in ("dump.bin", "rec.tp", "noext", "x.m2t"):
            data = ts_data(5000)
            uid = self.new_upload(len(data), filename=name)
            status, headers, _ = self.patch(uid, 0, data)
            self.assertEqual((status, headers["x-si-analysis-id"]), (204, "42"), name)
            self.assertEqual((self.svc.uploads / name).read_bytes(), data)

    def test_the_check_waits_for_the_first_2_kb(self):
        data = ts_data(10_000)
        uid = self.new_upload(len(data), filename="a.bin")
        self.assertEqual(self.patch(uid, 0, data[:1000])[0], 204)                       # too early to judge
        self.assertEqual(self.row(uid)["status"], "receiving")
        self.assertEqual(self.patch(uid, 1000, data[1000:])[0], 204)
        bad = MP4_HEAD + b"\x00" * 6000
        uid = self.new_upload(len(bad), filename="b.ts")
        self.assertEqual(self.patch(uid, 0, bad[:1000])[0], 204)
        status, _, body = self.patch(uid, 1000, bad[1000:3000])                         # 2 KB reached: refused
        self.assertEqual(status, 415)
        self.assertEqual(self.row(uid)["status"], "failed")

    def test_small_files_use_the_extension_fallback(self):
        uid = self.new_upload(300, filename="s.ts")
        self.assertEqual(self.patch(uid, 0, b"\x47" * 300)[0], 204)
        uid = self.new_upload(300, filename="s.bin")
        status, _, body = self.patch(uid, 0, b"\x47" * 300)
        self.assertEqual(status, 415)
        uid = self.new_upload(300, filename="s.tp")                                     # TS_EXTENSIONS, not an upload extension
        self.assertEqual(self.patch(uid, 0, b"\x00" * 300)[0], 204)

    def test_pq_video_extensions_are_not_checked(self):
        uid = self.new_upload(len(MP4_HEAD), filename="m.mxf", target="pq-references")
        self.assertEqual(self.patch(uid, 0, MP4_HEAD)[0], 204)

    def test_pq_other_extensions_need_a_transport_stream(self):
        data = ts_data(5000)
        uid = self.new_upload(len(data), filename="dump.bin", target="pq-outputs")
        self.assertEqual(self.patch(uid, 0, data)[0], 204)
        uid = self.new_upload(len(MP4_HEAD), filename="junk.bin", target="pq-outputs")
        status, _, body = self.patch(uid, 0, MP4_HEAD)
        self.assertEqual((status, json.loads(body)["error"]), (415, NOT_VIDEO))
        self.assertEqual(self.row(uid)["status"], "failed")

    def test_texts_and_decisions_equal_the_monolith(self):
        from streamscope import uploads as mono
        from streamscope.tsdetect import NOT_TS_MESSAGE
        self.assertEqual(NOT_VIDEO, mono.PQ_NOT_VIDEO_MESSAGE)
        self.assertEqual(mono.CONTENT_CHECK, "ts-head")
        heads = {"ts": ts_data(2048), "bdav": b"".join(b"\x00" * 4 + b"\x47" + b"\x01" * 187 for _ in range(11))[:2048],
                 "mp4": MP4_HEAD[:2048], "zeros": b"\x00" * 2048, "short-ts": b"\x47" * 300}
        for target in ("uploads", "pq-references", "pq-outputs", "pq-inbox"):
            for name in ("a.ts", "a.bin", "a.mxf", "a.tp", "noext"):
                for label, head in heads.items():
                    expected = mono.check_upload_head(target, name, head)
                    got = None
                    if expected is not None:
                        uid = self.new_upload(len(head) + 100, filename=name, target=target)
                        status, _, body = self.patch(uid, 0, head + b"\x00" * 100)
                        self.assertEqual(status, 415, (target, name, label))
                        got = json.loads(body)["error"]
                    self.assertEqual(got, expected, (target, name, label))
                    self.assertIn(expected, (None, NOT_TS_MESSAGE, NOT_VIDEO))


class TerminationAndExpiryTest(TusBase):
    def test_delete_terminates_and_unlinks(self):
        uid = self.new_upload(500)
        self.patch(uid, 0, b"x" * 100)
        status, _, _ = self.svc.req("DELETE", f"/v1/uploads/{uid}", headers=TUS)
        self.assertEqual(status, 204)
        self.assertFalse((self.svc.mount / ".staging" / f"{uid}.part").exists())
        self.assertEqual(self.row(uid)["status"], "terminated")
        self.assertEqual(self.head(uid)[0], 410)
        self.assertEqual(self.patch(uid, 100, b"x")[0], 410)
        self.assertEqual(self.svc.req("DELETE", f"/v1/uploads/{uid}", headers=TUS)[0], 410)
        self.assertEqual(self.svc.req("DELETE", f"/v1/uploads/{uuid.uuid4()}", headers=TUS)[0], 404)

    def test_delete_of_a_completed_upload_keeps_the_file(self):
        uid = self.new_upload(188, filename="keep.ts")
        self.patch(uid, 0, b"\x47" * 188)
        self.assertEqual(self.svc.req("DELETE", f"/v1/uploads/{uid}", headers=TUS)[0], 204)
        self.assertTrue((self.svc.uploads / "keep.ts").is_file())

    def test_expired_upload_gives_410_and_its_part_is_gone(self):
        uid = self.new_upload(500)
        self.store.sql("UPDATE uploads SET expires = now() - interval '1 second' WHERE id=%s", (uid,))
        self.assertEqual(self.head(uid)[0], 410)
        self.assertFalse((self.svc.mount / ".staging" / f"{uid}.part").exists())
        self.assertEqual(self.row(uid)["status"], "terminated")
        self.assertEqual(self.patch(uid, 0, b"x")[0], 410)

    def test_expiry_is_extended_by_activity(self):
        svc = Service(self.tmp / "e", self.store, {"CAT_UPLOAD_EXPIRY_S": "3600"})
        try:
            uid = self.new_upload(500, svc=svc)
            self.store.sql("UPDATE uploads SET expires = now() + interval '5 seconds' WHERE id=%s", (uid,))
            self.patch(uid, 0, b"x" * 10, svc=svc)
            left = self.store.sql("SELECT extract(epoch FROM expires - now()) FROM uploads WHERE id=%s", (uid,))[0]
            self.assertGreater(float(list(left.values())[0]), 3000)
        finally:
            svc.stop()

    def test_missing_part_file_fails_the_upload(self):
        uid = self.new_upload(500)
        os.unlink(self.svc.mount / ".staging" / f"{uid}.part")
        self.assertEqual(self.head(uid)[0], 410)
        self.assertEqual(self.row(uid)["status"], "failed")


class UnitTest(PgCase):
    def test_parse_metadata(self):
        self.assertEqual(parse_metadata(md(filename="a.ts", title="Tïtle")), {"filename": "a.ts", "title": "Tïtle"})
        self.assertEqual(parse_metadata("flag"), {"flag": ""})
        self.assertEqual(parse_metadata(None), {})
        for bad in ("a !!!", "a Zg==, a Zg==", "a /w=="):
            with self.assertRaises(ValueError):
                parse_metadata(bad)

    def test_throttle(self):
        t = Throttle(1.0)                 # 1 MB/s
        started = time.monotonic()
        for _ in range(3):
            t.wait(100_000)
        self.assertGreaterEqual(time.monotonic() - started, 0.18)
        off = Throttle(0)
        started = time.monotonic()
        off.wait(10 ** 9)
        self.assertLess(time.monotonic() - started, 0.05)
