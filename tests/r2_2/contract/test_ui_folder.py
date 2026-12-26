"""static/ui/ is served under /ui/ by both forms, shipped in the package and loaded before app.js."""
import re
import tomllib
import unittest
from pathlib import Path

from streamscope.app import ApiHandler

ROOT = Path(__file__).resolve().parents[3]
STATIC = ROOT / "src/streamscope/static"
MODULES = ("status.js", "help.js", "episodes.js")


class UiFolder(unittest.TestCase):
    def test_loaded_before_app_js(self):
        page = (STATIC / "index.html").read_text()
        for name in MODULES:
            self.assertTrue((STATIC / "ui" / name).is_file(), name)
            self.assertLess(page.index(f'src="/ui/{name}"'), page.index('src="/app.js"'), name)

    def test_packaged(self):
        data = tomllib.loads((ROOT / "pyproject.toml").read_text())
        self.assertIn("static/ui/*", data["tool"]["setuptools"]["package-data"]["streamscope"])

    def test_web_ui_serves_and_routes_the_prefix(self):
        nginx = (ROOT / "services/web-ui/nginx.conf").read_text()
        self.assertIn("location ^~ /ui/ {", nginx)
        self.assertIn("application/json json;", nginx)
        self.assertRegex((ROOT / "deploy/web-ui/values.yaml").read_text(), r"prefixPaths:\n\s+- /ui/\n")
        self.assertIn("type: PathPrefix", (ROOT / "deploy/web-ui/templates/httproute.yaml").read_text())
        self.assertRegex((ROOT / "services/web-ui/prepare-context.sh").read_text(), r"find \. -type f")

    def test_monolith_static_server(self):
        for path, kind in (("/ui/status.js", "javascript"), ("/ui/alarm-catalog.json", "application/json")):
            handler, sent = object.__new__(ApiHandler), []
            handler._send = lambda body, content_type, **kw: sent.append((body, content_type))
            handler._static(path)
            self.assertEqual(sent[0][0], (STATIC / path.lstrip("/")).read_bytes())
            self.assertIn(kind, sent[0][1])


if __name__ == "__main__":
    unittest.main()
