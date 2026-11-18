"""Cycle 17: email replay parity. The same scripted event streams run on the UNMODIFIED monolith `Notifier` (0.15.0, imported from ./src, `threaded=False`, fake clock)
and on the service `Engine`; the emails handed to the transport (channel id + `json.dumps(payload)`, i.e. subject, text, html, preheader, count, severity,
instance) must be identical, scenario by scenario, including pacing (`min_interval_s`) and the `since` item field. A Slack destination rides along in every scenario
to show the webhook path is unchanged by the pacing code. No database needed.

The zone is fixed: the monolith prints the PROCESS zone, so the module sets TZ=America/New_York; a second test makes the service print the same zone through the
runtime hook (`tzclock.set_zone`), which exercises `%Z` and `%z` of the hook."""
from __future__ import annotations

import json
import os
import tempfile
import time
import unittest
from pathlib import Path
from typing import Any
from unittest import mock
from zoneinfo import ZoneInfo

from notification_service import tzclock
from notification_service.engine import Engine
from notification_service.notify_vendored import normalise

from .test_replay_parity import SLACK, T0, _drive, alarm, event, stream, streams, tick

try:
    from streamscope.notify import Notifier
except ImportError:                                             # pragma: no cover
    Notifier = None

_old_tz = os.environ.get("TZ")
MAIL = "eeeeeeee"
PASSWORD = "Sup3r-secret-pw"


def setUpModule():
    os.environ["TZ"] = "America/New_York"
    time.tzset()


def tearDownModule():
    tzclock.set_zone(None)
    if _old_tz is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _old_tz
    time.tzset()


def mail_channel(**kw: Any) -> dict[str, Any]:
    return {"id": MAIL, "type": "email", "name": "NOC mail", "transport": "smtp", "host": "smtp.corp.example", "port": 587, "security": "starttls", "auth": "login",
            "username": "alerts@corp.example", "password": PASSWORD, "to": ["noc@corp.example", "oncall@corp.example"], "cc": ["boss@corp.example"], **kw}


def rule(**kw: Any) -> dict[str, Any]:
    base = {"name": "Ops", "channels": [MAIL, "aaaaaaaa"], "priorities": [1, 2, 3], "repeat_window_s": 0, "input_state": False, "health": False}
    return {**base, **kw}


def cfg(*rules: dict[str, Any], channel: dict[str, Any] | None = None, **kw: Any) -> dict[str, Any]:
    return {"enabled": True, "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10,
            "channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC", "url": SLACK}, channel or mail_channel()], "rules": list(rules) or [rule()], **kw}


def scenarios() -> dict[str, tuple[dict[str, Any], list[tuple]]]:
    s: dict[str, tuple[dict[str, Any], list[tuple]]] = {}
    s["01 single alarm"] = (cfg(), [alarm(), tick(1)])
    s["02 burst grouped into one mail"] = (cfg(group_window_s=5), [alarm(stream=f"in{i % 3}", code="CC_error" if i % 2 else "PAT_error", priority=1 + i % 3) for i in range(12)] + [tick(1), tick(6)])
    s["03 pacing: first at once, then one per minute with everything merged"] = (
        cfg(), [x for i in range(20) for x in (alarm(stream=f"r{i}", priority=1 + i % 3), tick(10))] + [tick(60), tick(60)])
    s["04 pacing interval 0 sends every batch"] = (cfg(channel=mail_channel(min_interval_s=0)), [x for i in range(5) for x in (alarm(stream=f"r{i}"), tick(2))])
    s["05 pacing interval 300 and max_per_minute 1"] = (
        cfg(channel=mail_channel(min_interval_s=300), max_per_minute=1), [x for i in range(8) for x in (alarm(stream=f"r{i}"), tick(100))] + [tick(300)])
    s["06 input down and restored carry since"] = (
        cfg(rule(alarms=False, priorities=[], input_state=True, resolved=True)),
        [streams(stream(last=T0 + 31.0)), tick(31)] + [x for i in range(40) for x in (tick(1), streams(stream(last=T0 + 31.0)))]
        + [x for i in range(12) for x in (tick(1), streams(stream(last=T0 + 31.0 + 40 + i + 1)))] + [tick(61)])
    flap = []
    for _ in range(6):
        flap += [streams(stream(status="running", last=None)), tick(20), streams(stream(status="running", last=None)), tick(20)]
        flap += [x for _k in range(4) for x in (streams(stream(last="now")), tick(2))]
    s["07 input flaps folded into a digest (since = ts - window)"] = (
        cfg(rule(alarms=False, priorities=[], input_state=True, resolved=True, repeat_window_s=120)), [tick(31)] + flap + [tick(300), tick(300)])
    s["08 alarm digest"] = (cfg(rule(repeat_window_s=60)), [x for i in range(9) for x in (alarm(), tick(10))] + [tick(70), tick(70)])
    s["09 health events and recoveries"] = (
        cfg(rule(alarms=False, priorities=[], health=True, health_min_severity="info")),
        [event("warning", c) for c in ("HIGH_CPU", "DISK_LOW", "NIC_DOWN")] + [tick(1), event("critical", "OOM_KILL", "x" * 400), event("info", "HIGH_CPU_OK"), tick(61)])
    s["10 public url and instance name give links"] = (
        cfg(rule(alarms=True, health=True, health_min_severity="info"), public_url="http://10.0.0.1:8080", instance_name="probe-1"),
        [alarm(), alarm(stream="b", priority=2, code="BITRATE"), event("critical", "OOM_KILL"), tick(1), tick(61)])
    s["11 text format, no TLS verification, custom subject prefix"] = (
        cfg(channel=mail_channel(format="text", tls_verify=False, subject_prefix="[LAB]", from_name="Lab")), [alarm(), alarm(stream="x", priority=3, code="BITRATE"), tick(1)])
    s["12 unicode and html in names and messages"] = (
        cfg(), [streams(stream("uni", "ÉSPN – <b>Ünïcode</b> 日本")), tick(31), alarm(stream="uni", message="Ünïcode ✓ 日本語 <script>x</script> " + "é" * 300), tick(3)])
    s["13 graph transport"] = (
        cfg(channel={"id": MAIL, "type": "email", "name": "M365", "transport": "graph", "tenant_id": "contoso.onmicrosoft.com", "client_id": "11111111-2222-3333-4444-555555555555",
                     "client_secret": "graph-secret-value", "sender": "alerts@contoso.com", "to": ["noc@contoso.com"], "min_interval_s": 30}),
        [x for i in range(6) for x in (alarm(stream=f"g{i}"), tick(10))] + [tick(30)])
    s["14 disabled email destination"] = (cfg(channel=mail_channel(enabled=False)), [alarm(), tick(1)])
    return s


def run_monolith(settings: dict[str, Any], steps: list[tuple]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    mails: list[tuple[str, str]] = []
    hooks: list[tuple[str, str]] = []
    state: dict[str, Any] = {"now": T0, "streams": []}
    with tempfile.TemporaryDirectory() as d:
        n = Notifier(Path(d) / "n.json", lambda: state["streams"], send=lambda url, payload: hooks.append((url, json.dumps(payload))) or "ok",
                     send_email=lambda channel, payload: mails.append((channel["id"], json.dumps(payload))) or "ok", clock=lambda: state["now"], threaded=False)
        n.save(settings)
        _drive(steps, state, lambda kind, rec: n.submit(kind, rec), n.tick)
    return mails, hooks


def run_engine(settings: dict[str, Any], steps: list[tuple]) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
    state: dict[str, Any] = {"now": T0, "streams": []}
    full = normalise(settings, {})
    engine = Engine(streams=lambda: state["streams"], clock=lambda: state["now"], default_instance="nodehost")
    secret_fields = ("url", "bot_token", "password", "client_secret")
    engine.set_settings({**full, "channels": [{k: v for k, v in c.items() if k not in secret_fields} for c in full["channels"]]})
    mails: list[tuple[str, str]] = []
    hooks: list[tuple[str, str]] = []

    def tick_engine() -> None:
        engine.tick()
        for d in engine.take_deliveries():
            (mails if d.snapshot["channel"]["type"] == "email" else hooks).append((d.channel_id, d.body) if d.snapshot["channel"]["type"] == "email" else (SLACK, d.body))
    _drive(steps, state, lambda kind, rec: engine.submit(kind, rec), tick_engine)
    return mails, hooks


@unittest.skipUnless(Notifier and hasattr(Notifier, "preview"), "the 0.15.0 monolith (./src) must be importable")
class EmailReplayParity(unittest.TestCase):
    def setUp(self):
        tzclock.set_zone(None)

    def test_every_scenario_is_identical(self):
        total = 0
        for name, (settings, steps) in scenarios().items():
            with self.subTest(name), mock.patch("platform.node", return_value="nodehost"):
                (m1, h1), (m2, h2) = run_monolith(settings, steps), run_engine(settings, steps)
                self.assertEqual(m1, m2, name)
                self.assertEqual(h1, h2, name)
                total += len(m1)
        self.assertGreater(total, 30)

    def test_the_runtime_zone_hook_prints_what_the_process_zone_prints(self):
        """%Z / %z / %H:%M:%S through tzclock (datetime-backed) equal the monolith's time.strftime on the same zone."""
        for name in ("03 pacing: first at once, then one per minute with everything merged", "07 input flaps folded into a digest (since = ts - window)", "10 public url and instance name give links"):
            settings, steps = scenarios()[name]
            with self.subTest(name), mock.patch("platform.node", return_value="nodehost"):
                expected, _ = run_monolith(settings, steps)
                tzclock.set_zone(ZoneInfo("America/New_York"))
                try:
                    got, _ = run_engine(settings, steps)
                finally:
                    tzclock.set_zone(None)
                self.assertEqual(expected, got)

    def test_scenarios_exercise_what_they_claim(self):
        counts = {}
        with mock.patch("platform.node", return_value="nodehost"):
            for name, (settings, steps) in scenarios().items():
                counts[name] = tuple(len(x) for x in run_engine(settings, steps))
        by = {k[:2]: v for k, v in counts.items()}
        self.assertGreater(by["01"][0], 0)
        self.assertGreater(by["03"][1], by["03"][0])                       # Slack is not paced: it got more messages than the mailbox
        self.assertLessEqual(by["03"][0], 6)                                # 20 alarms over 200 s, one mail per 60 s
        self.assertGreater(by["04"][0], 4)                                  # interval 0: one mail per batch
        self.assertEqual(by["14"][0], 0)
        self.assertGreater(by["13"][0], 0)
        self.assertGreater(by["07"][0], 0)
        some = run_engine(*scenarios()["06 input down and restored carry since"])[0]
        self.assertGreaterEqual(len(some), 2)                               # down and restored
        self.assertNotIn("–", [line for line in json.loads(some[-1][1])["text"].splitlines() if "Input restored" in line][0].split("|")[-1:])  # a duration, from `since`

    def test_engine_state_and_snapshot_hold_no_secret(self):
        """The persisted `snapshot.channel` of an email delivery and the engine state never carry the password or client secret."""
        settings, steps = scenarios()["01 single alarm"]
        state: dict[str, Any] = {"now": T0, "streams": []}
        full = normalise(settings, {})
        engine = Engine(streams=lambda: [], clock=lambda: state["now"], default_instance="nodehost")
        secret_fields = ("url", "bot_token", "password", "client_secret")
        engine.set_settings({**full, "channels": [{k: v for k, v in c.items() if k not in secret_fields} for c in full["channels"]]})
        _drive(steps, state, lambda kind, rec: engine.submit(kind, rec), engine.tick)
        engine.tick()
        deliveries = engine.take_deliveries()
        self.assertTrue(deliveries)
        for d in deliveries:
            blob = json.dumps(d.snapshot) + d.body
            self.assertNotIn(PASSWORD, blob)
            for field in secret_fields:
                self.assertNotIn(field, d.snapshot["channel"])


if __name__ == "__main__":
    unittest.main()
