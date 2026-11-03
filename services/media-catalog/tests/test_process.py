"""The real process: `migrate`, `api`, readiness, and the SIGTERM drain (a running PATCH finishes, then the process exits 0)."""
from __future__ import annotations

import base64
import http.client
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
import unittest
import uuid
from pathlib import Path

from media_catalog.config import Config

from .helpers import PgCase, pg_url, wait_for


class ConfigTest(unittest.TestCase):
    def test_defaults_match_the_design(self):
        c = Config.from_env({})
        self.assertEqual((c.capture_dir, c.upload_dir, c.staging_dir), ("/var/lib/streamscope/captures", "/var/lib/streamscope/uploads",
                                                                          "/var/lib/streamscope/.staging"))
        self.assertEqual((c.max_upload_bytes, c.import_interval_s, c.upload_expiry_s, c.lease_s, c.drain_s),
                         (53687091200, 10.0, 86400.0, 15.0, 280.0))
        self.assertEqual((c.media_dirs, c.inuse_urls, c.upload_write_mbps), ((), (), 0.0))
        self.assertEqual(c.legacy_url, "http://legacy-core.streaminsight-ingest.svc.cluster.local")
        self.assertEqual(c.analyze_url, "http://traefik.kube-system.svc.cluster.local/api/analyze")

    def test_overrides_and_validation(self):
        c = Config.from_env({"CAT_MEDIA_MOUNT": "/m", "CAT_MEDIA_DIRS": '["/x","/y"]', "CAT_INUSE_URLS": '["http://a/"]',
                             "CAT_ANALYZE_URL": "", "CAT_LEGACY_URL": "http://l/"})
        self.assertEqual((c.capture_dir, c.media_dirs, c.inuse_urls, c.analyze_url, c.legacy_url),
                         ("/m/captures", ("/x", "/y"), ("http://a",), "", "http://l"))
        with self.assertRaises(ValueError):
            Config.from_env({"CAT_MEDIA_DIRS": '"x"'})
        with self.assertRaises(ValueError):
            Config.from_env({"CAT_DB_SCHEMA": "a;b"})


class ProcessTest(PgCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="cat-proc-")).resolve()
        self.schema = "proc_" + uuid.uuid4().hex[:8]
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        self.port = sock.getsockname()[1]
        sock.close()
        mount = self.tmp / "media"
        for sub in ("captures", "uploads", ".staging"):
            (mount / sub).mkdir(parents=True)
        self.env = {**os.environ, "CAT_DB_URL": pg_url(), "CAT_DB_SCHEMA": self.schema, "CAT_MEDIA_MOUNT": str(mount),
                    "CAT_HTTP_PORT": str(self.port), "CAT_LEGACY_URL": "", "CAT_ANALYZE_URL": "", "CAT_DRAIN_S": "20",
                    "CAT_AUTO_MIGRATE": "", "POD_NAME": "proc-pod", "PYTHONUNBUFFERED": "1"}
        self.proc = None

    def tearDown(self):
        if self.proc and self.proc.poll() is None:
            self.proc.kill()
            self.proc.wait()
        import psycopg
        with psycopg.connect(pg_url(), autocommit=True) as conn:
            conn.execute(f'DROP SCHEMA IF EXISTS "{self.schema}" CASCADE')
        shutil.rmtree(self.tmp, ignore_errors=True)

    def run_module(self, *args):
        return subprocess.run([sys.executable, "-m", "media_catalog", *args], env=self.env, capture_output=True, text=True, timeout=60)

    def get(self, path):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=5)
        conn.request("GET", path)
        resp = conn.getresponse()
        body = resp.read()
        conn.close()
        return resp.status, body

    def test_migrate_then_serve_then_drain_on_sigterm(self):
        out = self.run_module("migrate")
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertIn('"event": "migrate.done"', out.stdout)
        self.assertEqual(self.run_module("migrate").returncode, 0)             # idempotent
        self.assertEqual(self.run_module("bogus").returncode, 2)
        self.proc = subprocess.Popen([sys.executable, "-m", "media_catalog", "api"], env=self.env, stdout=subprocess.PIPE, text=True)
        self.assertTrue(wait_for(lambda: self._up(), timeout=20))
        self.assertEqual(self.get("/readyz")[0], 200)
        self.assertEqual(json.loads(self.get("/api/files")[1]), {"roots": [str(self.tmp / "media" / "captures"), str(self.tmp / "media" / "uploads")], "files": []})
        # a tus PATCH that is still running when SIGTERM arrives completes; the process exits 0 afterwards
        md = "filename " + base64.b64encode(b"drain.ts").decode()
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        conn.request("POST", "/v1/uploads", headers={"Tus-Resumable": "1.0.0", "Upload-Length": "376", "Upload-Metadata": md})
        resp = conn.getresponse()
        resp.read()
        location = resp.getheader("Location")
        s = socket.create_connection(("127.0.0.1", self.port), timeout=10)
        s.sendall((f"PATCH {location} HTTP/1.1\r\nHost: x\r\nTus-Resumable: 1.0.0\r\nContent-Type: application/offset+octet-stream\r\n"
                   "Upload-Offset: 0\r\nContent-Length: 376\r\n\r\n").encode() + b"\x47" * 100)
        time.sleep(0.5)
        self.proc.send_signal(signal.SIGTERM)
        time.sleep(0.5)
        self.assertIsNone(self.proc.poll(), "the process must wait for the running transfer")
        with self.assertRaises(OSError):                                       # no new connections once draining
            c = socket.create_connection(("127.0.0.1", self.port), timeout=2)
            c.sendall(b"GET /healthz HTTP/1.1\r\nHost: x\r\n\r\n")
            if not c.recv(100):
                raise ConnectionResetError
        s.sendall(b"\x47" * 276)
        data = s.recv(4096).decode()
        s.close()
        self.assertIn("204", data.split("\r\n")[0])
        self.assertIn("Upload-Offset: 376", data)
        self.assertEqual(self.proc.wait(timeout=20), 0)
        self.assertEqual((self.tmp / "media" / "uploads" / "drain.ts").read_bytes(), b"\x47" * 376)

    def _up(self):
        try:
            return self.get("/healthz")[0] == 200
        except OSError:
            return False

    def test_not_ready_without_database(self):
        self.assertEqual(self.run_module("migrate").returncode, 0)
        self.env["CAT_DB_URL"] = "postgresql://127.0.0.1:1/x"                 # nothing listens there
        self.proc = subprocess.Popen([sys.executable, "-m", "media_catalog", "api"], env=self.env, stdout=subprocess.PIPE, text=True)
        self.assertTrue(wait_for(lambda: self._up(), timeout=20))
        status, body = self.get("/readyz")
        self.assertEqual((status, json.loads(body).get("error")), (503, "database unavailable"), body)
        status, body = self.get("/api/files")                                  # the listing needs the metadata rows
        self.assertEqual((status, json.loads(body)), (503, {"error": "database unavailable"}))
        self.assertEqual(self.get("/healthz")[0], 200)                         # liveness does not depend on the database
