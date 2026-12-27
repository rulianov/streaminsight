"""Cycle 18 (docs/design/cycle18-admin-page.md, work stream A): offline checks of the Admin page markup, wiring and styles, plus the committed
browser screenshots. stdlib only; node is optional (skips without it).

Run: python3 -m unittest discover -s tests/cycle18 -t tests -v"""
import hashlib
import re
import shutil
import subprocess
import unittest
from html.parser import HTMLParser
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/streamscope/static"
INDEX = (STATIC / "index.html").read_text()
JS = (STATIC / "app.js").read_text()
CSS = (STATIC / "styles.css").read_text()
GUIDE = (STATIC / "notifications-guide.html").read_text()
SHOTS = Path(__file__).resolve().parent / "shots"

SECTIONS = {  # data-admin key -> (view id, scope chips in the heading)
    "display": ("admin-display", ["This browser"]),
    "inputs": ("admin-inputs", ["Server-wide"]),
    "maintenance": ("admin-maintenance", ["Server-wide"]),
    "server": ("admin-server", ["Server-wide", "Read-only"]),
    "uploads": ("admin-uploads", ["Server-wide"]),   # cycle 20 W9
    "sources": ("admin-sources", ["Server-wide"]),   # cycle 20 W5
}
NEW_VIEWS = [v for v, chips in SECTIONS.values() if chips]
THEME_INIT_MD5 = "3d8fab6630792e5f88ef3f442ab7b957"


class Tree(HTMLParser):
    """Records, for every element with an id, the chain of enclosing element ids; and every form control with its accessible name."""

    def __init__(self):
        super().__init__()
        self.stack = []  # (tag, id)
        self.parents = {}
        self.ids = []
        self.controls = []
        self.label_for = set()
        self.labels = 0

    VOID = {"input", "br", "img", "meta", "link", "hr", "source", "track", "wbr", "area", "col", "embed", "param"}

    def handle_starttag(self, tag, attrs):
        a = dict(attrs)
        chain = [i for _, i in self.stack if i]
        if a.get("id"):
            self.ids.append(a["id"])
            self.parents[a["id"]] = chain
        if tag == "label":
            self.labels += 1
            if a.get("for"):
                self.label_for.add(a["for"])
        if tag in ("input", "select", "textarea") and a.get("type") != "hidden":
            self.controls.append({"id": a.get("id"), "chain": chain, "aria": a.get("aria-label"),
                                  "wrapped": any(t == "label" for t, _ in self.stack)})
        if tag not in self.VOID:
            self.stack.append((tag, a.get("id")))

    def handle_endtag(self, tag):
        for i in range(len(self.stack) - 1, -1, -1):
            if self.stack[i][0] == tag:
                del self.stack[i:]
                break


def tree():
    t = Tree()
    t.feed(INDEX)
    return t


def section(view_id):
    m = re.search(r'<section id="%s" class="view[^"]*">(.*?)\n      </section>' % view_id, INDEX, re.S)
    assert m, view_id
    return m.group(1)


class Header(unittest.TestCase):
    def test_header_has_only_brand_and_clock(self):
        header = INDEX.split("<header>")[1].split("</header>")[0]
        self.assertNotIn("<select", header)
        self.assertNotIn("<label", header)
        self.assertIn('<div class="clock-controls"><div id="clock"></div></div>', header)

    def test_theme_and_clock_selects_are_in_admin_display(self):
        body = section("admin-display")
        m = re.search(r'<select id="theme-select" aria-label="([^"]+)">(.*?)</select>', body, re.S)
        self.assertTrue(m)
        self.assertEqual(re.findall(r'value="(\w+)"', m.group(2)), ["system", "light", "dark"])
        m = re.search(r'<select id="clock-format" aria-label="([^"]+)">(.*?)</select>', body, re.S)
        self.assertTrue(m)
        self.assertEqual(re.findall(r'value="(\w+)"', m.group(2)), ["auto", "24", "12"])
        parents = tree().parents
        for control in ("theme-select", "clock-format", "admin-reset-filters"):
            self.assertIn("admin-display", parents[control], control)

    def test_unused_header_control_rules_removed(self):
        self.assertNotIn(".clock-controls label", CSS)
        self.assertNotIn(".clock-controls select", CSS)


class Nav(unittest.TestCase):
    def test_notifications_keeps_its_own_tab_and_badge_admin_follows(self):
        # The user kept Notifications as a top-level tab (2026-11-22); Admin holds the settings only.
        nav = INDEX.split("<nav>")[1].split("</nav>")[0]
        tabs = re.findall(r'<button class="tab[^"]*" data-view="([\w-]+)"', nav)
        # 2.6.0: grouped as Watch, Investigate, Set up; "Channels" (Admin) has its own tab
        self.assertEqual(tabs, ["overview", "incidents", "reports", "alarms", "analysis", "inspector", "quality", "scte35",
                                "admin-inputs", "notifications", "health", "admin"])
        notifications = re.search(r'<button class="tab" data-view="notifications"[^>]*>(.*?)</button>', nav, re.S).group(1)
        self.assertIn('id="nt-badge"', notifications)
        self.assertNotIn('nt-badge', re.search(r'<button class="tab" data-view="admin"[^>]*>(.*?)</button>', nav, re.S).group(1))
        self.assertLess(nav.index('data-view="admin"'), nav.index('id="add-stream"'))

    def test_sub_nav_has_the_sections_in_order_without_notifications(self):
        sub = re.search(r'<nav id="admin-nav" class="subnav" aria-label="Admin sections">(.*?)</nav>', INDEX, re.S)
        self.assertTrue(sub)
        self.assertEqual(re.findall(r'data-admin="(\w+)"', sub.group(1)), list(SECTIONS))
        self.assertIn("admin-head", tree().parents["admin-nav"])
        self.assertIn('id="admin-head" class="admin-head hidden"', INDEX)
        self.assertIn("Anyone who can open StreamInsight can change these settings.", " ".join(INDEX.split()))

    def test_sections_exist_with_view_class_and_scope_chips(self):
        for key, (view, chips) in SECTIONS.items():
            self.assertRegex(INDEX, r'<section id="%s" class="view[ "]' % view)
            if chips:
                heading = re.search(r"<h2>(.*?)</h2>", section(view), re.S).group(1)
                self.assertEqual(re.findall(r'<span class="scope-chip">([^<]+)</span', heading), chips, view)
        self.assertNotIn('admin-nt-scope', INDEX)

    def test_new_sections_follow_notifications_and_notifications_block_is_unchanged(self):
        order = [INDEX.index('<section id="%s"' % v) for v in ["notifications"] + NEW_VIEWS + ["alarms"]]
        self.assertEqual(order, sorted(order))
        nt = section("notifications")
        for needle in ('<h2 class="view-title">Notifications</h2>', 'id="nt-enabled"', 'id="nt-channels"', 'id="nt-rules"', 'id="nt-general"', 'id="nt-log"'):
            self.assertIn(needle, nt)


class Moves(unittest.TestCase):
    def test_ids_are_unique(self):
        ids = tree().ids
        self.assertEqual(sorted(i for i in set(ids) if ids.count(i) > 1), [])

    def test_inputs_and_maintenance_controls_live_only_in_admin(self):
        parents = tree().parents
        for control in ("import-inputs", "export-format", "export-inputs"):
            self.assertEqual(INDEX.count('id="%s"' % control), 1)
            self.assertIn("admin-inputs", parents[control], control)
        self.assertEqual(INDEX.count('id="clean-database"'), 1)
        self.assertIn("admin-maintenance", parents["clean-database"])
        self.assertNotIn('id="import-inputs"', section("overview"))
        self.assertNotIn('id="clean-database"', section("analysis"))
        self.assertIn("passphrases or other credentials", " ".join(section("admin-inputs").split()))

    def test_every_id_lookup_in_app_js_resolves(self):
        html_ids = set(tree().ids)
        created = set(re.findall(r"""\bid\s*=\s*["'`]([\w-]+)""", JS)) | set(re.findall(r"""\.id\s*=\s*['"]([\w-]+)""", JS))
        looked_up = set(re.findall(r"""\$\(\s*['"`]#([\w-]+)""", JS)) | set(re.findall(r"""getElementById\(\s*['"]([\w-]+)""", JS))
        dynamic = {i for i in looked_up if i.endswith("-")}  # prefixes of computed ids, e.g. $('#badge-' + side)
        self.assertEqual(sorted(looked_up - dynamic - html_ids - created), [])
        for needed in ("admin-head", "admin-nav", "admin-input-count", "admin-server-facts", "admin-storage",
                       "admin-server-error", "admin-server-refresh", "admin-reset-filters"):
            self.assertIn(needed, looked_up & html_ids)

    def test_handlers_for_moved_controls_are_unchanged(self):
        self.assertIn("$('#import-inputs').onclick = () => {", JS)
        self.assertIn("$('#export-inputs').onclick = () => {", JS)
        self.assertIn("$('#clean-database').onclick = () => openDatabaseDialog();", JS)
        self.assertIn("data-detail-action=\"history\"", JS)  # per-input history stays on the input


class Routing(unittest.TestCase):
    def body(self, name):
        start = JS.index("function %s(" % name)
        return JS[start:JS.index("\n}\n", start)]

    def test_admin_views_map(self):
        m = re.search(r"const ADMIN_VIEWS = \{(.*?)\};", JS, re.S)
        pairs = dict(re.findall(r"(\w+): '([\w-]+)'", m.group(1)))
        self.assertEqual(pairs, {k: v for k, (v, _) in SECTIONS.items()})

    def test_open_from_hash_opens_notifications_and_the_old_admin_alias(self):
        body = self.body("openFromHash")
        accepted = re.search(r"if \(!\[(.*?)\]\.includes\(view\)\) return;", body).group(1)
        names = re.findall(r"'(\w+)'", accepted)
        for name in ("overview", "alarms", "health", "notifications", "admin"):
            self.assertIn(name, names)
        self.assertIn("if (view === 'admin') return showAdmin(arg);", body)
        self.assertIn("if (view === 'admin' && arg === 'notifications') return show('notifications');", body)
        self.assertNotIn("showAdmin('notifications')", body)

    def test_show_handles_tab_mapping_hash_and_storage(self):
        body = self.body("show")
        for needle in ("if (view === 'admin') view = ADMIN_VIEWS[adminStoredSection()]", "const tab = tabOf(view)",
                       "$(`.tab[data-view=\"${tab}\"]`)", "history.replaceState(null, '', '#admin/' + section)",
                       "localStorage.setItem('streaminsight.adminSection', section)", "setAttribute('aria-current', 'page')",
                       "if (view === 'notifications') loadNotifications();"):
            self.assertIn(needle, body)
        self.assertRegex(body, r"else if \(/\^#admin\(")
        self.assertIn("'admin-server': () => loadAdminServer()", JS)
        self.assertIn("$$('#admin-nav button').forEach((b) => (b.onclick = () => showAdmin(b.dataset.admin)));", JS)
        stored = self.body("adminStoredSection")
        self.assertIn("ADMIN_VIEWS[key] && key !== 'inputs' ? key : 'display'", stored)

    def test_refresh_loop_is_unchanged_and_does_not_poll_server_facts(self):
        refresh = self.body("refresh")
        # cycle 23 U2: view loaders run beside the status refresh (background), not awaited inside it
        self.assertIn("else if (view === 'notifications') background('notifications', loadNotifications);", refresh)
        self.assertNotIn("loadAdmin", refresh)

    def test_server_section_uses_only_existing_endpoints_and_escapes(self):
        body = self.body("loadAdminServer")
        self.assertEqual(sorted(set(re.findall(r"api\('([^'?]+)", body))), ["/api/health", "/api/status"])
        self.assertIn("Promise.allSettled", body)
        for raw in ("d.label", "d.path"):
            self.assertIn("esc(%s)" % raw, body)
        self.assertNotRegex(body, r"method:\s*'(POST|DELETE)'")

    def test_clock_format_follows_other_tabs(self):
        m = re.search(r"window\.addEventListener\('storage', \(event\) => \{(.*?)\n\}\);", JS, re.S)
        self.assertTrue(m)
        self.assertIn("event.key !== 'streaminsight.clockFormat'", m.group(1))
        self.assertIn("$('#clock-format').value = clockFormat", m.group(1))

    def test_reset_saved_view_filters_keeps_theme_and_clock(self):
        start = JS.index("$('#admin-reset-filters').onclick")
        body = JS[start:JS.index("\n};\n", start)]
        self.assertIn("localStorage.removeItem('streamscope.alarmFilters')", body)
        self.assertIn("localStorage.removeItem('streaminsight.adminSection')", body)
        self.assertNotIn("si-theme", body)
        self.assertNotIn("clockFormat", body)
        self.assertIn("toast('Saved view filters cleared')", body)

    def test_theme_init_is_byte_unchanged(self):
        self.assertEqual(hashlib.md5((STATIC / "theme-init.js").read_bytes()).hexdigest(), THEME_INIT_MD5)

    def test_no_new_static_file(self):
        names = sorted(p.name for p in STATIC.iterdir() if p.is_file())
        self.assertNotIn("admin.js", names)

    def test_js_parses(self):
        if not shutil.which("node"):
            self.skipTest("node not available")
        subprocess.run(["node", "--check", str(STATIC / "app.js")], check=True)


class Accessibility(unittest.TestCase):
    def test_every_control_in_the_admin_sections_has_a_label(self):
        t = tree()
        admin = [c for c in t.controls if set(c["chain"]) & set(NEW_VIEWS)]
        self.assertGreaterEqual(len(admin), 3)
        for c in admin:
            self.assertTrue(c["wrapped"] or c["aria"] or c["id"] in t.label_for, c)

    def test_buttons_have_text_or_label_and_error_region_is_announced(self):
        for view in NEW_VIEWS:
            for b in re.findall(r"<button\b([^>]*)>(.*?)</button>", section(view), re.S):
                self.assertTrue(b[1].strip() or "aria-label" in b[0], b)
        self.assertIn('<p id="admin-server-error" role="alert"></p>', INDEX)


class Styles(unittest.TestCase):
    BLOCK = CSS[CSS.index("/* Admin page (cycle 18)"):]

    def test_new_rules_use_no_literal_colours(self):
        self.assertEqual(re.findall(r"#[0-9a-fA-F]{3,8}\b", self.BLOCK), [])
        self.assertNotRegex(self.BLOCK, r"\b(rgb|hsl)a?\(")

    def test_every_var_used_is_defined_in_light_and_both_dark_blocks(self):
        used = set(re.findall(r"var\((--[a-z0-9-]+)\)", self.BLOCK))
        self.assertTrue(used)
        light = CSS[CSS.index(":root {"):CSS.index("}", CSS.index(":root {"))]
        dark = CSS[CSS.index(":root[data-theme='dark'] {"):]
        dark = dark[:dark.index("}")]
        media = CSS[CSS.index(":root:not([data-theme='light']) {"):]
        media = media[:media.index("}")]
        for name in used - {"--mono"}:
            self.assertIn(name + ":", light, name)
            if name not in ("--brand",):
                self.assertIn(name + ":", dark, name)
                self.assertIn(name + ":", media, name)

    def test_required_classes_exist(self):
        for cls in (".subnav", ".admin-grid", ".scope-chip", ".kv-table"):
            self.assertIn(cls, self.BLOCK)
        self.assertRegex(self.BLOCK, r"@media \(max-width: 720px\) \{\s*\.admin-grid \{\s*grid-template-columns: 1fr;")


class Docs(unittest.TestCase):
    def test_guide_points_to_the_notifications_tab(self):
        self.assertIn("Open the <b>Notifications</b> tab", GUIDE)
        self.assertNotIn("<b>Admin</b> → <b>Notifications</b>", GUIDE)
        self.assertEqual(GUIDE.count("<li><b>Notifications</b> → <b>+ Add destination</b>"), 3)

    def test_ui_theme_doc_names_the_new_location(self):
        self.assertIn("**Admin > This browser**", (ROOT / "docs/ui-theme.md").read_text())

    def test_design_doc_exists(self):
        doc = (ROOT / "docs/design/cycle18-admin-page.md").read_text()
        self.assertIn("Admin", doc)


@unittest.skipUnless(SHOTS.is_dir(), "screenshots are not part of the public repository")
class Screenshots(unittest.TestCase):
    def test_shots_are_committed(self):
        names = {p.name for p in SHOTS.glob("*.jpg")}
        for needle in ("01-header-nav-light", "01-header-nav-dark", "02-admin-display-light", "02-admin-display-dark",
                       "03-notifications-via-alias-dark", "04-admin-inputs-light", "04-admin-maintenance-light", "05-admin-server-dark",
                       "06-narrow-admin-light", "06-narrow-admin-dark", "07-reload-dark-no-flash"):
            self.assertTrue(any(needle in n for n in names), needle)
        for p in SHOTS.glob("*.jpg"):
            self.assertGreater(p.stat().st_size, 5000, p.name)


if __name__ == "__main__":
    unittest.main()
