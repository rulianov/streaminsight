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
        self.assertEqual(rev["decode_threads"], media.DECODE_THREADS)
        self.assertEqual(rev, decoder_revision())
        with mock.patch.object(media, "DECODE_THREADS", media.DECODE_THREADS + 1):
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


if __name__ == "__main__":
    unittest.main()
