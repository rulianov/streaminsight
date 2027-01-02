"""Test an input (2.3.0 package 3A): what is accepted, what is heard, the limits and the routes of the single application."""
from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace

from streamscope import app, input_test as it

from .senders import FFMPEG, SRT_TOOL, SrtSender, UdpSender, free_port, make_ts

CONTRACT = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "input_test.json").read_text())
SECRET = "very-secret-passphrase"


def request(url: str, **more: object) -> dict:
    return it.parse_request({"url": url, **more})


class RequestTest(unittest.TestCase):
    def test_the_contract_request_is_accepted(self) -> None:
        self.assertEqual(it.parse_request(CONTRACT["request"]), CONTRACT["request"])
        self.assertEqual(set(it.result()), set(CONTRACT["good"]))

    def test_only_the_input_schemes(self) -> None:
        for url in ("file:///etc/passwd", "http://192.0.2.1/", "https://example.org/a.ts", "tcp://192.0.2.1:80", "/etc/passwd",
                    "concat:udp://192.0.2.1:1", "crypto+http://x", "-i", "", None, 5, ["udp://192.0.2.1:1"]):
            with self.subTest(url=url), self.assertRaises(ValueError) as caught:
                it.parse_request({"url": url})
            self.assertEqual(str(caught.exception), CONTRACT["refused_400"]["error"])

    def test_refusals(self) -> None:
        for body in ([], {"url": "udp://192.0.2.1:5000", "id": "a"}, {"url": "udp://192.0.2.1"}, {"url": "udp://:5000"},
                     {"url": "udp://192.0.2.1:5000 -x"}, {"url": "udp://192.0.2.1:5000", "interface": "a b"},
                     {"url": "udp://192.0.2.1:5000", "passphrase": SECRET},
                     {"url": "srt://192.0.2.1:5000", "passphrase": "short"},
                     {"url": "srt://192.0.2.1:5000", "srt_latency_ms": "1"}):
            with self.subTest(body=body), self.assertRaises(ValueError) as caught:
                it.parse_request(body)
            self.assertNotIn(SECRET, str(caught.exception))

    def test_link_settings_leave_the_url(self) -> None:
        got = request(f"srt://192.0.2.1:9000?mode=caller&passphrase={SECRET}&pbkeylen=16")
        self.assertEqual((got["url"], got["passphrase"], got["encryption_bits"]), ("srt://192.0.2.1:9000", SECRET, 128))

    def test_port_of_a_running_input(self) -> None:
        running = [{"url": "udp://127.0.0.1:5000"}, {"url": "udp://239.0.0.1:6000"}, {"url": "srt://192.0.2.1:7000"},
                   {"url": "udp://127.0.0.1:5001", "enabled": False}]
        used = lambda url, **more: it.port_in_use(request(url, **more), running)
        self.assertTrue(used("udp://127.0.0.1:5000"))
        self.assertTrue(used("udp://239.0.0.9:5000"))            # a group on the port of a unicast input
        self.assertTrue(used("udp://127.0.0.1:6000"))
        self.assertTrue(used("srt://:5000", link_mode="listener"))
        self.assertFalse(used("udp://239.0.0.1:6000"))           # two members of a group both receive
        self.assertFalse(used("srt://192.0.2.1:5000"))           # a caller binds no port of its own
        self.assertFalse(used("udp://127.0.0.1:5001"))           # that input is off


class LimitTest(unittest.TestCase):
    def wait(self, tests: it.LocalTests, key: str) -> dict:
        for _ in range(500):
            status, body = tests.get(key)
            if body["state"] != "running":
                return body
            time.sleep(0.01)
        self.fail("still running")

    def test_two_at_a_time(self) -> None:
        release = threading.Event()
        self.addCleanup(release.set)
        tests = it.LocalTests(lambda r: release.wait(5) and it.result())
        asked = request("udp://127.0.0.1:5000")
        first, second, third = (tests.start(asked) for _ in range(3))
        self.assertEqual((first[0], second[0]), (202, 202))
        self.assertEqual(third, (429, CONTRACT["busy_429"]))
        self.assertEqual(tests.get(first[1]["id"]), (200, CONTRACT["running"]))
        release.set()
        self.assertEqual(self.wait(tests, first[1]["id"])["state"], "done")
        self.wait(tests, second[1]["id"])
        self.assertEqual(tests.start(asked)[0], 202)
        self.assertEqual(tests.get("nope"), (404, CONTRACT["unknown_404"]))

    def test_a_failing_runner_frees_the_slot(self) -> None:
        def boom(_: dict) -> dict:
            raise RuntimeError("x")

        tests = it.LocalTests(boom)
        hook, threading.excepthook = threading.excepthook, lambda args: None
        self.addCleanup(setattr, threading, "excepthook", hook)
        key = tests.start(request("udp://127.0.0.1:5000"))[1]["id"]
        self.assertEqual(self.wait(tests, key)["state"], "failed")

    def test_hard_limit_kills_the_process_and_its_children(self) -> None:
        with tempfile.TemporaryDirectory() as folder:
            pid_file = Path(folder) / "pid"
            script = ("import subprocess,sys,time\n"
                      "p=subprocess.Popen(['sleep','60'])\n"
                      f"open({str(pid_file)!r},'w').write(str(p.pid))\n"
                      "time.sleep(60)\n")
            answer = it.run_isolated({}, [sys.executable, "-c", script], limit=2)
            self.assertEqual((answer["state"], answer["error"]), ("failed", it.TOO_LONG))
            child = int(pid_file.read_text())
            for _ in range(100):
                try:
                    os.kill(child, 0)
                except ProcessLookupError:
                    return
                time.sleep(0.05)
            self.fail("the child of the test process is still running")

    def test_a_crashing_runner_process(self) -> None:
        self.assertEqual(it.run_isolated({}, [sys.executable, "-c", "raise SystemExit(1)"])["error"], it.NOT_RUN)


@unittest.skipUnless(FFMPEG and shutil.which("ffprobe"), "needs ffmpeg")
class ListenTest(unittest.TestCase):
    """The real receiver in its own process, against synthetic senders."""

    @classmethod
    def setUpClass(cls) -> None:
        cls.tmp = tempfile.TemporaryDirectory()
        cls.data = make_ts(Path(cls.tmp.name)).read_bytes()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.tmp.cleanup()

    def test_good_udp_stream(self) -> None:
        port = free_port()
        with UdpSender(port, self.data):
            answer = it.run_isolated(request(f"udp://127.0.0.1:{port}"))
        self.assertEqual((answer["state"], answer["receiving"], answer["error"]), ("done", True, ""), answer)
        self.assertEqual([(v["codec"], v["width"], v["height"]) for v in answer["video"]], [("MPEG-2", 320, 180)])
        self.assertEqual([(a["codec"], a["language"], a["channels"]) for a in answer["audio"]], [("AAC", "eng", 2)])
        self.assertTrue(1_500_000 < answer["bitrate_bps"] < 2_500_000, answer["bitrate_bps"])
        self.assertEqual(answer["psi_profile"], "atsc")         # 2.10.0: an SDT alone (FFmpeg) does not make it DVB
        self.assertEqual(answer["suggested"]["expected_bitrate_bps"], round(answer["bitrate_bps"], -5))

    def test_silent_address(self) -> None:
        answer = it.run_isolated(request(f"udp://127.0.0.1:{free_port()}"))
        self.assertEqual(answer, CONTRACT["silent"])

    def test_wrong_interface(self) -> None:
        answer = it.run_isolated(request("udp://239.255.0.9:5000", interface="nosuch0"))
        self.assertEqual(answer["state"], "failed")
        self.assertIn("interface", answer["error"])

    @unittest.skipUnless(SRT_TOOL, "needs srt-live-transmit")
    def test_encrypted_srt(self) -> None:
        with SrtSender(self.data, SECRET) as sender:
            good = it.run_isolated(request(f"srt://127.0.0.1:{sender.port}", passphrase=SECRET))
        self.assertTrue(good["receiving"], good)
        for passphrase in ("another-passphrase", ""):
            with self.subTest(passphrase=bool(passphrase)), SrtSender(self.data, SECRET) as sender:
                bad = it.run_isolated(request(f"srt://127.0.0.1:{sender.port}", passphrase=passphrase))
                self.assertEqual((bad["state"], bad["receiving"]), ("failed", False), bad)
                self.assertNotIn(SECRET, json.dumps(bad))
                self.assertNotIn("another-passphrase", json.dumps(bad))


class RouteTest(unittest.TestCase):
    def setUp(self) -> None:
        manager = SimpleNamespace(settings={"streams": [{"id": "a", "url": "udp://127.0.0.1:5999"}]})
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"
        self.addCleanup(self.server.server_close)
        self.addCleanup(self.server.shutdown)
        saved = it.LOCAL.runner, dict(it.LOCAL.tests)
        it.LOCAL.runner = lambda r: it.result(receiving=True)
        it.LOCAL.tests.clear()
        self.addCleanup(lambda: (setattr(it.LOCAL, "runner", saved[0]), it.LOCAL.tests.update(saved[1])))

    def call(self, method: str, path: str, body: object = None, ctype: str = "application/json") -> tuple[int, dict]:
        data = body if isinstance(body, bytes) else None if body is None else json.dumps(body).encode()
        asked = urllib.request.Request(self.url + path, data=data, method=method, headers={"Content-Type": ctype} if data else {})
        try:
            with urllib.request.urlopen(asked, timeout=5) as response:
                return response.status, json.loads(response.read() or b"{}")
        except urllib.error.HTTPError as exc:
            return exc.code, json.loads(exc.read() or b"{}")

    def test_start_and_read(self) -> None:
        status, body = self.call("POST", it.PATH, {"url": "udp://127.0.0.1:5000"})
        self.assertEqual(status, 202, body)
        for _ in range(100):
            status, answer = self.call("GET", f"{it.PATH}/{body['id']}")
            if answer["state"] != "running":
                break
            time.sleep(0.02)
        self.assertEqual((status, answer["receiving"]), (200, True))

    def test_refusals(self) -> None:
        good = {"url": "udp://127.0.0.1:5000"}
        self.assertEqual(self.call("POST", it.PATH, {"url": "file:///x"}), (400, CONTRACT["refused_400"]))
        self.assertEqual(self.call("POST", it.PATH, good, "text/plain")[0], 400)
        self.assertEqual(self.call("POST", it.PATH, b"{")[0], 400)
        self.assertEqual(self.call("POST", it.PATH, {**good, "passphrase": "x" * it.MAX_REQUEST})[0], 400)
        self.assertEqual(self.call("POST", it.PATH, {"url": "udp://127.0.0.1:5999"})[0], 400)
        self.assertEqual(self.call("GET", f"{it.PATH}/unknown"), (404, CONTRACT["unknown_404"]))
        self.assertEqual(self.call("DELETE", f"{it.PATH}/unknown")[0], 404)


if __name__ == "__main__":
    unittest.main()
