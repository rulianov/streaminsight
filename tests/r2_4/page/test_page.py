"""2.4.0 page: expected content and the black, frozen and silent checks. ui/content.js runs with node and a stubbed fetch."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

STATIC = Path(__file__).resolve().parents[3] / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()

PROGRAM = {"number": 1, "video": [{"pid": 256, "codec": "h264", "width": 1920, "height": 1080}],
           "audio": [{"pid": 257, "codec": "aac", "language": "eng"}, {"pid": 258, "codec": "ac3", "language": "spa"}],
           "captions": True, "scte35": False}
INFO = {"programs": [PROGRAM]}
SD = {"programs": [{**PROGRAM, "video": [{"pid": 300, "codec": "h264", "width": 720, "height": 576}],
                    "audio": [{"pid": 999, "codec": "aac", "language": "eng"}]}]}
EXPECTED = {"v": 1, "saved_at": 1000, **INFO}


def item(**more):
    return {"id": "a", "name": "News", "status": "running", "service_info": INFO, **more}


def stored(revision=1, **settings):
    return {"id": "a", "revision": revision, "settings": {"contacts": {}, "content": None, "expected": None, **settings}}


def node(expr: str, answers=((200, {}),)):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    files = "".join((STATIC / "ui" / name).read_text() for name in ("status.js", "care.js", "content.js"))
    script = f"""{files}
const answers = {json.dumps([list(a) for a in answers])}, calls = [];
globalThis.fetch = async (path, init) => {{
  calls.push([init.method, path, init.body === undefined ? null : JSON.parse(init.body)]);
  const [status, body] = answers.length > 1 ? answers.shift() : answers[0];
  return {{ ok: status < 300, status, json: async () => {{ if (body === null) throw new Error('not JSON'); return body; }} }};
}};
const X = siContent;
X.init({{ fmtTime: (t) => 'T' + t }});
(async () => process.stdout.write(JSON.stringify({expr})))().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def j(value):
    return json.dumps(value)


class Expected(unittest.TestCase):
    def test_hd_to_sd_and_a_lost_language_in_plain_words(self):
        self.assertEqual(node(f"X.differences({j(EXPECTED)}, {j(SD)})"),
                         ["Picture size changed from 1920×1080 to 720×576", "Sound track gone: Spanish (AC-3)"])

    def test_renumbered_and_reordered_is_the_same(self):
        other = {"programs": [{**PROGRAM, "number": 7, "audio": list(reversed([{**a, "pid": 1} for a in PROGRAM["audio"]]))}]}
        self.assertEqual(node(f"X.differences({j(EXPECTED)}, {j(other)})"), [])

    def test_format_captions_markers_and_programs(self):
        changed = {"programs": [{**PROGRAM, "captions": [], "scte35": [500],
                                 "audio": [PROGRAM["audio"][0], {"codec": "eac3", "language": "spa"}]}, {**PROGRAM, "number": 2}]}
        self.assertEqual(node(f"X.differences({j(EXPECTED)}, {j(changed)})"),
                         ["Program 1: Sound in Spanish changed from AC-3 to E-AC-3", "Program 1: Captions gone",
                          "Program 1: Ad markers (SCTE-35) now present", "New program 2"])

    def test_the_same_rules_as_the_server_for_the_unknown_and_a_new_language_tag(self):
        unknown = {"programs": [{**PROGRAM, "captions": None, "video": [{"codec": "", "width": None, "height": None}],
                                 "audio": [PROGRAM["audio"][0], {**PROGRAM["audio"][1], "language": "fra"}]}]}
        self.assertEqual(node(f"X.differences({j(EXPECTED)}, {j(unknown)})"), ["Sound language changed from Spanish to French"])

    def test_accept_only_when_the_content_is_known(self):
        self.assertIn("Save as expected", node(f"X.expectedHtml({j(item())}, null)"))
        self.assertIn("Accept what is there now", node(f"X.expectedHtml({j(item(service_info=SD))}, {j(EXPECTED)})"))
        self.assertIn("The same as expected", node(f"X.expectedHtml({j(item())}, {j(EXPECTED)})"))
        for gone in (item(status="reconnecting"), item(service_info={"programs": []}), item(channel={"state": "down"})):
            html = node(f"X.expectedHtml({j(gone)}, {j(EXPECTED)})")
            self.assertIn("Cannot compare now", html)
            self.assertNotIn('data-content-action="accept"', html)

    def test_a_server_that_reports_nothing_shows_nothing(self):
        self.assertEqual(node(f"X.expectedHtml({j({'id': 'a', 'status': 'running'})}, null)"), "")

    def test_names_are_escaped(self):
        bad = {"programs": [{"number": 1, "video": [{"codec": "<img>"}], "audio": []}]}
        self.assertNotIn("<img>", node(f"X.expectedHtml({j(item(service_info=bad))}, null)"))


class Checks(unittest.TestCase):
    def test_no_switch_without_a_content_state_but_expected_content_stays(self):
        html = node(f"X.sectionHtml({j(item())}, {j(stored())})")
        self.assertNotIn('data-content-action="checks"', html)
        self.assertIn("Save as expected", html)
        self.assertIn('data-content-action="checks"', node(f"X.sectionHtml({j(item(content={'state': 'off'}))}, {j(stored())})"))

    def test_off_by_default(self):
        html = node(f"X.sectionHtml({j(item(content={'state': 'off'}))}, {j(stored())})")
        self.assertIn("Off for this channel.", html)
        self.assertNotIn('value="1" checked> Check picture', node("X.formHtml(null, '', 'in UTC')"))

    def test_states_and_cost(self):
        on = {"enabled": True, "black_s": 10, "frozen_s": 0, "silent_s": 30,
              "quiet": [{"checks": ["silent"], "days": [6, 7], "from": "01:00", "to": "05:00"}]}
        html = node(f"X.checksHtml({j(item(content={'state': 'fault', 'silent_since': 50, 'cpu_percent': 7.4}))}, {j(on)}, [])")
        for text in ("No sound heard since T50", "black picture after 10 s, no sound after 30 s", "no sound: Sat, Sun, 01:00 to 05:00",
                     "uses about 7% of one processor core"):
            self.assertIn(text, html)
        self.assertNotIn("frozen picture after", html)
        html = node(f"X.checksHtml({j(item(content={'state': 'unavailable', 'reason': 'the stream is encrypted'}))}, {j(on)}, [])")
        self.assertIn("Content not checked:</b> the stream is encrypted", html)
        self.assertNotIn("no fault found", html)
        self.assertIn("about 6% of one processor core each",
                      node("X.costText({state: 'off'}, [{state: 'ok', cpu_percent: 4}, {state: 'ok', cpu_percent: 8}, undefined])"))

    def test_the_saved_object(self):
        values = {"enabled": True, "on": {"black": True, "frozen": False, "silent": True}, "black_s": "10", "frozen_s": "10",
                  "silent_s": "20", "quiet": []}
        self.assertEqual(node(f"X.contentBody({j(values)})"),
                         {"v": 1, "enabled": True, "black_s": 10, "frozen_s": 0, "silent_s": 20, "quiet": []})
        for wrong in ({"black_s": "2"}, {"on": {}}, {"quiet": [{"checks": [], "days": [1], "from": "1:00", "to": "2:00"}]},
                      {"quiet": [{"checks": ["black"], "days": [1], "from": "01:00", "to": "01:00"}]}):
            self.assertIsInstance(node(f"X.contentBody({j({**values, **wrong})})"), str, wrong)


class Saving(unittest.TestCase):
    def test_one_key_with_the_revision(self):
        calls = node(f"(await X.save('a b', 'expected', X.snapshot({j(INFO)}, 1000.6), {j(stored(3))}), calls)",
                     [(200, stored(4, expected=EXPECTED))])
        self.assertEqual(calls, [["PUT", "/api/channel-settings/a%20b", {"revision": 3, "settings": {"expected": EXPECTED}}]])

    def test_a_conflict_on_another_key_is_retried_once(self):
        out = node(f"{{r: await X.save('a', 'expected', null, {j(stored(1))}), calls}}",
                   [(409, stored(2, contacts={"admin": "x"})), (200, stored(3))])
        self.assertTrue(out["r"]["saved"])
        self.assertEqual([c[2]["revision"] for c in out["calls"]], [1, 2])

    def test_a_conflict_on_the_same_key_is_shown(self):
        out = node(f"{{r: await X.save('a', 'expected', null, {j(stored(1))}), calls}}", [(409, stored(2, expected=EXPECTED))])
        self.assertFalse(out["r"]["saved"])
        self.assertEqual(len(out["calls"]), 1)

    def test_missing_settings_and_refusals(self):
        self.assertEqual(node("await X.load('a')", [(404, {"error": "not found"})]), {"missing": True})
        self.assertIn("unknown input", node("await X.load('a')", [(404, {"error": "unknown input"})])["message"])
        self.assertEqual(node(f"(await X.save('a', 'content', {{}}, {j(stored())})).message", [(400, {"error": "no"})]), "no")
        self.assertEqual(node(f"X.sectionHtml({j(item())}, {{missing: true}})"), "")


class Loading(unittest.TestCase):
    def test_after_care_and_before_the_page_script(self):
        order = [INDEX.index(f'<script src="{p}">') for p in ("/ui/care.js", "/ui/content.js", "/app.js")]
        self.assertEqual(order, sorted(order))


if __name__ == "__main__":
    unittest.main()
