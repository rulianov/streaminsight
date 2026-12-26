"""2.5.0 Admin > Channels > Read-only page: static/ui/shares.js (its pure parts run with node) against the markup and share.py."""
import json
import re
import shutil
import subprocess
import unittest
from pathlib import Path

from streamscope import share

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
JS = (STATIC / "ui/shares.js").read_text()
INDEX = (STATIC / "index.html").read_text()
APP = (STATIC / "app.js").read_text()
SHARE = {"id": "s1", "name": '<img src=x> "Q"', "channels": ["a", "gone"], "created": 1, "expires": 2, "expired": False,
         "pictures": True, "reports": [{"run_id": "r", "name": "<b>w</b>", "period": "week", "published": 1, "visible": False}]}


def node(expr: str):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    out = subprocess.run(["node", "-"], input=f"{JS}\nconst S = siShares;\nprocess.stdout.write(JSON.stringify({expr}));\n",
                         capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


class Pure(unittest.TestCase):
    def test_every_name_is_escaped(self):
        html = node(f"S.cardHtml({json.dumps(SHARE)}, new Map([['a', '<script>x</script>']]), String)")
        for raw in ("<img", "<script", "<b>w", '"Q"'):
            self.assertNotIn(raw, html)
        self.assertIn("gone (deleted)", html)
        self.assertIn("hidden from viewers", html)

    def test_a_new_share_is_accepted_by_the_server_and_an_edit_keeps_the_expiry(self):
        form = {"name": " Partners ", "channels": ["a"], "days": "30", "pictures": False}
        source = type("Source", (), {"channels": lambda self: [{"id": "a"}]})()
        body = node(f"S.bodyOf({json.dumps(form)}, null)")
        self.assertEqual(share._fields(body, source, 0.0, creating=True)["name"], "Partners")
        edit = node(f"S.bodyOf({json.dumps({**form, 'days': ''})}, {{}})")
        self.assertNotIn("days", edit)
        self.assertNotIn("expires", share._fields(edit, source, 0.0, creating=False))

    def test_only_finished_runs_with_a_report_are_offered(self):
        runs = [{"id": 1, "status": "done", "view": True}, {"id": 2, "status": "running"},
                {"id": 3, "status": "failed"}, {"id": 4, "status": "sending", "view": True}]
        self.assertEqual([r["id"] for r in node(f"S.finished({json.dumps(runs)})")], [1, 4])

    def test_off_says_how_to_switch_it_on(self):
        for text in ("switched off", "SI_SHARE_PORT", "si-release.sh install share-service", "config.json"):
            self.assertIn(text, node("S.OFF_HTML"))


class Wiring(unittest.TestCase):
    def test_loaded_before_app_js_and_called_with_the_channels_section(self):
        self.assertLess(INDEX.index('src="/ui/shares.js"'), INDEX.index('src="/app.js"'))
        body = APP[APP.index("async function loadAdminInputs()"):]
        self.assertIn("window.siShares?.load();", body[:body.index("\n}\n")])

    def test_every_element_the_script_asks_for_exists_once(self):
        for element in set(re.findall(r"byId\('([\w-]+)'\)", JS)):
            self.assertEqual(INDEX.count(f'id="{element}"'), 1, element)

    def test_the_link_warns_and_revoking_asks_first(self):
        self.assertIn("Anyone who has it can see the shared channels.", INDEX)
        self.assertLess(JS.index("if (!confirm("), JS.index("await api(at(share.id), { method: 'DELETE' })"))


if __name__ == "__main__":
    unittest.main()
