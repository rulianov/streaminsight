"""Offline checks for the UI theme + icon change (docs/ui-theme.md). No network, no cluster.

Run: python3 -m unittest discover -s tests/ui-theme -v        (stdlib only; helm tests skip without helm)
"""
import colorsys
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parents[1]
STATIC = ROOT / "src/streamscope/static"
sys.path.insert(0, str(HERE))
import contrast  # noqa: E402

PAGES = ["index.html", "notifications-guide.html"]
NEW_FILES = ["theme-init.js", "favicon.svg", "favicon.ico", "apple-touch-icon.png", "icon-192.png", "icon-512.png",
             "site.webmanifest"]
CSS = (STATIC / "styles.css").read_text()


def static_files():
    return sorted(p.name for p in STATIC.iterdir() if p.is_file())


class References(unittest.TestCase):
    def test_every_local_reference_exists(self):
        for page in PAGES:
            html = (STATIC / page).read_text()
            refs = re.findall(r'(?:href|src)="(/[^"#?]*)"', html)
            self.assertTrue(refs, page)
            for ref in refs:
                target = "index.html" if ref == "/" else ref.lstrip("/")
                self.assertTrue((STATIC / target).is_file(), "%s references missing %s" % (page, ref))

    def test_head_has_icon_theme_and_manifest_tags(self):
        for page in PAGES:
            head = (STATIC / page).read_text().split("</head>")[0]
            for needle in ['rel="icon" type="image/svg+xml" href="/favicon.svg"', 'href="/favicon.ico" sizes="48x48"',
                           'rel="apple-touch-icon"', 'rel="manifest" href="/site.webmanifest"',
                           'name="color-scheme" content="light dark"', '<script src="/theme-init.js">']:
                self.assertIn(needle, head, "%s head lacks %s" % (page, needle))
            self.assertEqual(len(re.findall(r'name="theme-color"', head)), 2, page)
            # theme-init must come before the stylesheet/first paint-critical content and be blocking (no async/defer)
            self.assertNotRegex(head, r'<script[^>]*(async|defer)[^>]*theme-init')

    def test_new_files_exist_and_are_valid(self):
        for name in NEW_FILES:
            self.assertTrue((STATIC / name).is_file(), name)
        self.assertTrue((STATIC / "favicon.ico").read_bytes().startswith(b"\x00\x00\x01\x00"))
        for name in ("apple-touch-icon.png", "icon-192.png", "icon-512.png"):
            self.assertTrue((STATIC / name).read_bytes().startswith(b"\x89PNG\r\n\x1a\n"), name)
        import json
        manifest = json.loads((STATIC / "site.webmanifest").read_text())
        self.assertEqual(manifest["name"], "StreamInsight")
        for icon in manifest["icons"]:
            self.assertTrue((STATIC / icon["src"].lstrip("/")).is_file(), icon["src"])

    def test_admin_has_theme_switch(self):
        """Cycle 18: the switch moved from the header to Admin > This browser (same id, theme-init.js unchanged)."""
        html = (STATIC / "index.html").read_text()
        m = re.search(r'<select id="theme-select" aria-label="([^"]+)">(.*?)</select>', html, re.S)
        self.assertTrue(m, "theme select missing")
        self.assertEqual(re.findall(r'value="(\w+)"', m.group(2)), ["system", "light", "dark"])
        section = re.search(r'<section id="admin-display"[^>]*>(.*?)</section>', html, re.S)
        self.assertTrue(section, "admin-display section missing")
        self.assertIn('id="theme-select"', section.group(1))
        self.assertNotIn("theme-select", html.split("<header>")[1].split("</header>")[0])

    def test_theme_init_contract(self):
        js = (STATIC / "theme-init.js").read_text()
        for needle in ["'si-theme'", "prefers-color-scheme: dark", "try {", "dataset.theme", "si-themechange"]:
            self.assertIn(needle, js)


class Servers(unittest.TestCase):
    def setUp(self):
        self.nginx = (ROOT / "services/web-ui/nginx.conf").read_text()

    def test_nginx_types_cover_every_static_extension(self):
        types = re.search(r"types \{(.*?)\}", self.nginx, re.S).group(1)
        mapped = {}
        for mime, exts in re.findall(r"^\s*(\S+)\s+([^;]+);", types, re.M):
            for ext in exts.split():
                mapped[ext] = mime
        for name in static_files():
            ext = name.rsplit(".", 1)[1]
            self.assertIn(ext, mapped, "nginx types{} lacks ." + ext)
        self.assertEqual(mapped["svg"], "image/svg+xml")
        self.assertEqual(mapped["ico"], "image/x-icon")
        self.assertEqual(mapped["png"], "image/png")
        self.assertEqual(mapped["webmanifest"], "application/manifest+json")
        self.assertEqual(mapped["js"], "text/javascript")  # parity with the monolith

    def test_nginx_has_location_and_cache_rule_for_every_file(self):
        locations = re.findall(r"location (?:= (\S+)|~ (\S+)) \{", self.nginx)
        exact = {a for a, _ in locations if a}
        regexes = [b for _, b in locations if b]
        for name in static_files():
            path = "/" + name
            ok = path in exact or any(re.match(rx.replace("\\\\", "\\"), path) for rx in regexes)
            self.assertTrue(ok, "no nginx location for " + path)
        icon_block = re.search(r"location ~ \S+ \{(.*?)\n    \}", self.nginx, re.S).group(1)
        self.assertIn("max-age=86400", icon_block)
        self.assertRegex(self.nginx, r"location = /theme-init\.js \{\s*add_header Cache-Control \"no-cache\"")

    def test_monolith_registers_types_and_icon_caching(self):
        src = (ROOT / "src/streamscope/app.py").read_text()
        types = dict(re.findall(r'"(\.\w+)": "([^"]+)"', re.search(r"STATIC_TYPES = \{(.*?)\}", src, re.S).group(1)))
        self.assertEqual(types, {".svg": "image/svg+xml", ".ico": "image/x-icon", ".png": "image/png",
                                 ".webmanifest": "application/manifest+json"})
        self.assertIn("STATIC_CACHED", src)
        self.assertIn("max-age=86400", src)
        # the monolith serves any file inside static/ (read_bytes of the joined path): nothing else to register
        self.assertIn('self.static_root.joinpath(relative).read_bytes()', src)
        self.assertIn('static/*', (ROOT / "pyproject.toml").read_text())

    def test_no_csp_so_inline_free_design_is_not_required_but_script_is_external(self):
        # Neither server sends a CSP today; the bootstrap is an external blocking script anyway so a future CSP
        # with script-src 'self' keeps working.
        self.assertNotIn("Content-Security-Policy", self.nginx)
        # The only CSP in app.py is the sandbox for generated PQ report documents (cycle 20 W6), never the app pages.
        app_py = (ROOT / "src/streamscope/app.py").read_text()
        for line in app_py.splitlines():
            if "Content-Security-Policy" in line:
                self.assertIn("default-src 'none'", line)
        for page in PAGES:
            self.assertNotRegex((STATIC / page).read_text().split("</head>")[0], r"<script>[^<]")


class Routing(unittest.TestCase):
    def test_httproute_lists_every_static_file(self):
        values = (ROOT / "deploy/web-ui/values.yaml").read_text()
        block = re.search(r"exactPaths:\n((?:\s+- \S+\n)+)", values).group(1)
        paths = re.findall(r"- (\S+)", block)
        expected = {"/"} | {"/" + n for n in static_files()}
        self.assertEqual(set(paths), expected)
        self.assertEqual(len(paths), len(set(paths)))

    @unittest.skipUnless(shutil.which("helm"), "helm not installed")
    def test_helm_lint_and_template(self):
        app_version = re.search(r'appVersion: "([^"]+)"', (ROOT / "deploy/web-ui/Chart.yaml").read_text()).group(1)
        args = ["--set", "image.repository=example.invalid/web-ui", "--set", "image.tag=%s-test" % app_version]
        lint = subprocess.run(["helm", "lint", str(ROOT / "deploy/web-ui")] + args, capture_output=True, text=True)
        self.assertEqual(lint.returncode, 0, lint.stdout + lint.stderr)
        out = subprocess.run(["helm", "template", "w", str(ROOT / "deploy/web-ui")] + args, capture_output=True,
                             text=True)
        self.assertEqual(out.returncode, 0, out.stderr)
        rendered = set(re.findall(r'type: Exact, value: "([^"]+)"', out.stdout))
        self.assertEqual(rendered, {"/"} | {"/" + n for n in static_files()})
        self.assertIn('app.kubernetes.io/version: "%s"' % app_version, out.stdout)


class ByteIdentical(unittest.TestCase):
    def test_web_ui_context_equals_src_static(self):
        """prepare-context.sh (git archive of BASELINE=HEAD) must reproduce src static byte for byte.
        Only meaningful when the static dir is committed and clean, otherwise skipped."""
        dirty = subprocess.run(["git", "status", "--porcelain", "--", "src/streamscope/static"], cwd=ROOT,
                               capture_output=True, text=True).stdout.strip()
        if dirty:
            self.skipTest("src/streamscope/static has uncommitted changes")
        out = tempfile.mkdtemp()
        try:
            env = dict(os.environ, BASELINE="HEAD")
            run = subprocess.run(["bash", str(ROOT / "services/web-ui/prepare-context.sh"), out], cwd=ROOT, env=env,
                                 capture_output=True, text=True)
            self.assertEqual(run.returncode, 0, run.stdout + run.stderr)
            shipped = Path(out) / "static"
            tree = sorted(p.relative_to(STATIC).as_posix() for p in STATIC.rglob("*") if p.is_file())
            self.assertEqual(sorted(p.relative_to(shipped).as_posix() for p in shipped.rglob("*") if p.is_file()), tree)
            for name in tree:
                a = hashlib.sha256((shipped / name).read_bytes()).hexdigest()
                b = hashlib.sha256((STATIC / name).read_bytes()).hexdigest()
                self.assertEqual(a, b, name)
            sums = (Path(out) / "static.sha256").read_text().split("\n")
            self.assertEqual(len([s for s in sums if s]), len(tree))
            dockerfile = (Path(out) / "Dockerfile").read_text()
            self.assertRegex(dockerfile, r"(?m)^ARG BASELINE=[0-9a-f]{7}$")
        finally:
            shutil.rmtree(out, ignore_errors=True)


class Palette(unittest.TestCase):
    def setUp(self):
        self.light, self.dark, self.media = contrast.blocks(CSS)

    # Variables that intentionally keep the same value in the dark theme (brand colours, header, fonts, dark-on-yellow text)
    SAME_IN_DARK = {"--brand", "--brand-hover", "--header", "--mono", "--on-brand", "--dialog-ink-unused"}

    def test_dark_defines_every_light_variable_except_the_brand_constants(self):
        missing = set(self.light) - set(self.dark) - self.SAME_IN_DARK - {"color-scheme"}
        self.assertEqual(missing, set(), "dark palette lacks %s" % sorted(missing))
        self.assertEqual(self.dark.get("color-scheme"), "dark")
        self.assertEqual(self.light.get("color-scheme"), "light")

    def test_dark_has_no_unknown_variables(self):
        self.assertEqual(set(self.dark) - set(self.light), set())

    def test_media_copy_equals_data_theme_block(self):
        self.assertEqual(self.dark, self.media)

    def test_every_var_used_in_css_is_defined(self):
        used = set(re.findall(r"var\((--[a-z0-9-]+)", CSS)) | set(re.findall(r"var\((--[a-z0-9-]+)", (STATIC / "app.js").read_text()))
        self.assertEqual(used - set(self.light), set())

    def test_light_theme_values_are_the_original_ones(self):
        original = {"--ink": "#202020", "--muted": "#60636a", "--line": "#d8dadd", "--paper": "#f5f5f6",
                    "--panel": "#fff", "--brand": "#ffdb1c", "--brand-hover": "#edc900", "--brand-soft": "#fff8cc",
                    "--brand-border": "#8a7400", "--green": "#167b5b", "--cyan": "#157b91", "--red": "#c33d32",
                    "--amber": "#c17a16", "--blue": "#285ea8", "--header": "#181818"}
        for k, v in original.items():
            self.assertEqual(self.light[k], v, k)

    def test_contrast_pairs(self):
        rows, failures = contrast.table()
        self.assertEqual(failures, [])

    # ---- no hard-coded light surfaces / dark text left in rules
    # Selector -> reason it may keep literal colours (areas that are dark in both themes or colour-coded chrome).
    ALLOW_SELECTORS = {
        "header": "header is dark in both themes",
        ".nt-switch span::after": "white knob of the toggle on a coloured track",
        ".gop-cell.cur": "white outline on the dark inspector grid",
        ".gop-cell.t-x": "picture-type colour code (pale grey, dark label) shown on the always-dark inspector",
        ".pt-other": "same colour code for the picture-type badge on the video stage",
    }

    @staticmethod
    def rules():
        for m in re.finditer(r"([^{}]+)\{([^{}]*)\}", re.sub(r"/\*.*?\*/", "", CSS, flags=re.S)):
            sel = " ".join(m.group(1).split())
            if sel.startswith(":root") or sel.startswith("@media") or sel.startswith("@keyframes"):
                continue
            yield sel, m.group(2)

    @staticmethod
    def lightness(hexcolor):
        h = hexcolor.lstrip("#")
        h = "".join(c * 2 for c in h) if len(h) in (3, 4) else h
        r, g, b = (int(h[i:i + 2], 16) / 255 for i in (0, 2, 4))
        return colorsys.rgb_to_hls(r, g, b)[1]

    def test_no_light_background_literals(self):
        bad = []
        for sel, body in self.rules():
            if sel in self.ALLOW_SELECTORS:
                continue
            for decl in body.split(";"):
                m = re.match(r"\s*background(?:-color)?:\s*(.*)", decl, re.S)
                if not m:
                    continue
                for h in re.findall(r"#[0-9a-fA-F]{3,8}\b", m.group(1)):
                    if len(h) in (4, 7) and self.lightness(h) > 0.8:
                        bad.append("%s { background: %s }" % (sel, h))
        self.assertEqual(bad, [], "hard-coded light backgrounds, use a variable: %s" % bad)

    def test_no_dark_text_literals(self):
        bad = []
        for sel, body in self.rules():
            if sel in self.ALLOW_SELECTORS:
                continue
            for decl in body.split(";"):
                m = re.match(r"\s*color:\s*(#[0-9a-fA-F]{3,8})\b", decl)
                if m and len(m.group(1)) in (4, 7) and self.lightness(m.group(1)) < 0.25:
                    # dark text on a literal light-coloured fill (amber / yellow badges, gop cells, thumb) is fine
                    if re.search(r"background:\s*#", body) or sel in (".gop-cell", ".pt"):
                        continue
                    bad.append("%s { color: %s }" % (sel, m.group(1)))
        self.assertEqual(bad, [], "hard-coded dark text colours: %s" % bad)

    def test_no_literal_ink_or_panel_values(self):
        for sel, body in self.rules():
            self.assertNotRegex(body, r"#202020\b", sel)
            self.assertNotRegex(body, r"background:\s*#fff\b(?!f)", sel) if sel not in self.ALLOW_SELECTORS else None

    def test_guide_page_has_matching_dark_blocks(self):
        html = (STATIC / "notifications-guide.html").read_text()
        a = re.search(r":root\[data-theme='dark'\] \{(.*?)\n      \}", html, re.S).group(1)
        b = re.search(r":root:not\(\[data-theme='light'\]\) \{(.*?)\n        \}", html, re.S).group(1)
        norm = lambda s: re.sub(r"\s+", " ", s).strip()
        self.assertEqual(norm(a), norm(b))
        # the guide's dark values come from the same palette as styles.css for the shared names
        for name in ("--ink", "--muted", "--line", "--paper", "--panel", "--red", "--amber", "--blue", "--green"):
            self.assertIn("%s: %s" % (name, self.dark[name]), a)

    def test_app_js_charts_use_theme_helpers(self):
        js = (STATIC / "app.js").read_text()
        for literal in ("'#66717d'", "'#e1e6e9'", "'#c5ccd1'", "'#1f2a33'"):
            self.assertNotIn(literal, js, literal)
        for needle in ("function cssVar", "function tc(", "'si-themechange'", "getComputedStyle(document.documentElement)"):
            self.assertIn(needle, js)
        self.assertEqual(len(re.findall(r"drawTimelines\(\); drawPqChart\(\);", js)), 1)


class Versions(unittest.TestCase):
    def test_versions_consistent(self):
        """No pinned numbers (versions are assigned at merge): VERSION and chart appVersion agree, CHANGELOG has a version heading."""
        self.assertRegex((ROOT / "pyproject.toml").read_text(), r'(?m)^version = "\d+\.\d+\.\d+"$')
        web = (ROOT / "services/web-ui/VERSION").read_text().strip()
        self.assertRegex(web, r"^\d+\.\d+\.\d+$")
        chart = (ROOT / "deploy/web-ui/Chart.yaml").read_text()
        self.assertIn('appVersion: "%s"' % web, chart)
        self.assertRegex((ROOT / "services/web-ui/CHANGELOG.md").read_text(), r"\A# Changelog\n\n## \d+\.\d+\.\d+\n")


if __name__ == "__main__":
    unittest.main()
