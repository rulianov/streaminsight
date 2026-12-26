"""/api/channel-settings/{id} (2.3.0): the LiveSource annotation, in primary and mirror mode."""
from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request

from streamscope import channel_settings as cs
from source_registry.crmap import cr_name

from .helpers import NS, stream
from .rigs import MirrorRig, PrimaryRig

PATH = "/api/channel-settings/a"


def call(rig, method: str, path: str, body=None):
    request = urllib.request.Request(f"http://127.0.0.1:{rig.port}{path}", method=method,
                                     data=None if body is None else json.dumps(body).encode(),
                                     headers={"Content-Type": "application/json"} if body is not None else {})
    try:
        with urllib.request.urlopen(request, timeout=10) as answer:
            return answer.status, json.loads(answer.read())
    except urllib.error.HTTPError as exc:
        with exc:
            return exc.code, json.loads(exc.read())


def save(revision: int, contact: str = "Example"):
    return {"revision": revision, "settings": {"contacts": {"encoder": contact}}}


class PrimaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = PrimaryRig([stream("a")])
        self.addCleanup(self.rig.close)

    def annotations(self) -> dict:
        return self.rig.kube.livesources[(NS, cr_name("a"))]["metadata"]["annotations"]

    def test_save_read_conflict_and_edit_keeps_it(self) -> None:
        self.assertEqual(call(self.rig, "GET", PATH), (200, {"id": "a", "revision": 0, "settings": cs.empty()}))
        status, body = call(self.rig, "PUT", PATH, save(0))
        self.assertEqual((status, body["revision"], body["settings"]["contacts"]["encoder"]), (200, 1, "Example"))
        status, body = call(self.rig, "PUT", PATH, save(0, "Other"))
        self.assertEqual((status, body["revision"], body["settings"]["contacts"]["encoder"]), (409, 1, "Example"))
        self.assertEqual(self.annotations()["streaminsight.io/engine"], "probe")        # the other annotations stay
        stored = self.annotations()[cs.ANNOTATION]
        self.assertEqual(call(self.rig, "PUT", "/v1/sources/a", stream("a", name="Renamed"))[0], 201)
        self.assertEqual(self.annotations()[cs.ANNOTATION], stored)
        self.assertEqual(call(self.rig, "GET", PATH)[1]["revision"], 1)
        self.assertNotIn("Example", json.dumps(call(self.rig, "GET", "/v1/sources")[1]))

    def test_an_object_changed_between_read_and_apply_is_retried(self) -> None:
        real, raced = self.rig.kube.apply_livesource, []

        def apply(ns, name, body, manager):
            if manager == cs.FIELD_MANAGER and not raced:
                raced.append(True)
                self.rig.kube.operator_edit(ns, name, lambda o: o["metadata"].setdefault("labels", {}).update(x="1"))
            return real(ns, name, body, manager)

        self.rig.kube.apply_livesource = apply
        self.assertEqual(call(self.rig, "PUT", PATH, save(0))[1]["revision"], 1)
        self.assertTrue(raced)

    def test_refusals(self) -> None:
        self.assertEqual(call(self.rig, "GET", "/api/channel-settings/zz")[0], 404)
        self.assertEqual(call(self.rig, "PUT", "/api/channel-settings/zz", save(0))[0], 404)
        self.assertEqual(call(self.rig, "PUT", PATH, save(0, "x" * 201))[0], 400)
        self.rig.kube.fail_next.append("apply_livesource")
        self.assertEqual(call(self.rig, "PUT", PATH, save(0))[0], 503)


    def test_expected_content_is_saved_and_removed_in_one_request(self) -> None:
        info = {"programs": [{"number": 1, "video": [{"pid": 256, "codec": "H.264", "width": 1920, "height": 1080}]}]}
        call(self.rig, "PUT", PATH, save(0))
        status, body = call(self.rig, "POST", PATH + "/expected", {"service_info": info})
        self.assertEqual((status, body["revision"], body["settings"]["contacts"]["encoder"]), (200, 2, "Example"))
        self.assertEqual(call(self.rig, "GET", PATH)[1]["settings"]["expected"]["programs"][0]["video"][0]["height"], 1080)
        self.assertEqual(call(self.rig, "DELETE", PATH + "/expected")[1]["settings"]["expected"], None)
        self.assertEqual(call(self.rig, "POST", "/api/channel-settings/zz/expected", {"service_info": info})[0], 404)
        self.assertEqual(call(self.rig, "POST", PATH + "/expected", {})[0], 400)


class MirrorTest(unittest.TestCase):
    def test_answered_by_the_registry_and_kept_by_the_follower(self) -> None:
        rig = MirrorRig([stream("a")])
        self.addCleanup(rig.close)
        self.assertEqual(call(rig, "PUT", PATH, save(0))[0], 200)
        self.assertEqual(call(rig, "GET", PATH)[1]["revision"], 1)
        info = {"programs": [{"number": 1, "audio": [{"pid": 257, "codec": "AC-3", "language": "eng"}]}]}
        self.assertEqual(call(rig, "POST", PATH + "/expected", {"service_info": info})[0], 200)
        self.assertEqual(call(rig, "DELETE", PATH + "/expected")[0], 200)
        self.assertEqual(call(rig, "GET", PATH)[1]["revision"], 3)
        self.assertEqual(call(rig, "PUT", PATH, save(3))[0], 200)
        self.assertEqual(call(rig, "POST", "/api/streams/a/enabled", {"enabled": True})[0], 200)
        self.assertEqual(call(rig, "GET", PATH)[1]["revision"], 4)


if __name__ == "__main__":
    unittest.main()
