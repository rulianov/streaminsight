"""Config, entrypoint, reaper, decoder revision."""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from unittest import mock

from streamscope import media

from media_inspector import __main__ as entry
from media_inspector import log as logmod
from media_inspector.adapters import decoder_revision
from media_inspector.api import Reaper
from media_inspector.config import Config

from .helpers import fake_key, make_store


class ConfigTest(unittest.TestCase):
    def test_defaults_follow_the_design(self):
        c = Config.from_env({})
        self.assertEqual(c.media_roots, ("/var/lib/streamscope/captures", "/var/lib/streamscope/uploads"))
        self.assertEqual(c.cache_dir, "/var/lib/media-inspector/cache")
        self.assertEqual((c.heartbeat_s, c.stale_s, c.max_attempts), (2.0, 90.0, 3))
        self.assertEqual((c.affinity, c.peers_refresh_s, c.hop_connect_s, c.hop_timeout_s), (True, 5.0, 1.0, 1900.0))
        self.assertEqual(c.relay_cache_bytes, 128 << 20)
        self.assertEqual(c.peers_dns, "media-inspector-peers.streaminsight-ingest.svc.cluster.local")

    def test_affinity_flag(self):
        for value, want in (("false", False), ("0", False), ("true", True), ("1", True), ("TRUE", True)):
            self.assertEqual(Config.from_env({"MI_AFFINITY": value}).affinity, want, value)

    def test_invalid_values(self):
        for env in ({"MI_DB_SCHEMA": "a;b"}, {"MI_MEDIA_ROOTS": '"/x"'}, {"MI_MEDIA_ROOTS": "[1]"}):
            with self.assertRaises(ValueError, msg=env):
                Config.from_env(env)

    def test_require_db(self):
        with self.assertRaises(SystemExit):
            Config.from_env({}).require_db()
        Config.from_env({"MI_DB_URL": "postgresql://x"}).require_db()


class EntryTest(unittest.TestCase):
    def test_usage_errors(self):
        for argv in (["nope"], ["api", "x"], ["worker", "--class", "media"]):
            self.assertEqual(entry.main(argv), 2, argv)

    def test_roles_dispatch(self):
        seen = {}
        with mock.patch.dict(os.environ, {"MI_DB_URL": "postgresql://x/y"}), \
                mock.patch("media_inspector.worker.run_worker", lambda cfg, store: seen.setdefault("w", 0)), \
                mock.patch("media_inspector.api.serve", lambda cfg, store: seen.setdefault("a", 0)):
            self.assertEqual(entry.main(["worker"]), 0)
            self.assertEqual(entry.main([]), 0)
        self.assertEqual(set(seen), {"w", "a"})


class ReaperTest(unittest.TestCase):
    def test_once_requeues_then_fails(self):
        store = make_store("memory")
        key = fake_key("reap")
        with store.locked("m") as tx:
            tx.upsert(key, {}, {"key": key, "status": "running", "progress": 0.0})
        reaper = Reaper(store, Config.from_env({"MI_STALE_S": "90", "MI_MAX_ATTEMPTS": "2"}))
        store.claim("p"); store.age_heartbeat(key, 120)
        self.assertEqual(reaper.once(), ([key], []))
        store.claim("p"); store.age_heartbeat(key, 120)
        self.assertEqual(reaper.once(), ([], [key]))
        self.assertEqual(store.get_doc(key)["error"], "the proxy worker stopped unexpectedly 2 times")


class DecoderRevisionTest(unittest.TestCase):
    def test_document_and_digest(self):
        rev = decoder_revision()
        self.assertEqual(rev["index_version"], media.INDEX_VERSION)
        threads = "KEY_THREADS" if hasattr(media, "KEY_THREADS") else "DECODE_THREADS"   # cycle 24: fixed key threads
        self.assertEqual(rev["decode_threads"], getattr(media, threads))
        self.assertEqual(rev, decoder_revision())
        with mock.patch.object(media, threads, getattr(media, threads) + 1):
            self.assertNotEqual(decoder_revision()["digest"], rev["digest"])

    def test_logged_at_api_and_worker_start(self):
        logmod.QUIET = False
        try:
            from media_inspector.worker import run_worker
            store = make_store("memory")
            buf = io.StringIO()
            with redirect_stdout(buf):
                run_worker(Config.from_env({"POD_NAME": "w"}), store, install_signals=False)
            events = [json.loads(line) for line in buf.getvalue().splitlines()]
            first = next(e for e in events if e["event"] == "decoder.revision")
            self.assertEqual(first["digest"], decoder_revision()["digest"])
        finally:
            logmod.QUIET = True


class FastParseTest(unittest.TestCase):
    """The direct request-head parse for GET|HEAD /api/media/... must behave like the stdlib's on every shape of request."""

    def setUp(self):
        import tempfile
        from pathlib import Path
        from .helpers import Replica
        self.tmp = Path(tempfile.mkdtemp(prefix="mi-fp-")).resolve()
        (self.tmp / "media").mkdir()
        self.r = Replica(self.tmp, make_store("memory"), "pod-fp")

    def tearDown(self):
        self.r.stop()

    def raw(self, data: bytes) -> bytes:
        import socket
        sock = socket.create_connection(("127.0.0.1", self.r.port), timeout=5)
        sock.sendall(data)
        out = b""
        try:
            while chunk := sock.recv(65536):
                out += chunk
        except (socket.timeout, TimeoutError):
            pass
        sock.close()
        return out

    def test_plain_request_and_connection_close_and_missing_headers(self):
        for head in (b"Host: x\r\nConnection: close\r\n", b"Connection: close\r\n", b"Host: x\r\nCONNECTION: Close\r\n"):
            out = self.raw(b"GET /api/media/info HTTP/1.1\r\n" + head + b"\r\n")        # closes: recv ends without the timeout
            self.assertTrue(out.startswith(b"HTTP/1.1 400"), out[:40])
            self.assertIn(b'{"error":"path is required"}', out)
        out = self.raw(b"HEAD /api/media/info HTTP/1.1\r\nConnection: close\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 400") and out.endswith(b"\r\n\r\n"), out)

    def test_keepalive_serves_two_requests_on_one_connection(self):
        req = b"GET /api/media/info HTTP/1.1\r\nHost: x\r\n\r\n"
        out = self.raw(req + req.replace(b"Host: x", b"Host: x\r\nConnection: close"))
        self.assertEqual(out.count(b"HTTP/1.1 400"), 2)

    def test_unusual_shapes_fall_back_to_the_stdlib_parser(self):
        cases = {
            b"GET /api/media/info HTTP/1.0\r\n\r\n": b"HTTP/1.1 400",                      # old protocol: closes after the answer
            b"GET /api/media/info HTTP/1.1\r\nHost: x\r\n y\r\nConnection: close\r\n\r\n": b"HTTP/1.1 400",   # folded header
            b"GET //api/media/info HTTP/1.1\r\nConnection: close\r\n\r\n": b"HTTP/1.1 400",     # // is reduced to / by the stdlib
            b"GET /api/media/info HTTP/1.1\r\nBad Header: x\r\nConnection: close\r\n\r\n": b"HTTP/1.1 400",
        }
        for data, prefix in cases.items():
            self.assertTrue(self.raw(data).startswith(prefix), (data, self.raw(data)[:60]))

    def test_expect_100_continue_still_answers_100(self):
        out = self.raw(b"GET /api/media/info HTTP/1.1\r\nExpect: 100-continue\r\nConnection: close\r\n\r\n")
        self.assertTrue(out.startswith(b"HTTP/1.1 100 Continue"), out[:40])

    def test_headers_object_is_case_insensitive_and_first_value_wins(self):
        from media_inspector.api import FastHeaders
        h = FastHeaders({"x-si-hop": "1"})
        self.assertEqual((h.get("X-SI-Hop"), h["x-si-hop"], h.get("Missing", "d"), "X-Si-Hop" in h), ("1", "1", "d", True))
        self.assertEqual(h.get_all("X-SI-Hop"), ["1"])


if __name__ == "__main__":
    unittest.main()
