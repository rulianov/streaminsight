"""Cycle 24: /api/cache* orchestration over the cache owners (fan-out, merged usage, stateless plan ids, one audited clean)."""
from __future__ import annotations

import contextlib
import json
import unittest

from health_service import httpc
from health_service.cachemgmt import CacheOrchestrator, owners_from_env

OWNERS = [{"name": "media-inspector", "url": "http://mi", "cache": True, "results": False},
          {"name": "media-batch", "url": "http://mb", "cache": True, "results": True},
          {"name": "pq-service", "url": "http://pq", "cache": False, "results": True}]


def usage(free, managed, proxy, index):
    return {"available": True, "fs": {"total": 100, "free": free, "used": 100 - free}, "state": "normal", "mode": "on",
            "managed_bytes": managed, "reclaimable_bytes": managed // 2, "settings": {}, "resolved": {},
            "classes": [{"class": "proxy", "bytes": proxy, "entries": 1, "leased": 0, "pinned": 0, "orphans": 0, "budget": 10,
                         "hits_7d": 2, "misses_7d": 0, "oldest_access": 5},
                        {"class": "index", "bytes": index, "entries": 2, "leased": 1, "pinned": 0, "orphans": 0, "budget": 5,
                         "hits_7d": 1, "misses_7d": 1, "oldest_access": 3}], "events": [{"ts": free, "action": "evict"}]}


class FakeStore:
    def __init__(self, log):
        self.log, self.busy = log, False

    @contextlib.contextmanager
    def maintenance(self):
        log = self.log

        class M:
            def start(self, scope, request):
                log.append(("audit.start", scope))
                return 7

            def finish(self, run_id, status, result, owners):
                log.append(("audit.finish", status, result["removed"]))
        yield M()


class Tests(unittest.TestCase):
    def setUp(self):
        self.log = []
        self.answers = {}

        def call(method, base, path, body, timeout):
            self.log.append((method, base, path))
            key = (method, base, path)
            if key not in self.answers:
                raise httpc.Unavailable("connection refused")
            status, doc = self.answers[key]
            return status, {}, json.dumps(doc).encode()

        self.orc = CacheOrchestrator(OWNERS, FakeStore(self.log), call=call)

    def test_usage_merges_owners_and_reports_an_old_owner(self):
        self.answers[("GET", "http://mi", "/v1/cache/usage")] = (200, usage(50, 30, 20, 10))
        self.answers[("GET", "http://mb", "/v1/cache/usage")] = (404, {"error": "not found"})
        self.answers[("GET", "http://pq", "/v1/cache/results")] = (200, {"items": [{"kind": "pq", "id": "1-a", "bytes": 5,
                                                                                    "sources_gone": True}]})
        u = self.orc.usage()
        self.assertTrue(u["available"])
        self.assertEqual(u["managed_bytes"], 30)
        self.assertEqual([o["available"] for o in u["owners"]], [True, False])
        self.assertEqual(u["results"]["sources_gone"], 1)
        self.answers[("GET", "http://mb", "/v1/cache/usage")] = (200, usage(40, 12, 2, 1))
        u = self.orc.usage()
        index = next(c for c in u["classes"] if c["class"] == "index")
        self.assertEqual((index["bytes"], index["entries"], index["leased"], index["budget"]), (11, 4, 2, 10))
        self.assertEqual(u["managed_bytes"], 42)
        self.assertEqual(self.orc.health_block()["managed_bytes"], 42)

    def test_plan_and_audited_clean(self):
        plan = {"id": "p1", "remove": [{"key": "proxy/x"}], "skipped": [], "by_class": {"proxy": {"entries": 1, "bytes": 9}},
                "bytes": 9, "remove_count": 1, "skipped_count": 0, "free_bytes": 50, "free_after": 59, "rebuild": {}}
        self.answers[("POST", "http://mi", "/v1/cache/plan")] = (200, plan)
        self.answers[("POST", "http://mb", "/v1/cache/plan")] = (200, {**plan, "id": "p2", "remove": []})
        status, merged = self.orc.plan({"classes": ["proxy"]})
        self.assertEqual(status, 200)
        self.assertEqual(merged["remove_count"], 2)
        self.assertEqual(merged["remove"][0]["owner"], "media-inspector")
        self.answers[("POST", "http://mi", "/v1/cache/clean")] = (200, {"removed": 1, "freed_bytes": 9, "skipped": []})
        self.answers[("POST", "http://mb", "/v1/cache/clean")] = (200, {"removed": 0, "freed_bytes": 0,
                                                                         "skipped": [{"key": "index/y", "reason": "used since the preview"}]})
        self.log.clear()
        status, done = self.orc.clean({"plan_id": merged["id"]})
        self.assertEqual((status, done["removed"], done["freed_bytes"], done["skipped_count"]), (200, 1, 9, 1))
        self.assertEqual(self.log[0], ("audit.start", "cache"))           # audited BEFORE any owner removes anything
        self.assertEqual(self.log[-1], ("audit.finish", 200, 1))
        self.assertEqual(self.orc.clean({"plan_id": "nope"})[0], 400)

    def test_settings_validation_error_is_relayed(self):
        self.answers[("PUT", "http://mi", "/v1/cache/settings")] = (400, {"error": "mode must be on, dry-run or off"})
        status, out = self.orc.settings({"mode": "x"})
        self.assertEqual(status, 400)
        self.assertIn("media-inspector", out["error"])

    def test_results_route_by_owner_and_need_delete(self):
        self.answers[("GET", "http://mb", "/v1/cache/results")] = (200, {"items": [{"kind": "align", "id": "k" * 64, "bytes": 3,
                                                                                    "sources_gone": True}]})
        self.answers[("GET", "http://pq", "/v1/cache/results")] = (200, {"items": [{"kind": "pq", "id": "1-a", "bytes": 5,
                                                                                    "sources_gone": False, "some_gone": True}]})
        listing = self.orc.results(False)
        self.assertEqual(listing["eligible"], ["media-batch|align:" + "k" * 64])
        joined = {i["kind"] + ":" + i["id"] for i in listing["items"]}
        self.assertIn(listing["eligible"][0], joined)                     # the UI's kind:id is the ref
        self.assertEqual(self.orc.clean_results({"ids": listing["eligible"], "confirmation": "no"})[0], 400)
        self.answers[("POST", "http://mb", "/v1/cache/results/clean")] = (200, {"removed": 1, "freed_bytes": 3, "skipped": []})
        status, out = self.orc.clean_results({"ids": listing["eligible"], "confirmation": "DELETE"})
        self.assertEqual((status, out["removed"]), (200, 1))
        self.assertIn(("audit.start", "cache-results"), self.log)

    def test_owner_list_validation(self):
        self.assertEqual(len(owners_from_env(None)), 3)
        with self.assertRaises(ValueError):
            owners_from_env('[{"name": "x"}]')


if __name__ == "__main__":
    unittest.main()
