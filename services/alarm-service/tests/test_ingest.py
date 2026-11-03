"""decode() validation and the Ingest loop against a fake stream: ordered application, restart from the DB cursor, gap and stream-reset
detection, poison messages, DB outage recovery, anti-entropy requests."""
from __future__ import annotations

import json
import threading
import unittest

import psycopg

from alarm_service import antientropy
from alarm_service.config import Config
from alarm_service.ingest import BadEvent, Delivered, Ingest, decode

from .helpers import FakeSource, make_store, needs_pg, raised_env, row_list, sync_env


def cfg(**env):
    base = {"AL_DB_URL": "x", "AL_ANTI_ENTROPY_S": "60", "AL_BATCH_MS": "1"}
    base.update(env)
    return Config.from_env(base)


class Clock:
    def __init__(self, t=1000.0):
        self.t = t

    def __call__(self):
        return self.t


class DecodeTest(unittest.TestCase):
    def d(self, subject, data, seq=1):
        return Delivered(subject, seq, data)

    def test_raised_legacy(self):
        o = decode(self.d("si.v1.alarm.raised", raised_env(9, 12.5, "S", 1, "C", "msg", 256, 3.5)), 0.0)
        self.assertEqual(o["op"], "legacy")
        self.assertEqual(o["row"], {"id": 9, "ts": 12.5, "stream_id": "S", "priority": 1, "code": "C", "message": "msg", "pid": 256, "value": 3.5})

    def test_ignored_subjects_are_none(self):
        for subject in ("si.v1.alarm.recorded", "si.v1.alarm.acked", "si.v1.alarm.other"):
            self.assertIsNone(decode(self.d(subject, b"{}"), 0.0))

    def test_malformed_events_raise(self):
        good = json.loads(raised_env(1, 1.0))
        def bad(mutate):
            env = json.loads(json.dumps(good))
            mutate(env)
            return json.dumps(env).encode()
        cases = [b"nope", b"[]", bad(lambda e: e.update(v=2)), bad(lambda e: e.update(schema="x")), bad(lambda e: e["data"].pop("priority")),
                 bad(lambda e: e["data"].update(priority="1")), bad(lambda e: e.update(source_id=5)), bad(lambda e: e.update(id="not-a-uuid")),
                 bad(lambda e: e["data"].update(legacy_id=0)), bad(lambda e: e["data"].update(origin="martian")),
                 bad(lambda e: e.update(ts="now")), bad(lambda e: e["data"].update(pid=1.5))]
        for raw in cases:
            with self.assertRaises(BadEvent, msg=raw[:80]):
                decode(self.d("si.v1.alarm.raised", raw), 0.0)

    def test_sync_rows_are_validated(self):
        with self.assertRaises(BadEvent):
            decode(self.d("si.v1.alarm.sync", sync_env(0, 1023, 5, [[1, 2.0]])), 0.0)
        o = decode(self.d("si.v1.alarm.sync", sync_env(0, 1023, 5, [row_list(1, 2.0, pid=3, value=1.5)], floor_ts=1.0)), 0.0)
        self.assertEqual((o["op"], o["from_id"], o["to_id"], o["upto_id"], o["floor_ts"]), ("sync", 0, 1023, 5, 1.0))
        self.assertEqual(o["rows"][0], {"id": 1, "ts": 2.0, "stream_id": "S1", "priority": 2, "code": "NO_SIGNAL", "message": "m", "pid": 3, "value": 1.5})


@needs_pg
class IngestTest(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.src = FakeSource()
        self.clock = Clock(1000.0)
        self.ing = Ingest(cfg(), self.store, self.src, clock=self.clock)

    def tearDown(self):
        self.store.drop()

    def raised(self, rid, ts=900.0, **kw):
        return self.src.add("si.v1.alarm.raised", raised_env(rid, ts, **kw))

    def count(self):
        return self.store.stats()["rows"]

    def test_applies_in_order_and_advances_the_db_cursor(self):
        for i in range(1, 6):
            self.raised(i)
        self.assertEqual(self.ing.step(), 5)
        self.assertEqual((self.count(), self.store.last_seq(), self.src.started), (5, 5, [1]))
        self.assertEqual(self.ing.step(), 0)

    def test_restart_resumes_from_the_stored_seq_and_redelivery_is_harmless(self):
        for i in range(1, 4):
            self.raised(i)
        self.ing.step()
        again = Ingest(cfg(), self.store, self.src, clock=self.clock)
        self.raised(4)
        again.step()
        self.assertEqual(self.src.started, [1, 4])
        self.assertEqual(self.count(), 4)
        # even a replay from seq 1 is skipped by last_seq and the (id, ts) rule
        self.src.cursor = 1
        again.step()
        self.assertEqual(self.count(), 4)
        self.assertEqual(self.store.last_seq(), 4)

    def test_other_subjects_advance_the_cursor_without_rows(self):
        self.src.add("si.v1.alarm.recorded", b"{}")
        self.src.add("si.v1.alarm.acked", b"{}")
        self.ing.step()
        self.assertEqual((self.count(), self.store.last_seq()), (0, 2))

    def test_poison_message_is_skipped_and_counted(self):
        self.raised(1)
        self.src.add("si.v1.alarm.raised", b"{broken")
        self.raised(2)
        self.ing.step()
        self.assertEqual(self.count(), 2)
        self.assertEqual(self.ing.metrics.counters["events_rejected_total"], 1)

    def test_rows_older_than_retention_are_dropped(self):
        self.raised(1, ts=1000.0 - 40 * 86400)
        self.raised(2, ts=990.0)
        self.ing.step()
        self.assertEqual(self.count(), 1)

    def test_gap_after_eviction_triggers_a_resync(self):
        self.src.first_seq = 100                    # the stream no longer holds seq 1..99
        self.store.set_last_seq(10)
        self.raised(1)
        self.ing.step()
        self.assertTrue(self.ing.force_resync.is_set())
        self.assertEqual(self.ing.metrics.counters["ingest_gaps_total"], 1)

    def test_no_false_gap_when_other_subjects_interleave(self):
        # the stream still holds seq 1.. (first_seq <= last_seq + 1): the first delivered alarm seq may be larger, which is normal
        self.store.set_last_seq(2)
        self.src.add("x", b"")
        self.src.add("x", b"")
        self.src.add("x", b"")
        self.raised(1)                               # seq 4
        self.ing.step()
        self.assertFalse(self.ing.force_resync.is_set())

    def test_stream_recreated_resets_the_cursor_and_resyncs(self):
        self.store.set_last_seq(500)
        self.raised(1)                               # the new stream has only seq 1
        self.ing.step()
        self.assertTrue(self.ing.force_resync.is_set())
        self.assertEqual(self.src.started, [1])
        self.assertEqual(self.store.last_seq(), 1)
        self.assertEqual(self.count(), 1)

    def test_db_outage_resubscribes_from_the_stored_cursor(self):
        for i in range(1, 4):
            self.raised(i)
        real = self.store.apply_batch
        calls = {"n": 0}

        def flaky(*a, **kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise psycopg.OperationalError("db down")
            return real(*a, **kw)
        self.store.apply_batch = flaky
        stop = threading.Event()
        orig_wait = stop.wait
        stop.wait = lambda t=None: (orig_wait(0), None)[1]            # no real back-off in the test

        def run():
            self.ing.run_forever(stop)
        th = threading.Thread(target=run, daemon=True)
        th.start()
        for _ in range(200):
            if self.count() == 3:
                break
            threading.Event().wait(0.02)
        stop.set()
        th.join(5)
        self.assertEqual(self.count(), 3)
        self.assertEqual(self.src.started[:2], [1, 1])                # the failed batch was re-read from the stored cursor (still 0)
        self.assertGreaterEqual(self.src.stopped, 1)

    def test_sync_deletes_arrive_in_order_after_raised(self):
        self.raised(1)
        self.raised(2)
        self.src.add("si.v1.alarm.sync", sync_env(0, 1023, 2, [row_list(2, 900.0)]))
        self.raised(3, ts=950.0)
        self.ing.step()
        with self.store._conn() as conn:
            self.assertEqual([r[0] for r in conn.execute("SELECT id FROM alarms ORDER BY id").fetchall()], [2, 3])
        self.assertEqual(self.ing.synced_changed, 1)

    # ------------------------------------------------------------------ anti-entropy and housekeeping
    def test_anti_entropy_sends_the_digest_and_records_the_window(self):
        for i in range(1, 4):
            self.raised(i, ts=900.0 + i)
        self.ing.step()
        self.assertTrue(self.ing.antientropy.run())
        subject, req = self.src.requests[-1]
        self.assertEqual(subject, "si.v1.legacy.bridge.resync.alarms")
        self.assertEqual((req["upto_id"], req["applied_seq"]), (3, 3))
        self.assertEqual(req["digest"], {"0": [3, int(901.0 * 1e6) + int(902.0 * 1e6) + int(903.0 * 1e6)]})
        self.assertEqual(self.store.get_meta("window_start_ts"), "500.0")           # from the bridge reply
        self.assertEqual(req["floor_ts"], 0.0)         # window unknown yet: max(0, now - retention) is 0 only because now < retention here

    def test_second_request_uses_the_bridge_window_as_floor(self):
        self.store.set_meta("window_start_ts", "950.0")
        self.raised(1, ts=900.0)
        self.raised(2, ts=960.0)
        self.ing.step()
        self.ing.antientropy.run()
        _, req = self.src.requests[-1]
        self.assertEqual(req["floor_ts"], 950.0)
        self.assertEqual(req["digest"], {"0": [1, int(960.0 * 1e6)]})

    def test_bridge_down_is_not_fatal(self):
        self.src.reply = TimeoutError("no responders")
        self.assertFalse(self.ing.antientropy.run())
        self.assertEqual(self.ing.metrics.counters["antientropy_failures_total"], 1)
        self.src.reply = b'{"accepted": false, "error": "bad"}'
        self.assertFalse(self.ing.antientropy.run())

    def test_housekeeping_runs_antientropy_only_when_due_and_lag_is_small(self):
        self.ing.housekeeping()
        self.assertEqual(len(self.src.requests), 1)                      # due at start (last_ae = 0)
        self.ing.housekeeping()
        self.assertEqual(len(self.src.requests), 1)                      # not due again
        self.clock.t += 61
        self.src.pending = lambda: 500
        self.ing.housekeeping()
        self.assertEqual(len(self.src.requests), 1)                      # backlog: never compare against it
        self.src.pending = lambda: 0
        self.clock.t += 6                                               # next status refresh sees the drained backlog
        self.ing.housekeeping()
        self.assertEqual(len(self.src.requests), 2)

    def test_forced_resync_ignores_the_period(self):
        self.ing.housekeeping()
        self.ing.force_resync.set()
        self.ing.housekeeping()
        self.assertEqual(len(self.src.requests), 2)

    def test_admin_resync_flag_in_the_database_triggers_a_run(self):
        self.ing.housekeeping()
        self.store.set_meta("resync_requested", "1")
        self.clock.t += 6                                               # past the poll interval
        self.ing.housekeeping()
        self.assertEqual(len(self.src.requests), 2)
        self.assertEqual(self.store.get_meta("resync_requested"), "")

    def test_status_is_published_to_meta_for_the_api_stats(self):
        self.raised(1)
        self.ing.step()
        self.ing.publish_status()
        status = json.loads(self.store.get_meta("ingest_status"))
        self.assertEqual((status["stream_last_seq"], status["ingest_lag_messages"]), (1, 0))

    def test_mismatch_gauge_counts_sync_messages_that_repaired_rows(self):
        self.raised(1)
        self.src.add("si.v1.alarm.sync", sync_env(0, 1023, 1, []))       # the service had a ghost; sync removes row 1
        self.ing.step()
        self.assertEqual(self.ing.synced_changed, 1)
        self.clock.t += 61
        self.ing.housekeeping()
        self.assertEqual(self.ing.metrics.gauges["antientropy_mismatched_blocks"], 1)
        self.clock.t += 61
        self.ing.housekeeping()
        self.assertEqual(self.ing.metrics.gauges["antientropy_mismatched_blocks"], 0)


class RequestShape(unittest.TestCase):
    def test_build_request(self):
        r = antientropy.build_request({3: (2, 10), 1: (1, 5)}, 10.5, 99, 7, "abc")
        self.assertEqual(r, {"request_id": "abc", "floor_ts": 10.5, "upto_id": 99, "applied_seq": 7, "digest": {"1": [1, 5], "3": [2, 10]}})


if __name__ == "__main__":
    unittest.main()
