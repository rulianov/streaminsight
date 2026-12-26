"""Availability method 2 against an older metrics-service (2.1.0 sends no `ses`); no database needed."""
from __future__ import annotations

import unittest
from concurrent.futures import ThreadPoolExecutor
from types import SimpleNamespace

from report_service.service import ClusterReportService
from report_service.upstream import Upstreams


def upstreams(doc: dict) -> Upstreams:
    up = object.__new__(Upstreams)
    up.cfg = SimpleNamespace(page_size=1)
    up.pool = ThreadPoolExecutor(1)
    up.metrics = SimpleNamespace(get=lambda _path, sources, **_kw: doc[sources])
    return up


class OlderMetricsService(unittest.TestCase):
    def test_states_tell_whether_pieces_were_sent(self):
        new = {"a": {"intervals": {"a": [[0, 9, "up", ""]]}, "ses": {"a": [[1, 2, 64]]}}, "b": {"intervals": {}, "ses": {}}}
        old = {"a": {"intervals": {"a": [[0, 9, "up", ""]]}}, "b": new["b"]}
        self.assertEqual(upstreams(new).states(["a", "b"], 0, 9)["ses"], {"a": [[1, 2, 64]]})
        self.assertIsNone(upstreams(old).states(["a", "b"], 0, 9)["ses"])

    def test_without_pieces_only_signal_loss_counts_and_a_note_says_so(self):
        service = object.__new__(ClusterReportService)
        states = {"intervals": {"a": [[0.0, 100.0, "up", ""], [100.0, 160.0, "no_signal", ""]]}, "ses": None,
                  "coverage": {}, "last_sample": {}}
        service.up = SimpleNamespace(states=lambda *_a: states)
        notes: list[str] = []
        out = service._load_method2(["a"], {"a": {}}, {}, {}, 0.0, 160.0, 160.0, notes)
        self.assertEqual(out["ses"]["a"], [[0.0, 100.0, 0], [100.0, 160.0, 1]])
        self.assertIsNone(out["ses_exact_from"])
        self.assertIn("signal loss only", notes[0])


if __name__ == "__main__":
    unittest.main()
