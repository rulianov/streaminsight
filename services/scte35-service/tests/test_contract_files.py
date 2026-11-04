"""The shipped contract files parse, and the OpenAPI paths are the routes the handler answers (no database needed)."""
from __future__ import annotations

import json
import unittest
from pathlib import Path

from scte35_service.config import Config

API = Path(__file__).resolve().parent.parent / "api"


class ContractFiles(unittest.TestCase):
    def test_event_schemas_are_json(self):
        for path in sorted((API / "events").glob("*.json")):
            with self.subTest(path.name):
                schema = json.loads(path.read_text())
                self.assertIn("title", schema)

    def test_openapi_lists_the_routes(self):
        try:
            import yaml
        except ImportError:
            self.skipTest("PyYAML is not installed")
        spec = yaml.safe_load((API / "openapi.yaml").read_text())
        self.assertEqual(spec["openapi"], "3.0.3")
        self.assertEqual(spec["info"]["version"], (API.parent / "VERSION").read_text().strip())
        for path in ("/api/scte35", "/api/scte35/facets", "/v1/scte35/events", "/v1/scte35/events/{id}", "/v1/scte35/facets",
                     "/v1/scte35/stats", "/v1/admin/resync", "/v1/admin/purge"):
            self.assertIn(path, spec["paths"])

    def test_version_files_agree(self):
        text = (API.parent / "pyproject.toml").read_text()
        self.assertIn(f'version = "{(API.parent / "VERSION").read_text().strip()}"', text)

    def test_config_defaults(self):
        cfg = Config.from_env({"SC_DB_URL": "x"})
        self.assertEqual((cfg.subject_filter, cfg.resync_subject, cfg.id_base, cfg.retention_days, cfg.ingest_start, cfg.legacy_fallback),
                         ("si.v1.scte35.>", "si.v1.legacy.bridge.resync.scte35", 1_000_000_000, 30, "first", True))
        for bad in ({"SC_DB_SCHEMA": "a-b"}, {"SC_INGEST_START": "earliest"}):
            with self.assertRaises(ValueError):
                Config.from_env(bad)
        self.assertEqual(Config.from_env({"SC_LEGACY_URL": ""}).legacy_url, "")


if __name__ == "__main__":
    unittest.main()
