"""Cycle 30 WP2 UI (docs/design/cycle30-multi-capture.md section 7, archive/cycles-0-25:docs/cycle30-wp2-implementation.md): offline checks of the
multi-stream capture dialog, the Group captures strip, the group views of the file lists, and the markup/CSS.

There is no browser in the unit-test environment: the pure model of static/app.js (the C30-MODEL block and the
file-group helpers next to fileOptions) runs under node against stubbed globals and a fake API, the markup is parsed
with html.parser. The DOM glue is thin and was also driven by hand against a fake backend (see the implementation doc).

Run: PYTHONPATH=src python -m unittest discover -s tests/cycle30/ui -t .
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
JS = (STATIC / "app.js").read_text()
INDEX = (STATIC / "index.html").read_text()
CSS = (STATIC / "styles.css").read_text()

FILES = JS[JS.index("const fileOptionLabel"):JS.index("async function loadFiles()")]
MODEL = JS[JS.index("/* C30-MODEL:BEGIN */"):JS.index("/* C30-MODEL:END */")]

PRELUDE = r"""
const esc = (s) => String(s ?? '').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;');
const PQ_ROLES = {reference: 'Reference'}; const mediaName = (f) => f.meta.title;
const fmtBytes = (n) => n == null ? '—' : n >= 1e9 ? (n / 1e9).toFixed(1) + ' GB' : n >= 1e6 ? (n / 1e6).toFixed(0) + ' MB' : n + ' B';
const fmtRate = (n) => (n / 1e6).toFixed(1) + ' Mb/s';
const fmtSec = (s) => `${String(Math.floor(s / 3600)).padStart(2, '0')}:${String(Math.floor((s % 3600) / 60)).padStart(2, '0')}:${String(Math.floor(s % 60)).padStart(2, '0')}.000`;
const fmtTime = (t) => 'T' + t;
const state = {files: [], streams: []};
"""


def run_js(body: str):
    script = f"{PRELUDE}\n{FILES}\n{MODEL}\n(async () => {{\n{body}\n}})().catch((e) => {{ console.error(e); process.exit(1); }});"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def stream(sid, name=None, **kw):
    s = {"id": sid, "name": name or sid.upper(), "url": f"udp://239.1.1.{len(sid)}:5000", "status": "running",
         "capture_seconds": 30, "metrics": {"bitrate_bps": 10e6}, "thumbnail": {"eligible": True}}
    s.update(kw)
    return s


def member_file(name, gid, index, label, title="NHL feed", size=100):
    return {"path": f"/c/{name}", "name": name, "size": size, "root": "captures", "root_label": "Captures", "deletable": True,
            "meta": {"title": f"{title} · {label}", "origin": {"kind": "capture", "v": 1, "group": {
                "id": gid, "name": title, "mode": "manual", "index": index, "label": label, "size": 2, "t0": 1795625700,
                "members": [{"index": 0, "stream_id": "la", "label": "Source", "name": "la-x-g7f3a9c.ts"},
                            {"index": 1, "stream_id": "out", "label": "Output", "name": "out-x-g7f3a9c.ts"}]}}}}


class Static(unittest.TestCase):
    @unittest.skipUnless(shutil.which("node"), "node is not installed")
    def test_script_parses(self):
        self.assertEqual(subprocess.run(["node", "--check", str(STATIC / "app.js")], capture_output=True).returncode, 0)

    def test_markup_ids_and_defaults(self):
        class C(HTMLParser):
            def __init__(self):
                super().__init__()
                self.tags = {}

            def handle_starttag(self, tag, attrs):
                a = dict(attrs)
                if "id" in a:
                    self.tags[a["id"]] = (tag, a)

        c = C()
        c.feed(INDEX)
        for key in ("capture-streams", "cs-group", "cs-chips", "cs-add", "cs-picker", "cs-search", "cs-list", "cs-summary",
                    "cs-onstop", "cs-watch", "cs-note", "group-captures", "group-captures-body", "group-live", "analyze-group",
                    "group-delete-dialog", "gd-one", "gd-all", "gd-cancel", "cs-label-list"):
            self.assertIn(key, c.tags, key)
        # single capture looks as today: every group control is hidden until capabilities say yes and a companion is added
        for key in ("capture-streams", "cs-group", "cs-picker", "cs-summary", "cs-onstop", "cs-watch", "cs-note", "group-captures", "analyze-group"):
            self.assertIn("hidden", c.tags[key][1]["class"].split(), key)
        search = c.tags["cs-search"][1]
        self.assertEqual(search["role"], "combobox")
        self.assertEqual(search["aria-controls"], "cs-list")
        self.assertEqual(search["aria-expanded"], "false")
        self.assertEqual(c.tags["cs-list"][1]["role"], "listbox")
        self.assertEqual(c.tags["cs-add"][1]["aria-controls"], "cs-picker")
        self.assertEqual(c.tags["cs-summary"][1]["aria-live"], "polite")
        self.assertEqual(c.tags["group-live"][1]["aria-live"], "polite")

    def test_capabilities_endpoint_and_no_hard_dependency(self):
        self.assertIn("/api/capture/capabilities", JS)
        self.assertIn("capSupportsGroups", JS)

    def test_delete_group_uses_the_existing_endpoint(self):
        self.assertNotIn("/api/capture/group", JS)
        self.assertIn("f.delete_api || '/api/capture'", JS)

    def test_css_mobile_rules(self):
        block = CSS[CSS.index("Cycle 30: multi-stream"):]
        self.assertIn("@media (max-width: 600px)", block)
        self.assertIn("max-height: 40vh", block)
        self.assertNotRegex(block, r"#[0-9a-fA-F]{3,6}\b")  # theme variables only

    def test_existing_single_capture_strings_unchanged(self):
        for text in ('<button data-act="stop" class="danger">■ Stop recording</button>', "Recording ${r.name} started", "Trigger armed",
                     "{ trigger: 'Arm trigger', buffer: 'Save snapshot' }[mode] || 'Start'"):
            self.assertIn(text, JS)


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class FixesD1D3(unittest.TestCase):
    def test_toast_reads_flat_trigger_fields(self):
        """D1: the trigger summary (toast) reads pre_s/post_s from the top level of the arm response."""
        fn = JS[JS.index("${fmtDur(t.pre_s)} before"):][:120]
        self.assertIn("t.post_s", fn)
        gw = (ROOT / "services/probe-gateway/src/probe_gateway/groups.py").read_text()
        self.assertIn('.get("trigger")', gw)

    def test_file_select_fits_375px(self):
        """D3: the 420px cap of .file-select is lifted inside the max-width 600px block."""
        blocks = re.findall(r"@media \(max-width: 600px\) \{(.*?)\n\}", CSS, re.S)
        self.assertTrue(any(re.search(r"\.file-select\s*\{[^}]*max-width:\s*100%", b) for b in blocks))


class Capabilities(unittest.TestCase):
    def test_supported_and_cached_shape(self):
        out = run_js("""
const caps = {groups: true, version: 1, max_members: 4};
console.log(JSON.stringify({ok: await loadCaptureCaps(async (u) => { if (u !== '/api/capture/capabilities') throw new Error(u); return caps; }), max: capMax(caps)}));""")
        self.assertTrue(out["ok"]["groups"])
        self.assertEqual(out["max"], 4)

    def test_old_server_404_hides_the_control(self):
        out = run_js("""
console.log(JSON.stringify({a: await loadCaptureCaps(async () => { throw new Error('Not Found'); }), b: await loadCaptureCaps(async () => ({groups: false})),
  c: await loadCaptureCaps(async () => ({})), view: captureGroupView({main: 'la', companions: [], label: ''}, [], null, {mode: 'record', durationS: 900}).supported}));""")
        self.assertEqual((out["a"], out["b"], out["c"], out["view"]), (None, None, None, False))

    def test_max_members_is_clamped(self):
        out = run_js("console.log(JSON.stringify([capMax({max_members: 99}), capMax({max_members: 1}), capMax({})]))")
        self.assertEqual(out, [8, 2, 4])

    def test_free_space_comes_from_the_captures_disk(self):
        out = run_js("""
const health = {disks: [{label: 'Database', free_bytes: 5}, {label: 'Captures', free_bytes: 412e9}]};
console.log(JSON.stringify([await loadCaptureFree(async () => health), await loadCaptureFree(async () => { throw new Error('x'); })]));""")
        self.assertEqual(out[0]["bytes"], 412e9)
        self.assertIsNone(out[1])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Picker(unittest.TestCase):
    STREAMS = [stream("la", "LA-SPORTS1"), stream("out", "LA-SPORTS1-out"), stream("bk", "LA-SPORTS1-backup", status="error"),
               stream("ny", "NY-1", recording={"elapsed_s": 5}), stream("sf", "SF-2", capture_seconds=20, metrics={}),
               stream("mp", "MPTS-1", thumbnail={"eligible": False, "reason": "MPTS: 3 programs"}), stream("off", "OFF", status="disabled")]

    def options(self, companions=(), query="", caps='{max_members: 4}'):
        return run_js(f"""
const grp = {{main: 'la', label: '', companions: {json.dumps([{"stream_id": c} for c in companions])}}};
console.log(JSON.stringify(companionOptions({json.dumps(self.STREAMS)}, grp, {caps}, {json.dumps(query)})));""")

    def test_main_is_excluded_and_blocking_reasons_are_given(self):
        opts = {o["id"]: o for o in self.options()}
        self.assertNotIn("la", opts)
        self.assertFalse(opts["out"]["disabled"])
        self.assertEqual(opts["bk"]["reason"], "not running")
        self.assertEqual(opts["off"]["reason"], "not running")
        self.assertEqual(opts["ny"]["reason"], "recording now")
        self.assertEqual(opts["ny"]["state"], "recording now")
        self.assertTrue(opts["ny"]["disabled"])

    def test_informational_notes_never_block(self):
        opts = {o["id"]: o for o in self.options()}
        self.assertFalse(opts["sf"]["disabled"])
        self.assertTrue(any('limited to 20 s' in n for n in opts["sf"]["notes"]))
        self.assertTrue(any("no bitrate yet" in n for n in opts["sf"]["notes"]))
        self.assertFalse(opts["mp"]["disabled"])
        self.assertTrue(any("MPTS vs SPTS" in n for n in opts["mp"]["notes"]))
        self.assertEqual(opts["out"]["notes"], [])

    def test_enabled_rows_sort_first_and_search_filters_by_name_id_and_address(self):
        names = [o["id"] for o in self.options()]
        self.assertEqual(names[-3:], sorted(["bk", "ny", "off"], key=lambda i: next(s["name"] for s in self.STREAMS if s["id"] == i)))
        self.assertEqual([o["id"] for o in self.options(query="backup")], ["bk"])
        self.assertEqual([o["id"] for o in self.options(query="MPTS")], ["mp"])
        self.assertEqual([o["id"] for o in self.options(query="udp://239.1.1.3")], ["out", "off"])  # "out" and "off" share the 3-letter address
        self.assertEqual(self.options(query="zzz"), [])

    def test_limit_disables_everything_with_a_reason(self):
        opts = self.options(companions=["out", "sf"], caps="{max_members: 3}")
        self.assertTrue(all(o["disabled"] for o in opts))
        self.assertIn("a group can have at most 3 streams", {o["id"]: o for o in opts}["mp"]["reason"])
        self.assertEqual({o["id"]: o for o in opts}["out"]["reason"], "already added")

    def test_listbox_html_is_accessible(self):
        out = run_js(f"""
const opts = companionOptions({json.dumps(self.STREAMS)}, {{main: 'la', companions: []}}, {{max_members: 4}}, '');
console.log(JSON.stringify({{html: pickerHtml(opts, 1, 'cs-opt'), empty: pickerHtml([], -1, 'cs-opt')}}));""")
        html = out["html"]
        self.assertIn('role="option"', html)
        self.assertIn('id="cs-opt-1"', html)
        self.assertIn('aria-selected="true"', html)
        self.assertIn('aria-disabled="true"', html)
        self.assertRegex(html, r'aria-label="NY-1[^"]*recording now"')
        self.assertIn("No channel matches", out["empty"])

    def test_keyboard_model(self):
        out = run_js("""
const options = [{id: 'a', disabled: false}, {id: 'b', disabled: true}, {id: 'c', disabled: false}];
const k = (key, st) => pickerKey(key, Object.assign({options, active: -1, query: '', chips: 0}, st));
console.log(JSON.stringify({
  down0: k('ArrowDown', {}), down1: k('ArrowDown', {active: 0}), wrap: k('ArrowDown', {active: 2}), up: k('ArrowUp', {active: 2}), upFromNone: k('ArrowUp', {}),
  enter: k('Enter', {active: 2}), enterNone: k('Enter', {}), enterDisabled: k('Enter', {active: 1}), esc: k('Escape', {}),
  bs: k('Backspace', {chips: 2}), bsText: k('Backspace', {chips: 2, query: 'x'}), bsNone: k('Backspace', {}), other: k('a', {}),
  allDisabled: pickerKey('ArrowDown', {options: [{disabled: true}], active: -1, query: '', chips: 0})}));""")
        self.assertEqual(out["down0"], {"type": "move", "index": 0})
        self.assertEqual(out["down1"], {"type": "move", "index": 2})  # skips the disabled row
        self.assertEqual(out["wrap"], {"type": "move", "index": 0})
        self.assertEqual(out["up"], {"type": "move", "index": 0})
        self.assertEqual(out["upFromNone"], {"type": "move", "index": 2})
        self.assertEqual(out["enter"], {"type": "add", "id": "c"})
        self.assertEqual(out["enterNone"], {"type": "none"})
        self.assertEqual(out["enterDisabled"], {"type": "none"})
        self.assertEqual(out["esc"], {"type": "close"})
        self.assertEqual(out["bs"], {"type": "removeLast"})
        self.assertIsNone(out["bsText"])
        self.assertIsNone(out["bsNone"])
        self.assertIsNone(out["other"])
        self.assertIsNone(out["allDisabled"])

    def test_chips_carry_aria_labels(self):
        out = run_js(f"""
console.log(JSON.stringify(chipsHtml({{main: 'la', label: 'Source', companions: [{{stream_id: 'out', label: 'Output'}}]}}, {json.dumps(self.STREAMS)})));""")
        self.assertIn('aria-label="Label for LA-SPORTS1-out"', out)
        self.assertIn('aria-label="Remove companion LA-SPORTS1-out"', out)
        self.assertIn('value="Source"', out)
        self.assertEqual(out.count("data-cs-remove"), 1)  # the main stream cannot be removed


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class SummaryAndRequest(unittest.TestCase):
    def view(self, companions, mode="record", duration=900, free=None, include_buffer=False, streams=None, caps="{max_members: 4}"):
        streams = streams or [stream("la", "LA", metrics={"bitrate_bps": 10e6}), stream("out", "OUT", metrics={"bitrate_bps": 10.4e6})]
        return run_js(f"""
const grp = {{main: 'la', label: '', watch: 'main', onStop: 'stop_all', free: {json.dumps(free)}, companions: {json.dumps([{"stream_id": c} for c in companions])}}};
console.log(JSON.stringify(captureGroupView(grp, {json.dumps(streams)}, {caps}, {{mode: {json.dumps(mode)}, durationS: {duration}, includeBuffer: {json.dumps(include_buffer)}}})));""")

    def test_single_capture_view_is_untouched(self):
        v = self.view([])
        self.assertFalse(v["grouped"])
        self.assertEqual(v["submit"], "Start")
        self.assertFalse(v["submitDisabled"])
        self.assertEqual(v["summary"], "")
        self.assertEqual(self.view([], "trigger")["submit"], "Arm trigger")
        self.assertEqual(self.view([], "buffer")["submit"], "Save snapshot")

    def test_button_texts(self):
        self.assertEqual(self.view(["out"])["submit"], "Start 2 recordings")
        self.assertEqual(self.view(["out"], "manual")["submit"], "Start 2 recordings")
        self.assertEqual(self.view(["out"], "trigger")["submit"], "Arm trigger on 2 streams")
        self.assertEqual(self.view(["out"], "buffer")["submit"], "Save 2 snapshots")

    def test_fixed_duration_summary(self):
        v = self.view(["out"], free={"bytes": 412e9, "label": "Captures"})
        # 20.4 Mb/s x 900 s / 8 = 2.295 GB
        self.assertEqual(v["summary"], "2 streams · 15 min · about 2.3 GB in total · 412.0 GB free on Captures")
        self.assertFalse(v["over"])

    def test_over_budget_turns_red_and_disables_start(self):
        v = self.view(["out"], duration=3 * 3600 * 4, free={"bytes": 6e9, "label": "Captures"})
        self.assertTrue(v["over"])
        self.assertTrue(v["submitDisabled"])
        # 20.4 Mb/s x 43200 s / 8 = 110.2 GB needed; 6 GB free minus the 2 GiB reserve = 3.9 GB
        self.assertEqual(v["summary"], "About 110.2 GB needed, 3.9 GB free: shorten the duration or remove a stream")

    def test_manual_and_trigger_show_per_hour_and_never_block(self):
        v = self.view(["out"], "manual", free={"bytes": 1e9, "label": "Captures"})
        self.assertIn("per hour (20.4 Mb/s)", v["summary"])
        self.assertFalse(v["submitDisabled"])

    def test_missing_bitrate_is_named(self):
        streams = [stream("la", "LA"), stream("out", "OUT", metrics={})]
        self.assertIn("size estimate excludes OUT", self.view(["out"], streams=streams)["summary"])

    def test_include_buffer_adds_the_shortest_buffer_to_the_estimate(self):
        streams = [stream("la", "LA", capture_seconds=60), stream("out", "OUT", capture_seconds=30)]
        v = self.view(["out"], duration=100, include_buffer=True, streams=streams)
        self.assertEqual(v["rollingS"], 30)
        self.assertIn("about 325 MB", v["summary"])  # 20 Mb/s x 130 s / 8

    def test_fields_visibility_and_add_button(self):
        self.assertTrue(self.view(["out"])["showOnStop"])
        self.assertFalse(self.view(["out"], "buffer")["showOnStop"])
        self.assertTrue(self.view(["out"], "trigger")["showWatch"])
        self.assertFalse(self.view(["out"])["showWatch"])
        self.assertFalse(self.view([])["showNote"])
        self.assertTrue(self.view(["out"])["showNote"])
        v = self.view(["out"], caps="{max_members: 2}")
        self.assertTrue(v["addDisabled"])
        self.assertIn("at most 2", v["addText"])

    def fields(self, mode, grp):
        return run_js(f"console.log(JSON.stringify(captureGroupFields({json.dumps(mode)}, {json.dumps(grp)})))")

    def test_single_request_gets_no_new_fields(self):
        base = {"label": "Source", "watch": "any", "onStop": "continue", "companions": []}
        for mode in ("record", "manual", "trigger", "buffer"):
            self.assertEqual(self.fields(mode, base), {})

    def test_group_request_shapes_follow_section_6(self):
        grp = {"label": "Source", "watch": "any", "onStop": "continue",
               "companions": [{"stream_id": "out", "label": "Output"}, {"stream_id": "bk", "label": ""}]}
        record = self.fields("record", grp)
        self.assertEqual(record, {"label": "Source", "companions": [{"stream_id": "out", "label": "Output"}, {"stream_id": "bk"}],
                                  "group": {"on_member_stop": "continue"}})
        self.assertEqual(self.fields("manual", grp), record)
        self.assertEqual(self.fields("trigger", grp)["group"], {"watch": "any", "on_member_stop": "continue"})
        self.assertNotIn("group", self.fields("buffer", grp))
        self.assertEqual(len(self.fields("buffer", grp)["companions"]), 2)
        self.assertNotIn("label", self.fields("record", dict(grp, label="")))


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Strip(unittest.TestCase):
    def grp(self, index, label, **kw):
        g = {"id": "g7f3a9c", "index": index, "size": 2, "label": label, "name": "NHL feed", "t0": 1, "on_member_stop": "stop_all",
             "role": "leader" if index == 0 else "follower", "siblings": ["out" if index == 0 else "la"]}
        g.update(kw)
        return g

    def model(self, streams):
        return run_js(f"console.log(JSON.stringify(groupStripModel({json.dumps(streams)})))")

    def recording_streams(self):
        return [stream("la", "NEWS1", recording={"elapsed_s": 252, "duration_s": 900, "bytes": 412e6, "group": self.grp(0, "Source")}),
                stream("out", "LA-SPORTS1-out", metrics={"bitrate_bps": 8e6}, recording={"elapsed_s": 252, "duration_s": 900, "bytes": 228e6, "no_data_s": 6.2, "group": self.grp(1, "Output")})]

    def test_single_recordings_make_no_strip(self):
        self.assertEqual(self.model([stream("la", recording={"elapsed_s": 1, "bytes": 5}), stream("out")]), [])

    def test_recording_group_is_one_entry_with_member_rows(self):
        groups = self.model(self.recording_streams())
        self.assertEqual(len(groups), 1)
        g = groups[0]
        self.assertEqual((g["kind"], g["name"], g["size"], g["bytes"], g["elapsed_s"], g["duration_s"]), ("rec", "NHL feed", 2, 640e6, 252, 900))
        self.assertEqual([m["label"] for m in g["members"]], ["Source", "Output"])
        self.assertEqual([m["word"] for m in g["members"]], ["recording", "no data for 6 s"])
        self.assertEqual([m["tone"] for m in g["members"]], ["ok", "warn"])

    def test_html_has_one_stop_all_and_words_not_only_colours(self):
        out = run_js(f"console.log(JSON.stringify(groupStripHtml(groupStripModel({json.dumps(self.recording_streams())}))))")
        self.assertEqual(out.count("data-group-act=\"stop-group\""), 1)
        self.assertIn("■ Stop all", out)
        self.assertIn("00:04:12 / 00:15:00", out)
        self.assertIn("no data for 6 s", out)
        self.assertIn("2 streams", out)
        self.assertIn('data-group="g7f3a9c"', out)

    def test_member_that_stopped_early_shows_the_reason(self):
        streams = self.recording_streams()
        del streams[1]["recording"]
        streams[1]["last_recording"] = {"reason": "size limit 50.0 GiB reached", "group": self.grp(1, "Output", on_member_stop="continue")}
        streams[0]["recording"]["group"]["on_member_stop"] = "continue"
        g = self.model(streams)[0]
        word = g["members"][1]["word"]
        self.assertEqual(word, "stopped: size limit 50.0 GiB reached — the others keep recording")
        self.assertEqual(g["members"][1]["tone"], "bad")

    def test_armed_group(self):
        trg = lambda i, lab, **k: {"scte35": True, "fired": 1, "group": self.grp(i, lab, **k)}
        streams = [stream("la", "NEWS1", trigger=trg(0, "Source", siblings=["out", "bk"], size=3)),
                   stream("out", "LA-SPORTS1-out", trigger=trg(1, "Output", siblings=["la", "bk"], size=3)),
                   stream("bk", "Backup")]
        g = self.model(streams)[0]
        self.assertEqual(g["kind"], "armed")
        self.assertEqual(g["size"], 3)
        self.assertEqual([m["word"] for m in g["members"]], ["watching", "follows", "not armed (restarted)"])
        html = run_js(f"console.log(JSON.stringify(groupStripHtml(groupStripModel({json.dumps(streams)}))))")
        self.assertIn("Disarm all", html)
        self.assertIn("ARMED", html)

    def test_saved_toast_text(self):
        out = run_js("""console.log(JSON.stringify([
  groupSavedText({group: {members: [{name: 'a', bytes: 412e6, analysis_id: 1000123}, {name: 'b', bytes: 228e6, analysis_id: 1000124}]}}),
  groupSavedText({group: {members: [{name: 'a', bytes: 5}, {name: 'b', bytes: 5}]}}), groupSavedText({name: 'x'})]))""")
        self.assertEqual(out[0], "Group saved: 2 files (640 MB); analyses #1000123, #1000124 started")
        self.assertEqual(out[1], "Group saved: 2 files (10 B)")
        self.assertIsNone(out[2])

    def test_card_note(self):
        out = run_js("console.log(JSON.stringify([groupNote(undefined), groupNote({name: 'NHL feed', label: 'Output', index: 1, size: 2}), groupNote({id: 'g1', index: 0, size: 3})]))")
        self.assertEqual(out, ["", " · group NHL feed (Output, 2 of 2)", " · group g1 (1 of 3)"])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Files(unittest.TestCase):
    def test_member_detection_from_origin_and_name(self):
        out = run_js(f"""
const f = {json.dumps(member_file("la-x-g7f3a9c.ts", "g7f3a9c", 0, "Source"))};
console.log(JSON.stringify([fileGroup(f), fileGroup({{name: 'in-20261125-rec-manual-gabcdef.ts', meta: {{}}}}), fileGroup({{name: 'a-rec-900s.ts', meta: {{origin: {{}}}}}}),
  fileGroup({{name: 'a.ts', meta: {{origin: {{kind: 'upload', group: {{id: 'x'}}}}}}}})]));""")
        self.assertEqual((out[0]["id"], out[0]["label"], out[0]["index"], out[0]["size"], out[0]["derived"]), ("g7f3a9c", "Source", 0, 2, False))
        self.assertEqual((out[1]["id"], out[1]["derived"], out[1]["label"]), ("gabcdef", True, ""))
        self.assertIsNone(out[2])
        self.assertIsNone(out[3])

    def test_group_stays_together_in_the_analyzer_select_with_a_header(self):
        files = [{"path": "/c/s1.ts", "name": "s1.ts", "size": 1, "root": "captures", "root_label": "Captures", "meta": {}}, member_file("out-x-g7f3a9c.ts", "g7f3a9c", 1, "Output", size=228),
                 {"path": "/c/s2.ts", "name": "s2.ts", "size": 1, "root": "captures", "root_label": "Captures", "meta": {}}, member_file("la-x-g7f3a9c.ts", "g7f3a9c", 0, "Source", size=412)]
        out = run_js(f"console.log(JSON.stringify(fileOptions({json.dumps(files)}, true, true)))")
        order = re.findall(r'<option value="([^"]*)"', out)
        # s1 first (its place), then the group header, then Source before Output, then s2
        self.assertEqual(order, ["/c/s1.ts", "", "/c/la-x-g7f3a9c.ts", "/c/out-x-g7f3a9c.ts", "/c/s2.ts"])
        self.assertIn('<option value="" disabled>Group · NHL feed · T1795625700 · 2 files · 640 B</option>', out)
        self.assertIn("412 B · group NHL feed", out)  # the composed title already carries the label

    def test_inspector_picker_has_no_header_but_the_group_hint(self):
        files = [member_file("la-x-g7f3a9c.ts", "g7f3a9c", 0, "Source"), member_file("out-x-g7f3a9c.ts", "g7f3a9c", 1, "Output")]
        out = run_js(f"console.log(JSON.stringify(fileOptions({json.dumps(files)}, false)))")
        self.assertNotIn("disabled", out)
        self.assertIn("100 B · group NHL feed", out)
        plain = member_file("out-x-g7f3a9c.ts", "g7f3a9c", 1, "Output")
        plain["meta"]["title"] = ""  # no composed title (older file): the label chip is added to the option
        out = run_js(f"console.log(JSON.stringify(fileOptions([{json.dumps(plain)}], false)))")
        self.assertIn("100 B · Output · group NHL feed", out)

    def test_plain_files_render_exactly_as_before(self):
        files = [{"path": "/c/a.ts", "name": "a.ts", "size": 7, "root": "captures", "root_label": "Captures", "meta": {"title": "T", "reference": "R"}}]
        out = run_js(f"console.log(JSON.stringify(fileOptions({json.dumps(files)}, false, true)))")
        self.assertEqual(out, '<option value="/c/a.ts">T [R] · a.ts · 7 B</option>')

    def test_analyzer_group_bar(self):
        files = [member_file("la-x-g7f3a9c.ts", "g7f3a9c", 0, "Source"), member_file("out-x-g7f3a9c.ts", "g7f3a9c", 1, "Output")]
        out = run_js(f"""
const files = {json.dumps(files)};
console.log(JSON.stringify([analyzeGroupBarHtml(files[1], files, new Set()), analyzeGroupBarHtml(files[1], files, new Set(['g7f3a9c'])),
  analyzeGroupBarHtml(files[1], [files[1]], new Set()), analyzeGroupBarHtml({{name: 'a.ts', meta: {{}}}}, files, new Set())]));""")
        self.assertIn("Open both in Video Inspector", out[0])
        self.assertIn("Delete group…", out[0])
        self.assertNotRegex(out[0], r"disabled")
        self.assertIn('data-group-delete="/c/out-x-g7f3a9c.ts" disabled', out[1])  # still recording
        self.assertIn('data-group-both="/c/out-x-g7f3a9c.ts" disabled', out[2])  # sibling deleted
        self.assertEqual(out[3], "")

    def test_report_line_and_sibling_deleted(self):
        files = [member_file("la-x-g7f3a9c.ts", "g7f3a9c", 0, "Source"), member_file("out-x-g7f3a9c.ts", "g7f3a9c", 1, "Output")]
        out = run_js(f"""
const files = {json.dumps(files)};
console.log(JSON.stringify([reportGroupLine(files[1], files), reportGroupLine(files[1], [files[1]]), reportGroupLine({{name: 'a.ts', meta: {{}}}}, files)]));""")
        self.assertIn("Part of group <b>NHL feed</b> (Output, 2 of 2)", out[0])
        self.assertIn("sibling: <span class=\"mono\">la-x-g7f3a9c.ts</span>", out[0])
        self.assertIn("open report", out[0])
        self.assertIn("open both in Video Inspector", out[0])
        self.assertIn("Source deleted", out[1])
        self.assertNotIn("open report", out[1])
        self.assertEqual(out[2], "")

    def test_inspector_sibling_hint(self):
        files = [member_file("la-x-g7f3a9c.ts", "g7f3a9c", 0, "Source"), member_file("out-x-g7f3a9c.ts", "g7f3a9c", 1, "Output")]
        out = run_js(f"""
state.files = {json.dumps(files)};
console.log(JSON.stringify([inspectorSiblingHint(state.files[0], 'a', {{a: {{path: '/c/la-x-g7f3a9c.ts'}}, b: null}}),
  inspectorSiblingHint(state.files[0], 'a', {{a: {{path: '/c/la-x-g7f3a9c.ts'}}, b: {{path: '/c/out-x-g7f3a9c.ts'}}}}), inspectorSiblingHint({{name: 'a.ts', meta: {{}}}}, 'a', {{}})]));""")
        self.assertIn("Sibling:", out[0])
        self.assertIn("(Output)", out[0])
        self.assertIn('data-load-sib="b"', out[0])
        self.assertIn("Load as B", out[0])
        self.assertEqual(out[1], "")  # the sibling is already loaded as B
        self.assertEqual(out[2], "")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Delete(unittest.TestCase):
    def test_one_delete_per_file_in_order_and_a_summary(self):
        out = run_js("""
const calls = [];
const fake = async (url, opts) => { calls.push([url, opts.method, JSON.parse(opts.body).path]); if (calls.length === 2) throw new Error('wait for the running analysis'); return {bytes: 100}; };
const files = [{name: 'a.ts', path: '/c/a.ts'}, {name: 'b.ts', path: '/c/b.ts'}, {name: 'c.ts', path: '/c/c.ts', delete_api: '/api/library/file'}];
const r = await deleteFilesOneByOne(files, fake);
console.log(JSON.stringify({calls, r, text: deleteSummary(r), ok: deleteSummary({done: ['a', 'b'], failed: [], bytes: 200})}));""")
        self.assertEqual(out["calls"], [["/api/capture", "DELETE", "/c/a.ts"], ["/api/capture", "DELETE", "/c/b.ts"], ["/api/library/file", "DELETE", "/c/c.ts"]])
        self.assertEqual(out["r"]["done"], ["a.ts", "c.ts"])
        self.assertEqual(out["text"], "2 deleted, 1 refused: wait for the running analysis")
        self.assertEqual(out["ok"], "Deleted 2 files (200 B)")

    def test_running_group_ids(self):
        out = run_js("console.log(JSON.stringify([...runningGroupIds([{recording: {group: {id: 'g1'}}}, {recording: {}}, {trigger: {group: {id: 'g2'}}}])]))")
        self.assertEqual(out, ["g1"])


class Wiring(unittest.TestCase):
    """The glue that cannot run without a browser: check that it is connected."""

    def test_dialog_hooks(self):
        self.assertIn("captureGroupOpen(id);", JS)
        self.assertIn("renderCaptureGroup(); // cycle 30", JS)
        self.assertIn("...captureGroupFields('trigger', capGroup)", JS)
        self.assertIn("Object.assign(body, captureGroupFields(mode, capGroup));", JS)
        self.assertIn("renderGroupStrip();", JS)
        self.assertIn("renderAnalyzeGroupBar(file);", JS)

    def test_group_stop_always_sends_group_id(self):
        self.assertIn("JSON.stringify({ group_id: gid })", JS)
        self.assertIn("'/api/capture/stop'", JS)
        self.assertIn("'/api/capture/trigger'", JS)

    def test_escape_does_not_close_the_dialog_and_enter_does_not_submit(self):
        body = JS[JS.index("$('#cs-search').addEventListener('keydown'"):][:700]
        self.assertIn("e.preventDefault()", body)
        self.assertIn("e.stopPropagation()", body)

    def test_report_and_inspector_use_the_helpers(self):
        self.assertIn("${reportGroupLine(file, state.files)}", JS)
        self.assertIn("${inspectorSiblingHint(file, side, this.src)}", JS)
        self.assertIn("fileOptions(tsFiles, !legacy, true)", JS)

    def test_card_buttons(self):
        self.assertIn("■ Stop group (", JS)
        self.assertIn("Stop only this stream", JS)
        self.assertIn("Disarm group (", JS)


if __name__ == "__main__":
    unittest.main()
