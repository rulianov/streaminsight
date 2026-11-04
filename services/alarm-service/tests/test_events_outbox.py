"""Event envelopes against api/events/*.schema.json and the outbox publisher against the in-process fake NATS."""
from __future__ import annotations

import json
import unittest

from alarm_service.outbox import NatsPublisher, OutboxPublisher
from alarm_service.store import acked_event, recorded_event

from .fake_nats import FakeNats
from .helpers import check_schema, load_schema, make_store, needs_pg, raised_env, row_list, sync_env


class EnvelopeSchemas(unittest.TestCase):
    def test_raised_and_sync_samples_are_valid(self):
        for origin in ("legacy", "probe"):
            env = json.loads(raised_env(5, 12.5, pid=3, value=1.5, origin=origin))
            self.assertEqual(check_schema(env, load_schema("alarm.raised.schema.json")), [], origin)
        env = json.loads(sync_env(0, 1023, 9, [row_list(1, 2.0)], floor_ts=1.0, window_start_ts=0.5))
        self.assertEqual(check_schema(env, load_schema("alarm.sync.schema.json")), [])

    def test_recorded_event(self):
        subject, msg_id, payload = recorded_event(
            {"id": 7, "ts": 12.5, "stream_id": "S", "priority": 1, "code": "C", "message": "m", "pid": None, "value": None}, "legacy", "alarm-service@1.0.0")
        env = json.loads(payload)
        self.assertEqual((subject, msg_id), ("si.v1.alarm.recorded", "alarm-service/alarms/7/12.5/recorded"))
        self.assertEqual(check_schema(env, load_schema("alarm.recorded.schema.json")), [])

    def test_acked_events(self):
        for kwargs in ({"ids": [1, 2]}, {"filt": {"code": "X", "since": 0.0, "until": 5.0}}):
            subject, msg_id, payload = acked_event("ack", 2, "ann", "alarm-service@1.0.0", **kwargs)
            self.assertEqual(check_schema(json.loads(payload), load_schema("alarm.acked.schema.json")), [])
            self.assertTrue(msg_id.startswith("alarm-service/acked/"))
        subject, _, payload = acked_event("unack", 0, None, "alarm-service@1.0.0", ids=[])
        self.assertEqual(check_schema(json.loads(payload), load_schema("alarm.acked.schema.json")), [])


@needs_pg
class OutboxToNats(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.nats = FakeNats()
        self.pub = NatsPublisher(self.nats.url)

    def tearDown(self):
        self.pub.close()
        self.nats.stop()
        self.store.drop()

    def test_acked_events_reach_the_stream_with_a_msg_id_and_are_deleted(self):
        from alarm_service.ingest import Delivered, decode
        self.store.apply_batch([decode(Delivered("si.v1.alarm.raised", 1, raised_env(1, 10.0)), 0.0)], 1)
        self.store.ack(ids=[1], by="ann")
        outbox = OutboxPublisher(self.store, self.pub)
        sent, error = outbox.once()
        self.assertEqual((sent, error), (1, None))
        [msg] = self.nats.messages
        self.assertEqual(msg["subject"], "si.v1.alarm.acked")
        self.assertTrue(msg["msg_id"].startswith("alarm-service/acked/"))
        self.assertEqual(self.store.outbox_count(), 0)

    def test_missing_stream_keeps_the_row_and_backs_off(self):
        self.nats.no_stream = True
        self.store.ack(ids=[1])                                  # nothing acked (no row) but an event is still queued
        outbox = OutboxPublisher(self.store, self.pub)
        sent, error = outbox.once()
        self.assertEqual(sent, 0)
        self.assertIsNotNone(error)
        self.assertEqual(self.store.outbox_count(), 1)
        self.assertGreater(outbox.backoff, 0)
        self.nats.no_stream = False
        outbox.backoff = 0
        self.assertEqual(outbox.once()[0], 1)


if __name__ == "__main__":
    unittest.main()
