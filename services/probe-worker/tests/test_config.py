"""Configuration: env parsing, the spec file, the passphrase file, errors by field name only, crmap equality with the cycle 11 corpus."""
from __future__ import annotations

import json
import random
import sys
import tempfile
import unittest
from pathlib import Path

from streamscope.monitor import public_config

from probe_worker.config import ConfigError, Settings, load, valid_subject_token
from probe_worker.crmap import cr_name, passphrase_ref, spec_to_legacy
from probe_worker.log import safe_url

from . import helpers  # noqa: F401

REGISTRY_SRC = Path(__file__).resolve().parents[2] / "source-registry" / "src"
SECRET = "Sup3r-Secret-Passphrase"


def spec(**kw):
    base = {"sourceId": "la", "displayName": "LA", "url": "udp://239.1.1.1:5000", "interface": "bond0", "enabled": True,
            "expectedBitrateBps": 0, "captureSeconds": 30, "position": 3,
            "limits": {"bitrateTolerancePercent": 15.0, "dfMs": 50.0, "pcrJitterMs": 25.0, "pcrAccuracyAlarm": True},
            "link": {"mode": "caller", "latencyMs": 0, "encryptionBits": 0, "ristBufferMs": 0}}
    base.update(kw)
    return base


class Dir:
    def __init__(self, document=None, passphrase=None, **env):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.spec_file = self.root / "spec.json"
        if document is not None:
            self.spec_file.write_text(document if isinstance(document, str) else json.dumps(document))
        if passphrase is not None:
            (self.root / "passphrase").write_text(passphrase)
        self.settings = Settings.from_env({"PROBE_SPEC_FILE": str(self.spec_file), **env})

    def load(self):
        return load(self.settings)

    def close(self):
        self.tmp.cleanup()


class SettingsTests(unittest.TestCase):
    def test_defaults_match_the_design_table(self):
        s = Settings.from_env({})
        self.assertEqual((s.spec_file, s.shadow, s.active, s.nats_url, s.state_interval_s, s.rcvbuf_bytes, s.max_capture_bytes, s.srt_receiver),
                         ("/etc/si-probe/spec.json", True, True, "nats://nats.streaminsight-data.svc:4222", 2.0, 134217728, None, "auto"))
        self.assertEqual((s.capture_dir, s.thumbnail_slots, s.ring_dir, s.supervisor, s.bind_group_address),
                         ("/var/lib/streamscope/captures", 4, "/var/lib/si-ring", "process", None))
        self.assertEqual(s.ts_analysis_url, "http://ts-analysis-api.streaminsight-ingest.svc")
        self.assertEqual(s.catalog_url, "http://media-catalog-api.streaminsight-ingest.svc")
        self.assertEqual(s.passphrase_file, Path("/etc/si-probe/passphrase"))

    def test_kv_bucket_follows_shadow(self):
        self.assertEqual(Settings.from_env({"PROBE_SHADOW": "true"}).kv_bucket, "SOURCE_STATE_SHADOW")
        self.assertEqual(Settings.from_env({"PROBE_SHADOW": "false"}).kv_bucket, "SOURCE_STATE")

    def test_env_overrides(self):
        s = Settings.from_env({"PROBE_ACTIVE": "false", "PROBE_STATE_INTERVAL_S": "0.5", "PROBE_MAX_CAPTURE_BYTES": "1000", "PROBE_TS_ANALYSIS_URL": "",
                               "PROBE_BIND_GROUP_ADDRESS": "true", "PROBE_THUMBNAIL_SLOTS": "2", "PROBE_SRT_RECEIVER": "ffmpeg"})
        self.assertEqual((s.active, s.state_interval_s, s.max_capture_bytes, s.ts_analysis_url, s.bind_group_address, s.thumbnail_slots, s.srt_receiver),
                         (False, 0.5, 1000, "", True, 2, "ffmpeg"))
        self.assertEqual(s.child_settings(), {"rcvbuf_bytes": 134217728, "srt_receiver": "ffmpeg", "max_capture_bytes": 1000})

    def test_bad_values_name_the_variable(self):
        for env, name in (({"PROBE_SHADOW": "maybe"}, "PROBE_SHADOW"), ({"PROBE_STATE_INTERVAL_S": "x"}, "PROBE_STATE_INTERVAL_S"),
                          ({"PROBE_SUPERVISOR": "inline"}, "PROBE_SUPERVISOR")):
            with self.assertRaises(ConfigError) as caught:
                Settings.from_env(env)
            self.assertEqual(caught.exception.fields, (name,))


class LoadTests(unittest.TestCase):
    def test_maps_the_spec_to_a_stream_config(self):
        d = Dir(spec(ringBuffer="disk"), PROBE_SOURCE_NAME="ls-la-0123456789")
        try:
            cfg = d.load()
            self.assertEqual((cfg.source_id, cfg.cr_name, cfg.ring_buffer, cfg.bind_group_address), ("la", "ls-la-0123456789", "disk", False))
            self.assertEqual(cfg.legacy["capture_seconds"], 30)
            self.assertEqual(cfg.legacy["passphrase"], "")
            self.assertNotIn("passphrase", cfg.public())
            self.assertEqual(cfg.public()["passphrase_set"] if "passphrase_set" in cfg.public() else False, False)
        finally:
            d.close()

    def test_cr_name_defaults_to_the_derived_name(self):
        d = Dir(spec())
        try:
            self.assertEqual(d.load().cr_name, cr_name("la"))
        finally:
            d.close()

    def test_passphrase_from_the_secret_file_strips_exactly_one_newline(self):
        for raw, expected in ((SECRET, SECRET), (SECRET + "\n", SECRET), (SECRET + "\n\n", SECRET + "\n"), (" " + SECRET, " " + SECRET)):
            d = Dir(spec(url="srt://10.0.0.1:9000", link={"mode": "caller", "passphraseSecretRef": {"name": "ls-x"}}), passphrase=raw)
            try:
                cfg = d.load()
                self.assertEqual(cfg.legacy["passphrase"], expected)
                self.assertNotIn("passphrase", cfg.public())
                self.assertTrue(public_config(cfg.legacy)["passphrase_set"])
            finally:
                d.close()

    def test_passphrase_file_is_ignored_without_a_secret_ref(self):
        d = Dir(spec(), passphrase=SECRET)
        try:
            self.assertEqual(d.load().legacy["passphrase"], "")
        finally:
            d.close()

    def test_errors_name_fields_and_never_values(self):
        cases = (
            (None, ("PROBE_SPEC_FILE",)),                                                                              # file missing
            ("not json", ("PROBE_SPEC_FILE",)),
            ("[]", ("spec",)),
            ({"url": "srt://h:1?passphrase=" + SECRET}, ("sourceId",)),
            (spec(sourceId="a.b"), ("sourceId",)),
            (spec(sourceId="a b"), ("sourceId",)),
            (spec(enabled=False), ("enabled",)),
            (spec(ringBuffer="tape"), ("ringBuffer",)),
            (spec(bindGroupAddress="yes"), ("bindGroupAddress",)),
            (spec(link={"passphraseSecretRef": {"name": "s"}}), ("passphrase",)),                                   # Secret file missing
        )
        for document, fields in cases:
            d = Dir(document)
            try:
                with self.assertRaises(ConfigError) as caught:
                    d.load()
                self.assertEqual(caught.exception.fields, fields, document)
                text = str(caught.exception)
                for forbidden in (SECRET, "239.1.1.1", "srt://"):
                    self.assertNotIn(forbidden, text)
            finally:
                d.close()

    def test_unmappable_values_fail_without_echoing_them(self):
        d = Dir(spec(captureSeconds="soon", url="udp://239.9.9.9:1"))
        try:
            with self.assertRaises(ConfigError) as caught:
                d.load()
            self.assertNotIn("soon", str(caught.exception))
            self.assertNotIn("239.9.9.9", str(caught.exception))
        finally:
            d.close()

    def test_env_override_of_bind_group_address(self):
        d = Dir(spec(), PROBE_BIND_GROUP_ADDRESS="true")
        try:
            self.assertTrue(d.load().bind_group_address)
        finally:
            d.close()
        d = Dir(spec(bindGroupAddress=True), PROBE_BIND_GROUP_ADDRESS="false")
        try:
            self.assertFalse(d.load().bind_group_address)
        finally:
            d.close()

    def test_subject_tokens(self):
        for ok in ("la", "SPORTS1-VVC", "café", "a_b"):
            self.assertTrue(valid_subject_token(ok))
        for bad in ("", "a.b", "a*", "a>", "a b", "a\tb"):
            self.assertFalse(valid_subject_token(bad))

    def test_safe_url_strips_query_and_credentials(self):
        self.assertEqual(safe_url("srt://user:pw@host.example:9000/x?passphrase=abc&latency=1"), "srt://host.example:9000/x")
        self.assertEqual(safe_url("udp://239.1.1.1:5000"), "udp://239.1.1.1:5000")


class CrmapTests(unittest.TestCase):
    def test_cr_names_are_pinned_to_the_registry_vectors(self):
        for source_id, name in (("SPORTS2", "ls-sports2-b05ef99b50"), ("sports2", "ls-sports2-1f1a4d92af"), ("a_b", "ls-a-b-648fa9b31b"),
                                ("NEWS1-SRT-DIRECT-MAIN", "ls-news1-srt-direct-main-c8bfde914c"), ("café", "ls-caf-850f7dc439"),
                                ("東京", "ls-130016b259")):
            self.assertEqual(cr_name(source_id), name)

    def test_equal_to_source_registry_on_the_cycle_11_corpus(self):
        if not REGISTRY_SRC.exists():
            self.skipTest("source-registry source tree not present (image build)")
        sys.path.insert(0, str(REGISTRY_SRC))
        try:
            from source_registry import crmap as registry
        finally:
            sys.path.remove(str(REGISTRY_SRC))
        rng = random.Random(7)
        alphabet = "abcXYZ019-_éß東"
        for i in range(400):
            sid = "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 30))).strip("-_") or "x"
            raw = {"id": sid, "name": "n" + sid, "url": rng.choice(["udp://239.1.1.1:5000", "srt://10.0.0.1:9000?latency=1", "rist://10.0.0.2:8000"]),
                   "interface": rng.choice(["", "bond0", "ens224"]), "enabled": rng.choice([True, False]),
                   "expected_bitrate_bps": rng.choice([0, 2_000_000, 20_000_000, 2_000_000.0]),
                   "bitrate_tolerance_percent": rng.choice([15, 15.0, 7.5]), "capture_seconds": rng.choice([10, 60, 600]),
                   "df_limit_ms": rng.choice([50, 50.0, 1e9]), "pcr_jitter_limit_ms": rng.choice([25, 25.0, 0.5]),
                   "pcr_accuracy_alarm": rng.choice([True, False]), "srt_latency_ms": rng.choice([0, 20, 60000]),
                   "link_mode": rng.choice(["caller", "listener"]), "passphrase": rng.choice(["", "Secret_12345", "x" * 79]),
                   "encryption_bits": rng.choice([0, 128, 256]), "rist_buffer_ms": rng.choice([0, 50, 30000])}
            if i % 2:
                keep = {"id", "name", "url"} | {k for k in raw if rng.random() < 0.7}
                raw = {k: v for k, v in raw.items() if k in keep}
            item = registry.full_item(raw)
            doc = json.loads(json.dumps(registry.to_spec(item, i, registry.cr_name(item["id"]) if item["passphrase"] else None)))
            theirs, mine = registry.from_spec(doc), spec_to_legacy(doc, "P@ss-phrase-12345")
            self.assertEqual(list(mine), list(theirs))
            for key in theirs:
                if key == "passphrase":
                    self.assertEqual(bool(mine[key]), bool(theirs[key]))
                    self.assertEqual(mine[key], "P@ss-phrase-12345" if passphrase_ref(doc) else "")
                else:
                    self.assertTrue(registry.values_equal(mine[key], theirs[key]), key)
                    self.assertIs(type(mine[key]), type(theirs[key]), key)
            self.assertEqual(registry.cr_name(item["id"]), cr_name(item["id"]))

    def test_missing_source_id_is_a_key_error(self):
        with self.assertRaises(KeyError):
            spec_to_legacy({"url": "udp://1.1.1.1:1"})


if __name__ == "__main__":
    unittest.main()
