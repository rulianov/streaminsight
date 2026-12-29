"""2.8.0 where continuity errors come from (streamscope.link_loss): the rule, without a database."""
from __future__ import annotations

import unittest

from streamscope import link_loss as ll, service_state as ss
from streamscope.riststats import RistStats
from streamscope.srtstats import SrtStats

T = 100_020.0             # a whole minute
LATER = T + 10_000


def rows(seconds=range(-15, 16), errors=(0,), loss=14, stats=True, at: dict | None = None):
    """Samples of the seconds T+i: one CC error and ``loss`` lost TS packets in each of ``errors``; ``at`` overrides
    values of single seconds (names of `ll.ROW`)."""
    out, cc = [], 0
    for i in seconds:
        cc += i in errors
        row = dict(zip(ll.ROW, (T + i, cc, loss if i in errors else 0, 0, 0, 0,
                                0 if stats else None, 0 if stats else None, 20.0 if stats else None)))
        row.update((at or {}).get(i, {}))
        out.append(tuple(row[name] for name in ll.ROW))
    return out


def found(data, protocol="srt", minutes=None, now=LATER):
    return ll.error_seconds(data, protocol, minutes or {}, T - 1000, T + 1000, now)


def one(data, protocol="srt", minutes=None, now=LATER):
    [item] = found(data, protocol, minutes, now)
    return item["cause"], item["reason"]


NULLS = {"link_lost": None, "link_dropped": None, "link_rtt_ms": None}


class Table(unittest.TestCase):
    def test_every_row(self) -> None:
        dropped = {0: {"link_dropped": 3, "link_lost": 5}}
        self.assertEqual(one(rows(at={0: {"socket_drops": 1, **dropped[0]}})), ("monitor", ""))
        self.assertEqual(one(rows(at={-3: {"ses_flags": ss.NO_SIGNAL}, **dropped})), ("interrupted", ""))
        self.assertEqual(one(rows(seconds=[*range(-30, -9), *range(-3, 16)], at=dropped)), ("interrupted", ""))
        self.assertEqual(one(rows(at=dropped)), ("link", ""))
        self.assertEqual(one(rows(loss=200, at=dropped)), ("mixed", ""))
        self.assertEqual(one(rows()), ("source", ""))
        self.assertEqual(one(rows(stats=False, at={0: {"rtp_loss": 2}}), "rtp"), ("network", ""))
        self.assertEqual(one(rows(stats=False), "rtp"), ("source", ""))
        self.assertEqual(one(rows(stats=False), "udp"), ("unknown", "plain_udp"))
        self.assertEqual(one(rows(stats=False), ""), ("unknown", "no_channel_info"))
        self.assertEqual(one(rows(stats=False)), ("unknown", "no_statistics"))
        for protocol in ("udp", "rtp", ""):
            self.assertEqual(one(rows(stats=False, at={0: {"socket_drops": 1}}), protocol), ("monitor", ""))

    def test_old_gap_and_old_no_signal_do_not_interrupt(self) -> None:
        self.assertEqual(one(rows(at={-7: {"ses_flags": ss.NO_SIGNAL}})), ("source", ""))
        self.assertEqual(one(rows(seconds=[-30, *range(-7, 16)])), ("source", ""))

    def test_no_error_no_second(self) -> None:
        self.assertEqual(found(rows(errors=())), [])

    def test_mixed_is_more_than_twice_seven_per_packet(self) -> None:
        dropped = {0: {"link_dropped": 1}}
        self.assertEqual(one(rows(loss=14, at=dropped)), ("link", ""))
        self.assertEqual(one(rows(loss=15, at=dropped)), ("mixed", ""))

    def test_rist_as_srt(self) -> None:
        self.assertEqual(one(rows(at={1: {"link_dropped": 1}}), "rist"), ("link", ""))
        self.assertEqual(one(rows(), "rist"), ("source", ""))

    def test_rtp_gap_inside_srt(self) -> None:
        self.assertTrue(found(rows(at={i: {"rtp_loss": 4} for i in range(0, 16)}))[0]["rtp_gap"])
        self.assertFalse(found(rows())[0]["rtp_gap"])


class Window(unittest.TestCase):
    def test_both_edges(self) -> None:
        for second, cause in ((-3, "source"), (-2, "link"), (2, "link"), (3, "source")):
            with self.subTest(second=second):
                self.assertEqual(one(rows(at={second: {"link_dropped": 1}})), (cause, ""))

    def test_nulls_extend_to_the_next_report(self) -> None:
        silent = {i: NULLS for i in range(1, 6)}
        self.assertEqual(one(rows(at={**silent, 6: {"link_dropped": 2}})), ("link", ""))
        self.assertEqual(one(rows(at={**silent, 7: {"link_dropped": 2}})), ("source", ""))

    def test_the_extension_ends_after_ten_seconds(self) -> None:
        silent = {i: NULLS for i in range(1, 10)}
        self.assertEqual(one(rows(at={**silent, 10: {"link_dropped": 1}})), ("link", ""))
        silent = {i: NULLS for i in range(1, 11)}
        late = rows(at={**silent, 11: {"link_dropped": 1}})
        self.assertEqual(one(late), ("unknown", "no_statistics"))
        self.assertEqual(one(late, now=T + 12), ("unknown", "waiting"))

    def test_waiting(self) -> None:
        self.assertEqual(one(rows(seconds=range(-15, 2)), now=T + 1), ("unknown", "waiting"))
        self.assertEqual(one(rows(seconds=range(-15, 3)), now=T + 3), ("source", ""))
        # loss already counted needs no more waiting
        self.assertEqual(one(rows(seconds=range(-15, 1), at={0: {"link_dropped": 1}}), now=T + 1), ("link", ""))

    def test_minutes_for_data_without_link_values(self) -> None:
        minute = int((T - 2) // 60) * 60
        data = rows(stats=False)
        self.assertEqual(one(data, minutes={minute: (0, 25.0), minute + 60: (0, 30.0)}), ("source", ""))
        self.assertEqual(one(data, minutes={minute: (0, 25.0), minute + 60: (1, 30.0)}), ("unknown", "minute_only"))
        self.assertEqual(one(data, minutes={minute + 600: (0, 1.0)}), ("unknown", "no_statistics"))

    def test_receiver_restart_counts_in_full(self) -> None:
        data = rows(errors=(), at={**{i: {"cc_errors": 100} for i in range(-15, 0)},
                                   **{i: {"cc_errors": 3} for i in range(0, 16)}})
        [item] = found(data)
        self.assertEqual((item["cc"], item["t"]), (3, T))


class Events(unittest.TestCase):
    def test_merge_at_ten_but_not_eleven_seconds(self) -> None:
        span = range(-15, 40)
        [event] = ll.events(found(rows(seconds=span, errors=(0, 10))))
        self.assertEqual((event["start"], event["end"], event["seconds"], event["cc"], event["lost_ts"]),
                         (T - 1, T + 10, 2, 2, 28))
        self.assertEqual(len(ll.events(found(rows(seconds=span, errors=(0, 11))))), 2)

    def test_other_cause_splits_and_shared_samples_count_once(self) -> None:
        items = ll.events(found(rows(errors=(0, 1, 6), at={1: {"link_dropped": 2, "link_lost": 3, "link_rtt_ms": 31.5}})))
        self.assertEqual([e["cause"] for e in items], ["link", "source"])
        self.assertEqual((items[0]["link_dropped"], items[0]["link_lost"], items[0]["rtt_max_ms"]), (2, 3, 31.5))
        self.assertEqual((items[1]["link_dropped"], items[1]["link_lost"]), (0, 0))
        self.assertEqual(set(items[0]), {"start", "end", "cause", "reason", "seconds", "cc", "lost_ts", "link_lost",
                                         "link_dropped", "rtt_max_ms", "rtp_gap"})


class Columns(unittest.TestCase):
    def test_no_value_is_not_zero(self) -> None:
        for point in (None, {}, {"connected": False, "packetsDropped": 0},
                      {"connected": True, "stale": True, "packetsDropped": 0}):
            self.assertEqual(ll.columns(point), (None, None, None))
        self.assertEqual(ll.columns({"connected": True, "packetsLost": "x", "packetsDropped": -1, "rtt_ms": float("nan")}),
                         (None, None, None))

    def test_points_of_both_receivers(self) -> None:
        srt = SrtStats()
        srt.feed({"sid": 1, "recv": {"packets": 100, "packetsLost": 4, "packetsDropped": 2}, "link": {"rtt": 21.5}})
        srt.tick(T)
        self.assertEqual(ll.columns(srt.latest_point()), (4, 2, 21.5))
        srt.tick(T + 1)                                              # no report in this second
        self.assertEqual(ll.columns(srt.latest_point()), (None, None, None))
        rist = RistStats()
        rist.feed({"flow_id": 1, "stats": {"missing": 7, "lost": 1}, "peers": [{"stats": {"rtt": 9}}]})
        rist.tick(T, 1000)
        self.assertEqual(ll.columns(rist.latest_point()), (7, 1, 9.0))

    def test_protocol_of_the_address(self) -> None:
        for url, protocol in (("srt://192.0.2.1:9000", "srt"), ("RIST://0.0.0.0:8000", "rist"), ("rtp://@192.0.2.9:5000", "rtp"),
                              ("udp://239.0.0.1:1234", "udp"), ("http://example.org/", ""), ("", ""), (None, "")):
            self.assertEqual(ll.protocol_of(url), protocol)


class Reading(unittest.TestCase):
    def test_ranges_are_joined_and_bounded(self) -> None:
        self.assertEqual(ll.read_ranges([100.0, 130.0, 500.0]), [(88.0, 141.0), (488.0, 511.0)])
        many = ll.read_ranges([1000.0 * i for i in range(5000)])
        self.assertLessEqual(len(many), ll.MAX_RANGES)
        self.assertLessEqual(many[0][0], 0.0)
        self.assertGreaterEqual(many[-1][1], 4_999_000.0)


if __name__ == "__main__":
    unittest.main()
