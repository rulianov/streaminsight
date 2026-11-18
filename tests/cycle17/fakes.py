"""In-test fakes for the email channel: an SMTP server (EHLO, STARTTLS, implicit TLS, AUTH PLAIN/LOGIN, scripted failures) and a
Microsoft Graph + token endpoint. Standard library only; certificates come from the `openssl` command line tool (tests skip without it)."""
from __future__ import annotations

import base64
import json
import shutil
import socketserver
import ssl
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs

MAIL_HOST = "mail.test"  # the name in the test certificate; the socket itself connects to 127.0.0.1 through smtp_override


# ------------------------------------------------------------------ certificates
class Certs:
    """A throwaway CA, a server certificate for mail.test + 127.0.0.1, and a second one for another name (hostname-mismatch test)."""

    def __init__(self, directory: Path):
        self.dir = Path(directory)
        self.ok = shutil.which("openssl") is not None
        if not self.ok:
            return
        self.ca_pem = self.dir / "ca.pem"
        self._run("req", "-x509", "-newkey", "rsa:2048", "-nodes", "-keyout", "ca.key", "-out", "ca.pem", "-days", "2", "-subj", "/CN=Test CA",
                  "-config", self._conf("ca.cnf", "[req]\ndistinguished_name=dn\nx509_extensions=v3\nprompt=no\n[dn]\nCN=Test CA\n"
                                        "[v3]\nbasicConstraints=critical,CA:TRUE\nkeyUsage=critical,keyCertSign,cRLSign\nsubjectKeyIdentifier=hash\n"))
        self.server = self._leaf("good", "DNS:mail.test,IP:127.0.0.1")
        self.other = self._leaf("other", "DNS:other.test")

    def _conf(self, name: str, text: str) -> str:
        (self.dir / name).write_text(text)
        return name

    def _run(self, *args: str) -> None:
        subprocess.run(["openssl", *args], cwd=self.dir, check=True, capture_output=True)

    def _leaf(self, name: str, san: str) -> tuple[str, str]:
        ext = self._conf(f"{name}.ext", f"basicConstraints=CA:FALSE\nkeyUsage=digitalSignature,keyEncipherment\nextendedKeyUsage=serverAuth\nsubjectAltName={san}\n"
                                        "subjectKeyIdentifier=hash\nauthorityKeyIdentifier=keyid\n")
        self._run("req", "-newkey", "rsa:2048", "-nodes", "-keyout", f"{name}.key", "-out", f"{name}.csr", "-subj", f"/CN={name}")
        self._run("x509", "-req", "-in", f"{name}.csr", "-CA", "ca.pem", "-CAkey", "ca.key", "-CAcreateserial", "-out", f"{name}.pem", "-days", "2", "-extfile", ext)
        return str(self.dir / f"{name}.pem"), str(self.dir / f"{name}.key")

    @property
    def ca_text(self) -> str:
        return self.ca_pem.read_text()

    def context(self, which: tuple[str, str] | None = None) -> ssl.SSLContext:
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        context.load_cert_chain(*(which or self.server))
        return context


# ------------------------------------------------------------------ SMTP
class FakeSMTP(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True

    def __init__(self, certs: Certs | None = None, implicit_tls: bool = False, offer_starttls: bool = True, auth: str = "PLAIN LOGIN",
                 users: dict[str, str] | None = None, tls_cert: tuple[str, str] | None = None, port: int = 0):
        super().__init__(("127.0.0.1", port), _SmtpHandler)
        self.certs, self.implicit_tls, self.offer_starttls, self.auth = certs, implicit_tls, offer_starttls, auth
        self.tls_cert = tls_cert
        self.users = users if users is not None else {"alerts@corp.com": "s3cret-pw", "ünï@corp.com": "pässwörd"}
        self.messages: list[dict] = []
        self.transcript: list[str] = []  # every client line before TLS is up (a password must never be here)
        self.fail: dict[str, list[str]] = {}  # command -> replies to give (consumed one per use): "AUTH", "MAIL", "DATA", "END" (after the message body)
        self.rcpt_refuse: dict[str, str] = {}
        self.drop_after_data = False
        self.delay: dict[str, float] = {}
        self.connections = 0
        self.lock = threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def target(self) -> tuple[str, int]:
        return ("127.0.0.1", self.server_address[1])

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class _SmtpHandler(socketserver.BaseRequestHandler):
    def setup(self) -> None:
        self.buffer = b""
        self.tls = False

    def send(self, *lines: str) -> None:
        self.request.sendall("".join(line + "\r\n" for line in lines).encode())

    def readline(self) -> str | None:
        while b"\r\n" not in self.buffer:
            try:
                chunk = self.request.recv(4096)
            except (OSError, ssl.SSLError):
                return None
            if not chunk:
                return None
            self.buffer += chunk
        line, self.buffer = self.buffer.split(b"\r\n", 1)
        return line.decode("utf-8", "replace")

    def scripted(self, key: str) -> str | None:
        with self.server.lock:
            queue = self.server.fail.get(key)
            return queue.pop(0) if queue else None

    def handle(self) -> None:
        server = self.server
        with server.lock:
            server.connections += 1
        if server.implicit_tls:
            self.request = server.certs.context(server.tls_cert).wrap_socket(self.request, server_side=True)
            self.tls = True
        self.send("220 mail.test ESMTP fake")
        sender, rcpts, user, authed = "", [], "", False
        while True:
            line = self.readline()
            if line is None:
                return
            if not self.tls:
                server.transcript.append(line)
            verb = line.split(" ", 1)[0].upper()
            if verb == "EHLO":
                features = ["250-mail.test", "250-8BITMIME", "250-SIZE 10485760"]
                if server.offer_starttls and not self.tls and server.certs:
                    features.append("250-STARTTLS")
                if server.auth and (self.tls or not server.offer_starttls or not server.certs):
                    features.append(f"250-AUTH {server.auth}")
                features[-1] = "250 " + features[-1][4:]
                self.send(*features)
            elif verb == "HELO":
                self.send("250 mail.test")
            elif verb == "STARTTLS":
                self.send("220 ready")
                self.request = server.certs.context(server.tls_cert).wrap_socket(self.request, server_side=True)
                self.tls, self.buffer = True, b""
            elif verb == "AUTH":
                reply = self.scripted("AUTH")
                parts = line.split()
                mech = parts[1].upper() if len(parts) > 1 else ""
                if mech == "PLAIN":
                    blob = parts[2] if len(parts) > 2 else (self.send("334 ") or self.readline())
                    _, name, password = base64.b64decode(blob).decode("utf-8").split("\0")
                elif mech == "LOGIN":
                    if len(parts) > 2:
                        name = base64.b64decode(parts[2]).decode()
                    else:
                        self.send("334 " + base64.b64encode(b"Username:").decode())
                        name = base64.b64decode(self.readline() or "").decode()
                    self.send("334 " + base64.b64encode(b"Password:").decode())
                    password = base64.b64decode(self.readline() or "").decode()
                else:
                    self.send("504 5.5.4 mechanism not supported")
                    continue
                if reply or server.users.get(name) != password:
                    self.send(reply or "535 5.7.8 Authentication credentials invalid")
                else:
                    user, authed = name, True
                    self.send("235 2.7.0 Authentication successful")
            elif verb == "MAIL":
                reply = self.scripted("MAIL")
                if reply:
                    self.send(reply)
                    continue
                if server.users and server.auth and not authed and getattr(server, "require_auth", False):
                    self.send("530 5.7.0 Authentication required")
                    continue
                sender, rcpts = line.split(":", 1)[1].split()[0].strip("<>"), []
                self.send("250 2.1.0 ok")
            elif verb == "RCPT":
                address = line.split(":", 1)[1].split()[0].strip("<>")
                if address in server.rcpt_refuse:
                    self.send(server.rcpt_refuse[address])
                else:
                    rcpts.append(address)
                    self.send("250 2.1.5 ok")
            elif verb == "DATA":
                reply = self.scripted("DATA")
                if not rcpts:
                    self.send("554 5.5.1 no valid recipients")
                    continue
                if reply:
                    self.send(reply)
                    continue
                self.send("354 go ahead")
                body = []
                while True:
                    row = self.readline()
                    if row is None:
                        return
                    if row == ".":
                        break
                    body.append(row[1:] if row.startswith("..") else row)
                if server.delay.get("END"):
                    time.sleep(server.delay["END"])
                if server.drop_after_data:
                    self.request.close()
                    return
                reply = self.scripted("END")
                if reply:
                    self.send(reply)
                    continue
                with server.lock:
                    server.messages.append({"from": sender, "rcpts": list(rcpts), "data": "\r\n".join(body).encode("utf-8"), "user": user, "tls": self.tls})
                self.send("250 2.0.0 queued as FAKE1")
            elif verb == "RSET":
                rcpts = []
                self.send("250 ok")
            elif verb == "NOOP":
                self.send("250 ok")
            elif verb == "QUIT":
                self.send("221 bye")
                return
            else:
                self.send("500 5.5.2 unrecognised command")


# ------------------------------------------------------------------ Microsoft Graph
class FakeGraph(ThreadingHTTPServer):
    daemon_threads = True

    def __init__(self, tenant: str = "contoso.onmicrosoft.com", client: str = "11111111-2222-3333-4444-555555555555", secret: str = "graph-secret-value"):
        super().__init__(("127.0.0.1", 0), _GraphHandler)
        self.tenant, self.client, self.secret = tenant, client, secret
        self.token_calls: list[dict] = []
        self.sends: list[dict] = []
        self.token_script: list[tuple[int, dict]] = []  # scripted (status, json) for the next token calls
        self.send_script: list[tuple[int, dict, dict]] = []  # scripted (status, json, headers) for the next sendMail calls
        self.expires_in = 3600
        self.issued = 0
        self.lock = threading.Lock()
        threading.Thread(target=self.serve_forever, daemon=True).start()

    @property
    def endpoints(self) -> dict[str, str]:
        base = f"http://127.0.0.1:{self.server_address[1]}"
        return {"login": base, "api": f"{base}/v1.0"}

    def close(self) -> None:
        self.shutdown()
        self.server_close()


class _GraphHandler(BaseHTTPRequestHandler):
    def log_message(self, *args) -> None:
        pass

    def reply(self, status: int, body: dict | str = "", headers: dict | None = None) -> None:
        raw = (json.dumps(body) if isinstance(body, dict) else body).encode()
        self.send_response(status)
        for key, value in (headers or {}).items():
            self.send_header(key, str(value))
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def do_POST(self) -> None:
        server = self.server
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        if self.path.endswith("/oauth2/v2.0/token"):
            form = {k: v[0] for k, v in parse_qs(body.decode()).items()}
            with server.lock:
                server.token_calls.append({"path": self.path, "form": form, "content_type": self.headers.get("Content-Type")})
                scripted = server.token_script.pop(0) if server.token_script else None
            if scripted:
                return self.reply(*scripted)
            if self.path != f"/{server.tenant}/oauth2/v2.0/token" or form.get("client_id") != server.client or form.get("client_secret") != server.secret:
                return self.reply(401, {"error": "invalid_client", "error_description": "AADSTS7000215: Invalid client secret provided."})
            with server.lock:
                server.issued += 1
                token = f"token-{server.issued}"
            return self.reply(200, {"token_type": "Bearer", "expires_in": server.expires_in, "access_token": token})
        if self.path.startswith("/v1.0/users/") and self.path.endswith("/sendMail"):
            with server.lock:
                server.sends.append({"path": self.path, "auth": self.headers.get("Authorization"), "content_type": self.headers.get("Content-Type"), "body": body})
                scripted = server.send_script.pop(0) if server.send_script else None
            if scripted:
                return self.reply(*scripted)
            if self.headers.get("Authorization") not in {f"Bearer token-{n}" for n in range(1, server.issued + 1)}:
                return self.reply(401, {"error": {"code": "InvalidAuthenticationToken", "message": "bad token"}})
            return self.reply(202)
        self.reply(404, {"error": {"code": "NotFound", "message": "no such path"}})
