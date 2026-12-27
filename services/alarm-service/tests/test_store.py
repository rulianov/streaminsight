"""PgStore on real PostgreSQL: migrate, upsert semantics, sync apply, ordered-ingest skip, digest, ack, purge, outbox, retention."""
from __future__ import annotations

import json
import time
import unittest

from alarm_service.ingest import Delivered, decode

from .helpers import make_store, needs_pg, raised_env, row_list, sync_env


def op(seq, rid, ts, **kw):
    return decode(Delivered("si.v1.alarm.raised", seq, raised_env(rid, ts, **kw)), 0.0)


def sync_op(seq, from_id, to_id, upto_id, rows, floor_ts=0.0, window_start_ts=0.0):
    return decode(Delivered("si.v1.alarm.sync", seq, sync_env(from_id, to_id, upto_id, rows, floor_ts, window_start_ts)), 0.0)


def ids(store):
    with store._conn() as conn:
        return [r[0] for r in conn.execute("SELECT id FROM alarms ORDER BY id").fetchall()]


@needs_pg
class StoreTest(unittest.TestCase):
    def setUp(self):
        self.s = make_store()

    def tearDown(self):
        self.s.drop()

    def test_migrate_is_idempotent_and_ping_works(self):
        self.assertEqual(self.s.migrate(), 3)          # step 2: alarm_counts_15m; step 3 (2.7.0): incidents
        self.assertEqual(self.s.migrate(), 3)
        self.s.ping()

    def test_text_columns_use_c_collation(self):
        with self.s._conn() as conn:
            got = conn.execute("SELECT column_name, collation_name FROM information_schema.columns "
                               "WHERE table_schema=%s AND table_name='alarms' AND column_name IN ('stream_id','code')",
                               (self.s.schema,)).fetchall()
        self.assertEqual(dict(got), {"stream_id": "C", "code": "C"})

    def test_insert_then_same_id_and_ts_is_a_noop_that_keeps_ack(self):
        r1 = self.s.apply_batch([op(1, 7, 100.5)], 1)
        self.assertEqual((r1.inserted, r1.replaced, r1.noop, r1.last_seq), (1, 0, 0, 1))
        self.s.ack(ids=[7], by="ann")
        r2 = self.s.apply_batch([op(2, 7, 100.5)], 2)
        self.assertEqual((r2.inserted, r2.replaced, r2.noop), (0, 0, 1))
        [row] = self.s.alarm_list({"since": 0, "until": 1e12}, 10)
        self.assertEqual(row["acknowledged"], 1)

    def test_same_id_new_ts_replaces_the_row_and_resets_ack(self):
        self.s.apply_batch([op(1, 7, 100.5, stream_id="OLD")], 1)
        self.s.ack(ids=[7])
        r = self.s.apply_batch([op(2, 7, 200.25, stream_id="NEW", code="X")], 2)
        self.assertEqual((r.inserted, r.replaced), (0, 1))
        [row] = self.s.alarm_list({"since": 0, "until": 1e12}, 10)
        self.assertEqual((row["ts"], row["stream_id"], row["code"], row["acknowledged"]), (200.25, "NEW", "X", 0))
        with self.s._conn() as conn:
            self.assertEqual(conn.execute("SELECT acked_at, acked_by, src_seq FROM alarms").fetchone(), (None, None, 2))

    def test_seq_not_above_last_seq_is_skipped(self):
        self.s.apply_batch([op(5, 1, 10.0)], 5)
        r = self.s.apply_batch([op(3, 2, 11.0), op(5, 3, 12.0), op(6, 4, 13.0)], 6)
        self.assertEqual(r.inserted, 1)
        self.assertEqual(ids(self.s), [1, 4])
        self.assertEqual(self.s.last_seq(), 6)
        self.s.apply_batch([], 4)                                   # never moves backwards
        self.assertEqual(self.s.last_seq(), 6)

    def test_empty_batch_with_skipped_messages_still_advances_the_cursor(self):
        self.s.apply_batch([], 41)                                  # e.g. only recorded/acked events were read
        self.assertEqual(self.s.last_seq(), 41)

    def test_floats_round_trip_exactly(self):
        ts, value = 1700000000.123456789, 0.1 + 0.2
        self.s.apply_batch([op(1, 1, ts, value=value)], 1)
        [row] = self.s.alarm_list({"since": 0, "until": 2e9}, 1)
        self.assertEqual((row["ts"], row["value"]), (ts, value))

    def test_probe_origin_gets_native_ids_and_is_deduplicated_by_event_id(self):
        probe = op(1, 0, 50.0, origin="probe", stream_id="P")
        r = self.s.apply_batch([probe], 1)
        self.assertEqual(r.probe_inserted, 1)
        again = dict(probe, seq=2)
        r2 = self.s.apply_batch([again], 2)
        self.assertEqual((r2.probe_inserted, r2.noop), (0, 1))
        [rid] = ids(self.s)
        self.assertGreaterEqual(rid, 1_000_000_000)

    def test_shadow_probe_events_are_never_stored(self):
        o = op(1, 0, 50.0, origin="probe", shadow=True)
        self.assertEqual(o["op"], "shadow")
        r = self.s.apply_batch([o], 1)
        self.assertEqual(ids(self.s), [])
        self.assertEqual(r.last_seq, 1)

    def test_events_below_the_floor_are_dropped(self):
        o = decode(Delivered("si.v1.alarm.raised", 1, raised_env(1, 100.0)), 500.0)
        self.assertEqual(o["op"], "stale")
        self.s.apply_batch([o], 1)
        self.assertEqual(ids(self.s), [])

    # ------------------------------------------------------------------ sync
    def seed(self, n=10):
        self.s.apply_batch([op(i, i, 100.0 + i) for i in range(1, n + 1)], n)
        return n

    def test_sync_inserts_replaces_and_deletes_inside_its_range(self):
        self.seed(10)
        rows = [row_list(2, 102.0), row_list(5, 999.0, stream_id="CHANGED"), row_list(11, 111.0)]     # 2 same, 5 changed, 11 new; others gone
        r = self.s.apply_batch([sync_op(11, 1, 20, 20, rows, floor_ts=0.0)], 11)
        self.assertEqual((r.sync_upserted, r.sync_deleted), (2, 8))
        self.assertEqual(ids(self.s), [2, 5, 11])
        by_id = {x["id"]: x for x in self.s.alarm_list({"since": 0, "until": 1e12}, 10)}
        self.assertEqual((by_id[5]["ts"], by_id[5]["stream_id"]), (999.0, "CHANGED"))

    def test_sync_is_bounded_by_upto_id(self):
        self.seed(10)
        r = self.s.apply_batch([sync_op(11, 1, 1023, 5, [])], 11)       # only ids 1..5 are in scope; 6..10 arrived after the request
        self.assertEqual(r.sync_deleted, 5)
        self.assertEqual(ids(self.s), [6, 7, 8, 9, 10])

    def test_sync_is_bounded_by_floor_ts(self):
        self.seed(10)
        r = self.s.apply_batch([sync_op(11, 1, 1023, 10, [], floor_ts=105.5)], 11)      # rows with ts < 105.5 are out of scope
        self.assertEqual(ids(self.s), [1, 2, 3, 4, 5])
        self.assertEqual(r.sync_deleted, 5)

    def test_sync_does_not_touch_probe_rows(self):
        self.seed(3)
        self.s.apply_batch([op(4, 0, 105.0, origin="probe")], 4)
        self.s.apply_batch([sync_op(5, 0, 2**40, 2**40, [])], 5)
        [rid] = ids(self.s)
        self.assertGreaterEqual(rid, 1_000_000_000)

    def test_sync_records_the_bridge_window(self):
        self.s.apply_batch([sync_op(1, 0, 1023, 1023, [], window_start_ts=1234.5)], 1)
        self.assertEqual(self.s.get_meta("window_start_ts"), "1234.5")

    def test_sync_and_raised_in_stream_order_converge(self):
        # raised(5) -> legacy deleted it and sync says so -> a later raised(6) is kept
        self.s.apply_batch([op(1, 5, 10.0), sync_op(2, 0, 1023, 5, []), op(3, 6, 11.0)], 3)
        self.assertEqual(ids(self.s), [6])

    # ------------------------------------------------------------------ digest
    def test_digest_blocks_counts_and_sums(self):
        self.s.apply_batch([op(1, 1, 100.0000009), op(2, 1023, 200.5), op(3, 1024, 300.25), op(4, 5000, 400.0)], 4)
        digest, upto = self.s.digest(0.0)
        self.assertEqual(upto, 5000)
        self.assertEqual(digest[0], (2, int(100.0000009 * 1e6) + int(200.5 * 1e6)))
        self.assertEqual(digest[1], (1, int(300.25 * 1e6)))
        self.assertEqual(digest[4], (1, 400_000_000))
        digest2, _ = self.s.digest(250.0)
        self.assertEqual(sorted(digest2), [1, 4])

    # ------------------------------------------------------------------ ack / purge / outbox
    def test_ack_by_ids_counts_only_changes_and_unack_reverts(self):
        self.seed(5)
        self.assertEqual(self.s.ack(ids=[1, 2, 99], by="ann"), 2)
        self.assertEqual(self.s.ack(ids=[1, 2], by="ann"), 0)
        self.assertEqual(self.s.ack(ids=[2], acknowledged=False), 1)
        flags = {r["id"]: r["acknowledged"] for r in self.s.alarm_list({"since": 0, "until": 1e12}, 10)}
        self.assertEqual((flags[1], flags[2], flags[3]), (1, 0, 0))
        with self.s._conn() as conn:
            self.assertEqual(conn.execute("SELECT acked_by FROM alarms WHERE id=1").fetchone()[0], "ann")

    def test_bulk_ack_by_filter_never_touches_later_alarms(self):
        self.s.apply_batch([op(1, 1, 100.0, code="A"), op(2, 2, 110.0, code="A"), op(3, 3, 120.0, code="B")], 3)
        f = {"since": 0.0, "until": 105.0, "code": "A"}
        self.assertEqual(self.s.ack(filters=f), 1)
        self.s.apply_batch([op(4, 4, 130.0, code="A")], 4)
        flags = {r["id"]: r["acknowledged"] for r in self.s.alarm_list({"since": 0, "until": 1e12}, 10)}
        self.assertEqual(flags, {1: 1, 2: 0, 3: 0, 4: 0})

    def test_ack_publishes_an_event_through_the_outbox(self):
        self.seed(2)
        self.s.ack(ids=[1], by="ann")
        self.assertEqual(self.s.outbox_count(), 1)
        seen = []
        sent, err = self.s.outbox_run(lambda subject, msg_id, payload: seen.append((subject, msg_id, json.loads(payload))))
        self.assertEqual((sent, err), (1, None))
        subject, msg_id, env = seen[0]
        self.assertEqual((subject, env["data"]["action"], env["data"]["ids"], env["data"]["count"], env["data"]["by"]), ("si.v1.alarm.acked", "ack", [1], 1, "ann"))
        self.assertTrue(msg_id.startswith("alarm-service/acked/"))
        self.assertEqual(self.s.outbox_count(), 0)

    def test_recorded_events_only_when_enabled(self):
        self.s.apply_batch([op(1, 1, 10.0)], 1, publish_recorded=False)
        self.assertEqual(self.s.outbox_count(), 0)
        self.s.apply_batch([op(2, 2, 11.0), op(3, 1, 10.0)], 3, publish_recorded=True)       # 1 is a no-op: no event
        seen = []
        self.s.outbox_run(lambda *a: seen.append(a))
        self.assertEqual(len(seen), 1)
        self.assertEqual(json.loads(seen[0][2])["data"]["alarm_id"], 2)

    def test_outbox_failure_keeps_the_row(self):
        self.seed(1)
        self.s.ack(ids=[1])

        def boom(*a):
            raise ConnectionError("nats down")
        sent, err = self.s.outbox_run(boom)
        self.assertEqual(sent, 0)
        self.assertIsInstance(err, ConnectionError)
        self.assertEqual(self.s.outbox_count(), 1)

    def test_purge_native_never_deletes_legacy_rows(self):
        self.seed(3)
        self.s.apply_batch([op(4, 0, 50.0, origin="probe", stream_id="P1"), op(5, 0, 60.0, origin="probe", stream_id="P2")], 5)
        self.assertEqual(self.s.purge_native("P1"), 1)
        self.assertEqual(self.s.purge_native(), 1)
        self.assertEqual(ids(self.s), [1, 2, 3])

    def test_prune_removes_rows_older_than_retention(self):
        now = time.time()
        self.s.apply_batch([op(1, 1, now - 40 * 86400), op(2, 2, now - 3600)], 2)
        self.assertEqual(self.s.prune(30), 1)
        self.assertEqual(ids(self.s), [2])

    def test_v1_list_keyset_paging_and_filters(self):
        self.seed(6)
        self.s.ack(ids=[6])
        f = {"since": 0.0, "until": 1e12}
        page1 = self.s.v1_list(f, 2)
        self.assertEqual([r["id"] for r in page1], [6, 5])
        page2 = self.s.v1_list(f, 2, before_id=page1[-1]["id"])
        self.assertEqual([r["id"] for r in page2], [4, 3])
        self.assertEqual([r["id"] for r in self.s.v1_list(f, 10, acknowledged=1)], [6])
        self.assertEqual(len(self.s.v1_list(f, 10, origin="probe")), 0)
        self.assertEqual(page1[0]["origin"], "legacy")

    def test_stats(self):
        self.seed(3)
        st = self.s.stats()
        self.assertEqual((st["rows"], st["legacy_rows"], st["last_seq"]), (3, 3, 3))


if __name__ == "__main__":
    unittest.main()


@needs_pg
class TimelineTest(unittest.TestCase):
    """Alarm spans (streamscope.history) and the two-branch last message of the summary."""

    def setUp(self):
        self.s = make_store()

    def tearDown(self):
        self.s.drop()

    def test_spans_split_at_25_seconds_and_keep_a_null_pid_apart(self):
        events = [(10.0, 256), (20.0, 256), (45.0, 256), (71.0, 256), (81.0, 256), (12.0, None)]
        self.s.apply_batch([op(i + 1, i + 1, ts, pid=pid, code="CC", message=f"m{i}") for i, (ts, pid) in enumerate(events)], 1)
        rows = self.s.alarm_spans({"since": 0.0, "until": 100.0})
        self.assertEqual([(r["pid"], r["first_ts"], r["last_ts"], r["count"]) for r in rows],
                         [(256, 10.0, 45.0, 3), (256, 71.0, 81.0, 2), (None, 12.0, 12.0, 1)] if rows[0]["pid"] == 256 else
                         [(None, 12.0, 12.0, 1), (256, 10.0, 45.0, 3), (256, 71.0, 81.0, 2)])
        summary = {r["pid"]: r["last_message"] for r in self.s.alarm_summary({"since": 0.0, "until": 100.0})}
        self.assertEqual(summary, {256: "m4", None: "m5"})
