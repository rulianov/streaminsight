"""g15_check.evaluate: pass / fail rules of gate G15."""
from __future__ import annotations

import unittest

from tests.cycle13.g15_check import MIB, evaluate, p95


class EvaluateTests(unittest.TestCase):
    SIZE = {"cpu_m": 255, "request": 244 * MIB, "limit": 756 * MIB}

    def test_a_good_fit_passes(self):
        data = {"a": {"cpu_m": [240, 250, 260] * 10, "ws": [int(235 * MIB), int(245 * MIB), int(250 * MIB)] * 10}}
        (source, passed, detail), = evaluate(data, {"a": self.SIZE})
        self.assertTrue(passed, detail)

    def test_wasteful_request_fails(self):
        data = {"a": {"cpu_m": [250] * 10, "ws": [100 * MIB] * 10}}
        self.assertFalse(evaluate(data, {"a": self.SIZE})[0][1])

    def test_peak_above_70_percent_of_the_limit_fails(self):
        data = {"a": {"cpu_m": [250] * 20, "ws": [240 * MIB] * 19 + [600 * MIB]}}
        self.assertFalse(evaluate(data, {"a": self.SIZE})[0][1])

    def test_cpu_off_by_more_than_20_percent_fails(self):
        data = {"a": {"cpu_m": [100] * 10, "ws": [244 * MIB] * 10}}
        self.assertFalse(evaluate(data, {"a": self.SIZE})[0][1])

    def test_missing_data_fails_and_p95(self):
        self.assertFalse(evaluate({"a": {"cpu_m": [], "ws": []}}, {"a": self.SIZE})[0][1])
        self.assertFalse(evaluate({"a": {"cpu_m": [1], "ws": [1]}}, {})[0][1])
        self.assertEqual(p95(list(range(101))), 95)


if __name__ == "__main__":
    unittest.main()
