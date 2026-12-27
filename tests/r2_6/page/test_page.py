"""2.6.0 page (package 6D): the grouped menu and old links, webhooks, alarm limits, the quality verdict, two share fixes.
The pure parts of static/ui/*.js run with node."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
APP = (STATIC / "app.js").read_text()
PROFILE_FIXTURE = ROOT / "tests/r2_6/fixtures/profiles.json"         # package 6C's contract
NAV = INDEX.split("<nav>")[1].split("</nav>")[0]


def run(script: str):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def node(expr: str, name: str, setup: str = ""):
    source = (STATIC / "ui" / name).read_text()
    return run(f"{source}\n(async () => {{ {setup}\nprocess.stdout.write(JSON.stringify({expr})); }})()"
               ".catch((e) => { console.error(e); process.exit(1); });")


def j(value):
    return json.dumps(value)


def function(name: str) -> str:
    """A top-level function of app.js, by its closing brace in column 0."""
    match = re.search(r"^(?:async )?function %s\(.*?^}$" % name, APP, re.S | re.M)
    assert match, name
    return match.group(0)


def const(name: str) -> str:
    match = re.search(r"^const %s = .*?;$" % name, APP, re.S | re.M)
    assert match, name
    return match.group(0)


def open_hash(value: str):
    """openFromHash() of app.js for one address: what it shows."""
    admin = re.search(r"^const ADMIN_VIEWS = \{.*?^};$", APP, re.S | re.M).group(0)
    return run(f"""{admin}
const calls = [];
const location = {{ hash: {j(value)} }};
const siSimple = {{ openWall: () => calls.push(['wall']) }};
const AF = {{ inputs: null }};
const saveAlarmPrefs = () => calls.push(['inputs', [...AF.inputs]]);
const show = (view) => calls.push(['show', view]);
const showAdmin = (section) => calls.push(['admin', section ?? null]);
{function('openFromHash')}
openFromHash();
process.stdout.write(JSON.stringify(calls));""")


class Menu(unittest.TestCase):
    def test_three_groups_hold_every_page(self):
        groups = re.findall(r'id="nav-(\w+)" aria-hidden="true">([^<]+)</span>', NAV)
        self.assertEqual(groups, [("watch", "Watch"), ("investigate", "Investigate"), ("setup", "Set up")])
        tabs = re.findall(r'data-view="([\w-]+)" aria-describedby="nav-(\w+)"', NAV)
        self.assertEqual([v for v, g in tabs if g == "watch"], ["overview", "incidents", "reports"])
        self.assertEqual([v for v, g in tabs if g == "investigate"], ["alarms", "analysis", "inspector", "quality", "scte35"])
        self.assertEqual([v for v, g in tabs if g == "setup"], ["admin-inputs", "notifications", "health", "admin"])
        for view, _ in tabs:
            if view != "admin":
                self.assertIn(f'id="{view}" class="', INDEX)

    def test_every_old_link_opens_its_page(self):
        for view in ("overview", "alarms", "scte35", "analysis", "inspector", "quality", "health", "notifications", "reports"):
            self.assertEqual(open_hash("#" + view), [["show", view]], view)
        self.assertEqual(open_hash("#wall"), [["wall"]])
        self.assertEqual(open_hash("#alarms/news-hd"), [["inputs", ["news-hd"]], ["show", "alarms"]])
        self.assertEqual(open_hash("#reports/0123456789abcdef"), [["show", "reports"]])   # reports.js opens the run
        self.assertEqual(open_hash("#admin"), [["admin", None]])
        for section in ("display", "inputs", "maintenance", "server", "uploads", "sources"):
            self.assertEqual(open_hash("#admin/" + section), [["admin", section]], section)
        self.assertEqual(open_hash("#admin/notifications"), [["show", "notifications"]])
        self.assertEqual(open_hash("#nonsense"), [])

    def test_the_channels_section_has_its_own_tab_and_admin_does_not_lead_to_it(self):
        admin = re.search(r"^const ADMIN_VIEWS = \{.*?^};$", APP, re.S | re.M).group(0)
        script = f"""{admin}
{const('adminSectionOf')}
{function('tabOf')}
{function('adminStoredSection')}
let stored = 'inputs';
const localStorage = {{ getItem: () => stored }};
const out = [tabOf('admin-inputs'), tabOf('admin-server'), tabOf('health'), adminStoredSection()];
stored = 'uploads'; out.push(adminStoredSection());
process.stdout.write(JSON.stringify(out));"""
        self.assertEqual(run(script), ["admin-inputs", "admin", "health", "display", "uploads"])


class Webhooks(unittest.TestCase):
    FORM = {"name": " Ops ", "url": "", "secret": "", "enabled": True, "degraded": False, "delay_s": "15",
            "all": True, "channels": ["a"]}

    def test_an_edit_keeps_the_saved_address_and_secret(self):
        body = node(f"siWebhooks.bodyOf({j(self.FORM)}, {{ id: 'wh1' }})", "webhooks.js")
        self.assertEqual(body, {"name": "Ops", "enabled": True, "degraded": False, "delay_s": 15, "inputs": []})

    def test_a_new_one_sends_address_secret_and_chosen_channels(self):
        form = {**self.FORM, "url": " https://example.com/x ", "secret": "0123456789abcdef", "all": False}
        body = node(f"siWebhooks.bodyOf({j(form)}, null)", "webhooks.js")
        self.assertEqual(body["url"], "https://example.com/x")
        self.assertEqual(body["secret"], "0123456789abcdef")
        self.assertEqual(body["inputs"], ["a"])

    def test_card_escapes_and_shows_no_secret(self):
        hook = {"id": "wh1", "name": "<b>\"x\"", "enabled": True, "inputs": ["a", "gone"], "degraded": True, "delay_s": 15,
                "address": "https://example.com/…abcd", "secret_set": True,
                "status": {"queued": 2, "dropped": 0, "last_ok": None, "last_error": "HTTP 500", "last_error_at": 5}}
        card = node(f"siWebhooks.cardHtml({j(hook)}, new Map([['a','News']]), () => 'now')", "webhooks.js")
        self.assertNotIn("<b>\"x", card)
        for text in ("&lt;b&gt;&quot;x&quot;", "News, gone (deleted)", "down, degraded and recovery", "HTTP 500", "2 waiting",
                     "Send test message"):
            self.assertIn(text, card)

    def test_a_test_message_only_follows_a_click(self):
        source = (STATIC / "ui/webhooks.js").read_text()
        self.assertEqual(source.count("}/test`"), 1)
        self.assertLess(source.index("async function act("), source.index("}/test`"))
        self.assertIn("byId('webhook-list').onclick = act;", source)


class Limits(unittest.TestCase):
    STATE = {"revision": 3, "current": {"psi_profile": "atsc", "df_limit_ms": 50.0, "expected_bitrate_bps": 0},
             "differs": [], "not_checked": ["df_limit_ms"]}

    def test_preview_rows_and_the_values_that_are_saved(self):
        values = {"psi_profile": "dvb", "df_limit_ms": 50.0, "expected_bitrate_bps": 8000000}
        fields = {"df_limit_ms": {"label": "Burst limit", "unit": "ms"}}
        rows = node(f"siProfiles.rows({j(values)}, {j(self.STATE)}, {j(fields)})", "profiles.js")
        self.assertEqual([(r["key"], r["now"], r["next"], r["changes"], r["unused"]) for r in rows], [
            ("psi_profile", "ATSC (US)", "DVB (European)", True, False),
            ("df_limit_ms", "50 ms", "50 ms", False, True),
            ("expected_bitrate_bps", "not set (bitrate alarm off)", "8 Mb/s", True, False)])
        body = node(f"siProfiles.bodyOf(3, {{ id: 'dvb', values: {j(values)} }})", "profiles.js")
        self.assertEqual(body, {"revision": 3, "profile": "dvb", "values": values})

    def test_a_learned_proposal(self):
        answer = {"enough": True, "hours": 24, "values": {"df_limit_ms": 60.0}, "evidence": {}, "samples": {"used": 49400}}
        preview = node(f"siProfiles.previewOf({j(answer)})", "profiles.js")
        body = node(f"siProfiles.bodyOf(0, {j(preview)})", "profiles.js")
        self.assertEqual(body, {"revision": 0, "profile": "learned", "values": {"df_limit_ms": 60.0},
                                "learned": {"hours": 24, "used_seconds": 49400}})
        self.assertIsNone(node("siProfiles.previewOf({ enough: false, values: {} })", "profiles.js"))

    def test_nothing_is_saved_without_a_preview_and_a_confirmation(self):
        source = (STATIC / "ui/profiles.js").read_text()
        self.assertEqual(source.count("request('POST'"), 1)
        save = source[source.index("async function save()"):]
        self.assertLess(save.index("!P.preview"), save.index("request('POST'"))
        self.assertLess(save.index("confirm("), save.index("request('POST'"))

    def test_matches_the_contract_of_the_server(self):
        if not PROFILE_FIXTURE.exists():
            self.skipTest("the profiles contract is not in this checkout")
        doc = json.loads(PROFILE_FIXTURE.read_text())
        listing, state = doc["list"], doc["get"]
        for profile in listing["profiles"]:
            body = node(f"siProfiles.bodyOf(0, {j(profile)})", "profiles.js")
            self.assertEqual(body, {**doc["post_request"], "profile": profile["id"], "values": profile["values"]})
            html = node(f"siProfiles.tableHtml(siProfiles.rows({j(profile['values'])}, {j(state)}, {j(listing['fields'])}))",
                        "profiles.js")
            self.assertNotIn("undefined", html)
        body = node(f"siProfiles.bodyOf(0, siProfiles.previewOf({j(doc['learn'])}))", "profiles.js")
        self.assertEqual(body, doc["post_request_learned"])


class Verdict(unittest.TestCase):
    def test_words(self):
        cases = [({"mean": 96, "p5": 94}, "Very close to the original", "ok"),
                 ({"mean": 85, "p5": 82}, "Close to the original, with small differences", "ok"),
                 ({"mean": 95, "p5": 70}, "Very close to the original, but weaker in some scenes", "warn"),
                 ({"mean": 93.2, "p5": 92.5}, "Very close to the original", "ok"),
                 ({"mean": 70, "p5": 65}, "Visible differences", "warn"),
                 ({"mean": 40}, "Clearly worse than the original", "bad")]
        for vmaf, words, tone in cases:
            out = node(f"siVerdict.verdict({j(vmaf)})", "verdict.js")
            self.assertEqual((out["words"], out["tone"]), (words, tone), vmaf)
        self.assertEqual(node("[siVerdict.verdict(undefined), siVerdict.verdict({}), siVerdict.html([])]", "verdict.js"),
                         [None, None, ""])

    def test_names_the_model_and_says_file_comparison(self):
        rows = [{"name": "<enc>", "model": "Phone (vmaf_v0.6.1 phone model)", "vmaf": {"mean": 90, "p5": 88}}]
        html = node(f"siVerdict.html({j(rows)})", "verdict.js")
        for text in ("Viewing model: Phone (vmaf_v0.6.1 phone model)", "file comparison, not live", "&lt;enc&gt;"):
            self.assertIn(text, html)
        self.assertIn('id="pq-verdict"', INDEX)
        self.assertLess(INDEX.index('id="pq-verdict"'), INDEX.index('id="pq-chart"'))
        self.assertIn("siVerdict.html(", function("renderPqResults"))


class ShareFixes(unittest.TestCase):
    def test_the_code_window_names_no_port(self):
        source = (STATIC / "ui/shares.js").read_text()
        self.assertNotIn("on a single server", source)
        self.assertNotIn("SH.data?.port", source)

    def test_the_history_label_names_degraded_and_no_data_time(self):
        source = (ROOT / "services/web-ui/share/share.js").read_text()
        self.assertIn("const TIMES = [['down', 'down'], ['degraded', 'degraded'], ['unknown', 'no data']];", source)
        self.assertIn("${word} for ${duration(total[state] || 0)}", source)


class Files(unittest.TestCase):
    def test_new_modules_load_before_app_js(self):
        for name in ("verdict", "profiles", "webhooks"):
            self.assertLess(INDEX.index(f'src="/ui/{name}.js"'), INDEX.index('src="/app.js"'))

    def test_ids_are_unique(self):
        ids = re.findall(r'\sid="([^"]+)"', INDEX)
        self.assertEqual(sorted({i for i in ids if ids.count(i) > 1}), [])


if __name__ == "__main__":
    unittest.main()
