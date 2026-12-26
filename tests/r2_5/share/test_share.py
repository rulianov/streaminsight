"""2.5.0 read-only sharing: the store, the management API, the public server and, with a fake source, what a viewer can see."""
from __future__ import annotations

import http.client
import json
import os
import shutil
import socket
import stat
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

from streamscope import share

ROOT = Path(__file__).resolve().parents[3]
PAGE = ROOT / "services" / "web-ui" / "share"
SECRETS = ("192.0.2.7", "udp://", "eth9", "secret-contact", "alarm message", "node-1", "internal note", "beta-id", "Beta TV",
           "alpha-id")
RUN_OK, RUN_MIXED, RUN_NONE = "a" * 16, "b" * 16, "c" * 16


def item(sid: str, name: str, **channel: object) -> dict:
    return {"id": sid, "name": name, "url": "udp://192.0.2.7:5000", "interface": "eth9", "node": "node-1",
            "contacts": "secret-contact", "active_alarms": [{"message": "alarm message"}],
            "channel": {"state": "down", "since": 1000.0, "sentence": "No sound for 52 s. Content not checked: 192.0.2.7",
                        "monitor_problem": "node-1", "causes": ["NO_AUDIO"], "planned": {"name": "internal note"},
                        "recovering": False, **channel}}


def report(*ids: str) -> dict:
    return {"meta": {"name": "Weekly", "instance": "node-1", "notes": "internal note",
                     "period": {"label": "Week 1", "zone": "UTC"}},
            "inputs": [{"id": i} for i in ids],
            "onepage": {"headline": "All fine.", "target_pct": 99.9, "more": 0, "notes": [],
                        "rows": [{"input": i, "name": "Alpha TV", "availability_pct": 100.0, "target_met": True,
                                  "interruptions": 0, "down_s": 0, "longest_s": None, "longest_start": None,
                                  "longest_cause": "", "low_confidence": False} for i in ids]}}


class Source:
    def __init__(self) -> None:
        self.items = [item("alpha-id", "Alpha TV"), item("beta-id", "Beta TV")]
        self.reports = {RUN_OK: report("alpha-id"), RUN_MIXED: report("alpha-id", "beta-id")}
        self.fail = False

    def channels(self) -> list:
        if self.fail:
            raise OSError("cannot reach 192.0.2.7")
        return self.items

    def history(self, hours: int, ids: list) -> dict:
        everything = {sid: [[0.0, 10.0, "down", "NO_AUDIO"], [10.0, 20.0, "ok", "eth9"]] for sid in ("alpha-id", "beta-id")}
        return {"v": 1, "hours": hours, "since": 0.0, "until": 20.0, "channels": everything, "coarsened": ["beta-id"]}

    def picture(self, sid: str) -> bytes:
        return b"\xff\xd8jpeg-of-" + sid.split("-")[0].encode()

    def report(self, run_id: str) -> dict:
        if run_id not in self.reports:
            raise share.NotFound("report run not found")
        return self.reports[run_id]


class Admin:
    """What `share.serve` uses of an ApiHandler."""

    def __init__(self, body: object = None, content_type: str = "application/json") -> None:
        self.body, self.answer, self.close_connection = body, None, False
        headers = http.client.HTTPMessage()
        headers["Content-Type"] = content_type
        headers["Content-Length"] = "10"
        self.headers = headers

    def _request_json(self) -> object:
        return self.body

    def _json(self, data: object, status: int = 200) -> None:
        self.answer = (status, data)


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="si-share-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        self.store = share.ShareStore(self.dir / "shares.json")
        self.source = Source()
        self.cfg = {"port": 8443, "public_url": "https://status.example.org"}

    def admin(self, method: str, path: str, body: object = None, content_type: str = "application/json") -> tuple:
        handler = Admin(body, content_type)
        self.assertTrue(share.serve(handler, self.store, self.source, self.cfg, method, path))
        return handler.answer

    def create(self, **body: object) -> dict:
        status, answer = self.admin("POST", "/api/shares", {"name": "Customer", "channels": ["alpha-id"], **body})
        self.assertEqual(status, 201)
        return answer


class Management(Base):
    def test_token_is_shown_once_and_only_its_hash_is_stored(self):
        made = self.create()
        self.assertEqual(made["link"], f"https://status.example.org/#{made['token']}")
        self.assertGreaterEqual(len(made["token"]), 43)                     # 32 random bytes
        stored = (self.dir / "shares.json").read_text()
        self.assertNotIn(made["token"], stored)
        self.assertIn(share.token_hash(made["token"]), stored)
        self.assertEqual(stat.S_IMODE((self.dir / "shares.json").stat().st_mode), 0o600)
        listed = json.dumps(self.admin("GET", "/api/shares")[1])
        self.assertNotIn(made["token"], listed)
        self.assertNotIn(share.token_hash(made["token"]), listed)

    def test_change_revoke_and_restart(self):
        made = self.create(days=2, pictures=True)
        changed = self.admin("PUT", f"/api/shares/{made['id']}", {"channels": ["beta-id"], "days": 3})[1]
        self.assertEqual((changed["channels"], changed["pictures"]), (["beta-id"], True))
        again = share.ShareStore(self.dir / "shares.json")
        self.assertEqual(again.by_token(made["token"], time.time())["channels"], ["beta-id"])
        self.assertIsNone(again.by_token(made["token"], time.time() + 4 * 86400))
        self.assertEqual(self.admin("DELETE", f"/api/shares/{made['id']}")[0], 200)
        self.assertIsNone(self.store.by_token(made["token"], time.time()))
        self.assertEqual(self.admin("DELETE", f"/api/shares/{made['id']}")[0], 404)

    def test_refusals(self):
        for body in ({"name": "x"}, {"name": "", "channels": ["alpha-id"]}, {"name": "x", "channels": []},
                     {"name": "x", "channels": ["nobody"]}, {"name": "x", "channels": ["alpha-id"], "days": 0},
                     {"name": "x", "channels": ["alpha-id"], "days": 367},
                     {"name": "x", "channels": ["alpha-id"], "pictures": 1},
                     {"name": "x", "channels": ["alpha-id"], "token": "chosen"}):
            with self.subTest(body=body), self.assertRaises(ValueError):
                self.admin("POST", "/api/shares", body)
        with self.assertRaises(ValueError):                                 # a form of another site
            self.admin("POST", "/api/shares", {"name": "x", "channels": ["alpha-id"]}, "text/plain")
        self.cfg["port"] = 0
        with self.assertRaises(ValueError):
            self.create()
        self.assertFalse(self.admin("GET", "/api/shares")[1]["enabled"])
        self.assertEqual(self.store.all(), [])

    def test_a_report_is_published_only_when_all_its_channels_are_shared(self):
        made = self.create()
        path = f"/api/shares/{made['id']}/reports"
        with self.assertRaisesRegex(ValueError, "not in the share"):
            self.admin("POST", path, {"run_id": RUN_MIXED})
        self.assertEqual(self.admin("POST", path, {"run_id": RUN_NONE})[0], 404)
        status, answer = self.admin("POST", path, {"run_id": RUN_OK})
        self.assertEqual((status, answer["reports"][0]["visible"]), (201, True))
        changed = self.admin("PUT", f"/api/shares/{made['id']}", {"channels": ["beta-id"]})[1]
        self.assertFalse(changed["reports"][0]["visible"])
        self.assertEqual(self.admin("DELETE", f"{path}/{RUN_OK}")[1]["reports"], [])
        self.assertEqual(self.admin("DELETE", f"{path}/{RUN_OK}")[0], 404)

    def test_an_unreadable_file_means_no_shares(self):
        (self.dir / "shares.json").write_text("{broken")
        with self.assertLogs("streamscope.share", "WARNING"):
            self.assertEqual(share.ShareStore(self.dir / "shares.json").all(), [])

    def test_config(self):
        self.assertEqual(share.config({}, {})["port"], 0)
        cfg = share.config({"share": {"port": 8443}}, {"STREAMSCOPE_SHARE_PUBLIC_URL": "https://a.example.org/"})
        self.assertEqual((cfg["port"], cfg["public_url"]), (8443, "https://a.example.org"))
        for env in ({"STREAMSCOPE_SHARE_PORT": "70000"}, {"STREAMSCOPE_SHARE_TLS_CERT": "/x"},
                    {"STREAMSCOPE_SHARE_PUBLIC_URL": "javascript:x"}):
            with self.subTest(env=env), self.assertRaises(ValueError):
                share.config({}, env)


def exchange(port: int, data: bytes) -> bytes:
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        answer = b""
        try:
            sock.sendall(data)
            while chunk := sock.recv(65536):
                answer += chunk
        except ConnectionError:
            pass
        return answer


def trickle(port: int, data: bytes) -> float:
    """Send a byte every 0.2 s; the seconds until the server ends the connection."""
    start = time.monotonic()
    with socket.create_connection(("127.0.0.1", port), timeout=10) as sock:
        sock.settimeout(0.2)
        for byte in data:
            try:
                sock.send(bytes([byte]))
                if not sock.recv(10):
                    break
            except TimeoutError:
                continue
            except OSError:
                break
    return time.monotonic() - start


class Public(Base):
    proxy = ""

    def setUp(self) -> None:
        super().setUp()
        self.server = share.PublicServer(("127.0.0.1", 0), self.store, self.source, static=PAGE, trusted_proxy=self.proxy)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)

    def get(self, path: str, token: str | None = None, method: str = "GET") -> tuple:
        connection = http.client.HTTPConnection("127.0.0.1", self.server.server_address[1], timeout=10)
        try:
            connection.request(method, path, headers={"Authorization": f"Bearer {token}"} if token else {})
            response = connection.getresponse()
            return response.status, response.read(), response.headers
        finally:
            connection.close()

    def assert_clean(self, body: bytes) -> None:
        for secret in SECRETS:
            self.assertNotIn(secret.encode(), body)

    def test_fields_are_allow_listed(self):
        made = self.create()
        self.admin("POST", f"/api/shares/{made['id']}/reports", {"run_id": RUN_OK})
        status, body, headers = self.get("/api/share", made["token"])
        self.assertEqual(status, 200)
        self.assert_clean(body)
        doc = json.loads(body)
        self.assertEqual(sorted(doc), ["channels", "expires", "name", "pictures", "reports", "server_time", "v"])
        self.assertEqual(sorted(doc["channels"][0]), ["key", "name", "recovering", "sentence", "since", "state"])
        self.assertEqual(doc["channels"][0]["sentence"], "No sound for 52 s")
        self.assertEqual(sorted(doc["reports"][0]), ["id", "name", "period"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(headers["Referrer-Policy"], "no-referrer")
        self.assertIn("default-src 'none'", headers["Content-Security-Policy"])
        self.assertEqual(headers["Server"], "share")
        key = doc["channels"][0]["key"]
        history = self.get("/api/share/history?hours=24", made["token"])[1]
        self.assert_clean(history)
        self.assertEqual(json.loads(history)["channels"], {key: [[0.0, 10.0, "down", "NO_AUDIO"], [10.0, 20.0, "ok", ""]]})
        page = self.get(f"/api/share/reports/{RUN_OK}", made["token"])[1]
        self.assert_clean(page)
        self.assertEqual(sorted(json.loads(page)), ["headline", "more", "name", "notes", "period", "rows", "target_pct", "zone"])
        self.assertEqual(sorted(json.loads(page)["rows"][0]), sorted(share.ROW_FIELDS))

    def test_two_shares_cannot_see_each_other(self):
        alpha = self.create(pictures=True)
        beta = self.create(channels=["beta-id"], pictures=True)
        self.admin("POST", f"/api/shares/{alpha['id']}/reports", {"run_id": RUN_OK})
        key_a = json.loads(self.get("/api/share", alpha["token"])[1])["channels"][0]["key"]
        key_b = json.loads(self.get("/api/share", beta["token"])[1])["channels"][0]["key"]
        self.assertNotEqual(key_a, key_b)
        self.assertEqual(self.get(f"/api/share/channels/{key_a}/picture", alpha["token"])[1], b"\xff\xd8jpeg-of-alpha")
        other = self.get(f"/api/share/channels/{key_a}/picture", beta["token"])
        unknown = self.get(f"/api/share/channels/{'0' * 16}/picture", beta["token"])
        no_token = self.get("/api/share", "x" * 43)
        self.assertEqual({(r[0], r[1]) for r in (other, unknown, no_token)}, {(404, share.NOT_FOUND)})
        self.assertEqual(self.get(f"/api/share/reports/{RUN_OK}", beta["token"])[0], 404)

    def test_pictures_only_when_allowed(self):
        made = self.create()
        key = json.loads(self.get("/api/share", made["token"])[1])["channels"][0]["key"]
        self.assertEqual(self.get(f"/api/share/channels/{key}/picture", made["token"])[0], 404)

    def test_revoked_and_expired_links(self):
        made, old = self.create(), self.create()
        self.assertEqual(self.get("/api/share", made["token"])[0], 200)
        self.admin("DELETE", f"/api/shares/{made['id']}")
        self.store.change(old["id"], lambda s: {**s, "expires": time.time() - 1})
        for token in (made["token"], old["token"], None, "x" * 43):
            for path in ("/api/share", "/api/share/history"):
                self.assertEqual(self.get(path, token)[:2], (404, share.NOT_FOUND))

    def test_only_get_and_only_these_routes(self):
        made = self.create()
        for path in ("/api/shares", "/api/status", "/api/healthz", "/healthz", "/api/streams", "/v1/status", "/index.html",
                     "/app.js", "/../shares.json", "/api/share/", "/api/share/history?hours=12",
                     f"/api/shares/{made['id']}", f"/?token={made['token']}x/api/status"):
            status = self.get(path, made["token"])[0]
            self.assertEqual(status, 200 if path.startswith("/?") else 404, path)
        for method in ("POST", "PUT", "DELETE", "PATCH", "OPTIONS", "HEAD", "TRACE", "FOO"):
            self.assertEqual(self.get("/api/share", made["token"], method)[0], 404, method)
        for path, name in (("/", "index.html"), ("/share.js", "share.js"), ("/share.css", "share.css")):
            self.assertEqual(self.get(path)[:2], (200, (PAGE / name).read_bytes()))

    def test_nothing_is_logged_and_errors_say_nothing(self):
        made = self.create()
        self.source.fail = True
        with self.assertLogs("streamscope.share", "WARNING") as logs:
            status, body, _ = self.get("/api/share", made["token"])
        self.assertEqual(status, 503)
        self.assert_clean(body)
        self.assertNotIn("192.0.2.7", "".join(logs.output))
        self.assertNotIn(made["token"], "".join(logs.output))

    def test_rate_limit(self):
        self.server.limit = share.RateLimit(60, burst=3)
        self.assertEqual([self.get("/share.css")[0] for _ in range(5)], [200, 200, 200, 429, 429])
        self.server.limit = share.RateLimit(60, burst=20, size=2)
        limit = self.server.limit
        self.assertTrue(limit.allow("a", share.BAD_TOKEN_COST, now=0.0))
        self.assertTrue(limit.allow("a", share.BAD_TOKEN_COST, now=0.0))
        self.assertFalse(limit.allow("a", now=0.0))
        self.assertTrue(limit.allow("a", now=2.0))
        limit.allow("b", now=2.0)
        limit.allow("c", now=2.0)
        self.assertEqual(len(limit.buckets), 2)


class Limits(Public):
    """The findings of the security review of 2.5.0. (The tests of `Public` run again here; they are quick.)"""

    def port(self) -> int:
        return self.server.server_address[1]

    def status(self, data: bytes) -> bytes:
        return exchange(self.port(), data)[9:12]

    def test_request_line_and_headers_have_one_budget(self):
        made = self.create()
        start = b"GET /share.css HTTP/1.1\r\n"
        self.assertEqual(self.status(start + b"X: " + b"a" * 15000 + b"\r\n\r\n"), b"200")
        for data in (start + b"X: " + b"a" * 65000 + b"\r\n\r\n",
                     start + b"".join(b"X-%d: %s\r\n" % (i, b"a" * 1000) for i in range(20)) + b"\r\n",
                     b"GET /" + b"a" * 30000 + b" HTTP/1.1\r\n\r\n"):
            self.assertEqual(self.status(data), b"431", len(data))
        self.assertEqual(self.get("/api/share", made["token"])[0], 200)

    def test_unfinished_headers_are_cut_after_the_header_deadline(self):
        with mock.patch.object(share, "HEADER_DEADLINE_S", 1.0):
            self.assertLess(trickle(self.port(), b"GET / HTTP/1.1\r\nX: " + b"a" * 100), 3.0)

    def test_every_method_and_bad_lines_are_counted(self):
        for line in (b"POST /api/share HTTP/1.1", b"FOO / HTTP/1.1", b"nonsense", b"GET / HTTP/9.9"):
            self.server.limit = share.RateLimit(60, burst=2)
            answers = [self.status(line + b"\r\n\r\n") for _ in range(3)]
            self.assertEqual(answers, [b"404", b"404", b"429"], line)

    def test_parse_errors_are_404_and_not_logged(self):
        with self.assertNoLogs("streamscope.share", "WARNING"):
            for line in (b"GET http://[/x HTTP/1.1", b"GET //[ HTTP/1.1", b"GET /api/share", b"x"):
                self.assertEqual(self.status(line + b"\r\n\r\n"), b"404", line)

    def test_pictures_have_their_own_allowance(self):
        made = self.create(pictures=True)
        key = json.loads(self.get("/api/share", made["token"])[1])["channels"][0]["key"]
        self.server.limit = share.RateLimit(60, burst=1)
        self.assertEqual([self.get("/share.css")[0] for _ in range(2)], [200, 429])
        self.assertEqual(self.get(f"/api/share/channels/{key}/picture", made["token"])[0], 200)

    def test_x_forwarded_for_of_a_stranger_is_ignored(self):
        self.server.limit = share.RateLimit(60, burst=1)
        answers = [self.status(b"GET / HTTP/1.1\r\nX-Forwarded-For: 198.51.100.%d\r\n\r\n" % i) for i in range(2)]
        self.assertEqual(answers, [b"200", b"429"])

    def test_connections_per_address_are_capped(self):
        with mock.patch.object(share, "MAX_PER_ADDRESS", 2):
            self.assertEqual([self.server.verify_request(None, ("203.0.113.5", 1)) for _ in range(3)], [True, True, False])
            self.assertEqual([self.server.verify_request(None, (f"2001:db8::{i}", 1)) for i in range(3)], [True, True, False])
            self.assertTrue(self.server.verify_request(None, ("2001:db8:0:1::1", 1)))
        self.server.slots.clear()
        self.assertEqual(share.bucket_of("::ffff:192.0.2.1"), "192.0.2.1")

    def test_a_replaced_channel_is_not_on_an_old_link(self):
        self.source.items[0]["instance"] = "first"
        made = self.create(pictures=True)
        self.admin("POST", f"/api/shares/{made['id']}/reports", {"run_id": RUN_OK})
        self.assertEqual(len(json.loads(self.get("/api/share", made["token"])[1])["reports"]), 1)
        self.source.items[0]["instance"] = "second"
        self.server.viewer.status.items.clear()
        doc = json.loads(self.get("/api/share", made["token"])[1])
        self.assertEqual((doc["channels"], doc["reports"]), ([], []))
        self.assertEqual(self.get(f"/api/share/reports/{RUN_OK}", made["token"])[0], 404)
        self.assertEqual(json.loads(self.get("/api/share/history", made["token"])[1])["channels"], {})
        self.assertEqual(self.admin("GET", "/api/shares")[1]["shares"][0]["channels"], [])


class Proxied(Base):
    def test_the_proxy_names_the_client(self):
        server = share.PublicServer(("127.0.0.1", 0), self.store, self.source, static=PAGE, trusted_proxy="127.0.0.0/8")
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.limit = share.RateLimit(60, burst=1)

        def status(forwarded: str) -> bytes:
            return exchange(server.server_address[1], f"GET / HTTP/1.1\r\nX-Forwarded-For: {forwarded}\r\n\r\n".encode())[9:12]

        self.assertEqual([status("198.51.100.1"), status("198.51.100.2"), status("203.0.113.9, 198.51.100.1")],
                         [b"200", b"200", b"429"])
        with mock.patch.object(share, "MAX_PER_ADDRESS", 1):
            self.assertTrue(all(server.verify_request(None, ("127.0.0.1", 1)) for _ in range(3)))
        server.slots.clear()
        self.assertEqual(server.client_of("127.0.0.1", ["junk"]), "127.0.0.1")
        with self.assertRaises(ValueError):
            share.config({}, {"STREAMSCOPE_SHARE_TRUSTED_PROXY": "my-proxy"})


class Review(Base):
    def test_deleted_channels_leave_every_share(self):
        made = self.create(channels=["alpha-id", "beta-id"])
        self.admin("POST", f"/api/shares/{made['id']}/reports", {"run_id": RUN_MIXED})
        self.store.forget_removed({"alpha-id"})
        again = share.ShareStore(self.dir / "shares.json").get(made["id"])
        self.assertEqual((again["channels"], again["reports"]), (["alpha-id"], []))

    def test_an_expired_share_is_not_revived(self):
        made = self.create()
        self.store.change(made["id"], lambda s: {**s, "expires": time.time() - 1})
        with self.assertRaisesRegex(ValueError, "expired"):
            self.admin("PUT", f"/api/shares/{made['id']}", {"days": 5})
        self.assertEqual(self.admin("PUT", f"/api/shares/{made['id']}", {"name": "Old"})[0], 200)

    def test_a_broken_file_is_not_overwritten(self):
        (self.dir / "shares.json").write_text("{broken")
        with self.assertLogs("streamscope.share", "WARNING"):
            self.store = share.ShareStore(self.dir / "shares.json")
        with self.assertRaises(OSError):
            self.create()
        self.assertEqual((self.dir / "shares.json").read_text(), "{broken")

    def test_origin_of_a_change(self):
        for origin, host, listed, ok in (
                (None, "tv.example.org", "", True), ("https://tv.example.org", "tv.example.org:443", "", True),
                ("http://192.0.2.1:8098", "192.0.2.1:8098", "", True), ("http://evil.example", "tv.example.org", "", False),
                ("null", "tv.example.org", "", False), ("https://tv.example.org", "upstream:8098", "tv.example.org", True),
                ("http://evil.example", "evil.example", "tv.example.org", False)):
            self.assertEqual(share.origin_allowed(origin, host, listed), ok, (origin, host, listed))
        handler = Admin({"name": "x", "channels": ["alpha-id"]})
        handler.headers["Origin"], handler.headers["Host"] = "http://evil.example", "tv.example.org"
        for method, path in (("POST", "/api/shares"), ("PUT", "/api/shares/x"), ("DELETE", "/api/shares/x")):
            share.serve(handler, self.store, self.source, self.cfg, method, path)
            self.assertEqual(handler.answer[0], 403)
        self.assertEqual(self.store.all(), [])


@unittest.skipUnless(shutil.which("openssl"), "openssl makes the test certificate")
class Https(Base):
    def test_a_trickled_handshake_is_cut_at_the_header_deadline(self):
        import subprocess
        cert, key = str(self.dir / "c.pem"), str(self.dir / "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        with mock.patch.object(share, "HEADER_DEADLINE_S", 1.0):
            server = share.PublicServer(("127.0.0.1", 0), self.store, self.source, tls_cert=cert, tls_key=key, static=PAGE)
            threading.Thread(target=server.serve_forever, daemon=True).start()
            self.addCleanup(server.server_close)
            self.addCleanup(server.shutdown)
            self.assertLess(trickle(server.server_address[1], b"\x16\x03\x01\x02\x00\x01\x00\x01\xfc\x03\x03" + b"\0" * 40), 3.0)

    def test_tls(self):
        import ssl
        import subprocess
        cert, key = str(self.dir / "c.pem"), str(self.dir / "k.pem")
        subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes", "-days", "1", "-subj", "/CN=localhost",
                        "-keyout", key, "-out", cert], check=True, capture_output=True)
        server = share.PublicServer(("127.0.0.1", 0), self.store, self.source, tls_cert=cert, tls_key=key, static=PAGE)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        connection = http.client.HTTPSConnection("127.0.0.1", server.server_address[1], timeout=10,
                                                 context=ssl._create_unverified_context())
        connection.request("GET", "/")
        response = connection.getresponse()
        self.assertEqual(response.status, 200)
        self.assertIn("max-age", response.headers["Strict-Transport-Security"])
        connection.close()


if __name__ == "__main__":
    unittest.main()
