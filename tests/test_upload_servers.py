"""Cycle 20 W9: upload servers. Desired state and secrets (streamscope.upload_servers), the root helper
(packaging/upload-servers/streamscope-upload-servers) run against a temporary root with stubbed system commands, golden
renders of the sshd drop-in, Samba share and NFS export, the inbox watcher (streamscope.inbox) with a fake clock, and the
pyftpdlib child for real on 127.0.0.1 (skipped without pyftpdlib).

Run: PYTHONPATH=src python -m unittest tests.test_upload_servers -v
Regenerate goldens (review the diff!): UPDATE_GOLDENS=1 PYTHONPATH=src python -m unittest tests.test_upload_servers"""
import base64
import contextlib
import ftplib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import socket
import ssl
import subprocess
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from streamscope.inbox import InboxWatcher, is_temp, temp_owner
from streamscope.library import LibraryRoots
from streamscope.monitor import MonitorManager
from streamscope.upload_servers import (ServerError, UploadServers, scrypt_hash, scrypt_verify,
                                        ssh_key_fingerprint)

ROOT = Path(__file__).resolve().parents[1]
HELPER_PATH = ROOT / "packaging/upload-servers/streamscope-upload-servers"
GOLDEN = ROOT / "tests/cycle20/ingest-upload-golden"
PASSWORD = "Upl0ad-Secret-77"


def load_helper():
    loader = importlib.machinery.SourceFileLoader("si_upload_helper", str(HELPER_PATH))
    spec = importlib.util.spec_from_loader("si_upload_helper", loader)
    module = importlib.util.module_from_spec(spec)
    loader.exec_module(module)
    return module


helper = load_helper()


def ed25519_key(seed: bytes = b"k", comment: str = "user@host") -> str:
    blob = b"".join(len(p).to_bytes(4, "big") + p for p in (b"ssh-ed25519", hashlib.sha256(seed).digest()))
    return f"ssh-ed25519 {base64.b64encode(blob).decode()} {comment}"


LAB_POLICY = {"helper_version": "1.0", "inbox": "/tsanalyser/lib/streamscope/pq/inbox",
              "protocols": ["sftp", "ftp", "smb", "nfs"], "max_accounts": 8, "account_prefix": "siup-",
              "allowed_networks_max": ["192.0.2.0/24", "203.0.113.0/24"],
              "manage_units": {"sftp": False, "smb": True, "nfs": True}, "firewall": "auto",
              "service_user": "streamscope", "uid": 996, "gid": 996}


def lab_desired(**servers):
    base = {"sftp": {"enabled": True, "allowed_networks": ["192.0.2.0/24", "203.0.113.0/24"],
                     "options": {"password_auth": True}},
            "ftp": {"enabled": False, "allowed_networks": [], "options": {"passive_ports": [50000, 50049]}},
            "smb": {"enabled": True, "allowed_networks": ["192.0.2.0/24", "203.0.113.0/24"],
                    "options": {"encrypt": "desired"}},
            "nfs": {"enabled": True, "allowed_networks": ["192.0.2.0/24"], "options": {}}}
    base.update(servers)
    return {"version": 1, "generation": 3, "inbox": LAB_POLICY["inbox"], "servers": base,
            "accounts": [{"name": "lab1", "protocols": ["sftp", "smb"], "keys": [ed25519_key()], "locked": False},
                         {"name": "enc", "protocols": ["ftp"], "keys": [], "locked": False}]}


# ---------------------------------------------------------------------------------------------- app side
class UploadServersTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.inbox = self.root / "pq" / "inbox"
        self.inbox.mkdir(parents=True)
        self.policy = self.root / "policy.json"
        self.policy.write_text(json.dumps({**LAB_POLICY, "inbox": str(self.inbox)}))
        self.helper_file = self.root / "helper"
        self.helper_file.write_text("#!")
        self.settings = {"upload_servers_policy": str(self.policy),
                         "upload_servers_status": str(self.root / "run" / "status.json"),
                         "upload_servers_helper": str(self.helper_file)}
        self.srv = self.make()

    def make(self):
        return UploadServers(self.settings, self.inbox, self.root / "data", self.root / "etc", hostname="lab.host",
                             start_ftp=False)

    def tearDown(self):
        self.srv.stop()
        self.tmp.cleanup()

    def test_defaults_all_off_and_endpoints(self):
        view = self.srv.public()
        self.assertTrue(view["helper"]["installed"])
        self.assertEqual({p: s["state"] for p, s in view["servers"].items()},
                         {"sftp": "off", "ftp": "off", "smb": "off", "nfs": "off"})
        self.assertEqual(view["servers"]["smb"]["endpoint"]["url"], "\\\\lab.host\\pq-inbox")
        self.assertEqual(view["servers"]["sftp"]["endpoint"]["url"], "sftp://lab.host:22/inbox")
        self.assertIn("no authentication", view["servers"]["nfs"]["warnings"][0])

    def test_network_rules(self):
        with self.assertRaisesRegex(ServerError, "NFS needs at least one allowed network"):
            self.srv.put_server("nfs", {"enabled": True, "allowed_networks": []})
        with self.assertRaisesRegex(ServerError, "192.168.1.0/24 is outside the networks the administrator allows"):
            self.srv.put_server("smb", {"enabled": True, "allowed_networks": ["192.168.1.0/24"]})
        with self.assertRaisesRegex(ServerError, "not a network"):
            self.srv.put_server("smb", {"enabled": True, "allowed_networks": ["lab"]})
        result, status = self.srv.put_server("nfs", {"enabled": True, "allowed_networks": ["192.0.2.0/24"]})
        self.assertEqual(status, 202)
        self.assertEqual(result["state"], "applying")
        desired = json.loads((self.root / "etc" / "upload-servers.json").read_text())
        self.assertEqual(desired["servers"]["nfs"]["allowed_networks"], ["192.0.2.0/24"])
        self.assertEqual(os.stat(self.root / "etc" / "upload-servers.json").st_mode & 0o777, 0o640)
        status_file = Path(self.settings["upload_servers_status"])
        status_file.parent.mkdir()
        status_file.write_text(json.dumps({"helper_version": "1.0", "generation": desired["generation"],
                                           "servers": {"nfs": {"state": "running"}}}))
        self.assertEqual(self.srv.public()["servers"]["nfs"]["state"], "running")
        status_file.write_text(json.dumps({"helper_version": "2.0", "generation": desired["generation"]}))
        self.assertIn("not supported", self.srv.public()["servers"]["nfs"]["error"])

    def test_helper_missing(self):
        self.policy.unlink()
        self.helper_file.unlink()
        view = self.srv.public()
        self.assertFalse(view["helper"]["installed"])
        self.assertIn("install.sh", view["helper"]["install_command"])
        self.assertEqual(view["servers"]["sftp"]["state"], "not permitted")
        with self.assertRaisesRegex(ServerError, "the system helper is not installed; see the install steps"):
            self.srv.put_server("sftp", {"enabled": True})
        self.assertNotEqual(view["servers"]["ftp"]["state"], "not permitted")   # FTP needs no helper

    def test_policy_limits_protocols(self):
        self.policy.write_text(json.dumps({**LAB_POLICY, "inbox": str(self.inbox), "protocols": ["sftp"]}))
        self.assertEqual(self.srv.public()["servers"]["smb"]["state"], "not permitted")
        with self.assertRaisesRegex(ServerError, "not permitted"):
            self.srv.put_server("smb", {"enabled": True, "allowed_networks": ["192.0.2.0/24"]})

    def test_accounts_and_secrets(self):
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            ftp = self.srv.create_account({"name": "enc1", "protocols": ["ftp"], "password": PASSWORD,
                                           "default_role": "encode", "default_tags": ["ladder"]})
            sftp = self.srv.create_account({"name": "lab1", "protocols": ["sftp", "smb"], "password": PASSWORD,
                                            "ssh_keys": [ed25519_key()]})
        desired_text = (self.root / "etc" / "upload-servers.json").read_text()
        secrets_file = self.root / "etc" / "upload-servers.secrets.json"
        secrets = json.loads(secrets_file.read_text())
        self.assertNotIn(PASSWORD, desired_text)                         # FTP: scrypt hash only
        self.assertIn("scrypt$", desired_text)
        self.assertEqual(secrets["passwords"], {"siup-lab1": PASSWORD})  # SFTP/SMB: pending for the helper only
        self.assertEqual(os.stat(secrets_file).st_mode & 0o777, 0o600)
        public = json.dumps(self.srv.public())
        self.assertNotIn(PASSWORD, public + json.dumps([ftp, sftp]) + out.getvalue())
        self.assertNotIn("scrypt$", public)
        self.assertTrue(sftp["password_set"])
        self.assertEqual(sftp["keys"], [ssh_key_fingerprint(ed25519_key())])
        stored = next(a for a in self.srv.desired["accounts"] if a["name"] == "enc1")["ftp_scrypt"]
        self.assertTrue(scrypt_verify(PASSWORD, stored))
        self.assertFalse(scrypt_verify("wrong-password", stored))
        # leave blank to keep
        self.srv.update_account("enc1", {"default_tags": ["x"], "password": ""})
        self.assertEqual(next(a for a in self.srv.desired["accounts"] if a["name"] == "enc1")["ftp_scrypt"], stored)
        with self.assertRaisesRegex(ServerError, "enter the password again"):
            self.srv.update_account("lab1", {"protocols": ["sftp", "smb", "ftp"]})

    def test_account_validation(self):
        bad = [({"name": "Root", "protocols": ["ftp"], "password": PASSWORD}, "account name"),
               ({"name": "a", "protocols": ["ftp"], "password": PASSWORD}, "account name"),
               ({"name": "ok", "protocols": ["telnet"], "password": PASSWORD}, "protocols"),
               ({"name": "ok", "protocols": ["ftp"]}, "FTP accounts need a password"),
               ({"name": "ok", "protocols": ["smb"], "ssh_keys": [ed25519_key()]}, "SMB accounts need a password"),
               ({"name": "ok", "protocols": ["sftp"], "ssh_keys": ["ssh-ed25519 AAAA\nssh-rsa x"]}, "one line"),
               ({"name": "ok", "protocols": ["sftp"], "ssh_keys": ["ssh-dss " + "A" * 60]}, "one line"),
               ({"name": "ok", "protocols": ["sftp"], "ssh_keys": [ed25519_key().replace("ssh-ed25519", "ssh-rsa", 1)]},
                "does not match"),
               ({"name": "ok", "protocols": ["sftp"], "password": "short"}, "8-128"),
               ({"name": "ok", "protocols": ["sftp"], "password": "line\nbreak-password"}, "8-128"),
               ({"name": "ok", "protocols": ["sftp"], "password": PASSWORD, "subfolder": "../x"}, "subfolder"),
               ({"name": "ok", "protocols": ["sftp"], "password": PASSWORD, "home": "/"}, "account fields")]
        for data, message in bad:
            with self.subTest(data=data):
                with self.assertRaisesRegex(ServerError, message):
                    self.srv.create_account(data)
        for n in range(8):
            self.srv.create_account({"name": f"user{n}", "protocols": ["sftp"], "ssh_keys": [ed25519_key(bytes([n]))]})
        with self.assertRaisesRegex(ServerError, "at most 8 upload accounts"):
            self.srv.create_account({"name": "user9", "protocols": ["sftp"], "ssh_keys": [ed25519_key()]})

    def test_options_and_inbox_settings(self):
        with self.assertRaisesRegex(ServerError, "passive_ports"):
            self.srv.put_server("ftp", {"options": {"passive_ports": [21, 22]}})
        with self.assertRaisesRegex(ServerError, "encrypt"):
            self.srv.put_server("smb", {"options": {"encrypt": "off"}})
        self.srv.put_server("ftp", {"options": {"plain_allowed": True}})
        self.assertIn("clear text", self.srv.public()["servers"]["ftp"]["warnings"][0])
        with self.assertRaisesRegex(ServerError, "at least 1 GiB"):
            self.srv.put_inbox({"quota_bytes": 5})
        self.assertEqual(self.srv.put_inbox({"quota_bytes": 5 << 30, "quiet_s": 30})["quota_bytes"], 5 << 30)
        again = self.make()
        self.assertEqual(again.desired["inbox_settings"]["quiet_s"], 30)

    def test_scrypt_format(self):
        value = scrypt_hash("abc", salt=b"0" * 16)
        self.assertTrue(value.startswith("scrypt$16384$8$1$"))
        self.assertTrue(scrypt_verify("abc", value))
        self.assertFalse(scrypt_verify("abc", "md5$x"))


# ---------------------------------------------------------------------------------------------- root helper
class FakeRunner(helper.Runner):
    def __init__(self, users=(), fail=()):
        self.commands, self.inputs = [], []
        self.users = list(users)
        self.fail = set(fail)

    def run(self, argv, stdin=None, check=True):
        self.commands.append(list(argv))
        if stdin is not None:
            self.inputs.append(stdin)
        code, out = 0, ""
        if argv[:2] == ["getent", "passwd"]:
            out = "".join(f"{u}:x:900:996::/srv:/sbin/nologin\n" for u in self.users)
        if argv[0] in self.fail:
            code = 1
        if argv[:2] == ["firewall-cmd", "--state"]:
            code = 252
        if check and code:
            raise RuntimeError(f"{argv[0]} failed: stub")
        return subprocess.CompletedProcess(argv, code, out, "stub error" if code else "")


class HelperTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve() / "root"
        self.root.mkdir()
        self.fs = helper.Fs(str(self.root))
        self.put("/etc/streamscope-helper/policy.json", json.dumps(LAB_POLICY))
        self.put("/etc/ssh/ssh_host_ed25519_key.pub", ed25519_key(b"host", "root@lab") + "\n")
        self.put("/etc/samba/smb.conf", "[global]\n\tworkgroup = SAMBA\n\tsecurity = user\n")

    def tearDown(self):
        self.tmp.cleanup()

    def put(self, path, text):
        real = self.root / path.lstrip("/")
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text(text)

    def read(self, path):
        real = self.root / path.lstrip("/")
        return real.read_text() if real.exists() else None

    def files(self):
        return {"/" + str(p.relative_to(self.root)) for p in self.root.rglob("*") if p.is_file()}

    def apply(self, desired=None, secrets=None, runner=None, disable_all=False):
        if desired is not None:
            self.put("/etc/streamscope/upload-servers.json", json.dumps(desired))
        if secrets is not None:
            self.put("/etc/streamscope/upload-servers.secrets.json", json.dumps({"passwords": secrets}))
        runner = runner or FakeRunner()
        status = helper.Helper(self.fs, runner, disable_all).run()
        return status, runner

    def test_golden_renders(self):
        status, runner = self.apply(lab_desired(), {"siup-lab1": PASSWORD})
        self.assertEqual(status["state"], "ok", status)
        rendered = {"40-streamscope-upload.conf": self.read(helper.SSHD_DROPIN),
                    "streamscope.conf": self.read(helper.SMB_SHARE),
                    "streamscope-global.conf": self.read(helper.SMB_GLOBAL),
                    "smb.conf": self.read(helper.SMB_MAIN),
                    "streamscope.exports": self.read(helper.EXPORTS),
                    "srv-streamscope-upload-inbox.mount": self.read(helper.MOUNT_UNIT)}
        if os.environ.get("UPDATE_GOLDENS"):
            GOLDEN.mkdir(parents=True, exist_ok=True)
            for name, text in rendered.items():
                (GOLDEN / name).write_text(text)
        for name, text in rendered.items():
            with self.subTest(name=name):
                self.assertEqual(text, (GOLDEN / name).read_text())

    def test_writes_only_allowed_files(self):
        before = self.files()
        status, runner = self.apply(lab_desired(), {"siup-lab1": PASSWORD})
        written = self.files() - before - {"/etc/streamscope/upload-servers.json"}
        allowed = helper.WRITABLE_FILES | {f"{helper.KEYS_DIR}/siup-lab1"}
        self.assertTrue(written <= allowed, written - allowed)
        # nothing outside the temp root: every real path the Fs touched is below it
        for path in self.fs.written:
            self.assertTrue(os.path.realpath(self.fs.real(path)).startswith(str(self.root)))
        with self.assertRaises(PermissionError):
            self.fs.write("/etc/passwd", "x")
        with self.assertRaises(PermissionError):
            self.fs.write("/etc/ssh/sshd_config", "x")
        with self.assertRaises(PermissionError):
            self.fs.write(helper.KEYS_DIR + "/../sshd_config", "x")

    def test_link_escape_refused(self):
        outside = Path(self.tmp.name) / "outside"
        outside.mkdir()
        (self.root / "etc" / "exports.d").mkdir(parents=True)
        (self.root / "etc" / "exports.d").rmdir()
        (self.root / "etc" / "exports.d").symlink_to(outside)
        with self.assertRaises(PermissionError):
            self.fs.write(helper.EXPORTS, "x")
        self.assertEqual(list(outside.iterdir()), [])

    def test_accounts_commands_and_secrets_consumed(self):
        status, runner = self.apply(lab_desired(), {"siup-lab1": PASSWORD, "root": "Owned-by-me-123"})
        self.assertIn(["useradd", "--system", "--no-create-home", "--home-dir", "/srv/streamscope-upload", "--shell",
                       "/sbin/nologin", "--gid", "streamscope", "--groups", "siup-sftp,siup-smb", "siup-lab1"],
                      runner.commands)
        self.assertIn(f"siup-lab1:{PASSWORD}\n", runner.inputs)
        self.assertIn(f"{PASSWORD}\n{PASSWORD}\n", runner.inputs)
        self.assertFalse(any("root" in i for i in runner.inputs))             # only accounts in the desired state
        self.assertIsNone(self.read(helper.SECRETS))                          # consumed
        self.assertNotIn(PASSWORD, self.read(helper.STATUS))
        self.assertEqual(self.read(f"{helper.KEYS_DIR}/siup-lab1"), ed25519_key().rsplit(" ", 1)[0] + "\n")
        self.assertNotIn(["useradd"], [c[:1] for c in runner.commands if "siup-enc" in c])  # FTP-only: virtual

    def test_only_prefixed_users_are_removed(self):
        desired = lab_desired()
        desired["accounts"] = []
        status, runner = self.apply(desired, runner=FakeRunner(users=["root", "streamscope", "siup-old", "siupx"]))
        deleted = [c for c in runner.commands if c[0] == "userdel"]
        self.assertEqual(deleted, [["userdel", "siup-old"]])

    def test_refusals(self):
        cases = [({**lab_desired(), "inbox": "/etc"}, "inbox must be"),
                 (lab_desired(sftp={"enabled": True, "allowed_networks": ["0.0.0.0/0"]}), "outside the networks"),
                 (lab_desired(nfs={"enabled": True, "allowed_networks": []}), "NFS needs at least one"),
                 ({**lab_desired(), "accounts": [{"name": "../root", "protocols": ["sftp"]}]}, "account name"),
                 ({**lab_desired(), "accounts": [{"name": "x1", "protocols": ["sftp"],
                                                  "keys": ["ssh-ed25519 AAAA command=\"sh\""]}]}, "ssh key"),
                 ({**lab_desired(), "accounts": [{"name": f"u{n}x", "protocols": ["sftp"]} for n in range(9)]},
                  "at most 8")]
        for desired, message in cases:
            with self.subTest(message=message):
                status, runner = self.apply(desired, {"siup-lab1": PASSWORD})
                self.assertEqual(status["state"], "error")
                self.assertIn(message, status["error"])
                self.assertFalse([c for c in runner.commands if c[0] in ("useradd", "systemctl", "chpasswd")])
                self.assertIsNone(self.read(helper.SECRETS))     # never kept after a refused run
        self.put("/etc/streamscope-helper/policy.json", json.dumps({**LAB_POLICY, "protocols": ["sftp"]}))
        status, _ = self.apply(lab_desired())
        self.assertIn("smb is not permitted by the policy", status["error"])

    def test_bad_password_and_newline_injection(self):
        status, runner = self.apply(lab_desired(), {"siup-lab1": "pw\nroot:owned1234"})
        self.assertFalse(runner.inputs)
        self.assertTrue(any("password must be" in e for e in status["errors"]))

    def test_sshd_check_failure_restores(self):
        self.apply(lab_desired())
        good = self.read(helper.SSHD_DROPIN)
        changed = lab_desired(sftp={"enabled": True, "allowed_networks": ["192.0.2.0/24"],
                                    "options": {"password_auth": False}})
        status, runner = self.apply(changed, runner=FakeRunner(users=["siup-lab1"], fail={"sshd"}))
        self.assertEqual(status["servers"]["sftp"]["state"], "error")
        self.assertIn("sshd -t refused", status["servers"]["sftp"]["error"])
        self.assertEqual(self.read(helper.SSHD_DROPIN), good)
        self.assertNotIn(["systemctl", "reload", "sshd"], runner.commands)

    def test_disable_and_remove(self):
        self.apply(lab_desired(), {"siup-lab1": PASSWORD})
        off = lab_desired(sftp={"enabled": False}, smb={"enabled": False}, nfs={"enabled": False})
        status, runner = self.apply(off, runner=FakeRunner(users=["siup-lab1"]))
        self.assertIsNone(self.read(helper.SSHD_DROPIN))
        self.assertIsNone(self.read(helper.EXPORTS))
        self.assertIsNone(self.read(helper.MOUNT_UNIT))
        self.assertNotIn("[pq-inbox]", self.read(helper.SMB_SHARE))
        self.assertIn(["usermod", "-L", "--expiredate", "1", "siup-lab1"], runner.commands)   # kept, locked
        self.assertIn(["smbpasswd", "-d", "siup-lab1"], runner.commands)
        self.assertIn(["systemctl", "disable", "--now", "nfs-server"], runner.commands)
        status, runner = self.apply(runner=FakeRunner(users=["siup-lab1"]), disable_all=True)
        self.assertIn(["userdel", "siup-lab1"], runner.commands)
        self.assertEqual(status["state"], "ok")

    def test_not_owned_daemons_are_only_reloaded(self):
        self.put("/etc/streamscope-helper/policy.json",
                 json.dumps({**LAB_POLICY, "manage_units": {"sftp": False, "smb": False, "nfs": False}}))
        status, runner = self.apply(lab_desired())
        self.assertNotIn(["systemctl", "enable", "--now", "smb"], runner.commands)
        self.assertNotIn(["systemctl", "enable", "--now", "nfs-server"], runner.commands)
        self.assertIsNone(self.read(helper.SMB_GLOBAL))       # no global SMB3 change on someone else's Samba
        self.assertIn("include = /etc/samba/streamscope.conf", self.read(helper.SMB_MAIN))

    def test_status_reports_host_keys_and_firewall(self):
        status, _ = self.apply(lab_desired())
        self.assertTrue(status["host_key_fingerprints"][0].startswith("ssh-ed25519 SHA256:"))
        self.assertIn("firewalld is not running", status["firewall"]["message"])
        self.assertEqual(json.loads(self.read(helper.STATUS))["generation"], 3)

    def test_cli_dry_run(self):
        self.put("/etc/streamscope/upload-servers.json", json.dumps(lab_desired()))
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = helper.main(["--root", str(self.root), "--dry-run"])
        self.assertEqual(code, 0, out.getvalue())
        self.assertIn("would run: sshd -t", out.getvalue())


# ---------------------------------------------------------------------------------------------- inbox watcher
class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


class InboxTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        config = self.root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(self.root / "captures"), "database": str(self.root / "t.db"),
                                      "streams": []}))
        self.manager = MonitorManager(config)
        self.roots = LibraryRoots(self.manager, self.root / "pq")
        self.roots.ensure()
        self.inbox = self.roots.inbox
        self.clock = Clock()
        self.settings = {"quota_bytes": 1 << 40, "quiet_s": 60, "auto_move": True}
        self.closed = []
        self.free = 500 << 30
        accounts = {"enc": {"name": "enc", "default_role": "encode", "default_tags": ["vendor-a"]}}
        self.watcher = InboxWatcher(self.inbox, self.roots, self.manager.store, None, settings=lambda: self.settings,
                                    on_closed=self.closed.append, account_for=accounts.get, clock=self.clock,
                                    disk_usage=lambda p: mock.Mock(free=self.free))

    def tearDown(self):
        for folder, dirs, _ in os.walk(self.inbox):
            os.chmod(folder, 0o775)
        self.manager.store.db.close()
        self.tmp.cleanup()

    def write(self, rel, data=b"x" * 100, age=0.0):
        path = self.inbox / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
        mtime = self.clock.now - age
        os.utime(path, (mtime, mtime))
        return path

    def states(self):
        return {Path(f["path"]).name: f["state"] for f in self.watcher.list()["files"]}

    def test_quiet_period(self):
        path = self.write("other/a.mov")
        self.watcher.scan()
        self.assertEqual(self.states(), {"a.mov": "receiving"})
        self.clock.now += 5
        self.watcher.scan()
        self.assertEqual(self.states(), {"a.mov": "settling"})
        with open(path, "ab") as handle:               # still growing: back to receiving
            handle.write(b"more")
        self.clock.now += 5
        self.watcher.scan()
        self.assertEqual(self.states(), {"a.mov": "receiving"})
        self.clock.now += 59
        self.watcher.scan()
        self.assertEqual(self.states(), {"a.mov": "settling"})
        self.clock.now += 2
        done = self.watcher.scan()
        self.assertEqual([r["name"] for r in done], ["a.mov"])
        self.assertEqual(self.states(), {"a.mov": "ready"})         # other/ stays in the inbox
        meta = self.manager.store.media_meta(str(path.resolve()))
        self.assertEqual(meta["role"], "other")
        self.assertEqual(meta["title"], "a")
        self.assertEqual(meta["origin"]["kind"], "upload-server")
        events = self.manager.store.db.execute("SELECT code FROM events").fetchall()
        self.assertIn("UPLOAD_RECEIVED", [e[0] for e in events])

    def test_rename_fast_path_and_temp_names(self):
        self.write("references/master.mov.filepart", b"y" * 300)
        self.write(".enc.mov.Ab12Cd", b"z" * 10)
        self.watcher.scan()
        self.assertEqual(self.states(), {})                 # temp names are never picked up
        os.rename(self.inbox / "references/master.mov.filepart", self.inbox / "references/master.mov")
        self.clock.now += 5
        self.watcher.scan()
        self.assertEqual(self.states(), {"master.mov": "receiving"})
        self.clock.now += 11
        self.watcher.scan()
        moved = (self.root / "pq" / "references" / "master.mov").resolve()
        self.assertTrue(moved.is_file())
        self.assertEqual(self.watcher.list()["files"][0]["state"], "moved")
        self.assertEqual(self.manager.store.media_meta(str(moved))["role"], "reference")
        for name, expected in (("x.mov.part", True), ("~$doc.mov", True), (".x.mov.AbC", True), ("x.mov", False),
                               ("x.mov.si.json", True)):
            self.assertEqual(is_temp(name), expected, name)
        self.assertEqual(temp_owner(".x.mov.AbC123"), "x.mov")
        self.assertEqual(temp_owner("x.mov.filepart"), "x.mov")

    def test_ftp_received_is_immediate_with_account_defaults(self):
        path = self.write("encodes/e1.mp4")
        self.watcher.ftp_received(str(path), "enc", "192.0.2.30")
        self.watcher.scan()
        final = (self.root / "pq" / "outputs" / "e1.mp4").resolve()
        meta = self.manager.store.media_meta(str(final))
        self.assertEqual(meta["role"], "encode")            # subfolder role wins over the account default
        self.assertEqual(meta["tags"], ["vendor-a"])
        self.assertEqual(meta["source"], "Uploaded over FTP by enc")
        self.assertEqual(meta["origin"]["client"], "192.0.2.30")
        self.watcher.ftp_received("/etc/passwd", "enc", "x")     # outside the inbox: ignored
        self.assertNotIn("/etc/passwd", self.watcher.ftp_done)

    def test_sidecar(self):
        path = self.write("other/s.mov", age=120)
        sidecar = path.with_name("s.mov.si.json")
        sidecar.write_text(json.dumps({"title": "Sidecar <b>name</b>", "description": "line1\nline2",
                                       "role": "reference", "tags": ["a", "b"], "settings": [["codec", "hevc"]],
                                       "path": "/etc/shadow"}))
        self.watcher.scan()
        self.clock.now += 11
        self.watcher.scan()
        meta = self.manager.store.media_meta(str(path.resolve()))
        self.assertEqual(meta["title"], "Sidecar <b>name</b>")   # stored as text; the UI escapes
        self.assertEqual(meta["role"], "reference")
        self.assertEqual(meta["settings"], [["codec", "hevc"]])
        self.assertFalse(sidecar.exists())                     # consumed

    def test_hostile_sidecars_are_ignored(self):
        cases = {"big.mov": "x" * (70 << 10), "list.mov": "[1,2]", "bad.mov": "{not json",
                 "role.mov": json.dumps({"role": "admin"}), "tags.mov": json.dumps({"tags": ["<script>"]}),
                 "deep.mov": "[" * 100000 + "]" * 100000}
        for name, text in cases.items():
            path = self.write(f"other/{name}", age=120)
            path.with_name(name + ".si.json").write_text(text)
        self.watcher.scan()
        self.clock.now += 11
        self.watcher.scan()
        for name in cases:
            with self.subTest(name=name):
                meta = self.manager.store.media_meta(str((self.inbox / "other" / name).resolve()))
                self.assertEqual(meta["title"], name[:-4])
                self.assertEqual(meta["role"], "other")
                record = next(f for f in self.watcher.list()["files"] if f["name"] == name)
                self.assertIn("sidecar ignored", record["warning"])

    def test_clash_conflict_and_manual_move(self):
        (self.root / "pq" / "references" / "m.mov").write_bytes(b"keep")
        path = self.write("references/m.mov", age=120)
        self.watcher.scan()
        self.clock.now += 11
        self.watcher.scan()
        self.assertEqual(self.states(), {"m.mov": "conflict"})
        self.assertEqual((self.root / "pq" / "references" / "m.mov").read_bytes(), b"keep")
        with self.assertRaises(FileExistsError):
            self.watcher.move({"path": str(path), "target": "pq-references"})
        result = self.watcher.move({"path": str(path), "target": "pq-references", "name": "m-2.mov"})
        self.assertTrue(result["path"].endswith("m-2.mov"))
        self.assertEqual(self.manager.store.media_meta(result["path"])["role"], "reference")
        with self.assertRaisesRegex(ValueError, "not in the inbox"):
            self.watcher.move({"path": "/etc/hosts", "target": "pq-references"})
        with self.assertRaisesRegex(ValueError, "target must be"):
            self.watcher.move({"path": str(path), "target": "uploads"})

    def test_quota_close_and_reopen(self):
        self.settings["quota_bytes"] = 1000
        self.write("other/a.mov", b"x" * 600)
        self.watcher.scan()
        self.assertIsNone(self.watcher.closed)
        big = self.write("other/b.mov", b"x" * 500)
        self.watcher.scan()
        self.assertIn("quota", self.watcher.closed)
        self.assertEqual(self.closed[-1], self.watcher.closed)
        for folder in (self.inbox, self.inbox / "other", self.inbox / "references"):
            self.assertEqual(os.stat(folder).st_mode & 0o7777, 0o555)
        os.chmod(self.inbox / "other", 0o775)
        big.unlink()
        (self.inbox / "other" / "a.mov").write_bytes(b"x" * 950)   # 95 %: still closed (hysteresis)
        os.chmod(self.inbox / "other", 0o555)
        self.watcher.scan()
        self.assertIsNotNone(self.watcher.closed)
        os.chmod(self.inbox / "other", 0o775)
        (self.inbox / "other" / "a.mov").write_bytes(b"x" * 100)
        self.watcher.scan()
        self.assertIsNone(self.watcher.closed)
        self.assertIsNone(self.closed[-1])
        self.assertEqual(os.stat(self.inbox).st_mode & 0o7777, 0o2775)
        self.free = 1 << 30
        self.watcher.scan()
        self.assertIn("disk", self.watcher.closed)

    def test_auto_move_while_closed(self):
        self.settings["quota_bytes"] = 50
        self.write("encodes/e.mp4", b"x" * 100, age=120)
        self.watcher.scan()
        self.assertIsNotNone(self.watcher.closed)
        self.clock.now += 11
        self.watcher.scan()
        self.assertTrue((self.root / "pq" / "outputs" / "e.mp4").is_file())
        self.assertEqual(os.stat(self.inbox / "encodes").st_mode & 0o777, 0o555)

    # cycle 21 fix: comparisons that already reference the inbox path keep working after the pick-up
    def pq_queue(self):
        from streamscope.pq_jobs import PqJobs
        pq = PqJobs(self.root / "cache", {"PQ references": self.root / "pq" / "references",
                                          "PQ outputs": self.root / "pq" / "outputs", "PQ inbox": self.inbox})
        pq.stop()   # no worker: jobs are inserted by hand below
        self.watcher.relocate = pq.relocate
        self.watcher.moved_file = self.root / "inbox-moved.json"
        pq.moved = self.watcher.moved_path
        return pq

    def add_job(self, pq, job_id, status, reference, output, result=True):
        job = {"id": job_id, "status": status, "created": time.time(), "progress": 0.0, "model": "hd",
               "reference": {"path": str(reference), "name": Path(reference).name, "stream": 0, "scan": "auto"},
               "output": {"path": str(output), "name": Path(output).name, "stream": 0, "scan": "auto"}}
        pq.jobs[job_id] = job
        pq._save(job)
        if result:
            (pq.root / f"{job_id}.result.json").write_text(json.dumps(
                {"reference": {"path": str(reference), "name": Path(reference).name},
                 "output": {"path": str(output), "name": Path(output).name}, "frames": {"vmaf": [90.0]}}))
        return job

    def test_pick_up_rewrites_comparisons_and_keeps_old_path_resolvable(self):
        pq = self.pq_queue()
        old = self.write("references/master.mov", age=120).resolve()
        enc = self.write("other/enc.mp4", age=120).resolve()
        elsewhere = self.root / "pq" / "outputs" / "x.mp4"
        elsewhere.write_bytes(b"x")
        self.add_job(pq, "1700000000-aaaaaaaa", "complete", old, enc)
        self.add_job(pq, "1700000001-bbbbbbbb", "queued", enc, old, result=False)
        self.add_job(pq, "1700000002-cccccccc", "failed", elsewhere, enc, result=False)
        self.watcher.scan()
        self.clock.now += 11
        self.watcher.scan()
        new = (self.root / "pq" / "references" / "master.mov").resolve()
        self.assertTrue(new.is_file())
        self.assertFalse(old.exists())
        self.assertEqual(self.states()["master.mov"], "moved")
        done = pq.get("1700000000-aaaaaaaa")
        self.assertEqual(done["reference"]["path"], str(new))
        self.assertEqual(done["result"]["reference"]["path"], str(new))          # reports and the viewer read this
        self.assertEqual(done["output"]["path"], str(enc))                       # other/ stays in the inbox
        self.assertEqual(pq.get("1700000001-bbbbbbbb")["output"]["path"], str(new))
        self.assertEqual(pq.get("1700000002-cccccccc")["reference"]["path"], str(elsewhere))
        on_disk = json.loads((pq.root / "1700000001-bbbbbbbb.meta.json").read_text())
        self.assertEqual(on_disk["output"]["path"], str(new))
        # a page or link still holding the inbox path
        self.assertEqual(self.watcher.moved_path(str(old)), new)
        self.assertEqual(pq.resolve(str(old)), new)
        self.assertIsNone(self.watcher.moved_path(str(self.inbox / "never.mov")))
        again = InboxWatcher(self.inbox, self.roots, self.manager.store, None, settings=lambda: self.settings,
                             clock=self.clock, moved_file=self.root / "inbox-moved.json")
        self.assertEqual(again.moved_path(str(old)), new)                          # survives a restart

    def test_running_comparison_defers_the_move(self):
        pq = self.pq_queue()
        old = self.write("encodes/e.mp4", age=120).resolve()
        ref = self.write("other/r.mov", age=120).resolve()
        job = self.add_job(pq, "1700000003-dddddddd", "running", ref, old, result=False)
        self.watcher.scan()
        self.clock.now += 11
        self.watcher.scan()
        self.assertTrue(old.is_file())
        record = next(f for f in self.watcher.list()["files"] if f["name"] == "e.mp4")
        self.assertEqual(record["state"], "in-use")
        self.assertIn("1700000003-dddddddd", record["error"])
        self.assertEqual(self.manager.store.media_meta(str(old))["role"], "encode")
        with self.assertRaisesRegex(ValueError, "running picture-quality comparison"):
            self.watcher.move({"path": str(old), "target": "pq-outputs"})
        self.clock.now += 30
        self.watcher.scan()
        self.assertTrue(old.is_file())                                             # still running
        job["status"] = "complete"
        self.watcher.scan()
        new = (self.root / "pq" / "outputs" / "e.mp4").resolve()
        self.assertTrue(new.is_file())
        self.assertEqual(self.states()["e.mp4"], "moved")
        self.assertEqual(pq.get("1700000003-dddddddd")["output"]["path"], str(new))
        self.assertEqual(self.manager.store.media_meta(str(new))["role"], "encode")   # metadata carried over
        self.assertIsNone(self.manager.store.media_meta(str(old)))

    def test_manual_move_rewrites_comparisons(self):
        pq = self.pq_queue()
        old = self.write("other/o.mov", age=120).resolve()
        self.add_job(pq, "1700000004-eeeeeeee", "complete", old, old)
        self.watcher.scan()
        self.clock.now += 11
        self.watcher.scan()
        result = self.watcher.move({"path": str(old), "target": "pq-references", "name": "o-master.mov"})
        done = pq.get("1700000004-eeeeeeee")
        self.assertEqual(done["reference"]["path"], result["path"])
        self.assertEqual(done["output"]["name"], "o-master.mov")
        self.assertEqual(done["result"]["output"]["path"], result["path"])
        self.assertEqual(str(self.watcher.moved_path(str(old))), result["path"])


# ---------------------------------------------------------------------------------------------- FTP child, for real
try:
    import pyftpdlib  # noqa: F401
    import OpenSSL  # noqa: F401
    HAVE_FTP = True
except ImportError:  # pragma: no cover
    HAVE_FTP = False


def free_port():
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


@unittest.skipUnless(HAVE_FTP, "pyftpdlib/pyOpenSSL not installed")
class FtpServerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.inbox = self.root / "inbox"
        self.inbox.mkdir()
        policy = {**LAB_POLICY, "inbox": str(self.inbox), "allowed_networks_max": ["127.0.0.0/8", "10.0.0.0/8"]}
        (self.root / "policy.json").write_text(json.dumps(policy))
        self.received = []
        self.port = free_port()
        pasv = free_port()
        self.pasv = [pasv, pasv + 3]
        self.srv = UploadServers({"upload_servers_policy": str(self.root / "policy.json"),
                                  "upload_servers_status": str(self.root / "status.json"),
                                  "upload_ftp_bind": "127.0.0.1"},
                                 self.inbox, self.root / "data", self.root / "etc", hostname="localhost",
                                 on_received=lambda *a: self.received.append(a), start_ftp=False)
        self.srv.create_account({"name": "enc", "protocols": ["ftp"], "password": PASSWORD})

    def tearDown(self):
        self.srv.stop()
        self.tmp.cleanup()

    def start(self, networks=("127.0.0.0/8",), plain=False):
        self.srv.put_server("ftp", {"enabled": True, "allowed_networks": list(networks),
                                    "options": {"port": self.port, "passive_ports": self.pasv,
                                                "plain_allowed": plain}})
        deadline = time.time() + 15
        while time.time() < deadline:
            with contextlib.suppress(OSError):
                socket.create_connection(("127.0.0.1", self.port), timeout=1).close()
                return
            self.assertIsNotNone(self.srv.ftp_proc)
            self.assertIsNone(self.srv.ftp_proc.poll(), self.srv.ftp_log)
            time.sleep(0.1)
        self.fail("FTP server did not start")

    def tls(self):
        context = ssl.create_default_context(cafile=str(self.srv.cert_file))
        context.check_hostname = False
        ftp = ftplib.FTP_TLS(context=context, timeout=10)
        ftp.connect("127.0.0.1", self.port)
        ftp.login("enc", PASSWORD)
        ftp.prot_p()
        return ftp

    def test_ftps_required_upload_and_events(self):
        self.start()
        self.assertEqual(self.srv.public()["servers"]["ftp"]["state"], "running")
        self.assertTrue(self.srv.public()["servers"]["ftp"]["endpoint"]["tls_fingerprint"].startswith("SHA256:"))
        plain = ftplib.FTP(timeout=10)
        plain.connect("127.0.0.1", self.port)
        with self.assertRaises(ftplib.error_perm):            # TLS required on the control channel
            plain.login("enc", PASSWORD)
        plain.close()
        ftp = self.tls()
        ftp.storbinary("STOR clip.mov", io.BytesIO(b"v" * 4096))
        host, port = ftp.makepasv()
        self.assertTrue(self.pasv[0] <= port <= self.pasv[1])
        with self.assertRaises(ftplib.error_perm):             # no download permission
            ftp.retrbinary("RETR clip.mov", lambda b: None)
        ftp.quit()
        self.assertEqual((self.inbox / "clip.mov").read_bytes(), b"v" * 4096)
        deadline = time.time() + 5
        while not self.received and time.time() < deadline:
            time.sleep(0.05)
        self.assertEqual(self.received[0][0], str((self.inbox / "clip.mov").resolve()))
        self.assertEqual(self.received[0][1:], ("enc", "127.0.0.1"))

    def test_wrong_password_and_quota_closed(self):
        self.start()
        context = ssl.create_default_context(cafile=str(self.srv.cert_file))
        context.check_hostname = False
        ftp = ftplib.FTP_TLS(context=context, timeout=10)
        ftp.connect("127.0.0.1", self.port)
        with self.assertRaises(ftplib.error_perm):
            ftp.login("enc", "not-the-password")
        ftp.close()
        self.srv.set_closed("quota: test")
        ftp = self.tls()
        with self.assertRaisesRegex(ftplib.error_perm, "552"):
            ftp.storbinary("STOR big.mov", io.BytesIO(b"x"))
        ftp.quit()
        self.srv.set_closed(None)

    def test_outside_allowed_network_is_dropped_before_banner(self):
        self.start(networks=("10.0.0.0/8",))
        with socket.create_connection(("127.0.0.1", self.port), timeout=5) as conn:
            self.assertEqual(conn.recv(100), b"")

    def test_plain_allowed(self):
        self.start(plain=True)
        ftp = ftplib.FTP(timeout=10)
        ftp.connect("127.0.0.1", self.port)
        ftp.login("enc", PASSWORD)
        ftp.storbinary("STOR p.mov", io.BytesIO(b"p"))
        ftp.quit()
        self.assertTrue((self.inbox / "p.mov").exists())
        self.assertIn("clear text", self.srv.public()["servers"]["ftp"]["warnings"][0])

    def test_disable_stops_the_child(self):
        self.start()
        proc = self.srv.ftp_proc
        self.srv.put_server("ftp", {"enabled": False})
        self.assertIsNotNone(proc.poll())
        self.assertEqual(self.srv.public()["servers"]["ftp"]["state"], "off")


if __name__ == "__main__":
    unittest.main()
