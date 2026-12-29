"""media-ingest unit tests: no PostgreSQL, no Kubernetes (MemoryStore and a fake Kube), the real streamscope baseline code.

Run from the repo root: PYTHONPATH=src:services/media-ingest/src python -m unittest discover -s services/media-ingest/tests"""
import hashlib
import json
import os
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

from media_ingest import __main__ as entry
from media_ingest.api import App, make_handler
from media_ingest.config import Config
from media_ingest.kube import Conflict, NotFound, SecretMap
from media_ingest.manager import PgIngestManager, _md4, nt_hash, sha512_crypt
from media_ingest.servers import ClusterUploadServers
from media_ingest.store import MemoryStore

SECRET = "Remote-Pa55word-1"
PASSWORD = "Upl0ad-Secret-77"


class FakeKube:
    def __init__(self):
        self.secrets: dict[str, tuple[dict[str, str], int]] = {}
        self.replicas: dict[str, int] = {}
        self.conflicts = 0

    def read_secret(self, ns, name):
        if name not in self.secrets:
            raise NotFound()
        data, rv = self.secrets[name]
        return dict(data), str(rv)

    def replace_secret(self, ns, name, data, resource_version):
        if self.conflicts:
            self.conflicts -= 1
            self.secrets[name] = (self.secrets[name][0], self.secrets[name][1] + 1)
            raise Conflict()
        if str(self.secrets[name][1]) != resource_version:
            raise Conflict()
        self.secrets[name] = (dict(data), self.secrets[name][1] + 1)
        return str(self.secrets[name][1])

    def get_replicas(self, ns, deployment):
        if deployment not in self.replicas:
            raise NotFound()
        return self.replicas[deployment], self.replicas[deployment]

    def set_replicas(self, ns, deployment, replicas):
        self.replicas[deployment] = replicas


class HashTests(unittest.TestCase):
    def test_md4_and_nt_hash_vectors(self):
        self.assertEqual(_md4(b"").hex(), "31d6cfe0d16ae931b73c59d7e0c089c0")          # RFC 1320
        self.assertEqual(_md4(b"abc").hex(), "a448017aaf21d8525fc10ae87aa6729d")
        self.assertEqual(_md4(b"12345678901234567890123456789012345678901234567890123456789012345678901234567890")
                         .hex(), "e33b4ddc9c38f2199c3e7b164fcc0536")
        self.assertEqual(nt_hash("password"), "8846F7EAEE8FB117AD06BDD830B7586C")

    def test_sha512_crypt_vectors(self):
        # Ulrich Drepper's SHA-crypt specification, test vectors 1 and 2
        self.assertEqual(sha512_crypt("Hello world!", "saltstring"),
                         "$6$saltstring$svn8UoSVapNtMuq1ukKS4tPQd8iKwSMHWjl/O817G3uBnIFNjnQJuesI68u4OTLiBFdcbYEdFCoEO"
                         "faS35inz1")
        self.assertEqual(sha512_crypt("Hello world!", "saltstringsaltstring", rounds=10000),
                         "$6$rounds=10000$saltstringsaltst$OW1/O6BYHV6BcXZu8QVeXbDWra3Oeqh0sbHbbMCVNSnCM/UrjmM0Dp8vO"
                         "uZeHBy/YTBmSK6H9qs/y3RnOaw5v.")
        self.assertTrue(sha512_crypt(PASSWORD).startswith("$6$"))


class SecretMapTests(unittest.TestCase):
    def test_cas_retry_and_delete(self):
        kube = FakeKube()
        kube.secrets["s"] = ({"a": "1"}, 1)
        secret = SecretMap(kube, "ns", "s")
        kube.conflicts = 1
        secret.update({"b": "2", "a": None})
        self.assertEqual(secret.read(), {"b": "2"})
        kube.conflicts = 5
        with self.assertRaises(Conflict):
            secret.update({"c": "3"})
        self.assertEqual(SecretMap(kube, "ns", "missing").read(), {})


class Base(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name).resolve()
        self.root = root
        (root / "media" / "pq" / "inbox").mkdir(parents=True)
        (root / "remote" / "nas").mkdir(parents=True)
        self.cfg = Config(db_url="x", media_root=str(root / "media"), pq_dir=str(root / "media" / "pq"),
                          staging=str(root / "media" / ".staging"), cache_dir=str(root / "cache"),
                          folder_prefixes=[str(root / "remote")], worker_id="pod-a",
                          upload_servers={"sftp": {"deployment": "media-ingest-sftp", "port": 2222},
                                          "ftp": {"deployment": "media-ingest-ftp", "port": 21}},
                          upload_networks_max=["192.0.2.0/24", "203.0.113.0/24"], public_host="lab.example")
        self.kube = FakeKube()
        self.kube.secrets["si-ingest-sources"] = ({}, 1)
        self.kube.secrets["si-upload-accounts"] = ({}, 1)
        self.kube.replicas = {"media-ingest-sftp": 0, "media-ingest-ftp": 0}
        self.store = MemoryStore()
        self.meta = {}

        class Catalog:
            def update_media_meta(inner, path, fields):
                self.meta[path] = fields

            def event(inner, *a, **k):
                pass

        self.catalog = Catalog()
        self.ingest = self.manager()

    def manager(self, worker="pod-a"):
        self.cfg.worker_id = worker
        return PgIngestManager(self.cfg, self.store, SecretMap(self.kube, "ns", "si-ingest-sources"),
                               entry.targets(self.cfg), self.catalog, start_threads=False)

    def tearDown(self):
        self.tmp.cleanup()


class ManagerTests(Base):
    def test_secrets_live_in_the_secret_not_in_the_database(self):
        self.ingest.create_source({"name": "Lab FTP", "type": "ftps", "host": "192.0.2.20", "password": SECRET})
        self.assertNotIn(SECRET, json.dumps(self.store.sources))
        self.assertEqual(self.store.sources["lab-ftp"]["_secret_fp"], "password")
        self.assertEqual(self.kube.secrets["si-ingest-sources"][0], {"lab-ftp.password": SECRET})
        other = self.manager("pod-b")                          # a second replica sees the secret through the Secret
        self.assertTrue(other.public_source(other.get_source("lab-ftp"))["password_set"])
        self.ingest.update_source("lab-ftp", {"host": "192.0.2.21"})
        self.assertEqual(self.kube.secrets["si-ingest-sources"][0], {})
        self.ingest.delete_source("lab-ftp")
        self.assertEqual(self.store.sources, {})

    def test_claim_lease_and_import_across_replicas(self):
        (self.root / "remote" / "nas" / "a.mov").write_bytes(b"a" * 5000)
        self.ingest.create_source({"name": "NAS", "type": "folder", "path": str(self.root / "remote" / "nas"),
                                   "mode": "import"})
        tid = self.ingest.create_transfers({"source_id": "nas", "items": ["a.mov"]})["transfers"][0]["id"]
        other = self.manager("pod-b")
        with other.lock:
            claimed = other.claim()
        self.assertEqual(claimed["id"], tid)
        with self.ingest.lock:
            self.assertIsNone(self.ingest.claim())             # SKIP LOCKED: nobody else gets it
        self.assertEqual(self.store.reap(0), [])
        self.assertEqual(self.store.reap(1e12), [tid])         # lease expired: back to queued for another pod
        self.ingest.refresh()
        with self.ingest.lock:
            mine = self.ingest.claim()
        self.ingest.run(mine)
        self.assertEqual(self.store.transfers[tid]["status"], "complete", self.store.transfers[tid]["error"])
        final = self.store.transfers[tid]["path"]
        self.assertEqual(Path(final).read_bytes(), b"a" * 5000)
        self.assertEqual(self.meta[final]["sha256"], hashlib.sha256(b"a" * 5000).hexdigest())

    def test_pause_through_another_replica(self):
        (self.root / "remote" / "nas" / "a.mov").write_bytes(b"a")
        self.ingest.create_source({"name": "NAS", "type": "folder", "path": str(self.root / "remote" / "nas"),
                                   "mode": "import"})
        tid = self.ingest.create_transfers({"source_id": "nas", "items": ["a.mov"]})["transfers"][0]["id"]
        with self.ingest.lock:
            self.ingest.claim()
        other = self.manager("pod-b")
        other.refresh()
        other.action(tid, "pause")
        status = self.store.heartbeat("pod-a", [tid], 90)
        self.assertEqual(status[tid], "paused")


class ServersTests(Base):
    def setUp(self):
        super().setUp()
        self.servers = ClusterUploadServers(self.cfg, self.store, self.kube,
                                            SecretMap(self.kube, "ns", "si-upload-accounts"))

    def test_policy_states_and_scaling(self):
        view = self.servers.public()
        self.assertEqual(view["servers"]["smb"]["state"], "not permitted")      # no smb Deployment in this chart
        self.assertEqual(view["servers"]["sftp"]["state"], "off")
        self.assertEqual(view["servers"]["sftp"]["endpoint"]["url"], "sftp://lab.example:2222/inbox")
        self.servers.put_server("sftp", {"enabled": True, "allowed_networks": ["192.0.2.0/24"]})
        self.assertEqual(self.kube.replicas["media-ingest-sftp"], 1)
        self.assertEqual(self.servers.public()["servers"]["sftp"]["state"], "running")
        self.servers.put_server("ftp", {"enabled": True, "options": {"plain_allowed": True}})
        self.assertEqual(self.kube.replicas["media-ingest-ftp"], 1)
        self.servers.put_server("sftp", {"enabled": False})
        self.assertEqual(self.kube.replicas["media-ingest-sftp"], 0)
        with self.assertRaisesRegex(ValueError, "outside the networks"):
            self.servers.put_server("sftp", {"enabled": True, "allowed_networks": ["8.8.8.0/24"]})

    def test_ftp_ports_come_from_the_chart(self):
        self.cfg.upload_servers["ftp"].update(passive_ports=[30000, 30019], masquerade_address="192.0.2.5")
        self.store.save_upload_state({"servers": {"ftp": {"enabled": False, "allowed_networks": [], "options": {
            "plain_allowed": False, "port": 21, "passive_ports": [50000, 50049], "masquerade_address": ""}}}})
        self.servers.desired = self.servers._load()
        view = self.servers.public()["servers"]["ftp"]
        real = {"plain_allowed": False, "port": 21, "passive_ports": [30000, 30019], "masquerade_address": "192.0.2.5"}
        self.assertEqual(view["options"], real)
        self.assertEqual(view["fixed_options"], ["port", "passive_ports", "masquerade_address"])
        # what the page sends back unchanged, or nothing, is accepted
        self.servers.put_server("ftp", {"enabled": True, "options": {**real, "plain_allowed": True}})
        self.servers.put_server("ftp", {"options": {"masquerade_address": ""}})
        for change in ({"port": 2121}, {"passive_ports": [50000, 50049]}, {"masquerade_address": "192.0.2.9"}):
            with self.assertRaisesRegex(ValueError, "set by the Helm chart"):
                self.servers.put_server("ftp", {"options": change})
        self.assertEqual(self.servers.public()["servers"]["ftp"]["options"], {**real, "plain_allowed": True})

    def test_account_hashes_only(self):
        self.servers.create_account({"name": "lab1", "protocols": ["sftp", "ftp"], "password": PASSWORD})
        data = self.kube.secrets["si-upload-accounts"][0]
        self.assertNotIn(PASSWORD, json.dumps(data) + json.dumps(self.store.upload))
        self.assertTrue(data["lab1.passwd"].startswith("$6$"))
        self.assertTrue(data["lab1.scrypt"].startswith("scrypt$"))
        self.assertEqual(data["lab1.meta"], "sftp,ftp;0;")
        self.assertEqual(json.loads(data["_ftp.json"])["plain_allowed"], False)
        self.servers.delete_account("lab1")
        self.assertEqual(set(self.kube.secrets["si-upload-accounts"][0]), {"_ftp.json"})

    def test_ftp_pod_config_from_the_secret(self):
        self.servers.create_account({"name": "enc", "protocols": ["ftp"], "password": PASSWORD, "subfolder": "x"})
        self.servers.create_account({"name": "off", "protocols": ["ftp"], "password": PASSWORD, "locked": True})
        mount = self.root / "mount"
        mount.mkdir()
        for key, value in self.kube.secrets["si-upload-accounts"][0].items():
            (mount / key).write_text(value)
        conf = entry.ftp_config(self.cfg, mount, self.root / "inbox", self.root)
        self.assertEqual([a["name"] for a in conf["accounts"]], ["enc"])
        self.assertEqual(conf["accounts"][0]["subfolder"], "x")
        self.assertEqual(conf["allowed_networks"], ["192.0.2.0/24", "203.0.113.0/24"])
        self.assertTrue(conf["closed_flag"].endswith("inbox/.closed"))


class ApiTests(Base):
    def test_routes_and_internal_token(self):
        self.cfg.ftp_received_token = "t0ken"
        servers = ClusterUploadServers(self.cfg, self.store, self.kube, SecretMap(self.kube, "ns", "si-upload-accounts"))
        from streamscope.inbox import InboxWatcher
        received = []
        inbox = InboxWatcher(Path(self.cfg.pq_dir) / "inbox", entry.Roots(Path(self.cfg.pq_dir)), self.catalog)
        inbox.ftp_received = lambda *a: received.append(a)
        httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_handler(App(self.cfg, self.store, self.ingest, servers,
                                                                       inbox)))
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        base = f"http://127.0.0.1:{httpd.server_address[1]}"

        def call(method, path, body=None, headers=None):
            request = urllib.request.Request(base + path, method=method, data=json.dumps(body).encode()
                                             if body is not None else None,
                                             headers={"Content-Type": "application/json", **(headers or {})})
            try:
                with urllib.request.urlopen(request, timeout=10) as response:
                    return response.status, json.loads(response.read())
            except urllib.error.HTTPError as exc:
                return exc.code, json.loads(exc.read())

        try:
            self.assertEqual(call("GET", "/healthz")[0], 200)
            status, caps = call("GET", "/api/ingest/capabilities")
            self.assertEqual(status, 200)
            self.assertIn("pq-references", [t["id"] for t in caps["targets"]])
            status, body = call("POST", "/api/ingest/sources", {"name": "x", "type": "folder", "path": "/etc"})
            self.assertEqual(status, 400)
            self.assertIn("must be below", body["error"])
            self.assertEqual(call("GET", "/api/ingest/sources/nope")[0], 404)
            status, body = call("GET", "/api/upload-servers")
            self.assertEqual(body["servers"]["sftp"]["state"], "off")
            self.assertEqual(call("POST", "/internal/inbox/received", {"relative": "a.mov"})[0], 403)
            self.assertEqual(call("POST", "/internal/inbox/received", {"relative": "a.mov", "account": "enc"},
                                  {"X-SI-Token": "t0ken"})[0], 202)
            self.assertTrue(received[0][0].endswith("pq/inbox/a.mov"))
        finally:
            httpd.shutdown()


class ConfigTests(unittest.TestCase):
    def test_from_env(self):
        env = {"MI_DB_URL": "postgresql://x", "MI_ALLOWED_NETWORKS": '["192.0.2.0/24"]', "MI_ENABLED": "false",
               "MI_UPLOAD_SERVERS": '{"ftp": {"deployment": "d"}}'}
        old = {k: os.environ.get(k) for k in env}
        os.environ.update(env)
        try:
            cfg = Config.from_env()
        finally:
            for k, v in old.items():
                if v is None:
                    os.environ.pop(k, None)
                else:
                    os.environ[k] = v
        self.assertFalse(cfg.enabled)
        self.assertEqual(cfg.settings()["ingest_allowed_networks"], ["192.0.2.0/24"])
        self.assertEqual(cfg.deny_cidrs, ["10.42.0.0/16", "10.43.0.0/16"])
        self.assertEqual(cfg.upload_servers["ftp"]["deployment"], "d")


if __name__ == "__main__":
    unittest.main()
