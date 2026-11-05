"""Outbox publishing with Nats-Msg-Id deduplication: a fake publisher (the JetStream duplicate window emulated), the real
nats-py client against a tiny fake NATS server (fake_nats.py; not nats-server), and the envelope contents."""
from __future__ import annotations

import json
import unittest
import uuid

from ts_analysis import events
from ts_analysis.outbox import NatsPublisher, OutboxPublisher

from .fake_nats import FakeNats
from .helpers import make_store, store_kinds

SCTE = {"pid": 500, "command": "splice_insert", "timestamp": 99.5}


class FakePublisher:
    """JetStream stand-in: remembers Nats-Msg-Ids (the 2 minute duplicate window) and counts stored messages."""

    def __init__(self):
        self.ids, self.stored, self.calls, self.fail = set(), [], 0, False

    def publish(self, subject, msg_id, payload):
        self.calls += 1
        if self.fail:
            raise ConnectionError("nats down")
        if msg_id not in self.ids:
            self.ids.add(msg_id)
            self.stored.append((subject, msg_id, payload))


class EnvelopeTests(unittest.TestCase):
    def test_ids_are_deterministic_uuid5_and_distinct(self):
        a = events.success_events(7, "/c/x.y.ts", {"scte35": [SCTE, SCTE]}, "ts-analysis@1.0.0", finished=5.0)
        b = events.success_events(7, "/c/x.y.ts", {"scte35": [SCTE, SCTE]}, "ts-analysis@1.0.0", finished=6.0)
        self.assertEqual([e[1] for e in a], ["ts-analysis/7/scte35/0", "ts-analysis/7/scte35/1", "ts-analysis/7/done"])
        ids = [json.loads(e[2])["id"] for e in a]
        self.assertEqual(ids[0], str(uuid.uuid5(uuid.NAMESPACE_URL, "ts-analysis/7/scte35/0")))
        self.assertEqual(len(set(ids)), 3)
        self.assertEqual(ids[:2], [json.loads(e[2])["id"] for e in b][:2])                 # re-run gives the same ids
        self.assertEqual(json.loads(a[0][2])["source_id"], "file:x.y.ts")                  # dots are fine: not a subject token

    def test_event_is_carried_unchanged(self):
        [(subject, _, payload), done] = events.success_events(1, "/c/a.ts", {"scte35": [SCTE]}, "p")
        self.assertEqual(json.loads(payload)["data"]["event"], SCTE)
        self.assertEqual(json.loads(payload)["ts"], 99.5)
        self.assertEqual(json.loads(done[2])["data"]["scte35_count"], 1)

    def test_schema_files_cover_the_envelope(self):
        from pathlib import Path
        base = Path(__file__).resolve().parent.parent / "api" / "events"
        for name, evt in (("scte35.event.schema.json", events.success_events(1, "/c/a.ts", {"scte35": [SCTE]}, "p")[0]),
                          ("analysis.done.schema.json", events.failure_events(1, "/c/a.ts", "x", "p")[0])):
            schema = json.loads((base / name).read_text())
            env = json.loads(evt[2])
            self.assertEqual(set(schema["required"]), set(env), name)
            self.assertEqual(schema["properties"]["schema"]["const"], env["schema"])


class OutboxBase:
    kind = ""

    def setUp(self):
        self.store = make_store(self.kind)
        self.store.migrate()

    def tearDown(self):
        if hasattr(self.store, "drop"):
            self.store.drop()

    def enqueue(self, n=2, analysis=None):
        i = analysis or self.store.create("/c/a.ts")
        self.store.claim("p")
        self.store.complete(i, "p", "{}", events.success_events(i, "/c/a.ts", {"scte35": [SCTE] * n}, "p"))
        return i

    def test_event_key_is_unique_per_analysis_row_and_keeps_the_old_format_without_created(self):
        """F1: a reused analysis id (different created time) must not reuse the Nats-Msg-Id / envelope id."""
        a = events.success_events(7, "/c/x.ts", {"scte35": [SCTE]}, "p", created_ms=1000)
        b = events.success_events(7, "/c/x.ts", {"scte35": [SCTE]}, "p", created_ms=2000)
        old = events.success_events(7, "/c/x.ts", {"scte35": [SCTE]}, "p")
        self.assertEqual([a[0][1], b[0][1], old[0][1]], ["ts-analysis/7.1000/scte35/0", "ts-analysis/7.2000/scte35/0", "ts-analysis/7/scte35/0"])
        self.assertEqual(len({json.loads(e[0][2])["id"] for e in (a, b, old)}), 3)
        # a retry of the same analysis row (same created time) keeps the key, so redelivery still dedupes
        self.assertEqual(a[0][1], events.success_events(7, "/c/x.ts", {"scte35": [SCTE]}, "p", finished=9.0, created_ms=1000)[0][1])

    def test_publish_drains_in_order_and_dedupes_a_reinserted_row(self):
        pub = FakePublisher()
        thread = OutboxPublisher(self.store, pub)
        i = self.enqueue(2)
        self.assertEqual(thread.once(), (3, None))
        self.assertEqual([m for _, m, _ in pub.stored], [f"ts-analysis/{i}/scte35/0", f"ts-analysis/{i}/scte35/1", f"ts-analysis/{i}/done"])
        self.assertEqual(self.store.outbox_count(), 0)
        # an outbox row reinserted by hand within the duplicate window: sent again, not stored again
        # (rows are only added through complete/fail/reap; a second failed row for the same analysis id reuses the msg id)
        j = self.store.create("/c/a.ts")
        self.store.claim("p")
        self.store.fail(j, "p", "x", events.failure_events(i, "/c/a.ts", "x", "p"))      # same analysis id -> same done msg id
        self.assertEqual(thread.once(), (1, None))
        self.assertEqual((pub.calls, len(pub.stored)), (4, 3))

    def test_nats_down_keeps_rows_and_backs_off_then_drains_without_duplicates(self):
        pub = FakePublisher()
        thread = OutboxPublisher(self.store, pub, interval=1.0)
        self.enqueue(2)
        pub.fail = True
        sent, err = thread.once()
        self.assertEqual((sent, type(err).__name__, thread.backoff), (0, "ConnectionError", 1.0))
        thread.once()
        self.assertEqual(thread.backoff, 2.0)
        self.assertEqual(self.store.outbox_count(), 3)                                    # nothing lost, UI unaffected
        pub.fail = False
        self.assertEqual(thread.once(), (3, None))
        self.assertEqual((thread.backoff, self.store.outbox_count(), len(pub.stored)), (0.0, 0, 3))

    def test_backoff_is_capped(self):
        pub = FakePublisher(); pub.fail = True
        thread = OutboxPublisher(self.store, pub, interval=2.0, max_backoff=30.0)
        self.enqueue(1)
        for _ in range(8):
            thread.once()
        self.assertEqual(thread.backoff, 30.0)


class RealNatsClientTests(unittest.TestCase):
    """nats-py (the production client) against fake_nats.FakeNats. nats-server itself was not available."""

    def setUp(self):
        self.nats = FakeNats()
        self.pub = NatsPublisher(self.nats.url)

    def tearDown(self):
        self.pub.close()
        self.nats.stop()

    def test_publish_sends_the_msg_id_header_and_the_payload(self):
        self.pub.publish("si.v1.scte35.event", "ts-analysis/1/scte35/0", '{"a":1}')
        [msg] = self.nats.messages
        self.assertEqual((msg["subject"], msg["msg_id"], msg["payload"]), ("si.v1.scte35.event", "ts-analysis/1/scte35/0", b'{"a":1}'))

    def test_a_republished_batch_is_deduplicated_by_the_server(self):
        for _ in range(2):
            for n in range(3):
                self.pub.publish("si.v1.scte35.event", f"ts-analysis/1/scte35/{n}", "{}")
        self.assertEqual((self.nats.publishes, len(self.nats.messages)), (6, 3))

    def test_missing_stream_raises_and_rows_wait(self):
        self.nats.no_stream = True
        with self.assertRaises(Exception):
            self.pub.publish("si.v1.scte35.event", "m1", "{}")
        self.nats.no_stream = False
        self.pub.publish("si.v1.scte35.event", "m1", "{}")
        self.assertEqual(len(self.nats.messages), 1)

    def test_unreachable_server_raises(self):
        dead = NatsPublisher("nats://127.0.0.1:1", connect_timeout=0.5)
        try:
            with self.assertRaises(Exception):
                dead.publish("si.v1.scte35.event", "m", "{}", timeout=1.0)
        finally:
            dead.close()

    def test_end_to_end_store_to_server(self):
        store = make_store("memory")
        store.migrate()
        i = store.create("/c/a.ts")
        store.claim("p")
        store.complete(i, "p", "{}", events.success_events(i, "/c/a.ts", {"scte35": [SCTE]}, "ts-analysis@1.0.0"))
        thread = OutboxPublisher(store, self.pub)
        self.assertEqual(thread.once(), (2, None))
        self.assertEqual([m["subject"] for m in self.nats.messages], ["si.v1.scte35.event", "si.v1.analysis.done"])


for _kind in store_kinds():
    globals()[f"Outbox_{_kind}"] = type(f"Outbox_{_kind}", (OutboxBase, unittest.TestCase), {"kind": _kind})
del _kind

if __name__ == "__main__":
    unittest.main()
