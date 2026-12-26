"""ProbeStore + Bus against the in-process fake NATS (real nats-py client): envelopes, ids, retries, outages, back-pressure, KV."""
from __future__ import annotations

import json
import random
import sqlite3
import tempfile
import time
import unittest
from pathlib import Path

from streamscope.store import Store

from probe_worker.bus import Bus
from probe_worker.store import NETWORK_COLUMNS, ProbeStore, SafeMeta, clean, project_row

from .fake_nats import FakeNats
from .helpers import Rig, ident, wait_until


def sample(i: int = 0, **extra):
    return {"sampled_at": 1000.0 + i, "bitrate_bps": 1.5e6 + i, "packets": 100 * i, "cc_errors": i % 3, "tei_errors": 0, "sync_errors": 0,
            "rtp_loss": 0, "pcr_interval_max_ms": 38.5, "network": {"iat_jitter_ms": 0.25, "df_ms": 2.0}, "receiver_lag_ms": 0.1,
            "socket_drops": 0, "socket_drops_total": 0, "receiver_cpu_percent": 12.5, "receiver_rss_bytes": 1 << 28, **extra}


class PublishTests(unittest.TestCase):
    def setUp(self):
        self.nats = FakeNats()
        self.rig = Rig(self.nats)

    def tearDown(self):
        self.rig.close()
        self.nats.close()

    def test_sample_envelope_subject_id_and_shadow_header(self):
        self.rig.store.metric("la", sample(1, srt={"connected": True, "t": 1001.0, "rtt_ms": 0.2}))
        wait_until(lambda: self.nats.messages("si.v1.telemetry.sample."), what="sample published")
        msg = self.nats.messages()[0]
        self.assertEqual(msg["subject"], "si.v1.telemetry.sample.la")
        self.assertEqual(msg["headers"]["Si-Shadow"], "true")
        boot = self.rig.ident.boot
        self.assertEqual(msg["msg_id"], f"probe/ls-la-0123456789/{boot}/s/1")
        doc = json.loads(msg["payload"])
        self.assertEqual((doc["schema"], doc["v"], doc["source_id"], doc["ts"], doc["producer"]), ("si.telemetry.sample", 1, "la", 1001.0, "probe-worker@1.0.0"))
        data = doc["data"]
        self.assertEqual((data["origin"], data["shadow"], data["active"], data["pod"], data["node"], data["boot"], data["seq"]),
                         ("probe", True, True, "probe-ls-la", "tsanalyzer", boot, 1))
        self.assertEqual(data["srt"]["rtt_ms"], 0.2)
        self.assertEqual(data["publisher_drops"], 0)
        self.assertEqual(set(data["row"]), {"ts", "bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss",
                                            "pcr_interval_max_ms", "ses_flags", *NETWORK_COLUMNS})
        self.assertEqual(data["row"]["iat_jitter_ms"], 0.25)           # taken from sample["network"]
        self.assertIsNone(data["row"]["mlr_pps"])                      # absent everywhere -> null, like the SQLite column
        self.assertLess(len(msg["payload"]), 2000)                     # the row projection, not the 3-7 KB sample

    def test_pid_alarm_scte35_and_primary_header(self):
        self.rig.store.ident.shadow = False
        self.rig.store.pid_metrics("la", 1500.0, {256: 1.0e6, 257: 2.5e5})
        self.rig.store.alarm("la", 1, "NO_SIGNAL", "no packets", pid=None, value=None, timestamp=1600.0)
        self.rig.store.scte35("la", {"timestamp": 1700.0, "command": "splice_insert", "summary": {"event_id": 5}})
        wait_until(lambda: len(self.nats.messages()) == 3, what="three messages")
        alarm, scte, pid = (json.loads(m["payload"]) for m in sorted(self.nats.messages(), key=lambda m: m["subject"]))
        self.assertEqual(sorted(m["subject"] for m in self.nats.messages()),
                         ["si.v1.alarm.raised", "si.v1.scte35.event", "si.v1.telemetry.pid.la"])
        self.assertEqual(alarm["schema"], "si.alarm.raised")
        self.assertEqual((alarm["ts"], alarm["data"]["code"], alarm["data"]["priority"], alarm["data"]["pid"], alarm["data"]["acknowledged"],
                          alarm["data"]["shadow"], alarm["data"]["origin"]), (1600.0, "NO_SIGNAL", 1, None, 0, False, "probe"))
        self.assertNotIn("legacy_id", alarm["data"])
        self.assertEqual(pid["schema"], "si.telemetry.pid")
        self.assertEqual(pid["data"]["rates"], {"256": 1.0e6, "257": 2.5e5})
        self.assertEqual((scte["schema"], scte["ts"], scte["data"]["origin"], scte["data"]["event"]["command"]), ("si.scte35.event", 1700.0, "live", "splice_insert"))
        self.assertTrue(all(m["headers"]["Si-Shadow"] == "false" for m in self.nats.messages()))
        # alarm and scte35 ids are uuid4 and double as Nats-Msg-Id
        ids = {m["subject"]: m["msg_id"] for m in self.nats.messages()}
        self.assertEqual(ids["si.v1.alarm.raised"], json.loads(self.nats.messages("si.v1.alarm.raised")[0]["payload"])["id"])
        self.assertTrue(ids["si.v1.telemetry.pid.la"].startswith("probe/ls-la-0123456789/"))

    def test_inactive_probe_publishes_telemetry_but_not_alarms_or_scte35(self):
        self.rig.store.ident.active = False
        self.rig.store.alarm("la", 1, "NO_SIGNAL", "x")
        self.rig.store.scte35("la", {"timestamp": 1.0})
        self.rig.store.metric("la", sample())
        wait_until(lambda: self.nats.messages("si.v1.telemetry.sample."))
        time.sleep(0.2)
        self.assertEqual([m["subject"] for m in self.nats.messages()], ["si.v1.telemetry.sample.la"])
        self.assertEqual(self.rig.store.suppressed_events, 2)
        self.assertFalse(json.loads(self.nats.messages()[0]["payload"])["data"]["active"])

    def test_missing_fixed_column_raises_like_legacy(self):
        broken = sample()
        del broken["bitrate_bps"]
        with self.assertRaises(KeyError):
            self.rig.store.metric("la", broken)

    def test_non_finite_numbers_become_null(self):
        self.rig.store.metric("la", sample(df_ms=float("nan"), bitrate_bps=float("inf")))
        wait_until(lambda: self.nats.messages())
        row = json.loads(self.nats.messages()[0]["payload"])["data"]["row"]
        self.assertIsNone(row["bitrate_bps"])
        self.assertIsNone(clean(float("nan")))

    def test_state_goes_to_the_kv_subject_and_can_be_read_back(self):
        self.rig.bus.put_state("SOURCE_STATE_SHADOW", "ls-la-0123456789", b'{"status":"running"}')
        wait_until(lambda: self.nats.messages("$KV."), what="kv put")
        self.assertEqual(self.nats.messages("$KV.")[0]["subject"], "$KV.SOURCE_STATE_SHADOW.ls-la-0123456789")
        self.assertEqual(self.rig.bus.kv_get("SOURCE_STATE_SHADOW", "ls-la-0123456789"), b'{"status":"running"}')
        self.assertIsNone(self.rig.bus.kv_get("SOURCE_STATE_SHADOW", "other"))

    def test_latest_state_wins(self):
        self.nats.blackhole()
        for i in range(5):
            self.rig.bus.put_state("B", "k", str(i).encode())
        self.assertEqual(self.rig.bus.pending(), 1)

    def test_detail_has_its_own_latest_value_slot(self):
        """cycle 23 C3: the PID detail never replaces the state in the single state slot."""
        self.nats.blackhole()
        for i in range(3):
            self.rig.bus.put_state("SOURCE_STATE", "k", str(i).encode())
            self.rig.bus.put_detail("SOURCE_DETAIL", "k", b"d" + str(i).encode())
        self.assertEqual(self.rig.bus.pending(), 2)

    def test_detail_goes_to_its_bucket(self):
        self.rig.bus.put_state("SOURCE_STATE", "ls-a", b'{"truncated":true}')
        self.rig.bus.put_detail("SOURCE_DETAIL", "ls-a", b'{"pid_names":{}}')
        wait_until(lambda: len(self.nats.messages("$KV.")) == 2, what="both kv puts")
        self.assertEqual(sorted(m["subject"] for m in self.nats.messages("$KV.")),
                         ["$KV.SOURCE_DETAIL.ls-a", "$KV.SOURCE_STATE.ls-a"])


class RetryTests(unittest.TestCase):
    def test_failed_publish_is_retried_with_the_same_id_and_stored_once(self):
        nats = FakeNats()
        rig = Rig(nats)
        try:
            nats.fail_acks = 3
            rig.store.metric("la", sample(1))
            wait_until(lambda: nats.messages("si.v1.telemetry."), what="eventually published")
            time.sleep(0.3)
            self.assertEqual(len(nats.messages("si.v1.telemetry.")), 1)
            self.assertGreaterEqual(nats.js_attempts, 2)
            self.assertGreaterEqual(rig.bus.stats()["publish_errors"], 3)
        finally:
            rig.close()
            nats.close()

    def test_unacknowledged_publish_is_resent_and_deduplicated(self):
        nats = FakeNats()
        rig = Rig(nats, ack_timeout_s=0.3)
        try:
            nats.drop_acks = True
            rig.store.alarm("la", 1, "X", "m")
            wait_until(lambda: nats.js_attempts >= 2, what="a resend", timeout=5)
            nats.drop_acks = False
            wait_until(lambda: rig.bus.pending() == 0, what="acknowledged")
            self.assertEqual(len(nats.messages("si.v1.alarm.")), 1)
            self.assertEqual(len({m["msg_id"] for m in nats.published}), len(nats.published))
        finally:
            rig.close()
            nats.close()

    def test_a_message_older_than_the_retry_window_is_dropped_and_counted(self):
        nats = FakeNats()
        rig = Rig(nats, ack_timeout_s=0.2, retry_until_s=0.5)
        try:
            nats.drop_acks = True
            rig.store.alarm("la", 1, "X", "m")
            wait_until(lambda: rig.bus.drops == 1, what="drop", timeout=6)
            self.assertEqual(rig.bus.pending(), 0)
            nats.drop_acks = False
            rig.store.alarm("la", 1, "Y", "m")                   # the bus keeps working afterwards
            wait_until(lambda: nats.messages("si.v1.alarm."), what="next alarm")
        finally:
            rig.close()
            nats.close()


class OutageTests(unittest.TestCase):
    def test_queues_are_bounded_never_block_and_drain_after_the_server_comes_back(self):
        nats = FakeNats()
        port = nats.port
        rig = Rig(nats, queue_fast=120, queue_events=50)
        try:
            wait_until(lambda: rig.bus.connected, what="connected")
            nats.stop()
            wait_until(lambda: not rig.bus.connected, what="disconnected")
            started = time.monotonic()
            for i in range(1000):
                rig.store.metric("la", sample(i))
            for i in range(200):
                rig.store.alarm("la", 1, f"C{i}", "m")
            elapsed = time.monotonic() - started
            self.assertLess(elapsed, 2.0, "enqueueing during an outage must not block the supervisor thread")
            stats = rig.bus.stats()
            self.assertEqual((stats["queued_fast"], stats["queued_events"]), (120, 50))
            self.assertEqual(stats["drops"], (1000 - 120) + (200 - 50))
            nats.restart()
            wait_until(lambda: rig.bus.pending() == 0, what="queues drained", timeout=15)
            codes = [json.loads(m["payload"])["data"]["code"] for m in nats.messages("si.v1.alarm.")]
            self.assertEqual(codes, [f"C{i}" for i in range(150, 200)])          # the OLDEST were dropped
            seqs = sorted(json.loads(m["payload"])["data"]["seq"] for m in nats.messages("si.v1.telemetry.sample."))
            self.assertEqual(seqs, list(range(881, 1001)))
            self.assertEqual(nats.port, port)
        finally:
            rig.close()
            nats.close()

    def test_publisher_drops_are_reported_in_the_next_sample(self):
        nats = FakeNats()
        rig = Rig(nats, queue_fast=2)
        try:
            wait_until(lambda: rig.bus.connected)
            nats.blackhole()                                      # nothing is acknowledged: items stay in flight / requeue
            nats.drop_acks = True
            for i in range(10):
                rig.store.metric("la", sample(i))
            self.assertGreater(rig.bus.drops, 0)
            drops = rig.bus.drops
            nats.blackhole(False)
            nats.drop_acks = False
            rig.store.metric("la", sample(99))
            wait_until(lambda: any(json.loads(m["payload"])["data"]["row"]["ts"] == 1099.0 for m in nats.messages("si.v1.telemetry.sample.")))
            last = [json.loads(m["payload"]) for m in nats.messages("si.v1.telemetry.sample.") if json.loads(m["payload"])["data"]["row"]["ts"] == 1099.0][0]
            self.assertGreaterEqual(last["data"]["publisher_drops"], drops)
        finally:
            rig.close()
            nats.close()

    def test_connect_options_detect_a_dead_connection_in_about_30_seconds(self):
        from probe_worker.bus import CONNECT_OPTIONS
        self.assertEqual((CONNECT_OPTIONS["ping_interval"], CONNECT_OPTIONS["max_outstanding_pings"]), (10, 2))
        self.assertEqual((CONNECT_OPTIONS["max_reconnect_attempts"], CONNECT_OPTIONS["reconnect_time_wait"]), (-1, 1))
        self.assertNotIn("retry_on_failed_connect", CONNECT_OPTIONS)      # not a nats-py option: Bus._main retries the first connect itself

    def test_starting_without_a_server_does_not_block_and_connects_later(self):
        nats = FakeNats()
        port = nats.port
        nats.stop()
        started = time.monotonic()
        rig = Rig(nats)
        try:
            rig.store.metric("la", sample(1))
            self.assertLess(time.monotonic() - started, 1.0)
            self.assertFalse(rig.bus.connected)
            nats.restart()
            wait_until(lambda: nats.messages("si.v1.telemetry."), what="published after the server appeared", timeout=15)
            self.assertEqual(nats.port, port)
        finally:
            rig.close()
            nats.close()


class RowProjectionTests(unittest.TestCase):
    """`row` equals the values `Store.metric` persists (store.py:100-121), for 200 recorded samples."""

    def test_row_equals_the_sqlite_row(self):
        rng = random.Random(7)
        with tempfile.TemporaryDirectory() as tmp:
            store = Store(Path(tmp) / "t.db")
            columns = ["ts", "bitrate_bps", "packets", "cc_errors", "tei_errors", "sync_errors", "rtp_loss", "pcr_interval_max_ms", "ses_flags", *NETWORK_COLUMNS]
            for i in range(200):
                s = sample(i, bitrate_bps=rng.random() * 5e7, packets=rng.randrange(10**7), pcr_interval_max_ms=rng.random() * 40)
                s["network"] = {c: rng.random() for c in NETWORK_COLUMNS if rng.random() < 0.7}
                for c in NETWORK_COLUMNS:
                    if rng.random() < 0.3:
                        s[c] = rng.random()
                if rng.random() < 0.5:
                    s["ses_flags"] = rng.randrange(1024)           # else not measured: null in both
                if rng.random() < 0.2:
                    s.pop("sampled_at")
                store.metric("la", s)
                row = project_row(s)
                stored = store.db.execute(f"SELECT {','.join(columns)} FROM metrics ORDER BY rowid DESC LIMIT 1").fetchone()
                if "sampled_at" in s:
                    self.assertEqual([row[c] for c in columns], list(stored), i)
                else:                                              # time.time() differs between the two calls
                    self.assertEqual([row[c] for c in columns[1:]], list(stored)[1:], i)
            store.db.close()


class SafeMetaTests(unittest.TestCase):
    def test_a_metadata_failure_is_counted_and_never_raised(self):
        class Failing:
            def put_meta(self, *a):
                raise OSError("down")

        nats = FakeNats()
        rig = Rig(nats)
        rig.store.catalog = Failing()
        try:
            with self.assertRaises(OSError):
                rig.store.set_capture_meta("/x.ts", "t", "r", "d", "s")      # the supervisor's trigger path sees the error
            SafeMeta(rig.store).set_capture_meta("/x.ts", "t", "r", "d", "s")  # the command path does not
            self.assertEqual(rig.store.meta_failures, 1)
        finally:
            rig.close()
            nats.close()


if __name__ == "__main__":
    unittest.main()
