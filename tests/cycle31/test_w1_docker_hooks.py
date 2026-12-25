"""Cycle 31 W1: the small additive changes for the Docker form (C1-C5), native behaviour unchanged."""
from __future__ import annotations

import json
import os
import shutil
import sqlite3
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from collections import namedtuple
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from streamscope import diskusage, health
from streamscope.app import GroupApiHandler
from streamscope.upload_servers import UploadServers

ROOT = Path(__file__).resolve().parents[2]
Part = namedtuple("Part", "mountpoint fstype")


class Healthz(unittest.TestCase):
    def serve(self, store):
        handler = type("H", (GroupApiHandler,), {"manager": SimpleNamespace(store=store, settings={})})
        server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return f"http://127.0.0.1:{server.server_address[1]}/api/healthz"

    def store(self):
        return SimpleNamespace(lock=threading.Lock(), db=sqlite3.connect(":memory:", check_same_thread=False))

    def get(self, url):
        try:
            with urllib.request.urlopen(url, timeout=5) as r:
                return r.status, json.load(r)
        except urllib.error.HTTPError as exc:
            return exc.code, json.load(exc)

    def test_ok_native_and_docker(self):
        url = self.serve(self.store())
        with mock.patch.dict(os.environ):
            os.environ.pop("STREAMSCOPE_DEPLOYMENT", None)
            status, body = self.get(url)
            self.assertEqual(status, 200)
            self.assertEqual((body["status"], body["deployment"]), ("ok", "native"))
            self.assertTrue(body["version"])
            os.environ["STREAMSCOPE_DEPLOYMENT"] = "docker"
            self.assertEqual(self.get(url)[1]["deployment"], "docker")

    def test_503_when_store_unusable(self):
        store = self.store()
        store.db.close()
        status, body = self.get(self.serve(store))
        self.assertEqual((status, body["status"]), (503, "unavailable"))

    def test_503_when_store_lock_stuck(self):
        store = SimpleNamespace(lock=SimpleNamespace(acquire=lambda timeout=None: False, release=lambda: None),
                                db=sqlite3.connect(":memory:", check_same_thread=False))
        self.assertEqual(self.get(self.serve(store))[0], 503)


class Partitions(unittest.TestCase):
    def test_skips_file_mounts_and_labels_overlay_root(self):
        found = [Part("/", "overlay"), Part(str(Path(__file__)), "ext4"), Part("/data", "ext4")]
        with mock.patch.object(health.psutil, "disk_partitions", return_value=found):
            rows = health.partitions()
        self.assertEqual([r["mount"] for r in rows], ["/", "/data"])
        self.assertEqual(rows[0]["label"], "container root")
        self.assertNotIn("label", rows[1])

    def test_native_unchanged(self):
        found = [Part("/", "ext4"), Part("/data", "xfs")]
        with mock.patch.object(health.psutil, "disk_partitions", return_value=found):
            self.assertEqual(health.partitions(), [{"mount": "/", "fstype": "ext4"}, {"mount": "/data", "fstype": "xfs"}])

    def test_label_reaches_fs_info(self):
        with mock.patch.object(diskusage, "existing", lambda p: "/"), \
                mock.patch.object(diskusage.os, "stat", return_value=SimpleNamespace(st_dev=1)), \
                mock.patch.object(diskusage, "statfs", return_value={}):
            info = diskusage._fs_info("/", [{"mount": "/", "fstype": "overlay", "label": "container root"}])
            plain = diskusage._fs_info("/", [{"mount": "/", "fstype": "ext4"}])
        self.assertEqual(info["label"], "container root")
        self.assertNotIn("label", plain)


class HealthIdentity(unittest.TestCase):
    def test_snapshot_source_has_fields(self):
        src = (ROOT / "src/streamscope/health.py").read_text()
        self.assertIn('"deployment": os.environ.get("STREAMSCOPE_DEPLOYMENT", "native")', src)
        self.assertIn('"image": os.environ.get("STREAMSCOPE_IMAGE", "")', src)


class HelperHint(unittest.TestCase):
    def info(self):
        d = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, d, True)
        obj = UploadServers.__new__(UploadServers)
        obj.inbox = d / "inbox"
        obj.policy = lambda: None
        obj.helper_status = lambda: {}
        obj.helper_file = d / "none"
        return UploadServers.helper_info(obj)

    def test_default_and_override(self):
        with mock.patch.dict(os.environ):
            os.environ.pop("STREAMSCOPE_UPLOAD_HELPER_INSTALL", None)
            self.assertTrue(self.info()["install_command"].startswith(
                "sudo packaging/upload-servers/install.sh --protocols sftp,ftp,smb,nfs --inbox "))
            os.environ["STREAMSCOPE_UPLOAD_HELPER_INSTALL"] = "si-docker.sh upload-helper"
            self.assertEqual(self.info()["install_command"], "si-docker.sh upload-helper")
            os.environ["STREAMSCOPE_UPLOAD_HELPER_INSTALL"] = ""
            self.assertIn("sudo packaging", self.info()["install_command"])


class UiAndVersion(unittest.TestCase):
    def test_app_js_shows_docker_image_only_for_docker(self):
        js = (ROOT / "src/streamscope/static/app.js").read_text()
        self.assertIn("h.deployment === 'docker' ? ` · Docker image ${h.image || 'unknown'}` : ''", js)

    def test_version(self):
        self.assertRegex((ROOT / "pyproject.toml").read_text(), r'(?m)^version = "\d+\.\d+\.\d+"$')


if __name__ == "__main__":
    unittest.main()
