"""State across a take-over, epoch fencing, in-doubt policies, dedupe, over-age skip, poison messages, cursor, failed commits (gates G1/G6/G7 at unit level)."""
from __future__ import annotations

import json
import threading
import unittest

import psycopg

from notification_service.dispatcher import Dispatcher
from notification_service.notify_vendored import DeliveryError
from notification_service.sender import Sender
from notification_service.store import FencedError

from .fakes import FakeSource, health_event, recorded
from .helpers import Harness, needs_db, settings


def second_leader(h: Harness, **env) -> Harness:
    """A second replica on the same database, Secret, NATS fakes and clock: what a standby becomes after the Lease changes hands."""
    other = Harness.__new__(Harness)
    other.__dict__.update(h.__dict__)
    other.dispatcher = Dispatcher(h.cfg, h.store, h.sources, h.feeds, h.secrets, h.metrics, lambda: other.now, other.make_sender)
    other.store = h.store
    other.dispatcher.takeover()
    other.sender = other.dispatcher.sender
    return other


class Base(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)


@needs_db
class TakeoverTests(Base):
    def test_digest_survives_a_takeover_exactly_once(self):                      # G7 part 1
        h = self.h
        h.notifier.save(settings(repeat_window_s=300))
        for _ in range(5):
            h.alarm()
            h.tick(10)
        self.assertEqual(len(h.sent), 1)
        h2 = second_leader(h)                                                    # the old leader dies mid-window
        h2.now += 300
        h2.dispatcher.step()
        h2.drain_outbox()
        self.assertEqual(len(h.sent), 2)
        self.assertIn("Packets missing or out of order repeated 4× in 5 min", h.texts()[1])
        h2.tick(400)
        self.assertEqual(len(h.sent), 2)

    def test_input_down_state_survives_a_takeover(self):                         # G7 part 2
        stream = {"id": "hbo", "name": "HBO East", "enabled": True, "status": "running", "last_packet_at": None}
        h = Harness(streams=[stream])
        self.addCleanup(h.close)
        h.notifier.save(settings(input_state=True, resolved=True))
        h.now += 40
        h.tick()
        h.tick(12)
        h.tick(2)
        self.assertEqual(len(h.sent), 1)
        self.assertIn("Input down", h.texts()[0])
        h2 = second_leader(h)
        for _ in range(10):
            h2.tick(2)
        self.assertEqual(len(h.sent), 1)                                         # no second "Input down" after the take-over
        for _ in range(5):
            h2.now += 2
            stream["last_packet_at"] = h2.now
            h2.dispatcher.step()
            h2.drain_outbox()
        self.assertEqual(len(h.sent), 2)
        self.assertIn("Input restored", h.texts()[1])
        for _ in range(10):
            stream["last_packet_at"] = h2.now
            h2.tick(2)
        self.assertEqual(len(h.sent), 2)                                         # exactly one "Input restored"

    def test_pending_group_and_rate_limit_survive(self):
        h = self.h
        h.notifier.save({**settings(), "group_window_s": 5, "max_per_minute": 1})
        for s in ("a", "b", "c"):
            h.alarm(stream=s)
        h.tick(1)
        self.assertEqual(h.sent, [])
        h2 = second_leader(h)
        h2.tick(5)
        self.assertEqual(len(h.sent), 1)
        self.assertIn("3 notifications · 3 sources", h.texts()[0])
        h2.alarm(stream="d")
        h2.tick(6)
        h3 = second_leader(h)
        h3.tick(6)
        self.assertEqual(len(h.sent), 1)                                         # the sliding minute survived two take-overs
        h3.tick(60)
        self.assertEqual(len(h.sent), 2)

    def test_state_round_trip_equals_memory(self):
        h = self.h
        h.notifier.save({**settings(repeat_window_s=300), "group_window_s": 5})
        for i in range(4):
            h.alarm(stream=f"s{i}", code="PAT_error")
            h.alarm(stream="same")
            h.tick(2)
        loaded = h.store.load_state()
        mem = h.dispatcher.engine.state
        self.assertEqual(loaded.tables(), mem.tables())
        self.assertEqual({k: v for k, v in loaded.windows.items()}.keys(), mem.windows.keys())

    def test_disabled_settings_clear_the_state(self):
        h = self.h
        h.notifier.save(settings(repeat_window_s=300))
        h.alarm()
        h.tick(1)
        h.alarm()
        h.tick(1)
        self.assertTrue(h.store.q("SELECT * FROM windows"))
        h.notifier.save({**h.notifier.public()["settings"], "enabled": False}, h.notifier.revision)
        h.tick(2)
        self.assertEqual(h.store.q("SELECT * FROM windows"), [])


@needs_db
class FencingTests(Base):
    def test_a_late_tick_of_the_old_leader_is_rejected(self):                    # epoch fencing
        h = self.h
        h.notifier.save(settings())
        h2 = second_leader(h)                                                    # takes over: epoch + 1
        h.alarm()
        with self.assertRaises(FencedError):
            h.tick(1)                                                            # the paused old leader wakes up
        self.assertEqual(h.store.q("SELECT count(*) FROM deliveries")[0][0], 0)
        self.assertEqual(h.store.cursors()["alarm"], 0)                          # its cursor did not move either
        h2.tick(1)
        self.assertEqual(len(h.sent), 1)                                         # the new leader processes the alarm exactly once

    def test_a_late_sender_cannot_claim_or_finish(self):
        h = self.h
        h.notifier.save(settings())
        h.alarm()
        h.dispatcher.step()                                                      # committed as queued, not sent
        h2 = second_leader(h)
        with self.assertRaises(FencedError):
            h.sender.process("aaaaaaaa")
        h2.drain_outbox()
        self.assertEqual(len(h.sent), 1)

    def test_mark_after_takeover_does_nothing(self):
        h = self.h
        h.notifier.save(settings())
        h.alarm()
        h.dispatcher.step()
        row, _ = h.store.claim("aaaaaaaa", h.dispatcher.epoch, h.now)
        row_epoch = h.dispatcher.epoch
        second_leader(h)
        # the take-over re-queued the in-doubt row (policy resend): the old leader's late result matches neither state nor epoch and changes nothing
        self.assertFalse(h.store.mark_sent(row, row_epoch, h.now))
        self.assertFalse(h.store.mark_failed(row, row_epoch, h.now, "late", "dead"))
        self.assertEqual(h.store.q("SELECT state, attempts FROM deliveries")[0], ("queued", 1))


@needs_db
class InDoubtTests(unittest.TestCase):
    def hard_kill(self, **env):
        h = Harness(**env)
        self.addCleanup(h.close)
        h.notifier.save(settings())
        h.alarm()
        h.dispatcher.step()
        row, _ = h.store.claim("aaaaaaaa", h.dispatcher.epoch, h.now)           # the send was in flight when the process died
        self.assertEqual(row["attempts"], 1)
        return h

    def test_resend_policy(self):
        h = self.hard_kill()
        h2 = second_leader(h)
        self.assertEqual(h.metrics.get("notify_indoubt_total"), 1)
        h2.drain_outbox()
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(h.store.q("SELECT state, attempts FROM deliveries")[0], ("sent", 2))

    def test_drop_policy(self):
        h = self.hard_kill(NT_INDOUBT_POLICY="drop")
        h2 = second_leader(h)
        h2.drain_outbox()
        self.assertEqual(h.sent, [])
        state, err = h.store.q("SELECT state, last_error FROM deliveries")[0]
        self.assertEqual((state, err), ("dead", "in doubt after leader change"))
        self.assertEqual(h.store.stats()["aaaaaaaa"]["failed"], 1)
        # and it is visible and replayable
        self.assertTrue(h.store.retry_delivery(h.store.q("SELECT id FROM deliveries")[0][0]))
        h2.drain_outbox()
        self.assertEqual(len(h.sent), 1)

    def test_graceful_stop_leaves_nothing_in_doubt(self):
        h = Harness()
        self.addCleanup(h.close)
        h.notifier.save(settings())
        h.alarm()
        h.dispatcher.step()
        h.drain_outbox()
        h.dispatcher.stop_event.set()
        h.dispatcher._wind_down()
        h2 = second_leader(h)
        self.assertEqual(h.metrics.get("notify_indoubt_total"), 0)
        self.assertEqual(len(h.sent), 1)


@needs_db
class IngestTests(Base):
    def test_dedupe_by_envelope_id_even_with_new_sequence_numbers(self):
        h = self.h
        h.notifier.save(settings())
        h.alarms.push("si.v1.alarm.recorded", recorded(1, h.now, eid="same-id"))
        h.alarms.push("si.v1.alarm.recorded", recorded(1, h.now, eid="same-id"))         # alarm-service republished outside the 2 minute window
        h.tick(1)
        self.assertEqual(len(h.sent), 1)
        h.alarms.push("si.v1.alarm.recorded", recorded(1, h.now, eid="same-id"))
        h.tick(1)
        self.assertEqual(len(h.sent), 1)
        self.assertGreaterEqual(h.metrics.get("notify_events_total", kind="alarm", outcome="dup"), 2)

    def test_old_alarms_are_skipped_and_counted(self):
        h = self.h
        h.notifier.save(settings())
        h.alarms.push("si.v1.alarm.recorded", recorded(1, h.now - 3601))
        h.alarms.push("si.v1.alarm.recorded", recorded(2, h.now - 3599, stream="fresh"))
        h.tick(1)
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(h.notifier.public()["dropped"], 1)
        self.assertEqual(h.metrics.get("notify_events_total", kind="alarm", outcome="stale"), 1)

    def test_poison_messages_are_parked_and_the_stream_moves_on(self):
        h = self.h
        h.notifier.save(settings())
        h.alarms.push("si.v1.alarm.recorded", b"not json")
        h.alarms.push("si.v1.alarm.recorded", json.dumps({"schema": "si.alarm.recorded", "v": 1, "ts": "x", "data": {}}).encode())
        h.alarms.push("si.v1.alarm.recorded", recorded(3, h.now))
        h.health.push("si.v1.health.event", b"{}")
        h.tick(1)
        self.assertEqual(len(h.sent), 1)
        self.assertEqual(h.store.q("SELECT consumer, count(*) FROM dead_letter GROUP BY 1 ORDER BY 1"), [("alarm", 2), ("health", 1)])
        self.assertEqual(h.store.cursors(), {"alarm": 3, "health": 1})
        self.assertEqual(h.notifier.public()["dropped"], 3)

    def test_cursor_advances_with_the_state_and_resubscribes_after_a_reload(self):
        h = self.h
        h.notifier.save(settings())
        for i in range(3):
            h.alarm(stream=f"s{i}")
        h.tick(1)
        self.assertEqual(h.store.cursors()["alarm"], 3)
        h2 = second_leader(h)
        self.assertEqual(h.alarms.started_from[-1] if h.alarms.started_from else 1, 1)
        h2.tick(1)
        self.assertEqual(h.alarms.started_from[-1], 4)                           # resumes at last_seq + 1
        self.assertEqual(len(h.sent), 1)                                         # one grouped card for the three alarms, not repeated

    def test_failed_commit_drops_the_engine_and_replays_from_the_cursor(self):   # the "rollback leaves memory untouched" defect class
        h = self.h
        h.notifier.save(settings(repeat_window_s=300))
        h.alarm()
        h.tick(1)
        h.alarm()
        orig = h.store.write_state if hasattr(h.store, "write_state") else None
        from notification_service import store as store_mod
        real = store_mod.TickTxn.write_state

        def boom(self, *a, **k):
            raise psycopg.OperationalError("connection lost")
        store_mod.TickTxn.write_state = boom
        try:
            with self.assertRaises(psycopg.OperationalError):
                h.tick(1)
        finally:
            store_mod.TickTxn.write_state = real
        self.assertIsNone(h.dispatcher.engine)
        self.assertEqual(h.store.cursors()["alarm"], 1)                          # nothing of the failed tick was committed
        h.tick(1)                                                                # reload + resubscribe from seq 2
        h.tick(300)
        self.assertEqual(len(h.sent), 2)
        self.assertIn("repeated 1× in 5 min", h.texts()[1])                      # the repeat counted exactly once, not twice

    def test_disabled_settings_count_events_and_send_nothing(self):
        h = self.h
        h.alarm()
        h.tick(1)
        self.assertEqual(h.sent, [])
        self.assertEqual(h.metrics.get("notify_events_total", kind="alarm", outcome="disabled"), 1)
        self.assertEqual(h.store.cursors()["alarm"], 1)

    def test_idempotent_outbox_keys(self):
        h = self.h
        h.notifier.save(settings())
        h.alarm()
        h.dispatcher.step()
        self.assertEqual(h.store.q("SELECT count(*) FROM deliveries")[0][0], 1)
        d = h.dispatcher.engine
        from notification_service.engine import Delivery, idem_key
        again = Delivery("aaaaaaaa", "NOC", "{}", "t", "s", 1, ["k"], {}, h.now, idem_key("aaaaaaaa", ["k"]))
        with h.store.tick(h.dispatcher.epoch) as t:
            self.assertEqual(len(t.insert_deliveries([again, again])), 1)       # the second is a no-op


@needs_db
class HealthAndHeartbeat(Base):
    def test_heartbeat_waits_for_a_healthy_pipeline(self):
        h = self.h
        beats = []
        h.dispatcher.heartbeat_fn = beats.append
        h.notifier.save({**settings(), "heartbeat_url": "https://hc.example.com/ping", "heartbeat_interval_s": 30})
        h.alarms.is_connected = False                                            # NATS down
        h.tick(31)
        self.assertEqual(beats, [])
        h.alarms.is_connected = True
        h.tick(1)
        self.assertEqual(beats, ["https://hc.example.com/ping"])
        h.tick(10)
        self.assertEqual(len(beats), 1)
        h.tick(30)
        self.assertEqual(len(beats), 2)
        h2 = second_leader(h)
        h2.dispatcher.heartbeat_fn = beats.append
        h2.tick(5)
        self.assertEqual(len(beats), 2)                                          # last_beat persisted: no burst after a take-over


if __name__ == "__main__":
    unittest.main()
