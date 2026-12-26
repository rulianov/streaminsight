"""The single application with a share port: started as a process, managed on its own port, read on the second one."""
from __future__ import annotations

import http.client
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
SOURCE = ROOT / "src" / "streamscope"


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def application_routes() -> list[str]:
    """Every address written in the code of the application."""
    found = set()
    for path in [SOURCE / "app.py", SOURCE / "api_ext.py", *SOURCE.glob("*.py"), SOURCE / "reporting" / "api.py"]:
        found.update(re.findall(r"""["'](/(?:api|v1)/[A-Za-z0-9_./-]*[A-Za-z0-9_])["']""", path.read_text()))
    return sorted(found - {"/api/share", "/api/share/history"})


@unittest.skipUnless((ROOT / "services" / "web-ui" / "share").is_dir(), "not a repository checkout")
class Application(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.dir = Path(tempfile.mkdtemp(prefix="si-share-app-"))
        cls.port, cls.shared = free_port(), free_port()
        streams = [{"id": sid, "name": name, "url": f"udp://127.0.0.1:{free_port()}", "enabled": False}
                   for sid, name in (("alpha", "Alpha TV"), ("beta", "Beta TV"))]
        config = {"database": str(cls.dir / "db.sqlite"), "http_bind": "127.0.0.1", "http_port": cls.port,
                  "capture_dir": str(cls.dir / "captures"), "upload_dir": str(cls.dir / "uploads"),
                  "cache_dir": str(cls.dir / "cache"), "media_dirs": [], "streams": streams}
        (cls.dir / "config.json").write_text(json.dumps(config))
        env = {**os.environ, "STREAMSCOPE_SHARE_PORT": str(cls.shared), "STREAMSCOPE_SHARE_BIND": "127.0.0.1",
               "STREAMSCOPE_SHARE_RATE_PER_MINUTE": "1000000",          # the scan below is hundreds of requests
               "PYTHONPATH": str(ROOT / "src"), "PYTHONUNBUFFERED": "1"}
        cls.log = open(cls.dir / "log", "w+")
        cls.process = subprocess.Popen([sys.executable, "-c", "from streamscope.app import main; main()", "--config",
                                        str(cls.dir / "config.json")], env=env, stdout=cls.log, stderr=subprocess.STDOUT)
        deadline = time.time() + 60
        while True:
            try:
                cls.call(cls.port, "/api/healthz")
                cls.call(cls.shared, "/share.css")
                break
            except OSError:
                if time.time() > deadline or cls.process.poll() is not None:
                    cls.log.seek(0)
                    text = cls.log.read()
                    cls.tearDownClass()
                    raise AssertionError(f"the application did not start: {text[-2000:]}")
                time.sleep(0.2)

    @classmethod
    def tearDownClass(cls) -> None:
        cls.process.terminate()
        try:
            cls.process.wait(30)
        except subprocess.TimeoutExpired:
            cls.process.kill()
        cls.log.close()
        shutil.rmtree(cls.dir, ignore_errors=True)

    @staticmethod
    def call(port: int, path: str, method: str = "GET", body: object = None, token: str = "") -> tuple[int, bytes]:
        connection = http.client.HTTPConnection("127.0.0.1", port, timeout=30)
        try:
            headers = {"Authorization": f"Bearer {token}"} if token else {}
            if body is not None:
                headers["Content-Type"] = "application/json"
            connection.request(method, path, None if body is None else json.dumps(body), headers)
            response = connection.getresponse()
            return response.status, response.read()
        finally:
            connection.close()

    def test_share_publish_scan_and_revoke(self):
        status, body = self.call(self.port, "/api/shares", "POST",
                                 {"name": "Customer", "channels": ["alpha"], "pictures": True})
        self.assertEqual(status, 201, body)
        made = json.loads(body)
        token = made["token"]
        status, body = self.call(self.shared, "/api/share", token=token)
        self.assertEqual(status, 200, body)
        doc = json.loads(body)
        self.assertEqual([(c["name"], c["state"]) for c in doc["channels"]], [("Alpha TV", "not_monitored")])
        for text in (b"Beta", b"udp://", b"alpha\""):
            self.assertNotIn(text, body)
        self.assertEqual(self.call(self.shared, "/api/share/history", token=token)[0], 200)
        key = doc["channels"][0]["key"]
        self.assertIn(self.call(self.shared, f"/api/share/channels/{key}/picture", token=token)[0], (200, 204))

        runs = {}
        for name, ids in (("one", ["alpha"]), ("both", ["alpha", "beta"])):
            status, body = self.call(self.port, "/api/reports/export", "POST", {
                "definition": {"name": name, "scope": {"inputs": ids}, "range": {"preset": "yesterday"}}, "formats": ["csv"]})
            self.assertEqual(status, 202, body)
            runs[name] = json.loads(body)["run_id"]
        deadline = time.time() + 60
        while any(json.loads(self.call(self.port, f"/api/reports/runs/{r}")[1])["status"] in ("queued", "running")
                  for r in runs.values()):
            self.assertLess(time.time(), deadline)
            time.sleep(0.2)
        path = f"/api/shares/{made['id']}/reports"
        status, body = self.call(self.port, path, "POST", {"run_id": runs["both"]})
        self.assertEqual(status, 400, body)
        status, body = self.call(self.port, path, "POST", {"run_id": runs["one"]})
        self.assertEqual(status, 201, body)
        status, body = self.call(self.shared, f"/api/share/reports/{runs['one']}", token=token)
        self.assertEqual(status, 200, body)
        self.assertNotIn(b"Beta", body)

        routes = application_routes()
        self.assertGreater(len(routes), 50)
        concrete = ["/api/streams/alpha", "/api/streams/alpha/thumbnail", f"/api/reports/runs/{runs['one']}",
                    f"/api/shares/{made['id']}"]
        for route in routes + concrete:
            for method in ("GET", "POST", "DELETE"):
                self.assertEqual(self.call(self.shared, route, method, token=token)[0], 404, f"{method} {route}")

        # a deleted channel leaves the share, and a new one with its id does not come back
        self.assertEqual(self.call(self.port, "/api/streams/alpha", "DELETE")[0], 200)
        status, body = self.call(self.port, "/api/streams", "POST",
                                 {"id": "alpha", "name": "Another", "url": f"udp://127.0.0.1:{free_port()}", "enabled": False})
        self.assertIn(status, (200, 201), body)
        listed = json.loads(self.call(self.port, "/api/shares")[1])["shares"][0]
        self.assertEqual((listed["channels"], listed["reports"]), ([], []))
        self.assertEqual(self.call(self.port, f"/api/shares/{made['id']}", "DELETE")[0], 200)
        self.assertEqual(self.call(self.shared, "/api/share", token=token)[0], 404)
        self.log.seek(0)
        self.assertNotIn(token, self.log.read())


if __name__ == "__main__":
    unittest.main()
