"""Cycle 32 WP1 (docs/cycle32-upload-ux.md sections 3.4, 6.1, 7): the keyboard and screen-reader model of the upload panel.

The view model (UploadKit.view / announce) runs under node; the DOM glue is checked as source rules (rows are patched, not
rebuilt) and was driven in a real browser with tests/cycle32/ui/check_browser.mjs against fake_backend.py.
"""
from __future__ import annotations

import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
JS = (ROOT / "src/streamscope/static/app.js").read_text()
KIT = JS[JS.index("/* UploadKit:start"):JS.index("/* UploadKit:end */")]
FMT = JS[JS.index("const fmtBytes"):JS.index("let clockFormat")]
PANEL = JS[JS.index("const UploadLive ="):JS.index("/* After a reload: uploads the server")]
GIB = 2 ** 30


def js(expr):
    out = subprocess.run(["node", "-e", f"{FMT}\n{KIT}\nconsole.log(JSON.stringify({expr}));"], capture_output=True, text=True)
    assert out.returncode == 0, out.stderr
    return json.loads(out.stdout.strip().splitlines()[-1])


def item(**kw):
    base = {"file": {"name": "feed.ts", "size": 4 * GIB}, "state": "uploading", "sent": GIB, "place": "TS Analyzer", "samples": [], "detailsOk": True}
    base.update(kw)
    return base


@unittest.skipUnless(shutil.which("node"), "node is not installed")
class KeyboardModel(unittest.TestCase):
    def view(self, **kw):
        return js("UploadKit.view(%s, 1000)" % json.dumps(item(**kw)))

    def test_pause_and_resume_are_one_button_with_one_action(self):
        up, paused = self.view(), self.view(state="paused", pausedBy="user")
        self.assertEqual(up["buttons"][0]["act"], paused["buttons"][0]["act"], "toggle keeps the same element")
        self.assertEqual((up["buttons"][0]["label"], paused["buttons"][0]["label"]), ("Pause", "Resume"))
        self.assertEqual([b["act"] for b in up["buttons"]].count("toggle"), 1)

    def test_every_button_has_a_visible_label(self):
        for state in ("queued", "uploading", "retrying", "paused", "done", "failed", "blocked", "interrupted"):
            for b in self.view(state=state, error="x", large=True)["buttons"]:
                self.assertTrue(b["label"].strip(), (state, b))

    def test_choice_lines_have_exactly_one_safe_answer_for_escape(self):
        confirm = self.view(state="confirm", confirm={"text": "t", "actions": [{"act": "confirm-yes", "label": "Yes"}, {"act": "confirm-no", "label": "Skip", "safe": True}]})
        self.assertEqual(sum(1 for b in confirm["buttons"] if b.get("safe")), 1)
        ask = self.view(cancelAsk=True)
        safe = [b for b in ask["buttons"] if b.get("safe")]
        self.assertEqual([b["act"] for b in safe], ["cancel-no"])
        self.assertEqual(ask["buttons"][0]["act"], "cancel-no", "the safe answer is first, so it takes the focus")

    def test_huge_confirmation_default_is_not_destructive(self):
        r = js("UploadKit.check({name: 'a.ts', size: %d}, null, {place: 'TS Analyzer', expect: 'ts', contentCheck: true})" % (30 * GIB))
        self.assertTrue([a for a in r["confirm"]["actions"] if a.get("safe")])

    def test_progressbar_values(self):
        v = self.view()
        self.assertEqual(v["aria"]["now"], 25)
        self.assertEqual(v["aria"]["text"], "1.00 GiB of 4.00 GiB, 25 percent")
        for state in ("queued", "paused", "done"):
            self.assertIn("percent", self.view(state=state)["aria"]["text"])

    def test_live_texts_come_from_state_changes_only(self):
        for prev, state, extra in (("uploading", "paused", {"pausedBy": "user"}), ("uploading", "done", {"result": {"analysis_id": "9"}}),
                                   ("uploading", "failed", {"error": "boom"}), ("queued", "uploading", {})):
            self.assertTrue(js("UploadKit.announce(%s, %s)" % (json.dumps(prev), json.dumps(item(state=state, **extra)))), state)
        for state in ("uploading", "queued", "retrying"):
            self.assertIsNone(js("UploadKit.announce(%s, %s)" % (json.dumps(state), json.dumps(item(state=state)))))

    def test_next_actions_are_real_buttons_in_the_row(self):
        v = self.view(state="done", t0=0, t1=1000, nextLinks=[{"label": "Open analysis #1"}, {"label": "Show in library"}])
        self.assertEqual([n["i"] for n in v["next"]], [0, 1])


class Source(unittest.TestCase):
    """Rules the DOM glue must keep so focus and announcements stay calm."""

    def test_rows_are_patched_not_rebuilt(self):
        self.assertNotIn("box.innerHTML", PANEL)
        self.assertNotIn("list.innerHTML", PANEL)
        self.assertIn("replaceChildren", PANEL)
        self.assertIn("box.dataset.sig !== sig", PANEL)  # buttons are rebuilt only when the set of actions changes

    def test_focus_survives_a_rebuild_and_a_removal(self):
        self.assertIn("(box.querySelector(`[data-act=\"${focused}\"]`) || box.querySelector('button'))?.focus()", PANEL)
        drop = JS[JS.index("function dropUpload("):JS.index("/* After the whole file is on the server")]
        self.assertIn("target.focus()", drop)
        self.assertIn("item.ub?.button", drop)

    def test_escape_clicks_the_safe_button(self):
        self.assertIn("e.key !== 'Escape'", PANEL)
        self.assertIn("[data-safe]", PANEL)

    def test_live_region_is_throttled_and_the_panel_is_not_live(self):
        self.assertIn("setTimeout(() => this.flush(), 1500)", PANEL)
        self.assertIn("$('#upload-live').textContent", PANEL)
        self.assertNotIn("aria-live", PANEL.replace("upload-live", ""))

    def test_hidden_file_input_is_opened_by_the_button_click(self):
        build = JS[JS.index("function UploadButton("):JS.index("UploadButton.byTarget = {}")]
        self.assertIn("button.addEventListener('click', () => api.open())", build)
        self.assertIn("input.click()", build)
        self.assertIn("input.value = ''", build)

    def test_hint_moves_focus_and_returns_it(self):
        hint = JS[JS.index("async function largeFileHint("):JS.index("const pqShowCopyHint")]
        self.assertIn("$('#upl-hint-title').focus()", hint)
        self.assertIn("opener.focus()", hint)
        self.assertIn("Escape", hint)


if __name__ == "__main__":
    unittest.main()
