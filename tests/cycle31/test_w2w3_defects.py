"""Cycle 31 packaging defects D1-D8 (found on the first Docker test host). Docker-free: a fake `docker` records its calls.

    python3 -m unittest tests/cycle31/test_w2w3_defects.py
"""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from .test_w2w3_packaging import CONFIG, PKG, SCRIPT, sh

FAKE = """#!/usr/bin/env bash
echo "SI_TAG=${SI_TAG:-} $*" >> "$FAKE_LOG"
case "$1 $2" in
  "image inspect") exit "${FAKE_INSPECT_RC:-1}";;
esac
[[ "$1" == inspect ]] && echo healthy
[[ "$1" == compose && "$2" == version ]] && echo v2
exit 0
"""


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="si-c31-def-"))
        self.cfg = self.tmp / "config.json"
        self.cfg.write_text(json.dumps(CONFIG))
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.bin = self.tmp / "bin"
        self.bin.mkdir()
        self.fake = self.bin / "docker"
        self.fake.write_text(FAKE)
        self.fake.chmod(0o755)
        self.log = self.tmp / "fake.log"
        self.log.write_text("")
        self.env = {"SI_HOME": str(self.home), "SI_CONFIG": str(self.cfg), "SI_UID": "1234", "SI_GID": "2345",
                    "SI_DOCKER_BIN": str(self.fake), "FAKE_LOG": str(self.log), "SI_HEALTH_WAIT": "5",
                    "PATH": f"{self.bin}:{os.environ['PATH']}"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def calls(self) -> list[str]:
        return self.log.read_text().splitlines()

    def pulls(self) -> list[str]:
        return [x for x in self.calls() if x.split(" ", 1)[1].startswith("pull ")]


class SelfTestRunner(unittest.TestCase):
    """D1/D2: the image self-test runs the legacy suite from tests/ and filters exactly one flaky test."""

    def test_dockerfile_uses_runner_not_discover(self):
        t = (PKG / "Dockerfile").read_text()
        code = "\n".join(l for l in t.splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("unittest discover", code)
        self.assertIn("(cd tests && python ../selftest.py)", code)
        self.assertIn("COPY packaging/upload-servers ./packaging/upload-servers", code)
        self.assertIn("COPY selftest.py ./selftest.py", code)
        self.assertLess(code.index("selftest.py)"), code.index("rm -rf /opt/streamscope/tests"))

    def test_context_carries_runner_and_upload_servers(self):
        t = (PKG / "prepare-context.sh").read_text()
        self.assertIn("packaging/upload-servers", t)
        self.assertIn("selftest.py", t)
        self.assertTrue((PKG / "selftest.py").is_file())

    def test_filter_excludes_only_the_flaky_test(self):
        sys.path.insert(0, str(PKG))
        d = Path(tempfile.mkdtemp(prefix="si-c31-st-"))
        try:
            (d / "test_a.py").write_text(
                "import unittest\n"
                "class RistReceiverTests(unittest.TestCase):\n"
                "    def test_statistics_and_alarms(self): self.fail('flaky')\n"
                "    def test_other(self): pass\n"
                "class OtherTests(unittest.TestCase):\n"
                "    def test_statistics_and_alarms(self): pass\n")
            import selftest
            suite, skipped = selftest.build_suite(str(d))
            self.assertEqual(len(skipped), 1)
            self.assertIn("RistReceiverTests.test_statistics_and_alarms", skipped[0])
            self.assertEqual(suite.countTestCases(), 2)
        finally:
            sys.path.remove(str(PKG))
            sys.modules.pop("test_a", None)
            shutil.rmtree(d, ignore_errors=True)


class ImageSkipPull(Base):
    """D3."""

    def test_dry_run_still_shows_pull(self):
        out = sh(SCRIPT, "--dry-run", "upgrade", "0.20.3-def5678", env=self.env).stdout
        self.assertIn("pull", out)

    def test_upgrade_skips_pull_when_tag_is_local(self):
        (self.home / ".env").write_text("SI_TAG=0.20.2-abc1234\n")
        sh(SCRIPT, "upgrade", "0.20.3-def5678", env={**self.env, "FAKE_INSPECT_RC": "0"}, check=False)
        c = self.calls()
        self.assertTrue(any(" image inspect " in x for x in c), c)
        self.assertEqual(self.pulls(), [], c)

    def test_upgrade_pulls_when_tag_is_absent(self):
        (self.home / ".env").write_text("SI_TAG=0.20.2-abc1234\n")
        sh(SCRIPT, "upgrade", "0.20.3-def5678", env={**self.env, "FAKE_INSPECT_RC": "1"}, check=False)
        self.assertTrue(self.pulls(), self.calls())

    def test_make_bundle_skips_pull_when_local(self):
        out = self.tmp / "out"
        out.mkdir()
        sh(PKG / "make-bundle.sh", "0.20.3-def5678", str(out), env={**self.env, "FAKE_INSPECT_RC": "0"}, check=False)
        self.assertEqual(self.pulls(), [], self.calls())
        sh(PKG / "make-bundle.sh", "0.20.3-def5678", str(out), env={**self.env, "FAKE_INSPECT_RC": "1"}, check=False)
        self.assertTrue(self.pulls())

    def test_make_bundle_dry_run_shows_pull(self):
        out = sh(PKG / "make-bundle.sh", "0.20.3-def5678", str(self.tmp), env={**self.env, "DRY_RUN": "1"}).stdout
        self.assertIn("docker pull", out)


class EnvResourcing(Base):
    """D4: compose reads the .env as it is NOW, not the one loaded at start."""

    def test_rollback_uses_restored_tag(self):
        (self.home / ".env").write_text("SI_TAG=failed-tag\n")
        (self.home / ".env.prev").write_text("SI_TAG=good-tag\n")
        sh(SCRIPT, "rollback", env=self.env, check=False)
        ups = [x for x in self.calls() if " compose " in x and " up " in x]
        self.assertTrue(ups, self.calls())
        self.assertTrue(all(x.startswith("SI_TAG=good-tag ") for x in ups), ups)

    def test_bench_switch_ignores_stale_shell_env(self):
        (self.home / ".env").write_text("SI_TAG=env-tag\n")
        sh(SCRIPT, "bench-switch", "docker", env={**self.env, "SI_TAG": "stale"}, check=False)
        ups = [x for x in self.calls() if " compose " in x and " up " in x]
        self.assertTrue(ups and all(x.startswith("SI_TAG=env-tag ") for x in ups), ups)

    def test_compose_function_sources_env_with_allexport(self):
        t = SCRIPT.read_text()
        body = t[t.index("compose() {"):]
        body = body[:body.index("\n}\n")]
        self.assertIn("set -a", body)
        self.assertIn('source "$SI_HOME/.env"', body)
        self.assertLess(body.index("source"), body.index('run "$DOCKER" compose'))


class RestoreChown(Base):
    """D5."""

    def test_restore_chown_uses_si_uid_gid(self):
        bk = self.tmp / "bk"
        bk.mkdir()
        out = sh(SCRIPT, "--dry-run", "restore", str(bk), env=self.env).stdout
        self.assertIn("chown 1234:2345", out)


class UpgradeAndBackupKeepUp(Base):
    """Found on a Docker host with 2.7.1: an upgrade kept the old compose file and a backup left the app's settings out."""

    def test_upgrade_brings_the_compose_file_of_the_release(self):
        (self.home / ".env").write_text("SI_TAG=2.1.0\n")
        (self.home / "compose.yaml").write_text("old\n")
        data = self.tmp / "data"
        data.mkdir()
        (data / "s.db").touch()
        self.cfg.write_text(json.dumps({"database": str(data / "s.db")}))
        (data / "shares.json").write_text("{}")
        (self.bin / "curl").write_text("#!/bin/sh\nexit 0\n")       # the health check after the switch passes
        (self.bin / "curl").chmod(0o755)
        sh(SCRIPT, "upgrade", "2.7.1", env={**self.env, "SI_CONF_DIR": str(self.bin), "SI_UID": str(os.getuid()),
                                            "SI_GID": str(os.getgid())})
        self.assertIn("image:", (self.home / "compose.yaml").read_text())
        self.assertEqual((self.home / "compose.yaml.prev").read_text(), "old\n")
        self.assertEqual([p.name for p in self.home.glob("backups/*/data-settings/*")], ["shares.json"])


class NoNewPrivilegesAndInit(unittest.TestCase):
    """D6/D7: also guards the text, not only the parsed YAML."""

    def test_compose_has_neither(self):
        code = "\n".join(l for l in (PKG / "compose.yaml").read_text().splitlines() if not l.lstrip().startswith("#"))
        self.assertNotIn("no-new-privileges", code)
        self.assertNotIn("security_opt", code)
        self.assertNotIn("init:", code)
        self.assertIn("NET_BIND_SERVICE", code)
        self.assertIn("- ALL", code)

    def test_readme_row(self):
        r = (PKG / "README.md").read_text()
        self.assertIn("no-new-privileges", r)
        self.assertIn("must NOT be set", r)


class ConfigDirWritable(Base):
    """D8."""

    def test_preflight_mentions_config_dir_check(self):
        r = sh(SCRIPT, "--dry-run", "preflight", env=self.env)
        self.assertIn("writable by uid 1234", r.stdout + r.stderr)
        self.assertIn("config.tmp", r.stdout + r.stderr)

    def test_readme_documents_it(self):
        self.assertIn("config.tmp", (PKG / "README.md").read_text())


if __name__ == "__main__":
    unittest.main()
