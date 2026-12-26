"""record_content_changes: the CONTENT_CHANGED record of the single application and of a Kubernetes probe."""
from __future__ import annotations

import unittest

from streamscope.monitor import record_content_changes


class Store:
    def __init__(self):
        self.alarms = []

    def alarm(self, stream_id, priority, code, message, pid=None, value=None, timestamp=None):
        self.alarms.append((stream_id, priority, code, message, pid, timestamp))


def item(*keys):
    return {"id": "a", "content": {"v": 1, "differences": [{"key": k, "text": f"{k}.", "pid": 256} for k in keys]}}


class RecordTest(unittest.TestCase):
    def test_seen_twice_and_once_per_change(self):
        store, keys = Store(), {}
        for now, streams in enumerate([[item("x")], [item("x")], [item("x")], [{"id": "a"}], [item("x")],
                                       [item()], [item("x")], [item("x")]]):
            record_content_changes(keys, streams, store, now)
        self.assertEqual(store.alarms, [("a", 2, "CONTENT_CHANGED", "x.", 256, 1), ("a", 2, "CONTENT_CHANGED", "x.", 256, 7)])
        record_content_changes(keys, [], store, 9)
        self.assertEqual(keys, {})


if __name__ == "__main__":
    unittest.main()
