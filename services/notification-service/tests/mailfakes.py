"""Two tiny network fakes for the transport tests (no TLS, no certificates: the monolith's tests/cycle17 cover STARTTLS, TLS and certificate failures for the
SAME vendored code): a plain SMTP sink (`security: none`, `auth: none`) and a Microsoft Graph stand-in (token endpoint + sendMail)."""
from __future__ import annotations

import base64
import json
import socketserver
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer


class FakeSMTP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Handler)
        self.messages: list[dict] = []
        self.fail: dict[str, list[str]] = {}               # command (MAIL, RCPT) -> replies, consumed one per use
        self.rcpt_refuse: dict[str, str] = {}
        self.lock = threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def hostport(self) -> tuple[str, int]:
        return "127.0.0.1", self.server_address[1]

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class _Handler(socketserver.StreamRequestHandler):
    def reply(self, text: str) -> None:
        self.wfile.write((text + "\r\n").encode())

    def scripted(self, key: str) -> str | None:
        with self.server.lock:
            queue = self.server.fail.get(key)
            return queue.pop(0) if queue else None

    def handle(self) -> None:
        self.reply("220 mail.test ESMTP fake")
        sender, rcpts = "", []
        while True:
            raw = self.rfile.readline()
            if not raw:
                return
            line = raw.decode("utf-8", "replace").rstrip("\r\n")
            verb = line.split(" ", 1)[0].upper()
            if verb == "EHLO":
                self.reply("250-mail.test")
                self.reply("250 8BITMIME")
            elif verb == "HELO":
                self.reply("250 mail.test")
            elif verb == "MAIL":
                bad = self.scripted("MAIL")
                if bad:
                    self.reply(bad)
                    continue
                sender, rcpts = line.split(":", 1)[1].strip().strip("<>").split(">")[0], []
                self.reply("250 ok")
            elif verb == "RCPT":
                address = line.split(":", 1)[1].strip().strip("<>").split(">")[0]
                refuse = self.server.rcpt_refuse.get(address)
                if refuse:
                    self.reply(refuse)
                else:
                    rcpts.append(address)
                    self.reply("250 ok")
            elif verb == "DATA":
                if not rcpts:
                    self.reply("554 no valid recipients")
                    continue
                self.reply("354 go")
                body = []
                while True:
                    row = self.rfile.readline()
                    if row in (b".\r\n", b""):
                        break
                    body.append(row)
                with self.server.lock:
                    self.server.messages.append({"from": sender, "rcpts": rcpts, "data": b"".join(body).decode("utf-8", "replace")})
                self.reply("250 queued")
            elif verb == "RSET":
                self.reply("250 ok")
            elif verb == "QUIT":
                self.reply("221 bye")
                return
            else:
                self.reply("502 not implemented")


class FakeGraph(ThreadingHTTPServer):
    def __init__(self, secret: str, tenant: str = "contoso.onmicrosoft.com", client: str = "11111111-2222-3333-4444-555555555555") -> None:
        super().__init__(("127.0.0.1", 0), _GraphHandler)
        self.secret, self.tenant, self.client = secret, tenant, client
        self.mails: list[dict] = []
        self.token_requests: list[str] = []
        self.send_status: list[int] = []                    # scripted statuses for sendMail, consumed one per use
        self.daemon_threads = True
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def base(self) -> str:
        return f"http://127.0.0.1:{self.server_address[1]}"

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class _GraphHandler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def answer(self, status: int, body: dict | str = "") -> None:
        data = (json.dumps(body) if isinstance(body, dict) else body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_POST(self) -> None:
        raw = self.rfile.read(int(self.headers.get("Content-Length", "0")))
        if self.path.endswith("/oauth2/v2.0/token"):
            self.server.token_requests.append(raw.decode())
            if f"client_secret={self.server.secret}" not in raw.decode().replace("%7E", "~"):
                return self.answer(401, {"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided"})
            return self.answer(200, {"access_token": "tok-" + "x" * 20, "expires_in": 3600})
        if self.path.endswith("/sendMail"):
            if self.headers.get("Authorization", "") != "Bearer tok-" + "x" * 20:
                return self.answer(401, {"error": {"code": "InvalidAuthenticationToken", "message": "bad token"}})
            if self.server.send_status:
                status = self.server.send_status.pop(0)
                if status >= 300:
                    return self.answer(status, {"error": {"code": "Throttled", "message": "slow down"}})
            self.server.mails.append({"path": self.path, "mime": base64.b64decode(raw).decode("utf-8", "replace")})
            return self.answer(202)
        self.answer(404)
