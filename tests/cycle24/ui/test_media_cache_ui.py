"""Cycle 24 UI (docs/design/cycle24-media-cache-cleaning.md 3.6): Admin > Maintenance "Media cache" card, preview and results
dialogs, the Health disk band "Manage" link, the Inspector "Keep in cache" toggle and the proxy rebuild on 404.
Offline checks of markup, wiring and styles, plus the committed light/dark shots (tests/cycle24/ui/shoot_all.sh against
tests/cycle24/ui/run_local.py + prepare_state.py: real monolith, real ffmpeg, no stubs).

Run: python3 -m pytest tests/cycle24/ui
"""
from __future__ import annotations

import re
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
JS = (STATIC / "app.js").read_text()
CSS = (STATIC / "styles.css").read_text()
SHOTS = Path(__file__).resolve().parent / "shots"
CARD = INDEX[INDEX.index('<div id="media-cache"'):INDEX.index('<section id="admin-server"')]
MC_JS = JS[JS.index("const MC = {"):JS.index("$('#clean-database').onclick")]
MC_CSS = CSS[CSS.index("/* Admin > Maintenance > Media cache (cycle 24)"):]


class Labels(HTMLParser):
    """Every input/select in the card has a visible label (wrapped) and every button has text or aria-label."""

    def __init__(self):
        super().__init__()
        self.depth_label = 0
        self.unlabelled: list[str] = []
        self.ids: list[str] = []
        self.button: dict | None = None

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        if "id" in a:
            self.ids.append(a["id"])
        if tag == "label":
            self.depth_label += 1
        if tag in ("input", "select") and not self.depth_label and "aria-label" not in a:
            self.unlabelled.append(a.get("name") or a.get("id") or tag)
        if tag == "button":
            self.button = {"aria": a.get("aria-label"), "text": ""}

    def handle_endtag(self, tag):
        if tag == "label":
            self.depth_label -= 1
        if tag == "button" and self.button is not None:
            if not (self.button["aria"] or self.button["text"].strip()):
                self.unlabelled.append("button")
            self.button = None

    def handle_data(self, data):
        if self.button is not None:
            self.button["text"] += data


class Markup(unittest.TestCase):
    def test_card_controls_are_labelled_and_ids_unique(self):
        parser = Labels()
        parser.feed(CARD)
        self.assertEqual(parser.unlabelled, [])
        all_ids = re.findall(r'id="([^"]+)"', INDEX)
        dupes = {i for i in all_ids if all_ids.count(i) > 1}
        self.assertFalse({i for i in dupes if i.startswith(("mc-", "media-cache", "cache-pin"))}, dupes)

    def test_every_limit_is_editable(self):
        # user answer 1: all limits configurable (Admin > Maintenance), stored server-side, applied without restart
        for name in ("mode", "max_total", "b_proxy", "b_frames", "b_signature", "b_index", "b_probe", "high_watermark",
                     "low_watermark", "floor", "floor_min", "pin_days", "stale_days", "interval_s"):
            self.assertIn(f'name="{name}"', CARD, name)
        self.assertIn("'/api/cache/settings', { method: 'PUT'", MC_JS)

    def test_destructive_actions_go_through_a_preview_or_typed_delete(self):
        self.assertIn("/api/cache/plan", MC_JS)
        self.assertIn("plan_id: this.plan.id", MC_JS)
        self.assertIn('id="mc-plan-run" class="danger" disabled', INDEX)          # enabled only after a preview
        self.assertIn('pattern="DELETE"', INDEX[INDEX.index('id="mc-results-dialog"'):])
        self.assertIn("confirmation: ev.target.confirmation.value", MC_JS)

    def test_results_shown_separately(self):
        self.assertIn("<h4>Job results</h4>", CARD)
        self.assertIn("never removed automatically", CARD)
        self.assertNotIn("'results'", MC_JS[MC_JS.index("ORDER:"):MC_JS.index("NAMES:")])


class Wiring(unittest.TestCase):
    def test_loader_and_health_link(self):
        self.assertIn("ADMIN_LOADERS['admin-maintenance'] = () => MC.load();", JS)
        self.assertIn('href="#admin/maintenance" class="mc-manage">Manage</a>', JS)
        self.assertIn("healthCacheBlock = h.cache || null;", JS)

    def test_proxy_player_rebuilds_on_404(self):
        self.assertIn("v.onerror = () => this.proxyLost(s, generation);", JS)
        body = JS[JS.index("  proxyLost(side, generation) {"):JS.index("  async playVideo() {")]
        self.assertIn("this.proxies[side] = null;", body)
        self.assertIn("this.play();", body)

    def test_keep_in_cache_toggle(self):
        self.assertIn('id="cache-pin-btn" aria-pressed="false"', INDEX)
        self.assertIn("CachePin.refresh();", JS)
        self.assertIn("'/api/cache/pins'", JS)

    def test_js_parses(self):
        try:
            done = subprocess.run(["node", "--check", str(STATIC / "app.js")], capture_output=True, text=True, timeout=60)
        except FileNotFoundError:
            self.skipTest("node not installed")
        self.assertEqual(done.returncode, 0, done.stderr)


class Styles(unittest.TestCase):
    def test_theme_variables_only_and_balanced(self):
        body = re.sub(r"/\*.*?\*/", "", MC_CSS, flags=re.S)
        self.assertEqual(body.count("{"), body.count("}"))
        colours = set(re.findall(r"#[0-9a-fA-F]{3,8}\b", body))     # the red button reuses .card-actions button.danger
        self.assertEqual(colours, set())
        self.assertIn("var(--red)", body)

    def test_cache_rules_are_not_inside_the_unclosed_media_query(self):
        before = re.sub(r"/\*.*?\*/", "", CSS[:CSS.index("/* Admin > Maintenance > Media cache (cycle 24)")], flags=re.S)
        self.assertEqual(before.count("{"), before.count("}"))


class Shots(unittest.TestCase):
    def test_light_and_dark_shots_committed(self):
        names = ("media-cache-card", "media-cache-preview", "media-cache-preview-proxy", "media-cache-results",
                 "media-cache-settings", "health-disk-cache", "inspector-keep-in-cache", "media-cache-card-375")
        for name in names:
            for theme in ("light", "dark"):
                path = SHOTS / f"{name}-{theme}.png"
                self.assertTrue(path.is_file(), path)
                self.assertGreater(path.stat().st_size, 20_000, path)


if __name__ == "__main__":
    unittest.main()
