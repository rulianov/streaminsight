"""PgStore: migration, derived columns, prune, purge, the v1 reads, keyset paging, data round trip, the sequence base."""
from __future__ import annotations

import json
import random
import time
import unittest

from scte35_service.derive import derive, int_affinity, text_affinity
from scte35_service.ingest import Delivered, decode
from scte35_service.store import PgStore

from .helpers import PG_URL, analysis_event_env, legacy_event_env, make_store, needs_pg, probe_event_env, sample_event

EV = "si.v1.scte35.event"


class Derive(unittest.TestCase):
    def test_labels_and_flags(self):
        e = sample_event(1.0, random.Random(1), pid=1010)
        e["descriptors"] = [{"tag": 2, "segmentation_type_hex": "0x34", "segmentation_type": "Start"}, {"tag": 0}, {"tag": 2, "segmentation_type": "only"}]
        e["detail"] = {"splice_immediate": 1, "out_of_network": None}
        d = derive(e)
        self.assertEqual((d.pid, d.crc_ok, d.splice_immediate, d.out_of_network, d.seg_labels, d.exact), (1010, True, True, False, ["0x34 Start", "only"], True))

    def test_inexact_cases(self):
        for event in ({"pid": 1010.0}, {"pid": "1010"}, {"pid": True}, {"pid": 2 ** 40}, {"descriptors": ["x"]}, {"descriptors": {"a": 1}},
                      {"descriptors": [{"tag": 2, "segmentation_type": "a\u0000"}]}, [1], "x", None):
            with self.subTest(event=event):
                self.assertFalse(derive(event).exact)
        for event in ({}, {"pid": None}, {"descriptors": None}, {"descriptors": []}, {"detail": {}}, {"crc_ok": None}, {"crc_ok": 0}):
            with self.subTest(event=event):
                self.assertTrue(derive(event).exact)

    def test_crc_and_detail_columns(self):
        self.assertEqual(derive({"crc_ok": False}).crc_ok, False)
        self.assertIsNone(derive({"crc_ok": 0}).crc_ok)
        self.assertEqual((derive({"detail": [1]}).splice_immediate, derive({"detail": [1]}).out_of_network), (None, None))

    def test_affinity(self):
        self.assertEqual([int_affinity(v) for v in (None, 3, True, 3.0, "7", " 7 ", 3.5, "x", [1], 2 ** 70, float("nan"))],
                         [(None, False), (3, False), (1, False), (3, False), (7, False), (7, False), (None, True), (None, True),
                          (None, True), (None, True), (None, True)])
        self.assertEqual((text_affinity(5, "c"), text_affinity(True, "c"), text_affinity("x", "c")), ("5", "1", "x"))


@needs_pg
class Store(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        self.t = time.time() - 600
        self.rng = random.Random(4)

    def put(self, *envs, retention=1e12):
        ops = [decode(Delivered(EV, i + 1, e), time.time(), retention) for i, e in enumerate(envs)]
        return self.store.apply_batch(ops, len(ops))

    def test_migrate_is_idempotent_and_sets_the_sequence_base(self):
        self.assertEqual(self.store.migrate(), 2)          # cycle 22: step 2 (scte35_counts_15m)
        self.assertEqual(self.store.migrate(), 2)
        self.put(analysis_event_env(1000007, 0, sample_event(self.t), ts=self.t))
        self.assertEqual(self.store.v1_events({"since": 0, "until": time.time() + 60}, 10, None)[0]["id"], 1_000_000_000)
        other = make_store(id_base=5_000_000_000)
        self.addCleanup(other.drop)
        other.apply_batch([decode(Delivered(EV, 1, analysis_event_env(1000007, 0, sample_event(self.t), ts=self.t)), time.time(), 1e12,
                                  0.0, 6_000_000_000)], 1)
        self.assertEqual(other.v1_events({"since": 0, "until": time.time() + 60}, 10, None)[0]["id"], 5_000_000_000)

    def test_collation_c_orders_by_bytes(self):
        for i, s in enumerate(["b", "B", "a", "Z", "é", "A"]):
            self.put(legacy_event_env(i + 1, self.t + i, s, sample_event(self.t + i)))
        # note: put() restarts seq numbers at 1; the cursor row skips ops with seq <= last_seq, so insert the rest directly
        envs = [legacy_event_env(i + 1, self.t + i, s, sample_event(self.t + i)) for i, s in enumerate(["b", "B", "a", "Z", "é", "A"])]
        self.store.apply_batch([decode(Delivered(EV, 10 + i, e), time.time(), 1e12) for i, e in enumerate(envs)], 20)
        streams = [s["stream_id"] for s in self.store.scte35_facets()["streams"]]
        self.assertEqual(streams, sorted(streams, key=lambda s: s.encode(), reverse=True))

    def test_data_round_trips_exactly(self):
        e = sample_event(self.t, self.rng)
        e["note"] = "é   \"q\" \\ / \u0000"
        e["big"], e["small"], e["ints"] = 10 ** 20, 1e-7, [1, 2.5, None, True]
        text = json.dumps(e)
        self.put(legacy_event_env(1, self.t, "S", e))
        row = self.store.v1_event(1)
        self.assertEqual(row["data"], e)
        with self.store._conn() as conn:
            self.assertEqual(conn.execute("SELECT data FROM scte35 WHERE id=1").fetchone()[0], text)

    def test_prune_and_purge(self):
        old, new = time.time() - 40 * 86400, self.t
        self.store.apply_batch([decode(Delivered(EV, 1, legacy_event_env(1, old, "S", sample_event(old))), time.time(), 1e12),
                                decode(Delivered(EV, 2, legacy_event_env(2, new, "S", sample_event(new))), time.time(), 1e12)], 2)
        self.assertEqual(self.store.prune(30), 1)
        self.assertEqual(self.store.stats()["rows"], 1)
        envs = [analysis_event_env(1000007, 0, sample_event(self.t), ts=self.t, stream_id="file:a.ts"),
                analysis_event_env(1000008, 0, sample_event(self.t + 1), ts=self.t + 1, stream_id="file:b.ts"),
                probe_event_env(sample_event(self.t + 2), stream_id="probe-1")]
        self.store.apply_batch([decode(Delivered(EV, 10 + i, e), time.time(), 1e12) for i, e in enumerate(envs)], 12)
        self.assertEqual(self.store.stats()["native_rows"], 3)
        self.assertEqual(self.store.purge_native(analysis_id=1000007), 1)
        self.assertEqual(self.store.purge_native(stream_id="probe-1"), 1)
        self.assertEqual(self.store.purge_native(before_ts=self.t), 0)                      # ts < before_ts: the remaining row is newer
        self.assertEqual(self.store.purge_native(before_ts=self.t + 100), 1)
        self.assertEqual(self.store.stats()["legacy_rows"], 1)                              # legacy rows are never purged
        self.assertEqual(self.store.purge_native(), 0)

    def test_v1_events_filters_and_keyset_paging(self):
        rng = random.Random(8)
        envs = []
        for i in range(1, 41):
            e = sample_event(self.t + (i // 3), rng, pid=1010 if i % 2 else 1011)       # ties on ts
            envs.append(legacy_event_env(i, self.t + (i // 3), "hallmark" if i % 3 else "file:x.ts", e))
        self.put(*envs)
        flt = {"since": 0.0, "until": time.time() + 60}
        seen, after = [], None
        while True:
            page = self.store.v1_events(flt, 7, after)
            seen += page
            if len(page) < 7:
                break
            after = (page[-1]["ts"], page[-1]["id"])
        self.assertEqual(len(seen), 40)
        self.assertEqual([(r["ts"], r["id"]) for r in seen], sorted(((r["ts"], r["id"]) for r in seen), key=lambda x: (-x[0], x[1])))
        self.assertEqual(len({r["id"] for r in seen}), 40)
        self.assertEqual(self.store.v1_events({**flt, "pid": 1010}, 100, None).__len__(), 20)
        self.assertEqual({r["kind"] for r in self.store.v1_events({**flt, "kind": "file"}, 100, None)}, {"file"})
        self.assertEqual(self.store.v1_events({**flt, "origin": "probe"}, 100, None), [])
        self.assertTrue(all(r["data"]["pid"] == 1011 for r in self.store.v1_events({**flt, "pid": 1011}, 100, None)))

    def test_v1_flag_segmentation_q_and_crc_filters(self):
        e1 = sample_event(self.t, self.rng, detail={"splice_immediate": True, "out_of_network": False}, crc_ok=False,
                          descriptors=[{"tag": 2, "segmentation_type_hex": "0x34", "segmentation_type": "Provider Placement Opportunity Start"}])
        e2 = sample_event(self.t + 1, self.rng, detail={"splice_immediate": False, "out_of_network": True}, descriptors=[], note="needle_%")
        self.put(legacy_event_env(1, self.t, "S", e1), legacy_event_env(2, self.t + 1, "S", e2))
        flt = {"since": 0.0, "until": time.time() + 60}
        ids = lambda **kw: sorted(r["id"] for r in self.store.v1_events({**flt, **kw}, 10, None))
        self.assertEqual(ids(immediate=True), [1])
        self.assertEqual(ids(immediate=False), [2])
        self.assertEqual(ids(out_of_network=True), [2])
        self.assertEqual(ids(crc_bad=True), [1])
        self.assertEqual(ids(segmentation="PLACEMENT"), [1])
        self.assertEqual(ids(segmentation="nope"), [])
        self.assertEqual(ids(q="NEEDLE_%"), [2])
        self.assertEqual(ids(q="%"), [2])          # a literal percent sign, as in the legacy filter

    def test_v1_facets_over_a_window(self):
        rng = random.Random(2)
        self.put(*[legacy_event_env(i, self.t + i, "A" if i % 2 else "B", sample_event(self.t + i, rng)) for i in range(1, 11)])
        whole = self.store.v1_facets(0.0, time.time() + 60)
        self.assertEqual(sum(s["count"] for s in whole["streams"]), 10)
        part = self.store.v1_facets(self.t + 5, time.time() + 60)
        self.assertEqual(sum(s["count"] for s in part["streams"]), 6)
        self.assertEqual(self.store.scte35_facets(), whole)

    def test_stats(self):
        self.put(legacy_event_env(1, self.t, "S", sample_event(self.t)))
        s = self.store.stats()
        self.assertEqual((s["rows"], s["legacy_rows"], s["native_rows"], s["last_seq"]), (1, 1, 0, 1))

    def test_schema_name_is_validated(self):
        with self.assertRaises(ValueError):
            PgStore(PG_URL, 'x"; drop')


if __name__ == "__main__":
    unittest.main()
