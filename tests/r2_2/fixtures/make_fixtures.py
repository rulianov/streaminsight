"""Writes service.json and channel.json from the shared code. Run: PYTHONPATH=src python tests/r2_2/fixtures/make_fixtures.py"""
import json
from pathlib import Path

from streamscope import channel_status, service_state as S

HERE = Path(__file__).resolve().parent
T0 = 1798000000.0
TRACKS = {"video": [0, 1], "audio": [0, 2]}


def alarm(code, pid=None, priority=1, since=T0):
    return {"code": code, "pid": pid, "priority": priority, "message": "example", "since": since, "last_seen": since,
            "raised_at": since + 2, "reports": 5}


def tracked(*parts):
    tracker, ts = S.ServiceTracker(), T0
    for seconds, flags, audio_missing in parts:
        for _ in range(seconds):
            ts += 1
            tracker.update(ts, flags, {"video": [0, 1], "audio": [audio_missing, 2]})
    return tracker.snapshot(), ts


def cases():
    def live(name, parts, alarms=()):
        service, now = tracked(*parts)
        item = {"id": "a", "status": "running", "enabled": True, "last_packet_at": now, "service": service,
                "active_alarms": list(alarms)}
        return name, now, item

    yield live("ok", [(60, 0, 0)], [alarm("PCR_ACCURACY", 256, 2)])
    yield live("degraded_one_sound_track", [(60, 0, 0), (30, S.PARTIAL, 1)], [alarm("PID_ERROR", 258)])
    yield live("down_no_sound", [(60, 0, 0), (52, S.NO_AUDIO, 2)], [alarm("PID_ERROR", 257), alarm("PID_ERROR", 258)])
    yield live("down_recovering", [(60, 0, 0), (52, S.NO_AUDIO, 2), (6, 0, 0)])
    yield live("not_monitored_just_started", [(3, 0, 0)])
    yield ("not_monitored_disabled", T0, {"id": "a", "status": "disabled", "enabled": False})
    yield ("fallback_older_probe", T0 + 60, {"id": "a", "status": "running", "enabled": True, "last_packet_at": T0 + 60,
                                             "active_alarms": [alarm("PACKET_LOSS", None, 1, T0 + 40)]})


def build():
    service, channel = {}, []
    for name, now, item in cases():
        if "service" in item:
            service[name] = item["service"]
        channel.append({"name": name, "now": now, "item": item, "channel": channel_status.derive(item, now)})
    return {"service.json": service, "channel.json": channel}


if __name__ == "__main__":
    for filename, data in build().items():
        (HERE / filename).write_text(json.dumps(data, indent=1) + "\n")
