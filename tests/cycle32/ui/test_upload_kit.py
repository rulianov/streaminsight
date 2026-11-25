"""Cycle 32 WP1 (docs/cycle32-upload-ux.md sections 3, 5, 8): the pure UploadKit core of static/app.js under node.

UploadKit has no DOM and no fetch, so the block between /* UploadKit:start */ and /* UploadKit:end */ runs against the
app's own fmtBytes. Skipped when node is missing.

Run: PYTHONPATH=src python -m unittest discover -s tests/cycle32/ui -t .
"""
from __future__ import annotations

import json
import random
import shutil
import subprocess
import unittest
from pathlib import Path

from streamscope import library, tsdetect
from streamscope.monitor import MonitorManager
from streamscope.pq_jobs import VIDEO_EXTENSIONS

ROOT = Path(__file__).resolve().parents[3]
JS = (ROOT / "src/streamscope/static/app.js").read_text()
KIT = JS[JS.index("/* UploadKit:start"):JS.index("/* UploadKit:end */")]
FMT = JS[JS.index("const fmtBytes"):JS.index("let clockFormat")]
GIB = 2 ** 30


def run_js(body: str):
    script = f"{FMT}\n{KIT}\n(() => {{\n{body}\n}})();"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def js(expr: str):
    return run_js(f"console.log(JSON.stringify({expr}));")


def ts_head(packets=12, step=188, junk=0):
    out = bytearray(b"\xff" * junk)
    for _ in range(packets):
        out += b"\x47" + bytes(step - 1)
    return bytes(out[:2048])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class SniffAndLists(unittest.TestCase):
    def test_sniff_matches_python(self):
        rnd = random.Random(7)
        heads = {
            "plain188": ts_head(),
            "bdav192": ts_head(step=192),
            "junk37": ts_head(junk=37),
            "three_packets": ts_head(packets=3),
            "mp4": b"\x00\x00\x00\x18ftypisom" + bytes(2000),
            "mxf": bytes.fromhex("060e2b34020501010d010301") + bytes(2000),
            "zeros": bytes(2048),
            "random": bytes(rnd.randrange(256) for _ in range(2048)),
            "short": b"\x47" * 100,
        }
        got = run_js(
            "const heads = %s; const r = {}; for (const [k, v] of Object.entries(heads)) r[k] = UploadKit.sniffTs(Uint8Array.from(v));"
            " console.log(JSON.stringify(r));" % json.dumps({k: list(v) for k, v in heads.items()})
        )
        for name, head in heads.items():
            self.assertEqual(got[name], tsdetect.sniff_bytes(head), name)
        self.assertTrue(got["plain188"] and got["bdav192"] and got["junk37"])
        self.assertFalse(got["three_packets"] or got["mp4"] or got["zeros"])

    def test_lists_equal_the_server_lists(self):
        got = js("{nm: UploadKit.NON_MEDIA, ts: UploadKit.LEGACY_NAMES.uploads, pq: UploadKit.LEGACY_NAMES.pq}")
        self.assertEqual(set(got["nm"]), set(library.NON_MEDIA_EXTENSIONS))
        self.assertEqual(set(got["ts"]), set(MonitorManager.MEDIA_EXTENSIONS))
        self.assertEqual(set(got["pq"]), set(VIDEO_EXTENSIONS))

    def test_keys_equal_the_old_key(self):
        got = js("[UploadKit.savedKey({name: 'a.ts', size: 5, lastModified: 7}), UploadKit.metaKey({name: 'a.ts', size: 5, lastModified: 7})]")
        self.assertEqual(got, ["si.tus.a.ts.5.7", "si.tusmeta.a.ts.5.7"])
        self.assertIn("const tusKey = UploadKit.savedKey;", JS)  # the old key format is unchanged (1.8.0 compatibility)

    def test_parse_targets_and_limit(self):
        got = js("[UploadKit.parseTargets('uploads=53687091200,pq-references=2199023255552,junk,x=y'), UploadKit.limit(53687091200), UploadKit.limit(2199023255552)]")
        self.assertEqual(got[0], {"uploads": 53687091200, "pq-references": 2199023255552})
        self.assertEqual(got[1:], ["50 GiB", "2 TiB"])

    def test_eta_and_dur_boundaries(self):
        self.assertEqual(js("[59, 60, 3599, 3600].map(UploadKit.eta)"), ["59 s", "1 min", "60 min", "1.0 h"])
        self.assertEqual(js("[4, 64, 3720].map(UploadKit.dur)"), ["4 s", "1 min 04 s", "1 h 02 min"])


def rules(**kw):
    base = {"place": "TS Analyzer", "expect": "ts", "maxBytes": 50 * GIB, "contentCheck": True, "alternative": True}
    base.update(kw)
    return base


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class CheckMatrix(unittest.TestCase):
    def check(self, name, size, head, **kw):
        return js("UploadKit.check({name: %s, size: %d}, %s, %s)" % (
            json.dumps(name), size, "null" if head is None else "Uint8Array.from(%s)" % json.dumps(list(head)), json.dumps(rules(**kw))))

    def test_ts_to_ts_analyzer_starts(self):
        r = self.check("feed.ts", 10 ** 8, ts_head())
        self.assertEqual((r["block"], r["confirm"]), (None, None))

    def test_ts_with_unknown_extension_starts_when_content_is_ts(self):
        r = self.check("dump.bin", 10 ** 8, ts_head())
        self.assertEqual((r["block"], r["confirm"]), (None, None))

    def test_mp4_to_ts_analyzer_offers_picture_quality(self):
        r = self.check("clip.mp4", 10 ** 8, b"\x00\x00\x00\x18ftypisom" + bytes(2040))
        self.assertIsNone(r["block"])
        self.assertEqual(r["confirm"]["text"], "Not an MPEG-TS file.")
        self.assertEqual([a["act"] for a in r["confirm"]["actions"]], ["confirm-no", "confirm-alt"])
        self.assertEqual(r["confirm"]["actions"][1]["label"], "Add to Picture quality library")
        self.assertTrue(r["confirm"]["actions"][0]["safe"])

    def test_non_video_name_to_ts_analyzer_offers_only_skip(self):
        r = self.check("dump.bin", 10 ** 8, bytes(2048))
        self.assertEqual(r["confirm"]["text"], "Not an MPEG-TS file.")
        self.assertEqual([a["act"] for a in r["confirm"]["actions"]], ["confirm-no"])

    def test_non_media_blocked(self):
        r = self.check("notes.txt", 100, None)
        self.assertEqual(r["block"], "“notes.txt” is not a video file.")

    def test_over_limit_blocked_with_limit_text(self):
        r = self.check("feed.ts", 72 * GIB, ts_head())
        self.assertIn("more than the 50 GiB browser limit for TS Analyzer", r["block"])
        self.assertTrue(r["large"])

    def test_huge_asks(self):
        r = self.check("feed.ts", 48 * GIB, ts_head())
        self.assertIsNone(r["block"])
        self.assertEqual(r["confirm"]["kind"], "huge")
        self.assertEqual([a["act"] for a in r["confirm"]["actions"]], ["confirm-yes", "confirm-hint", "confirm-no"])

    def test_old_server_blocks_unknown_names(self):
        r = self.check("feed.tp", 10 ** 8, ts_head(), contentCheck=False)
        self.assertIn("This server accepts .ts, .mpg, .mpeg, .m2ts, .mts, .trp for TS Analyzer; rename the file or update StreamInsight", r["block"])
        ok = self.check("feed.ts", 10 ** 8, ts_head(), contentCheck=False)
        self.assertEqual((ok["block"], ok["confirm"]), (None, None))

    def test_empty_file(self):
        self.assertIn("is empty", self.check("a.ts", 0, None)["block"])

    def test_short_file_is_judged_by_name_like_the_server(self):
        self.assertEqual(self.check("tiny.ts", 300, b"\x00" * 300)["confirm"], None)
        self.assertIsNotNone(self.check("tiny.mp4", 300, b"\x00" * 300)["confirm"])

    def test_pq_names_and_content(self):
        pq = dict(place="Masters", expect="video", maxBytes=2 ** 41)
        self.assertEqual(self.check("master.mxf", 10 ** 9, bytes(2048), **pq)["block"], None)
        self.assertIsNotNone(self.check("blob.bin", 10 ** 9, bytes(2048), **pq)["block"])
        self.assertIsNone(self.check("recorder.bin", 10 ** 9, ts_head(), **pq)["block"])
        self.assertIn("not a video file", self.check("a.json", 10, None, **pq)["block"])
        old = self.check("master.xyz", 10 ** 9, bytes(2048), contentCheck=False, **pq)
        self.assertIn("This server accepts", old["block"])

    def test_spreadsheet(self):
        sheet = dict(expect="spreadsheet", place="Import")
        self.assertIn("is not an Excel workbook", self.check("inputs.csv", 100, None, **sheet)["block"])
        self.assertIn("more than the 2 MiB limit", self.check("inputs.xlsx", 3 * 2 ** 20, None, **sheet)["block"])
        r = self.check("inputs.xlsx", 18 * 1024, None, **sheet)
        self.assertEqual((r["block"], r["confirm"]), (None, None))


def item(**kw):
    base = {"file": {"name": "feed.ts", "size": 2.62 * GIB}, "state": "uploading", "sent": 0.23 * 2.62 * GIB, "place": "TS Analyzer", "samples": []}
    base.update(kw)
    return base


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class ViewModel(unittest.TestCase):
    def view(self, it, now=60000):
        return js("UploadKit.view(%s, %d)" % (json.dumps(it), now))

    def test_uploading_progress_text(self):
        # 20 samples one second apart at 41.2 MiB/s from t=0 -> smoothed rate 41.2 MiB/s
        rate = 41.2 * 2 ** 20
        samples = [{"t": i * 1000, "b": i * rate} for i in range(20)]
        it = item(samples=samples, sent=2.62 * GIB * 0.23)
        v = self.view(it, now=20000)
        size = js("UploadKit.fmt(%d)" % (2.62 * GIB))
        self.assertTrue(v["progress"].startswith(f"{js('UploadKit.fmt(%d)' % it['sent'])} of {size} · 23 % · 41.2 MiB/s · "), v["progress"])
        self.assertTrue(v["progress"].endswith(" left"))
        self.assertEqual(v["label"], "Uploading")
        self.assertEqual([b["act"] for b in v["buttons"]], ["toggle", "cancel"])
        self.assertEqual(v["buttons"][0]["label"], "Pause")
        self.assertEqual(v["aria"]["now"], 23)
        self.assertIn("23 percent", v["aria"]["text"])

    def test_speed_is_a_dash_for_the_first_three_seconds(self):
        v = self.view(item(samples=[{"t": 0, "b": 0}, {"t": 1000, "b": 5e6}]), now=2000)
        self.assertTrue(v["progress"].endswith("23 % · —"), v["progress"])

    def test_paused_by_user_and_server(self):
        user = self.view(item(state="paused", pausedBy="user"))
        self.assertEqual((user["label"], user["buttons"][0]["label"], user["buttons"][0]["act"]), ("Paused", "Resume", "toggle"))
        server = self.view(item(state="paused", pausedBy="server", error="not enough free space"))
        self.assertEqual(server["label"], "Paused: not enough free space")

    def test_resuming_label_until_first_new_byte(self):
        # item() default sent; resumeBase equal to it means no new byte yet
        v = self.view(dict(item(state="uploading"), resumeBase=item()["sent"]))
        self.assertEqual(v["label"], "Resuming\u2026")
        v = self.view(dict(item(state="queued"), resumeBase=item()["sent"]))
        self.assertEqual(v["label"], "Resuming\u2026")
        v = self.view(dict(item(state="uploading"), resumeBase=item()["sent"] - 1))
        self.assertEqual(v["label"], "Uploading")

    def test_each_state_has_label_and_buttons(self):
        expect = {
            "queued": ("Waiting", ["toggle", "cancel"]),
            "retrying": ("Reconnecting (attempt 3 of 8)", ["toggle", "cancel"]),
            "done": ("Finished", ["dismiss"]),
            "failed": ("Failed: boom", ["retry", "dismiss"]),
            "blocked": ("Not uploaded", ["dismiss"]),
            "interrupted": ("Interrupted", ["resume-pick", "discard"]),
            "confirm": ("Needs your choice", ["confirm-yes", "confirm-no"]),
        }
        for state, (label, acts) in expect.items():
            extra = {"attempt": 3, "error": "boom"}
            if state == "confirm":
                extra["confirm"] = {"text": "t", "actions": [{"act": "confirm-yes", "label": "Yes"}, {"act": "confirm-no", "label": "No", "safe": True}]}
            v = self.view(item(state=state, **extra))
            self.assertEqual(v["label"], label, state)
            self.assertEqual([b["act"] for b in v["buttons"]], acts, state)

    def test_finished_has_duration_and_next_links(self):
        v = self.view(item(state="done", sent=2.62 * GIB, t0=0, t1=64000, nextLinks=[{"label": "Open analysis #123"}]))
        self.assertTrue(v["progress"].endswith(" in 1 min 04 s"), v["progress"])
        self.assertEqual(v["next"], [{"label": "Open analysis #123", "i": 0}])
        self.assertEqual(v["state"], "finished")

    def test_legacy_has_no_pause(self):
        self.assertEqual([b["act"] for b in self.view(item(legacy=True))["buttons"]], ["cancel"])

    def test_details_button_only_where_it_makes_sense(self):
        self.assertIn("details", [b["act"] for b in self.view(item(detailsOk=True))["buttons"]])
        self.assertNotIn("details", [b["act"] for b in self.view(item(detailsOk=True, state="failed", error="x"))["buttons"]])
        self.assertNotIn("details", [b["act"] for b in self.view(item(detailsOk=False))["buttons"]])

    def test_cancel_confirmation_line(self):
        v = self.view(item(cancelAsk=True, sent=3.1 * GIB, file={"name": "feed.ts", "size": 4 * GIB}))
        self.assertTrue(v["msg"].startswith("Stop and delete the "))
        self.assertEqual([b["act"] for b in v["buttons"]], ["cancel-no", "cancel-yes"])
        self.assertTrue(v["buttons"][0]["safe"])

    def test_percent_below_one_has_a_decimal(self):
        v = self.view(item(sent=0.004 * 2.62 * GIB))
        self.assertIn("0.4 %", v["progress"])


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Announce(unittest.TestCase):
    def say(self, prev, it):
        return js("UploadKit.announce(%s, %s)" % (json.dumps(prev), json.dumps(it)))

    def test_transitions(self):
        self.assertEqual(self.say("queued", item()), "Upload started: feed.ts")
        self.assertIsNone(self.say("paused", item()))  # resumed: no repeat
        self.assertEqual(self.say("uploading", item(state="paused", pausedBy="user")), "Upload paused: feed.ts, 23 percent")
        self.assertEqual(self.say("uploading", item(state="paused", pausedBy="server", error="not enough free space")), "Upload paused: feed.ts. not enough free space")
        self.assertEqual(self.say("uploading", item(state="done", result={"analysis_id": "123"})), "Upload finished: feed.ts. Analysis 123 started.")
        self.assertEqual(self.say("uploading", item(state="failed", error="boom")), "Upload failed: feed.ts. boom")

    def test_no_text_for_progress_only_updates(self):
        self.assertIsNone(self.say("uploading", item(sent=2 ** 30)))
        self.assertIsNone(self.say("retrying", item()))

    def test_summary(self):
        self.assertEqual(js("UploadKit.summary(['uploading', 'queued', 'finished', 'finished'])"), "1 uploading · 1 waiting · 2 finished")


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class Rate(unittest.TestCase):
    def test_rate(self):
        self.assertIsNone(js("UploadKit.rate([], 5000)"))
        self.assertIsNone(js("UploadKit.rate([{t: 0, b: 0}, {t: 1000, b: 100}], 2999)"))
        r = js("UploadKit.rate(Array.from({length: 11}, (_, i) => ({t: i * 1000, b: i * 1000})), 10000)")
        self.assertAlmostEqual(r, 1000, delta=1)
        # smoothing: a late burst moves the rate only part of the way
        r = js("UploadKit.rate([...Array.from({length: 10}, (_, i) => ({t: i * 1000, b: i * 1000})), {t: 10000, b: 9000 + 10000}], 10000)")
        self.assertTrue(1000 < r < 10000)


if __name__ == "__main__":
    unittest.main()
