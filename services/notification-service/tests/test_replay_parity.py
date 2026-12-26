"""Gate G2: offline replay parity. 23 scripted scenarios run on the UNMODIFIED monolith `Notifier` (`threaded=False`, fake clock; imported from ./src) and on the
service `Engine` with the same fake clock. The sequence of `(url, json.dumps(body))` must be identical, scenario by scenario. No database needed."""
from __future__ import annotations

import json
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from notification_service import tzclock
from notification_service.engine import Engine
from notification_service.notify_vendored import ALARMS, HEALTH, normalise
from notification_service.sender import TELEGRAM_URL

try:
    from streamscope.notify import Notifier
except ImportError:                                             # pragma: no cover
    Notifier = None

TEAMS = "https://prod-12.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?sig=SECRETSIG"
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"
T0 = 1_700_000_000.0


def channels() -> list[dict[str, Any]]:
    return [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK},
            {"id": "bbbbbbbb", "type": "teams", "name": "Teams", "url": TEAMS},
            {"id": "cccccccc", "type": "telegram", "name": "TG", "bot_token": TOKEN, "chat_id": "-100123", "thread_id": "9"}]


def rule(**kw: Any) -> dict[str, Any]:
    base = {"name": "Ops", "channels": ["aaaaaaaa"], "priorities": [1, 2, 3], "repeat_window_s": 0, "input_state": False, "health": False}
    return {**base, **kw}


def cfg(*rules: dict[str, Any], **kw: Any) -> dict[str, Any]:
    return {"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10, "channels": channels(), "rules": list(rules) or [rule()], **kw}


def alarm(stream="hbo", priority=1, code="CC_error", message="CC discontinuity", pid=256, dt=0.0) -> tuple:
    return ("alarm", {"stream_id": stream, "priority": priority, "code": code, "message": message, "pid": pid, "value": None, "dt": dt})


def event(severity, code, message="m", dt=0.0) -> tuple:
    return ("event", {"severity": severity, "source": "disk", "code": code, "message": message, "dt": dt})


def tick(seconds=0.0) -> tuple:
    return ("tick", seconds)


def streams(*items) -> tuple:
    return ("streams", list(items))


def stream(sid="hbo", name="HBO East", status="running", last=None, enabled=True, error=None) -> dict[str, Any]:
    return {"id": sid, "name": name, "enabled": enabled, "status": status, "last_packet_at": last, "error": error}


def scenarios() -> dict[str, tuple[dict[str, Any], list[tuple]]]:
    s: dict[str, tuple[dict[str, Any], list[tuple]]] = {}
    s["01 every alarm code and priority"] = (cfg(), [step for code, (p, _l) in ALARMS.items() for step in (alarm(stream="s" + code[:3], priority=p, code=code), tick(1))])
    s["02 unknown code and priority 4"] = (cfg(rule(priorities=[1, 2, 3, 4], codes=["WEIRD"])), [alarm(priority=4, code="WEIRD"), tick(1), alarm(priority=3, code="BITRATE"), tick(1)])
    s["03 health stateful recovery"] = (cfg(rule(alarms=False, priorities=[], health=True, health_min_severity="info")),
                                        [event("warning", c) for c in ("HIGH_CPU", "DISK_LOW", "NIC_DOWN")] + [tick(1), event("info", "HIGH_CPU_OK"), event("info", "DISK_LOW_OK"), tick(1)])
    s["04 health non-stateful, unknown code, recovery without problem"] = (
        cfg(rule(alarms=False, priorities=[], health=True, health_min_severity="info")),
        [event("info", "SERVICE_START"), event("critical", "SERVICE_CRASH", "x" * 400), event("warning", "MY_CODE"), event("info", "MY_CODE_OK"), event("warning", "SWAP_IN_USE_OK"), tick(1)])
    s["05 health minimum severity critical"] = (cfg(rule(alarms=False, priorities=[], health=True, health_min_severity="critical")),
                                                [event("warning", "HIGH_MEMORY"), event("critical", "OOM_KILL"), event("bogus", "HOST_REBOOT"), tick(1)])
    down = stream(last=T0 + 29.0)
    s["06 input down and restored"] = (cfg(rule(alarms=False, priorities=[], input_state=True, resolved=True)),
                                       [streams(stream(last=T0 + 31.0)), tick(31)] + [x for i in range(40) for x in (tick(1), streams(stream(last=T0 + 31.0)))]
                                       + [x for i in range(12) for x in (tick(1), streams(stream(last=T0 + 31.0 + 40 + i + 1)))])
    flap = []
    for i in range(6):
        flap += [streams(stream(status="running", last=None)), tick(20), streams(stream(status="running", last=None)), tick(20)]
        flap += [x for k in range(4) for x in (streams(stream(last="now")), tick(2))]
    s["07 input flaps folded into a digest"] = (cfg(rule(alarms=False, priorities=[], input_state=True, resolved=True, repeat_window_s=120)), [tick(31)] + flap + [tick(300), tick(300)])
    burst = [alarm(stream=f"in{i % 3}", code="CC_error" if i % 2 else "PAT_error", priority=1 + i % 3) for i in range(12)]
    s["08 burst grouped into one card"] = (cfg(rule(), group_window_s=5), burst + [tick(1), tick(6)])
    s["09 grouped and rate limited"] = (cfg(rule(), group_window_s=2, max_per_minute=2),
                                        [x for i in range(8) for x in (alarm(stream=f"r{i}"), tick(3))] + [tick(60), tick(60)])
    s["10 alarm digest"] = (cfg(rule(repeat_window_s=60)), [x for i in range(9) for x in (alarm(), tick(10))] + [tick(70), tick(70)])
    s["11 disabled"] = ({**cfg(), "enabled": False}, [alarm(), tick(1), event("critical", "OOM_KILL"), tick(1)])
    s["12 telegram with topic"] = (cfg(rule(channels=["cccccccc"])), [alarm(message="<b>bold</b> & more"), tick(1), alarm(priority=2, code="PTS_error", stream="x"), tick(1)])
    s["13 public url on"] = (cfg(rule(channels=["aaaaaaaa", "bbbbbbbb", "cccccccc"]), public_url="http://10.0.0.1:8080", instance_name="probe-1"),
                             [alarm(), tick(1), alarm(stream="b"), alarm(stream="c"), tick(1)])
    s["14 public url off, platform node name"] = (cfg(rule(channels=["aaaaaaaa", "bbbbbbbb", "cccccccc"]), group_window_s=3), [tick(0), alarm(), alarm(stream="z"), tick(0), tick(4)])
    s["15 unicode names and messages"] = (cfg(rule(alarms=True, input_state=False)), [streams(stream("uni", "ÉSPN – Ünïcode 日本")), tick(31), alarm(stream="uni", message="Ünïcode ✓ 日本語 " + "é" * 300), tick(3)])
    s["16 teams card"] = (cfg(rule(channels=["bbbbbbbb"]), public_url="https://si.example.com"), [alarm(), tick(1), alarm(stream="b", priority=3, code="BITRATE"), alarm(stream="c"), tick(1)])
    s["17 input state codes skipped, unless explicit"] = (cfg(rule(input_state=True, codes=["NO_SIGNAL"]), rule(name="B", input_state=True)),
                                                         [alarm(code="NO_SIGNAL"), alarm(code="INPUT_RECONNECT", stream="b"), alarm(code="INPUT_FAILED", stream="c"), tick(1)])
    s["18 two rules, two channels, one disabled"] = (cfg(rule(name="A", channels=["aaaaaaaa"], repeat_window_s=60), rule(name="B", channels=["bbbbbbbb", "cccccccc"], priorities=[1]),
                                                       rule(name="C", enabled=False, channels=["aaaaaaaa"])), [alarm(), alarm(), alarm(), tick(1), tick(61), alarm(), tick(1)])
    s["19 pid none and pid hex"] = (cfg(), [alarm(pid=None), tick(1), alarm(pid=0x1fff, stream="b"), tick(1), alarm(pid=0, stream="c"), tick(1)])
    reasons = [("failed", "boom " * 40), ("reconnecting", None), ("restarting", None), ("unresponsive", None), ("starting", None), ("connecting", None), ("running", None)]
    s["20 input down reasons"] = (cfg(rule(alarms=False, priorities=[], input_state=True, resolved=True), input_down_after_s=5),
                                  [step for i, (st, err) in enumerate(reasons) for step in (streams(stream(f"r{i}", f"Rx {i}", status=st, last=T0 if st == "running" else None, error=err)),)]
                                  + [tick(31), tick(3), tick(6), tick(3)])
    s["21 missing channel and disabled channel"] = ({**cfg(rule(channels=["aaaaaaaa", "bbbbbbbb", "zzzzzzzz"])), "channels": [channels()[0], {**channels()[1], "enabled": False}]},
                                                    [alarm(), tick(1)])
    s["22 input removed and source disabled"] = (cfg(rule(alarms=False, priorities=[], input_state=True, resolved=True)),
                                                 [streams(stream("a", "A"), stream("b", "B")), tick(31), tick(12), tick(3), streams(stream("a", "A", status="disabled", enabled=False), stream("b", "B")), tick(5),
                                                  streams(), tick(5), streams(stream("b", "B", last="now")), tick(2), tick(6)])
    flags = stream(last="now")
    s["23 input down from the channel status"] = (
        cfg(rule(alarms=False, priorities=[], input_state=True, resolved=True)),
        [x for down_s, state in ((0, "up"), (20, "down"), (40, "down"), (0, "up"))
         for x in (streams({**flags, "channel": {"basis": "flags", "state": "ok" if state == "up" else "down", "since": T0 + 31 - down_s,
                                                 "recovering": False, "code": "PID_ERROR", "causes": ["NO_AUDIO"],
                                                 "sentence": "Picture and sound are arriving" if state == "up" else "No sound for 20 s"}}), tick(31))])
    return s


def run_monolith(settings: dict[str, Any], steps: list[tuple]) -> list[tuple[str, str]]:
    sent: list[tuple[str, str]] = []
    state = {"now": T0, "streams": []}

    def send(url: str, payload: dict[str, Any] | None) -> str:
        sent.append((url, json.dumps(payload)))
        return "ok"
    with tempfile.TemporaryDirectory() as d:
        n = Notifier(Path(d) / "n.json", lambda: state["streams"], send=send, clock=lambda: state["now"], threaded=False)
        n.save(settings)
        _drive(steps, state, lambda kind, rec: n.submit(kind, rec), n.tick)
    return sent


def run_engine(settings: dict[str, Any], steps: list[tuple]) -> list[tuple[str, str]]:
    state = {"now": T0, "streams": []}
    full = normalise(settings, {})
    secrets = {c["id"]: c for c in full["channels"]}
    engine = Engine(streams=lambda: state["streams"], clock=lambda: state["now"], default_instance="nodehost")
    engine.set_settings({**full, "channels": [{k: v for k, v in c.items() if k not in ("url", "bot_token")} for c in full["channels"]]})
    sent: list[tuple[str, str]] = []

    def tick_engine() -> None:
        engine.tick()
        for d in engine.take_deliveries():
            c = secrets[d.channel_id]
            url = c["url"] if c["type"] in ("teams", "slack") else TELEGRAM_URL.format(token=c["bot_token"])
            sent.append((url, d.body))
    _drive(steps, state, lambda kind, rec: engine.submit(kind, rec), tick_engine)
    return sent


def _drive(steps: list[tuple], state: dict[str, Any], submit: Any, do_tick: Any) -> None:
    for op, arg in steps:
        if op == "tick":
            state["now"] += arg
            do_tick()
        elif op == "streams":
            fixed = []
            for item in arg:
                item = dict(item)
                if item.get("last_packet_at") == "now":
                    item["last_packet_at"] = state["now"]
                fixed.append(item)
            state["streams"] = fixed
        else:
            rec = dict(arg)
            rec["ts"] = state["now"] + rec.pop("dt")
            submit(op, rec)


@unittest.skipUnless(Notifier, "the baseline streamscope (./src) must be importable")
class ReplayParity(unittest.TestCase):
    def setUp(self):
        tzclock.set_zone(None)                       # the monolith prints the PROCESS zone; the hook must be transparent when no zone is set

    def test_every_scenario_is_identical(self):
        total = 0
        for name, (settings, steps) in scenarios().items():
            with self.subTest(name), mock.patch("platform.node", return_value="nodehost"):
                a, b = run_monolith(settings, steps), run_engine(settings, steps)
                self.assertEqual(a, b, name)
                total += len(a)
        self.assertGreater(total, 60)                       # the scenarios really send something

    def test_scenarios_exercise_what_they_claim(self):
        counts = {}
        with mock.patch("platform.node", return_value="nodehost"):
            for name, (settings, steps) in scenarios().items():
                counts[name] = len(run_engine(settings, steps))
        for name in ("01", "03", "06", "07", "08", "09", "10", "12", "13", "16", "18", "20"):
            self.assertTrue(any(k.startswith(name) and v > 0 for k, v in counts.items()), name)
        self.assertEqual(counts["11 disabled"], 0)
        self.assertGreater(counts["14 public url off, platform node name"], 0)
        self.assertGreater(counts["22 input removed and source disabled"], 0)
        self.assertGreater(counts["23 input down from the channel status"], 0)
        self.assertEqual(len(scenarios()), 23)


if __name__ == "__main__":
    unittest.main()
