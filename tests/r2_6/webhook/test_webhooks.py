"""2.6.0, package 6A: outgoing webhooks. Receivers are local test servers only."""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import stat
import tempfile
import threading
import time
import unittest
from http.client import HTTPConnection
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from unittest import mock

from streamscope import webhooks
from streamscope.app import ExtApiHandler
from streamscope.notify import Notifier

FIXTURE = json.loads((Path(__file__).parents[1] / "fixtures" / "webhooks.json").read_text())
SECRET = "example-signing-secret-1234"


def nothing_refused(_address: str) -> bool:
    return False


def local_post(url: str, body: bytes, headers: dict[str, str]) -> str:
    return webhooks.post(url, body, headers, refused=nothing_refused, timeout=2.0, deadline=3.0)


class Receiver:
    """A local receiver; `answers` are used first, then 204."""

    def __init__(self, port: int = 0) -> None:
        self.got: list[tuple[str, dict[str, str], bytes]] = []
        self.answers: list[int] = []
        self.delay = 0.0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                outer.got.append((self.path, dict(self.headers), body))
                time.sleep(outer.delay)
                status = outer.answers.pop(0) if outer.answers else 204
                self.send_response(status)
                if 300 <= status < 400:
                    self.send_header("Location", "/elsewhere")
                self.send_header("Content-Length", "0")
                self.end_headers()

            def log_message(self, *args: Any) -> None:
                pass

        class Server(ThreadingHTTPServer):
            daemon_threads = True

            def handle_error(self, *args: Any) -> None:
                pass

        self.server = Server(("127.0.0.1", port), Handler)
        self.port = self.server.server_port
        self.url = f"http://127.0.0.1:{self.port}/hook/token-abcd"
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()

    def bodies(self) -> list[dict[str, Any]]:
        return [json.loads(b) for _, _, b in self.got]


def channel(state: str, now: float, sid: str = "one", since: float | None = None, cause: str = "NO_SIGNAL") -> dict[str, Any]:
    return {"id": sid, "name": "Channel " + sid, "enabled": True, "status": "running",
            "channel": {"state": state, "since": since, "cause": "" if state == "ok" else cause,
                        "sentence": "Picture and sound are arriving" if state == "ok" else "No signal", "recovering": False}}


def hook(url: str = "http://192.0.2.1/x", **extra: Any) -> dict[str, Any]:
    return {"id": "wh00000001", "name": "Test", "url": url, "secret": SECRET, "enabled": True, "inputs": [], "degraded": False,
            "delay_s": 10, **extra}


class Addresses(unittest.TestCase):
    def test_blocked(self):
        for address in ("127.0.0.1", "127.9.9.9", "::1", "0.0.0.0", "0.1.2.3", "::", "169.254.169.254", "fe80::1%en0", "224.0.0.1",
                        "255.255.255.255", "fd00:ec2::254", "::ffff:127.0.0.1", "::ffff:169.254.169.254", "64:ff9b::7f00:1",
                        "2002:7f00:1::", "::127.0.0.1", "nonsense"):
            self.assertTrue(webhooks.blocked(address), address)
        for address in ("10.1.2.3", "172.16.0.1", "192.168.1.1", "192.0.2.1", "fd12::1", "2001:db8::1"):
            self.assertFalse(webhooks.blocked(address), address)

    def test_saved_urls(self):
        for url in ("ftp://example.org/x", "file:///etc/passwd", "http://", "https://user:pw@example.org/", "http://localhost/",
                    "http://a.localhost./", "http://127.0.0.1/", "http://[::1]/", "http://169.254.1.1/", "http://example.org:99999/",
                    "http://exa mple.org/", "http://example.org/\r\nX: y", 7):
            with self.assertRaises(ValueError, msg=repr(url)):
                webhooks.check_url(url)
        for url in ("http://192.168.1.10:8080/a?b=c", "https://alarms.example.org/hook"):
            self.assertEqual(webhooks.check_url(url), url)

    def test_refused_at_send_time(self):
        receiver = Receiver()
        self.addCleanup(receiver.close)
        with self.assertRaisesRegex(webhooks.SendError, "cannot be used"):
            webhooks.post(f"http://127.0.0.1:{receiver.port}/", b"{}", {})
        with mock.patch("socket.getaddrinfo", return_value=[(2, 1, 6, "", ("127.0.0.1", receiver.port))]):
            with self.assertRaisesRegex(webhooks.SendError, "cannot be used"):     # a public name that points at this host
                webhooks.post(f"http://receiver.example.org:{receiver.port}/", b"{}", {})
        self.assertEqual(receiver.got, [])

    def test_redirects_are_not_followed(self):
        receiver = Receiver()
        self.addCleanup(receiver.close)
        receiver.answers = [302]
        with self.assertRaisesRegex(webhooks.SendError, "redirects"):
            local_post(receiver.url, b"{}", {})
        self.assertEqual(len(receiver.got), 1)

    def test_hint_never_holds_the_path(self):
        self.assertEqual(webhooks.address_hint("https://alarms.example.org/hooks/si-abcd"), "https://alarms.example.org/…abcd")
        self.assertEqual(webhooks.address_hint("http://192.0.2.10:8080"), "http://192.0.2.10:8080")


class Changes(unittest.TestCase):
    def setUp(self):
        self.now = 1000.0
        self.trackers: dict[str, Any] = {}
        self.muted: set[str] = set()

    def look(self, state: str, seconds: float = 0.0, hooks: list[dict[str, Any]] | None = None, **extra: Any) -> list[dict[str, Any]]:
        self.now += seconds
        self.trackers, events = webhooks.detect(hooks or [hook()], self.trackers, [channel(state, self.now, **extra)], self.now,
                                                lambda sid, now: sid in self.muted)
        return [json.loads(e["body"]) for e in events]

    def test_down_after_the_delay_and_back(self):
        self.assertEqual(self.look("down"), [])
        self.assertEqual(self.look("down", 9), [])
        (down,) = self.look("down", 1)
        self.assertEqual({k: down[k] for k in ("v", "channel", "state", "previous", "cause", "since")},
                         {"v": 1, "channel": {"id": "one", "name": "Channel one"}, "state": "down", "previous": "ok",
                          "cause": "NO_SIGNAL", "since": 1000.0})
        self.assertEqual(down["sentence"], "No signal.")
        self.assertEqual(self.look("down", 60), [])
        self.assertEqual(self.look("ok", 1), [])
        (up,) = self.look("ok", 5)
        self.assertEqual((up["state"], up["previous"], up["cause"]), ("ok", "down", ""))
        self.assertIn("Down for 71 s", up["sentence"])
        self.assertNotEqual(up["id"], down["id"])
        self.assertEqual(self.trackers, {})
        self.assertEqual(set(down), set(FIXTURE["message"]["body"]))

    def test_a_short_outage_and_degraded_are_quiet(self):
        self.look("down")
        self.assertEqual(self.look("ok", 5), [])
        self.assertEqual(self.look("down", 6), [])                  # the delay starts again
        self.look("ok", 1)
        self.assertEqual(self.look("degraded", 100), [])

    def test_degraded_when_asked_for(self):
        hooks = [hook(degraded=True, delay_s=0)]
        (first,) = self.look("degraded", hooks=hooks)
        (second,) = self.look("down", 1, hooks=hooks)
        self.look("degraded", 1, hooks=hooks)
        (third,) = self.look("degraded", 5, hooks=hooks)
        self.assertEqual([e["state"] for e in (first, second, third)], ["degraded", "down", "degraded"])

    def test_mute(self):
        hooks = [hook(delay_s=0)]
        self.muted.add("one")
        self.assertEqual(self.look("down", hooks=hooks), [])
        self.muted.clear()
        self.assertEqual(len(self.look("down", 1, hooks=hooks)), 1)      # still there afterwards: once
        self.muted.add("one")
        self.assertEqual(self.look("ok", 100, hooks=hooks), [])
        self.muted.clear()
        self.look("ok", 1, hooks=hooks)
        (up,) = self.look("ok", 5, hooks=hooks)                          # the receiver knows it was down: it learns the end
        self.assertEqual(up["state"], "ok")

    def test_no_data_keeps_what_was_reported_and_selection(self):
        hooks = [hook(delay_s=0)]
        self.look("down", hooks=hooks)
        self.assertEqual(self.look("not_monitored", 5, hooks=hooks), [])
        self.assertEqual(self.look("down", 5, hooks=hooks), [])
        self.assertEqual(self.look("down", 1, hooks=[hook(delay_s=0, inputs=["two"])]), [])
        self.assertEqual(self.trackers, {})


class Delivery(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.path = Path(self.dir.name) / "webhooks.json"
        self.now = 1000.0
        self.receiver = Receiver()
        self.addCleanup(lambda: self.receiver.close())
        self.streams = [channel("down", self.now)]

    def dispatch(self, store: webhooks.FileWebhooks | None = None) -> webhooks.Dispatch:
        d = webhooks.Dispatch(store or webhooks.FileWebhooks(self.path), lambda: self.streams, lambda s, n: False,
                              clock=lambda: self.now, threaded=False, transport=local_post)
        d.started = 0.0
        return d

    def test_signed_and_retried_with_one_id_across_restarts(self):
        store = webhooks.FileWebhooks(self.path)
        store.save_hook(hook(self.receiver.url, delay_s=0))
        self.receiver.answers = [500, 503]
        d = self.dispatch(store)
        d.tick()
        self.assertEqual((len(self.receiver.got), store.status("wh00000001")["queued"]), (1, 1))
        self.assertEqual(store.status("wh00000001")["last_error"], "HTTP 500")
        self.now += 2
        d.tick()                                                    # not due yet
        self.assertEqual(len(self.receiver.got), 1)
        d = self.dispatch()                                         # the sender restarts
        self.now += 5
        d.tick()
        port = self.receiver.port
        self.receiver.close()                                       # the receiver restarts
        got = list(self.receiver.got)
        self.now += 15
        d.tick()
        self.assertIn("connection failed", d.store.status("wh00000001")["last_error"])
        self.receiver = Receiver(port)
        self.now += 30
        d.tick()
        got += self.receiver.got
        self.assertEqual(len(got), 3)
        self.assertEqual(len({body for _, _, body in got}), 1)
        self.assertEqual(len({h["X-StreamInsight-Event"] for _, h, _ in got}), 1)
        path, headers, body = got[-1]
        self.assertEqual(path, "/hook/token-abcd")
        expected = hmac.new(SECRET.encode(), headers["X-StreamInsight-Timestamp"].encode() + b"." + body, hashlib.sha256).hexdigest()
        self.assertEqual(headers["X-StreamInsight-Signature"], "sha256=" + expected)
        self.assertEqual(json.loads(body)["id"], headers["X-StreamInsight-Event"])
        status = d.store.status("wh00000001")
        self.assertEqual((status["queued"], status["delivered"], status["last_error"]), (0, 1, ""))
        for name in ("webhooks.json", "webhooks-state.json"):
            self.assertEqual(stat.S_IMODE(os.stat(Path(self.dir.name) / name).st_mode), 0o600)

    def test_order_expiry_cap_and_disable(self):
        store = webhooks.FileWebhooks(self.path)
        store.save_hook(hook(self.receiver.url))
        events = [{"hook_id": "wh00000001", "id": str(n), "body": json.dumps({"n": n}), "created": self.now} for n in range(3)]
        store.commit({}, events)
        self.receiver.answers = [500]
        d = self.dispatch(store)
        d.pump()
        self.assertEqual(self.receiver.bodies(), [{"n": 0}])         # the later ones wait
        self.now += webhooks.EXPIRES_S + 1
        d.pump()
        self.assertEqual(store.status("wh00000001")["dropped"], 3)
        with mock.patch.object(webhooks, "MAX_QUEUE", 2):
            store.commit({}, events)
        self.assertEqual((store.head("wh00000001")["id"], store.status("wh00000001")["queued"]), ("1", 2))
        store.save_hook(hook(self.receiver.url, enabled=False))
        self.assertEqual(store.status("wh00000001")["queued"], 0)

    def test_a_slow_receiver_does_not_hold_the_loop_or_another_one(self):
        slow = Receiver()
        self.addCleanup(slow.close)
        slow.delay = 1.0
        store = webhooks.FileWebhooks(self.path)
        store.save_hook(hook(slow.url, delay_s=0))
        store.save_hook({**hook(self.receiver.url, delay_s=0), "id": "wh00000002"})
        d = self.dispatch(store)
        d.threaded = True
        began = time.monotonic()
        d.tick()
        while not self.receiver.got and time.monotonic() - began < 2:
            time.sleep(0.01)
        self.assertLess(time.monotonic() - began, 0.9)
        d.stop(3)
        self.assertEqual((len(slow.got), len(self.receiver.got)), (1, 1))

    def test_broken_file_is_left_alone(self):
        self.path.write_text("not json")
        store = webhooks.FileWebhooks(self.path)
        self.assertEqual(store.list_hooks(), [])
        with self.assertRaises(OSError):
            store.save_hook(hook())
        self.assertEqual(self.path.read_text(), "not json")


class Application(unittest.TestCase):
    """The API of the single application, with the Notifier that runs the loop."""

    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.addCleanup(self.dir.cleanup)
        self.receiver = Receiver()
        self.addCleanup(self.receiver.close)
        self.streams: list[dict[str, Any]] = []
        self.now = time.time()
        notifier = Notifier(Path(self.dir.name) / "notifications.json", lambda: self.streams, threaded=False, clock=lambda: self.now)
        notifier.webhooks.transport = local_post
        self.notifier = notifier
        manager = mock.Mock(notifier=notifier, settings={"access_log": False, "streams": [{"id": "one"}]})
        handler = type("Handler", (ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, args=(0.02,), daemon=True).start()
        self.addCleanup(lambda: (self.server.shutdown(), self.server.server_close()))
        webhooks._TESTS.clear()

    def request(self, method: str, path: str, body: Any = None, ctype: str = "application/json") -> tuple[int, Any]:
        conn = HTTPConnection("127.0.0.1", self.server.server_port, timeout=5)
        conn.request(method, path, None if body is None else json.dumps(body), {"Content-Type": ctype} if body is not None else {})
        response = conn.getresponse()
        out = response.status, json.loads(response.read())
        conn.close()
        return out

    def create(self) -> dict[str, Any]:
        # a loopback address is refused by the API, so the local receiver is put in place behind it
        status, made = self.request("POST", "/api/webhooks", FIXTURE["create"]["request"]["body"])
        self.assertEqual(status, 201, made)
        store = self.notifier.webhooks.store
        store.save_hook({**store.list_hooks()[0], "url": self.receiver.url, "delay_s": 0})
        return made

    def test_contract(self):
        status, empty = self.request("GET", "/api/webhooks")
        self.assertEqual((status, empty["webhooks"], empty["limits"]), (200, [], FIXTURE["list"]["response"]["limits"]))
        body = FIXTURE["create"]["request"]["body"]
        status, made = self.request("POST", "/api/webhooks", body)
        self.assertEqual(status, 201)
        self.assertEqual({**made, "id": FIXTURE["create"]["response"]["id"]}, FIXTURE["create"]["response"])
        path = "/api/webhooks/" + made["id"]
        status, changed = self.request("PUT", path, FIXTURE["update"]["request"]["body"])
        self.assertEqual((status, changed["delay_s"], changed["address"]), (200, 60, made["address"]))
        text = json.dumps(self.request("GET", "/api/webhooks")[1])
        for secret in (body["secret"], "hooks/si-abcd"):
            self.assertNotIn(secret, text)
        self.assertEqual(self.request("DELETE", path), (200, {"deleted": True}))
        self.assertEqual(self.request("DELETE", path), (404, {"error": "webhook not found"}))
        self.assertEqual(self.request("PUT", path, {})[0], 404)

    def test_refusals(self):
        body = FIXTURE["create"]["request"]["body"]
        for wrong in ({**body, "url": "http://127.0.0.1/x"}, {**body, "secret": "short"}, {**body, "name": ""}, {**body, "extra": 1},
                      {**body, "inputs": ["absent"]}, {**body, "delay_s": -1}, {**body, "enabled": "yes"}, []):
            self.assertEqual(self.request("POST", "/api/webhooks", wrong)[0], 400, wrong)
        self.assertEqual(self.request("POST", "/api/webhooks", body, "text/plain")[0], 400)
        self.assertEqual(self.notifier.webhooks.store.list_hooks(), [])

    def test_test_message_only_on_request(self):
        made = self.create()
        self.assertEqual(self.receiver.got, [])
        path = f"/api/webhooks/{made['id']}/test"
        self.assertEqual(self.request("GET", path)[0], 404)
        self.assertEqual(self.request("POST", path, {}, "text/plain")[0], 400)
        self.assertEqual(self.receiver.got, [])
        self.assertEqual(self.request("POST", path, {}), (200, {"ok": True, "detail": "HTTP 204"}))
        self.assertTrue(self.receiver.bodies()[0]["test"])
        self.receiver.answers = [500]
        self.assertEqual(self.request("POST", path, {}), (400, FIXTURE["test"]["failure"]["response"]))

    def test_the_notifier_runs_it_with_notifications_off_and_mute_applies(self):
        self.create()
        self.streams.append(channel("down", self.now))
        self.notifier.mutes.add_mute({"id": "m", "stream_id": "one", "start": self.now, "end": self.now + 60, "reason": ""}, self.now)
        d = self.notifier.webhooks
        d.started = 0.0
        d.tick()
        self.assertEqual(self.receiver.got, [])
        self.now += 61
        d.tick()
        self.assertEqual([b["state"] for b in self.receiver.bodies()], ["down"])


if __name__ == "__main__":
    unittest.main()
