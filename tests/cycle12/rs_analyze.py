#!/usr/bin/env python3
"""rs_analyze.py <t0> <expect_alarm 0|1> < monitor json lines : prints time to receiving again and to the RECEIVER_RESTART alarm; exit 0 when both within 20 s (alarm only if expected)."""
import json
import sys
t0, expect = float(sys.argv[1]), sys.argv[2] == "1"
ev = [json.loads(l) for l in sys.stdin if l.startswith("{")]
kv = [e for e in ev if e["k"] == "kv" and e["t"] >= t0 - 0.5]
al = [e for e in ev if e["k"] == "alarm" and e["code"] == "RECEIVER_RESTART" and e["t"] >= t0 - 0.5]
base = [e for e in ev if e["k"] == "kv" and e["t"] < t0]
b = base[-1] if base else None
recv = None
for e in kv:
    if e["status"] == "running" and e.get("bps", 0) > 0 and b and (e["pid"], e["boot"], e["pod_uid"]) != (b["pid"], b["boot"], b["pod_uid"]) and e["t"] > t0:
        recv = e["t"] - t0
        break
print("  states after the kill:", " -> ".join(f"{e['status']}{'*' if e.get('bps') else ''}@{e['t'] - t0:.1f}s" for e in kv[:8]))
for a in al:
    print(f"  alarm RECEIVER_RESTART prio {a['prio']} at +{a['t'] - t0:.1f}s: {a['msg']}")
ta = (al[0]["t"] - t0) if al else None
print(f"RESULT recv_again_s={recv if recv is None else round(recv, 1)} alarm_s={ta if ta is None else round(ta, 1)} alarms={len(al)}")
ok = recv is not None and recv <= 20 and ((ta is not None and ta <= 20) if expect else not al)
sys.exit(0 if ok else 1)
