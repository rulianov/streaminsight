"""The leader runtime on PostgreSQL (needs HS_TEST_DB_URL): one transaction per sample, outbox, restart and failover without re-firing, fencing, dead letter,
shadow/live subject, drain and the Lease hand-over (gates G5, G10, G11, G15 logic)."""
from __future__ import annotations

import threading
import time
import unittest

from health_service.store import FencedError

from .fakes import cr, disk, nic, node_obj, node_value, pod_obj
from .helpers import T0, Clock, Stack, needs_db


@needs_db
class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.s = Stack()
        self.s.activate()

    def tearDown(self):
        self.s.close()

    def test_a_sample_commits_history_node_row_events_and_outbox_in_one_transaction(self):
        for i in range(4):
            self.assertTrue(self.s.sample(node_value("tsanalyzer", T0 + 5 * i, i + 1, cpu=95.0)))
        self.assertEqual(self.s.codes(), ["HIGH_CPU"])
        rows = self.s.store.qd("SELECT * FROM host_samples ORDER BY ts")
        self.assertEqual(len(rows), 4)
        self.assertEqual((rows[0]["node"], rows[0]["cpu"], rows[0]["swap"]), ("tsanalyzer", 95.0, 0.0))
        node = self.s.store.q("SELECT last_sample_ts, last_seq, boot_time FROM nodes WHERE node='tsanalyzer'")[0]
        self.assertEqual(tuple(node), (T0 + 15, 4, 1_762_000_000.0))
        self.assertEqual(self.s.store.q("SELECT count(*) FROM outbox WHERE published_at IS NULL")[0][0], 1)
        self.assertEqual(self.s.store.q("SELECT state->'active' FROM rule_state WHERE node='tsanalyzer'")[0][0], {"HIGH_CPU": True})

    def test_the_same_sample_twice_is_processed_once(self):
        v = node_value("tsanalyzer", T0, 1)
        self.assertTrue(self.s.sample(v))
        self.assertFalse(self.s.sample(v))
        self.assertEqual(self.s.store.q("SELECT count(*) FROM host_samples")[0][0], 1)

    def test_outbox_publishes_in_id_order_once_with_the_envelope_and_shadow_subject(self):
        run = [node_value("tsanalyzer", T0, 1, udp_rcvbuf=0, udp_in=0), node_value("tsanalyzer", T0 + 5, 2, udp_rcvbuf=12, udp_in=12, oom=0)]
        for v in run:
            self.s.sample(v)
        self.assertEqual(self.s.runtime.flush_outbox(2.0), 1)
        self.assertEqual(self.s.runtime.flush_outbox(2.0), 0)
        subject, msg_id, env = self.s.pub.sent[0]
        ev = self.s.events()[0]
        self.assertEqual((subject, msg_id), ("si.v1.health.shadow.event", f"health-service/events/{ev['id']}"))
        self.assertEqual((env["schema"], env["v"], env["source_id"], env["producer"]), ("si.health.event", 1, "kernel", "health-service@" + self.s.cfg.version))
        self.assertEqual(env["data"], {"origin": "health-service", "severity": "critical", "source": "kernel", "code": "KERNEL_UDP_DROPS",
                                       "message": "Kernel dropped 12 UDP datagrams: socket receive buffer full (host-wide RcvbufErrors)", "node": "tsanalyzer"})
        import uuid
        self.assertEqual(env["id"], str(uuid.uuid5(uuid.NAMESPACE_URL, msg_id)))
        self.assertEqual(env["ts"], T0 + 5)

    def test_publish_failure_keeps_rows_in_order_and_recovery_publishes_each_once(self):
        for i, c in enumerate([95.0, 95.0, 95.0, 10.0]):
            self.s.sample(node_value("tsanalyzer", T0 + 5 * i, i + 1, cpu=c))
        self.s.pub.fail = True
        self.assertEqual(self.s.runtime.flush_outbox(1.0), 0)
        self.assertEqual(self.s.store.q("SELECT count(*), max(attempts) FROM outbox WHERE published_at IS NULL")[0], (2, 1))
        self.s.pub.fail = False
        self.assertEqual(self.s.runtime.flush_outbox(1.0), 2)
        self.assertEqual([m[2]["data"]["code"] for m in self.s.pub.sent], ["HIGH_CPU", "HIGH_CPU_OK"])
        self.assertEqual(len({m[1] for m in self.s.pub.sent}), 2)

    def test_event_subject_is_a_runtime_setting_and_old_rows_keep_their_subject(self):
        for i, c in enumerate([95.0, 95.0, 95.0]):
            self.s.sample(node_value("tsanalyzer", T0 + 5 * i, i + 1, cpu=c))
        self.s.store.set_setting("event_subject", "live", "test")
        self.s.clock.t += 3
        self.s.sample(node_value("tsanalyzer", T0 + 15, 4, cpu=10.0))
        self.s.runtime.flush_outbox(1.0)
        self.assertEqual([m[0] for m in self.s.pub.sent], ["si.v1.health.shadow.event", "si.v1.health.event"])

    def test_restart_mid_condition_does_not_refire_and_still_sends_the_recovery(self):
        for i in range(4):
            self.s.sample(node_value("tsanalyzer", T0 + 5 * i, i + 1, cpu=95.0))
        self.s.runtime.stop_event.set()
        second = Stack(schema=self.s.schema, pod="pod-b", store=self.s.store, kube=self.s.kube, clock=self.s.clock)
        self.s.runtime.elector.release()
        second.activate()
        self.assertEqual(second.runtime.epoch, self.s.runtime.epoch + 1)
        second.sample(node_value("tsanalyzer", T0 + 20, 5, cpu=95.0))
        second.sample(node_value("tsanalyzer", T0 + 25, 6, cpu=20.0))
        self.assertEqual(self.s.codes(), ["HIGH_CPU", "HIGH_CPU_OK"])

    def test_counter_burst_across_a_failover_is_reported_once(self):
        self.s.sample(node_value("tsanalyzer", T0, 1, udp_rcvbuf=0, udp_in=0))
        second = Stack(schema=self.s.schema, pod="pod-b", store=self.s.store, kube=self.s.kube, clock=self.s.clock)
        self.s.runtime.elector.release()
        second.activate()
        second.sample(node_value("tsanalyzer", T0 + 5, 2, udp_rcvbuf=500, udp_in=500))
        second.sample(node_value("tsanalyzer", T0 + 10, 3, udp_rcvbuf=500, udp_in=500))
        self.assertEqual(self.s.codes(), ["KERNEL_UDP_DROPS"])
        self.assertIn("500 UDP datagrams", self.s.events()[0]["message"])

    def test_a_fenced_leader_cannot_write_and_the_process_is_told_to_stop(self):
        self.s.sample(node_value("tsanalyzer", T0, 1))
        self.s.store.become_leader("pod-b")                          # another instance took over (epoch + 1)
        with self.assertRaises(FencedError):
            self.s.runtime.process_node("tsanalyzer", node_value("tsanalyzer", T0 + 5, 2, cpu=99.0, udp_rcvbuf=0), "x")
        self.assertEqual(self.s.store.q("SELECT count(*) FROM host_samples")[0][0], 1)          # nothing half written
        self.assertFalse(self.s.store.outbox_done(1, self.s.runtime.epoch))                      # a fenced leader cannot mark outbox rows either
        self.s.put(node_value("tsanalyzer", T0 + 10, 3))
        t = threading.Thread(target=self.s.runtime.tick_loop, daemon=True)
        t.start()
        t.join(5)
        self.assertEqual(self.s.lost, ["fenced"])
        self.assertTrue(self.s.runtime.fenced)

    def test_a_failed_transaction_drops_the_node_and_reloads_state_from_postgresql(self):
        for i in range(3):
            self.s.sample(node_value("tsanalyzer", T0 + 5 * i, i + 1, cpu=95.0))               # HIGH_CPU raised and committed at sample 3
        real = self.s.store.commit
        calls = []

        def flaky(*a, **k):
            calls.append(1)
            if len(calls) == 1:
                raise OSError("connection reset")
            return real(*a, **k)
        self.s.store.commit = flaky
        self.assertFalse(self.s.sample(node_value("tsanalyzer", T0 + 15, 4, cpu=10.0)))          # the recovery event was computed in memory, the commit failed
        self.assertFalse(self.s.runtime.engine.known("tsanalyzer"))                              # in-memory state dropped, never half applied
        self.s.runtime.tick()                                                                    # the sample is still in the cache: reload from PostgreSQL, process again
        self.assertEqual(self.s.codes(), ["HIGH_CPU", "HIGH_CPU_OK"])                            # recovered exactly once from the persisted state
        self.assertEqual(self.s.metrics.get("health_commit_errors_total"), 1)

    def test_poison_values_go_to_the_dead_letter_and_good_samples_keep_flowing(self):
        self.s.sample(node_value("tsanalyzer", T0, 1))
        for raw in (b"{garbage", b'{"schema":"si.node.state","v":1,"node":"tsanalyzer","at":NaN,"seq":2,"kernel":{},"interfaces":[]}', b"x" * 300_000,
                    b'{"schema":"si.node.state","v":1,"node":"tsanalyzer","at":1,"seq":3,"kernel":{"udp":{"RcvbufErrors":-4}},"interfaces":[]}'):
            self.s.nodes.on_entry("tsanalyzer", raw)
        self.s.runtime.tick()
        rows = self.s.store.qd("SELECT kind, key, error, length(raw) AS n FROM dead_letter ORDER BY id")
        self.assertEqual(len(rows), 4)
        self.assertEqual(rows[2]["n"], 65536)                                                    # raw kept up to 64 KiB
        self.assertTrue(self.s.sample(node_value("tsanalyzer", T0 + 5, 4)))
        self.assertEqual(self.s.codes(), [])                                                     # no event from bad data

    def test_host_reboot_event_text_and_node_row(self):
        self.s.sample(node_value("tsanalyzer", T0, 1, boot=1_762_000_000.0))
        self.s.sample(node_value("tsanalyzer", T0 + 5, 2, boot=T0 + 1))
        ev = self.s.events()
        self.assertEqual([e["code"] for e in ev], ["HOST_REBOOT"])
        self.assertTrue(ev[0]["message"].startswith("Host booted at 2025-11-09 "))
        self.assertIn("EST; last sample before it 2025-11-09 ", ev[0]["message"])
        self.assertEqual(ev[0]["ts"], T0 + 1)

    def test_cluster_scope_stale_node_and_service_crash(self):
        k = self.s.kube
        k.nodes = [node_obj("tsanalyzer", True, {"streaminsight.io/multicast": "true"})]
        k.pods["streaminsight-staging"] = [pod_obj("u1", "alarm-service-api-x", restarts=0), pod_obj("u2", "probe-a", probe=True, restarts=0)]
        self.s.sync_kube()
        self.s.sample(node_value("tsanalyzer", T0, 1, rmem_max=1000))                            # multicast node with a low rmem_max
        self.s.runtime.last_periodic = 0
        self.s.runtime.tick()
        k.pods["streaminsight-staging"] = [pod_obj("u1", "alarm-service-api-x", restarts=1, reason="OOMKilled", exit_code=137),
                                           pod_obj("u2", "probe-a", probe=True, restarts=3, reason="Error", exit_code=1)]
        self.s.sync_kube()
        self.s.clock.t += 40                                                                      # the agent went silent for 40 s on a Ready node
        self.s.runtime.last_periodic = 0
        self.s.runtime.tick()
        codes = [(e["node"], e["code"]) for e in self.s.events()]
        self.assertIn(("tsanalyzer", "RMEM_MAX_LOW"), codes)
        self.assertIn(("tsanalyzer", "NODE_STALE"), codes)
        self.assertIn(("cluster", "SERVICE_CRASH"), codes)
        self.assertEqual(sum(1 for _n, c in codes if c == "SERVICE_CRASH"), 1)                    # the probe pod's restarts are RECEIVER_RESTART's business

    def test_rules_can_be_switched_at_runtime(self):
        self.s.store.set_setting("rule_node_stale", False, "test")
        self.s.runtime.flags_at = 0
        self.s.runtime.refresh_flags(self.s.clock())
        self.assertFalse(self.s.runtime.flags["node_stale"])

    def test_drain_flushes_the_outbox_and_hands_the_lease_back_at_once(self):
        for i in range(4):
            self.s.sample(node_value("tsanalyzer", T0 + 5 * i, i + 1, cpu=95.0))
        started = time.monotonic()
        self.s.runtime.drain()
        took = time.monotonic() - started
        self.assertLess(took, 2.0)
        self.assertEqual(len(self.s.pub.sent), 1)                                                # flushed before the release
        lease = self.s.kube.get_lease("streaminsight-ingest", "health-service")
        self.assertIsNone(lease["spec"]["holderIdentity"])
        self.assertTrue(self.s.runtime.lease_stop.is_set())
        standby = Stack(schema=self.s.schema, pod="pod-b", store=self.s.store, kube=self.s.kube, clock=self.s.clock)
        self.assertTrue(standby.runtime.elector.try_acquire_or_renew())                          # takes over on its first attempt (<= one retry period)

    def test_activation_waits_for_the_database_and_keeps_the_lease(self):
        s2 = Stack(schema="hs_test_nodb_" + self.s.schema[-6:], store=self.s.store, kube=self.s.kube)
        s2.cfg = s2.cfg                                                                           # the schema does not exist: become_leader fails
        s2.runtime.store = type("Broken", (), {"become_leader": staticmethod(lambda h: (_ for _ in ()).throw(OSError("db down"))), "load_nodes": staticmethod(lambda: {})})()
        self.s.runtime.elector.release()
        self.assertTrue(s2.runtime.elector.try_acquire_or_renew())
        s2.runtime._activate()
        self.assertFalse(s2.runtime.active)
        self.assertTrue(s2.runtime.elector.leader)


@needs_db
class Retention(unittest.TestCase):
    def test_prune_by_retention_days_and_seven_days_for_outbox_and_dead_letter(self):
        s = Stack()
        try:
            s.activate()
            now = s.clock()
            old, recent = now - 31 * 86400, now - 86400
            for ts, tag in ((old, "old"), (recent, "recent")):
                s.store.commit(s.runtime.epoch, "n1", [{"ts": ts, "node": "n1", "severity": "info", "source": "x", "code": tag, "message": tag}], {}, "x", None, ts, 1,
                               {"t": ts, "cpu": 1.0, "app_cpu": 1.0, "memory": 1.0, "app_memory": 1.0, "swap": 0.0, "load1": 1.0})
            s.store.x("INSERT INTO dead_letter (at, kind, key, error, raw) VALUES (%s, 'k', 'k', 'e', ''), (%s, 'k', 'k', 'e', '')", (now - 8 * 86400, now))
            gone = s.store.prune(30, now)
            self.assertEqual((gone["events"], gone["host_samples"], gone["dead_letter"]), (1, 1, 1))
            self.assertEqual([e["code"] for e in s.events()], ["recent"])
        finally:
            s.close()


if __name__ == "__main__":
    unittest.main()
