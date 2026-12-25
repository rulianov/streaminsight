"""One product version: the VERSION file at the repository root. `./si version X.Y.Z` writes it everywhere; this test fails when
something was changed by hand and no longer agrees. Skipped in an image build context, which has no services/ or deploy/."""
import re
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


@unittest.skipUnless((ROOT / "VERSION").is_file() and (ROOT / "services").is_dir() and (ROOT / "deploy").is_dir(), "not a repository checkout")
class ProductVersionTests(unittest.TestCase):
    def setUp(self):
        self.version = (ROOT / "VERSION").read_text().strip()

    def check(self, paths, pattern):
        for path in paths:
            with self.subTest(path=str(path.relative_to(ROOT))):
                found = re.findall(pattern, path.read_text(), flags=re.M)
                self.assertEqual(set(found), {self.version})

    def test_services(self):
        self.check(sorted(ROOT.glob("services/*/VERSION")), r"^(\S+)$")
        self.check([ROOT / "pyproject.toml", *sorted(ROOT.glob("services/*/pyproject.toml"))], r'^version = "([^"]*)"')

    def test_charts(self):
        charts = sorted(ROOT.glob("deploy/*/Chart.yaml"))
        self.check(charts, r"^version: (\S+)$")
        self.check(charts, r'^appVersion: "([^"]*)"$')

    def test_release_manifest(self):
        manifest = ROOT / "deploy" / "release" / f"release-{self.version}.env"
        self.assertTrue(manifest.is_file(), "run ./si version")
        self.check([manifest], r"^(?:APP_VERSION|TAG_\w+)=(\S+)$")

    def test_no_commit_pins(self):
        for script in sorted(ROOT.glob("services/*/prepare-context.sh")):
            with self.subTest(script=str(script.relative_to(ROOT))):
                self.assertNotIn("git archive", script.read_text())
                self.assertNotRegex(script.read_text(), r"BASELINE:-")


if __name__ == "__main__":
    unittest.main()
