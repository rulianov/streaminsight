"""share-service: the cluster source against a fake of the owning services, the management port, and the chart."""
from __future__ import annotations

import http.client
import json
import shutil
import subprocess
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from streamscope import share

from share_service.admin import admin_server
from share_service.config import Config
from share_service.upstream import ClusterSource

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "deploy" / "share-service"
RUN = "a" * 16
REPORT = {"meta": {"name": "Weekly", "period": {"label": "Week 1", "zone": "UTC"}}, "inputs": [{"id": "alpha"}],
          "onepage": {"headline": "All fine.", "target_pct": 99.9, "rows": [], "more": 0, "notes": []}}


class Owners(BaseHTTPRequestHandler):
    """health-service, metrics-service, probe-gateway and report-service in one."""
    asked: list[str] = []

    def log_message(self, fmt: str, *args: object) -> None:
        pass

    def do_GET(self) -> None:
        self.asked.append(self.path)
        status, mime, body = 200, "application/json", None
        if self.path == "/api/status?lite=1":
            body = {"streams": [{"id": "alpha", "name": "Alpha TV", "channel": {"state": "ok", "sentence": "Fine"}}]}
        elif self.path.startswith("/api/channels/history?"):
            body = {"v": 1, "hours": 24, "since": 0, "until": 1, "channels": {}}
        elif self.path == "/api/streams/alpha/thumbnail":
            mime, body = "image/jpeg", b"\xff\xd8x"
        elif self.path == "/api/streams/beta/thumbnail":
            status, body = 202, {"eligible": True}
        elif self.path == f"/api/reports/runs/{RUN}?report=1":
            body = {"id": RUN, "report": REPORT}
        else:
            status, body = 404, {"error": "not found"}
        raw = body if isinstance(body, bytes) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)


def serve(test: unittest.TestCase, server: ThreadingHTTPServer) -> int:
    threading.Thread(target=server.serve_forever, daemon=True).start()
    test.addCleanup(server.server_close)
    test.addCleanup(server.shutdown)
    return server.server_address[1]


class Service(unittest.TestCase):
    def setUp(self) -> None:
        self.dir = Path(tempfile.mkdtemp(prefix="si-share-svc-"))
        self.addCleanup(shutil.rmtree, self.dir, True)
        base = f"http://127.0.0.1:{serve(self, ThreadingHTTPServer(('127.0.0.1', 0), Owners))}"
        self.env = {"SHARE_BIND": "127.0.0.1", "SHARE_DATA_DIR": str(self.dir), "SHARE_STATUS_URL": base,
                    "SHARE_HISTORY_URL": base, "SHARE_PICTURES_URL": base, "SHARE_REPORTS_URL": base,
                    "SHARE_PUBLIC_URL": "https://status.example.org"}
        cfg = Config.from_env(self.env)
        self.source = ClusterSource(cfg)
        self.store = share.ShareStore(cfg.data_dir / "shares.json")
        self.port = serve(self, admin_server(Config.from_env({**self.env, "SHARE_ADMIN_PORT": "0"}), self.store, self.source))

    def call(self, method: str, path: str, body: object = None) -> tuple[int, dict]:
        connection = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            connection.request(method, path, None if body is None else json.dumps(body),
                               {} if body is None else {"Content-Type": "application/json"})
            response = connection.getresponse()
            raw = response.read()
            return response.status, json.loads(raw) if raw else {}
        finally:
            connection.close()

    def test_source(self) -> None:
        self.assertEqual(self.source.channels()[0]["name"], "Alpha TV")
        self.assertEqual(self.source.history(24, ["alpha", "beta"])["v"], 1)
        self.assertIn("/api/channels/history?hours=24&ids=alpha%2Cbeta", Owners.asked)
        self.assertEqual(self.source.picture("alpha"), b"\xff\xd8x")
        self.assertIsNone(self.source.picture("beta"))
        self.assertIsNone(self.source.picture("gone"))
        self.assertEqual(self.source.report(RUN), REPORT)
        with self.assertRaises(share.NotFound):
            self.source.report("b" * 16)

    def test_management_port(self) -> None:
        status, made = self.call("POST", "/api/shares", {"name": "Customer", "channels": ["alpha"]})
        self.assertEqual(status, 201, made)
        self.assertTrue(made["link"].startswith("https://status.example.org/#"))
        self.assertEqual(self.call("POST", f"/api/shares/{made['id']}/reports", {"run_id": RUN})[0], 201)
        self.assertEqual(self.call("GET", "/api/shares")[1]["shares"][0]["name"], "Customer")
        self.assertEqual(self.call("POST", "/api/shares", {"name": "x", "channels": ["nobody"]})[0], 400)
        for path in ("/", "/share.js", "/api/share", "/api/status", "/api/streams"):
            self.assertEqual(self.call("GET", path)[0], 404, path)
        self.assertEqual(self.call("GET", "/healthz")[0], 200)
        self.assertEqual(self.call("GET", "/readyz")[0], 200)
        self.assertEqual(self.call("DELETE", f"/api/shares/{made['id']}")[0], 200)

    def test_an_unreachable_service_is_503_without_its_address(self) -> None:
        port = serve(self, admin_server(Config.from_env({**self.env, "SHARE_ADMIN_PORT": "0"}), self.store,
                                        ClusterSource(Config.from_env({**self.env, "SHARE_STATUS_URL": "http://127.0.0.1:1"}))))
        self.port = port
        status, answer = self.call("POST", "/api/shares", {"name": "x", "channels": ["alpha"]})
        self.assertEqual(status, 503)
        self.assertNotIn("127.0.0.1", json.dumps(answer))

    def test_config_refuses_half_a_tls_setting(self) -> None:
        for extra in ({"SHARE_TLS_CERT": "/x"}, {"SHARE_PUBLIC_URL": "ftp://x"}, {"SHARE_ADMIN_PORT": "8080"}):
            with self.subTest(extra=extra), self.assertRaises(SystemExit):
                Config.from_env({**self.env, **extra})


@unittest.skipUnless(shutil.which("helm") and CHART.is_dir(), "helm renders the chart")
class Chart(unittest.TestCase):
    def render(self, *sets: str) -> list[str]:
        out = subprocess.run(["helm", "template", "share-service", str(CHART), "--set", "image.repository=x", "--set",
                              "image.tag=1", *[a for s in sets for a in ("--set", s)]], check=True, capture_output=True,
                             text=True).stdout
        return [doc for doc in out.split("\n---") if "kind:" in doc]

    def test_nothing_is_attached_to_a_gateway_by_default(self) -> None:
        docs = self.render()
        self.assertFalse([d for d in docs if "kind: HTTPRoute" in d or "kind: Ingress" in d])
        services = [d for d in docs if "kind: Service\n" in d]
        self.assertEqual(len(services), 2)
        self.assertTrue(all("type: ClusterIP" in d for d in services))

    def test_the_route_reaches_only_the_management_service(self) -> None:
        route = [d for d in self.render("management.route.enabled=true") if "kind: HTTPRoute" in d]
        self.assertEqual(len(route), 1)
        self.assertIn("value: /api/shares", route[0])
        self.assertIn("name: share-service-admin", route[0].split("backendRefs:")[1])
        self.assertEqual(route[0].count("path:"), 1)


if __name__ == "__main__":
    unittest.main()
