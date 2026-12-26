"""2.4.0: `content.differences` is composed from the LiveSource settings annotation and the probe's `service_info`."""
import json
import unittest

from streamscope import channel_settings

from health_service.selection import SourceFeed, compose, with_content

from .fakes import cr
from .test_selection import NOW, probe_entry

INFO = {"programs": [{"number": 1, "video": [{"pid": 256, "codec": "H.264", "width": 720, "height": 576}], "audio": [],
                      "captions": False, "scte35": False}]}


def annotation(width, height):
    expected = {"programs": [{**INFO["programs"][0], "video": [{**INFO["programs"][0]["video"][0], "width": width, "height": height}]}]}
    return channel_settings.encode(1, channel_settings.merge(channel_settings.empty(), {"expected": expected}))


class Content(unittest.TestCase):
    def row(self, settings=None):
        source = cr("a", "A", record="probe", engine="probe")
        if settings:
            source["metadata"]["annotations"][channel_settings.ANNOTATION] = settings
        feed = SourceFeed(clock=lambda: NOW)
        feed.on_state("a", probe_entry(service_info=INFO))
        return compose([source], feed, NOW)[0]

    def test_differences_from_the_annotation(self):
        row = self.row(annotation(1920, 1080))
        got = with_content(row["settings"], row["public"])
        self.assertEqual(got["service_info"], INFO)
        self.assertEqual([d["code"] for d in got["content"]["differences"]], ["video_resolution"])
        self.assertNotIn("state", got["content"])
        self.assertNotIn("content", row["public"])              # the composed row is not changed
        json.dumps(got)

    def test_matching_and_without_saved_state(self):
        row = self.row(annotation(720, 576))
        self.assertEqual(with_content(row["settings"], row["public"])["content"], {"v": 1, "differences": []})
        for settings in (None, "not json"):
            row = self.row(settings)
            self.assertNotIn("content", with_content(row["settings"], {**row["public"], "content": {"differences": []}}))
        checks = {"v": 1, "state": "ok", "reason": ""}          # what the picture and sound checks report stays
        row = self.row(annotation(1920, 1080))
        got = with_content(row["settings"], {**row["public"], "content": checks})["content"]
        self.assertEqual((got["state"], len(got["differences"])), ("ok", 1))
        self.assertEqual(with_content(None, {**row["public"], "content": checks})["content"], checks)


if __name__ == "__main__":
    unittest.main()
