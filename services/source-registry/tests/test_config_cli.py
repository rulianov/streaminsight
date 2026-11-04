"""Config parsing and the structure-only `adopt-check`."""
from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from source_registry.__main__ import adopt_check
from source_registry.config import Config

from .helpers import stream, write_config


class ConfigTests(unittest.TestCase):
    def test_defaults_and_env(self):
        cfg = Config.from_env({})
        self.assertEqual((cfg.mode, cfg.namespace, cfg.mirror_wait_s, cfg.follower_stale_s), ("mirror", "streaminsight-ingest", 3.0, 30.0))
        self.assertEqual((cfg.poll_s, cfg.resync_s, cfg.write_concurrency, cfg.mass_delete_ratio), (0.5, 300.0, 8, 0.5))
        cfg = Config.from_env({"REG_MODE": "primary", "REG_NAMESPACE": "si-c11-scratch", "REG_LEGACY_URL": "http://x:1/",
                               "REG_HISTORY_OWNERS": '[{"name":"alarm-service","url":"http://a/"}]', "FOL_POLL_S": "0.1"})
        self.assertEqual((cfg.mode, cfg.namespace, cfg.legacy_url, cfg.history_owners, cfg.poll_s),
                         ("primary", "si-c11-scratch", "http://x:1", (("alarm-service", "http://a"),), 0.1))
        for bad in ({"REG_MODE": "other"}, {"REG_HISTORY_OWNERS": "nope"}, {"REG_HISTORY_OWNERS": '[{"name":"x"}]'}):
            with self.assertRaises(SystemExit):
                Config.from_env(bad)


class AdoptCheckTests(unittest.TestCase):
    def test_report_holds_ids_and_reasons_only(self):
        with tempfile.TemporaryDirectory() as d:
            path = Path(d) / "config.json"
            write_config(path, [stream("ok"), stream("pp", url="srt://1.1.1.1:9", passphrase="CANARYvalue12345"),
                                stream("bad", capture_seconds=30.5), {"id": "weird", "name": "W", "url": "udp://1.1.1.1:1", "future": 1},
                                stream("ok")])
            report = adopt_check(str(path))
            text = json.dumps(report)
            self.assertEqual((report["inputs"], report["mappable"], report["with_passphrase"]), (5, 2, 1))
            self.assertEqual({p["id"] for p in report["problems"]}, {"bad", "weird", "ok"})
            self.assertNotIn("CANARY", text)
            self.assertNotIn("30.5", text)


if __name__ == "__main__":
    unittest.main()
