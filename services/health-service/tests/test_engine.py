"""Engine behaviour beyond the replay parity (design 4.2 deviations and additive rules; gate G5 logic on synthetic samples)."""
from __future__ import annotations

import unittest
from zoneinfo import ZoneInfo

from health_service.engine import CLUSTER, Engine, counters_from, stamp

from .fakes import disk, nic, node_value

T0 = 1_762_700_000.0


def engine(node_in_message=False, zone="America/New_York", **kw):
    resets = []
    e = Engine(lambda: ZoneInfo(zone), lambda: node_in_message, on_counter_reset=lambda: resets.append(1), **kw)
    e.resets = resets
    e.load("n1", None, None, None, None)
    return e


def run(e, values, node="n1", **kw):
    out = []
    for v in values:
        out.extend(e.process(node, v, **kw).events)
    return out


class Basics(unittest.TestCase):
    def test_high_cpu_after_three_samples_and_ok_below_80(self):
        e = engine()
        ev = run(e, [node_value("n1", T0 + 5 * i, i + 1, cpu=cpu) for i, cpu in enumerate([95, 95, 95, 95, 79])])
        self.assertEqual([(x.code, x.severity, x.message) for x in ev],
                         [("HIGH_CPU", "warning", "host CPU at 95%"), ("HIGH_CPU_OK", "info", "Recovered: host CPU at 79%")])

    def test_hysteresis_survives_a_restart_the_monolith_would_refire(self):
        e = engine()
        res = None
        for i in range(4):
            res = e.process("n1", node_value("n1", T0 + 5 * i, i + 1, cpu=95))
        self.assertEqual(sum(1 for _ in e.runtime("n1").state.active), 1)
        rt = e.runtime("n1")
        e.drop("n1")
        e.load("n1", res.state, rt.boot_time, rt.last_sample_ts, rt.last_seq)           # failover or restart: state comes back from PostgreSQL
        again = run(e, [node_value("n1", T0 + 25, 5, cpu=95), node_value("n1", T0 + 30, 6, cpu=50)])
        self.assertEqual([x.code for x in again], ["HIGH_CPU_OK"])                       # no second HIGH_CPU, and the recovery IS sent

    def test_oom_and_backlog_and_udp_events_have_the_legacy_text(self):
        e = engine()
        ev = run(e, [node_value("n1", T0, 1, udp_rcvbuf=0, udp_in=0, oom=0, softnet_dropped=0), node_value("n1", T0 + 5, 2, udp_rcvbuf=12, udp_in=12, oom=1, softnet_dropped=3)])
        got = {x.code: x.message for x in ev}
        self.assertEqual(got["KERNEL_UDP_DROPS"], "Kernel dropped 12 UDP datagrams: socket receive buffer full (host-wide RcvbufErrors)")
        self.assertEqual(got["OOM_KILL"], "Kernel out-of-memory killer terminated 1 process(es)")
        self.assertEqual(got["KERNEL_BACKLOG_DROPS"], "Kernel dropped 3 packets: network backlog full (softnet_stat; CPU could not keep up)")
        self.assertNotIn("KERNEL_UDP_ERRORS", got)

    def test_counters_from_only_includes_what_was_readable(self):
        v = node_value()
        v["kernel"] = {"udp": {}, "softnet": {}, "oom_kill": None}
        self.assertEqual(counters_from(v), {})
        self.assertEqual(counters_from(node_value(udp_rcvbuf=3, udp_in=4, oom=1, softnet_dropped=2)),
                         {"udp_rcvbuf_errors": 3, "udp_in_errors": 4, "oom_kill": 1, "softnet_dropped": 2})

    def test_failed_host_group_still_evaluates_counters_not_cpu(self):
        e = engine()
        a = node_value("n1", T0, 1, udp_rcvbuf=0, udp_in=0)
        b = node_value("n1", T0 + 5, 2, udp_rcvbuf=9, udp_in=9)
        b["cpu"] = b["memory"] = b["swap"] = None
        ev = run(e, [a, b])
        self.assertEqual([x.code for x in ev], ["KERNEL_UDP_DROPS"])


class Deviations(unittest.TestCase):
    def test_counter_decrease_without_reboot_is_silent_and_counted(self):
        e = engine()
        ev = run(e, [node_value("n1", T0, 1, udp_rcvbuf=500, udp_in=500), node_value("n1", T0 + 5, 2, udp_rcvbuf=20, udp_in=20), node_value("n1", T0 + 10, 3, udp_rcvbuf=25, udp_in=25)])
        self.assertEqual([(x.code, x.message[:20]) for x in ev], [("KERNEL_UDP_DROPS", "Kernel dropped 5 UDP")])       # no negative delta at sample 2; the new baseline is 20
        self.assertEqual(len(e.resets), 2)                                            # udp_rcvbuf_errors and udp_in_errors both went down once
        ev2 = run(e, [node_value("n1", T0 + 70, 4, udp_rcvbuf=26, udp_in=26)])
        self.assertEqual([(x.code, x.message[:20]) for x in ev2], [("KERNEL_UDP_DROPS", "Kernel dropped 1 UDP")])

    def test_boot_change_discards_baselines_and_raises_host_reboot_in_the_display_zone(self):
        e = engine()
        run(e, [node_value("n1", T0, 1, udp_rcvbuf=900, udp_in=900, boot=1_762_000_000.0)])
        boot2 = T0 + 2.0
        ev = run(e, [node_value("n1", T0 + 5, 2, udp_rcvbuf=3, udp_in=3, boot=boot2)])
        self.assertEqual([x.code for x in ev], ["HOST_REBOOT"])
        zone = ZoneInfo("America/New_York")
        self.assertEqual(ev[0].message, f"Host booted at {stamp(boot2, zone)}; last sample before it {stamp(T0, zone)}")
        self.assertEqual((ev[0].severity, ev[0].source, ev[0].ts), ("warning", "host", boot2))
        self.assertIn("EST", ev[0].message)                                           # 2025-11-09 is after the DST end: EST
        # baselines were dropped: the 3 counted after the reboot are not a delta against 900, the next delta is a real 1
        nxt = run(e, [node_value("n1", T0 + 10, 3, udp_rcvbuf=4, udp_in=4, boot=boot2)])
        self.assertEqual([(x.code, x.message[:20]) for x in nxt], [("KERNEL_UDP_DROPS", "Kernel dropped 1 UDP")])

    def test_host_reboot_text_follows_the_zone_dst(self):
        summer = 1_751_000_000.0                                                      # June 2025: EDT
        self.assertIn("EDT", stamp(summer, ZoneInfo("America/New_York")))
        self.assertIn("UTC", stamp(summer, ZoneInfo("UTC")))

    def test_no_reboot_event_on_the_first_sample_of_a_node(self):
        e = engine()
        self.assertEqual(run(e, [node_value("n1", T0, 1, boot=T0 - 5)]), [])

    def test_clock_step_back_resets_the_suppression_window(self):
        e = engine()
        run(e, [node_value("n1", T0, 1, udp_rcvbuf=0, udp_in=0), node_value("n1", T0 + 5, 2, udp_rcvbuf=10, udp_in=10)])      # event at T0+5
        back = T0 - 3600
        ev = run(e, [node_value("n1", back, 3, udp_rcvbuf=20, udp_in=20)])
        self.assertEqual([x.code for x in ev], ["KERNEL_UDP_DROPS"])                  # not suppressed for an hour by `emitted` from the future

    def test_node_prefix_only_with_more_than_one_node(self):
        e1 = engine(node_in_message=False)
        e2 = engine(node_in_message=True)
        vs = [node_value("n1", T0 + 5 * i, i + 1, cpu=95) for i in range(3)]
        self.assertEqual(run(e1, vs)[0].message, "host CPU at 95%")
        self.assertEqual(run(e2, vs)[0].message, "n1: host CPU at 95%")


class Additive(unittest.TestCase):
    def test_rmem_max_low_only_on_multicast_nodes_with_recovery(self):
        e = engine()
        low = node_value("n1", T0, 1, rmem_max=212992)
        self.assertEqual(run(e, [low], multicast=False), [])
        ev = run(e, [node_value("n1", T0 + 5, 2, rmem_max=212992)], multicast=True)
        self.assertEqual([(x.code, x.severity) for x in ev], [("RMEM_MAX_LOW", "warning")])
        self.assertIn("212992", ev[0].message)
        self.assertEqual(run(e, [node_value("n1", T0 + 10, 3, rmem_max=212992)], multicast=True), [])      # once, not every sample
        ok = run(e, [node_value("n1", T0 + 15, 4, rmem_max=134217728)], multicast=True)
        self.assertEqual([x.code for x in ok], ["RMEM_MAX_LOW_OK"])

    def test_rmem_rule_can_be_switched_off(self):
        e = engine(rmem_flag=False)
        self.assertEqual(run(e, [node_value("n1", T0, 1, rmem_max=1)], multicast=True), [])

    def test_node_stale_once_and_ok_when_a_sample_returns(self):
        e = engine()
        run(e, [node_value("n1", T0, 1)])
        self.assertIsNone(e.check_stale("n1", 10, True, 30, T0 + 10))
        self.assertIsNone(e.check_stale("n1", 40, False, 30, T0 + 40))                # node not Ready: the node problem is the story
        res = e.check_stale("n1", 31, True, 30, T0 + 31)
        self.assertEqual([x.code for x in res.events], ["NODE_STALE"])
        self.assertIsNone(e.check_stale("n1", 40, True, 30, T0 + 40))                 # not twice
        back = run(e, [node_value("n1", T0 + 45, 2)])
        self.assertEqual([x.code for x in back], ["NODE_STALE_OK"])

    def test_pvc_disk_low_in_the_cluster_scope_and_state_only_commits_on_change(self):
        e = Engine(lambda: ZoneInfo("UTC"), lambda: True)
        e.load(CLUSTER, None, None, None, None)
        res = e.process_cluster(T0, [disk("Captures", 95, "pvc:si-media/captures")])
        self.assertEqual([(x.node, x.code, x.message) for x in res.events], [(CLUSTER, "DISK_LOW", "Captures volume pvc:si-media/captures: 5% free")])   # no node prefix
        self.assertIsNone(e.process_cluster(T0 + 5, [disk("Captures", 95, "pvc:si-media/captures")]))        # nothing new, nothing to write
        ok = e.process_cluster(T0 + 10, [disk("Captures", 60, "pvc:si-media/captures")])
        self.assertEqual([x.code for x in ok.events], ["DISK_LOW_OK"])

    def test_service_crash_for_a_restarted_non_probe_pod(self):
        e = Engine(lambda: ZoneInfo("UTC"), lambda: False)
        e.load(CLUSTER, None, None, None, None)
        pod = {"uid": "u1", "name": "alarm-service-api-x", "namespace": "streaminsight-staging", "restarts": 0, "reason": None, "exit_code": 0}
        first = e.process_cluster(T0, [], [pod])
        self.assertEqual(first.events if first else [], [])                           # baseline, no event
        crashed = e.process_cluster(T0 + 5, [], [{**pod, "restarts": 1, "reason": "OOMKilled", "exit_code": 137}])
        self.assertEqual([(x.code, x.severity, x.source) for x in crashed.events], [("SERVICE_CRASH", "critical", "service")])
        self.assertIn("OOMKilled (exit code 137)", crashed.events[0].message)
        again = e.process_cluster(T0 + 10, [], [{**pod, "restarts": 1, "reason": "OOMKilled", "exit_code": 137}])
        self.assertTrue(again is None or not again.events)                            # once per restart
        clean = e.process_cluster(T0 + 15, [], [{**pod, "restarts": 2, "reason": "Completed", "exit_code": 0}])
        self.assertTrue(clean is None or not clean.events)                            # a clean restart (rollout, exit 0) is not a crash

    def test_unschedulable_flag_rule(self):
        e = Engine(lambda: ZoneInfo("UTC"), lambda: False)
        e.load(CLUSTER, None, None, None, None)
        res = e.process_cluster(T0, [], None, True, {"es-1": True})
        self.assertEqual([x.code for x in res.events], ["SOURCE_UNSCHEDULABLE"])
        res = e.process_cluster(T0 + 5, [], None, True, {"es-1": False})
        self.assertEqual([x.code for x in res.events], ["SOURCE_UNSCHEDULABLE_OK"])


if __name__ == "__main__":
    unittest.main()
