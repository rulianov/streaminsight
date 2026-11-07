"""Decoder: probe and bridge messages into ops, shadow handling, poison messages (no database)."""
from __future__ import annotations

import json
import unittest

from metrics_service import log as ms_log
from metrics_service.ingest import BadEvent, Delivered, decode

ms_log.QUIET = True
ROW = {"ts": 100.5, "bitrate_bps": 1.0, "packets": 1, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 1.0}


def env(schema, source_id, data, producer="probe-worker@1.0.0", ts=100.5):
    return {"schema": schema, "v": 1, "id": "i", "ts": ts, "source_id": source_id, "producer": producer, "data": data}


def msg(subject, body, seq=1, headers=None):
    return Delivered(subject, seq, json.dumps(body).encode(), headers)


class Decode(unittest.TestCase):
    def test_probe_sample(self):
        op = decode(msg("si.v1.telemetry.sample.A", env("si.telemetry.sample", "A", {"origin": "probe", "shadow": False, "active": True, "boot": "b1",
                                                                                   "seq": 3, "row": ROW, "srt": None})))
        self.assertEqual((op["op"], op["origin"], op["source_id"], op["ts"], op["active"], op["boot"]), ("sample", 2, "A", 100.5, True, "b1"))

    def test_shadow_by_header_is_not_decoded(self):
        op = decode(Delivered("si.v1.telemetry.sample.A", 9, b"not json at all", {"Si-Shadow": "true"}))
        self.assertEqual(op, {"op": "shadow", "seq": 9})

    def test_shadow_by_flag(self):
        for kind, schema in (("sample", "si.telemetry.sample"), ("pid", "si.telemetry.pid")):
            op = decode(msg(f"si.v1.telemetry.{kind}.A", env(schema, "A", {"origin": "probe", "shadow": True, "active": True})))
            self.assertEqual(op["op"], "shadow")

    def test_legacy_sample_pid_srt_and_sync(self):
        b = "legacy-bridge@1.2.0"
        op = decode(msg("si.v1.telemetry.sample.A", env("si.telemetry.sample", "A", {"origin": "legacy", "shadow": False, "active": True, "row": ROW}, b)))
        self.assertEqual((op["op"], op["origin"]), ("sample", 1))
        op = decode(msg("si.v1.telemetry.pid._", env("si.telemetry.pid", "we.ird id", {"origin": "legacy", "shadow": False, "ts": 60.0,
                                                                                       "rates": {"256": 10.5, "257": None}}, b)))
        self.assertEqual((op["op"], op["source_id"], op["rates"]), ("pid", "we.ird id", [(256, 10.5)]))
        srt = {"origin": "legacy", "shadow": False, "ts": 60.0, "samples": 3, "rtt_sum": 1.5, "rtt_n": 2, "rtt_min": None, "rtt_max": 1.0,
               "buffer_sum": 1.0, "latency_sum": 2.0, "rate_sum": 3.0, "packets_unique": 1, "packets_lost": 0, "packets_dropped": 0,
               "packets_retransmitted": 0, "packets_belated": 0}
        op = decode(msg("si.v1.telemetry.srt.A", env("si.telemetry.srt", "A", srt, b)))
        self.assertEqual((op["op"], op["values"]["samples"], op["values"]["rtt_min"]), ("srt", 3, None))
        sync = {"origin": "legacy", "table": "pid_metrics", "stream_id": "A", "from_ts": 0.0, "to_ts": 3600.0, "request_id": "r", "part": 1, "parts": 1,
                "rows": [[10.0, 1, 2.0]]}
        op = decode(msg("si.v1.telemetry.sync", env("si.telemetry.sync", "legacy-core", sync, b)))
        self.assertEqual((op["op"], op["table"], op["source_id"]), ("sync", "pid_metrics", "A"))

    def test_unknown_subjects_are_ignored(self):
        for subject in ("si.v1.telemetry.other.A", "si.v1.telemetry.sample", "si.v1.telemetry.sample.A.B", "si.v1.alarm.raised"):
            self.assertIsNone(decode(Delivered(subject, 1, b"{}")))

    def test_poison_messages(self):
        good = {"origin": "probe", "shadow": False, "active": True, "boot": "b", "row": ROW}
        bad = [
            Delivered("si.v1.telemetry.sample.A", 1, b"{"),
            msg("si.v1.telemetry.sample.A", {"v": 2}),
            msg("si.v1.telemetry.sample.A", env("si.telemetry.pid", "A", good)),
            msg("si.v1.telemetry.sample.A", env("si.telemetry.sample", "A", good, "evil@1")),
            msg("si.v1.telemetry.sample.A", env("si.telemetry.sample", "", good)),
            msg("si.v1.telemetry.sample.A", env("si.telemetry.sample", "A", {**good, "row": {**ROW, "ts": float("nan")}})),
            msg("si.v1.telemetry.sample.A", env("si.telemetry.sample", "A", {**good, "active": "yes"})),
            msg("si.v1.telemetry.sample.A", env("si.telemetry.sample", "A", {k: v for k, v in good.items() if k != "row"})),
            msg("si.v1.telemetry.srt.A", env("si.telemetry.srt", "A", {"origin": "probe", "shadow": False, "ts": 1.0})),
            msg("si.v1.telemetry.sync", env("si.telemetry.sync", "x", {"origin": "legacy", "table": "alarms"}, "legacy-bridge@1")),
            msg("si.v1.telemetry.sync", env("si.telemetry.sync", "x", {"origin": "legacy", "table": "metrics", "stream_id": "A", "from_ts": 0, "to_ts": 1,
                                                                        "part": 1, "parts": 1, "rows": [[1.0]]}, "legacy-bridge@1")),
        ]
        for m in bad:
            with self.assertRaises(BadEvent, msg=m.data[:80]):
                decode(m)


if __name__ == "__main__":
    unittest.main()
