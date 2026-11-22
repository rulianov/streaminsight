"""Cycle 21 W3: the Inspector's play start/resume gate (PlayGate in app.js), run in Node without a browser.

Sequences of design section 4.2: canplay before the handler existed, canplay with 0.3 s buffered then
canplaythrough, a stall mid-play, the proxy completing during the wait, and the 3 s watchdog.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

APP = Path(__file__).resolve().parents[2] / "src" / "streamscope" / "static" / "app.js"

HARNESS = r"""
%s
const out = {};
const side = (readyState, bufferedAhead, extra = {}) => ({readyState, seeking: false, bufferedAhead, remaining: 20, ...extra});
function run(steps) {
  // steps: [[t_ms, sides]] -> first time the gate says play (null if never)
  const gate = PlayGate.create();
  for (const [t, sides] of steps) if (PlayGate.decide(gate, sides, t).play) return t;
  return null;
}
// 1. canplay fired during the seek, before playVideo attached its handler: the first check after the seek
//    (readyState 3, 0.8 s buffered) must start playback immediately; 0.15 waited for a canplay that never came.
out.canplayBeforeHandler = run([[0, [side(3, 0.8)]]]);
// 2. canplay with only 0.3 s buffered, then more data arrives (progress / canplaythrough -> readyState 4).
out.canplayThenThrough = run([[0, [side(3, 0.3)]], [200, [side(3, 0.5)]], [400, [side(4, 0.6)]]]);
out.bufferedEnough = run([[0, [side(3, 0.3)]], [300, [side(3, 0.76)]]]);
// 3. stall mid-play: readyState drops to 2 (waiting), then recovers.
out.stallWaits = run([[0, [side(2, 0.0)]], [500, [side(2, 0.1)]]]);
out.stallRecovers = run([[0, [side(2, 0.0)]], [500, [side(3, 0.2)]], [900, [side(3, 0.9)]]]);
// 4. proxy completes while waiting: the element is still seeking / loading, then data arrives.
out.proxyCompletes = run([[0, [side(0, 0, {seeking: true})]], [800, [side(1, 0, {seeking: true})]], [1600, [side(4, 2)]]]);
// 5. watchdog: data trickles at readyState 3 but never reaches 0.75 s; play after 3 s.
out.watchdog = run([[0, [side(3, 0.2)]], [1000, [side(3, 0.3)]], [2999, [side(3, 0.4)]], [3001, [side(3, 0.4)]]]);
// the watchdog restarts when the element falls back below readyState 3
out.watchdogReset = run([[0, [side(3, 0.2)]], [2000, [side(2, 0.2)]], [3500, [side(3, 0.2)]], [6000, [side(3, 0.2)]], [6600, [side(3, 0.2)]]]);
// 6. A+B: both sides must be ready; near the end of the file less than 0.75 s is enough.
out.pairWaitsForB = run([[0, [side(4, 2), side(3, 0.2)]], [100, [side(4, 2), side(3, 0.9)]]]);
out.endOfFile = run([[0, [side(3, 0.4, {remaining: 0.42})]]]);
const decision = PlayGate.decide(PlayGate.create(), [side(3, 0.4)], 0);
out.message = [decision.reason, decision.have, decision.need];
console.log(JSON.stringify(out));
"""


@unittest.skipUnless(shutil.which("node"), "Node.js is required")
class PlayGateTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        source = APP.read_text()
        match = re.search(r"/\* PlayGate:start \*/(.*?)/\* PlayGate:end \*/", source, re.S)
        assert match, "PlayGate markers missing in app.js"
        result = subprocess.run(["node", "-e", HARNESS % match.group(1)], capture_output=True, text=True,
                                check=True)
        cls.out = json.loads(result.stdout)

    def test_sequences(self):
        out = self.out
        self.assertEqual(out["canplayBeforeHandler"], 0)
        self.assertEqual(out["canplayThenThrough"], 400)
        self.assertEqual(out["bufferedEnough"], 300)
        self.assertIsNone(out["stallWaits"])
        self.assertEqual(out["stallRecovers"], 900)
        self.assertEqual(out["proxyCompletes"], 1600)
        self.assertEqual(out["watchdog"], 3001)
        self.assertEqual(out["watchdogReset"], 6600)
        self.assertEqual(out["pairWaitsForB"], 100)
        self.assertEqual(out["endOfFile"], 0)
        self.assertEqual(out["message"], ["buffering", 0.4, 0.75])

    def test_play_video_asks_the_gate_on_every_data_event_and_frame(self):
        source = APP.read_text()
        body = source[source.index("  async playVideo() {"):source.index("  async playFrames() {")]
        self.assertIn("oncanplay = video[side].oncanplaythrough = video[side].onprogress = video[side].onloadeddata = resume",
                      body)
        self.assertIn("if (master.paused && !master.ended) resume();", body)  # single source: rAF loop
        self.assertIn("PlayGate.decide(", body)
        self.assertIn("> 1500", body)  # A+B re-sync only after 1.5 s without a pair

    def test_image_select_removed(self):
        html = (APP.parent / "index.html").read_text()
        self.assertNotIn('id="fmt"', html)
        self.assertNotIn("#fmt", APP.read_text())
        self.assertIn('<option value="0" selected>Original</option>', html)


if __name__ == "__main__":
    unittest.main()
