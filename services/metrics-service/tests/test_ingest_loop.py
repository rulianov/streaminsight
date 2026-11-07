"""The writer loop with a fake JetStream source: resubscription from last_seq + 1, gaps, poison messages, database outages, lag metric.
Needs MS_TEST_DB_URL."""
from __future__ import annotations

import json
import threading
import time
import unittest

from metrics_service import log as ms_log
from metrics_service.applier import Applier
from metrics_service.config import Config
from metrics_service.ingest import Delivered, Ingest, StreamInfo
from metrics_service.metrics import Metrics

from .helpers import PG_URL, partitions_for, scratch_store

ms_log.QUIET = True
NOW = time.time()
ROW = {"bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0}


def probe_sample(seq, ts, sid="A", boot="b", shadow=False, active=True):
    body = {"schema": "si.telemetry.sample", "v": 1, "id": str(seq), "ts": ts, "source_id": sid, "producer": "probe-worker@1",
            "data": {"origin": "probe", "shadow": shadow, "active": active, "boot": boot, "seq": seq, "row": {"ts": ts, **ROW}, "srt": None}}
    return Delivered(f"si.v1.telemetry.sample.{sid}", seq, json.dumps(body).encode(), {"Si-Shadow": "true"} if shadow else None)


class FakeSource:
    def __init__(self, messages, first_seq=1):
        self.messages, self.first_seq = messages, first_seq
        self.started_from: list[int] = []
        self.pos = 0
        self.requests: list[tuple[str, bytes]] = []
        self.reply = json.dumps({"accepted": True, "window_start_ts": 0}).encode()

    def stream_info(self):
        return StreamInfo(self.first_seq, self.messages[-1].seq if self.messages else 0, len(self.messages), len(self.messages))

    def start(self, from_seq):
        self.started_from.append(from_seq)
        self.pos = next((i for i, m in enumerate(self.messages) if m.seq >= from_seq), len(self.messages))

    def stop(self):
        pass

    def get_batch(self, max_n, wait_s):
        out = self.messages[self.pos:self.pos + max_n]
        self.pos += len(out)
        return out

    def pending(self):
        return len(self.messages) - self.pos

    def request(self, subject, payload, timeout):
        self.requests.append((subject, payload))
        return self.reply


@unittest.skipUnless(PG_URL, "MS_TEST_DB_URL is not set")
class Loop(unittest.TestCase):
    def setUp(self):
        self.store = scratch_store()
        self.cfg = Config.from_env({"MS_DB_URL": "x", "MS_ANTI_ENTROPY_S": "0", "MS_ANTI_ENTROPY_ALL_S": "0"})

    def tearDown(self):
        self.store.close_pool()
        self.store.drop_schema()

    def ingest(self, source):
        ap = Applier(self.store, partitions_for(self.store))
        return Ingest(self.cfg, self.store, ap, source, Metrics("t_")), ap

    def rows(self):
        with self.store._conn() as c:
            return c.execute("SELECT ts FROM samples_1s ORDER BY ts").fetchall()

    def test_applies_in_order_skips_shadow_and_resumes_from_last_seq(self):
        msgs = [probe_sample(i + 1, NOW - 100 + i, shadow=(i % 2 == 0)) for i in range(10)]
        src = FakeSource(msgs)
        ing, ap = self.ingest(src)
        while ing.step(0.01):
            pass
        self.assertEqual((src.started_from, self.store.last_seq(), len(self.rows())), ([1], 10, 5))
        self.assertEqual(ing.metrics.counters["shadow_skipped_total"], 5)
        src2 = FakeSource(msgs + [probe_sample(11, NOW - 80)])
        ing2, ap2 = self.ingest(src2)
        ing2.step(0.01)
        self.assertEqual((src2.started_from, len(self.rows())), ([11], 6))

    def test_poison_message_is_skipped_and_counted(self):
        msgs = [probe_sample(1, NOW - 10), Delivered("si.v1.telemetry.sample.A", 2, b"{nope"), probe_sample(3, NOW - 9)]
        ing, _ = self.ingest(FakeSource(msgs))
        ing.step(0.01)
        self.assertEqual((len(self.rows()), self.store.last_seq(), ing.metrics.counters["events_rejected_total"]), (2, 3, 1))

    def test_a_gap_after_downtime_is_reported(self):
        ing, ap = self.ingest(FakeSource([probe_sample(1, NOW - 10)]))
        ing.step(0.01)
        src = FakeSource([probe_sample(50, NOW - 5)], first_seq=40)
        ing2, _ = self.ingest(src)
        ing2.step(0.01)
        self.assertEqual(ing2.metrics.counters["native_gap_messages_total"], 48)
        self.assertTrue(ing2.force_resync.is_set())

    def test_stream_reset_rewinds_the_cursor(self):
        ing, _ = self.ingest(FakeSource([probe_sample(i, NOW - 50 + i) for i in range(1, 6)]))
        ing.step(0.01)
        self.assertEqual(self.store.last_seq(), 5)
        src = FakeSource([probe_sample(1, NOW - 3)])               # a recreated stream: last_seq 1 < ours
        ing2, _ = self.ingest(src)
        ing2.step(0.01)
        self.assertEqual((src.started_from, self.store.last_seq()), ([1], 1))

    def test_run_forever_survives_a_database_outage_and_loses_nothing(self):
        msgs = [probe_sample(i, NOW - 100 + i) for i in range(1, 41)]
        src = FakeSource(msgs)
        ing, ap = self.ingest(src)
        fails = {"n": 2}
        orig = ap.apply_batch

        def flaky(ops, seq):
            if fails["n"]:
                fails["n"] -= 1
                import psycopg
                raise psycopg.OperationalError("connection refused")
            return orig(ops, seq)
        ap.apply_batch = flaky
        stop = threading.Event()
        ing.backoff = 0.0
        orig_wait = stop.wait
        stop.wait = lambda t=None: orig_wait(0.01)
        t = threading.Thread(target=ing.run_forever, args=(stop,))
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and len(self.rows()) < 40:
            time.sleep(0.05)
        stop.set()
        t.join(5)
        self.assertEqual(len(self.rows()), 40)
        self.assertGreaterEqual(len(src.started_from), 2)                # resubscribed after the failures
        self.assertEqual(self.store.last_seq(), 40)

    def _run_loop(self, ing, rows_wanted, seconds=10):
        stop = threading.Event()
        orig_wait = stop.wait
        stop.wait = lambda t=None: orig_wait(0.01)
        t = threading.Thread(target=ing.run_forever, args=(stop,))
        t.start()
        deadline = time.time() + seconds
        while time.time() < deadline and len(self.rows()) < rows_wanted:
            time.sleep(0.05)
        time.sleep(0.2)
        stop.set()
        t.join(5)

    def test_a_message_that_fails_deterministically_is_parked_and_the_writer_advances(self):
        """D1: a sync part whose SQL PostgreSQL refuses used to wedge the writer (retry forever, readyz 503, crash loop)."""
        import psycopg
        msgs = [probe_sample(i, NOW - 100 + i) for i in range(1, 21)]
        ing, ap = self.ingest(FakeSource(msgs))
        orig = ap.apply_batch
        calls = {"n": 0}

        def poisoned(ops, seq):
            if any(op["seq"] == 7 and op["op"] != "noop" for op in ops):
                calls["n"] += 1
                raise psycopg.errors.UndefinedFunction("function generate_series(double precision, double precision, integer) does not exist")
            return orig(ops, seq)
        ap.apply_batch = poisoned
        self._run_loop(ing, 19)
        self.assertEqual((len(self.rows()), self.store.last_seq()), (19, 20))
        self.assertGreaterEqual(calls["n"], ing.cfg.poison_max_attempts)
        with self.store._conn() as c:
            dl = c.execute("SELECT seq, op, source_id, attempts, error FROM dead_letter").fetchall()
        self.assertEqual([(d[0], d[1], d[3]) for d in dl], [(7, "sample", ing.cfg.poison_max_attempts)])
        self.assertIn("UndefinedFunction", dl[0][4])
        self.assertEqual(ing.metrics.counters["dead_letter_total"], 1)
        self.assertEqual(self.store.get_meta("ingest_status")["dead_letter"], {"count": 1, "last_seq": 7})
        self.assertEqual(ing.failures, {})

    def test_a_database_outage_is_never_parked(self):
        import psycopg
        msgs = [probe_sample(i, NOW - 100 + i) for i in range(1, 11)]
        ing, ap = self.ingest(FakeSource(msgs))
        orig = ap.apply_batch
        fails = {"n": 3 * ing.cfg.poison_max_attempts}

        def down(ops, seq):
            if fails["n"]:
                fails["n"] -= 1
                raise psycopg.OperationalError("connection refused")
            return orig(ops, seq)
        ap.apply_batch = down
        self._run_loop(ing, 10)
        self.assertEqual((len(self.rows()), self.store.last_seq()), (10, 10))
        with self.store._conn() as c:
            self.assertEqual(c.execute("SELECT count(*) FROM dead_letter").fetchone()[0], 0)

    def test_dead_letters_are_published_in_the_ingest_status(self):
        ing, _ = self.ingest(FakeSource([probe_sample(1, NOW - 10)]))
        ing.step(0.01)
        self.store.park({"seq": 1, "op": "sync", "source_id": "A"}, "boom", 5)
        ing.publish_status()
        st = self.store.get_meta("ingest_status")
        self.assertEqual(st["dead_letter"], {"count": 1, "last_seq": 1})

    def test_lag_histogram_and_status(self):
        ing, _ = self.ingest(FakeSource([probe_sample(1, time.time() - 0.2), probe_sample(2, time.time() - 0.3)]))
        ing.step(0.01)
        ing.publish_status()
        text = ing.metrics.render()
        self.assertIn("t_lag_seconds_count 2", text)
        self.assertIn('t_lag_seconds_bucket{le="1"} 2', text)
        status = self.store.get_meta("ingest_status")
        self.assertEqual(status["stream_last_seq"], 2)

    def test_anti_entropy_tick_sends_a_digest_and_stores_the_window(self):
        cfg = Config.from_env({"MS_DB_URL": "x", "MS_ANTI_ENTROPY_S": "1", "MS_ANTI_ENTROPY_ALL_S": "3600"})
        src = FakeSource([probe_sample(1, NOW - 10)])
        src.reply = json.dumps({"accepted": True, "window_start_ts": 1234.5}).encode()
        ap = Applier(self.store, partitions_for(self.store))
        ing = Ingest(cfg, self.store, ap, src, Metrics("t_"))
        ing.step(0.01)
        ing.antientropy.tick(force=True)
        subjects = {s for s, _ in src.requests}
        self.assertEqual(subjects, {"si.v1.legacy.bridge.resync.metrics"})
        tables = [json.loads(p)["table"] for _, p in src.requests]
        self.assertEqual(sorted(set(tables)), ["metrics", "pid_metrics", "srt_metrics"])
        self.assertEqual(self.store.window_starts()["metrics"], 1234.5)
        full = [json.loads(p) for _, p in src.requests if json.loads(p)["streams"]]
        self.assertEqual(len(full), 1)
        self.assertEqual(full[0]["streams"], ["A"])


if __name__ == "__main__":
    unittest.main()
