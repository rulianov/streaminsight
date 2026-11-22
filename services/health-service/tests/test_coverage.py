"""Cycle 22: GET /v1/health/coverage (report-service input): events of the period oldest first, host CPU p95 (the monolith report's `_p95`)
/ max and memory max, per node; validation. Needs HS_TEST_DB_URL."""
from __future__ import annotations

import math
import random
import threading
import unittest

from health_service.api import serve_http

from .helpers import Stack, needs_db
from .test_api import Client


def p95(values):
    values = sorted(values)
    return values[max(0, math.ceil(0.95 * len(values)) - 1)] if values else None


@needs_db
class Coverage(unittest.TestCase):
    def setUp(self):
        self.s = Stack()
        self.s.activate()
        self.server = serve_http(0, self.s.context())
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.c = Client(self.server.server_port)
        rnd = random.Random(2)
        self.t0 = 1_790_000_000.0
        self.cpu = {"a": [], "b": []}
        rows, events = [], []
        for i in range(400):
            for node in ("a", "b"):
                cpu, mem = rnd.uniform(1, 90), rnd.uniform(10, 60)
                rows.append((node, self.t0 + 30 * i, cpu, mem))
                self.cpu[node].append((self.t0 + 30 * i, cpu, mem))
        for i in range(30):
            events.append((self.t0 + 400 * i, "a", "info", "service", "SERVICE_START" if i % 2 else "SERVICE_STOP", f"m{i}"))
        with self.s.store.conn() as c:
            with c.cursor() as cur:
                cur.executemany("INSERT INTO host_samples (node, ts, cpu, memory) VALUES (%s, %s, %s, %s)", rows)
                cur.executemany("INSERT INTO events (ts, node, severity, source, code, message) VALUES (%s, %s, %s, %s, %s, %s)", events)

    def tearDown(self):
        self.server.shutdown()
        self.s.close()

    def test_coverage(self):
        a, b = self.t0 + 1000, self.t0 + 9000
        status, doc, _ = self.c.call("GET", f"/v1/health/coverage?from={a}&to={b}")
        self.assertEqual(status, 200, doc)
        inside = [(ts, cpu, mem) for n in ("a", "b") for ts, cpu, mem in self.cpu[n] if a <= ts < b]
        self.assertEqual(doc["host"]["n"], len(inside))
        self.assertAlmostEqual(doc["host"]["cpu_p95"], p95([c for _, c, _ in inside]))
        self.assertAlmostEqual(doc["host"]["cpu_max"], max(c for _, c, _ in inside))
        self.assertAlmostEqual(doc["host"]["memory_max"], max(m for _, _, m in inside))
        self.assertEqual([n["node"] for n in doc["nodes"]], ["a", "b"])
        self.assertEqual([e["ts"] for e in doc["events"]], sorted(e["ts"] for e in doc["events"]))
        self.assertEqual(len(doc["events"]), sum(1 for i in range(30) if a <= self.t0 + 400 * i < b))
        self.assertFalse(doc["events_truncated"])
        status, doc, _ = self.c.call("GET", f"/v1/health/coverage?from={a}&to={b}&node=b")
        self.assertEqual(doc["events"], [])
        self.assertEqual(self.c.call("GET", "/v1/health/coverage?from=5&to=1")[0], 400)
        self.assertEqual(self.c.call("GET", "/v1/health/coverage")[0], 400)


if __name__ == "__main__":
    unittest.main()
