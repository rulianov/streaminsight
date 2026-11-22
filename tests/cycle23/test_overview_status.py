"""Cycle 23 W4: Overview truthfulness. Server: /api/status `lite`, `cc_errors_15m` / `sync_errors_15m` from stored metric deltas,
`telemetry_drops_recent`, `server_time`. UI: the REAL app.js functions (extracted, run with node) for Degraded vs monitoring problems
(U1), signal loss judged at the snapshot time and the stale-data text (U2), the 15 min CC counter (U3/23.4), per-input chart limits (A13),
the SRT/RIST n/a rules (U9), request deadlines, and the SCTE-35 row shape (same as psi.scte35_brief)."""
from __future__ import annotations

import base64
import json
import re
import shutil
import subprocess
import tempfile
import threading
import time
import types
import unittest
from pathlib import Path

from streamscope import psi
from streamscope.health import TelemetryLossTracker
from streamscope.monitor import MonitorManager
from streamscope.store import Store

ROOT = Path(__file__).resolve().parents[2]
STATIC = ROOT / "src/streamscope/static"
JS = (STATIC / "app.js").read_text()
INDEX = (STATIC / "index.html").read_text()
CSS = (STATIC / "styles.css").read_text()


def block(name: str) -> str:
    """Source of `function name(...) {...}` or `const name = ...;` from app.js (brace matching, as tests/cycle19)."""
    m = re.search(rf"^(async function {name}\(|function {name}\(|const {name} =\s)", JS, re.M)
    if not m:
        raise AssertionError(f"{name} not found in app.js")
    i, depth, opened = m.start(), 0, False
    is_function = "function" in m.group(1)
    while i < len(JS):
        ch = JS[i]
        if ch in "({[":
            depth += 1
            opened = True
        elif ch in ")}]":
            depth -= 1
        if depth == 0 and ((is_function and opened and ch == "}") or (not is_function and ch == ";")):
            return JS[m.start():i + 1]
        i += 1
    raise AssertionError(f"unterminated {name}")


NAMES = ("fmtNum", "fmtSec", "hex", "clockOptions", "fmtClock", "fmtTime", "NET_LIMITS", "STATUS", "STALE_AFTER_MS", "statusNow",
         "SIGNAL_LOSS_S", "hasSignalLoss", "isSrt", "linkName", "fmtAgo", "inputProblems", "monitoringProblems", "isDegraded",
         "isAttention", "attentionRank", "ccErrors", "LINK_NA", "LINK_NA_TEXT", "netLimit", "staleText", "API_SLOW", "apiTimeout",
         "SCTE_SEG_OUT", "scteSegments", "scteSegType", "scteDirection", "scteSummary")
PRELUDE = "let clockFormat = '24';\n" + "\n".join(block(n) for n in NAMES)


def node(expr: str, setup: str = ""):
    if not shutil.which("node"):
        raise unittest.SkipTest("node not available")
    script = PRELUDE + "\n" + setup + f"\nprocess.stdout.write(JSON.stringify({expr}));\n"
    out = subprocess.run(["node", "-e", script], capture_output=True, text=True, timeout=30)
    if out.returncode:
        raise AssertionError(out.stderr)
    return json.loads(out.stdout)


NOW = 1_795_400_000.0


def stream(**kw):
    base = {"id": "la", "name": "La", "url": "udp://239.1.1.1:5000", "status": "running", "last_packet_at": NOW - 0.2, "snapshot_age_s": 0.3,
            "metrics": {"bitrate_bps": 10e6, "mlr_pps": 0, "socket_drops": 0, "cc_errors": 991, "receiver_lag_ms": 3},
            "active_alarms": [], "telemetry_drops": 16, "telemetry_drops_recent": 0}
    base.update(kw)
    return base


def judge(s: dict, now: float = NOW) -> dict:
    return node(f"(() => {{ STATUS.serverTime = {now}; const s = {json.dumps(s)}; return {{input: inputProblems(s), monitoring: "
                f"monitoringProblems(s), degraded: isDegraded(s), attention: isAttention(s), rank: attentionRank(s)}}; }})()")


class Degraded(unittest.TestCase):
    """U1: one shared predicate; a lifetime telemetry counter never makes an input Degraded or Attention."""

    def test_the_lab_case_is_healthy(self):
        self.assertEqual(judge(stream()), {"input": [], "monitoring": [], "degraded": False, "attention": False, "rank": 0})

    def test_recent_telemetry_loss_is_a_monitoring_problem_only(self):
        r = judge(stream(telemetry_drops_recent=3))
        self.assertEqual((r["degraded"], r["attention"], r["rank"]), (False, True, 1))
        self.assertEqual(r["monitoring"], ["3 receiver update(s) lost in the last 10 min"])

    def test_old_server_without_the_recent_count_has_no_telemetry_rule(self):
        s = stream()
        del s["telemetry_drops_recent"]
        self.assertFalse(judge(s)["attention"])

    def test_input_problems(self):
        cases = {
            "loss": (stream(metrics={"mlr_pps": 4.5}), "4.5 TS packets lost/s"),
            "kernel": (stream(metrics={"socket_drops": 2}), "2 datagram(s) dropped by the kernel in the last second"),
            "signal": (stream(last_packet_at=NOW - 60), "signal loss: no TS packets for 60 s"),
            "never": (stream(last_packet_at=None), "signal loss: no TS packets received yet"),
            "failed": (stream(status="failed"), "receiver failed"),
            "reconnecting": (stream(status="reconnecting", reconnects=4), "reconnecting (4)"),
            "p1": (stream(active_alarms=[{"code": "CC_ERROR", "priority": 1, "pid": 256}, {"code": "PTS_ERROR", "priority": 2}]),
                   "1 active P1 alarm"),
        }
        for name, (s, text) in cases.items():
            with self.subTest(name):
                r = judge(s)
                self.assertEqual((r["input"], r["degraded"], r["rank"]), ([text], True, 2))

    def test_a_p2_alarm_alone_is_not_degraded(self):
        self.assertFalse(judge(stream(active_alarms=[{"code": "PTS_ERROR", "priority": 2}]))["attention"])

    def test_unresponsive_and_lag_are_monitoring(self):
        r = judge(stream(status="unresponsive", snapshot_age_s=42, metrics={"receiver_lag_ms": 900}))
        self.assertEqual(r["monitoring"], ["receiver status is stale (42 s old)", "receiver 900 ms behind"])
        self.assertFalse(r["degraded"])

    def test_disabled_inputs_have_no_problems(self):
        self.assertEqual(judge(stream(status="disabled", last_packet_at=None))["attention"], False)


class SignalLossAndStale(unittest.TestCase):
    """U2 and C2: signal loss is judged at the snapshot time, widened by the snapshot age; stale data is said, not hidden."""

    def test_judged_at_the_snapshot_time_not_the_browser_clock(self):
        s = stream(last_packet_at=NOW - 1)
        self.assertFalse(node(f"(STATUS.serverTime = {NOW}, hasSignalLoss({json.dumps(s)}))"))
        # the browser clock 10 minutes later with no new status: still the snapshot's verdict
        self.assertFalse(node(f"(STATUS.serverTime = {NOW}, hasSignalLoss({json.dumps(s)}))", f"Date.now = () => {(NOW + 600) * 1000};"))

    def test_snapshot_age_widens_the_threshold(self):
        s = stream(last_packet_at=NOW - 6, snapshot_age_s=4)
        self.assertFalse(node(f"(STATUS.serverTime = {NOW}, hasSignalLoss({json.dumps(s)}))"))
        s["snapshot_age_s"] = 0.5
        self.assertTrue(node(f"(STATUS.serverTime = {NOW}, hasSignalLoss({json.dumps(s)}))"))
        s["snapshot_age_s"] = 60                                            # capped at 5 s
        s["last_packet_at"] = NOW - 9
        self.assertTrue(node(f"(STATUS.serverTime = {NOW}, hasSignalLoss({json.dumps(s)}))"))

    def test_stale_text(self):
        t0 = NOW * 1000
        fresh = node(f"(STATUS.okAt = {t0}, staleText({t0 + 14000}))")
        self.assertEqual(fresh, "")
        stale = node(f"(STATUS.okAt = {t0}, STATUS.error = 'No answer from the server within 15 s (/api/status)', staleText({t0 + 42000}))")
        self.assertIn("Live data is stale", stale)
        self.assertIn("(42 s ago)", stale)
        self.assertIn("No answer from the server within 15 s", stale)
        never = node(f"(STATUS.okAt = 0, STATUS.startedAt = {t0}, staleText({t0 + 20000}))")
        self.assertTrue(never.startswith("No live data yet"))

    def test_request_deadlines(self):
        cases = {"/api/status?lite=1": 15000, "/api/notifications": 15000, "/api/analysis/44": 60000, "/api/alarms/summary?minutes=1440": 60000,
                 "/api/streams/la/series?seconds=900": 60000, "/api/streams/la/thumbnail": 15000, "/api/scte35?fields=summary": 60000,
                 "/api/health?range=900": 60000}
        for path, ms in cases.items():
            with self.subTest(path):
                self.assertEqual(node(f"apiTimeout({json.dumps(path)}, 'GET')"), ms)
        self.assertEqual(node("apiTimeout('/api/streams', 'POST')"), 0)
        self.assertEqual(node("apiTimeout('/api/streams', 'POST', 5000)"), 5000)


class Counters(unittest.TestCase):
    def test_cards_show_the_15_minute_count_with_the_total_in_the_title(self):
        r = node(f"ccErrors({json.dumps(stream(cc_errors_15m=0))})")
        self.assertEqual(r, {"label": "CC errors · 15 min", "value": 0, "warn": False,
                             "title": "0 in the last 15 min · 991 since the receiver started"})
        self.assertTrue(node(f"ccErrors({json.dumps(stream(cc_errors_15m=3))}).warn"))
        old = node(f"ccErrors({json.dumps(stream())})")
        self.assertEqual((old["label"], old["value"], old["warn"]), ("CC errors", 991, True))

    def test_per_input_limits_and_link_inputs(self):
        s = stream(df_limit_ms=80, pcr_jitter_limit_ms=10)
        self.assertEqual(node(f"[netLimit('df_ms', {json.dumps(s)}), netLimit('pcr_oj_ms', {json.dumps(s)}), netLimit('pcr_drift_ppm', null), "
                              "netLimit('df_ms', null)]"), [80, 10, 30, 50])
        self.assertTrue(node("isSrt({url: 'rist://1.2.3.4:5000'}) && LINK_NA.has('df_ms') && !LINK_NA.has('loss_ts_packets')"))


class ScteRowShape(unittest.TestCase):
    def test_js_summary_equals_psi_brief(self):
        sections = [base64.b64decode("/DA0AAAAAAAA///wBQb+cr0AUAAeAhxDVUVJSAAAjn/PAAGlmbAICAAAAAAsoKGKNAIAmsnRfg=="),
                    bytes.fromhex("fc302000000000000000fff00f05000000007ffffe014973d8000c000000004da818e9")]
        events = []
        for section in sections:
            event = psi.decode_scte35(section)
            event.update({"pid": 500, "packet": 7, "stream_time_s": 1.5, "summary": {"preroll_s": 4.0}})
            events.append(event)
        events.append({"command": "time_signal", "descriptors": [{"tag": 2, "segmentation_type_hex": "0x23", "segmentation_type": "Break End",
                                                                   "segmentation_event_id": 9, "segmentation_duration_s": 30.0}]})
        js = node(f"{json.dumps(events)}.map(scteSummary)")
        for event, row in zip(events, js):
            brief = psi.scte35_brief({"id": 1, "ts": 2, "stream_id": "s", "command": event["command"], "data": event})
            for key in ("id", "ts", "stream_id"):
                brief.pop(key)
            self.assertEqual(row, brief)


class Markup(unittest.TestCase):
    def test_stale_banner_and_degraded_note(self):
        self.assertIn('id="stale-banner" class="stale-banner hidden" role="status"', INDEX)
        self.assertIn('id="fleet-degraded-note"', INDEX)
        for rule in (".stale-banner", ".reason-input", ".reason-monitoring", ".active-alarm", ".detail-status.warn"):
            self.assertIn(rule, CSS)

    def test_the_overview_refresh_is_lite_and_details_is_full(self):
        self.assertIn("api('/api/status?lite=1')", JS)
        self.assertIn("applyStatus(await api('/api/status'))", block("openStreamDetails"))


# ---------------------------------------------------------------------------------------------------------------- server side
class ErrorWindows(unittest.TestCase):
    def test_deltas_with_a_receiver_restart(self):
        store = Store(Path(tempfile.mkdtemp(prefix="c23w4-")) / "s.db")
        now = time.time()
        sample = {"bitrate_bps": 1, "packets": 1, "tei_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 0}
        series = [(now - 1000, 50, 0), (now - 890, 100, 1), (now - 880, 104, 1), (now - 870, 104, 3), (now - 860, 2, 0), (now - 850, 7, 0),
                  (now - 10, 7, 1)]
        for ts, cc, sync in series:
            store.metric("la", {**sample, "sampled_at": ts, "cc_errors": cc, "sync_errors": sync})
        store.metric("quiet", {**sample, "sampled_at": now - 5, "cc_errors": 5, "sync_errors": 0})
        counts = store.error_windows(["la", "quiet", "none"], now - 900)
        # from the first sample in the window (100): +4, +0, reset -> 2, +5, +0 = 11; sync: 0, +2, reset -> 0, 0, +1 = 3
        self.assertEqual(counts, {"la": {"cc_errors": 11, "sync_errors": 3}, "quiet": {"cc_errors": 0, "sync_errors": 0}})


class StatusPayload(unittest.TestCase):
    def manager(self, streams):
        stub = types.SimpleNamespace()
        stub.lock = threading.Lock()
        stub.store = types.SimpleNamespace(retention_days=30, error_windows=lambda ids, since: {"la": {"cc_errors": 4, "sync_errors": 1}})
        tracker = TelemetryLossTracker(600)
        tracker.observe([{"id": "la", "telemetry_drops": 16}], time.time() - 30)
        tracker.observe([{"id": "la", "telemetry_drops": 19}], time.time() - 20)
        stub.health_sampler = types.SimpleNamespace(telemetry=tracker)
        stub.streams = lambda: [dict(s) for s in streams]
        stub.ERROR_WINDOW_S, stub.LITE_METRICS, stub.LITE_STATE = MonitorManager.ERROR_WINDOW_S, MonitorManager.LITE_METRICS, MonitorManager.LITE_STATE
        stub._error_windows = MonitorManager._error_windows.__get__(stub)
        return MonitorManager.status.__get__(stub)

    STREAMS = [{"id": "la", "status": "running", "pid_names": {"256": "video"},
                "metrics": {"bitrate_bps": 1, "pid_packets": {"256": 10, "257": 0, "258": 3}, "pes_timing": {"256": {}}, "error_pids": {},
                            "cc_errors": 9}},
               {"id": "off", "status": "disabled"}]

    def test_full_and_lite(self):
        status = self.manager(self.STREAMS)
        full = status()
        la = full["streams"][0]
        self.assertEqual((la["cc_errors_15m"], la["sync_errors_15m"], la["telemetry_drops_recent"]), (4, 1, 3))
        self.assertIn("pid_packets", la["metrics"])
        self.assertIn("pid_names", la)
        self.assertEqual((full["telemetry_window_s"], full["error_window_s"], full["lite"]), (600.0, 900, False))
        self.assertAlmostEqual(full["server_time"], time.time(), delta=5)
        self.assertNotIn("cc_errors_15m", full["streams"][1])
        lite = status(lite=True)["streams"][0]
        for key in ("pid_packets", "pes_timing", "error_pids"):
            self.assertNotIn(key, lite["metrics"])
        self.assertNotIn("pid_names", lite)
        self.assertEqual((lite["metrics"]["pid_active"], lite["metrics"]["cc_errors"]), (2, 9))
        self.assertIn("pid_packets", self.STREAMS[0]["metrics"])          # the worker's own state is not modified

    def test_a_store_failure_does_not_break_the_status(self):
        status = self.manager(self.STREAMS)
        status.__self__.store.error_windows = lambda ids, since: 1 / 0
        self.assertNotIn("cc_errors_15m", status()["streams"][0])


if __name__ == "__main__":
    unittest.main()
