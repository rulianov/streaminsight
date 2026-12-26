"""2.2.0 page: channel status, episodes, help (ui/*.js run with node against the contract fixtures) and the silent-audio fix."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from streamscope import audio

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
FIXTURES = ROOT / "tests/r2_2/fixtures"
APP = (STATIC / "app.js").read_text()
INDEX = (STATIC / "index.html").read_text()
CHANNELS = {row["name"]: row for row in json.loads((FIXTURES / "channel.json").read_text())}
EPISODES = json.loads((FIXTURES / "episodes.json").read_text())


def node(expr: str, setup: str = ""):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    catalog = (STATIC / "ui/alarm-catalog.json").read_text()
    files = "".join((STATIC / "ui" / name).read_text() for name in ("status.js", "help.js", "episodes.js"))
    script = (f"{files}\nconst S = siStatus, E = siEpisodes;\nS.setCatalog({catalog});\n{setup}\n"
              f"process.stdout.write(JSON.stringify({expr}));\n")
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def card(name: str, item: dict | None = None) -> str:
    item = item or {**CHANNELS[name]["item"], "channel": CHANNELS[name]["channel"]}
    return node(f"S.block(S.channelOf({json.dumps(item)}), {json.dumps(item)}, {{fmtSince: (t) => 'T' + t}})")


class Status(unittest.TestCase):
    def test_every_fixture_has_a_word_a_mark_and_a_sentence(self):
        for name, row in CHANNELS.items():
            with self.subTest(name):
                item = {**row["item"], "channel": row["channel"]}
                state = node(f"S.channelOf({json.dumps(item)}).state")
                self.assertEqual(state, row["channel"]["state"])
                badge = node(f"S.badge({json.dumps(state)})")
                self.assertRegex(badge, r'<i aria-hidden="true">.</i> (OK|Degraded|Down|Not monitored)')
                self.assertIn(row["channel"]["sentence"].rstrip("."), card(name))

    def test_missing_sound_says_viewers_first_step_and_whom_to_tell(self):
        html = card("down_no_sound")
        for text in ("No sound, or one language is missing.", "Check the source that feeds the encoder.", "Encoder team",
                     "(since T", 'data-explain="PID_ERROR" data-variant="audio"', "draft text"):
            self.assertIn(text, html)

    def test_the_variant_follows_the_causes(self):
        def variant(causes, tracks=None):
            return node(f"S.variantOf({{code: 'PID_ERROR', causes: {json.dumps(causes)}}}, {json.dumps({'service': {'tracks': tracks}})})")
        self.assertEqual(variant(["NO_VIDEO"]), "video")
        self.assertEqual(variant(["NO_AUDIO"]), "audio")
        self.assertEqual(variant(["NO_VIDEO", "NO_AUDIO"]), "")
        self.assertEqual(variant(["PARTIAL"], {"video": [0, 1], "audio": [1, 2]}), "audio")
        self.assertEqual(variant(["PARTIAL"]), "")

    def test_ok_has_no_advice_and_technical_is_counted(self):
        html = card("ok")
        self.assertNotIn("ch-advice", html)
        self.assertIn("+1 technical", html)

    def test_without_channel_the_page_derives_a_status(self):
        def of(s, page=None):
            return node(f"S.channelOf({json.dumps(s)}, {json.dumps(page or {})})")
        self.assertEqual(of({"status": "running"})["state"], "ok")
        self.assertEqual(of({"status": "running"}, {"signalLoss": True})["state"], "down")
        self.assertEqual(of({"status": "failed"})["state"], "down")
        self.assertEqual(of({"status": "running"}, {"problems": ["3 TS packets lost/s"]})["state"], "degraded")
        self.assertEqual(of({"status": "disabled", "channel": {"state": "ok"}})["state"], "not_monitored")
        self.assertEqual(of({"status": "unresponsive"})["state"], "not_monitored")

    def test_the_counter_is_down_plus_degraded(self):
        models = [{"state": s} for s in ("ok", "down", "degraded", "not_monitored", "down")]
        self.assertEqual(node(f"S.counts({json.dumps(models)}).bad"), 3)
        self.assertNotIn("p1_last_hour", APP)

    def test_unknown_code_is_shown_as_it_is_and_text_is_escaped(self):
        self.assertEqual(node("S.nameHtml('NEW_CODE')"), '<span class="alarm-name">NEW_CODE</span>')
        self.assertIn('<small class="code">CC_ERROR</small>', node("S.nameHtml('CC_ERROR')"))
        item = {"status": "running", "channel": {"state": "degraded", "sentence": "<img src=x>"}}
        self.assertNotIn("<img", card("", item))

    def test_without_the_catalogue_the_sentence_is_still_shown(self):
        item = {**CHANNELS["down_no_sound"]["item"], "channel": CHANNELS["down_no_sound"]["channel"]}
        html = node(f"S.block(S.channelOf({json.dumps(item)}), {{}}, {{}})", "S.setCatalog(null);")
        self.assertIn("No sound", html)
        self.assertNotIn("ch-advice", html)


class Episodes(unittest.TestCase):
    def test_durations(self):
        cases = {"9 days": (True, 800000), "constant": (True, 518400), "going": (True, 90), "ended": (False, 600)}
        got = {k: node(f"E.durationText({{active: {str(a).lower()}, duration_s: {d}}})") for k, (a, d) in cases.items()}
        self.assertEqual(got, {"9 days": "7 days or more, still going", "constant": "constant for 6 days",
                               "going": "90 s, still going", "ended": "10 min"})

    def test_rows_are_in_the_server_order(self):
        rows = [{"class": c, "active": a, "start": t, "code": f"{c[0]}{int(a)}{t}", "stream_id": "a"}
                for c, a, t in (("technical", True, 9), ("viewer", False, 8), ("monitor", True, 7), ("viewer", True, 1), ("viewer", True, 5))]
        got = node(f"E.visible({json.dumps(rows)}, {{showTechnical: true}}).map((r) => r.code)")
        self.assertEqual(got, ["v15", "v11", "v08", "m17", "t19"])
        self.assertEqual(node("E.durationText({active: false, duration_s: 604800})"), "7 days or more")

    def test_the_server_is_asked_at_most_every_30_seconds_unless_the_view_or_filter_changed(self):
        setup = """let calls = 0;
const ctx = (query) => ({query, box: {dataset: {}, addEventListener() {}, contains: () => false, innerHTML: ''},
  api: async () => { calls += 1; throw new Error('off'); }});
S.loadCatalog = async () => null;
const at = [];
const ask = (query, t) => { E.load(ctx(query), t); at.push(calls); };
ask('minutes=15', 100000); ask('minutes=15.0000001', 105000); ask('minutes=15', 129999); ask('minutes=15', 130000);
ask('minutes=60', 131000); E.expire(); ask('minutes=60', 132000);"""
        self.assertEqual(node("at", setup), [1, 1, 1, 2, 3, 4])

    def test_technical_is_hidden_until_asked_and_accept_hides_only_long_running(self):
        rows = json.dumps(EPISODES["rows"])
        codes = lambda options: node(f"E.visible({rows}, {options}).map((r) => r.code)")
        self.assertEqual(sorted(codes("{}")), ["PID_ERROR", "RECEIVER_DROPS"])
        self.assertIn("PTS_ERROR", codes("{showTechnical: true}"))
        self.assertNotIn("PTS_ERROR", codes("{showTechnical: true, accepted: new Set(['a|PTS_ERROR|257'])}"))
        self.assertIn("PID_ERROR", codes("{accepted: new Set(['a|PID_ERROR|258'])}"))

    def test_an_accepted_problem_that_ended_is_forgotten(self):
        setup = ("const m = {'streaminsight.acceptedEpisodes': '[\"a|PID_ERROR|258\",\"a|PTS_ERROR|257\"]'};\n"
                 "globalThis.localStorage = {getItem: (k) => m[k], setItem: (k, v) => (m[k] = v)};")
        self.assertEqual(node(f"[...E.prune({json.dumps(EPISODES['rows'])})]", setup), ["a|PTS_ERROR|257"])

    def test_a_long_running_row_offers_the_three_actions(self):
        ctx = "{inputName: (id) => id, fmtTime: String}"
        html = node(f"E.rowHtml({json.dumps(EPISODES['rows'][0])}, {ctx}, new Set())")
        for text in ("Accept (hide on this browser)", "Change limit", "Open Details", "constant for 6 days", "8,640 records"):
            self.assertIn(text, html)


class Page(unittest.TestCase):
    def test_help_covers_every_tab(self):
        tabs = re.findall(r'class="tab[^"]*" data-view="(\w+)"', INDEX)
        self.assertGreaterEqual(len(tabs), 10)
        for view in tabs:
            self.assertTrue(node(f"siHelp.pageHtml({json.dumps(view)})"), view)
        self.assertIn("not checked", node("siHelp.pageHtml('overview')"))

    def test_every_help_word_is_in_the_catalogue(self):
        words = set(re.findall(r'data-word="([^"$]+)"', INDEX))
        words |= set(node("Object.keys(siHelp.PAGES).flatMap((v) => [...siHelp.pageHtml(v).matchAll(/data-word=\"([^\"]+)\"/g)].map((m) => m[1]))"))
        words |= {"Bitrate", "Packet loss", "CC", "MDI", "PCR", "Jitter"}       # the card's technical details
        catalog = json.loads((STATIC / "ui/alarm-catalog.json").read_text())
        self.assertEqual(words - set(catalog["words"]), set())

    def test_the_page_has_the_places_the_scripts_fill(self):
        for name in ("page-help", "page-help-body", "help-dialog", "help-title", "help-body", "help-close", "alarm-episodes",
                     "alarm-records"):
            self.assertIn(f'id="{name}"', INDEX)

    def test_technical_numbers_are_collapsed_on_the_card(self):
        self.assertIn('<details class="ch-tech"', APP)
        self.assertNotIn("<details class=\"ch-tech\" open", APP)


class SilentAudio(unittest.TestCase):
    def test_a_silent_file_is_measured_not_an_error(self):
        frames = [{"t": i * 0.1, "peak": {1: -120.0, 2: -120.0}, "rms": {1: -120.0, 2: -120.0}, "I": "-70.0",
                   "true_peak": "0.000", "true_peaks_ch0": "0.000", "true_peaks_ch1": "0.000"} for i in range(50)]
        result = audio._summarize({"index": 0, "channels": 2, "layout": "stereo"}, frames)
        self.assertEqual(result["loudness"]["true_peak_dbtp"], audio.FLOOR_DB)
        self.assertTrue(all(c["dead"] for c in result["channel_levels"]))
        self.assertIn("No sound: every channel", APP)

    def test_peaks(self):
        self.assertEqual(audio._peak_db("1.000"), 0.0)
        self.assertEqual(audio._peak_db(None), audio.FLOOR_DB)


if __name__ == "__main__":
    unittest.main()
