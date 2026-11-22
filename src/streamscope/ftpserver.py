"""FTPS/FTP upload server for the PQ inbox (cycle 20 W9, design 6A.1): `python -m streamscope.ftpserver --config F`.

Runs as a child process of the app (user streamscope, no root). Virtual accounts with scrypt password hashes; the home
of every account is the inbox (or one subfolder of it); upload, append, rename, delete, mkdir and list only (no
download). Explicit TLS is required unless the admin allowed plain FTP. Clients outside the allowed networks are
disconnected before the banner. While the inbox is closed (quota), STOR/APPE/STOU answer `552 Upload quota exceeded`.
Every finished upload is reported to the parent as one JSON line on stdout: {"event":"received","path","account","client"}.
"""
from __future__ import annotations

import argparse
import json
import os
import signal
import sys
from pathlib import Path
from typing import Any

from .upload_servers import ip_allowed, scrypt_verify

PERMS = "elawdfm"   # cwd, list, append, store, delete, rename, mkdir; no retrieve


def emit(event: dict[str, Any]) -> None:
    sys.stdout.write(json.dumps(event) + "\n")
    sys.stdout.flush()


def build_server(config: dict[str, Any]) -> Any:
    from pyftpdlib.authorizers import AuthenticationFailed, DummyAuthorizer
    from pyftpdlib.handlers import FTPHandler
    from pyftpdlib.servers import FTPServer

    inbox = Path(config["inbox"]).resolve()
    closed_flag = config.get("closed_flag") or ""
    networks = list(config.get("allowed_networks") or [])

    class ScryptAuthorizer(DummyAuthorizer):
        def __init__(self) -> None:
            super().__init__()
            self.hashes: dict[str, str] = {}

        def add(self, name: str, scrypt: str, home: Path) -> None:
            home.mkdir(parents=True, exist_ok=True)
            self.add_user(name, "", str(home), perm=PERMS, msg_login="Upload into the StreamInsight inbox.")
            self.hashes[name] = scrypt

        def validate_authentication(self, username: str, password: str, handler: Any) -> None:
            stored = self.hashes.get(username)
            if not stored or not scrypt_verify(password, stored):
                raise AuthenticationFailed("Authentication failed.")

    authorizer = ScryptAuthorizer()
    for account in config.get("accounts", []):
        home = inbox / account["subfolder"] if account.get("subfolder") else inbox
        authorizer.add(account["name"], account["scrypt"], home)

    base: type = FTPHandler
    plain = bool(config.get("plain_allowed"))
    tls = Path(config.get("certfile") or "/nonexistent").exists()
    if tls:
        try:
            from pyftpdlib.handlers import TLS_FTPHandler
            base = TLS_FTPHandler
        except ImportError:
            tls = False
    if not tls and not plain:
        raise SystemExit("FTPS needs pyOpenSSL and a certificate; plain FTP is not allowed")

    class InboxHandler(base):  # type: ignore[misc, valid-type]
        banner = "StreamInsight upload server ready."
        permit_foreign_addresses = False
        permit_privileged_ports = False

        def handle(self) -> None:
            if not ip_allowed(self.remote_ip, networks):
                self.log(f"refused {self.remote_ip}: outside the allowed networks")
                self.close()
                return
            super().handle()

        def _inbox_closed(self) -> bool:
            if closed_flag and os.path.exists(closed_flag):
                self.respond("552 Upload quota exceeded.")
                return True
            return False

        def ftp_STOR(self, file: str, mode: str = "w") -> Any:
            if self._inbox_closed():
                return None
            return super().ftp_STOR(file, mode)

        def ftp_STOU(self, line: str) -> Any:
            if self._inbox_closed():
                return None
            return super().ftp_STOU(line)

        def ftp_APPE(self, file: str) -> Any:
            if self._inbox_closed():
                return None
            return super().ftp_APPE(file)

        def on_file_received(self, file: str) -> None:
            emit({"event": "received", "path": file, "account": self.username or "", "client": self.remote_ip})

    InboxHandler.authorizer = authorizer
    InboxHandler.passive_ports = range(config["passive_ports"][0], config["passive_ports"][1] + 1)
    if config.get("masquerade_address"):
        InboxHandler.masquerade_address = config["masquerade_address"]
    if tls:
        InboxHandler.certfile = config["certfile"]
        InboxHandler.keyfile = config.get("keyfile") or None
        InboxHandler.tls_control_required = not plain
        InboxHandler.tls_data_required = not plain
    server = FTPServer((config.get("bind") or "0.0.0.0", int(config["port"])), InboxHandler)
    server.max_cons = 64
    server.max_cons_per_ip = 8
    return server


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description="StreamInsight FTPS upload server (child of the app)")
    parser.add_argument("--config", required=True)
    args = parser.parse_args(argv)
    import logging
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING, format="ftp: %(message)s")
    config = json.loads(Path(args.config).read_text())
    try:
        server = build_server(config)
    except OSError as exc:
        emit({"event": "error", "message": f"cannot listen on port {config.get('port')}: {exc.strerror or exc}"})
        raise SystemExit(1) from None
    except SystemExit as exc:
        emit({"event": "error", "message": str(exc)})
        raise SystemExit(1) from None
    def terminate(*_: Any) -> None:
        raise SystemExit(0)   # serve_forever(handle_exit=True) closes every connection on SystemExit

    signal.signal(signal.SIGTERM, terminate)
    emit({"event": "listening", "port": server.address[1]})
    try:
        server.serve_forever(handle_exit=True)
    finally:
        server.close_all()


if __name__ == "__main__":
    main()
