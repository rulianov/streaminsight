"""/api/channel-profiles (2.6.0): the limits are saved as input settings (the CR spec), in primary and mirror mode."""
from __future__ import annotations

import unittest

from streamscope import profiles
from source_registry.crmap import cr_name

from .helpers import NS, stream
from .rigs import MirrorRig, PrimaryRig
from .test_channel_settings import call

PATH = "/api/channel-profiles/a"
VALUES = profiles.PROFILES[0]["values"]


def apply(revision: int, values=VALUES):
    return {"revision": revision, "profile": "dvb", "values": values}


class PrimaryTest(unittest.TestCase):
    def setUp(self) -> None:
        self.rig = PrimaryRig([stream("a")])
        self.addCleanup(self.rig.close)

    def spec(self) -> dict:
        return self.rig.kube.livesources[(NS, cr_name("a"))]["spec"]

    def test_apply_saves_the_spec_and_the_record(self) -> None:
        self.assertEqual(call(self.rig, "GET", "/api/channel-profiles")[1]["profiles"], list(profiles.PROFILES))
        self.assertEqual(call(self.rig, "GET", PATH)[1]["current"]["psi_profile"], "atsc")
        status, body = call(self.rig, "POST", PATH, apply(0))
        self.assertEqual((status, body["revision"], body["record"]["id"]), (200, 1, "dvb"), body)
        self.assertEqual({k: body["current"][k] for k in VALUES}, VALUES)
        self.assertEqual(self.spec()["limits"]["psiProfile"], "dvb")
        self.assertEqual(self.spec()["limits"]["bitrateTolerancePercent"], 10.0)
        self.assertEqual(self.spec()["displayName"], "A")
        read = call(self.rig, "GET", PATH)[1]
        self.assertEqual((read["current"], read["differs"]), (body["current"], []))

    def test_refusals_change_nothing(self) -> None:
        spec = dict(self.spec())
        self.assertEqual(call(self.rig, "GET", "/api/channel-profiles/zz")[0], 404)
        self.assertEqual(call(self.rig, "POST", "/api/channel-profiles/zz", apply(0))[0], 404)
        self.assertEqual(call(self.rig, "POST", PATH, apply(5))[0], 409)
        self.assertEqual(call(self.rig, "POST", PATH, apply(0, {"url": "udp://192.0.2.1:1"}))[0], 400)
        self.assertEqual(self.spec(), spec)


class MirrorTest(unittest.TestCase):
    def test_saved_through_legacy_core(self) -> None:
        rig = MirrorRig([stream("a")])
        self.addCleanup(rig.close)
        status, body = call(rig, "POST", PATH, apply(0))
        self.assertEqual(status, 200, body)
        saved = rig.legacy.streams()[0]
        self.assertEqual({k: saved[k] for k in VALUES}, VALUES)
        self.assertEqual({k: call(rig, "GET", PATH)[1]["current"][k] for k in VALUES}, VALUES)
        self.assertEqual(call(rig, "GET", PATH)[1]["revision"], 1)


if __name__ == "__main__":
    unittest.main()
