"""G6 locally: passphrase canaries through every operation, then a scan of everything the services emit.

The canary may exist only (a) in legacy-core's own config file (its store, mirror mode) and (b) in `data.passphrase` of the matching
labelled Secret. It is searched for as plain text, URL-encoded and base64 (all three alignments) in: every HTTP response (headers and body,
including exports), every log line, /metrics, /v1/sources*, /v1/sources/-/mirror, every CR / Lease / event / non-passphrase Secret, and the
primary-mode journal (which must be gone again).
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import unittest
import uuid
from urllib.parse import quote

from streamscope import spreadsheets

from source_registry import log as reg_log
from source_registry.crmap import cr_name

from .helpers import NS, stream, wait_until
from .legacy_harness import call
from .rigs import MirrorRig, PrimaryRig


def needles(canary: str) -> list[str]:
    raw = canary.encode()
    out = [canary, quote(canary, safe=""), quote(canary, safe="").lower()]
    for k, skip in ((0, 0), (1, 2), (2, 3)):
        out.append(base64.b64encode(b"A" * k + raw).decode()[skip:-2])
    return out


def make_canary(n: int) -> str:
    return ("C11LEAK" + uuid.uuid4().hex)[:n]


class Recorder:
    def __init__(self) -> None:
        self.chunks: list[bytes] = []

    def call(self, port, method, path, body=None, headers=None, **kw):
        response = call(port, method, path, body, headers, **kw)
        self.chunks.append(f"{response[0]}\n{json.dumps(response[1])}\n".encode() + response[2])
        return response

    def haystack(self) -> bytes:
        return b"\n".join(self.chunks)


class LeakScan:
    def assertNoCanary(self, canaries, haystacks: dict[str, bytes | str]):
        for name, hay in haystacks.items():
            data = hay if isinstance(hay, bytes) else hay.encode()
            for canary in canaries:
                for needle in needles(canary):
                    self.assertNotIn(needle.encode(), data, f"canary {needle[:12]}... found in {name}")


class MirrorLeakTests(unittest.TestCase, LeakScan):
    def test_mirror_mode_flow(self):
        srt, rist, url_only, rist_url = (make_canary(32), make_canary(8), make_canary(24), make_canary(10))
        rig = MirrorRig([stream("seed")])
        rec = Recorder()
        out = io.StringIO()
        reg_log.QUIET = False
        try:
            with contextlib.redirect_stdout(out):
                port = rig.port
                rec.call(port, "POST", "/api/streams", {"id": "s-srt", "name": "S", "url": "srt://127.0.0.1:9100", "enabled": False,
                                                        "passphrase": srt, "encryption_bits": 256})
                rec.call(port, "POST", "/api/streams", {"id": "s-url", "name": "U", "enabled": False,
                                                        "url": f"srt://127.0.0.1:9101?passphrase={url_only}&pbkeylen=16"})
                rec.call(port, "POST", "/api/streams", {"id": "r-env", "name": "R", "enabled": False, "passphrase": rist,
                                                        "url": "rist://10.0.0.1:8000", "encryption_bits": 128})
                rec.call(port, "POST", "/api/streams", {"id": "r-url", "name": "R2", "enabled": False,
                                                        "url": f"rist://@0.0.0.0:8001?secret={rist_url}&aes-type=256"})
                wait_until(lambda: len(rig.kube.secrets) == 4, what="secrets")
                rec.call(port, "POST", "/api/streams", {"id": "s-srt", "name": "renamed"})            # edit without retyping
                new = make_canary(40)
                rec.call(port, "POST", "/api/streams", {"id": "s-srt", "passphrase": new, "encryption_bits": 256})   # new value
                srt = new
                rec.call(port, "POST", "/api/streams/s-srt/enabled", {"enabled": False})
                for fmt in ("xls", "xlsx"):
                    status, _, workbook = rec.call(port, "GET", f"/api/inputs/export?format={fmt}")
                    status, _, preview = rec.call(port, "POST", "/api/inputs/import", workbook, {"Content-Type": "application/octet-stream"})
                    answer = json.loads(preview)
                    rec.call(port, "POST", "/api/inputs/apply", {"rows": answer["rows"], "revision": answer["revision"], "confirmation": "IMPORT"})
                rec.call(port, "GET", "/v1/sources")
                rec.call(port, "GET", "/v1/sources/s-srt")
                rec.call(port, "GET", "/v1/sources/-/mirror")
                rec.call(port, "GET", "/v1/sources/-/export?format=xlsx")
                rec.call(port, "DELETE", "/v1/sources/s-srt/history")
                rec.call(port, "GET", "/metrics")
                rig.follower.heartbeat()
                rec.call(port, "DELETE", "/api/streams/r-url")
                rec.call(port, "DELETE", "/api/streams/s-url")
            canaries = [srt, rist, url_only, rist_url]
            self.assertIn('"event": "http"', out.getvalue())                                  # the log scan had something to scan
            # the Secrets: exactly one per surviving canary, labelled, owned, no client-side apply annotation
            secrets = {n: s for (ns, n), s in rig.kube.secrets.items()}
            self.assertEqual(set(secrets), {cr_name("s-srt"), cr_name("r-env")})
            for sid, canary in (("s-srt", srt), ("r-env", rist)):
                secret = secrets[cr_name(sid)]
                self.assertEqual(base64.b64decode(secret["data"]["passphrase"]).decode(), canary)
                self.assertEqual(secret["metadata"]["labels"]["streaminsight.io/component"], "source-passphrase")
                self.assertTrue(secret["metadata"]["ownerReferences"])
                self.assertNotIn("last-applied-configuration", json.dumps(secret))
            self.assertNotIn("passphrase=", json.dumps([o["spec"]["url"] for o in rig.kube.livesources.values()]))
            self.assertNotIn("secret=", json.dumps([o["spec"]["url"] for o in rig.kube.livesources.values()]))
            self.assertNoCanary(canaries, {"http": rec.haystack(), "logs": out.getvalue(), "api-objects": rig.kube.everything_text(),
                                           "metrics": rig.metrics.render()})
        finally:
            reg_log.QUIET = True
            rig.close()


class PrimaryLeakTests(unittest.TestCase, LeakScan):
    def test_primary_mode_flow_and_journal(self):
        srt, rist = make_canary(32), make_canary(8)
        rig = PrimaryRig([])
        rec = Recorder()
        out = io.StringIO()
        reg_log.QUIET = False
        try:
            with contextlib.redirect_stdout(out):
                port = rig.port
                rec.call(port, "POST", "/api/streams", {"id": "p-srt", "name": "S", "url": "srt://127.0.0.1:9100", "enabled": False,
                                                        "passphrase": srt, "encryption_bits": 256})
                # one apply with several rows -> journal path (it holds the passphrase, so it must be a labelled Secret and be deleted)
                rows = [{"id": f"j{i}", "name": "J", "url": "udp://127.0.0.1:47000", "enabled": False} for i in range(3)]
                journal_seen = []
                real_delete = rig.kube.delete_secret

                def spy(ns, name):
                    journal_seen.append(rig.kube.get_secret(ns, name))
                    return real_delete(ns, name)

                rig.kube.delete_secret = spy
                status, _, preview = rec.call(port, "POST", "/api/inputs/import",
                                              spreadsheets.write_inputs(rows, "xlsx"), {"Content-Type": "application/octet-stream"})
                answer = json.loads(preview)
                rec.call(port, "POST", "/api/inputs/apply", {"rows": answer["rows"], "revision": answer["revision"], "confirmation": "IMPORT"})
                rig.kube.delete_secret = real_delete
                journal = [s for s in journal_seen if s and s["metadata"]["name"] == "source-registry-journal"]
                self.assertTrue(journal)
                self.assertEqual(journal[0]["metadata"]["labels"]["streaminsight.io/component"], "source-passphrase")
                self.assertNotIn((NS, "source-registry-journal"), rig.kube.secrets)
                rec.call(port, "POST", "/api/streams", {"id": "p-rist", "name": "R", "url": "rist://10.0.0.1:8000", "enabled": False,
                                                        "passphrase": rist, "encryption_bits": 128})
                rec.call(port, "POST", "/api/streams", {"id": "p-srt", "name": "renamed"})
                rec.call(port, "POST", "/api/streams/p-srt/enabled", {"enabled": False})
                for fmt in ("xls", "xlsx"):
                    status, _, workbook = rec.call(port, "GET", f"/api/inputs/export?format={fmt}")
                    status, _, preview = rec.call(port, "POST", "/api/inputs/import", workbook, {"Content-Type": "application/octet-stream"})
                    answer = json.loads(preview)
                    rec.call(port, "POST", "/api/inputs/apply", {"rows": answer["rows"], "revision": answer["revision"], "confirmation": "IMPORT"})
                rec.call(port, "GET", "/v1/sources")
                rec.call(port, "GET", "/v1/sources/-/mirror")
                rec.call(port, "GET", "/metrics")
            self.assertIn('"event": "http"', out.getvalue())
            self.assertEqual({n for (_, n) in rig.kube.secrets}, {cr_name("p-srt"), cr_name("p-rist")})
            self.assertNoCanary([srt, rist], {"http": rec.haystack(), "logs": out.getvalue(), "api-objects": rig.kube.everything_text(),
                                              "metrics": rig.metrics.render()})
            # a revision never contains a passphrase hash: it changes with the CR resourceVersion only
            self.assertEqual(len(rig.ctx.revision()), 64)
        finally:
            reg_log.QUIET = True
            rig.close()


class ScanSelfTest(unittest.TestCase, LeakScan):
    def test_the_scanner_finds_planted_canaries(self):
        canary = make_canary(32)
        for planted in (canary, quote(canary, safe=""), base64.b64encode(canary.encode()).decode(),
                        base64.b64encode(b"x" + canary.encode()).decode(), base64.b64encode(b"xx" + canary.encode()).decode()):
            with self.assertRaises(AssertionError):
                self.assertNoCanary([canary], {"planted": f"prefix {planted} suffix"})
        self.assertNoCanary([canary], {"clean": "nothing here"})


if __name__ == "__main__":
    unittest.main()
