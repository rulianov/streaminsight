"""Cycle 28 W1: replay test of the PQ time estimate (PqEta in app.js), run in Node without a browser.

Series of (time, job doc) polled every 2 s are generated here from the recorded shape of real jobs
(docs/design/cycle28-pq-eta.md section 2): the pipeline progress weights of pq.py (signatures .00-.40, align .40-.45,
scoring .45-1.0 in steps of 25 pairs), a scoring speed that drifts a few percent and a 30 s tail after the last pair.
Every series is replayed twice: as an OLD service (progress/started only) and as a NEW one (stage, stage_started,
frames_done, frames_total, attempt, eta_hint).

Pass: no number before 60 s of Scoring; the true remaining time is inside the shown range for >= 80 % of the
samples; the middle value is within 25 % of the truth after 10 % of the pairs. The legacy pqEta (copied below, as
it was before cycle 28) must FAIL the same criteria on the 4k job.
"""
from __future__ import annotations

import json
import math
import random
import re
import shutil
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "src" / "streamscope" / "static" / "app.js"

LEGACY = r"""
function legacyEta(job, now) {
  if (!job.started) return null;
  const elapsed = now - job.started;
  if (elapsed < 120 || job.progress <= 0.05) return null;
  return (elapsed / job.progress) * (1 - job.progress);
}
"""

HARNESS = r"""
const pqDur = (s) => (s == null || !isFinite(s) ? '—' : s < 60 ? 'less than a minute' : s < 3600 ? `${Math.round(s / 60)} min`
  : `${Math.floor(s / 3600)} h ${Math.round((s %% 3600) / 60)} min`);
%s
%s
const fixtures = JSON.parse(require('fs').readFileSync(0, 'utf8'));
const out = {};
for (const fx of fixtures) {
  for (const mode of ['old', 'new']) {
    const st = PqEta.create();
    const r = {n: 0, shown: 0, inRange: 0, midChecked: 0, midOk: 0, early: 0, legacyShown: 0, legacyIn: 0, legacyMidOk: 0,
      legacyMidChecked: 0, texts: [], afterRestart: null};
    for (const p of fx.polls) {
      const job = Object.assign({}, p.job);
      if (mode === 'old') for (const k of ['stage', 'stage_started', 'frames_done', 'frames_total', 'attempt', 'eta_hint']) delete job[k];
      PqEta.observe(st, job, p.t);
      const e = PqEta.estimate(st, job, p.t);
      const text = PqEta.text(e);
      if (p.sample && p.t %% 300 < 2) r.texts.push([Math.round(p.t), text]);
      if (p.afterRestart && r.afterRestart === null && p.t >= p.afterRestart) r.afterRestart = text;
      if (e.ready && p.scoredFor < 60 && fx.name !== 'restart') r.early++;
      if (!p.final) continue;            // only the last attempt has a true finish
      r.n++;
      const actual = fx.end - p.t, pairsDone = p.pairsDone;
      if (e.ready) {
        r.shown++;
        if (actual >= e.low && actual <= e.high) r.inRange++;
        if (pairsDone >= 0.1 && actual > 120) { r.midChecked++; if (Math.abs(e.mid - actual) <= 0.25 * actual) r.midOk++; }
      }
      const old = legacyEta(job, p.t);
      if (old != null) {
        r.legacyShown++;
        if (Math.abs(old - actual) <= 0.1 * actual) r.legacyIn++;      // generous: within 10 %%
        if (pairsDone >= 0.1 && actual > 120) { r.legacyMidChecked++; if (Math.abs(old - actual) <= 0.25 * actual) r.legacyMidOk++; }
      }
    }
    out[fx.name + ':' + mode] = r;
  }
}
console.log(JSON.stringify(out));
"""


def series(name, *, sig_s, fps, pairs, cache_hit=False, drift=0.08, seed=1, started=1000.0, attempts=1,
           crash_at=None, prior=None):
    """One recorded-like job: list of polls every 2 s with the truth (end time) attached."""
    rng = random.Random(seed)
    polls = []
    t = 0.0
    attempt = 0
    end_abs = None
    while attempt < attempts:
        attempt += 1
        final = attempt == attempts
        t0 = t
        sig = 3.0 if cache_hit else sig_s
        score0 = t0 + sig + (0 if cache_hit else 2)
        scoring_s = pairs / fps
        phase = rng.uniform(0, 6)
        done_f = lambda tt: max(0.0, fps * (tt - score0) + drift * fps * 900 * (math.sin((tt - score0) / 900 + phase) - math.sin(phase)))
        x = 0.0
        while done_f(score0 + x) < pairs:               # the real time of the last pair, drift included
            x += 0.5
        end = score0 + x + 30                           # 30 s libvmaf flush + result
        stop = end if final else (score0 + crash_at)
        tt = t0
        while tt <= stop:
            el = tt - t0
            if tt < score0:
                if cache_hit:
                    prog, stage, fd, ft = 0.0 if el < 1 else 0.4, 'signatures_output', 0, pairs
                    if tt >= t0 + sig:
                        prog, stage = 0.45, 'align'
                else:
                    f = min(1.0, el / sig)
                    prog = round(0.4 * f if f < 0.97 else 0.4, 4)
                    stage = 'signatures_reference' if prog < 0.25 else 'signatures_output'
                    if f >= 0.97:
                        stage = 'align'
                    fd, ft = int(pairs * min(1, f)), pairs
                sstart = t0
            else:
                fd = int(max(0, min(pairs, done_f(tt))) // 25 * 25)
                if fd >= pairs:
                    fd = pairs
                prog = round(0.45 + 0.55 * fd / pairs, 4)
                stage = 'score' if fd < pairs else 'finalize'
                ft, sstart = pairs, score0
            job = {"id": "j", "status": "running", "started": started + t0, "progress": min(prog, 0.9999),
                   "stage": stage, "stage_started": started + sstart, "frames_done": fd, "frames_total": ft, "attempt": attempt}
            if prior:
                job["eta_hint"] = {"samples": 7, "s_per_frame": prior, "pre_s": 150, "tail_s": 30}
            polls.append({"t": started + tt, "job": job, "final": final,
                          "pairsDone": fd / pairs if tt >= score0 else 0, "scoredFor": max(0, tt - score0),
                          "sample": True, "afterRestart": (started + t0 + 1) if attempt > 1 else None})
            tt += 2
        t = stop + 5                                   # re-queue gap
        end_abs = started + end
    return {"name": name, "polls": polls, "end": end_abs}


def fixtures():
    return [
        # cluster job 1795588757-55bd9e40: 4k extended, 6190 pairs, 1.35 pictures/s, scoring from ~2.5 min (doc section 2)
        series("studio4k", sig_s=150, fps=1.35, pairs=6190, seed=3),
        # the same with the history prior that the service would publish (0.74 s/picture, a bit off)
        series("studio4k_prior", sig_s=150, fps=1.35, pairs=6190, seed=4, prior=0.80),
        # reported curve 0.46 -> 0.60 over ~2 h: about 0.22 pictures/s
        series("studio_slow", sig_s=180, fps=0.22, pairs=6190, seed=5, drift=0.05),
        series("cachehit", sig_s=0, fps=6.0, pairs=3000, cache_hit=True, seed=6),
        series("hd", sig_s=100, fps=8.0, pairs=6190, seed=7),
        # a worker killed at progress ~0.6, re-queued: progress and started reset, attempt 2
        series("restart", sig_s=150, fps=1.35, pairs=6190, seed=8, attempts=2, crash_at=1450),
    ]


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class EtaReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = APP.read_text()
        match = re.search(r"/\* PqEta:start \*/(.*?)/\* PqEta:end \*/", source, re.S)
        assert match, "PqEta markers missing in app.js"
        code = HARNESS % (match.group(1), LEGACY)
        result = subprocess.run(["node", "-e", code], input=json.dumps(fixtures()), capture_output=True, text=True, check=True)
        cls.out = json.loads(result.stdout)

    def test_range_contains_the_truth(self):
        for key, r in self.out.items():
            with self.subTest(key):
                self.assertGreater(r["shown"], 100, r)
                self.assertGreaterEqual(r["inRange"] / r["shown"], 0.80, r)

    def test_middle_within_25_percent_after_10_percent_of_pairs(self):
        for key, r in self.out.items():
            with self.subTest(key):
                self.assertGreater(r["midChecked"], 50, r)
                self.assertGreaterEqual(r["midOk"] / r["midChecked"], 0.95, r)

    def test_no_number_before_60_s_of_scoring(self):
        for key, r in self.out.items():
            with self.subTest(key):
                self.assertEqual(r["early"], 0, key)

    def test_legacy_pqeta_fails_the_same_criteria(self):
        for key in ("studio4k:old", "studio4k:new", "studio_slow:old"):
            r = self.out[key]
            with self.subTest(key):
                self.assertGreater(r["legacyShown"], 100)
                self.assertLess(r["legacyIn"] / r["legacyShown"], 0.80, r)
                self.assertLess(r["legacyMidOk"] / r["legacyMidChecked"], 0.5, r)

    def test_restart_resets_and_shows_attempt(self):
        new, old = self.out["restart:new"], self.out["restart:old"]
        self.assertIn("attempt 2 of 3", new["afterRestart"])
        self.assertIn("estimating", new["afterRestart"])
        self.assertIn("estimating", old["afterRestart"])      # old service: samples dropped on progress/started reset
        self.assertNotIn("attempt", old["afterRestart"])

    def test_card_text(self):
        texts = dict((t, s) for t, s in self.out["studio4k:new"]["texts"])
        shown = [s for s in texts.values() if s.startswith("about")]
        self.assertTrue(shown)
        self.assertTrue(all(re.match(r"about (\d+-\d+ min|\d+ min|[\d.]+-[\d.]+ h|\d+ h \d+ min|less than a minute) left · running ", s)
                            for s in shown), shown)
        self.assertTrue(any("estimating time left…" in s for s in texts.values()))

    def test_app_uses_the_estimator(self):
        source = APP.read_text()
        self.assertNotIn("function pqEta(", source)
        self.assertIn("PqEta.observe(", source)
        self.assertIn("PqEta.estimate(", source)


if __name__ == "__main__":
    unittest.main()
