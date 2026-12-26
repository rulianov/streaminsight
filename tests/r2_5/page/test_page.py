"""2.5.0 page: Simple and Expert view, the 24 h history bar and the wall. ui/simple.js runs with node and stubs."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[3] / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
APP = (STATIC / "app.js").read_text()


def node(expr: str, setup: str = ""):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    files = "".join((STATIC / "ui" / name).read_text() for name in ("status.js", "simple.js"))
    script = f"""{files}
const X = siSimple;
const store = (value) => ({{ getItem: () => value, setItem: (k, v) => {{ value = v; }} }});
const answer = (status, body) => async () => ({{ ok: status < 300, status, json: async () => body }});
(async () => {{ {setup}
process.stdout.write(JSON.stringify({expr})); }})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def j(value):
    return json.dumps(value)


DAY = 86400
NOW = 1_800_000_000
START = NOW - DAY
ROWS = [[START, NOW - 300, "ok", None], [NOW - 300, NOW - 60, "down", "NO_AUDIO"], [NOW - 60, None, "ok", None]]


class Mode(unittest.TestCase):
    def test_simple_without_a_saved_choice_and_expert_is_remembered(self):
        self.assertEqual(node("[X.readMode(store(null)), X.readMode(store('expert')), X.readMode(store('nonsense'))]"),
                         ["simple", "expert", "simple"])
        self.assertEqual(node("(X.setMode('expert', s), [X.mode(), X.readMode(s), X.simple()])", "const s = store(null);"),
                         ["expert", "expert", False])

    def test_blocked_storage(self):
        bad = "const s = { getItem() { throw new Error('blocked'); }, setItem() { throw new Error('blocked'); } };"
        self.assertEqual(node("[X.readMode(s), X.setMode('expert', s)]", bad), ["simple", "expert"])


class History(unittest.TestCase):
    def parse(self, data):
        return node(f"(() => {{ const h = X.parseHistory({j(data)}, {NOW}); return h && [...h.channels]; }})()")

    def test_the_shapes_that_are_read(self):
        clipped = [["a", [[START, NOW - 300, "ok", ""], [NOW - 300, NOW - 60, "down", "NO_AUDIO"], [NOW - 60, NOW, "ok", ""]]]]
        for data in ({"v": 1, "since": START, "until": NOW, "channels": {"a": ROWS}}, {"a": ROWS},
                     {"history": {"a": ROWS}}, {"channels": [{"id": "a", "intervals": ROWS}]},
                     {"channels": [{"stream_id": "a", "history": [dict(zip(("start", "end", "state", "cause"), r)) for r in ROWS]}]}):
            self.assertEqual(self.parse(data), clipped, data)

    def test_rubbish_is_dropped_and_an_unknown_state_is_never_ok(self):
        rows = [["x", 1, "ok"], [NOW - 10, NOW, "brilliant"], [START - 999, START - 1, "down"], None, 7]
        self.assertEqual(self.parse({"channels": {"a": rows}}), [["a", [[NOW - 10, NOW, "unknown", ""]]]])
        self.assertIsNone(self.parse(None))
        self.assertIsNone(self.parse([1, 2]))
        self.assertEqual(self.parse({"error": "no"}), [])

    def test_bar_and_words(self):
        html = node(f"X.barHtml(X.parseHistory({j({'channels': {'a': ROWS}})}, {NOW}), 'a')")
        self.assertIn('aria-label="Last 24 hours: Down 4 min (no sound)"', html)
        self.assertIn('class="h-down"', html)
        self.assertEqual(node(f"X.barHtml(X.parseHistory({{}}, {NOW}), 'a')"), "")

    def test_time_without_data_is_not_called_uninterrupted(self):
        self.assertEqual(node(f"X.summary([], {START}, {NOW})"), "No history yet")
        self.assertEqual(node(f"X.summary([[{NOW - 3600}, {NOW}, 'ok', '']], {START}, {NOW})"),
                         "No interruption; only 1 h 0 min measured")
        self.assertEqual(node(f"X.summary([[{START}, {NOW}, 'ok', '']], {START}, {NOW})"), "No interruption")

    def test_a_server_without_the_address(self):
        self.assertEqual(node("[await X.loadHistory(1000, answer(404, {}), () => 1e9), X.history()]"), [False, None])

    def test_a_passing_failure_keeps_what_was_known_and_404_removes_it(self):
        setup = f"""const ok = answer(200, {j({'channels': {'a': ROWS}})});
const a = await X.loadHistory({NOW}, ok, () => 1e9), tooSoon = await X.loadHistory({NOW}, ok, () => 1e9 + 5000);
const b = await X.loadHistory({NOW}, async () => {{ throw new Error('offline'); }}, () => 2e9), kept = !!X.history();
const c = await X.loadHistory({NOW}, answer(404, {{}}), () => 3e9);"""
        self.assertEqual(node("[a, tooSoon, b, kept, c, X.history()]", setup), [True, False, False, True, True, None])


class Wall(unittest.TestCase):
    def test_healthy_pictures_every_30_s_and_faulty_every_5_s(self):
        every = lambda relaxed, state, has=True: f"X.pictureEvery({j({'relaxed': relaxed, 'state': state, 'hasPicture': has})}, 4000)"
        cases = [every(True, "ok"), every(True, "down"), every(True, "degraded"), every(True, "ok", False), every(False, "ok")]
        self.assertEqual(node(f"[{', '.join(cases)}]"), [30000, 5000, 5000, 4000, 4000])

    def test_only_a_new_fault_counts(self):
        setup = """const c = (id, state) => ({ s: { id }, model: { state } });
const first = X.newFaults(null, [c('a', 'down'), c('b', 'ok')]);
const same = X.newFaults(first.seen, [c('a', 'degraded'), c('b', 'ok')]);
const more = X.newFaults(same.seen, [c('a', 'ok'), c('b', 'down')]);"""
        self.assertEqual(node("[first.fresh, same.fresh, more.fresh]", setup), [[], [], ["b"]])

    def test_tile_has_name_word_and_picture_and_no_buttons(self):
        item = {"s": {"id": "a", "name": "<News>", "thumbnail": {"eligible": True}},
                "model": {"state": "down", "sentence": "No sound", "since": None, "recovering": False}}
        html = node(f"X.tileHtml({j(item)}, 'blob:x')")
        for needle in ("&lt;News&gt;", "Down", "No sound.", 'data-thumb="a"', "Last picture received"):
            self.assertIn(needle, html)
        self.assertNotIn("<button", html)
        self.assertNotIn("<a ", html)

    def test_summary_and_columns(self):
        self.assertEqual(node("[1, 4, 9, 16, 25, 100].map(X.wallColumns)"), [1, 2, 3, 4, 5, 0])
        self.assertEqual(node("[X.wallSummary([], 0), X.wallSummary([{model: {state: 'not_monitored'}}], 2)]"),
                         ["No channel is switched on", "No channel is monitored right now · 2 switched off, not shown"])


class Page(unittest.TestCase):
    def test_loaded_before_app_js_with_the_controls(self):
        self.assertLess(INDEX.index('src="/ui/simple.js"'), INDEX.index('src="/app.js"'))
        for needle in ('data-ui-mode="simple"', 'data-ui-mode="expert"', 'id="wall-open"', '<dialog id="wall"', 'id="wall-close"'):
            self.assertIn(needle, INDEX)

    def test_links_still_open_their_page_and_the_wall_has_one(self):
        body = APP[APP.index("function openFromHash()"):]
        self.assertIn("if (view === 'wall') return siSimple.openWall();", body)
        for view in ("alarms", "scte35", "analysis", "inspector", "quality", "health", "notifications", "admin", "reports"):
            self.assertIn(f"'{view}'", body)

    def test_the_simple_card_keeps_the_actions(self):
        card = APP[APP.index("function simpleCard("):APP.index("// Time of day for today")]
        for needle in ('data-act="details"', 'data-act="enable"', "careButtons(", "captureButtons(", "siSimple.barHtml("):
            self.assertIn(needle, card)
        for action in ("edit", "capture", "disable", "delete", "graph", "history"):
            self.assertIn(f'data-detail-action="{action}', APP.replace("${s.recording ? 'stop' : 'capture'}", "capture"))


if __name__ == "__main__":
    unittest.main()
