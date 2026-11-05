"""Ingest: decode (the three producers), classification and poison messages, apply (upsert, replace, sync, native dedupe), cursor,
gaps, stream reset, retention, SC_INGEST_START, anti-entropy requests, and the consumer schema."""
from __future__ import annotations

import json
import random
import threading
import time
import unittest
import uuid

import psycopg

from scte35_service.antientropy import AntiEntropy, build_request
from scte35_service.config import Config
from scte35_service.ingest import BadEvent, Delivered, Ingest, decode
from scte35_service.metrics import Metrics

from .helpers import (FakeSource, analysis_event_env, check_schema, legacy_event_env, load_schema, make_store, needs_pg, probe_event_env,
                      row_list, sample_event, sync_env)

NOW = 2_000_000_000.0
EV = "si.v1.scte35.event"
SY = "si.v1.scte35.sync"


def dec(subject, data, seq=1, window=0.0, retention=30 * 86400.0, now=NOW):
    return decode(Delivered(subject, seq, data), now, retention, window)


class Decode(unittest.TestCase):
    def setUp(self):
        self.t = NOW - 100
        self.event = sample_event(self.t, random.Random(3), command="splice_insert", pid=1010)

    def test_bridge_event_becomes_a_legacy_op_with_legacy_columns(self):
        env = legacy_event_env(77, self.t, "hallmark", self.event)
        op = dec(EV, env)
        self.assertEqual(op["op"], "legacy")
        row = op["row"]
        self.assertEqual((row["id"], row["ts"], row["stream_id"], row["command"], row["kind"], row["origin"]),
                         (77, self.t, "hallmark", "splice_insert", "live", "legacy"))
        self.assertEqual(row["data"], json.dumps(self.event))
        self.assertEqual((row["event_id"], row["pts_time"]), (self.event["summary"]["event_id"], self.event["summary"]["pts_time"]))
        d = op["derived"]
        self.assertEqual((d.pid, d.crc_ok, d.exact), (1010, True, True))
        self.assertEqual(d.seg_labels, [f"{x['segmentation_type_hex']} {x['segmentation_type']}".strip() for x in self.event["descriptors"] if x["tag"] == 2])
        self.assertEqual(row["event_uuid"], str(uuid.uuid5(uuid.NAMESPACE_URL, f"legacy-core/scte35/77/{self.t!r}")))

    def test_bridge_file_stream_is_kind_file(self):
        op = dec(EV, legacy_event_env(5, self.t, "file:SCTE35_cdl.ts", self.event))
        self.assertEqual(op["row"]["kind"], "file")

    def test_legacy_columns_win_over_the_event(self):
        op = dec(EV, legacy_event_env(5, self.t, "S", self.event, command="x_cmd", event_id=99, pts_time=None))
        self.assertEqual((op["row"]["command"], op["row"]["event_id"], op["row"]["pts_time"]), ("x_cmd", 99, None))

    def test_missing_columns_are_derived_from_the_event(self):
        env = json.loads(legacy_event_env(5, self.t, "S", self.event))
        del env["data"]["columns"]
        op = dec(EV, json.dumps(env).encode())
        self.assertEqual((op["row"]["command"], op["row"]["event_id"]), ("splice_insert", self.event["summary"]["event_id"]))

    def test_non_json_legacy_row_keeps_the_verbatim_text(self):
        op = dec(EV, legacy_event_env(5, self.t, "S", None, command="c", event_id=None, pts_time=None, data_text="not json {"))
        self.assertEqual(op["row"]["data"], "not json {")
        self.assertFalse(op["derived"].exact)

    def test_ts_analysis_event_is_a_native_analysis_op(self):
        op = dec(EV, analysis_event_env(1000007, 3, self.event, ts=self.t))
        self.assertEqual(op["op"], "native")
        row = op["row"]
        self.assertEqual((row["origin"], row["analysis_id"], row["path"], row["stream_id"], row["kind"], row["ts"]),
                         ("analysis", 1000007, "/media/clip.ts", "file:clip.ts", "file", self.t))
        self.assertEqual(row["event_uuid"], str(uuid.uuid5(uuid.NAMESPACE_URL, "ts-analysis/1000007/scte35/3")))
        self.assertNotIn("id", row)

    def test_native_ts_is_the_event_timestamp_else_the_envelope_ts(self):
        e = dict(self.event)
        del e["timestamp"]
        op = dec(EV, analysis_event_env(1000007, 0, e, ts=self.t - 5))
        self.assertEqual(op["row"]["ts"], self.t - 5)
        op = dec(EV, analysis_event_env(1000007, 0, dict(e, timestamp=self.t - 9), ts=self.t - 5))
        self.assertEqual(op["row"]["ts"], self.t - 9)

    def test_probe_event_and_shadow(self):
        op = dec(EV, probe_event_env(self.event))
        self.assertEqual((op["op"], op["row"]["origin"], op["row"]["analysis_id"], op["row"]["kind"]), ("native", "probe", None, "live"))
        self.assertEqual(dec(EV, probe_event_env(self.event, shadow=True))["op"], "shadow")

    def test_affinity_of_native_columns(self):
        e = dict(self.event, summary={"event_id": 7.0, "pts_time": "123"}, command=5)
        row = dec(EV, analysis_event_env(1000007, 0, e, ts=self.t))["row"]
        self.assertEqual((row["event_id"], row["pts_time"], row["command"]), (7, 123, "5"))
        e = dict(self.event, summary={"event_id": 7.5, "pts_time": [1]})
        op = dec(EV, analysis_event_env(1000007, 0, e, ts=self.t))
        self.assertEqual((op["row"]["event_id"], op["row"]["pts_time"], op["mismatches"]), (None, None, 2))
        e = dict(self.event, summary={"event_id": True, "pts_time": None}, command="x")
        row = dec(EV, analysis_event_env(1000007, 0, e, ts=self.t))["row"]
        self.assertEqual((row["event_id"], row["pts_time"]), (1, None))

    def test_missing_command_is_unknown_like_the_monolith(self):
        e = dict(self.event)
        del e["command"]
        self.assertEqual(dec(EV, analysis_event_env(1000007, 0, e, ts=self.t))["row"]["command"], "unknown")

    def test_poison_messages(self):
        good = json.loads(legacy_event_env(5, self.t, "S", self.event))
        ana = json.loads(analysis_event_env(1000007, 0, self.event, ts=self.t))
        probe = json.loads(probe_event_env(self.event))

        def mutate(base, **path_values):
            env = json.loads(json.dumps(base))
            for dotted, value in path_values.items():
                target = env
                *parents, last = dotted.split("__")
                for p in parents:
                    target = target[p]
                if value is KeyError:
                    target.pop(last, None)
                else:
                    target[last] = value
            return json.dumps(env).encode()
        cases = {
            "malformed JSON": b"{not json",
            "not an object": b"[1]",
            "v 2": mutate(good, v=2),
            "no data": mutate(good, data=KeyError),
            "wrong schema": mutate(good, schema="si.alarm.raised"),
            "both keys": mutate(good, data__analysis_id=1000007),
            "bridge keys, ts-analysis producer": mutate(good, producer="ts-analysis@1"),
            "analysis keys, bridge producer": mutate(ana, producer="legacy-bridge@1"),
            "neither key, ts-analysis producer": mutate(probe, producer="ts-analysis@1"),
            "neither key, bridge producer": mutate(probe, producer="legacy-bridge@1"),
            "legacy_id string": mutate(good, data__legacy_id="5"),
            "legacy_id zero": mutate(good, data__legacy_id=0),
            "legacy_id in the native id space": mutate(good, data__legacy_id=1_000_000_000),
            "analysis_id zero": mutate(ana, data__analysis_id=0),
            "ts string": mutate(good, ts="x"),
            "ts NaN": json.dumps(dict(good, ts=float("nan"))).encode(),
            "ts bool": mutate(good, ts=True),
            "event list": mutate(good, data__event=[1]),
            "native event string": mutate(ana, data__event="x"),
            "event null without text": mutate(good, data__event=None),
            "NUL in stream": mutate(good, source_id="a\u0000b"),
            "lone surrogate in stream": mutate(ana, source_id="file:\ud800.ts"),
            "NUL in path": mutate(ana, data__path="/a\u0000"),
            "command null": mutate(good, data__columns__command=None),
            "bad uuid": mutate(ana, id="nope"),
            "sync wrong schema": None,
        }
        for name, raw in cases.items():
            if raw is None:
                continue
            with self.subTest(name):
                with self.assertRaises(BadEvent):
                    dec(EV, raw)
        with self.assertRaises(BadEvent):
            dec(SY, mutate(good, schema="si.scte35.sync"))                 # sync with no origin
        with self.assertRaises(BadEvent):
            dec(SY, b"nonsense")

    def test_other_subjects_are_ignored(self):
        self.assertIsNone(dec("si.v1.scte35.other", b"x"))
        self.assertIsNone(dec("si.v1.scte35.event.1", b"x"))
        self.assertIsNone(dec("si.v1.alarm.raised", b"x"))

    def test_stale_legacy_events_are_skipped_by_window_and_retention(self):
        env = legacy_event_env(5, self.t, "S", self.event)
        self.assertEqual(dec(EV, env, window=self.t + 1)["op"], "stale")
        self.assertEqual(dec(EV, env, window=self.t)["op"], "legacy")
        self.assertEqual(dec(EV, env, retention=50.0)["op"], "stale")
        old = analysis_event_env(1000007, 0, dict(self.event, timestamp=NOW - 40 * 86400), ts=NOW - 40 * 86400)
        self.assertEqual(dec(EV, old)["op"], "stale")
        self.assertEqual(dec(EV, old, window=NOW)["op"], "stale")
        recent_native = analysis_event_env(1000007, 0, self.event, ts=self.t)
        self.assertEqual(dec(EV, recent_native, window=NOW)["op"], "native")      # the bridge window never applies to native rows

    def test_sync_rows_decode_verbatim(self):
        rows = [row_list(1, self.t, "S", self.event), row_list(2, self.t + 1, "file:a.ts", self.event)]
        op = dec(SY, sync_env(0, 1023, 2, rows, floor_ts=self.t - 1, window_start_ts=self.t - 2))
        self.assertEqual([r["id"] for r in op["rows"]], [1, 2])
        self.assertEqual([r["kind"] for r in op["rows"]], ["live", "file"])
        self.assertEqual(op["rows"][0]["data"], json.dumps(self.event))
        self.assertEqual((op["from_id"], op["to_id"], op["upto_id"], op["window_start_ts"]), (0, 1023, 2, self.t - 2))
        with self.assertRaises(BadEvent):
            dec(SY, sync_env(0, 1023, 2, [[1, self.t, "S", "c", None, None]]))         # six elements
        with self.assertRaises(BadEvent):
            dec(SY, sync_env(0, 1023, 2, [[1, "x", "S", "c", None, None, "{}"]]))


class ConsumerSchema(unittest.TestCase):
    def setUp(self):
        self.schema = load_schema("scte35.event.consumer.schema.json")
        self.t = 1000.5
        self.event = sample_event(self.t)

    def errors(self, raw):
        return check_schema(json.loads(raw), self.schema)

    def test_each_producer_shape_is_accepted(self):
        self.assertEqual(self.errors(legacy_event_env(5, self.t, "S", self.event)), [])
        self.assertEqual(self.errors(legacy_event_env(5, self.t, "file:a.ts", None, command="c", event_id=None, pts_time=None, data_text="x")), [])
        self.assertEqual(self.errors(analysis_event_env(1000007, 0, self.event, ts=self.t)), [])
        self.assertEqual(self.errors(probe_event_env(self.event)), [])
        self.assertEqual(self.errors(probe_event_env(self.event, shadow=True)), [])

    def test_mixed_shapes_are_rejected(self):
        env = json.loads(legacy_event_env(5, self.t, "S", self.event))
        env["data"]["analysis_id"] = 1000007
        self.assertNotEqual(check_schema(env, self.schema), [])
        env = json.loads(analysis_event_env(1000007, 0, self.event, ts=self.t))
        env["producer"] = "legacy-bridge@1"
        self.assertNotEqual(check_schema(env, self.schema), [])
        env = json.loads(probe_event_env(self.event))
        env["data"]["legacy_id"] = 5
        self.assertNotEqual(check_schema(env, self.schema), [])
        env = json.loads(analysis_event_env(1000007, 0, self.event, ts=self.t))
        env["source_id"] = "live-input"
        self.assertNotEqual(check_schema(env, self.schema), [])

    def test_sync_schema(self):
        schema = load_schema("scte35.sync.schema.json")
        self.assertEqual(check_schema(json.loads(sync_env(0, 1023, 1, [row_list(1, self.t, "S", self.event)])), schema), [])
        self.assertNotEqual(check_schema(json.loads(sync_env(0, 1023, 1, [[1, 2, 3]])), schema), [])

    def test_the_decoder_accepts_exactly_what_the_schema_accepts(self):
        shapes = [legacy_event_env(5, self.t, "S", self.event), analysis_event_env(1000007, 0, self.event, ts=self.t),
                  probe_event_env(self.event)]
        for raw in shapes:
            self.assertEqual(self.errors(raw), [])
            self.assertIsNotNone(dec(EV, raw, now=self.t + 10))


class Cfg:
    @staticmethod
    def make(**env):
        return Config.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": "", "SC_NATS_URL": "", **env})


@needs_pg
class Apply(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        self.t = time.time() - 60
        self.rng = random.Random(5)

    def ops(self, *msgs, first_seq=1):
        return [dec(s, d, first_seq + i, now=time.time()) for i, (s, d) in enumerate(msgs)]

    def rows(self):
        with self.store._conn() as conn:
            return conn.execute("SELECT id, ts, stream_id, command, event_id, pts_time, origin, kind, analysis_id, src_seq FROM scte35 ORDER BY id").fetchall()

    def ev(self, dt=0.0, **kw):
        return sample_event(self.t + dt, self.rng, **kw)

    def test_legacy_insert_replay_and_replace(self):
        e = self.ev()
        env = legacy_event_env(5, self.t, "S", e)
        r = self.store.apply_batch(self.ops((EV, env)), 1)
        self.assertEqual((r.inserted, r.last_seq), (1, 1))
        r = self.store.apply_batch(self.ops((EV, env), first_seq=1), 1)                        # redelivery: seq <= last_seq
        self.assertEqual((r.inserted, r.noop), (0, 0))
        r = self.store.apply_batch(self.ops((EV, env), first_seq=2), 2)                        # same (id, ts) again: no-op
        self.assertEqual((r.inserted, r.replaced, r.noop), (0, 0, 1))
        e2 = self.ev(5.0)
        r = self.store.apply_batch(self.ops((EV, legacy_event_env(5, self.t + 5, "OTHER", e2)), first_seq=3), 3)    # id reuse, new ts
        self.assertEqual(r.replaced, 1)
        [row] = self.rows()
        self.assertEqual((row[0], row[1], row[2], row[9]), (5, self.t + 5, "OTHER", 3))
        with self.store._conn() as conn:
            data, pid = conn.execute("SELECT data, pid FROM scte35 WHERE id=5").fetchone()
        self.assertEqual((data, pid), (json.dumps(e2), e2["pid"]))

    def test_native_events_dedupe_and_ids(self):
        e = self.ev()
        env = analysis_event_env(1000007, 0, e, ts=self.t)
        r = self.store.apply_batch(self.ops((EV, env), (EV, env), (EV, analysis_event_env(1000007, 1, self.ev(1.0), ts=self.t + 1))), 3)
        self.assertEqual((r.native_inserted, r.noop), (2, 1))
        ids = [row[0] for row in self.rows()]
        self.assertTrue(all(i >= 1_000_000_000 for i in ids))
        self.assertEqual(len(ids), 2)
        self.assertTrue(all(row[6] == "analysis" and row[8] == 1000007 for row in self.rows()))
        # a probe event with its own uuid is a third native row; the same uuid again is a no-op
        probe = probe_event_env(self.ev(2.0), event_uuid=str(uuid.uuid4()))
        r = self.store.apply_batch(self.ops((EV, probe), (EV, probe), first_seq=4), 5)
        self.assertEqual((r.native_inserted, r.noop), (1, 1))

    def test_shadow_probe_events_are_not_stored(self):
        self.store.apply_batch(self.ops((EV, probe_event_env(self.ev(), shadow=True))), 1)
        self.assertEqual(self.rows(), [])

    def test_legacy_and_native_rows_coexist_with_disjoint_ids(self):
        self.store.apply_batch(self.ops((EV, legacy_event_env(1, self.t, "S", self.ev())),
                                        (EV, analysis_event_env(1000007, 0, self.ev(), ts=self.t))), 2)
        self.assertEqual(sorted(row[0] for row in self.rows())[0], 1)
        self.assertGreaterEqual(max(row[0] for row in self.rows()), 1_000_000_000)

    def test_sync_upserts_deletes_and_leaves_native_rows(self):
        evs = [self.ev(i) for i in range(6)]
        msgs = [(EV, legacy_event_env(i + 1, self.t + i, "S", evs[i])) for i in range(6)]
        msgs.append((EV, analysis_event_env(1000007, 0, self.ev(), ts=self.t)))
        self.store.apply_batch(self.ops(*msgs), len(msgs))
        # the bridge says: ids 2 and 5 are gone, id 3 has a different ts now, id 7 exists; native rows stay
        keep = [row_list(1, self.t, "S", evs[0]), row_list(3, self.t + 100, "S", evs[2]), row_list(4, self.t + 3, "S", evs[3]),
                row_list(6, self.t + 5, "S", evs[5]), row_list(7, self.t + 7, "S", evs[0])]
        op = dec(SY, sync_env(0, 1023, 7, keep, floor_ts=self.t - 1, window_start_ts=self.t - 2), 8)
        r = self.store.apply_batch([op], 8)
        self.assertEqual((r.sync_upserted, r.sync_deleted), (2, 2))
        self.assertEqual([row[0] for row in self.rows() if row[6] == "legacy"], [1, 3, 4, 6, 7])
        self.assertEqual(sum(1 for row in self.rows() if row[6] == "analysis"), 1)
        self.assertEqual(float(self.store.get_meta("window_start_ts")), self.t - 2)

    def test_sync_does_not_delete_below_the_floor_or_above_upto(self):
        e = self.ev()
        self.store.apply_batch(self.ops((EV, legacy_event_env(1, self.t - 500, "S", e)), (EV, legacy_event_env(2, self.t, "S", e)),
                                        (EV, legacy_event_env(3, self.t + 1, "S", e))), 3)
        op = dec(SY, sync_env(0, 1023, 2, [], floor_ts=self.t - 1), 4)
        self.store.apply_batch([op], 4)
        self.assertEqual([row[0] for row in self.rows()], [1, 3])          # id 2 deleted; id 1 below the floor; id 3 above upto

    def test_a_row_the_database_refuses_does_not_stall_the_stream(self):
        store = self.store
        a, b = self.ev(), self.ev(1.0)
        ok1 = legacy_event_env(1, self.t, "S", a)
        clash = json.loads(legacy_event_env(2, self.t + 1, "S", b))
        clash["id"] = json.loads(ok1)["id"]                                   # same event_uuid as row 1 (UNIQUE) but a different id
        ok3 = legacy_event_env(3, self.t + 2, "S", a)
        source = FakeSource()
        for env in (ok1, json.dumps(clash).encode(), ok3):
            source.add(EV, env)
        ingest = Ingest(Cfg.make(), store, source, Metrics("t_"))
        ingest.step()
        self.assertEqual([row[0] for row in self.rows()], [1, 3])
        self.assertEqual(store.last_seq(), 3)
        self.assertEqual(ingest.metrics.counters["events_rejected_total"], 1)


@needs_pg
class IngestLoop(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        self.source = FakeSource()
        self.t = time.time() - 120
        self.rng = random.Random(9)

    def ingest(self, **env):
        return Ingest(Cfg.make(**env), self.store, self.source, Metrics("t_"))

    def add_legacy(self, i, dt=0.0, stream="S"):
        e = sample_event(self.t + dt, self.rng)
        return self.source.add(EV, legacy_event_env(i, self.t + dt, stream, e))

    def test_applies_in_order_and_resumes_from_last_seq(self):
        for i in range(1, 6):
            self.add_legacy(i, i)
        ing = self.ingest()
        self.assertEqual(ing.step(), 5)
        self.assertEqual(self.source.started, [1])
        self.assertEqual(self.store.last_seq(), 5)
        self.add_legacy(6, 6)
        restarted = self.ingest()
        restarted.step()
        self.assertEqual(self.source.started[-1], 6)
        self.assertEqual(self.store.stats()["rows"], 6)

    def test_retained_native_events_are_replayed_on_the_first_start(self):
        for i in range(3):
            self.source.add(EV, analysis_event_env(1000007, i, sample_event(self.t + i, self.rng), ts=self.t + i))
        self.ingest().step()
        self.assertEqual(self.store.stats()["native_rows"], 3)

    def test_ingest_start_new_skips_the_retained_stream(self):
        for i in range(3):
            self.source.add(EV, analysis_event_env(1000007, i, sample_event(self.t + i, self.rng), ts=self.t + i))
        ing = self.ingest(SC_INGEST_START="new")
        ing.step()
        self.assertEqual(self.source.started, [4])
        self.source.add(EV, analysis_event_env(1000008, 0, sample_event(self.t, self.rng), ts=self.t))
        ing.step()
        self.assertEqual(self.store.stats()["native_rows"], 1)
        self.assertEqual(self.store.last_seq(), 4)

    def test_ingest_start_new_does_not_apply_after_the_first_start(self):
        for i in range(3):
            self.source.add(EV, analysis_event_env(1000007, i, sample_event(self.t + i, self.rng), ts=self.t + i))
        self.ingest().step()                                                  # default: replays and stores 3
        self.add_legacy(1)
        self.ingest(SC_INGEST_START="new").step()                           # last_seq > 0: resumes, the flag is ignored
        self.assertEqual(self.store.stats()["rows"], 4)

    def test_gap_is_detected_and_counts_lost_native_messages(self):
        for i in range(1, 4):
            self.add_legacy(i, i)
        ing = self.ingest()
        ing.step()
        self.source.first_seq, self.source.stream = 20, []                  # the stream was trimmed: seqs 4..19 are gone
        self.source.cursor = 20
        self.add_legacy(4, 4)
        ing.unsubscribe()
        ing.step()
        self.assertTrue(ing.force_resync.is_set())
        self.assertEqual(ing.metrics.counters["ingest_gap_stream_messages_total"], 16)
        self.assertEqual(ing.metrics.counters["native_gap_messages_total"], 0)        # no native row stored: nothing to attribute
        self.assertEqual(ing.metrics.counters["ingest_gaps_total"], 1)

    def test_native_gap_counts_only_the_estimated_native_share(self):
        """F4: the evicted sequence range also holds other subjects and legacy events; the native count is an estimate of the share."""
        for i in range(2):                                                    # 2 native + 2 legacy rows stored: native share 0.5
            self.source.add(EV, analysis_event_env(1000007, i, sample_event(self.t + i, self.rng), ts=self.t + i))
            self.add_legacy(i + 1, i)
        ing = self.ingest()
        ing.step()
        self.source.first_seq, self.source.stream, self.source.cursor = 20, [], 20       # seqs 5..19 gone: 15 sequences
        self.source.foreign = 12                                              # 12 other-subject messages retained; 3 of the next 4 on our filter
        for i in range(3, 6):
            self.add_legacy(i, i)
        ing.unsubscribe()
        ing.step()
        c = ing.metrics.counters
        self.assertEqual(c["ingest_gap_stream_messages_total"], 15)
        self.assertEqual(c["native_gap_messages_total"], round(15 * (3 / 15) * 0.5))      # filter share 3/15, native share 2/4
        self.assertEqual(ing.native_gap_messages, 2)
        self.assertLess(c["native_gap_messages_total"], c["ingest_gap_stream_messages_total"])

    def test_conflicting_duplicate_is_counted_and_a_redelivery_is_silent(self):
        """F1: same event id, different payload = a lost event (counted, warned); the same payload again = a plain no-op."""
        first = analysis_event_env(1000007, 0, sample_event(self.t, self.rng), ts=self.t)
        other = analysis_event_env(1000007, 0, sample_event(self.t + 5, self.rng), ts=self.t + 5)      # same key, other event
        self.source.add(EV, first)
        self.source.add(EV, first)                                            # redelivery
        ing = self.ingest()
        ing.step()
        c = ing.metrics.counters
        self.assertEqual((c["ingest_conflicting_duplicates_total"], c["rows_noop_total"]), (0, 1))
        self.source.add(EV, other)
        ing.step()
        c = ing.metrics.counters
        self.assertEqual((c["ingest_conflicting_duplicates_total"], c["rows_noop_total"]), (1, 1))
        self.assertEqual(self.store.stats()["native_rows"], 1)               # the original stays: nothing is overwritten
        self.assertIn("t_ingest_conflicting_duplicates_total 1", ing.metrics.render())

    def test_fresh_start_on_a_trimmed_stream_is_not_a_gap(self):
        self.source.first_seq = 50
        self.add_legacy(1)
        ing = self.ingest()
        ing.step()
        self.assertFalse(ing.force_resync.is_set())
        self.assertNotIn("native_gap_messages_total", ing.metrics.counters)

    def test_stream_reset_rewinds_the_cursor(self):
        for i in range(1, 4):
            self.add_legacy(i, i)
        ing = self.ingest()
        ing.step()
        self.assertEqual(self.store.last_seq(), 3)
        self.source.stream = []                                              # recreated stream, nothing in it yet
        ing.unsubscribe()
        ing.subscribe()
        self.assertEqual(self.store.last_seq(), 0)
        self.assertTrue(ing.force_resync.is_set())

    def test_poison_messages_are_skipped_and_counted_and_the_cursor_moves(self):
        self.source.add(EV, b"{nope")
        self.source.add(EV, probe_event_env(sample_event(self.t), event_uuid="x"))                # bad uuid
        self.add_legacy(1)
        ing = self.ingest()
        ing.step()
        self.assertEqual(self.store.stats()["rows"], 1)
        self.assertEqual(self.store.last_seq(), 3)
        self.assertEqual(ing.metrics.counters["events_rejected_total"], 2)

    def test_two_pods_are_serialised_by_the_cursor_row(self):
        for i in range(1, 21):
            self.add_legacy(i, i)
        a, b = self.ingest(), Ingest(Cfg.make(), self.store, FakeSource(), Metrics("t_"))
        b.source.stream = list(self.source.stream)
        threads = [threading.Thread(target=x.step) for x in (a, b)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(self.store.stats()["rows"], 20)
        self.assertEqual(self.store.last_seq(), 20)

    def test_lag_gauge_grows_while_the_ingest_cannot_fetch_or_apply(self):
        """F3: ingest_lag_seconds must not stay at its last value during an outage."""
        now = [1000.0]
        ing = Ingest(Cfg.make(), self.store, self.source, Metrics("t_"), clock=lambda: now[0])
        stop = threading.Event()
        calls = []

        def failing(*a, **k):
            calls.append(1)
            if len(calls) >= 2:
                stop.set()
            now[0] += 45
            raise psycopg.OperationalError("db down")
        ing.step = failing
        ing.run_forever(stop)
        self.assertGreaterEqual(ing.metrics.gauges["ingest_lag_seconds"], 45)
        self.assertFalse(ing.db_ok)

    def test_metrics_render(self):
        self.add_legacy(1)
        ing = self.ingest()
        ing.step()
        text = ing.metrics.render()
        self.assertIn('t_rows_total{origin="legacy"} 1', text)
        self.assertEqual(text.count("# TYPE t_rows_total counter"), 1)


@needs_pg
class AntiEntropyRun(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        self.source = FakeSource()
        self.t = time.time() - 120

    def test_digest_covers_legacy_rows_only_and_the_request_is_well_formed(self):
        rng = random.Random(1)
        msgs = [(EV, legacy_event_env(i, self.t + i, "S", sample_event(self.t + i, rng))) for i in (1, 2, 1500)]
        msgs.append((EV, analysis_event_env(1000007, 0, sample_event(self.t, rng), ts=self.t)))
        self.store.apply_batch([dec(s, d, i + 1, now=time.time()) for i, (s, d) in enumerate(msgs)], 4)
        digest, upto = self.store.digest(0.0)
        self.assertEqual(upto, 1500)
        self.assertEqual(sorted(digest), [0, 1])
        self.assertEqual(digest[0][0], 2)
        self.assertEqual(digest[0][1], int((self.t + 1) * 1_000_000) + int((self.t + 2) * 1_000_000))
        cfg = Cfg.make()
        ae = AntiEntropy(cfg, self.store, self.source, Metrics("t_"))
        self.assertTrue(ae.run())
        subject, request = self.source.requests[0]
        self.assertEqual(subject, "si.v1.legacy.bridge.resync.scte35")
        self.assertEqual(set(request), {"request_id", "floor_ts", "upto_id", "applied_seq", "digest"})
        self.assertEqual(request["upto_id"], 1500)
        self.assertEqual(float(self.store.get_meta("window_start_ts")), 500.0)         # the reply's window
        self.assertEqual(check_schema(request, load_schema("resync.request.schema.json")), [])

    def test_failures_are_counted(self):
        self.source.reply = TimeoutError("no responders")
        ae = AntiEntropy(Cfg.make(), self.store, self.source, Metrics("t_"))
        self.assertFalse(ae.run())
        self.assertEqual(ae.metrics.counters["antientropy_failures_total"], 1)
        self.source.reply = json.dumps({"accepted": False, "error": "x"}).encode()
        self.assertFalse(ae.run())

    def test_housekeeping_runs_anti_entropy_on_the_period_and_on_demand(self):
        ing = Ingest(Cfg.make(SC_ANTI_ENTROPY_S="60"), self.store, self.source, Metrics("t_"))
        ing.housekeeping()
        self.assertEqual(len(self.source.requests), 1)
        ing.housekeeping()
        self.assertEqual(len(self.source.requests), 1)
        self.store.set_meta("resync_requested", "1")
        ing.last_resync_poll = 0
        ing.housekeeping()
        self.assertEqual(len(self.source.requests), 2)
        self.assertEqual(self.store.get_meta("resync_requested"), "")
        ing.lag_messages = 500                                                 # a backlog: never compare against it
        ing.force_resync.set()
        ing.housekeeping()
        self.assertEqual(len(self.source.requests), 2)


if __name__ == "__main__":
    unittest.main()
