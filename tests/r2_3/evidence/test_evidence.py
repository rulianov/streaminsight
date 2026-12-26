"""Evidence packages (2.3.0 package 3C): the package, its limits and the routes over a fake source."""
from __future__ import annotations

import io
import json
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
import zipfile
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from streamscope import app, evidence as ev
from streamscope.store import Store

from tests.r2_2.receiver.synth import Mux

FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "evidence.json").read_text())
ADDRESS = "srt://192.0.2.7:9000?passphrase=hunter2hunter2"


def stream(seconds: float) -> bytes:
    mux = Mux()
    return b"".join(p for _ in range(round(seconds / Mux.SLOT_S)) for p in mux.packets())


class Fake(ev.Source):
    def __init__(self, work: Path) -> None:
        self.work, self.seconds, self.gate = work, 65.0, None
        self.items = {"a": self.make("a"), "b": self.make("b")}
        self.picture: tuple[bytes, float] | None = (b"\xff\xd8jpeg\xff\xd9", 4.0)
        self.broken: set[str] = set()
        self.discarded: list[str] = []

    @staticmethod
    def make(stream_id: str, state: str = "down") -> dict:
        return {"id": stream_id, "name": f"Channel {stream_id.upper()}", "url": ADDRESS, "capture_seconds": 60,
                "last_packet_at": time.time(),
                "channel": {"state": state, "since": 100.0, "cause": "NO_AUDIO", "sentence": "No sound for 52 s"}}

    def _check(self, name: str) -> None:
        if name in self.broken:
            raise ValueError(f"{name} failed at {ADDRESS}")

    def item(self, stream_id):
        return self.items.get(stream_id)

    def down_channels(self):
        return [i for i in self.items.values() if i["channel"]["state"] == "down"]

    def snapshot(self, stream_id, since):
        if self.gate:
            self.gate.wait(10)
        self._check("snapshot")
        if "off" in self.broken:
            return None
        path = self.work / f"snap-{stream_id}-{len(self.discarded)}.ts"
        path.write_bytes(stream(self.seconds) if self.seconds else b"")
        return path

    def discard(self, path):
        self.discarded.append(path.name)
        super().discard(path)

    def thumbnail(self, stream_id):
        self._check("thumbnail")
        return self.picture

    def analyze(self, snapshot, trimmed):
        self._check("analyze")
        return {"path": str(trimmed), "name": trimmed.name, "duration_s": 60.0, "ts_bitrate_bps": 5e6,
                "ffprobe": {"format": {"filename": str(trimmed)}}, "graphs": {"big": [1]},
                "pids": [{"pid": 257, "name": "<b>AAC</b> " + ADDRESS, "kind": "audio", "cc_errors": 0}],
                "alarms": [{"code": "PID_ERROR", "priority": 1, "pid": 257, "message": "mail ops@example.org"}]}

    def series(self, stream_id, since, until):
        self._check("series")
        return [{"t": int(since), "bitrate_bps": 5e6}]

    def events(self, stream_id, since, until):
        self._check("events")
        return [{"code": "PID_ERROR", "pid": 257, "start": since + 8, "active": True, "records": 50,
                 "last_message": "Audio PID 257 missing, see " + ADDRESS}]


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.source = Fake(self.dir)
        self.evidence = ev.Evidence(self.dir / "evidence", self.source, min_free=0, inline=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def make(self, stream_id: str = "a", **kwargs) -> tuple[dict, zipfile.ZipFile]:
        package = self.evidence.create(stream_id, **kwargs)
        entry = self.evidence.get(package)
        self.assertEqual(entry["state"], "done", entry["error"])
        archive = zipfile.ZipFile(self.evidence.archive(package))
        self.addCleanup(archive.close)
        return entry, archive


class PackageTest(Base):
    def test_audio_loss_opens_offline_and_names_the_cause(self) -> None:
        entry, archive = self.make()
        self.assertEqual(set(entry), set(FIXTURE["list"]["packages"][0]))
        self.assertEqual((entry["cause"], entry["sentence"]), ("NO_AUDIO", "No sound for 52 s"))
        self.assertEqual(entry["size_bytes"], self.evidence.archive(entry["id"]).stat().st_size)
        self.assertEqual(set(archive.namelist()), {"summary.txt", "report.html", "stream.ts", "picture.jpg",
                                                   "timeline.json", "analysis.json"})
        summary = archive.read("summary.txt").decode()
        for text in ("Channel A", "Down. No sound for 52 s", "Sound missing", "the last 60 s received", "First step:"):
            self.assertIn(text, summary)
        self.assertNotIn("Not recorded", summary)
        self.assertEqual(archive.read("stream.ts")[0], 0x47)
        report = archive.read("report.html").decode()
        self.assertIn("&lt;b&gt;AAC", report)
        self.assertNotIn("<script", report)
        self.assertEqual(json.loads(archive.read("timeline.json"))["seconds"][0]["bitrate_bps"], 5e6)
        self.assertEqual(self.source.discarded, ["snap-a-0.ts"])
        self.assertEqual([p.name for p in (self.dir / "evidence").glob(".work-*")], [])

    def test_no_addresses_passphrases_emails_or_server_paths(self) -> None:
        _, archive = self.make()
        for name in archive.namelist():
            if name in ("stream.ts", "picture.jpg"):
                continue
            text = archive.read(name).decode()
            for secret in ("192.0.2.7", "hunter2", "ops@example.org", str(self.dir)):
                self.assertNotIn(secret, text, name)
        self.assertNotIn("graphs", json.loads(archive.read("analysis.json")))

    def test_buffer_not_running_is_said_plainly(self) -> None:
        self.source.broken = {"off", "thumbnail"}
        _, archive = self.make()
        summary = archive.read("summary.txt").decode()
        self.assertIn("Stream file: the rolling buffer of this input is not running.", summary)
        self.assertIn("Picture:", summary)
        self.assertNotIn("stream.ts", archive.namelist())

    def test_failures_are_listed_and_the_rest_is_saved(self) -> None:
        self.source.broken = {"analyze", "series", "events"}
        _, archive = self.make()
        summary = archive.read("summary.txt").decode()
        for text in ("Analysis of the stream:", "Timeline:", "Alarm history:", "could not be read"):
            self.assertIn(text, summary)
        self.assertNotIn("hunter2", summary)
        self.assertIn("stream.ts", archive.namelist())
        self.assertNotIn("timeline.json", archive.namelist())

    def test_short_empty_and_stopped(self) -> None:
        self.source.items["a"]["capture_seconds"] = 20
        self.source.seconds = 20
        _, archive = self.make()
        self.assertIn("keeps only 20 s", archive.read("summary.txt").decode())
        self.source.seconds = 0
        _, archive = self.make()
        self.assertIn("rolling buffer is empty", archive.read("summary.txt").decode())
        self.source.seconds = 65
        self.source.items["a"]["last_packet_at"] = time.time() - 20
        _, archive = self.make()
        self.assertIn("the last 40 s received; nothing arrived in the 20 s", archive.read("summary.txt").decode())

    def test_down_with_no_signal_saves_without_stream_and_idle_channel_is_refused(self) -> None:
        self.source.items["a"]["last_packet_at"] = time.time() - 600
        _, archive = self.make()
        self.assertIn("no data was received", archive.read("summary.txt").decode())
        self.assertEqual(self.source.discarded, [])
        self.source.items["a"]["channel"]["state"] = "not_monitored"
        with self.assertRaisesRegex(ValueError, FIXTURE["refused_400"]["error"]):
            self.evidence.create("a")
        with self.assertRaises(ev.UnknownInput):
            self.evidence.create("nope")

    def test_keep_tail(self) -> None:
        source, target = self.dir / "in.ts", self.dir / "out.ts"
        source.write_bytes(stream(10))
        self.assertAlmostEqual(ev.keep_tail(source, target, 4), 4, delta=0.1)
        self.assertLess(target.stat().st_size, source.stat().st_size * 0.45)
        self.assertEqual(target.read_bytes()[0], 0x47)
        ev.keep_tail(source, target, 60, max_bytes=188 * 50)
        self.assertEqual(target.stat().st_size, 188 * 50)
        source.write_bytes((b"\x47\x1f\xff\x10" + b"x" * 184) * 10)
        self.assertIsNone(ev.keep_tail(source, target, 1))
        self.assertEqual(target.stat().st_size, 1880)


class LimitTest(Base):
    def test_count_oldest_first_pinned_kept(self) -> None:
        self.source.seconds = 1
        self.evidence.max_packages = 3
        first = self.evidence.create("a", now=time.time() - 30)
        self.evidence.pin(first, True)
        ids = [self.evidence.create("a", now=time.time() - 20 + i) for i in range(4)]
        kept = [p["id"] for p in self.evidence.list()["packages"]]
        self.assertEqual(kept, [first, ids[2], ids[3]])
        self.assertEqual(len(list((self.dir / "evidence").glob("*.zip"))), 3)
        for package in kept:
            self.evidence.pin(package, True)
        with self.assertRaisesRegex(ValueError, "pinned"):
            self.evidence.create("a")

    def test_total_size(self) -> None:
        self.source.seconds = 2
        first = self.evidence.create("a", now=time.time() - 5)
        self.evidence.max_bytes = self.evidence.get(first)["size_bytes"] * 3 // 2
        second = self.evidence.create("a")
        self.assertEqual([p["id"] for p in self.evidence.list()["packages"]], [second])

    def test_pinned_fill_the_space(self) -> None:
        self.source.seconds = 2
        first = self.evidence.create("a", now=time.time() - 5)
        self.evidence.max_bytes = self.evidence.get(first)["size_bytes"] * 3 // 2
        self.evidence.pin(first, True)
        second = self.evidence.create("a")                       # over the limit, but the newest is not removed at once
        self.assertEqual(self.evidence.get(second)["state"], "done")
        self.evidence.pin(second, True)
        with self.assertRaisesRegex(ValueError, "pinned packages fill"):
            self.evidence.create("a")

    def test_free_space(self) -> None:
        self.evidence.min_free = 1 << 62
        with self.assertRaisesRegex(ValueError, "disk space"):
            self.evidence.create("a")

    def test_running_is_shared_limited_and_recovered(self) -> None:
        self.source.items["c"] = Fake.make("c")
        self.evidence.inline, self.source.gate = False, threading.Event()
        first = self.evidence.create("a")
        self.assertEqual(self.evidence.create("a"), first)
        self.evidence.create("b")
        with self.assertRaisesRegex(ValueError, "being saved"):
            self.evidence.create("c")
        with self.assertRaisesRegex(ValueError, "still being saved"):
            self.evidence.delete(first)
        self.evidence.recover()
        self.assertEqual(self.evidence.get(first)["state"], "failed")
        self.source.gate.set()
        for thread in threading.enumerate():
            if thread.name.startswith("evidence-"):
                thread.join(10)

    def test_automatic_once_per_outage_and_hour(self) -> None:
        self.source.seconds = 1
        now = time.time()
        self.assertEqual(self.evidence.auto_once(now), [])          # off by default
        self.evidence.set_settings({"automatic": True})
        self.source.items["b"]["channel"]["state"] = "degraded"
        self.assertEqual(len(self.evidence.auto_once(now)), 1)
        self.assertTrue(self.evidence.list()["packages"][0]["automatic"])
        self.assertEqual(self.evidence.auto_once(now + 10), [])
        self.assertEqual(self.evidence.auto_once(now + 7200), [])   # still the same outage
        self.source.items["a"]["channel"]["since"] = 200.0
        self.assertEqual(self.evidence.auto_once(now + 60), [])     # a new one within the hour
        self.source.items["a"]["last_packet_at"] = now + 7200
        self.assertEqual(len(self.evidence.auto_once(now + 7200)), 1)


class RouteTest(Base):
    """The handler the server runs; the packages of the manager are the fake's."""

    def setUp(self) -> None:
        super().setUp()
        self.source.seconds = 1
        self.store = Store(self.dir / "a.db")
        manager = SimpleNamespace(store=self.store, settings={"database": str(self.dir / "a.db"), "streams": []},
                                  _evidence=self.evidence)
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.db.close()
        super().tearDown()

    def call(self, method: str, path: str, body=None, content_type="application/json"):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": content_type} if data is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=10) as answer:
                raw = answer.read()
                return answer.status, raw if answer.headers.get_content_type() == "application/zip" else json.loads(raw or b"{}")
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_contract(self) -> None:
        status, answer = self.call("POST", "/api/evidence", FIXTURE["request"])
        self.assertEqual((status, list(answer)), (202, ["id"]))
        package = answer["id"]
        status, listed = self.call("GET", "/api/evidence")
        self.assertEqual((status, listed["v"], listed["packages"][0]["id"]), (200, 1, package))
        self.assertEqual(self.call("GET", "/api/evidence?stream_id=b")[1]["packages"], [])
        status, data = self.call("GET", FIXTURE["download_path"].replace("c2a7f011", package))
        self.assertEqual(status, 200)
        self.assertIn("summary.txt", zipfile.ZipFile(io.BytesIO(data)).namelist())
        self.assertEqual(self.call("PUT", f"/api/evidence/{package}", {"pinned": True})[1]["pinned"], True)
        self.assertEqual(self.call("POST", "/api/evidence", {"stream_id": "zz"}), (404, FIXTURE["unknown_404"]))
        self.source.items["b"].update(last_packet_at=None, channel={"state": "not_monitored"})
        self.assertEqual(self.call("POST", "/api/evidence", {"stream_id": "b"}), (400, FIXTURE["refused_400"]))
        self.assertEqual(self.call("POST", "/api/evidence", {"stream_id": "a"}, "text/plain")[0], 400)
        self.assertEqual(self.call("GET", "/api/evidence/settings")[1], {"v": 1, "automatic": False})
        self.assertEqual(self.call("DELETE", f"/api/evidence/{package}")[0], 200)
        self.assertEqual(self.call("GET", f"/api/evidence/{package}")[0], 404)

    def test_no_path_traversal(self) -> None:
        (self.dir / "secret.json").write_text('{"id": "x", "state": "done"}')
        for path in ("/api/evidence/..%2Fsecret/download", "/api/evidence/%2E%2E/download", "/api/evidence/../secret/download",
                     "/api/evidence/settings.json", "/api/evidence/automatic/download", "/api/evidence/" + "a" * 8 + "/x"):
            self.assertEqual(self.call("GET", path)[0], 404, path)
            self.assertIn(self.call("DELETE", path)[0], (404,), path)
        self.assertTrue((self.dir / "secret.json").exists())

    def test_other_paths_are_not_ours(self) -> None:
        with mock.patch.object(ev, "serve") as serve:
            handler = SimpleNamespace(manager=SimpleNamespace(settings={"database": "x"}, _evidence=self.evidence))
            self.assertFalse(ev.handle(handler, "POST", "/api/evidencex", {}))
            serve.assert_not_called()


class ManagerSourceTest(Base):
    """The single application's source: the worker's buffer, the database and the real analyser."""

    def test_package_from_a_manager(self) -> None:
        from streamscope.analyzer import analyze_file
        store = Store(self.dir / "a.db")
        self.addCleanup(store.db.close)
        now = time.time()
        store.alarm("a", 1, "PID_ERROR", "Audio PID 257 missing", pid=257)
        asked = {}

        def capture(name, since):
            asked["since"] = since
            (self.dir / name).write_bytes(stream(3))
            return str(self.dir / name)

        item = Fake.make("a")
        manager = SimpleNamespace(store=store, workers={"a": SimpleNamespace(capture=capture)},
                                  status=lambda lite=False: {"streams": [item]},
                                  thumbnail=lambda _id: ({"eligible": False}, None))
        self.evidence.source = ev.ManagerSource(manager, job=lambda task, params, timeout: analyze_file(params["path"]))
        entry, archive = self.make()
        self.assertAlmostEqual(asked["since"], now - 60, delta=10)
        self.assertEqual(json.loads(archive.read("timeline.json"))["events"][0]["code"], "PID_ERROR")
        self.assertIn("pids", json.loads(archive.read("analysis.json")))
        self.assertEqual(list(self.dir.glob(".evidence-*")), [])


if __name__ == "__main__":
    unittest.main()
