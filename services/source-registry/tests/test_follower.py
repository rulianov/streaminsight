"""Follower (design 4.2) and informer behaviour against the fake API server."""
from __future__ import annotations

import base64
import json
import unittest

from streamscope.monitor import StreamConfig, public_config
from dataclasses import asdict

from source_registry.crmap import A_ENGINE, cr_name, is_saved, values_equal
from source_registry.follower import ALLOW_DELETE, Follower
from source_registry.k8s import Conflict

from .helpers import NS, Rig, stream, wait_until, write_config

CANARY = "C11LEAKabc123XYZ"


class SeedTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig([stream("a"), stream("SPORTS2", expected_bitrate_bps=20_000_000, df_limit_ms=80),
                        stream("c", url="srt://10.0.0.1:9000", passphrase=CANARY + "0123456", encryption_bits=256)])

    def tearDown(self):
        self.rig.close()

    def test_first_pass_creates_crs_secrets_and_engine_annotation(self):
        result = self.rig.follower.run_pass()
        self.assertEqual((result.created, result.secrets_written, result.ok), (3, 1, True))
        self.assertEqual(self.rig.kube.cr_names(NS), sorted(cr_name(i) for i in ("a", "SPORTS2", "c")))
        cr = self.rig.kube.livesources[(NS, cr_name("SPORTS2"))]
        self.assertEqual(cr["spec"]["sourceId"], "SPORTS2")
        self.assertEqual(cr["metadata"]["annotations"][A_ENGINE], "legacy")
        self.assertEqual([self.rig.kube.livesources[(NS, cr_name(i))]["spec"]["position"] for i in ("a", "SPORTS2", "c")], [0, 1, 2])
        secret = self.rig.kube.secrets[(NS, cr_name("c"))]
        self.assertEqual(base64.b64decode(secret["data"]["passphrase"]).decode(), CANARY + "0123456")
        self.assertEqual(secret["metadata"]["ownerReferences"][0]["uid"], self.rig.kube.livesources[(NS, cr_name("c"))]["metadata"]["uid"])
        self.assertEqual(self.rig.kube.livesources[(NS, cr_name("c"))]["spec"]["link"]["passphraseSecretRef"], {"name": cr_name("c")})

    def test_no_value_of_a_passphrase_outside_the_labelled_secret(self):
        self.rig.follower.run_pass()
        self.assertNotIn(CANARY, self.rig.kube.everything_text())

    def test_cr_maps_back_to_public_config_of_the_file(self):
        self.rig.follower.run_pass()
        self.rig.settle()
        file_items = json.loads(self.rig.path.read_text())["streams"]
        mirrored = self.rig.cache.legacy_dicts()
        self.assertEqual([m["id"] for m in mirrored], [i["id"] for i in file_items])
        for item, back in zip(file_items, mirrored):
            expect = asdict(StreamConfig(**item))
            for key, value in expect.items():
                if key == "passphrase":
                    self.assertEqual(bool(back[key]), bool(value))
                    if value:
                        self.assertTrue(is_saved(back[key]))
                else:
                    self.assertTrue(values_equal(back[key], value), key)
            self.assertTrue(values_equal(public_config(back) | {}, public_config(expect) | {"passphrase_set": bool(expect["passphrase"])}))

    def test_second_pass_and_restart_write_nothing(self):
        self.rig.follower.run_pass()
        self.rig.settle()
        before = self.rig.kube.snapshot_rvs(NS)
        secret_rv = self.rig.kube.secrets[(NS, cr_name("c"))]["metadata"]["resourceVersion"]
        self.rig.kube.calls.clear()
        self.assertTrue(self.rig.follower.run_pass().skipped)
        restarted = Follower(self.rig.kube, self.rig.cache, self.rig.cfg, self.rig.metrics)       # new process: empty memory
        result = restarted.run_pass()
        self.assertEqual((result.created, result.patched, result.deleted), (0, 0, 0))
        self.assertEqual(self.rig.kube.snapshot_rvs(NS), before)
        self.assertEqual(self.rig.kube.secrets[(NS, cr_name("c"))]["metadata"]["resourceVersion"], secret_rv)   # SSA no-op
        self.assertEqual([c for c in self.rig.kube.calls if c[0] == "apply_livesource"], [])

    def test_edit_patch_only_what_changed_and_secret_only_on_change(self):
        self.rig.follower.run_pass()
        self.rig.settle()
        items = json.loads(self.rig.path.read_text())["streams"]
        items[0]["name"] = "Renamed"
        self.rig.write(items)
        self.rig.kube.calls.clear()
        result = self.rig.follower.run_pass()
        self.assertEqual((result.patched, result.secrets_written), (1, 0))
        self.assertEqual(self.rig.kube.livesources[(NS, cr_name("a"))]["spec"]["displayName"], "Renamed")
        items[2]["passphrase"] = CANARY + "newvalue99"
        self.rig.write(items)
        result = self.rig.follower.run_pass()
        self.assertEqual((result.patched, result.secrets_written), (0, 1))
        value = base64.b64decode(self.rig.kube.secrets[(NS, cr_name("c"))]["data"]["passphrase"]).decode()
        self.assertEqual(value, CANARY + "newvalue99")

    def test_cleared_passphrase_removes_ref_then_secret(self):
        self.rig.follower.run_pass()
        self.rig.settle()
        items = json.loads(self.rig.path.read_text())["streams"]
        items[2].update(passphrase="", encryption_bits=0)
        self.rig.write(items)
        self.rig.follower.run_pass()
        self.assertNotIn("passphraseSecretRef", self.rig.kube.livesources[(NS, cr_name("c"))]["spec"]["link"])
        self.assertNotIn((NS, cr_name("c")), self.rig.kube.secrets)

    def test_delete_removes_cr_and_garbage_collects_the_secret(self):
        self.rig.follower.run_pass()
        items = [i for i in json.loads(self.rig.path.read_text())["streams"] if i["id"] != "c"]
        self.rig.write(items)
        result = self.rig.follower.run_pass()
        self.assertEqual(result.deleted, 1)
        self.assertNotIn((NS, cr_name("c")), self.rig.kube.livesources)
        self.assertEqual(self.rig.kube.secrets, {})

    def test_positions_survive_delete_and_append_without_extra_writes(self):
        self.rig.follower.run_pass()
        items = json.loads(self.rig.path.read_text())["streams"]
        self.rig.write([items[0], items[2], stream("d")])             # delete SPORTS2, append d
        self.rig.kube.calls.clear()
        self.rig.follower.run_pass()
        writes = [c for c in self.rig.kube.calls if c[0] == "apply_livesource"]
        self.assertEqual(writes, [("apply_livesource", cr_name("d"))])        # only the new one
        order = [o["spec"]["sourceId"] for o in sorted(self.rig.kube.livesources.values(), key=lambda o: o["spec"]["position"])]
        self.assertEqual(order, ["a", "c", "d"])

    def test_heartbeat_lease_carries_counts_and_errors_only(self):
        self.rig.follower.run_pass()
        self.rig.follower.acquire_lease(wait_s=1)
        self.rig.follower.heartbeat()
        lease = self.rig.kube.get_lease(NS, self.rig.cfg.follower_lease)
        ann = lease["metadata"]["annotations"]
        self.assertEqual((ann["streaminsight.io/sources"], ann["streaminsight.io/secrets"]), ("3", "1"))
        self.assertNotIn(CANARY, json.dumps(lease))


class GuardTests(unittest.TestCase):
    def setUp(self):
        self.rig = Rig([stream(f"s{i}") for i in range(10)])
        self.rig.follower.run_pass()
        self.rig.settle()

    def tearDown(self):
        self.rig.close()

    def test_truncated_file_does_not_delete_anything(self):
        self.rig.write([])
        result = self.rig.follower.run_pass()
        self.assertEqual((result.deleted, result.blocked_deletes), (0, 10))
        self.assertEqual(len(self.rig.kube.livesources), 10)
        self.assertEqual(self.rig.metrics.get("follower_mass_delete_blocked"), 1)

    def test_more_than_half_is_blocked_and_the_lease_annotation_releases_it_once(self):
        self.rig.write([stream(f"s{i}") for i in range(3)])         # 7 deletions > max(2, 5)
        result = self.rig.follower.run_pass()
        self.assertEqual((result.deleted, result.blocked_deletes), (0, 7))
        self.assertEqual(len(self.rig.kube.livesources), 10)
        self.rig.follower.acquire_lease(wait_s=1)
        lease = self.rig.kube.get_lease(NS, self.rig.cfg.follower_lease)
        lease["metadata"].setdefault("annotations", {})[ALLOW_DELETE] = "7"
        self.rig.kube.replace_lease(NS, self.rig.cfg.follower_lease, lease)
        result = self.rig.follower.run_pass(force=True)
        self.assertEqual((result.deleted, result.blocked_deletes), (7, 0))
        self.assertEqual(len(self.rig.kube.livesources), 3)
        self.rig.follower.heartbeat()                              # consumes the annotation
        self.assertNotIn(ALLOW_DELETE, self.rig.kube.get_lease(NS, self.rig.cfg.follower_lease)["metadata"]["annotations"])

    def test_wrong_count_does_not_release(self):
        self.rig.write([stream(f"s{i}") for i in range(3)])
        self.rig.follower.acquire_lease(wait_s=1)
        lease = self.rig.kube.get_lease(NS, self.rig.cfg.follower_lease)
        lease["metadata"].setdefault("annotations", {})[ALLOW_DELETE] = "6"
        self.rig.kube.replace_lease(NS, self.rig.cfg.follower_lease, lease)
        self.assertEqual(self.rig.follower.run_pass(force=True).blocked_deletes, 7)

    def test_small_deletions_pass(self):
        self.rig.write([stream(f"s{i}") for i in range(8)])         # 2 deletions <= max(2, 5)
        self.assertEqual(self.rig.follower.run_pass().deleted, 2)


class OddInputTests(unittest.TestCase):
    def test_unmappable_items_are_reported_and_skipped_but_never_deleted(self):
        rig = Rig([stream("ok1")])
        try:
            rig.follower.run_pass()
            rig.write([stream("ok1"), stream("bad", capture_seconds=30.5), stream("nan", expected_bitrate_bps=float("nan")),
                       {"id": "weird", "name": "W", "url": "udp://1.1.1.1:1", "future_key": 1}, stream("ifc", interface=5)])
            result = rig.follower.run_pass()
            self.assertEqual(result.unmappable, 4)
            self.assertEqual(set(result.errors), {"bad", "nan", "weird", "ifc"})
            self.assertEqual(rig.kube.cr_names(NS), [cr_name("ok1")])
            self.assertEqual(rig.metrics.get("follower_unmappable_sources"), 4)
            self.assertNotIn("30.5", json.dumps(result.errors))              # reasons carry field names, never values
            # a CR that exists and later becomes unmappable is kept (not deleted)
            rig.write([stream("ok1"), stream("ok1b")])
            rig.follower.run_pass()
            rig.write([stream("ok1"), stream("ok1b", capture_seconds=30.5)])
            result = rig.follower.run_pass()
            self.assertEqual(result.deleted, 0)
            self.assertIn(cr_name("ok1b"), rig.kube.cr_names(NS))
        finally:
            rig.close()

    def test_engine_probe_crs_are_never_touched(self):
        rig = Rig([stream("p"), stream("q")])
        try:
            rig.follower.run_pass()
            rig.settle()
            def flip(obj):
                obj["metadata"]["annotations"][A_ENGINE] = "probe"
                obj["spec"]["displayName"] = "edited by the operator"
            rig.kube.operator_edit(NS, cr_name("p"), flip)
            rig.settle()
            rig.write([stream("q")], )                                  # p vanishes from the file and q changes name
            rig.follower.run_pass()
            rig.write([stream("q", name="Q2")])
            rig.follower.run_pass(force=True)
            self.assertIn((NS, cr_name("p")), rig.kube.livesources)
            self.assertEqual(rig.kube.livesources[(NS, cr_name("p"))]["spec"]["displayName"], "edited by the operator")
        finally:
            rig.close()

    def test_invalid_json_is_retried_then_skipped(self):
        rig = Rig([stream("a")])
        try:
            rig.follower.run_pass()
            rig.path.write_text("{ not json")
            result = rig.follower.run_pass()
            self.assertTrue(result.parse_failed)
            self.assertEqual(len(rig.kube.livesources), 1)
            self.assertEqual(rig.metrics.get("follower_parse_failures_total"), 1)
            write_config(rig.path, [stream("a"), stream("b")])
            self.assertEqual(rig.follower.run_pass().created, 1)
        finally:
            rig.close()

    def test_missing_file_is_reported(self):
        rig = Rig([stream("a")])
        try:
            rig.path.unlink()
            self.assertFalse(rig.follower.run_pass().ok)
        finally:
            rig.close()

    def test_write_failure_is_reported_and_retried(self):
        rig = Rig([stream("a"), stream("b")])
        try:
            rig.kube.fail_next.append("apply_livesource")
            result = rig.follower.run_pass()
            self.assertFalse(result.ok)
            self.assertEqual(len(result.errors), 1)
            rig.follower.run_pass()                                     # last pass failed -> not skipped
            self.assertEqual(len(rig.kube.livesources), 2)
        finally:
            rig.close()

    def test_second_follower_is_refused_while_the_first_beats(self):
        rig = Rig([stream("a")])
        try:
            rig.follower.acquire_lease(wait_s=1)
            rig.follower.heartbeat()
            from dataclasses import replace
            other = Follower(rig.kube, rig.cache, replace(rig.cfg, pod_name="intruder"), rig.metrics)
            with self.assertRaises(SystemExit):
                other.acquire_lease(wait_s=0.5)
        finally:
            rig.close()


class InformerTests(unittest.TestCase):
    def test_cache_follows_watch_and_relists_on_410(self):
        rig = Rig([stream("a")])
        try:
            rig.follower.run_pass()
            wait_until(lambda: len(rig.cache) == 1)
            relists = rig.informer.relists
            rig.kube.expire_watches()                        # the running watch receives 410 Gone
            wait_until(lambda: rig.informer.relists > relists, what="relist after 410")
            rig.write([stream("a"), stream("b")])
            rig.follower.run_pass()
            wait_until(lambda: len(rig.cache) == 2)
            rig.write([stream("a")])
            rig.follower.run_pass()
            wait_until(lambda: len(rig.cache) == 1)
            self.assertTrue(rig.informer.synced)
        finally:
            rig.close()

    def test_not_ready_before_first_list_and_after_api_errors(self):
        from source_registry.informer import Informer, SourceCache
        from .fake_kube import FakeKube
        kube = FakeKube()
        kube.fail_next.append("list_livesources")
        informer = Informer(kube, NS, SourceCache(), backoff_s=0.05)
        informer.start()
        try:
            wait_until(lambda: informer.last_error == "KubeError", what="error recorded")
            self.assertFalse(informer.synced)
            self.assertTrue(informer.wait_synced(3))
            self.assertEqual(informer.last_error, "")
        finally:
            informer.stop()


if __name__ == "__main__":
    unittest.main()
