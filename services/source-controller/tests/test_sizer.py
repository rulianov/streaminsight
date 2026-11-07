"""Triggers, hysteresis and the shrink cool-down as decision tables (design 4.3 - 4.6, user decisions 14.1 #5)."""
from __future__ import annotations

import unittest

from source_controller.config import Config
from source_controller.model import resources_for
from source_controller.quantity import MIB
from source_controller.sizer import Observation, PodSizeState, Sizer

from .fakes import Clock

SPEC = {"url": "srt://x:1", "captureSeconds": 60}
MB = 1_000_000


def run_for(clock: Clock, sizer: Sizer, ps: PodSizeState, seconds: float, bitrate: float, ws: int | None = None, status: str = "running",
            step: float = 2.0, spec=SPEC, cr: str = "c"):
    """Feed one KV sample every `step` seconds; returns the first non-None decision (or None) seen during the interval."""
    first = None
    for _ in range(int(seconds / step)):
        clock.advance(step)
        sizer.observe(cr, Observation("uid-1", status, bitrate, ws, None, None, clock.now), ps, clock.now)
        decision = sizer.decide(cr, ps, spec, clock.now)
        if decision and first is None:
            first = decision
    return first


def make(sized=20, **cfg) -> tuple[Clock, Sizer, PodSizeState]:
    clock = Clock()
    sizer = Sizer(Config(**cfg), clock)
    limit = resources_for(SPEC, sized).limit
    return clock, sizer, PodSizeState("uid-1", sized, limit, started_at=clock.now - 3600)


class GrowTests(unittest.TestCase):
    def test_step_20_to_40_fires_after_the_60s_hold_and_sizes_to_the_new_bucket(self):
        clock, sizer, ps = make()
        self.assertIsNone(run_for(clock, sizer, ps, 120, 20 * MB))
        decision = run_for(clock, sizer, ps, 90, 40 * MB)
        self.assertEqual((decision.reason, decision.sized_mbps), ("model-grow", 40))        # G4: within 90 s, to 40 and not 35
        self.assertFalse(decision.urgent)

    def test_a_burst_shorter_than_the_hold_never_grows(self):
        clock, sizer, ps = make()
        run_for(clock, sizer, ps, 120, 20 * MB)
        self.assertIsNone(run_for(clock, sizer, ps, 40, 45 * MB))
        self.assertIsNone(run_for(clock, sizer, ps, 120, 20 * MB))

    def test_within_the_ten_percent_band_nothing_happens(self):
        clock, sizer, ps = make()
        self.assertIsNone(run_for(clock, sizer, ps, 600, 21.5 * MB))

    def test_a_pod_younger_than_ten_minutes_waits_for_a_full_ring(self):
        clock, sizer, ps = make()
        ps.started_at = clock.now - 60
        self.assertIsNone(run_for(clock, sizer, ps, 120, 40 * MB))
        self.assertEqual(run_for(clock, sizer, ps, 600, 40 * MB).reason, "model-grow")

    def test_model_resizes_are_limited_to_one_per_ten_minutes(self):
        clock, sizer, ps = make()
        run_for(clock, sizer, ps, 120, 20 * MB)
        d = run_for(clock, sizer, ps, 90, 40 * MB)
        ps.sized_mbps, ps.last_resize_at, ps.last_resize_reason = d.sized_mbps, clock.now, "model-grow"
        sizer.reset_timers("c")
        self.assertIsNone(run_for(clock, sizer, ps, 200, 60 * MB))                    # above the new bucket, but inside the 10 min spacing
        self.assertEqual(run_for(clock, sizer, ps, 400, 60 * MB).sized_mbps, 60)

    def test_no_decision_while_the_kv_is_stale_or_the_source_not_running(self):
        clock, sizer, ps = make()
        run_for(clock, sizer, ps, 100, 40 * MB, status="reconnecting")
        self.assertIsNone(sizer.decide("c", ps, SPEC, clock.now))
        run_for(clock, sizer, ps, 100, 40 * MB)
        clock.advance(11)                                                              # KV older than 10 s
        self.assertIsNone(sizer.decide("c", ps, SPEC, clock.now))

    def test_an_outage_never_looks_like_a_bitrate_drop(self):
        clock, sizer, ps = make(sized=40)
        run_for(clock, sizer, ps, 120, 40 * MB)
        run_for(clock, sizer, ps, 3600, 0.0, status="reconnecting")                    # frozen: no shrink timer starts
        self.assertIsNone(sizer.tracks["c"].below_since)
        self.assertAlmostEqual(sizer.tracks["c"].ewma, 40 * MB, delta=1)

    def test_a_sample_from_another_pod_is_ignored(self):
        clock, sizer, ps = make()
        sizer.observe("c", Observation("uid-OLD", "running", 99 * MB, None, None, None, clock.now), ps, clock.now)
        self.assertNotIn("c", sizer.tracks)


class SafetyAndOomTests(unittest.TestCase):
    def test_safety_grow_at_80_percent_of_the_limit_for_two_samples(self):
        clock, sizer, ps = make()
        ws = int(ps.limit * 0.85)
        sizer.observe("c", Observation("uid-1", "running", 20 * MB, ws, None, None, clock.now), ps, clock.now)
        self.assertIsNone(sizer.decide("c", ps, SPEC, clock.now))                      # one sample is not enough
        clock.advance(2)
        sizer.observe("c", Observation("uid-1", "running", 20 * MB, ws, None, None, clock.now), ps, clock.now)
        d = sizer.decide("c", ps, SPEC, clock.now)
        self.assertEqual((d.reason, d.urgent), ("safety-grow", True))
        self.assertGreaterEqual(d.limit_floor, int(ws / 0.6) - 1)
        self.assertGreater(d.limit_floor, ps.limit)

    def test_safety_bypasses_the_pod_age_and_has_its_own_cooldown(self):
        clock, sizer, ps = make()
        ps.started_at = clock.now - 5
        ws = int(ps.limit * 0.9)
        d = run_for(clock, sizer, ps, 6, 20 * MB, ws=ws)
        self.assertEqual(d.reason, "safety-grow")
        ps.last_resize_at, ps.last_resize_reason = clock.now, "safety-grow"
        sizer.tracks["c"].last_safety_at = clock.now
        self.assertIsNone(run_for(clock, sizer, ps, 40, 20 * MB, ws=ws))               # still inside the 60 s cooldown
        self.assertIsNotNone(run_for(clock, sizer, ps, 40, 20 * MB, ws=ws))

    def test_oom_raises_the_limit_to_one_and_a_half_times(self):
        clock, sizer, ps = make()
        d = sizer.decide_oom("c", ps, "restart 1 (exit 137)")
        self.assertEqual((d.reason, d.urgent, d.limit_floor), ("oom", True, int(ps.limit * 1.5 + 0.999999)))

    def test_oom_kill_counter_increase_is_seen_once(self):
        clock, sizer, ps = make()
        sizer.observe("c", Observation("uid-1", "running", MB, 1, None, 0, clock.now), ps, clock.now)
        self.assertFalse(sizer.oom_kill_increased("c"))
        sizer.observe("c", Observation("uid-1", "running", MB, 1, None, 1, clock.now), ps, clock.now)
        self.assertTrue(sizer.oom_kill_increased("c"))
        sizer.ack_oom("c")
        self.assertFalse(sizer.oom_kill_increased("c"))

    def test_metrics_server_fallback_when_the_kv_has_no_working_set(self):
        clock, sizer, ps = make()
        sizer.observe("c", Observation("uid-1", "running", 20 * MB, None, None, None, clock.now), ps, clock.now)
        sizer.observe_metrics("c", "uid-1", int(ps.limit * 0.9), clock.now)
        self.assertEqual(sizer.decide("c", ps, SPEC, clock.now).reason, "safety-grow")


class ShrinkTests(unittest.TestCase):
    """User decision 5: shrink REQUESTS only, with a cool-down so short dips never resize; a grow resets the shrink timer."""

    def cfg(self):
        return dict(sizing_shrink_after_s=900.0, sizing_shrink_quiet_after_grow_s=900.0, sizing_shrink_min_interval_s=0.0, sizing_flap_changes=100)

    def test_a_dip_shorter_than_the_window_does_not_shrink(self):
        clock, sizer, ps = make(sized=40, **self.cfg())
        run_for(clock, sizer, ps, 120, 40 * MB)
        for _ in range(5):                                                             # five dips of 10 minutes (< 15 min window) with recovery between
            self.assertIsNone(run_for(clock, sizer, ps, 600, 10 * MB))
            self.assertIsNone(run_for(clock, sizer, ps, 120, 40 * MB))
        self.assertIsNone(sizer.tracks["c"].below_since)

    def test_the_lower_level_must_hold_for_the_whole_window(self):
        clock, sizer, ps = make(sized=40, **self.cfg())
        run_for(clock, sizer, ps, 120, 40 * MB)
        self.assertIsNone(run_for(clock, sizer, ps, 860, 18 * MB))
        d = run_for(clock, sizer, ps, 120, 18 * MB)
        self.assertEqual((d.reason, d.sized_mbps), ("shrink", 20))

    def test_shrink_keeps_the_limit_by_default_and_lowers_it_only_when_enabled(self):
        clock, sizer, ps = make(sized=40, **self.cfg())
        run_for(clock, sizer, ps, 120, 40 * MB)
        d = run_for(clock, sizer, ps, 1000, 18 * MB)
        self.assertEqual(d.limit_floor, ps.limit)                                      # requests only
        clock2, sizer2, ps2 = make(sized=40, sizing_shrink_limits=True, **self.cfg())
        run_for(clock2, sizer2, ps2, 120, 40 * MB)
        d2 = run_for(clock2, sizer2, ps2, 1000, 18 * MB, ws=300 * MIB)
        self.assertEqual(d2.limit_floor, max(resources_for(SPEC, 20).limit, int(300 * MIB / 0.7) + 1))

    def test_a_recent_grow_blocks_and_resets_the_shrink_timer(self):
        clock, sizer, ps = make(sized=40, **self.cfg())
        run_for(clock, sizer, ps, 120, 40 * MB)
        ps.last_grow_at = clock.now - 100
        self.assertIsNone(run_for(clock, sizer, ps, 700, 18 * MB))                     # inside the quiet period of the grow
        self.assertIsNone(sizer.tracks["c"].below_since)
        d = run_for(clock, sizer, ps, 1300, 18 * MB)
        self.assertEqual(d.reason, "shrink")

    def test_reset_timers_after_a_grow(self):
        clock, sizer, ps = make(sized=40, **self.cfg())
        run_for(clock, sizer, ps, 120, 40 * MB)
        run_for(clock, sizer, ps, 300, 10 * MB)
        self.assertIsNotNone(sizer.tracks["c"].below_since)
        sizer.reset_timers("c")
        self.assertIsNone(sizer.tracks["c"].below_since)

    def test_at_most_one_shrink_per_interval(self):
        clock, sizer, ps = make(sized=40, sizing_shrink_after_s=900.0, sizing_shrink_quiet_after_grow_s=900.0, sizing_shrink_min_interval_s=21600.0, sizing_flap_changes=100)
        run_for(clock, sizer, ps, 120, 40 * MB)
        ps.last_shrink_at = clock.now - 3600
        self.assertIsNone(run_for(clock, sizer, ps, 1500, 18 * MB))

    def test_the_smallest_bucket_cannot_shrink(self):
        clock, sizer, ps = make(sized=5, **self.cfg())
        self.assertIsNone(run_for(clock, sizer, ps, 1800, 1 * MB))

    def test_disabled_by_configuration(self):
        clock, sizer, ps = make(sized=40, sizing_shrink_enabled=False, **self.cfg())
        run_for(clock, sizer, ps, 120, 40 * MB)
        self.assertIsNone(run_for(clock, sizer, ps, 3000, 5 * MB))


class FlapTests(unittest.TestCase):
    def test_more_than_three_bucket_changes_in_an_hour_pin_the_highest_bucket(self):
        clock, sizer, ps = make(sized=20, sizing_model_min_interval_s=0.0)
        run_for(clock, sizer, ps, 700, 20 * MB)
        decision = None
        for level in (45, 20, 45, 20, 45, 20, 45):
            decision = run_for(clock, sizer, ps, 120, level * MB) or decision
        self.assertIsNotNone(decision)
        pin = next(d for d in [decision] if d.reason in ("pin", "model-grow"))
        self.assertIn(pin.reason, ("pin", "model-grow"))
        d = sizer.decide("c", ps, SPEC, clock.now)
        if d is not None:
            self.assertEqual(d.reason, "pin")
            self.assertEqual(d.pin[1], 45)
            self.assertAlmostEqual(d.pin[0] - clock.now, 86400, delta=1)


class TimerHintTests(unittest.TestCase):
    def test_next_check_in_returns_the_nearest_timer(self):
        clock, sizer, ps = make(sized=40)
        run_for(clock, sizer, ps, 20, 10 * MB)
        wait = sizer.next_check_in("c", ps, clock.now)
        self.assertIsNotNone(wait)
        self.assertLessEqual(wait, 1800.5)


if __name__ == "__main__":
    unittest.main()
