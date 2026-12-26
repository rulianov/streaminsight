"""2.3.0 page: the short channel form with Test, first steps, mute, planned work, evidence and contacts.
The ui/*.js modules run with node against the fixtures in tests/r2_3/fixtures and a stubbed fetch."""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
FIXTURES = ROOT / "tests/r2_3/fixtures"
INDEX = (STATIC / "index.html").read_text()
APP = (STATIC / "app.js").read_text()
TEST = json.loads((FIXTURES / "input_test.json").read_text())
EVIDENCE = json.loads((FIXTURES / "evidence.json").read_text())
MUTE = json.loads((FIXTURES / "mute_maintenance.json").read_text())
CONTACTS = json.loads((FIXTURES / "channel_settings.json").read_text())


def node(expr: str, setup: str = "", answers=()):
    """Evaluate `expr` (may use await). `answers`: [[status, body], ...] for the calls of fetch, recorded in `calls`."""
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    files = "".join((STATIC / "ui" / name).read_text() for name in ("status.js", "care.js", "channel-form.js", "setup.js"))
    catalog = (STATIC / "ui/alarm-catalog.json").read_text()
    script = f"""{files}
const answers = {json.dumps(list(answers))}, calls = [];
globalThis.fetch = async (path, init) => {{
  calls.push([init.method, path, init.body === undefined ? null : JSON.parse(init.body), (init.headers || {{}})['Content-Type'] || null]);
  const [status, body] = answers.length > 1 ? answers.shift() : answers[0];
  return {{ ok: status < 300, status, json: async () => {{ if (body === null) throw new Error('not JSON'); return body; }} }};
}};
const S = siStatus, C = siCare, F = siForm, U = siSetup;
S.setCatalog({catalog});
C.init({{ fmtTime: (t) => 'T' + t, fmtBytes: (n) => n + ' B' }});
(async () => {{
{setup}
process.stdout.write(JSON.stringify({expr}));
}})().catch((e) => {{ console.error(e); process.exit(1); }});
"""
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


class Form(unittest.TestCase):
    def test_three_fields_are_visible_and_the_rest_is_advanced(self):
        form = INDEX[INDEX.index('<form id="stream-form">'):INDEX.index('<dialog id="nt-channel-dialog">')]
        short = form[:form.index('<details id="stream-advanced">')]
        for name in ('name="name"', 'name="url"', 'name="interface"', 'id="test-input"'):
            self.assertIn(name, short)
        for name in ('name="id"', 'name="expected_mbps"', 'name="psi_profile"', 'name="df_limit_ms"', 'name="enabled"'):
            self.assertNotIn(name, short)
            self.assertIn(name, form)

    def test_the_id_is_made_from_the_name(self):
        self.assertEqual(node("[F.slug('News HD (backup)'), F.slug('Télé 1'), F.slug('Новости'), F.slug('x'.repeat(60)).length]"),
                         ["news-hd-backup", "tele-1", "channel", 40])
        self.assertEqual(node("F.uniqueId('News HD', ['news-hd', 'news-hd-2'])"), "news-hd-3")

    def test_the_request_is_the_contract_one(self):
        values = {"url": " srt://192.0.2.10:9000 ", "interface": "", "link_mode": "caller", "srt_latency_ms": "0",
                  "encryption_bits": "off", "passphrase": "left over", "rist_buffer_ms": "0"}
        self.assertEqual(node(f"F.testRequest({json.dumps(values)})"), TEST["request"])
        udp = node("F.testRequest({url: 'udp://233.252.0.1:5000', passphrase: 'x', srt_latency_ms: '9', link_mode: 'listener'})")
        self.assertEqual((udp["passphrase"], udp["srt_latency_ms"], udp["link_mode"]), ("", 0, "caller"))

    def test_run_polls_until_done(self):
        out = node("{out: await F.runTest({url: 'udp://a'}, {sleep: async () => {}}), calls}",
                   answers=[[202, TEST["accepted_202"]], [200, TEST["running"]], [200, TEST["good"]]])
        self.assertEqual(out["out"], {"result": TEST["good"]})
        self.assertEqual([c[:2] for c in out["calls"]],
                         [["POST", "/api/inputs/test"], ["GET", "/api/inputs/test/3f9a1c20"], ["GET", "/api/inputs/test/3f9a1c20"]])
        self.assertEqual(out["calls"][0][3], "application/json")

    def test_every_refusal_becomes_a_sentence(self):
        def message(*answers):
            return node("(await F.runTest({}, {sleep: async () => {}, limit: 2000})).message", answers=answers)
        self.assertIn("not available on this server yet", message([404, {"error": "not found"}]))
        self.assertIn("not available", message([404, None]))
        self.assertEqual(message([400, TEST["refused_400"]]), TEST["refused_400"]["error"])
        self.assertEqual(message([429, TEST["busy_429"]]), TEST["busy_429"]["error"])
        self.assertIn("was lost", message([202, TEST["accepted_202"]], [404, TEST["unknown_404"]]))
        self.assertIn("did not finish", message([202, TEST["accepted_202"]], [200, TEST["running"]]))

    def test_results_in_plain_words(self):
        good = node(f"F.resultHtml({json.dumps(TEST['good'])})")
        for text in ("Receiving 8 Mb/s", "Picture: H.264 1920×1080", "Sound: 1 track (AAC eng 2 channels)", "US (ATSC) rules",
                     "data-use-suggestion"):
            self.assertIn(text, good)
        self.assertIn("Nothing arrived in 8 seconds.", node(f"F.resultHtml({json.dumps(TEST['silent'])})"))
        self.assertIn("wrong passphrase", node(f"F.resultHtml({json.dumps(TEST['failed'])})"))


class Mute(unittest.TestCase):
    def test_the_longest_current_mute_of_the_channel(self):
        setup = f"C.state.mutes = {json.dumps(MUTE['mutes']['mutes'])};"
        self.assertEqual(node("C.muteOf('a', 1798000001).id", setup), "9b1e04d7")
        self.assertIsNone(node("C.muteOf('a', 1798003601)", setup))
        self.assertIsNone(node("C.muteOf('b', 1798000001)", setup))

    def test_unmute_deletes_by_id(self):
        out = node("(await C.loadMutes(), await C.unmute('a'), calls)", answers=[[200, MUTE["mutes"]], [200, MUTE["unmute_200"]], [200, {"mutes": []}]])
        self.assertEqual([c[:2] for c in out], [["GET", "/api/mutes"], ["DELETE", "/api/mutes/9b1e04d7"], ["GET", "/api/mutes"]])

    def test_a_server_without_mutes_offers_none_and_a_failure_keeps_the_list(self):
        self.assertIs(node("(await C.loadMutes(), C.state.muteOk)", answers=[[404, {"error": "not found"}]]), False)
        self.assertEqual(node("(await C.loadMutes(), await C.loadMutes(), C.state.mutes.length)",
                              answers=[[200, MUTE["mutes"]], [503, None]]), 1)

    def test_planned_work_and_mute_are_shown_with_the_status(self):
        channel = MUTE["status_channel_planned"]
        html = node(f"S.block(S.channelOf({{channel: {json.dumps(channel)}}}), {{}}, {{notes: C.notes({json.dumps(channel['planned'])}, "
                    f"{json.dumps(MUTE['mutes']['mutes'][0])})}})")
        for text in ("Planned work:</b> Head-end work, until T1798003600", "Messages muted</b> until T1798003600 (encoder restart)"):
            self.assertIn(text, html)
        self.assertEqual(node(f"S.channelOf({{channel: {json.dumps(channel)}}}).planned"), channel["planned"])


class Planned(unittest.TestCase):
    ZONE = "const off = (t) => (t < Date.parse('2026-03-29T01:00:00Z') / 1000 ? 60 : 120);"

    def test_a_weekly_window_keeps_its_clock_time_across_a_clock_change(self):
        window = {**MUTE["maintenance_window_weekly"], "id": "w", "weekday": 1, "at": "03:30"}
        now = "Date.parse('2026-03-22T00:00:00Z') / 1000"
        got = node(f"C.occurrences([{json.dumps(window)}], {now}, 14, off, 'X').map((o) => new Date(o.start * 1000).toISOString())", self.ZONE)
        self.assertEqual(got, ["2026-03-23T02:30:00.000Z", "2026-03-30T01:30:00.000Z"])

    def test_a_single_window_is_listed_until_it_has_ended(self):
        w = json.dumps({"id": "o", "name": "n", "recurrence": "none", "start": 1000, "end": 2000, "scope": {"all": True}})
        self.assertEqual(node(f"C.occurrences([{w}], 1500, 14, () => 0, 'UTC').length"), 1)
        self.assertEqual(node(f"C.occurrences([{w}], 2000, 14, () => 0, 'UTC').length"), 0)

    def test_the_saved_objects_are_the_reports_ones(self):
        once = node("C.windowBody({name: 'Head-end work', all: false, inputs: ['a'], recurrence: 'none', "
                    "start: '2026-12-28T01:00', end: '2026-12-28T03:00'})")
        self.assertEqual(once, MUTE["maintenance_window_once"])
        weekly = node("C.windowBody({name: 'Weekly window', all: true, inputs: ['a'], recurrence: 'weekly', weekday: '1', at: '02:00', minutes: 60})")
        self.assertEqual(weekly, MUTE["maintenance_window_weekly"])
        self.assertIsInstance(node("C.windowBody({name: 'x', all: false, inputs: [], recurrence: 'none'})"), str)


class Contacts(unittest.TestCase):
    def test_load_and_save_use_the_revision(self):
        out = node("{a: await C.loadContacts('a'), b: await C.saveContacts('a', C.state.contacts.get('a').contacts), "
                   "who: C.contactFor('a', 'encoder'), calls}", answers=[[200, CONTACTS["get"]], [200, CONTACTS["put_response"]]])
        method, path, body, kind = out["calls"][1]
        self.assertEqual((method, path, kind, body["revision"], sorted(body["settings"])),
                         ("PUT", "/api/channel-settings/a", "application/json", 0, ["contacts"]))
        self.assertEqual(out["b"], {"saved": True})
        self.assertEqual(out["who"], "Example person, 555-0100")

    def test_a_conflict_takes_the_other_version(self):
        out = node("(await C.loadContacts('a'), {r: await C.saveContacts('a', {encoder: 'mine'}), k: C.state.contacts.get('a')})",
                   answers=[[200, CONTACTS["get"]], [409, CONTACTS["conflict_409"]]])
        self.assertTrue(out["r"]["conflict"])
        self.assertEqual((out["k"]["revision"], out["k"]["contacts"]["network"]), (1, "Network desk"))

    def test_the_contact_is_named_beside_tell_and_escaped(self):
        item = {"status": "running", "channel": {"state": "down", "sentence": "No sound", "code": "PID_ERROR", "causes": ["NO_AUDIO"]}}
        html = node(f"S.block(S.channelOf({json.dumps(item)}), {json.dumps(item)}, {{contact: (r) => r === 'encoder' ? '<b>Pat' : ''}})")
        self.assertIn("Encoder team: <b>&lt;b&gt;Pat</b>", html)

    def test_a_server_without_contacts(self):
        self.assertIs(node("(await C.loadContacts('a'), C.state.contactOk)", answers=[[404, {"error": "not found"}]]), False)
        self.assertIsNot(node("(await C.loadContacts('a'), C.state.contactOk)", answers=[[404, {"error": "unknown input"}]]), False)


class Evidence(unittest.TestCase):
    def test_the_list_of_one_channel(self):
        html = node(f"C.evidenceHtml({json.dumps(EVIDENCE['list']['packages'])}, 'a')")
        self.assertIn('href="/api/evidence/c2a7f011/download"', html)
        self.assertIn("No sound for 52 s", html)
        self.assertIn("Saving and analysing", html)
        self.assertNotIn("77d0a4b9/download", html)
        self.assertIn("Nothing saved", node(f"C.evidenceHtml({json.dumps(EVIDENCE['list']['packages'])}, 'b')"))

    def test_a_server_without_evidence(self):
        out = node("{r: await C.loadEvidence(), ok: C.state.evidenceOk}", answers=[[404, {"error": "not found"}]])
        self.assertEqual((out["r"]["packages"], out["ok"]), (None, False))


class FirstSteps(unittest.TestCase):
    def test_nothing_done_on_a_new_installation(self):
        model = {"channels": 0, "tested": False, "notifications": {"settings": {"enabled": False, "channels": [], "rules": []}, "stats": {}}, "reports": []}
        got = node(f"U.steps({json.dumps(model)}).map((s) => [s.key, s.done, s.actions.map((a) => a[0])])")
        self.assertEqual(got, [["add", False, ["add"]], ["test", False, []], ["who", False, ["destination"]],
                               ["send", False, []], ["report", False, ["report"]]])

    def test_all_done(self):
        model = {"channels": 1, "tested": True, "reports": [{"schedule": {"enabled": True}}],
                 "notifications": {"settings": {"enabled": True, "channels": [{"id": "c", "enabled": True, "name": "Desk"}],
                                                "rules": [{"enabled": True, "channels": ["c"]}]}, "stats": {"c": {"last_ok": 1}}}}
        self.assertTrue(node(f"U.complete(U.steps({json.dumps(model)}))"))

    def test_what_the_server_cannot_say_does_not_keep_the_list(self):
        got = node("U.steps({channels: 1, tested: true, notifications: null, reports: null}).map((s) => s.done)")
        self.assertEqual(got, [True, True, None, None, None])

    def test_the_recommended_rule(self):
        settings = {"enabled": False, "channels": [{"id": "c", "enabled": True}, {"id": "d", "enabled": False}], "rules": []}
        out = node(f"U.withRecommendedRule({json.dumps(settings)})")
        rule = out["rules"][0]
        self.assertTrue(out["enabled"])
        self.assertEqual((rule["channels"], rule["priorities"], rule["input_state"], rule["inputs"]), (["c"], [1], True, []))
        again = node(f"U.withRecommendedRule({json.dumps(out)}).rules.length")
        self.assertEqual(again, 1)
        self.assertIsNone(node("U.withRecommendedRule({channels: [], rules: []})"))

    def test_a_test_message_is_sent_only_by_a_click(self):
        self.assertEqual(APP.count("await ntTest(c.id)"), 1)
        self.assertNotIn("ntTest(", (STATIC / "ui/setup.js").read_text())
        self.assertNotIn("notifications/test", (STATIC / "ui/setup.js").read_text())


class Loading(unittest.TestCase):
    def test_the_modules_load_before_the_page_script(self):
        app = INDEX.index('<script src="/app.js">')
        for name in ("care", "channel-form", "setup"):
            self.assertLess(INDEX.index(f'<script src="/ui/{name}.js">'), app)


if __name__ == "__main__":
    unittest.main()
