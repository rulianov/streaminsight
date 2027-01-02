"""Cycle 31 W2/W3 packaging checks that need no Docker: bash -n (and shellcheck when installed), YAML parsing of the compose
file and the Kaniko Job, static assertions on the Dockerfile, config parsing and `--dry-run` behaviour of si-docker.sh.

    python3 -m unittest discover -s tests/cycle31 -t .        (from the repository root; PyYAML optional, falls back to ruby)

Nothing here builds an image or contacts a host. What only a Docker host can verify is listed in archive/cycles-0-25:docs/cycle31-w2w3-implementation.md.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
PKG = ROOT / "packaging" / "docker"
SCRIPT = PKG / "si-docker.sh"
SHELL_FILES = [SCRIPT, PKG / "make-bundle.sh", PKG / "prepare-context.sh", PKG / "kaniko" / "build.sh"]


def load_yaml(path: Path):
    try:
        import yaml  # type: ignore
        return list(yaml.safe_load_all(path.read_text()))
    except ImportError:
        ruby = shutil.which("ruby")
        if not ruby:
            raise unittest.SkipTest("neither PyYAML nor ruby is available")
        out = subprocess.run([ruby, "-ryaml", "-rjson", "-e", "puts JSON.generate(YAML.load_stream(File.read(ARGV[0])))", str(path)],
                             capture_output=True, text=True, check=True)
        return json.loads(out.stdout)


def sh(*args: str, env: dict | None = None, check: bool = True) -> subprocess.CompletedProcess:
    e = {"PATH": os.environ["PATH"], "HOME": os.environ.get("HOME", "/tmp")}
    e.update(env or {})
    r = subprocess.run([str(a) for a in args], capture_output=True, text=True, env=e, cwd=ROOT)
    if check and r.returncode:
        raise AssertionError(f"{args} -> {r.returncode}\n{r.stdout}\n{r.stderr}")
    return r


CONFIG = {
    "http_port": 80, "database": "/tsanalyser/lib/streamscope/streamscope.db",
    "capture_dir": "/tsanalyser/lib/streamscope/captures", "upload_dir": "/tsanalyser/lib/streamscope/uploads",
    "cache_dir": "/tsanalyser/lib/streamscope/cache", "media_dirs": ["/mnt/nfs/a", "/mnt/nfs/a/sub", "/mnt/b"],
    "rcvbuf_bytes": 134217728, "streams": [{"id": "a", "passphrase": "SECRET-DO-NOT-PRINT"}, {"id": "b"}],
}


class Syntax(unittest.TestCase):
    def test_bash_syntax(self):
        for f in SHELL_FILES:
            with self.subTest(f=f.name):
                sh("bash", "-n", f)
                self.assertTrue(os.access(f, os.X_OK), f"{f} is not executable")

    def test_shellcheck_when_available(self):
        if not shutil.which("shellcheck"):
            self.skipTest("shellcheck not installed")
        for f in SHELL_FILES:
            with self.subTest(f=f.name):
                sh("shellcheck", "-S", "warning", "-e", "SC1090,SC1091", f)

    def test_python_files_compile(self):
        sh("python3", "-m", "py_compile", PKG / "si-healthcheck")

    def test_json_files(self):
        json.loads((PKG / "host" / "daemon.json").read_text())
        self.assertEqual(json.loads((PKG / "host" / "daemon.json").read_text())["data-root"], "/tsanalyser/docker")


class Compose(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        docs = load_yaml(PKG / "compose.yaml")
        cls.doc = docs[0]
        cls.svc = cls.doc["services"]["streamscope"]

    def test_host_network_and_no_limits(self):
        s = self.svc
        self.assertEqual(s["network_mode"], "host")
        self.assertNotIn("deploy", s)
        for k in ("cpus", "mem_limit", "memswap_limit", "cpuset", "cpu_shares", "ports", "privileged"):
            self.assertNotIn(k, s)

    def test_hardening(self):
        s = self.svc
        self.assertNotIn("init", s)   # D7: si-media-base already has tini as ENTRYPOINT
        self.assertTrue(s["read_only"])
        self.assertEqual(s["cap_drop"], ["ALL"])
        self.assertEqual(s["cap_add"], ["NET_BIND_SERVICE"])
        self.assertNotIn("no-new-privileges:true", s.get("security_opt", []))   # D6: breaks the file capability
        self.assertEqual(s["stop_grace_period"], "90s")
        self.assertEqual(s["stop_signal"], "SIGTERM")
        self.assertEqual(s["ulimits"]["nofile"], {"soft": 65536, "hard": 524288})
        self.assertEqual(s["user"], "${SI_UID}:${SI_GID}")

    def test_logging_and_healthcheck(self):
        s = self.svc
        self.assertEqual(s["logging"]["driver"], "journald")
        self.assertTrue(s["logging"]["options"]["tag"].endswith("streamscope"))
        self.assertEqual(s["healthcheck"]["test"], ["CMD", "si-healthcheck"])
        self.assertEqual(s["healthcheck"]["start_period"], "120s")

    def test_same_path_bind_mounts(self):
        vols = self.svc["volumes"]
        self.assertIn("${SI_DATA}:${SI_DATA}", vols)
        self.assertIn("${SI_CONF_DIR:-/etc/streamscope}:/etc/streamscope", vols)
        self.assertFalse([v for v in vols if "localtime" in v], "the mount lands on zoneinfo/Etc/UTC and shifts UTC")
        for v in vols:
            self.assertFalse(v.split(":")[0] and not v.startswith(("/", "$")), f"named volume would put data on the root disk: {v}")

    def test_test_host_overrides(self):
        raw = (PKG / "compose.yaml").read_text()
        self.assertIn("${SI_PROJECT:-streaminsight}", raw)
        self.assertIn("${SI_PREFIX:-}streamscope", raw)
        self.assertEqual(self.svc["labels"]["streaminsight.test-prefix"], "${SI_PREFIX:-}")

    def test_every_variable_is_in_env_example(self):
        raw = (PKG / "compose.yaml").read_text()
        used = set(re.findall(r"\$\{(SI_[A-Z_]+)", raw))
        example = (PKG / "env.example").read_text()
        for var in used:
            self.assertRegex(example, rf"(?m)^#? ?{var}=", f"{var} missing in env.example")


class KanikoJob(unittest.TestCase):
    def test_job_example(self):
        job = load_yaml(PKG / "kaniko" / "job.example.yaml")[0]
        self.assertEqual((job["kind"], job["metadata"]["namespace"]), ("Job", "streaminsight-build"))
        ctr = job["spec"]["template"]["spec"]["containers"][0]
        self.assertIn("@sha256:", ctr["image"], "Kaniko image must be pinned by digest")
        joined = " ".join(ctr["args"])
        for a in ("--cache=false", "--snapshot-mode=redo", "--use-new-run", "--dockerfile=/workspace/Dockerfile"):
            self.assertIn(a, joined)
        self.assertRegex(joined, r"--destination=\S+\.dkr\.ecr\.us-east-1\.amazonaws\.com/streaminsight/streamscope:")
        for a in ("BASE_IMAGE", "FFMPEG_IMAGE", "FFMPEG_MTIME"):
            self.assertIn(f"--build-arg={a}=", joined)
        self.assertEqual(job["spec"]["backoffLimit"], 0)
        # credentials only through the kaniko-aws Secret, never inline
        for e in ctr["env"]:
            if e["name"].startswith("AWS_") and e["name"] != "AWS_REGION":
                self.assertIn("secretKeyRef", e["valueFrom"])

    def test_matches_repo_template(self):
        tmpl = (ROOT / "deploy" / "kaniko" / "job.yaml.tmpl").read_text()
        for a in ("--cache=false", "--snapshot-mode=redo", "--use-new-run", "kaniko-aws", "kaniko-docker-config"):
            self.assertIn(a, tmpl)
            self.assertIn(a, (PKG / "kaniko" / "job.example.yaml").read_text())

    def test_wrapper_requires_pins(self):
        r = sh(PKG / "kaniko" / "build.sh", "streamscope", env={"ACCOUNT_ID": "1"}, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("BASE_IMAGE", r.stderr)


class Dockerfile(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.text = (PKG / "Dockerfile").read_text()
        cls.code = "\n".join(l for l in cls.text.splitlines() if not l.lstrip().startswith("#"))

    def test_pinned_inputs_have_no_defaults(self):
        self.assertRegex(self.code, r"(?m)^ARG BASE_IMAGE$")
        self.assertRegex(self.code, r"(?m)^ARG FFMPEG_IMAGE$")
        self.assertRegex(self.code, r"(?m)^ARG FFMPEG_MTIME$")
        self.assertNotIn(":latest", self.code)

    def test_same_static_ffmpeg(self):
        self.assertIn("COPY --from=ffmpeg /ffmpeg /ffprobe /usr/local/bin/", self.code)
        self.assertIn("touch -d", self.code)
        self.assertIn("n9.0.2-39-g7adfbe40dc-20261030", self.code)
        self.assertIn("173534088", self.code)

    def test_privilege_and_runtime(self):
        self.assertIn("setcap cap_net_bind_service=+ep", self.code)
        self.assertNotIn("\nUSER ", self.code)
        self.assertNotIn("\nVOLUME", self.code)
        self.assertIn("STOPSIGNAL SIGTERM", self.code)
        self.assertIn("STREAMSCOPE_DEPLOYMENT=docker", self.code)
        self.assertIn('CMD ["streamscope", "--config", "/etc/streamscope/config.json"]', self.code)
        self.assertIn("pip install --no-cache-dir -c constraints.txt", self.code)
        for extra in ("ingest", "upload-servers", "pdf"):
            self.assertIn(extra, self.code)

    def test_self_test_stage(self):
        for token in ("streamscope --help", "libvmaf", "selftest.py", "srt-live-transmit", "ristreceiver", "ccextractor",
                      "tesseract", "ionice", "import weasyprint, paramiko, smbprotocol, pyftpdlib"):
            self.assertIn(token, self.code)

    def test_pango_and_tzdata(self):
        for pkg in ("libpango-1.0-0", "libpangoft2-1.0-0", "fonts-dejavu-core", "tzdata", "libcap2-bin"):
            self.assertIn(pkg, self.code)

    def test_no_secrets_or_config_baked(self):
        self.assertNotRegex(self.code, r"(?i)(passphrase|password|AWS_SECRET)")
        self.assertNotIn("config.json ", self.code.replace('"/etc/streamscope/config.json"]', ""))

    def test_ffmpeg_static_dockerfile(self):
        t = (PKG / "ffmpeg-static" / "Dockerfile").read_text()
        self.assertIn("FROM scratch", t)
        self.assertIn("sha256sum -c", t)
        self.assertIn("PENDING", t)
        # the checksum is committed since the first Docker test (a 64-hex line); PENDING is only the placeholder state
        self.assertRegex((PKG / "ffmpeg-static" / "SHA256").read_text(), r"^(PENDING|[0-9a-f]{64})\b")

    def test_constraints_pinned(self):
        lines = [l for l in (PKG / "constraints.txt").read_text().splitlines() if l and not l.startswith("#")]
        self.assertTrue(lines)
        for l in lines:
            self.assertRegex(l, r"^[A-Za-z0-9_.-]+==\d")


class Installer(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="si-c31-test-"))
        self.cfg = self.tmp / "config.json"
        self.cfg.write_text(json.dumps(CONFIG))
        self.home = self.tmp / "home"
        self.env = {"SI_HOME": str(self.home), "SI_CONFIG": str(self.cfg), "SI_UID": "996", "SI_GID": "996"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def dry(self, *args: str, extra: dict | None = None, check: bool = True):
        return sh(SCRIPT, "--dry-run", *args, env={**self.env, **(extra or {})}, check=check)

    def test_derive_binds(self):
        out = json.loads(sh(SCRIPT, "derive-binds", self.cfg).stdout)
        self.assertEqual(out["data"], "/tsanalyser/lib/streamscope")
        self.assertEqual(out["extra_binds"], ["/mnt/b", "/mnt/nfs/a"])  # minimal distinct roots, nested one dropped
        self.assertEqual((out["http_port"], out["streams"]), (80, 2))

    def test_config_secrets_never_printed(self):
        r = self.dry("migrate-from-native", "--tag", "0.20.2-abc1234")
        self.assertNotIn("SECRET-DO-NOT-PRINT", r.stdout + r.stderr)

    def test_relative_path_rejected(self):
        bad = self.tmp / "bad.json"
        bad.write_text(json.dumps({**CONFIG, "capture_dir": "relative/captures"}))
        self.assertNotEqual(sh(SCRIPT, "derive-binds", bad, check=False).returncode, 0)

    def test_migrate_sequence(self):
        out = self.dry("migrate-from-native", "--tag", "0.20.2-abc1234").stdout
        order = [out.index(s) for s in ("docker pull", "sqlite3", "systemctl stop streamscope", "systemctl disable streamscope", " up -d")]
        self.assertEqual(order, sorted(order), out)
        self.assertIn("0.20.2-abc1234", out)

    def test_install_without_tag_uses_the_public_release(self):
        out = self.dry("install").stdout
        self.assertIn("docker pull docker.io/rulianov/streaminsight-streamscope:2.10.0", out)

    def test_upgrade_backup_before_switch(self):
        r = self.dry("upgrade", "0.20.3-def5678").stdout
        self.assertLess(r.index("sqlite3"), r.index("up -d"))

    def test_rollback_swaps_env(self):
        r = self.dry("rollback").stdout
        self.assertIn(".env.prev", r)
        self.assertIn("up -d", r)

    def test_revert_to_native(self):
        r = self.dry("revert-to-native").stdout
        self.assertLess(r.index(" down"), r.index("systemctl enable --now streamscope"))

    def test_backup_and_restore(self):
        b = self.dry("backup").stdout
        self.assertIn("sqlite3", b)
        self.assertIn("chmod -R go-rwx", b)
        self.assertNotIn("rsync", b)
        self.assertIn("rsync", self.dry("backup", "--with-media").stdout)
        d = self.tmp / "bk"
        d.mkdir()
        r = self.dry("restore", str(d)).stdout
        self.assertIn(".pre-restore", r)

    def test_real_sqlite_backup_snippet(self):
        import sqlite3
        src = self.tmp / "s.db"
        c = sqlite3.connect(src)
        c.execute("create table t(x)")
        c.execute("insert into t values (1)")
        c.commit()
        c.close()
        text = SCRIPT.read_text()
        snippet = re.search(r"SQLITE_BACKUP='(.*?)'\n", text, re.S).group(1)
        dst = self.tmp / "d.db"
        subprocess.run(["python3", "-c", snippet, str(src), str(dst)], check=True)
        self.assertEqual(sqlite3.connect(dst).execute("select x from t").fetchall(), [(1,)])

    def test_bench_prep_and_switch(self):
        self.assertIn("A/B-A/B", self.dry("bench-prep").stdout)
        self.assertIn("systemctl start streamscope", self.dry("bench-switch", "native").stdout)

    def test_offline_bundle_dry_run(self):
        r = sh(SCRIPT, "--dry-run", "offline-bundle", "0.20.2-abc1234", str(self.tmp), env=self.env)
        self.assertIn("docker save", r.stdout)
        self.assertIn("SHA256SUMS", r.stdout)

    def test_unknown_command(self):
        self.assertEqual(sh(SCRIPT, "frobnicate", check=False).returncode, 2)

    def test_help_lists_commands(self):
        out = sh(SCRIPT, "--help").stdout
        for c in ("migrate-from-native", "revert-to-native", "upgrade", "rollback", "backup", "restore", "bench-prep", "offline-bundle",
                  "test-cleanup", "--test"):
            self.assertIn(c, out)


class TestHostMode(unittest.TestCase):
    """Shared test host (root@198.51.100.59): prefix, own ports and dirs, nothing host-wide, cleanup only by label."""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="si-c31-test-"))
        self.home = self.tmp / "si-c31"
        (self.home / "conf").mkdir(parents=True)
        cfg = dict(CONFIG, http_port=18080, database=f"{self.home}/data/streamscope.db",
                   capture_dir=f"{self.home}/data/captures", upload_dir=f"{self.home}/data/uploads",
                   cache_dir=f"{self.home}/data/cache", media_dirs=[])
        (self.home / "conf" / "config.json").write_text(json.dumps(cfg))
        self.env = {"SI_HOME": str(self.home), "SI_UID": "1000", "SI_GID": "1000"}

    def tearDown(self):
        shutil.rmtree(self.tmp, ignore_errors=True)

    def dry(self, *args: str, check: bool = True):
        return sh(SCRIPT, "--dry-run", "--test", *args, env=self.env, check=check)

    def test_install_is_isolated(self):
        r = self.dry("install", "--tag", "0.20.2-abc1234")
        out = r.stdout + r.stderr
        self.assertIn("test mode", out)
        for forbidden in ("sysctl", "/etc/docker/daemon.json", "restart docker", "systemctl stop", "systemctl disable"):
            self.assertNotIn(forbidden, out.replace("host sysctl, /etc/docker/daemon.json and Docker restart are left alone", ""))
        self.assertIn(f"--project-directory {self.home}", out)

    def test_prefix_in_names(self):
        self.assertIn("-t si-c31-streamscope", self.dry("logs").stdout)
        self.assertIn("si-c31-streamscope", self.dry("status").stdout)

    def test_cleanup_is_label_scoped(self):
        out = self.dry("test-cleanup").stdout
        self.assertIn("label=streaminsight.test-prefix=si-c31-", out)
        self.assertNotIn("system prune", out)
        self.assertNotIn("volume rm", out)
        self.assertNotIn("docker rm -f $(docker ps -aq)", out)

    def test_cleanup_refuses_without_prefix(self):
        r = sh(SCRIPT, "--dry-run", "test-cleanup", env={"SI_HOME": str(self.home)}, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refusing", r.stderr)

    def test_cleanup_refuses_foreign_home(self):
        r = sh(SCRIPT, "--dry-run", "--test", "test-cleanup", env={"SI_HOME": "/opt/something-else"}, check=False)
        self.assertNotEqual(r.returncode, 0)
        self.assertIn("refusing to delete", r.stderr)

    def test_default_ports_and_dirs(self):
        text = SCRIPT.read_text()
        for token in ("SI_PREFIX:=si-c31-", "SI_HTTP_PORT:=18080", "SI_FTP_PORT:=12121", "SI_CONF_DIR:=$SI_HOME/conf"):
            self.assertIn(token, text)


class Bundle(unittest.TestCase):
    def test_verify_bundle_checksums(self):
        tmp = Path(tempfile.mkdtemp(prefix="si-c31-bundle-"))
        try:
            (tmp / "a.txt").write_text("x")
            sums = subprocess.run(["sha256sum", "a.txt"], cwd=tmp, capture_output=True, text=True)
            if sums.returncode:
                self.skipTest("sha256sum not available (macOS): bundle verify runs on Linux")
            (tmp / "SHA256SUMS").write_text(sums.stdout)
            self.assertEqual(sh(SCRIPT, "verify-bundle", tmp, env={"SI_HOME": str(tmp)}, check=False).returncode, 0)
            (tmp / "a.txt").write_text("tampered")
            self.assertNotEqual(sh(SCRIPT, "verify-bundle", tmp, env={"SI_HOME": str(tmp)}, check=False).returncode, 0)
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    def test_prepare_context_script_structure(self):
        t = (PKG / "prepare-context.sh").read_text()
        self.assertIn("git -C \"$ROOT\" archive", t)
        self.assertIn("VERSION", t)


if __name__ == "__main__":
    unittest.main()
