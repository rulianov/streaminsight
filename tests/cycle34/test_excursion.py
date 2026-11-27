"""Cycle 34: a short, weakly supported lag excursion that returns to the same lag must not become a false repeat/drop.

Root cause and design: docs/design/cycle34-pq-sync-rootcause.md. Run: PYTHONPATH=src python -m unittest tests.cycle34.test_excursion
"""
import sys
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from streamscope import framealign as fa  # noqa: E402

FIXTURE = Path(__file__).parent / "fixtures" / "horizon_v5_sig_crop.npz"


def _matrix(excursion_cost_a: float, n_exc: int = 11):
    """Lag A before and after, lag B on the excursion. B costs 1.0 on its own pictures."""
    n = 100 + n_exc + 100
    cost = np.ones((n, 2))
    cost[:, 0] = 0.3
    cost[:, 1] = 3.0
    cost[100:100 + n_exc, 1] = 1.0
    cost[100:100 + n_exc, 0] = excursion_cost_a
    path = np.array([0] * 100 + [1] * n_exc + [0] * 100)
    return path, cost, np.ones_like(cost, dtype=bool)


class PruneExcursion(unittest.TestCase):
    def test_weak_excursion_merged(self):
        path, cost, valid = _matrix(1.4)
        out = fa._prune_weak_switches(path, cost, valid, set(), max_excursion=120)
        self.assertTrue((out == 0).all())

    def test_old_behaviour_kept_without_limit(self):
        path, cost, valid = _matrix(1.4)
        out = fa._prune_weak_switches(path, cost, valid, set(), max_excursion=0)
        self.assertTrue((out[100:111] == 1).all())

    def test_strong_excursion_kept(self):
        path, cost, valid = _matrix(20.0)
        out = fa._prune_weak_switches(path, cost, valid, set(), max_excursion=120)
        self.assertTrue((out[100:111] == 1).all())

    def test_long_segment_not_an_excursion(self):
        path, cost, valid = _matrix(1.4, n_exc=200)
        out = fa._prune_weak_switches(path, cost, valid, set(), max_excursion=120)
        # longer than the limit: judged with WEAK_RATIO (1.4 / 1.0 > 1.3), so the segment stays
        self.assertTrue((out[100:300] == 1).all())


@unittest.skipUnless(FIXTURE.exists(), "Studio Title v5 signature fixture not present")
class HorizonV5(unittest.TestCase):
    """Real data: 30p doubled to 59.94p, fine detail, heavy encode. The true lag is constant (reference - output)."""

    @classmethod
    def setUpClass(cls):
        d = np.load(FIXTURE)
        cls.ref = fa.Signatures.from_frames(d["ref_frames"], fa.SIG_W, fa.SIG_H, d["ref_pts"], name="ref")
        cls.out = fa.Signatures.from_frames(d["out_frames"], fa.SIG_W, fa.SIG_H, d["out_pts"], name="out")

    def test_single_segment_no_events(self):
        found = fa.align(self.ref, self.out)
        lags = {s["lag"] for s in found.segments}
        self.assertEqual(len(found.segments), 1, found.segments)
        self.assertEqual(len(lags), 1)
        self.assertEqual(list(found.events), [])


if __name__ == "__main__":
    unittest.main()
