"""2.8.0 page, package C: input type labels, the Active / Attention / Inactive filter, a report of chosen channels and the
SRT error cause line. The page's own functions run with node; siLinkLoss (ui/link-loss.js) is a stand-in here."""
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
REPORTS = (STATIC / "reports.js").read_text()
STATUS_JS = (STATIC / "ui/status.js").read_text()
SIMPLE_JS = (STATIC / "ui/simple.js").read_text()

j = json.dumps


def run(script: str):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    out = subprocess.run(["node", "-"], input=script, capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


def simple(expr: str):
    return run(f"{STATUS_JS}\n{SIMPLE_JS}\nconst X = siSimple;\nprocess.stdout.write(JSON.stringify({expr}));")


def reports(expr: str):
    """reports.js on a page that is not showing Reports: only its pure functions are used."""
    stub = ("const window = {}; const $ = () => ({ classList: { contains: () => false } }); const esc = String;")
    return run(f"{stub}\n{REPORTS}\nconst P = window.siViews.reports.pure;\nprocess.stdout.write(JSON.stringify({expr}));")


def function(name: str) -> str:
    m = re.search(rf"^(?:async )?function {name}\(.*?^}}\n", APP, re.S | re.M)
    if not m:
        raise AssertionError(f"{name} not found in app.js")
    return m.group(0)


class InputType(unittest.TestCase):
    CASES = [
        ("srt://192.0.2.10:9000", "SRT"), ("SRT://:9000", "SRT"), ("rist://192.0.2.10:8000", "RIST"),
        ("rtp://239.1.2.3:5000", "RTP multicast"), ("rtp://192.0.2.10:5000", "RTP"), ("rtp://223.255.255.255:1", "RTP"),
        ("rtp://224.0.0.1:1", "RTP multicast"), ("udp://239.255.0.1:5000", "UDP multicast"), ("udp://240.0.0.1:1", "UDP"),
        ("udp://@233.252.0.1:5000", "UDP multicast"), ("udp://192.0.2.1:5000?buffer_size=1", "UDP"),
        ("udp://[ff3e::8000:1]:5000", "UDP multicast"), ("rtp://[FF15::1]:5000", "RTP multicast"),
        ("udp://[2001:db8::1]:5000", "UDP"), ("udp://:5000", "UDP"), ("hls://example.org/a", "HLS"), ("", ""), ("nonsense", ""),
    ]

    def test_table(self):
        out = simple(f"{j([u for u, _ in self.CASES])}.map((u) => X.inputType(u).label)")
        self.assertEqual(out, [label for _, label in self.CASES])

    def test_tooltips(self):
        out = simple("""[X.inputType('srt://192.0.2.1:1', 'listener', true), X.inputType('srt://192.0.2.1:1', 'caller', false),
          X.inputType('rist://192.0.2.1:1', 'caller', false), X.inputType('udp://239.1.1.1:1')].map((t) => t.title)""")
        self.assertEqual(out, ["SRT listener: the sender calls this server. Encrypted.",
                               "SRT caller: this server calls the sender. Not encrypted.",
                               "RIST caller: this server calls the sender", "UDP sent to a multicast group"])

    def test_no_address_and_no_passphrase(self):
        urls = ["srt://user:S3cretPass@192.0.2.10:9000?passphrase=S3cretPass99&streamid=S3cretPass",
                "rist://192.0.2.10:8000?secret=S3cretPass"]
        text = j(simple(f"{j(urls)}.map((u) => X.inputType(u, 'caller', true))"))
        self.assertNotIn("S3cret", text)
        self.assertNotIn("192.0.2", text)

    def test_label_is_on_the_cards_and_in_the_details(self):
        self.assertIn("${typeChip(s)}</div>${siStatus.badge(", function("streamCard"))  # `head`: both views
        self.assertIn("<h2>${esc(s.name)}${typeChip(s)}</h2>", function("openStreamDetails"))


LIST = [{"id": "a", "name": "Alpha", "url": "udp://239.1.1.1:1", "status": "running", "rank": 0},
        {"id": "b", "name": "Bravo", "url": "srt://192.0.2.1:1", "status": "connecting", "rank": 3},
        {"id": "c", "name": "Charlie spare", "url": "udp://192.0.2.1:2", "status": "disabled", "rank": 0},
        {"id": "d", "name": "Delta spare", "url": "udp://192.0.2.1:3", "status": "disabled", "rank": 5}]
RANK = "(s) => s.rank"


class Filters(unittest.TestCase):
    def test_three_filters_and_their_numbers(self):
        out = simple(f"""[X.filterCounts({j(LIST)}, {RANK}),
          ['active', 'attention', 'inactive'].map((f) => X.filterChannels({j(LIST)}, f, '', {RANK}).map((s) => s.id)),
          X.filterChannels({j(LIST)}, 'inactive', 'delta', {RANK}).map((s) => s.id)]""")
        self.assertEqual(out[0], {"active": 2, "attention": 1, "inactive": 2})
        self.assertEqual(out[1], [["a", "b"], ["b"], ["c", "d"]])  # no signal stays Active; a switched-off one is never Attention
        self.assertEqual(out[2], ["d"])

    def test_search_that_finds_only_inactive(self):
        out = simple(f"[X.emptyFilter({j(LIST)}, 'active', 'spare'), X.emptyFilter({j(LIST)}, 'active', 'charlie')]")
        self.assertEqual(out[0]["title"], "No active channel matches. 2 inactive channels do.")
        self.assertEqual(out[1]["title"], "No active channel matches. 1 inactive channel does.")
        self.assertTrue(all(e["showInactive"] for e in out))

    def test_all_switched_off_and_other_empty_states(self):
        off = [s for s in LIST if s["status"] == "disabled"]
        out = simple(f"""[X.emptyFilter({j(off)}, 'active', ''), X.emptyFilter([], 'active', ''),
          X.emptyFilter({j(LIST)}, 'active', 'zzz'), X.emptyFilter({j(LIST[:2])}, 'inactive', '')]""")
        self.assertEqual(out[0], {"title": "All channels are switched off.", "text": "", "showInactive": True})
        self.assertEqual([e["title"] for e in out[1:]],
                         ["No channels configured", "No channels match these filters", "No channel is switched off."])
        self.assertEqual([e["showInactive"] for e in out[1:]], [False, False, False])

    def test_timeline_list_has_inactive_last(self):
        html = simple(f"X.channelOptions({j([LIST[2], LIST[0], {**LIST[1], 'name': '<B>'}])})")
        self.assertEqual(html, '<option value="a">Alpha</option><option value="b">&lt;B&gt;</option>'
                               '<optgroup label="Inactive"><option value="c">Charlie spare</option></optgroup>')
        self.assertNotIn("optgroup", simple(f"X.channelOptions({j(LIST[:2])})"))

    def test_page(self):
        self.assertEqual(re.findall(r'data-filter="(\w+)"', INDEX), ["active", "attention", "inactive"])
        self.assertIn("streamFilter: 'active',", APP)
        self.assertIn("`${counts.ok} / ${filterCount.active}`", APP)
        self.assertIn("It is now under Inactive.", APP)


INPUTS = [{"id": "gone", "name": "Old", "enabled": False, "removed": True},
          {"id": "off", "name": "Off", "enabled": False, "removed": False},
          {"id": "news/1, hd", "name": "News", "enabled": True, "removed": False},
          {"id": "b", "name": "Bravo", "enabled": True, "removed": False},
          {"id": "c", "name": "Charlie", "enabled": True, "removed": False}]


class Reports(unittest.TestCase):
    def test_active_then_inactive_then_removed(self):
        self.assertEqual(reports(f"P.channelOrder({j(INPUTS)}).map((i) => i.name)"), ["News", "Bravo", "Charlie", "Off", "Old"])

    def test_chosen_with_nothing_ticked(self):
        scopes = [{"all": True}, {"all": False, "inputs": [], "sets": []}, {"all": False, "inputs": ["b"], "sets": []},
                  {"all": False, "inputs": [], "sets": ["s"]}]
        self.assertEqual(reports(f"{j(scopes)}.map(P.scopeProblem)"), ["", "Choose at least one channel", "", ""])
        for name in ("saveReport", "runReport", "exportReport", "printReport", "sendReportNow"):
            body = REPORTS[REPORTS.index(f"function {name}("):]
            self.assertIn("channelsChosen()", body[:body.index("\n  }\n")], name)

    def test_heading_with_0_1_3_and_12_channels(self):
        def line(inputs, sets=()):
            return reports(f"P.scopeLine({j({'all': False, 'inputs': inputs, 'sets': list(sets)})}, {j(INPUTS)}, "
                           f"[{{id: 's', inputs: ['b', 'c']}}])")
        self.assertEqual(reports(f"P.scopeLine({{all: true}}, {j(INPUTS)}, [])"), "All channels")
        self.assertEqual(line([]), "All channels")  # how the server reads an empty choice in an old saved report
        self.assertEqual(line(["b"]), "Bravo")
        self.assertEqual(line(["news/1, hd", "b", "c"]), "News, Bravo, Charlie")
        self.assertEqual(line(["b"], ["s"]), "Bravo, Charlie")
        self.assertEqual(line([str(n) for n in range(12)]), "12 channels")
        self.assertIn("scopeLine(m.scope, RP.inputs, RP.sets)", REPORTS)

    def test_deep_links_with_ids_that_need_encoding(self):
        one = run("process.stdout.write(JSON.stringify('#reports/channel/' + encodeURIComponent('news/1, hd')))")
        self.assertEqual(one, "#reports/channel/news%2F1%2C%20hd")
        out = reports(f"""[P.parseLink({j(one)}), P.parseLink('#reports/channels/' + ['news/1, hd', 'b'].map(encodeURIComponent).join(',')),
          P.parseLink('#reports/0123456789abcdef'), P.parseLink('#reports'), P.parseLink('#reports/channel/%E0%A4'),
          P.parseLink('#reports/channel/')]""")
        self.assertEqual(out, [{"ids": ["news/1, hd"]}, {"ids": ["news/1, hd", "b"]}, {"run": "0123456789abcdef"},
                               None, None, None])
        self.assertIn("`#reports/channel/${encodeURIComponent(id)}`", APP)

    def test_report_of_one_channel_for_the_last_24_hours(self):
        out = reports(f"""[P.reportFor(['news/1, hd'], {j(INPUTS)}, {{range: {{preset: 'last_24h'}}}}),
          P.reportFor(['b', 'nope', 'c'], {j(INPUTS)}, {{}}), P.reportFor(['nope'], {j(INPUTS)}, {{}})]""")
        self.assertEqual(out[0], {"range": {"preset": "last_24h"}, "name": "News report",
                                  "scope": {"all": False, "inputs": ["news/1, hd"], "sets": []}})
        self.assertEqual((out[1]["name"], out[1]["scope"]["inputs"]), ("2 channels report", ["b", "c"]))
        self.assertIsNone(out[2])
        self.assertIn("preset: 'last_24h'", REPORTS)

    def test_report_buttons_and_the_editor(self):
        card = function("streamCard")
        self.assertEqual(card.count('data-act="report"'), 2)  # Expert: switched on and switched off
        self.assertIn('data-detail-action="report"', function("openStreamDetails"))
        for needle in ("<legend>Report for</legend>", "All channels", "Chosen channels", "Select shown", 'data-pick="clear"'):
            self.assertIn(needle, REPORTS)
        self.assertLess(REPORTS.index("<legend>Report for</legend>"), REPORTS.index('<label>Period<select name="preset">'))
        self.assertEqual(reports("[P.chosenText(3, 0), P.chosenText(0, 2)]"), ["3 chosen", "0 chosen · 2 sets"])


class SrtCause(unittest.TestCase):
    def cause(self, answers, calls, lib="const siLinkLoss = { summary: (c, p) => `${p}: ${c.totals.link} s from the link` };"):
        block = APP[APP.index("const SRT_CAUSE = "):APP.index("async function showSrtOnTimeline")]
        return run(f"""{lib}
const box = {{ hidden: true, classList: {{ add: () => (box.hidden = true), toggle: (c, on) => (box.hidden = on) }} }};
const text = {{ textContent: '' }}, range = {{ value: '3600' }};
const $ = (s) => ({{ '#srt-cause': box, '#srt-cause-text': text, '#srt-range': range }})[s];
const SRT = {{ id: 'a b' }}; const asked = []; const answers = {j(answers)};
const windowQuery = (w) => `since=${{w.since}}&until=${{w.until}}`;
const fetch = async (path) => {{ asked.push(path); const a = answers.shift(); return {{ status: a[0], ok: a[0] < 300, json: async () => a[1] }}; }};
{block}
(async () => {{ const out = []; {calls} process.stdout.write(JSON.stringify([out, asked])); }})();""")

    OK = [200, {"protocol": "srt", "causes": {"available": True, "totals": {"link": 0}}}]
    CALL = "await renderSrtCause(SRT.id, {since: 1, until: 2}); out.push([box.hidden, text.textContent]);"

    def test_one_line_asked_once_per_window(self):
        out, asked = self.cause([self.OK], self.CALL * 2)
        self.assertEqual(out, [[False, "srt: 0 s from the link"]] * 2)
        self.assertEqual(asked, ["/api/link-loss?channel=a%20b&since=1&until=2"])

    def test_404_is_not_asked_again_and_shows_nothing(self):
        out, asked = self.cause([[404, {}]], self.CALL + "SRT.id = 'z';" + self.CALL)
        self.assertEqual(out, [[True, ""], [True, ""]])
        self.assertEqual(len(asked), 1)

    def test_long_window_and_missing_library(self):
        long = [200, {"protocol": "srt", "causes": {"available": False, "reason": "range"}}]
        self.assertIn("7 days or less", self.cause([long], self.CALL)[0][0][1])
        self.assertEqual(self.cause([], self.CALL, lib="")[1], [])  # package B not there: nothing asked


class Page(unittest.TestCase):
    def test_new_files_are_loaded_in_order(self):
        self.assertLess(INDEX.index('href="/styles.css"'), INDEX.index('href="/ui/timeline.css"'))
        self.assertLess(INDEX.index('src="/ui/link-loss.js"'), INDEX.index('src="/app.js"'))

    def test_no_duplicate_ids(self):
        ids = re.findall(r'\sid="([^"]+)"', INDEX)
        self.assertEqual(sorted({i for i in ids if ids.count(i) > 1}), [])
        for ident in ("srt-cause", "srt-cause-text", "srt-cause-show", "filter-active-count", "filter-inactive-count"):
            self.assertIn(ident, ids)


if __name__ == "__main__":
    unittest.main()
