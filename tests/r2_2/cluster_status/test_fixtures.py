"""Kubernetes composition (health-service) gives the contract's `channel` for the fixture items that travel as a probe state in KV SOURCE_STATE."""
from __future__ import annotations

import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.append(str(ROOT / "services" / "health-service" / "src"))

from health_service.selection import SourceFeed, channel, compose  # noqa: E402

CASES = json.loads((ROOT / "tests" / "r2_2" / "fixtures" / "channel.json").read_text(encoding="utf-8"))
CR = {"metadata": {"name": "a", "annotations": {"streaminsight.io/record": "probe", "streaminsight.io/engine": "probe"}},
      "spec": {"sourceId": "a", "url": "srt://192.0.2.1:9000"}}


class Fixtures(unittest.TestCase):
    def test_composed_probe_rows_give_the_contract_channel(self):
        for case in CASES:
            with self.subTest(case["name"]):
                now, item = case["now"], case["item"]
                feed = SourceFeed(clock=lambda: now)
                feed.on_state("a", {**item, "engine_hint": "probe", "active": True, "published_at": now,
                                    "channel": {"state": "stale value of the producer"}})
                cr = {**CR, "spec": {**CR["spec"], "enabled": item["enabled"]}}
                row = compose([cr], feed, now)[0]
                self.assertEqual(row["public"].get("service"), item.get("service") if item["enabled"] else None)
                self.assertEqual(channel(row["kind"], row["public"], now), case["channel"])
                self.assertEqual(channel(row["kind"], row["full"], now), case["channel"])


if __name__ == "__main__":
    unittest.main()
