#!/usr/bin/env python3
"""Cycle 16 G4 parity collector (read-only on both sides). Every 60 s: GET /api/status of production and of the cluster; every hour: GET /api/alarms of the
last hour of both. Output in <out>/status-YYYYmmddHH.jsonl and <out>/alarms-<epoch>-<side>.json. Stdlib only, runs on the cluster node (survives the laptop).
usage: collect.py <out dir> <hours> [prod base url] [new base url]"""
import json, os, sys, time, urllib.request

out, hours = sys.argv[1], float(sys.argv[2])
PROD = sys.argv[3] if len(sys.argv) > 3 else "http://192.0.2.159"
NEW = sys.argv[4] if len(sys.argv) > 4 else "http://streaminsight.example.org"
os.makedirs(out, exist_ok=True)
end = time.time() + hours * 3600


def get(base, path):
    try:
        with urllib.request.urlopen(base + path, timeout=25) as r:
            return json.load(r)
    except Exception as exc:  # recorded, never fatal
        return {"_error": str(exc)[:200]}


last_alarm_hour = int(time.time() // 3600)
tick = int(time.time() // 60 + 1) * 60
while time.time() < end:
    time.sleep(max(0, tick - time.time()))
    t = time.time()
    with open(os.path.join(out, time.strftime("status-%Y%m%d%H.jsonl", time.gmtime(t))), "a") as f:
        for side, base in (("prod", PROD), ("new", NEW)):
            f.write(json.dumps({"t": round(t, 1), "side": side, "d": get(base, "/api/status")}, separators=(",", ":")) + "\n")
    hour = int(t // 3600)
    if hour != last_alarm_hour:
        since = last_alarm_hour * 3600
        for side, base in (("prod", PROD), ("new", NEW)):
            with open(os.path.join(out, f"alarms-{since}-{side}.json"), "w") as f:
                json.dump({"since": since, "until": hour * 3600, "d": get(base, f"/api/alarms?since={since}&limit=20000")}, f)
        last_alarm_hour = hour
    tick += 60
    if tick < time.time():  # fell behind (suspend): skip ahead
        tick = int(time.time() // 60 + 1) * 60
