"""2.4.0 content messages on PostgreSQL: one per fault, one when it ends, kept across a take-over; mutes are respected."""
from __future__ import annotations

from .helpers import SLACK, StackTest, needs_db


@needs_db
class Content(StackTest):
    def setUp(self) -> None:
        super().setUp()
        self.h.notifier.save({"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
                              "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}],
                              "rules": [{"name": "Ops", "channels": ["aaaaaaaa"], "priorities": [1], "input_state": True,
                                         "health": False, "resolved": True, "repeat_window_s": 0}]})
        self.stream = {"id": "a", "name": "Example", "status": "running", "enabled": True}
        self.h.streams.append(self.stream)
        self.run_for(40)

    def run_for(self, seconds: int, state: str = "ok", black_since: float | None = None) -> None:
        for _ in range(seconds // 2):
            self.stream["last_packet_at"] = self.h.now + 2
            self.stream["content"] = {"v": 1, "state": state, "black_since": black_since, "frozen_since": None,
                                      "silent_since": None, "reason": ""}
            self.h.tick(2)

    def test_once_and_ended_across_a_take_over(self) -> None:
        self.h.alarm(stream="a", code="BLACK_PICTURE")                    # the stored alarm itself sends nothing
        self.run_for(40, "fault", self.h.now)
        self.assertEqual(len(self.h.sent), 1)
        self.assertIn("Black picture", self.h.texts()[0])
        self.h.dispatcher.takeover()                                      # state is read back from PostgreSQL
        self.h.sender = self.h.dispatcher.sender
        self.run_for(40, "fault", self.h.now - 40)
        self.assertEqual(len(self.h.sent), 1)
        self.run_for(10)
        self.assertEqual(len(self.h.sent), 2)
        self.assertIn("Black picture — ended", self.h.texts()[1])

    def test_mute(self) -> None:
        self.h.dispatcher.engine.muted = {"a": self.h.now + 1000}
        self.h.dispatcher.engine.silent = lambda sid, now: True
        self.run_for(40, "fault", self.h.now)
        self.assertEqual(self.h.sent, [])
