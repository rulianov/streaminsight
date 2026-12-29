"""The upload-server pods: FTP child reload without signals, the allowed-network check and active mode, and the SFTP
entrypoint's account rendering (user tools replaced by stubs)."""
from __future__ import annotations

import ftplib
import io
import json
import os
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from media_ingest import __main__ as entry
from streamscope.upload_servers import scrypt_hash

ENTRYPOINT = Path(__file__).resolve().parents[1] / "images" / "sftp" / "entrypoint.sh"


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FtpChildTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name).resolve()
        (self.root / "inbox").mkdir()
        self.port = free_port()
        # the child imports the same packages as this process
        patch = mock.patch.dict(os.environ, {"PYTHONPATH": os.pathsep.join(p for p in sys.path if p)})
        patch.start()
        self.addCleanup(patch.stop)
        self.addCleanup(self.tmp.cleanup)

    def start(self, networks):
        config = {"inbox": str(self.root / "inbox"), "port": self.port, "bind": "127.0.0.1", "plain_allowed": True,
                  "passive_ports": [free_port()] * 2, "allowed_networks": networks,
                  "accounts": [{"name": "lab", "scrypt": scrypt_hash("long-password"), "subfolder": ""}]}
        (self.root / "ftp.json").write_text(json.dumps(config))
        child = entry.start_ftp_child(self.root / "ftp.json")
        self.addCleanup(child.stdout.close)
        self.addCleanup(entry.stop_ftp_child, child)
        self.assertEqual(json.loads(child.stdout.readline())["event"], "listening")
        return child

    def test_stops_without_a_signal(self):
        child = self.start(["127.0.0.0/8"])
        with mock.patch.object(os, "kill", side_effect=PermissionError), \
                mock.patch.object(child, "send_signal", side_effect=PermissionError):
            self.assertTrue(entry.stop_ftp_child(child))
        self.assertEqual(child.returncode, 0)
        self.start(["127.0.0.0/8"])                                   # the port is free again

    def test_allowed_client_uploads_in_active_mode(self):
        self.start(["127.0.0.0/8"])
        with ftplib.FTP() as ftp:
            ftp.connect("127.0.0.1", self.port, timeout=10)
            ftp.login("lab", "long-password")
            ftp.set_pasv(False)
            ftp.storbinary("STOR a.bin", io.BytesIO(b"abc"))
        for _ in range(100):
            if (self.root / "inbox" / "a.bin").stat().st_size == 3:
                break
            time.sleep(0.05)
        self.assertEqual((self.root / "inbox" / "a.bin").read_bytes(), b"abc")

    def test_other_clients_get_no_banner(self):
        self.start(["192.0.2.0/24"])
        with socket.create_connection(("127.0.0.1", self.port), timeout=10) as s:
            self.assertEqual(s.recv(100), b"")


@unittest.skipUnless(ENTRYPOINT.is_file(), "the SFTP image folder is not in this context")
class SftpEntrypointTests(unittest.TestCase):
    """render() run by sh with stand-ins for id/useradd/usermod/userdel/getent/install."""

    def render(self, accounts: dict[str, str], existing: str = "") -> tuple[list[str], Path]:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        root = Path(tmp.name)
        (root / "acc").mkdir()
        (root / "run" / "keys").mkdir(parents=True)
        for name, value in accounts.items():
            (root / "acc" / name).write_text(value)
        script = ENTRYPOINT.read_text()
        functions = script[script.index("# An account that is gone"):script.index("\nrender\n")]
        stubs = f'''set -eu
ACC='{root / "acc"}'; RUN='{root / "run"}'; LOG='{root / "log"}'; : > "$LOG"
id() {{ case " {existing} " in *" $1 "*) return 0 ;; esac; return 1; }}
useradd() {{ echo "useradd $*" >> "$LOG"; }}
usermod() {{ echo "usermod $*" >> "$LOG"; }}
userdel() {{ echo "userdel $*" >> "$LOG"; }}
getent() {{ echo "siup-sftp:x:1:{",".join(existing.split())}"; }}
install() {{ cp "$3" "$4"; }}
'''
        subprocess.run(["sh", "-c", stubs + functions + "\nrender\n"], check=True)
        return (root / "log").read_text().splitlines(), root

    def test_key_only_account_is_not_locked(self):
        log, root = self.render({"k.meta": "sftp;0;", "k.keys": "ssh-ed25519 AAAA\n"})
        self.assertIn("usermod -p * -e  siup-k", log)
        self.assertTrue((root / "run" / "keys" / "siup-k").exists())

    def test_password_and_locked_accounts(self):
        log, _ = self.render({"a.meta": "sftp;0;", "a.passwd": "$6$s$hash", "b.meta": "sftp;1;",
                              "b.passwd": "$6$s$hash", "c.meta": "sftp;1;"})
        self.assertIn("usermod -p $6$s$hash -e  siup-a", log)
        self.assertIn("usermod -p !$6$s$hash -e 1 siup-b", log)
        self.assertIn("usermod -p !* -e 1 siup-c", log)

    def test_removed_password_and_removed_accounts(self):
        log, _ = self.render({"a.meta": "sftp;0;", "f.meta": "ftp;0;"}, existing="siup-a siup-f siup-gone")
        self.assertIn("usermod -p * -e  siup-a", log)          # the old hash is replaced
        self.assertIn("userdel siup-f", log)                   # SFTP taken away from the account
        self.assertIn("userdel siup-gone", log)


if __name__ == "__main__":
    unittest.main()
