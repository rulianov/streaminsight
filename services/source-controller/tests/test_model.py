"""Sizing model: bucket rounding, the refit constants, caps, the floor rules (design 4.1, archive/cycles-0-25:docs/cycle12-shadow-final.md section 5)."""
from __future__ import annotations

import unittest

from source_controller import quantity as q
from source_controller.config import Config
from source_controller.model import Model, basis_mbps, bucket_mbps, desired_resources, disk_ring_size_mib, resources_for

MIB, GIB = q.MIB, q.GIB
SRT = {"url": "srt://x:1", "captureSeconds": 60}
UDP = {"url": "udp://239.1.1.1:5000", "captureSeconds": 60}


class BucketTests(unittest.TestCase):
    def test_round_up_to_five_with_two_percent_slack(self):
        for bps, mbps in ((1, 5), (5e6, 5), (5.05e6, 5), (5.2e6, 10), (20.0015e6, 20), (20.3e6, 25), (35e6, 35), (38.2e6, 40), (99.9e6, 100), (0, 5)):
            self.assertEqual(bucket_mbps(bps), mbps, bps)


class ResourceTests(unittest.TestCase):
    def test_refit_constants_for_the_cycle12_profiles(self):
        r = resources_for(SRT, 20)                        # 75 + 1.06 x 150 + 10 SRT tool
        self.assertEqual((r.cpu_m, r.request // MIB, r.limit // MIB), (255, 244, 244 + 512))
        r = resources_for(UDP, 20)
        self.assertEqual((r.cpu_m, r.request // MIB), (255, 234))
        r = resources_for(UDP, 50)                        # tsn: 75 + 1.06 x 375 = 472.5
        self.assertEqual((r.cpu_m, r.request // MIB), (525, 473))
        r = resources_for({"url": "srt://x:1", "captureSeconds": 30}, 10)       # ring 37.5 MiB
        self.assertEqual(r.request // MIB, 125)                                  # ceil(75 + 39.75 + 10)

    def test_the_refit_covers_the_24h_peak_of_all_13_sources(self):
        # archive/cycles-0-25:docs/cycle12-shadow-final.md: requests 75m + 9m x Mb/s, 75 Mi + 1.06 x ring + 10 Mi x tool; tsn 525m vs a 501 m peak sample
        self.assertGreaterEqual(resources_for(UDP, 50).cpu_m, 501)

    def test_disk_ring_keeps_only_the_index_in_memory(self):
        spec = {**SRT, "ringBuffer": "disk"}
        self.assertLess(resources_for(spec, 40).request, resources_for(SRT, 40).request)
        self.assertEqual(disk_ring_size_mib(spec, 20), 264)                      # 1.25 x (150 + 10) + 64

    def test_model_keys_can_be_overridden_and_unknown_keys_are_ignored(self):
        model = Model.from_mapping({"version": "x", "cpuBaseMilli": 100, "nonsense": 1})
        self.assertEqual((model.version, model.cpuBaseMilli, model.cpuPerMbpsMilli), ("x", 100.0, 9.0))


class BasisTests(unittest.TestCase):
    def test_priority_spec_measured_legacy_default(self):
        self.assertEqual(basis_mbps({"expectedBitrateBps": 35_000_000}, 80e6, 10e6), (35, "spec"))
        self.assertEqual(basis_mbps({"expectedBitrateBps": 0}, 38.2e6, 10e6), (40, "measured"))
        self.assertEqual(basis_mbps({"expectedBitrateBps": 0}, None, 12e6), (15, "legacy"))
        self.assertEqual(basis_mbps({"expectedBitrateBps": 0}, None, None), (20, "default"))
        self.assertEqual(basis_mbps({"expectedBitrateBps": 0}, 20.0015e6, None), (20, "measured"))


class DesiredTests(unittest.TestCase):
    def test_floor_never_lowers_and_cap_clamps(self):
        base = resources_for(SRT, 20)
        r, capped = desired_resources(SRT, 20, base.limit + 100 * MIB)
        self.assertEqual((r.limit, capped), (base.limit + 100 * MIB, False))
        r, capped = desired_resources(SRT, 20, 0)
        self.assertEqual(r, base)
        r, capped = desired_resources(SRT, 20, 9 * GIB, cap_limit=8 * GIB)
        self.assertEqual((r.limit, capped), (8 * GIB, True))
        self.assertLessEqual(r.request, r.limit)

    def test_min_request_rule_of_a_shrink(self):
        r, _ = desired_resources(SRT, 20, 0, min_request=400 * MIB)
        self.assertEqual(r.request, 400 * MIB)

    def test_8_gib_covers_100_mbps_at_60_s(self):
        r = resources_for(SRT, 100)                       # user decision 7: about 100 + 750 + 55 MiB plus headroom
        self.assertLess(r.limit, 8 * GIB)


class QuantityTests(unittest.TestCase):
    def test_parse_and_format(self):
        self.assertEqual((q.cpu_millis("346m"), q.cpu_millis("1"), q.cpu_millis("0.5"), q.cpu_millis("2")), (346, 1000, 500, 2000))
        self.assertEqual((q.memory_bytes("455Mi"), q.memory_bytes("1Gi"), q.memory_bytes("1G"), q.memory_bytes("128974848"), q.memory_bytes("64320868Ki")),
                         (455 * MIB, GIB, 10**9, 128974848, 64320868 * 1024))
        self.assertEqual((q.fmt_mem(244 * MIB), q.fmt_mem(1000), q.fmt_cpu(255)), ("244Mi", "1000", "255m"))
        with self.assertRaises(ValueError):
            q.cpu_millis("lots")


class ConfigTests(unittest.TestCase):
    def test_defaults_are_the_design_and_the_user_decisions(self):
        c = Config()
        self.assertEqual((c.max_memory_limit, c.sizing_shrink_limits, c.relocate_enabled, c.shadow_default, c.sizing_shrink_after_s), (8 * GIB, False, False, True, 1800.0))
        self.assertEqual((c.rate_create, c.rate_create_burst, c.rate_resize, c.rate_status, c.lease_duration_s), (10.0, 20.0, 5.0, 20.0, 15.0))
        self.assertGreaterEqual(c.sizing_shrink_quiet_after_grow_s, c.sizing_shrink_after_s)

    def test_nested_camel_case_document(self):
        c = Config.from_mapping({"model": {"version": "m2", "cpuBaseMilli": 80}, "sizing": {"shrinkAfterS": 300, "shrinkLimits": True},
                                 "rate": {"create": 3}, "maxMemoryLimit": "4Gi", "relocateEnabled": True})
        self.assertEqual((c.model.version, c.model.cpuBaseMilli, c.sizing_shrink_after_s, c.sizing_shrink_limits, c.rate_create, c.max_memory_limit, c.relocate_enabled),
                         ("m2", 80.0, 300.0, True, 3.0, 4 * GIB, True))

    def test_unknown_key_is_an_error(self):
        with self.assertRaises(ValueError):
            Config.from_mapping({"sizing": {"growBandd": 1.2}})


if __name__ == "__main__":
    unittest.main()
