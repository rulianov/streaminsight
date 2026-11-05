"""1.0.2 latency fix (cycle 8 finding F10): persistent read connections and the row encode memo. Responses must stay byte-identical, a read
right after a delete / purge / ingest / replace must see it, a broken pooled connection must be replaced transparently, and a database
outage must still surface as psycopg.Error (503 / legacy fallback)."""
from __future__ import annotations

import json
import random
import time
import unittest

import psycopg

from scte35_service.api import make_context, make_handler
from scte35_service.config import Config
from scte35_service.ingest import Delivered, decode
from scte35_service.store import EncodeCache, PgStore

from .helpers import PG_URL, analysis_event_env, http_call, legacy_event_env, make_store, needs_pg, sample_event, serve

EV = "si.v1.scte35.event"
SEP = (",", ":")


def reference(store: PgStore, filters: dict, limit: int) -> bytes:
    """What 1.0.1 sent: the verbatim loop, then ApiHandler._json."""
    return json.dumps(store.scte35_list(filters, limit), separators=SEP, default=str).encode()


@needs_pg
class Base(unittest.TestCase):
    def setUp(self):
        self.store = make_store()
        self.addCleanup(self.store.drop)
        self.t = time.time() - 600
        self.rng = random.Random(3)
        self.seq = 0

    def put(self, *envs):
        ops = []
        for e in envs:
            self.seq += 1
            ops.append(decode(Delivered(EV, self.seq, e), time.time(), 1e12))
        return self.store.apply_batch(ops, self.seq)

    def fill(self, n=40):
        self.put(*[legacy_event_env(i + 1, self.t + i // 2, self.rng.choice(["s1", "s2", "É"]), sample_event(self.t + i // 2, self.rng))
                   for i in range(n)])

    def body(self, limit=2000, **f):
        return self.store.scte35_list_body({"since": None, "until": None, **f}, limit)


class EncodedBodies(Base):
    def test_body_equals_the_reference_for_every_limit(self):
        self.fill()
        for limit in (2000, 1, 5, 40, 41, 0, -1, -7, 10000):
            with self.subTest(limit=limit):
                self.assertEqual(self.body(limit), reference(self.store, {}, limit))
                self.assertEqual(self.body(limit), reference(self.store, {}, limit))        # second call is served from the memo

    def test_empty_and_filtered_results(self):
        self.assertEqual(self.body(), b"[]")
        self.fill()
        for f in ({"stream_id": "s1"}, {"command": "time_signal"}, {"since": self.t + 3, "until": self.t + 9}, {"q": "Placement"},
                  {"pid": "1010"}, {"crc_bad": True}, {"stream_id": "nope"}, {"stream_id": "a\x00b"}, {"until": float("nan")},
                  {"immediate": "1"}, {"segmentation": "start"}):
            with self.subTest(f=f):
                self.assertEqual(self.body(**f), reference(self.store, {"since": None, "until": None, **f}, 2000))

    def test_memo_is_used_and_json_text_is_not_the_cache_key_of_a_different_row(self):
        self.fill(10)
        cache = self.store.encode_cache
        first = self.body()
        self.assertEqual((cache.hits, cache.misses), (0, 10))
        self.assertEqual(self.body(), first)
        self.assertEqual((cache.hits, cache.misses), (10, 10))

    def test_disabled_memo(self):
        self.fill(5)
        store = PgStore(PG_URL, self.store.schema, encode_cache_mb=0)
        self.addCleanup(store.close)
        self.assertEqual(store.scte35_list_body({"since": None, "until": None}, 2000), reference(self.store, {}, 2000))
        self.assertEqual(store.encode_cache.items, {})

    def test_memo_is_bounded(self):
        cache = EncodeCache(2000)
        for i in range(50):
            cache.put_many([((i, 1.0, "s", "c", None, None, "x" * 100), b"y" * 100)])
        self.assertLessEqual(cache.size, 2000)
        self.assertLess(len(cache.items), 50)
        self.assertEqual(cache.get_many([(49, 1.0, "s", "c", None, None, "x" * 100)])[0], b"y" * 100)       # the newest survives
        self.assertIsNone(cache.get_many([(0, 1.0, "s", "c", None, None, "x" * 100)])[0])                 # the oldest was evicted

    def test_invalid_stored_json_fails_like_the_loop(self):
        self.fill(3)
        with self.store._conn() as conn:
            conn.execute("UPDATE scte35 SET data = '{broken' WHERE id = 2")
        with self.assertRaises(ValueError) as fast:
            self.body()
        with self.assertRaises(ValueError) as slow:
            reference(self.store, {}, 2000)
        self.assertEqual(str(fast.exception), str(slow.exception))
        with self.store._conn() as conn:
            conn.execute("UPDATE scte35 SET data = '[1]' WHERE id = 2")
        with self.assertRaises(AttributeError):
            self.body()
        with self.assertRaises(AttributeError):
            reference(self.store, {}, 2000)
        with self.store._conn() as conn:                                  # nothing from the failed calls may have been memoised
            conn.execute("UPDATE scte35 SET data = %s WHERE id = 2", (json.dumps(sample_event(self.t)),))
        self.assertEqual(self.body(), reference(self.store, {}, 2000))


class FreshReads(Base):
    """A read right after a write must see it: the memo is keyed by the whole row, there is no response cache to invalidate."""

    def ids(self, **f):
        return [r["id"] for r in json.loads(self.body(**f))]

    def test_delete_purge_and_ingest_are_visible_at_once(self):
        self.fill(6)
        self.assertEqual(len(self.ids()), 6)
        self.put(analysis_event_env(1000007, 0, sample_event(self.t + 50), ts=self.t + 50, stream_id="file:a.ts"))
        self.assertEqual(len(self.ids()), 7)                                                # ingest
        self.assertEqual(self.store.purge_native(analysis_id=1000007), 1)
        self.assertEqual(len(self.ids()), 6)                                                # purge
        with self.store._conn() as conn:
            conn.execute("DELETE FROM scte35 WHERE id IN (1, 2)")
        self.assertEqual(sorted(self.ids()), [3, 4, 5, 6])                                  # delete
        self.assertEqual(self.store.prune(0.0001), 4)
        self.assertEqual(self.ids(), [])                                                    # prune

    def test_replaced_row_with_the_same_id_is_reencoded(self):
        self.put(legacy_event_env(1, self.t, "s1", sample_event(self.t, self.rng, command="time_signal")))
        before = json.loads(self.body())
        self.put(legacy_event_env(1, self.t + 1, "s1", sample_event(self.t + 1, self.rng, command="splice_insert")))
        after = json.loads(self.body())
        self.assertEqual(after[0]["ts"], self.t + 1)
        self.assertNotEqual(before, after)
        self.assertEqual(self.body(), reference(self.store, {}, 2000))


class Pool(Base):
    def test_connections_are_reused(self):
        self.fill(5)
        c = self.store.stats_counters
        for _ in range(6):
            self.body()
            self.store.scte35_facets()
        self.assertEqual(c["pool_connects"], 1)
        self.assertEqual(c["pool_reuses"], 11)
        self.assertEqual(len(self.store._pool), 1)

    def test_pool_size_zero_means_a_connection_per_request(self):
        self.fill(2)
        store = PgStore(PG_URL, self.store.schema, pool_size=0)
        for _ in range(3):
            store.scte35_facets()
        self.assertEqual((store.stats_counters["pool_connects"], store.stats_counters["pool_reuses"], len(store._pool)), (3, 0, 0))

    def test_idle_connections_expire(self):
        store = PgStore(PG_URL, self.store.schema, pool_max_idle_s=0.05)
        self.addCleanup(store.close)
        store.scte35_facets()
        time.sleep(0.1)
        store.scte35_facets()
        self.assertEqual((store.stats_counters["pool_connects"], store.stats_counters["pool_reuses"]), (2, 0))

    def test_server_side_killed_connection_is_replaced_once(self):
        self.fill(5)
        expected = self.body()
        self.assertEqual(len(self.store._pool), 1)
        with self.store._conn() as admin:
            admin.execute("SELECT pg_terminate_backend(pid) FROM pg_stat_activity WHERE pid <> pg_backend_pid() "
                          "AND datname = current_database() AND application_name = ''")
        time.sleep(0.2)
        self.assertEqual(self.body(), expected)                       # no error reaches the caller
        self.assertEqual(self.store.stats_counters["pool_retries"], 1)
        self.assertEqual(self.body(), expected)
        self.assertEqual(self.store.stats_counters["pool_retries"], 1)

    def test_sql_error_is_not_retried_and_the_connection_is_not_lost(self):
        self.fill(2)
        with self.assertRaises(psycopg.Error):
            self.store._read(lambda conn: conn.execute("SELECT * FROM no_such_table"))
        self.assertEqual(self.store.stats_counters["pool_retries"], 0)
        self.assertEqual(len(json.loads(self.body())), 2)

    def test_database_down_is_still_psycopg_error(self):
        store = PgStore("postgresql://nobody@127.0.0.1:1/none", "public", connect_timeout=1)
        with self.assertRaises(psycopg.Error):
            store.scte35_facets()
        with self.assertRaises(psycopg.Error):
            store.scte35_list_body({}, 10)

    def test_connection_with_open_transaction_is_not_pooled(self):
        store = PgStore(PG_URL, self.store.schema)
        self.addCleanup(store.close)

        def leave_open(conn):
            conn.autocommit = False
            conn.execute("SELECT 1")
        store._read(leave_open)
        self.assertEqual(len(store._pool), 0)


class OverHttp(Base):
    def setUp(self):
        super().setUp()
        cfg = Config.from_env({"SC_DB_URL": "x", "SC_LEGACY_URL": ""})
        self.httpd, self.port = serve(make_handler(make_context(cfg, self.store)))
        self.addCleanup(self.httpd.server_close)
        self.addCleanup(self.httpd.shutdown)

    def test_headers_and_body_are_unchanged_by_the_single_write(self):
        self.fill(8)
        for method in ("GET", "HEAD"):
            status, headers, payload = http_call(self.port, method, "/api/scte35?limit=3")
            self.assertEqual(status, 200)
            self.assertEqual(headers["content-type"], "application/json")
            self.assertEqual(headers["cache-control"], "no-store")
            self.assertEqual(headers["x-served-by"], "scte35-service")
            if method == "GET":
                self.assertEqual(int(headers["content-length"]), len(payload))
                self.assertEqual(payload, reference(self.store, {}, 3))
            else:
                self.assertEqual(payload, b"")

    def test_delete_then_read_over_http(self):
        self.fill(4)
        self.put(analysis_event_env(1000009, 0, sample_event(self.t + 30), ts=self.t + 30, stream_id="file:z.ts"))
        self.assertEqual(len(json.loads(http_call(self.port, "GET", "/api/scte35")[2])), 5)
        status, _, body = http_call(self.port, "POST", "/v1/admin/purge", {"confirmation": "DELETE", "scope": "analysis", "analysis_id": 1000009})
        self.assertEqual((status, json.loads(body)["deleted"]["scte35"]), (200, 1))
        self.assertEqual(len(json.loads(http_call(self.port, "GET", "/api/scte35")[2])), 4)

    def test_error_responses_are_not_memoised(self):
        self.fill(2)
        with self.store._conn() as conn:
            conn.execute("UPDATE scte35 SET data = '{broken' WHERE id = 1")
        status, _, body = http_call(self.port, "GET", "/api/scte35")
        self.assertEqual(status, 400)
        with self.store._conn() as conn:
            conn.execute("UPDATE scte35 SET data = %s WHERE id = 1", (json.dumps(sample_event(self.t)),))
        status, _, body = http_call(self.port, "GET", "/api/scte35")
        self.assertEqual((status, len(json.loads(body))), (200, 2))


class ConfigSwitches(unittest.TestCase):
    def test_defaults_and_overrides(self):
        cfg = Config.from_env({})
        self.assertEqual((cfg.db_pool, cfg.pool_max_idle_s, cfg.encode_cache_mb), (4, 120.0, 16.0))
        cfg = Config.from_env({"SC_DB_POOL": "0", "SC_DB_POOL_MAX_IDLE_S": "5", "SC_ENCODE_CACHE_MB": "0"})
        self.assertEqual((cfg.db_pool, cfg.pool_max_idle_s, cfg.encode_cache_mb), (0, 5.0, 0.0))


if __name__ == "__main__":
    unittest.main()
