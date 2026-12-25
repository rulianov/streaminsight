"""Cycle 20 W5: remote file sources (streamscope.ingest). Offline: folder-backed fakes, an in-process paramiko SFTP
server on 127.0.0.1 and a pyftpdlib FTP server on 127.0.0.1 (both skipped when the library is missing).

Run: PYTHONPATH=src python -m unittest tests.test_ingest -v"""
import contextlib
import hashlib
import io
import json
import logging
import os
import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from streamscope import ingest
from streamscope.ingest import (Conflict, FolderClient, IngestManager, NetGuard, SourceError, apply_inplace_roots,
                                clean_relative, remote_join)
from streamscope.library import LibraryRoots
from streamscope.monitor import MonitorManager
from streamscope.uploads import TusUploads

SECRET = "Pa55-w0rd-very-secret"
logging.getLogger("pyftpdlib").addHandler(logging.NullHandler())  # counts as configured: no INFO lines
logging.getLogger("paramiko").setLevel(logging.CRITICAL)


def answers(*ips):
    return [(socket.AF_INET6 if ":" in ip else socket.AF_INET, socket.SOCK_STREAM, 6, "", (ip, 22)) for ip in ips]


class GuardTests(unittest.TestCase):
    def guard(self, *ips, allowed=ingest.DEFAULT_ALLOWED):
        return NetGuard(allowed, resolver=lambda *a: answers(*ips))

    def test_always_denied(self):
        for ip in ("127.0.0.1", "169.254.169.254", "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "::ffff:127.0.0.1",
                   "::ffff:169.254.169.254", "255.255.255.255"):
            with self.subTest(ip=ip):
                with self.assertRaises(SourceError):
                    self.guard(ip, allowed=["0.0.0.0/0", "::/0"]).resolve("h", 22)

    def test_allowed_networks(self):
        self.assertEqual(self.guard("192.168.2.7").resolve("h", 22), "192.168.2.7")
        self.assertEqual(self.guard("::ffff:10.1.2.3").resolve("h", 22), "10.1.2.3")
        self.assertEqual(self.guard("fd00::5").resolve("h", 22), "fd00::5")
        with self.assertRaisesRegex(SourceError, "outside the networks"):
            self.guard("8.8.8.8").resolve("h", 22)
        with self.assertRaises(SourceError):   # 6to4 wrapping of a public/loopback address
            self.guard("2002:7f00:1::1", allowed=["::/0"]).resolve("h", 22)

    def test_mixed_answer_is_refused(self):
        with self.assertRaises(SourceError):
            self.guard("10.0.0.5", "127.0.0.1").resolve("h", 22)

    def test_extra_deny(self):
        guard = NetGuard(ingest.DEFAULT_ALLOWED, ["10.42.0.0/16"], resolver=lambda *a: answers("10.42.1.1"))
        with self.assertRaises(SourceError):
            guard.resolve("h", 22)

    def test_connect_goes_to_the_checked_ip_resolved_once(self):
        """DNS answer changing between calls (rebinding): the client connects to the IP that was checked."""
        calls = []

        def resolver(*args):
            calls.append(args[0])
            return answers("10.9.9.9") if len(calls) == 1 else answers("127.0.0.1")

        guard = NetGuard(ingest.DEFAULT_ALLOWED, resolver=resolver)
        seen = []

        def fake_connect(address, timeout=None):
            seen.append(address)
            raise ConnectionRefusedError("stop here")

        with mock.patch.object(socket, "create_connection", fake_connect):
            with self.assertRaises(ConnectionRefusedError):
                ingest.FtpClient({"type": "ftp", "host": "files.example", "port": 21}, {}, guard)
        self.assertEqual(seen, [("10.9.9.9", 21)])
        self.assertEqual(len(calls), 1)


class PathTests(unittest.TestCase):
    def test_traversal_refused(self):
        for bad in ("..", "../x", "a/../../b", "..\\..\\etc", "a\\..\\..", "x\0y", "a/\x07"):
            with self.subTest(bad=bad):
                with self.assertRaises(SourceError):
                    clean_relative(bad)

    def test_normalisation(self):
        self.assertEqual(clean_relative("/etc/passwd"), "etc/passwd")    # always relative to the base
        self.assertEqual(clean_relative("a\\b/./c//"), "a/b/c")
        self.assertEqual(clean_relative("%2e%2e/x"), "%2e%2e/x")           # not decoded: a literal folder name
        self.assertEqual(remote_join("/data/masters", "a/b.mov"), "/data/masters/a/b.mov")
        self.assertEqual(remote_join("/", "x"), "/x")
        self.assertEqual(remote_join("", ""), ".")
        self.assertEqual(remote_join("in", ""), "in")

    def test_folder_client_never_leaves_the_folder(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base, outside = root / "base", root / "outside"
            base.mkdir()
            outside.mkdir()
            (outside / "secret.mov").write_bytes(b"x")
            (base / "ok.mov").write_bytes(b"12345")
            (base / "link.mov").symlink_to(outside / "secret.mov")
            (base / "dirlink").symlink_to(outside)
            client = FolderClient(base)
            entries = {e.name: e for e in client.list("")}
            self.assertEqual(entries["ok.mov"].type, "file")
            self.assertEqual(entries["link.mov"].type, "other")
            self.assertEqual(entries["dirlink"].type, "other")
            with self.assertRaises(SourceError):
                client.open("dirlink/secret.mov")
            with self.assertRaises(SourceError):
                client.stat("../outside/secret.mov")
            reader = client.open("ok.mov", 2)
            self.assertEqual(reader.read(10), b"345")
            reader.close()


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        self.mnt = self.root / "mnt"
        (self.mnt / "share").mkdir(parents=True)
        config = self.root / "config.json"
        config.write_text(json.dumps({"capture_dir": str(self.root / "captures"), "database": str(self.root / "t.db"),
                                      "streams": [], "ingest_folder_prefixes": [str(self.mnt)]}))
        self.manager = MonitorManager(config)
        self.roots = LibraryRoots(self.manager, self.root / "pq")
        self.roots.ensure()
        self.tus = TusUploads(self.manager, self.roots)
        self.published = []
        self.factory = ingest.default_client_factory
        self.logs = io.StringIO()
        self.ing = self.make()

    def make(self, **kw):
        return IngestManager(self.manager.settings, self.manager.store, self.tus.targets, self.tus.staging,
                             self.root, self.manager.cache_dir, self.tus.checksums,
                             on_roots=self.published.append, client_factory=lambda *a, **k: self.factory(*a, **k),
                             start_threads=False, **kw)

    def tearDown(self):
        self.manager.store.db.close()
        self.tmp.cleanup()

    def folder_source(self, **extra):
        data = {"name": "NAS masters", "type": "folder", "path": str(self.mnt / "share"), "mode": "import",
                "default_role": "reference", "default_tags": ["ladder-1"], **extra}
        return self.ing.create_source(data)

    def run_all(self):
        while True:
            with self.ing.lock:
                transfer = self.ing.claim()
            if transfer is None:
                return
            try:
                self.ing.run(transfer)
            finally:
                self.ing.running[transfer["source_id"]] = 0


class SourceTests(Base):
    def test_folder_prefix_and_validation(self):
        with self.assertRaisesRegex(SourceError, "must be below"):
            self.ing.create_source({"name": "x", "type": "folder", "path": "/etc"})
        with self.assertRaisesRegex(SourceError, "unknown field"):
            self.ing.create_source({"name": "x", "type": "folder", "path": str(self.mnt / "share"), "bogus": 1})
        with self.assertRaisesRegex(SourceError, "type must be"):
            self.ing.create_source({"name": "x", "type": "nfs"})
        with self.assertRaisesRegex(SourceError, "host_key"):
            self.ing.create_source({"name": "x", "type": "sftp", "host": "10.0.0.1", "host_key": "MD5:aa"})
        with self.assertRaisesRegex(SourceError, "one line"):
            self.ing.create_source({"name": "x", "type": "ftp", "host": "10.0.0.1", "password": "a\nb"})
        source = self.folder_source()
        self.assertEqual(source["id"], "nas-masters")
        with self.assertRaises(Conflict):
            self.folder_source()

    def test_secrets_write_only_and_dropped_on_destination_change(self):
        created = self.ing.create_source({"name": "Lab FTP", "type": "ftps", "host": "192.0.2.20",
                                          "username": "u", "password": SECRET})
        self.assertNotIn(SECRET, json.dumps(created))
        self.assertTrue(created["password_set"])
        self.assertNotIn(SECRET, json.dumps(self.ing.list_sources()))
        self.assertEqual(os.stat(self.ing.file).st_mode & 0o777, 0o600)
        kept = self.ing.update_source("lab-ftp", {"name": "Lab FTP 2", "password": ""})
        self.assertTrue(kept["password_set"])
        moved = self.ing.update_source("lab-ftp", {"host": "192.0.2.21"})
        self.assertFalse(moved["password_set"])        # another server never receives the old password
        sftp = self.ing.create_source({"name": "s", "type": "sftp", "host": "192.0.2.20", "password": SECRET,
                                       "host_key": "SHA256:" + "A" * 43})
        self.assertEqual(self.ing.update_source("s", {"port": 2222})["host_key"], "")
        cleared = self.ing.update_source("s", {"password": "newpassword", "clear_secrets": []})
        self.assertTrue(cleared["password_set"])
        self.assertFalse(self.ing.update_source("s", {"clear_secrets": ["password"]})["password_set"])
        self.assertIn("credentials sent in clear text", self.ing.create_source(
            {"name": "plain", "type": "ftp", "host": "10.0.0.2"})["warnings"])
        self.assertNotIn(SECRET, sftp["warnings"])

    def test_secrets_scrubbed_from_errors_and_logs(self):
        self.ing.create_source({"name": "Lab FTP", "type": "ftp", "host": "192.0.2.20", "password": SECRET})

        def leaky(source, secrets, guard, **_):
            raise RuntimeError(f"login failed for pass {secrets['password']}")

        self.factory = leaky
        out = io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(out):
            result = self.ing.test_source("lab-ftp")
            with self.assertRaises(SourceError) as ctx:
                self.ing.browse("lab-ftp", "")
        self.assertFalse(result["ok"])
        self.assertIn("<secret>", result["error"])
        self.assertNotIn(SECRET, result["error"] + str(ctx.exception) + out.getvalue())

    def test_disable_pauses_and_enable_resumes(self):
        self.folder_source()
        (self.mnt / "share" / "a.mov").write_bytes(b"a" * 10)
        made = self.ing.create_transfers({"source_id": "nas-masters", "items": ["a.mov"]})["transfers"]
        self.ing.set_enabled("nas-masters", False)
        self.assertEqual(self.ing.get_transfer(made[0]["id"])["status"], "paused")
        self.assertIn("disabled", self.ing.get_transfer(made[0]["id"])["error"])
        with self.assertRaisesRegex(SourceError, "disabled"):
            self.ing.browse("nas-masters", "")
        self.ing.set_enabled("nas-masters", True)
        self.assertEqual(self.ing.get_transfer(made[0]["id"])["status"], "queued")

    def test_browse_paging_and_importable(self):
        self.folder_source()
        share = self.mnt / "share"
        (share / "sub").mkdir()
        for n in range(3):
            (share / f"f{n}.mov").write_bytes(b"x")
        (share / "notes.txt").write_text("x")
        page = self.ing.browse("nas-masters", "")
        self.assertEqual([e["name"] for e in page["entries"]][:1], ["sub"])
        importable = {e["name"]: e["importable"] for e in page["entries"]}
        self.assertTrue(importable["f0.mov"])
        self.assertFalse(importable["notes.txt"])
        with mock.patch.object(ingest, "PAGE", 2):
            pages = [self.ing.browse("nas-masters", "")]
            while pages[-1]["cursor"] is not None:
                pages.append(self.ing.browse("nas-masters", "", pages[-1]["cursor"]))
        self.assertEqual([p["cursor"] for p in pages], [2, 4, None])
        self.assertEqual(sum(len(p["entries"]) for p in pages), 5)
        with self.assertRaises(SourceError):
            self.ing.browse("nas-masters", "../..")

    def test_inplace_roots(self):
        self.folder_source(mode="in_place", name="Raw masters")
        self.assertEqual(self.published[-1][0]["id"], "src-raw-masters")

        class Pq:
            roots = {"PQ references": self.root / "pq" / "references"}

        pq = Pq()
        apply_inplace_roots(self.roots, pq, self.manager, self.published[-1])
        self.assertIn("Source: Raw masters", pq.roots)
        self.assertIn((self.mnt / "share").resolve(), self.manager.media_roots)
        self.assertEqual(self.roots.owner((self.mnt / "share" / "x.mov").resolve()).kind, "inplace")
        self.ing.set_enabled("raw-masters", False)
        apply_inplace_roots(self.roots, pq, self.manager, self.published[-1])
        self.assertNotIn("Source: Raw masters", pq.roots)
        self.assertNotIn((self.mnt / "share").resolve(), self.manager.media_roots)
        with self.assertRaisesRegex(SourceError, "in-place"):
            self.ing.set_enabled("raw-masters", True)
            self.ing.create_transfers({"source_id": "raw-masters", "items": ["x.mov"]})

    def test_capabilities(self):
        caps = self.ing.capabilities()
        self.assertTrue(caps["types"]["folder"]["available"])
        self.assertIn("pq-references", [t["id"] for t in caps["targets"]])
        with mock.patch.dict("sys.modules", {"paramiko": None}):
            self.assertFalse(ingest.library_available("sftp")[0])

    def test_feature_switch(self):
        self.manager.settings["ingest_enabled"] = False
        ing = self.make()
        with self.assertRaisesRegex(SourceError, "turned off"):
            ing.create_source({"name": "x", "type": "folder", "path": str(self.mnt / "share")})


class TransferTests(Base):
    def setUp(self):
        super().setUp()
        self.folder_source()
        self.data = os.urandom(3 * 1024 * 1024 + 123)
        (self.mnt / "share" / "master.mov").write_bytes(self.data)
        self.digest = hashlib.sha256(self.data).hexdigest()

    def submit(self, path="master.mov", **extra):
        return self.ing.create_transfers({"source_id": "nas-masters", "items": [{"path": path, **extra}]})[
            "transfers"][0]["id"]

    def test_import_with_sha256_and_metadata(self):
        tid = self.submit(meta={"title": "Master", "tags": ["x"]})
        self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "complete", t["error"])
        final = Path(t["path"])
        self.assertEqual(final.parent, (self.root / "pq" / "references").resolve())
        self.assertEqual(final.read_bytes(), self.data)
        self.assertEqual(t["sha256"], self.digest)
        meta = self.manager.store.media_meta(str(final))
        self.assertEqual(meta["sha256"], self.digest)
        self.assertEqual(meta["title"], "Master")
        self.assertEqual(meta["role"], "reference")
        self.assertEqual(meta["tags"], ["x"])
        self.assertEqual(meta["origin"]["kind"], "ingest")
        self.assertEqual(meta["source"], "Imported from NAS masters (master.mov)")
        self.assertFalse(list(self.tus.staging.glob("ingest-*.part")))

    def test_resume_rehashes_the_part(self):
        tid = self.submit()
        transfer = self.ing.get_transfer(tid)
        st = (self.mnt / "share" / "master.mov").stat()
        transfer.update(size=st.st_size, remote_mtime=st.st_mtime)
        part = self.ing.part_path(transfer)
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(self.data[:1_000_000])
        opened = []
        real_open = FolderClient.open

        def spy(client, path, offset=0):
            opened.append(offset)
            return real_open(client, path, offset)

        with mock.patch.object(FolderClient, "open", spy):
            self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "complete", t["error"])
        self.assertEqual(opened[0], 1_000_000)
        self.assertEqual(t["sha256"], self.digest)

    def test_changed_remote_restarts_from_zero(self):
        tid = self.submit()
        transfer = self.ing.get_transfer(tid)
        transfer.update(size=5, remote_mtime=1.0)
        part = self.ing.part_path(transfer)
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(b"stale")
        self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "complete", t["error"])
        self.assertEqual(Path(t["path"]).read_bytes(), self.data)

    def test_collision_conflict_then_rename(self):
        (self.root / "pq" / "references" / "master.mov").write_bytes(b"other")
        tid = self.submit()
        self.run_all()
        self.assertEqual(self.ing.get_transfer(tid)["status"], "conflict")
        self.assertIn("already exists", self.ing.get_transfer(tid)["error"])
        self.assertEqual((self.root / "pq" / "references" / "master.mov").read_bytes(), b"other")
        with self.assertRaisesRegex(ValueError, "unsupported file"):
            self.ing.action(tid, "rename", {"name": "../x.mov.part"})
        self.ing.action(tid, "rename", {"name": "master-2.mov"})
        self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "complete", t["error"])
        self.assertTrue(t["path"].endswith("master-2.mov"))

    def test_sidecar_checksums(self):
        (self.mnt / "share" / "master.mov.sha256").write_text(f"{self.digest}  master.mov\n")
        tid = self.submit()
        self.run_all()
        self.assertEqual(self.ing.get_transfer(tid)["checksum"], "sha256")
        (self.mnt / "share" / "other.mov").write_bytes(b"abc")
        (self.mnt / "share" / "other.mov.md5").write_text("0" * 32)
        tid = self.submit("other.mov")
        self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "failed")
        self.assertIn("checksum mismatch", t["error"])
        self.assertFalse((self.root / "pq" / "references" / "other.mov").exists())

    def test_retry_backoff_then_failed(self):
        tid = self.submit()
        clock = [1000.0]
        self.ing.clock = lambda: clock[0]

        def broken(*a, **k):
            raise OSError("connection reset")

        self.factory = broken
        delays = []
        for _ in range(ingest.MAX_ATTEMPTS):
            self.run_all()
            t = self.ing.get_transfer(tid)
            if t["status"] == "queued":
                delays.append(t["next_try"] - clock[0])
                clock[0] = t["next_try"]
        self.assertEqual(delays, [10, 20, 40, 80])
        self.assertEqual(self.ing.get_transfer(tid)["status"], "failed")
        self.factory = ingest.default_client_factory
        self.ing.action(tid, "retry")
        self.run_all()
        self.assertEqual(self.ing.get_transfer(tid)["status"], "complete")

    def test_no_space_waits(self):
        tid = self.submit()
        with mock.patch("streamscope.ingest.check_space", side_effect=ingest.NoSpace("not enough free space")):
            self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "waiting")
        self.assertIn("waiting for space", t["error"])

    def test_limits_and_state_errors(self):
        with self.assertRaisesRegex(SourceError, "choose 1 to"):
            self.ing.create_transfers({"source_id": "nas-masters", "items": []})
        with self.assertRaisesRegex(SourceError, "leaves"):
            self.ing.create_transfers({"source_id": "nas-masters", "items": ["../../etc/passwd.mov"]})
        with self.assertRaisesRegex(ValueError, "unsupported file type"):
            self.ing.create_transfers({"source_id": "nas-masters", "items": ["notes.txt"]})
        tid = self.submit()
        with self.assertRaises(Conflict):
            self.ing.action(tid, "resume")
        self.ing.action(tid, "pause")
        self.ing.action(tid, "resume")
        self.ing.delete_transfer(tid)
        with self.assertRaises(KeyError):
            self.ing.get_transfer(tid)

    def test_persistence_and_restart(self):
        tid = self.submit()
        self.ing.get_transfer(tid)["status"] = "running"
        self.ing._save_transfer(self.ing.get_transfer(tid))
        again = self.make()
        self.assertEqual(again.get_transfer(tid)["status"], "queued")
        self.assertIn("nas-masters", again.sources)

    def test_watch_stability_rule(self):
        self.ing.update_source("nas-masters", {"watch": {"enabled": True, "interval_s": 60, "auto_import": True}})
        source = self.ing.get_source("nas-masters")
        self.assertEqual(self.ing.watch_once(source), [])                # first sight: not stable yet
        (self.mnt / "share" / "growing.mov").write_bytes(b"x")
        self.assertEqual(sorted(self.ing.watch_once(source)), ["master.mov"])
        self.assertEqual([t["remote_path"] for t in self.ing.transfers.values()], ["master.mov"])
        with open(self.mnt / "share" / "growing.mov", "ab") as handle:
            handle.write(b"more")
        self.ing.watch_once(source)
        self.ing.watch_once(source)
        self.assertEqual(sorted(t["remote_path"] for t in self.ing.transfers.values()), ["growing.mov", "master.mov"])


# ---------------------------------------------------------------------------------------------- real protocols
class LoopGuard(NetGuard):
    """Tests connect to 127.0.0.1, which the real guard always refuses."""

    def resolve(self, host, port):
        return "127.0.0.1"


try:
    import paramiko
except ImportError:  # pragma: no cover
    paramiko = None


def sftp_server(folder: Path, password: str):
    """A tiny in-process SFTP server (paramiko ServerInterface) serving `folder` read-only."""
    host_key = paramiko.ECDSAKey.generate()     # a throw-away host key per test

    class Server(paramiko.ServerInterface):
        def check_auth_password(self, username, pw):
            return paramiko.AUTH_SUCCESSFUL if (username, pw) == ("up", password) else paramiko.AUTH_FAILED

        def get_allowed_auths(self, username):
            return "password"

        def check_channel_request(self, kind, chanid):
            return paramiko.OPEN_SUCCEEDED

    class Handle(paramiko.SFTPHandle):
        pass

    class Sftp(paramiko.SFTPServerInterface):
        def _real(self, path):
            return str(folder / path.lstrip("/"))

        def list_folder(self, path):
            out = []
            for name in os.listdir(self._real(path)):
                attr = paramiko.SFTPAttributes.from_stat(os.lstat(os.path.join(self._real(path), name)))
                attr.filename = name
                out.append(attr)
            return out

        def stat(self, path):
            return paramiko.SFTPAttributes.from_stat(os.stat(self._real(path)))

        def lstat(self, path):
            return paramiko.SFTPAttributes.from_stat(os.lstat(self._real(path)))

        def canonicalize(self, path):
            return "/" + os.path.normpath(path).lstrip("/.") if path not in (".", "") else "/"

        def open(self, path, flags, attr):
            handle = Handle(flags)
            handle.readfile = open(self._real(path), "rb")
            handle.filename = self._real(path)
            return handle

    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    listener.listen(5)
    stop = threading.Event()

    def serve():
        while not stop.is_set():
            try:
                conn, _ = listener.accept()
            except OSError:
                return
            transport = paramiko.Transport(conn)
            transport.add_server_key(host_key)
            transport.set_subsystem_handler("sftp", paramiko.SFTPServer, Sftp)
            transport.start_server(event=threading.Event(), server=Server())   # negotiates in its own thread

    threading.Thread(target=serve, daemon=True).start()
    fingerprint = ingest.host_key_fingerprint(host_key.asbytes())
    return listener, stop, fingerprint




@unittest.skipIf(paramiko is None, "paramiko not installed")
class SftpTests(Base):
    def setUp(self):
        super().setUp()
        self.remote = self.root / "remote"
        (self.remote / "masters").mkdir(parents=True)
        self.data = os.urandom(2 * 1024 * 1024 + 7)
        (self.remote / "masters" / "pro.mov").write_bytes(self.data)
        self.listener, self.stop, self.fingerprint = sftp_server(self.remote, SECRET)
        self.ing.guard = LoopGuard()
        self.ing.create_source({"name": "Lab SFTP", "type": "sftp", "host": "sftp.lab", "username": "up",
                                "password": SECRET, "port": self.listener.getsockname()[1], "base_path": "/masters"})

    def tearDown(self):
        self.stop.set()
        self.listener.close()
        super().tearDown()

    def test_host_key_pinning_browse_and_import(self):
        result = self.ing.test_source("lab-sftp")
        self.assertFalse(result["ok"])
        self.assertEqual(result["fingerprint"], self.fingerprint)
        self.assertIn("accept", result["error"])
        with self.assertRaisesRegex(SourceError, "not accepted"):
            self.ing.browse("lab-sftp", "")
        self.ing.update_source("lab-sftp", {"host_key": "SHA256:" + "B" * 43})
        with self.assertRaisesRegex(SourceError, "host key changed"):
            self.ing.browse("lab-sftp", "")
        self.ing.update_source("lab-sftp", {"host_key": self.fingerprint})
        self.assertTrue(self.ing.test_source("lab-sftp")["ok"])
        names = [e["name"] for e in self.ing.browse("lab-sftp", "")["entries"]]
        self.assertEqual(names, ["pro.mov"])
        tid = self.ing.create_transfers({"source_id": "lab-sftp", "items": ["pro.mov"]})["transfers"][0]["id"]
        transfer = self.ing.get_transfer(tid)
        st = (self.remote / "masters" / "pro.mov").stat()
        transfer.update(size=st.st_size, remote_mtime=float(int(st.st_mtime)))
        part = self.ing.part_path(transfer)
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(self.data[:700_001])         # resume from an odd offset
        self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "complete", t["error"])
        self.assertEqual(Path(t["path"]).read_bytes(), self.data)
        self.assertEqual(t["sha256"], hashlib.sha256(self.data).hexdigest())

    def test_wrong_password_is_scrubbed(self):
        self.ing.update_source("lab-sftp", {"host_key": self.fingerprint, "password": "wrong-password-123"})
        result = self.ing.test_source("lab-sftp")
        self.assertFalse(result["ok"])
        self.assertNotIn("wrong-password-123", json.dumps(result))


try:
    import pyftpdlib  # noqa: F401
except ImportError:  # pragma: no cover
    pyftpdlib = None


@unittest.skipIf(pyftpdlib is None, "pyftpdlib not installed")
class FtpClientTests(Base):
    def setUp(self):
        super().setUp()
        from pyftpdlib.authorizers import DummyAuthorizer
        from pyftpdlib.handlers import FTPHandler
        from pyftpdlib.servers import ThreadedFTPServer
        self.remote = self.root / "ftproot"
        (self.remote / "in").mkdir(parents=True)
        self.data = os.urandom(1024 * 1024 + 99)
        (self.remote / "in" / "enc.mp4").write_bytes(self.data)
        auth = DummyAuthorizer()
        auth.add_user("up", SECRET, str(self.remote), perm="elr")
        handler = type("H", (FTPHandler,), {"authorizer": auth})
        self.server = ThreadedFTPServer(("127.0.0.1", 0), handler)
        self.ftp_stop = threading.Event()

        def loop():
            while not self.ftp_stop.is_set():
                self.server.serve_forever(timeout=0.05, blocking=False)
            self.server.close_all()

        self.ftp_thread = threading.Thread(target=loop, daemon=True)
        self.ftp_thread.start()
        self.ing.guard = LoopGuard()
        self.ing.create_source({"name": "Encoder FTP", "type": "ftp", "host": "ftp.lab", "username": "up",
                                "password": SECRET, "port": self.server.address[1], "base_path": "/in",
                                "default_target": "pq-outputs"})

    def tearDown(self):
        self.ftp_stop.set()
        self.ftp_thread.join(5)
        super().tearDown()

    def test_browse_and_resumed_import(self):
        self.assertTrue(self.ing.test_source("encoder-ftp")["ok"])
        entries = self.ing.browse("encoder-ftp", "")["entries"]
        self.assertEqual([(e["name"], e["size"]) for e in entries], [("enc.mp4", len(self.data))])
        tid = self.ing.create_transfers({"source_id": "encoder-ftp", "items": ["enc.mp4"]})["transfers"][0]["id"]
        transfer = self.ing.get_transfer(tid)
        part = self.ing.part_path(transfer)
        part.parent.mkdir(parents=True, exist_ok=True)
        part.write_bytes(self.data[:12345])
        client = ingest.FtpClient(self.ing.get_source("encoder-ftp"), {"password": SECRET}, LoopGuard())
        entry = client.stat("/in/enc.mp4")
        client.close()
        transfer.update(size=entry.size, remote_mtime=entry.mtime)
        self.run_all()
        t = self.ing.get_transfer(tid)
        self.assertEqual(t["status"], "complete", t["error"])
        self.assertEqual(Path(t["path"]).read_bytes(), self.data)
        self.assertTrue(t["path"].startswith(str((self.root / "pq" / "outputs").resolve())))


if __name__ == "__main__":
    unittest.main()
