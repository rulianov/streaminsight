"""Expected content (2.4.0 package 4C): the comparison, the settings document and the routes of the single application."""
from __future__ import annotations

import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

from streamscope import app, channel_settings as cs, expected_content as ec
from streamscope.store import Store

FIXTURE = json.loads((Path(__file__).resolve().parents[1] / "fixtures" / "expected_content.json").read_text())


def program(number=1, video=((256, "H.264", 1920, 1080),), audio=((257, "AC-3", "eng"),), **flags):
    return {"number": number, "video": [dict(zip(("pid", "codec", "width", "height"), v)) for v in video],
            "audio": [dict(zip(("pid", "codec", "language"), a)) for a in audio], **flags}


def codes(before, after):
    return [d["code"] for d in ec.compare({"programs": before}, {"programs": after})]


class CompareTest(unittest.TestCase):
    def test_the_fixture(self) -> None:
        self.assertEqual(ec.snapshot(FIXTURE["service_info"], 1798000000.0), FIXTURE["expected"])
        for name, case in FIXTURE["cases"].items():
            with self.subTest(name):
                self.assertEqual(ec.compare(FIXTURE["expected"], case["service_info"]), case["differences"])

    def test_one_change_is_one_entry_with_a_stable_key(self) -> None:
        for name in ("hd_to_sd", "lost_language"):
            info = FIXTURE["cases"][name]["service_info"]
            first = ec.compare(FIXTURE["expected"], info)
            self.assertEqual(len(first), 1, name)
            self.assertEqual(ec.compare(FIXTURE["expected"], info), first)
            self.assertEqual(ec.compare(ec.snapshot(info), info), [], "accepted")

    def test_changed_pids_order_and_program_number_are_no_change(self) -> None:
        two = ((257, "AC-3", "eng"), (258, "AC-3", "spa"))
        moved = ((601, "AC-3", "spa"), (600, "AC-3", "eng"))
        self.assertEqual(codes([program(audio=two)], [program(7, video=((500, "h.264", 1920, 1080),), audio=moved)]), [])

    def test_two_tracks_of_one_language(self) -> None:
        both = ((257, "AC-3", "eng"), (258, "AAC", "eng"))
        found = ec.compare({"programs": [program(audio=both)]}, {"programs": [program(audio=both[1:])]})
        self.assertEqual([(d["code"], d["pid"]) for d in found], [("audio_missing", 257)])
        self.assertEqual(len({d["key"] for d in ec.compare({"programs": [program(audio=both)]}, {"programs": [program(audio=())]})}), 2)

    def test_added_and_lost_parts(self) -> None:
        self.assertEqual(codes([program(captions=False, scte35=False)], [program(captions=True, scte35=True)]),
                         ["captions_added", "scte35_added"])
        self.assertEqual(codes([program()], [program(video=())]), ["video_missing"])
        self.assertEqual(codes([program()], [program(audio=((257, "AC-3", "eng"), (259, "AAC", "")))]), ["audio_added"])
        self.assertEqual(codes([program()], [program(audio=((257, "AC-3", ""),))]), ["audio_language"])

    def test_several_programs(self) -> None:
        before = [program(1), program(2, video=((300, "H.264", 1920, 1080),), audio=((301, "AC-3", "eng"),))]
        found = ec.compare({"programs": before}, {"programs": [before[0], program(3)]})
        self.assertEqual([(d["code"], d["program"]) for d in found], [("program_missing", 2), ("program_added", 3)])
        self.assertEqual(found[0]["text"], "Program 2: the program is missing.")

    def test_nothing_to_compare_and_junk(self) -> None:
        good = FIXTURE["service_info"]
        for expected, info in ((None, good), ({"x": 1}, good), (FIXTURE["expected"], None), (FIXTURE["expected"], {}),
                               (FIXTURE["expected"], {"programs": [{"number": 1}]}), (good, {"programs": "x"}),
                               (good, {"programs": [{"video": [1]}]})):
            self.assertEqual(ec.compare(expected, info), [])

    def test_the_settings_document_accepts_only_a_valid_expected_state(self) -> None:
        stored = cs.merge(cs.empty(), {"expected": {**FIXTURE["expected"], "other": 1}})
        self.assertEqual(stored["expected"], FIXTURE["expected"])
        self.assertIsNone(cs.merge(stored, {"expected": None})["expected"])
        for bad in ({}, {"programs": []}, {"v": 2, **FIXTURE["service_info"]}, {"programs": [program()] * 65}):
            with self.assertRaises(ValueError):
                cs.merge(cs.empty(), {"expected": bad})

    def test_a_large_multi_program_stream_still_fits(self) -> None:
        many = [program(n, audio=((257, "AC-3", "eng"), (258, "AC-3", "spa")), captions=True, scte35=True) for n in range(40)]
        cs.encode(1, cs.merge(cs.empty(), {"expected": ec.snapshot({"programs": many})}))


class RouteTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = Store(Path(self.tmp.name) / "a.db")
        manager = SimpleNamespace(store=self.store, settings={"streams": [{"id": "a"}]})
        handler = type("H", (app.ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.url = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.store.db.close()
        self.tmp.cleanup()

    def call(self, method: str, path: str, body=None, content_type="application/json"):
        data = None if body is None else json.dumps(body).encode()
        request = urllib.request.Request(self.url + path, data=data, method=method,
                                         headers={"Content-Type": content_type} if data is not None else {})
        try:
            with urllib.request.urlopen(request, timeout=5) as answer:
                return answer.status, json.loads(answer.read())
        except urllib.error.HTTPError as exc:
            with exc:
                return exc.code, json.loads(exc.read())

    def test_save_accept_remove_as_in_the_fixture(self) -> None:
        api = FIXTURE["api"]
        with mock.patch("time.time", return_value=1798000000.0):
            for step in ("save", "accept", "remove", "nothing_to_save_400"):
                item = api[step]
                self.assertEqual(self.call(item["method"], api["path"], item.get("request")),
                                 (item["status"], item["response"]), step)

    def test_contacts_stay_and_refusals(self) -> None:
        path = FIXTURE["api"]["path"]
        body = {"service_info": FIXTURE["service_info"]}
        self.call("PUT", "/api/channel-settings/a", {"revision": 0, "settings": {"contacts": {"encoder": "desk"}}})
        answer = self.call("POST", path, body)[1]
        self.assertEqual((answer["revision"], answer["settings"]["contacts"]["encoder"]), (2, "desk"))
        self.assertEqual(self.call("POST", "/api/channel-settings/zz/expected", body)[0], 404)
        self.assertEqual(self.call("POST", path, body, "text/plain")[0], 400)
        self.assertEqual(self.call("POST", path, [1])[0], 400)
        self.assertEqual(self.call("GET", "/api/channel-settings/a")[1]["revision"], 2)


if __name__ == "__main__":
    unittest.main()
