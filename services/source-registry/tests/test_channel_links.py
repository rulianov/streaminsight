"""/api/channel-links and /api/channel-markers (2.7.0): from the LiveSource annotations."""
from __future__ import annotations

import unittest

from .test_channel_settings import call, save
from .helpers import stream
from .rigs import MirrorRig, PrimaryRig

SETTINGS = {"revision": 0, "settings": {"links": {"items": [{"stream_id": "b", "relation": "backup"},
                                                            {"stream_id": "gone", "relation": "downstream"}]},
                                        "markers": {"no_marker_h": 6}}}


class LinksTest(unittest.TestCase):
    def test_both_modes(self) -> None:
        for rig_type in (PrimaryRig, MirrorRig):
            with self.subTest(rig_type.__name__):
                rig = rig_type([stream("a"), stream("b")])
                self.addCleanup(rig.close)
                self.assertEqual(call(rig, "GET", "/api/channel-links"), (200, {"v": 1, "links": []}))
                self.assertEqual(call(rig, "PUT", "/api/channel-settings/a", SETTINGS)[0], 200)
                self.assertEqual(call(rig, "GET", "/api/channel-links")[1]["links"],
                                 [{"stream_id": "a", "other": "b", "relation": "backup"}])
                self.assertEqual(call(rig, "GET", "/api/channel-markers")[1]["markers"],
                                 {"a": {"v": 1, "no_marker_h": 6, "no_return_s": None, "overrun_s": None}})


if __name__ == "__main__":
    unittest.main()
