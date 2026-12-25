"""CR mapping: names, lossless round trip (property test), positions, the type pre-check texts, the Saved placeholder."""
from __future__ import annotations

import copy
import json
import math
import random
import re
import unittest
from dataclasses import asdict

from streamscope.monitor import StreamConfig, public_config
from source_registry import crmap
from source_registry.crmap import (is_saved, assign_positions, cr_body, cr_name, from_spec, full_item, saved, secret_body,
                                   source_key, storable_problem, to_spec, values_equal)

DNS_SUBDOMAIN = re.compile(r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$")


def random_item(rng: random.Random, source_id: str | None = None, partial: bool = False) -> dict:
    alphabet = "abcXYZ019-_éß東"
    sid = source_id or "".join(rng.choice(alphabet) for _ in range(rng.randint(1, 30))).strip("-_") or "x"
    full = {
        "id": sid, "name": "n" + sid, "url": rng.choice(["udp://239.1.1.1:5000", "srt://10.0.0.1:9000?latency=1", "rist://10.0.0.2:8000"]),
        "interface": rng.choice(["", "bond0", "ens224"]), "enabled": rng.choice([True, False]),
        "expected_bitrate_bps": rng.choice([0, 2_000_000, 20_000_000, 2_000_000.0]),
        "bitrate_tolerance_percent": rng.choice([15, 15.0, 7.5]), "capture_seconds": rng.choice([10, 60, 600]),
        "df_limit_ms": rng.choice([50, 50.0, 1e9]), "pcr_jitter_limit_ms": rng.choice([25, 25.0, 0.5]),
        "pcr_accuracy_alarm": rng.choice([True, False]), "srt_latency_ms": rng.choice([0, 20, 60000]),
        "link_mode": rng.choice(["caller", "listener"]), "passphrase": rng.choice(["", "Secret_12345", "x" * 79]),
        "encryption_bits": rng.choice([0, 128, 256]), "rist_buffer_ms": rng.choice([0, 50, 30000]),
    }
    if partial:
        keep = {"id", "name", "url"} | {k for k in full if rng.random() < 0.7}
        return {k: v for k, v in full.items() if k in keep}
    return full


class NameTests(unittest.TestCase):
    def test_examples(self):
        self.assertTrue(cr_name("SPORTS2").startswith("ls-sports2-"))
        self.assertNotEqual(cr_name("SPORTS2"), cr_name("sports2"))
        self.assertNotEqual(cr_name("a_b"), cr_name("a-b"))
        self.assertEqual(cr_name("NEWS1-SRT-DIRECT-MAIN"), "ls-news1-srt-direct-main-" + source_key("NEWS1-SRT-DIRECT-MAIN"))
        self.assertEqual(len(source_key("x")), 10)

    def test_pinned_vectors_shared_with_probe_gateway(self):
        for source_id, name in (("SPORTS2", "ls-sports2-1dda7fd2fd"), ("sports2", "ls-sports2-b710fce7e4"), ("a_b", "ls-a-b-648fa9b31b"),
                                ("NEWS1-SRT-DIRECT-MAIN", "ls-news1-srt-direct-main-f855cf9d2b"), ("café", "ls-caf-850f7dc439"),
                                ("東京", "ls-130016b259")):
            self.assertEqual(cr_name(source_id), name)

    def test_names_are_dns_subdomains_for_any_id(self):
        rng = random.Random(1)
        for _ in range(500):
            sid = "".join(rng.choice("aB-_9é東 .") for _ in range(rng.randint(1, 253)))
            name = cr_name(sid)
            self.assertLessEqual(len(name), 54)
            self.assertRegex(name, DNS_SUBDOMAIN)
        self.assertRegex(cr_name("東京"), DNS_SUBDOMAIN)          # no slug left: only the hash
        self.assertEqual(cr_name("東京"), "ls-" + source_key("東京"))

    def test_deterministic_and_distinct(self):
        ids = [f"id-{i}" for i in range(2000)] + ["café", "cafe", "CAFE"]
        names = {cr_name(i) for i in ids}
        self.assertEqual(len(names), len(ids))
        self.assertEqual(cr_name("café"), cr_name("café"))


class RoundTripTests(unittest.TestCase):
    def test_lossless_for_random_configs(self):
        rng = random.Random(7)
        for i in range(400):
            raw = random_item(rng, partial=bool(i % 2))
            item = full_item(raw)
            self.assertIsNone(storable_problem(item), raw)
            secret = cr_name(item["id"]) if item["passphrase"] else None
            spec = json.loads(json.dumps(to_spec(item, i, secret)))           # through JSON like the API server
            back = from_spec(spec)
            self.assertEqual(list(back), list(item))                          # same keys, same order as asdict(StreamConfig)
            for key, value in item.items():
                if key == "passphrase":
                    self.assertEqual(bool(back[key]), bool(value))
                    self.assertTrue(back[key] == "" or is_saved(back[key]))
                else:
                    self.assertTrue(values_equal(back[key], value), key)
            # the public view legacy would show equals the one built from the CR
            self.assertTrue(values_equal({k: v for k, v in public_config(back).items()},
                                         {k: v for k, v in public_config(item).items()}))

    def test_float_fields_render_as_float_and_int_fields_as_int(self):
        item = full_item({"id": "a", "name": "A", "url": "udp://1.1.1.1:1", "df_limit_ms": 50, "expected_bitrate_bps": 2e6})
        back = from_spec(json.loads(json.dumps(to_spec(item, 0, None))))
        self.assertIsInstance(back["df_limit_ms"], float)
        self.assertIsInstance(back["expected_bitrate_bps"], int)
        self.assertEqual(back["expected_bitrate_bps"], 2_000_000)

    def test_spec_has_no_passphrase_and_secret_ref_only_when_set(self):
        plain = to_spec(full_item({"id": "a", "name": "A", "url": "srt://1.1.1.1:1"}), 0, None)
        self.assertNotIn("passphraseSecretRef", plain["link"])
        withref = to_spec(full_item({"id": "a", "name": "A", "url": "srt://1.1.1.1:1", "passphrase": "CANARY_pass_123"}), 0, "ls-a-1")
        self.assertEqual(withref["link"]["passphraseSecretRef"], {"name": "ls-a-1"})
        self.assertNotIn("CANARY", json.dumps(withref))

    def test_cr_body_labels_and_secret_body(self):
        body = cr_body(full_item({"id": "SPORTS2", "name": "N", "url": "udp://1.1.1.1:1", "passphrase": "x"}), 3, "ns", "mgr", engine="legacy")
        self.assertEqual(body["metadata"]["name"], cr_name("SPORTS2"))
        self.assertEqual(body["metadata"]["labels"][crmap.L_SOURCE_KEY], source_key("SPORTS2"))
        self.assertEqual(body["metadata"]["annotations"][crmap.A_ENGINE], "legacy")
        self.assertEqual(body["spec"]["sourceId"], "SPORTS2")
        secret = secret_body(cr_name("SPORTS2"), "ns", source_key("SPORTS2"), "mgr", "uid-1", "pw")
        self.assertEqual(secret["metadata"]["labels"][crmap.L_COMPONENT], "source-passphrase")
        self.assertFalse(secret["metadata"]["ownerReferences"][0]["blockOwnerDeletion"])
        self.assertNotIn("last-applied", json.dumps(secret))

    def test_saved_placeholder_is_a_plain_valid_str_and_survives_asdict(self):
        from streamscope.monitor import PASSPHRASE_RE, PASSPHRASE_LENGTH
        item = {"id": "a", "name": "A", "url": "srt://1.1.1.1:1", "passphrase": saved()}
        self.assertIs(type(full_item(item)["passphrase"]), str)             # link_settings requires an exact str
        self.assertTrue(is_saved(copy.deepcopy(full_item(item))["passphrase"]))
        self.assertRegex(saved(), PASSPHRASE_RE)
        self.assertEqual(len(saved()), 10)
        self.assertTrue(PASSPHRASE_LENGTH["srt"][0] <= len(saved()) <= PASSPHRASE_LENGTH["srt"][1])
        self.assertFalse(is_saved("*" * 10))                                 # a user's ten asterisks is a real value


class StorableTests(unittest.TestCase):
    def check(self, **change):
        return storable_problem(full_item({"id": "a", "name": "A", "url": "udp://1.1.1.1:1", **change}))

    def test_documented_deviations(self):
        self.assertIsNone(self.check())
        self.assertEqual(storable_problem(full_item({"id": "a" * 254, "name": "A", "url": "u"})), "stream id is longer than 253 characters")
        self.assertIsNone(storable_problem(full_item({"id": "a" * 253, "name": "A", "url": "u"})))
        self.assertEqual(self.check(capture_seconds=30.5), "capture_seconds must be a whole number")
        self.assertEqual(self.check(expected_bitrate_bps=1.5e6 + 0.5), "expected_bitrate_bps must be a whole number")
        self.assertIsNone(self.check(expected_bitrate_bps=2_000_000.0))
        self.assertEqual(self.check(expected_bitrate_bps=float("nan")), "expected_bitrate_bps must be a finite number")
        self.assertEqual(self.check(df_limit_ms=math.inf), "df_limit_ms must be a finite number")
        self.assertEqual(self.check(interface=5), "interface must be text")
        self.assertEqual(self.check(capture_seconds=True), "capture_seconds must be a whole number")
        self.assertEqual(self.check(enabled=1), "enabled must be true or false")
        self.assertEqual(self.check(expected_bitrate_bps=1 << 70), "expected_bitrate_bps is out of range")
        self.assertEqual(self.check(name="n" * 4097), "name is longer than 4096 characters")


class PositionTests(unittest.TestCase):
    def test_appends_and_deletes_cost_nothing(self):
        self.assertEqual(assign_positions(["a", "b", "c"], {}), {"a": 0, "b": 1, "c": 2})
        self.assertEqual(assign_positions(["a", "b", "c", "d"], {"a": 0, "b": 1, "c": 2}), {"a": 0, "b": 1, "c": 2, "d": 3})
        self.assertEqual(assign_positions(["a", "c"], {"a": 0, "b": 1, "c": 2}), {"a": 0, "c": 2})              # delete: no renumbering
        self.assertEqual(assign_positions(["a", "x", "c"], {"a": 0, "c": 2}), {"a": 0, "x": 1, "c": 2})         # insert between

    def test_reorder_renumbers_only_what_is_needed(self):
        out = assign_positions(["c", "a", "b"], {"a": 0, "b": 1, "c": 2})
        self.assertEqual(out["c"], 2)                        # kept (greater than -1)
        self.assertEqual(out["a"], 3)                        # 0 is not greater than 2: next after the last
        ordered = sorted(out, key=out.get)
        self.assertEqual(ordered, ["c", "a", "b"])


if __name__ == "__main__":
    unittest.main()
