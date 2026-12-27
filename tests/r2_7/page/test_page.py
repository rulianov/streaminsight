"""2.7.0 page (package 7D): incidents, linked channels, ad marker supervision, incident messages, the profile warning.
The parts of static/ui/*.js run with node against the contract fixtures."""
import json
import re
import shutil
import subprocess
import unittest
from itertools import product
from pathlib import Path

from streamscope import channel_settings, incidents

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
APP = (STATIC / "app.js").read_text()
FIXTURES = ROOT / "tests/r2_7/fixtures"
API = json.loads((FIXTURES / "incidents.json").read_text())
MESSAGES = json.loads((FIXTURES / "incident_messages.json").read_text())
LINKS = json.loads((FIXTURES / "channel_links_markers.json").read_text())
WATCH = json.loads((FIXTURES / "scte35_watch.json").read_text())
MODULES = ("status.js", "episodes.js", "care.js", "linked.js", "incidents.js")


def j(value):
    return json.dumps(value)


def node(body: str, modules=MODULES, setup: str = ""):
    """Run `body` (statements; `return` gives the result) after the given modules of static/ui."""
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    source = "\n".join((STATIC / "ui" / name).read_text() for name in modules)
    script = (f"{setup}\n{source}\n(async () => {{ {body} }})().then((v) => process.stdout.write(JSON.stringify(v ?? null)))"
              ".catch((e) => { console.error(e); process.exit(1); });")
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


FMT = "const fmt = (t) => 'T' + Math.round(t);"
# a page with no elements but one active "incidents" view, and a server that answers from a table
PAGE = """
const answers = {}; const asked = [];
const fetcher = async (path, init) => { asked.push((init.method || 'GET') + ' ' + path);
  const a = answers[path.split('?')[0]] || [404, { error: 'not found' }];
  return { ok: a[0] < 300, status: a[0], json: async () => a[1] }; };
"""


class Markup(unittest.TestCase):
    def test_the_menu_and_the_page(self):
        nav = INDEX.split("<nav>")[1].split("</nav>")[0]
        self.assertIn('data-view="incidents" aria-describedby="nav-watch"', nav)
        self.assertIn('id="incidents" class="view"', INDEX)
        for name in ("linked", "incidents"):
            self.assertLess(INDEX.index(f'src="/ui/{name}.js"'), INDEX.index('src="/app.js"'))
        ids = re.findall(r'\sid="([^"]+)"', INDEX)
        self.assertEqual(sorted({i for i in ids if ids.count(i) > 1}), [])
        self.assertRegex(APP, r"\['overview', 'incidents', ")

    def test_every_id_the_modules_use_exists(self):
        for name, prefix in (("incidents.js", "incident"), ("linked.js", "marker-watch")):
            used = set(re.findall(r"(?:\$|getElementById)\('(%s[\w-]*)'\)" % prefix, (STATIC / "ui" / name).read_text()))
            self.assertTrue(used, name)
            for ident in used:
                self.assertIn(f'id="{ident}"', INDEX, ident)


class Incidents(unittest.TestCase):
    def test_list_shows_owner_as_entered_name_and_possibly_related(self):
        rows = API["list"]["response"]["incidents"]
        html = node(f"{FMT} return siIncidents.listHtml({j(rows)}, 'open', fmt, 1800000600);")
        for text in ("#142 2 channels: No signal", "Channel 1, Channel 3", "Possibly related: same network interface",
                     "Alex (entered name) is on it", "1 note", 'href="#incidents/142"', "for 10 min"):
            self.assertIn(text, html)
        self.assertIn("No closed incident.", node("return siIncidents.listHtml([], 'closed', String, 0);"))

    def test_detail_parts(self):
        d = API["detail"]["response"]
        out = node(f"""{FMT} const d = {j(d)};
return [siIncidents.factsHtml(d, fmt, 1800000600), siIncidents.ownerHtml(d, fmt, 'Sam'),
  siIncidents.channelsHtml(d, fmt, () => ''), siIncidents.notesHtml(d.notes, fmt),
  siLinks.verdictsHtml(d.links, (id) => 'N-' + id)];""")
        facts, owner, channels, notes, links = out
        self.assertIn("5 minutes", facts)
        for text in ("Alex (entered name)", "Take it over", "Release", 'value="Sam"', "no sign-in"):
            self.assertIn(text, owner)
        self.assertIn("interface eth1", channels)
        self.assertIn("Switch port is down.\nNetwork team informed.", notes)
        self.assertIn("Alex (entered name)", notes)
        self.assertIn("<b>Main bad, backup good</b>", links)
        self.assertIn("N-ch-1 (main) and N-ch-2 (backup)", links)

    def test_a_closed_incident_takes_no_owner(self):
        closed = API["closed"]["response"]["incidents"][0]
        html = node(f"{FMT} return siIncidents.ownerHtml({j(closed)}, fmt, '');")
        self.assertIn("was on it", html)
        self.assertNotIn("<form", html)

    def test_typed_text_is_escaped(self):
        d = json.loads(j(API["detail"]["response"]))
        d["owner"]["name"] = d["channels"][0]["name"] = '<img x="1">'
        d["notes"][0].update(name="<b>n", text="<script>t</script>")
        html = node(f"""{FMT} const d = {j(d)};
return siIncidents.ownerHtml(d, fmt, '"><i>') + siIncidents.channelsHtml(d, fmt, () => '') + siIncidents.notesHtml(d.notes, fmt)
  + siIncidents.listHtml([{{ ...d, title: '<u>', note_count: 0 }}], 'all', fmt, 0);""")
        for bad in ("<img", "<script", "<b>n", "<i>", "<u>"):
            self.assertNotIn(bad, html)

    def test_refusals_in_words(self):
        errors = API["errors"]
        out = node(f"""return [siIncidents.answerText({{ status: 409, data: {j(errors['own_closed']['response'])} }}, 'x'),
  siIncidents.answerText({{ status: 404, data: {j(errors['unknown_id']['response'])} }}, 'x'),
  siIncidents.answerText({{ status: 404, data: {{ error: 'not found' }} }}, 'x'),
  siIncidents.answerText({{ status: 400, data: {j(errors['bad_body']['response'])} }}, 'x')];""")
        self.assertIn("closed", out[0])
        self.assertIn("no longer stored", out[1])
        self.assertIn("not available", out[2])
        self.assertEqual(out[3], errors["bad_body"]["response"]["error"])

    def test_the_number_of_open_incidents_and_a_server_without_them(self):
        out = node(f"""{PAGE}
await siIncidents.load(fetcher);
const missing = [siIncidents.state.ok, siIncidents.state.open];
answers['/api/incidents'] = [200, {j(API['list']['response'])}];
await siIncidents.load(fetcher);
return [missing, [siIncidents.state.ok, siIncidents.state.open], asked[1]];""")
        self.assertEqual(out[0], [False, 0])
        self.assertEqual(out[1], [True, 1])
        self.assertEqual(out[2], "GET /api/incidents?state=open&limit=1")


class IncidentMessages(unittest.TestCase):
    def test_choice_and_body_of_the_contract(self):
        saved = MESSAGES["settings"]["put"]["response"]
        rules, hooks = [{"id": "rule-1", "name": "Ops"}, {"id": "rule-2", "name": "<b>"}], [{"id": "wh1a2b3c4d", "name": "Hook"}]
        out = node(f"""return [siIncidents.messagesHtml({j(saved)}, {j(rules)}, {j(hooks)}),
  siIncidents.messagesBody({{ rules: ['rule-1', 'gone'], webhooks: ['wh1a2b3c4d'] }}, {j(rules)}, {j(hooks)})];""")
        self.assertEqual(out[1], MESSAGES["settings"]["put"]["request"]["body"])
        self.assertIn('value="rule-1" checked', out[0])
        self.assertNotIn('value="rule-2" checked', out[0])
        self.assertNotIn("<b>", out[0])


class Links(unittest.TestCase):
    def test_the_same_table_as_the_server(self):
        states = ["ok", "down", "degraded", "not_monitored"]
        cases = []
        for a, b, relation in product(states, states, channel_settings.RELATIONS):
            channels = {"a": {"name": "A", "state": a}, "b": {"name": "B", "state": b}}
            cases.append((channels, relation, incidents.compare_links({"a": [{"stream_id": "b", "relation": relation}]}, channels)))
        out = node(f"""return {j([[c, r] for c, r, _ in cases])}.map(([states, relation]) =>
  siLinks.compare([{{ stream_id: 'a', other: 'b', relation }}], states));""")
        self.assertEqual(out, [expected for _, _, expected in cases])

    def test_cards_name_only_a_pair_that_is_not_good(self):
        rows = LINKS["links"]["response"]["links"]
        streams = lambda a, b: [{"id": "ch-1", "name": "One", "channel": {"state": a}}, {"id": "ch-2", "name": "Two", "channel": {"state": b}}]
        out = node(f"""return [siLinks.noteHtml('ch-1', {j(rows)}, {j(streams('down', 'ok'))}),
  siLinks.noteHtml('ch-2', {j(rows)}, {j(streams('down', 'ok'))}), siLinks.noteHtml('ch-1', {j(rows)}, {j(streams('ok', 'ok'))})];""")
        self.assertIn("Main bad, backup good</b> (linked: Two)", out[0])
        self.assertIn("(linked: One)", out[1])
        self.assertEqual(out[2], "")

    def test_form_values_are_accepted_by_the_server(self):
        good = node("""return [siLinks.linksValue('a', [{ stream_id: 'b', relation: 'backup' }, { stream_id: '', relation: 'backup' }], []),
  siLinks.linksValue('a', [{ stream_id: '' }], []),
  siLinks.markersValue({ no_marker_h: '6', no_return_s: '600', overrun_s: '' }),
  siLinks.markersValue({ no_marker_h: '', no_return_s: '', overrun_s: '' })];""")
        put = LINKS["put"]["request"]["body"]["settings"]
        self.assertEqual(good[0], {"links": {"items": [{"stream_id": "b", "relation": "backup"}]}})
        self.assertIsNotNone(channel_settings.clean_links(good[0]["links"]))
        self.assertEqual(good[1], {"links": None})
        self.assertEqual(good[2], {"markers": put["markers"]})
        self.assertEqual(good[3], {"markers": LINKS["off"]["request"]["body"]["settings"]["markers"]})

    def test_form_mistakes_are_explained(self):
        out = node("""return [siLinks.linksValue('a', [{ stream_id: 'a' }], []),
  siLinks.linksValue('a', [{ stream_id: 'b' }, { stream_id: 'b' }], []), siLinks.linksValue('a', [{ stream_id: 'c' }], ['c']),
  siLinks.markersValue({ no_marker_h: '0' }), siLinks.markersValue({ no_return_s: '12.5' }), siLinks.markersValue({ overrun_s: '?' })];""")
        for message in out:
            self.assertIsInstance(message, str)

    def test_a_save_sends_the_revision_and_reports_a_conflict(self):
        put = LINKS["put"]
        out = node(f"""{PAGE}
answers['/api/channel-settings/ch-1'] = [200, {j(put['response'])}];
globalThis.fetch = fetcher;
const ok = await siLinks.put('ch-1', 0, {j(put['request']['body']['settings'])});
answers['/api/channel-settings/ch-1'] = [409, {{ error: 'changed', revision: 3, settings: {{}} }}];
const stale = await siLinks.put('ch-1', 0, {{ markers: null }});
return [ok, stale.saved, stale.known.revision, asked];""")
        self.assertEqual(out[0], {"saved": True})
        self.assertEqual(out[1:3], [False, 3])
        self.assertEqual(out[3], ["PUT /api/channel-settings/ch-1"] * 2)

    def test_a_server_without_links_offers_nothing(self):
        out = node(f"""{PAGE}
await siLinks.loadLinks(fetcher);
return [siLinks.state.linksOk, siLinks.detailHtml('a'), siLinks.cardNote('a')];""")
        self.assertEqual(out, [False, "", ""])

    def test_the_marker_watch(self):
        rows = WATCH["response"]["channels"]
        html = node(f"{FMT} return siLinks.watchHtml({j(rows)}, (id) => id, fmt);")
        for text in ("runs 30 s longer than announced", "announced 120 s", "none since watching started",
                     "no marker for 6 hours", "No warning", 'data-markers="ch-2"'):
            self.assertIn(text, html)


class ProfileWarning(unittest.TestCase):
    """The GET and POST answers of one channel may carry `warning`."""
    FAKE = """
const elements = {};
const element = () => ({ textContent: '', innerHTML: '', value: '24', disabled: false,
  classList: { toggle() {}, add() {}, remove() {} }, showModal() {}, close() {}, setAttribute() {} });
globalThis.document = { getElementById: (id) => (elements[id] ||= element()), querySelectorAll: () => [] };
globalThis.fmtTime = String; globalThis.toast = () => {}; globalThis.confirm = () => true;
const state = { revision: 1, current: {}, record: null };
let warning = 'Saved, but the running receiver still uses the old settings.';
globalThis.siCare = { problem: () => 'x', request: async (method, path) => {
  if (path === '/api/channel-profiles') return { ok: true, status: 200, data: { profiles: [{ id: 'dvb', name: 'DVB', values: { df_limit_ms: 60 } }], fields: {} } };
  return { ok: true, status: 200, data: warning ? { ...state, warning } : state };
} };
"""

    def test_shown_after_reading_and_after_saving(self):
        out = node("""const shown = () => elements['profile-warning'].textContent;
await siProfiles.open('a', 'A');
const read = shown();
warning = '';
await siProfiles.open('a', 'A');
const none = shown();
warning = 'Not in effect yet.';
elements['profile-choices'].onclick({ target: { closest: () => ({ dataset: { profile: 'dvb' } }) } });
await elements['profile-save'].onclick();
return [read, none, shown(), elements['profile-status'].textContent];""", modules=("profiles.js",), setup=self.FAKE)
        self.assertEqual(out, ["Saved, but the running receiver still uses the old settings.", "", "Not in effect yet.",
                               "Saved, with a warning."])
        self.assertIn('id="profile-warning"', INDEX)


if __name__ == "__main__":
    unittest.main()
