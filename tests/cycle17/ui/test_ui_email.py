"""Static checks of the email destination UI (index.html, app.js, styles.css, notifications-guide.html) plus the committed browser screenshots.

The live behaviour was driven in a real browser against the real monolith (tests/cycle17/ui/run_local.py, README in docs/design/cycle17-stream-a.md); the shots are in
tests/cycle17/ui/shots/. Run: PYTHONPATH=src:tests python3 -m unittest cycle17.ui.test_ui_email"""
import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
JS = (STATIC / "app.js").read_text()
CSS = (STATIC / "styles.css").read_text()
GUIDE = (STATIC / "notifications-guide.html").read_text()
SHOTS = Path(__file__).resolve().parent / "shots"


class Controls(HTMLParser):
    """Collects controls of the destination dialog and their accessible names."""

    def __init__(self):
        super().__init__()
        self.in_dialog = False
        self.controls = []
        self.label_for = set()
        self.label_stack = []
        self.labelled_by_wrapping = set()
        self.ids = set()

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if tag == "dialog" and a.get("id") in ("nt-channel-dialog", "nt-preview-dialog"):
            self.in_dialog = True
        if not self.in_dialog:
            return
        if "id" in a:
            self.ids.add(a["id"])
        if tag == "label":
            self.label_stack.append(a.get("for"))
            if a.get("for"):
                self.label_for.add(a["for"])
        if tag in ("input", "select", "textarea") and a.get("type") != "hidden":
            self.controls.append({"tag": tag, "name": a.get("name"), "id": a.get("id"), "type": a.get("type"), "aria": a.get("aria-label"),
                                  "wrapped": bool(self.label_stack), "placeholder": a.get("placeholder")})

    def handle_endtag(self, tag):
        if tag == "label" and self.label_stack:
            self.label_stack.pop()


def controls():
    parser = Controls()
    parser.feed(INDEX)
    return parser


class Markup(unittest.TestCase):
    def test_every_control_has_a_label(self):
        parser = controls()
        self.assertGreater(len(parser.controls), 30)
        for c in parser.controls:
            named = c["wrapped"] or c["aria"] or (c["id"] and c["id"] in parser.label_for)
            self.assertTrue(named, f"no accessible name: {c}")

    def test_email_fields_exist_with_the_names_the_api_uses(self):
        names = {c["name"] for c in controls().controls}
        for needed in ("transport", "host", "security", "port", "auth", "username", "password", "ca_pem", "insecure", "tenant_id", "client_id", "client_secret",
                       "sender", "from_addr", "from_name", "reply_to", "subject_prefix", "min_interval_s", "format", "test_to"):
            self.assertIn(needed, names)

    def test_secret_fields_are_password_inputs_that_do_not_autofill(self):
        for name in ("password", "client_secret"):
            tag = re.search(r'<input\s+name="%s"[^>]*>' % name, INDEX, re.S).group(0)
            self.assertIn('type="password"', tag)
            self.assertIn('autocomplete="new-password"', tag)

    def test_type_tile_transport_switch_chips_and_live_region(self):
        self.assertIn('name="type" value="email"', INDEX)
        self.assertIn("Teams, Slack, Telegram and email", INDEX)
        self.assertIn('role="radiogroup" aria-label="How to send the email"', INDEX)
        self.assertRegex(INDEX, r'id="nt-recip-note"[^>]*role="status"[^>]*aria-live="polite"')
        self.assertEqual(len(re.findall(r"data-chip-input=", INDEX)), 3)
        self.assertIn("Do not verify the server certificate (insecure)", " ".join(INDEX.split()))

    def test_preview_dialog_is_sandboxed_without_any_permission(self):
        tag = re.search(r'<iframe id="nt-preview-frame"[^>]*>', INDEX).group(0)
        self.assertRegex(tag, r"\bsandbox\b(?!=)")
        self.assertNotIn("allow-", tag)
        self.assertIn("srcdoc", JS)
        self.assertNotIn("allow-scripts", INDEX + JS)

    def test_js_parses(self):
        if not shutil.which("node"):
            self.skipTest("node not available")
        subprocess.run(["node", "--check", str(STATIC / "app.js")], check=True)


class Behaviour(unittest.TestCase):
    def test_client_rules_mirror_the_server(self):
        for needle in ("NT_SMTP_PORT = { starttls: 587, tls: 465, none: 25 }", "enter the", "Enter the ${graph ? 'client secret' : 'password'} again", "50 recipients",
                       "Saved — leave blank to keep", "ntEmailCheck", "textContent = (bad ? '⚠ ' : '') + addr", "setAttribute('aria-label', `Remove ${addr}`)"):
            self.assertIn(needle, JS.replace("Add at least one recipient", "enter the"))

    def test_recipient_text_is_never_put_into_markup(self):
        chips = JS[JS.index("function ntChipsRender"):JS.index("function ntChipAdd")]
        self.assertNotIn("innerHTML", chips)

    def test_card_target_line_and_unverified_tag(self):
        self.assertIn("TLS not verified", JS)
        self.assertIn("ntEmailTarget", JS)
        self.assertIn("'as ' + c.username", JS)

    def test_secrets_are_not_kept_in_the_page(self):
        self.assertNotRegex(JS, r"NT\.[a-z]+\s*=\s*.*password")
        self.assertNotIn("localStorage", JS[JS.index("/* destination dialog */"):JS.index("/* rule dialog */")])


class Styles(unittest.TestCase):
    def test_new_variables_exist_in_light_and_both_dark_blocks(self):
        for name in ("--nt-email-bg", "--email-paper"):
            self.assertEqual(len(re.findall(re.escape(name) + r":", CSS)), 3, name)
        dark = re.findall(r"--nt-email-bg: (#[0-9a-f]+);", CSS)
        self.assertEqual(dark[1], dark[2])

    def test_every_var_used_by_the_new_rules_is_defined(self):
        block = CSS[CSS.index("/* email destination (cycle 17)"):]
        used = set(re.findall(r"var\((--[a-z0-9-]+)\)", block))
        defined = set(re.findall(r"(--[a-z0-9-]+):", CSS))
        self.assertEqual(used - defined, set())

    def test_new_rules_use_no_literal_colours(self):
        block = CSS[CSS.index("/* email destination (cycle 17)"):]
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", block), [])


class Guide(unittest.TestCase):
    def test_sections_and_anchors(self):
        for anchor in ("email", "email-m365"):
            self.assertIn(f'id="{anchor}"', GUIDE)
            self.assertIn(f"#{anchor}", INDEX + JS)
        for text in ("Microsoft 365 (Graph)", "RBAC for Applications", "disabled by default from the end of December 2026", "Mail.Send", "SPF, DKIM and DMARC",
                     "login.microsoftonline.com", "graph.microsoft.com", "node’s", "0600"):
            self.assertIn(text, GUIDE)
        self.assertEqual(re.findall(r"<h2>(\d+)\.", GUIDE), [str(n) for n in range(1, 13)])


@unittest.skipUnless(SHOTS.is_dir(), "screenshots are not part of the public repository")
class Screenshots(unittest.TestCase):
    def test_light_and_dark_shots_of_the_form_cards_and_the_email_are_committed(self):
        names = {p.name for p in SHOTS.glob("*.jpg")}
        for needle in ("form-insecure-light", "form-graph-dark", "card-light", "form-reenter-password-light", "email-prefers-dark", "preview-light-email-in-dark-app"):
            self.assertTrue(any(needle in n for n in names), needle)
        for p in SHOTS.glob("*.jpg"):
            self.assertGreater(p.stat().st_size, 5000, p.name)


if __name__ == "__main__":
    unittest.main()
