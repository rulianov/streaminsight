"""The cycle 10 mock webhook (tests/cycle10/mock-webhook/server.py) and the gate evaluators of lib10.py, offline."""
from __future__ import annotations

import contextlib
import importlib.util
import io
import json
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

HERE = Path(__file__).resolve().parent


def load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


mock = load("c10_mock", HERE / "mock-webhook" / "server.py")
lib = load("c10_lib10", HERE / "lib10.py")


class MockTests(unittest.TestCase):
    def setUp(self):
        mock.REQUESTS.clear()
        mock.SCRIPT.clear()
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), mock.Handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.httpd.server_port}"
        self.addCleanup(lambda: (self.httpd.shutdown(), self.httpd.server_close()))

    def post(self, path, body, timeout=5):
        req = urllib.request.Request(self.url + path, body if isinstance(body, bytes) else json.dumps(body).encode(), {"Content-Type": "application/json"}, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                return r.status, r.read(), dict(r.headers)
        except urllib.error.HTTPError as e:
            return e.code, e.read(), dict(e.headers)

    def requests(self, after=0):
        return json.load(urllib.request.urlopen(f"{self.url}/_requests?after={after}"))["items"]

    def test_records_raw_body_path_query_and_serves_them(self):
        raw = b'{"text": "caf\\u00e9", "a":1}'
        status, body, _ = self.post("/services/T/B/X?sig=1", raw)
        self.assertEqual((status, json.loads(body)), (200, {"ok": True}))
        r = self.requests()[0]
        self.assertEqual((r["method"], r["path"], r["query"], r["body"]), ("POST", "/services/T/B/X", "sig=1", raw.decode()))
        self.assertEqual(r["headers"]["content-type"], "application/json")
        self.assertEqual(self.requests(after=r["seq"]), [])

    def test_script_5xx_429_and_default(self):
        self.post("/_script", {"replies": [{"status": 500}, {"status": 429, "retry_after": 3}, {"status": 200}]})
        self.assertEqual(self.post("/x", {})[0], 500)
        status, body, headers = self.post("/x", {})
        self.assertEqual((status, headers.get("Retry-After")), (429, "3"))
        self.assertEqual(self.post("/x", {})[0], 200)
        self.assertEqual(self.post("/x", {})[0], 200)                       # script used up: the default reply

    def test_path_prefix_and_reset(self):
        self.post("/_script", {"replies": [{"status": 500}], "path_prefix": "/bot"})
        self.assertEqual(self.post("/services/x", {})[0], 200)               # not matching: untouched script
        self.assertEqual(self.post("/bot1:x/sendMessage", {})[0], 500)
        self.post("/_reset", {})
        self.assertEqual(self.requests(), [])

    def test_hang_and_close(self):
        self.post("/_script", {"replies": [{"hang": 0.3}, {"close": True}]})
        t = time.time()
        self.assertEqual(self.post("/x", {})[0], 200)
        self.assertGreaterEqual(time.time() - t, 0.3)
        with self.assertRaises(Exception):
            self.post("/x", {})


class LedgerTests(unittest.TestCase):
    """lib10.check_ledger on synthetic mock/database data: it must pass a clean run and catch a duplicate, a loss and a wrong key."""

    def card(self, lines, header=None):
        head = header or lines[0]
        text = f"*{head}*" + "".join("\n" + line for line in (lines[1:] if header is None else lines))
        return json.dumps({"text": head, "attachments": [{"color": "#c33d32", "blocks": [{"type": "section", "text": {"type": "mrkdwn", "text": text}}]}]})

    def run_check(self, bodies, delivered_keys, expected_keys, states=None):
        lib.PASSED = lib.FAILED = 0
        ledger = Path(tempfile.mkdtemp()) / "test-ledger.json"
        ledger.write_text(json.dumps([{"key": k, "subject": f"c10-{i:02d}", "ts": 0} for i, k in enumerate(expected_keys, 1)]))
        reqs = [{"path": "/services/T/B/X", "body": b, "method": "POST", "received_at": 0} for b in bodies]
        d = [{"kind": "notify", "state": (states or ["sent"] * len(delivered_keys))[i], "item_keys": [k]} for i, k in enumerate(delivered_keys)]
        lib.mock_requests = lambda after=0: reqs
        lib.deliveries = lambda: d
        with contextlib.redirect_stdout(io.StringIO()):
            lib.check_ledger(str(ledger), len(expected_keys))
        return lib.FAILED

    def test_clean_single_cards_and_a_group(self):
        bodies = [self.card(["🔴 c10-01 — Continuity errors", "x"]), self.card(["🔴 c10-02 — Continuity errors", "x"]),
                  self.card(["🔴 c10-03 — Continuity errors", "🔴 c10-04 — Continuity errors"], header="🔴 2 notifications · 2 sources")]
        self.assertEqual(self.run_check(bodies, ["k1", "k2", "k3", "k4"], ["k1", "k2", "k3", "k4"]), 0)

    def test_duplicate_loss_and_key_mismatch_are_caught(self):
        one = self.card(["🔴 c10-01 — Continuity errors", "x"])
        two = self.card(["🔴 c10-02 — Continuity errors", "x"])
        self.assertGreater(self.run_check([one, one, two], ["k1", "k2"], ["k1", "k2"]), 0)        # duplicate body
        self.assertGreater(self.run_check([one], ["k1"], ["k1", "k2"]), 0)                       # a lost alarm
        self.assertGreater(self.run_check([one, two], ["k1", "kX"], ["k1", "k2"]), 0)            # wrong ledger key
        self.assertGreater(self.run_check([one, two], ["k1", "k2"], ["k1", "k2"], ["sent", "dead"]), 0)

    def test_card_lines(self):
        n, lines = lib.card_lines(json.loads(self.card(["🔴 c10-01 — Continuity errors", "x"])))
        self.assertEqual((n, lines), (1, ["c10-01 — Continuity errors"]))
        n, lines = lib.card_lines(json.loads(self.card(["🟠 a — t", "🔴 b — t", "+3 more"], header="🔴 11 notifications · 11 sources")))
        self.assertEqual((n, lines), (11, ["a — t", "b — t"]))

    def test_recorded_envelope_equals_alarm_service(self):
        """lib10.recorded_env must produce the bytes of alarm-service's recorded_event (store.py:91), or the gates would test a different contract."""
        sys.path.insert(0, str(HERE.parents[1] / "services" / "alarm-service" / "src"))
        try:
            from alarm_service.store import recorded_event
        except Exception as exc:                                                # noqa: BLE001
            self.skipTest(f"alarm_service not importable: {exc}")
        row = {"id": 9_000_000_000_001, "ts": 1700000000.123456, "stream_id": "c10-kill-01", "priority": 1, "code": "CC_error", "message": "c10 synthetic", "pid": 256, "value": None}
        subject, msg_id, payload = recorded_event(row, "legacy", "alarm-service@c10-synthetic")
        mine_id, mine = lib.recorded_env(row["id"], row["ts"], row["stream_id"])
        self.assertEqual((msg_id, payload), (mine_id, mine))


if __name__ == "__main__":
    unittest.main()
