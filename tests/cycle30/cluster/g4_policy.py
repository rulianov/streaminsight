"""G4 (without pod kill): failure policy driven by a synthetic sibling `.ended` message on the group's own core NATS subject.
Usage: g4_policy.py stop_all|continue"""
import json, subprocess, sys, time
from lib30 import *
KC = "$HOME/.kube/k3s.yaml"
pol = sys.argv[1]
ids = ["la", "euronews", "hbo"]
body = {"stream_id": ids[0], "mode": "record", "include_buffer": False, "analyze": False, "meta": {"title": MARK + " g4 " + pol},
        "label": "A", "companions": [{"stream_id": ids[1], "label": "B"}, {"stream_id": ids[2], "label": "C"}], "group": {"on_member_stop": pol}}
st, js, _ = call("POST", "/api/capture", body); gid = js["group"]["id"]; print(st, gid)
open("/private/tmp/claude-501/-Users-rulianov-AppDevelopment-Claude-streaminsight/ff8aa490-7f37-4225-818e-5102f3da1736/scratchpad/gids", "a").write(gid + "\n")
time.sleep(6)
msg = json.dumps({"member": "euronews", "index": 1, "reason": "disk too slow", "early": True, "final": True})
t = time.time()
subprocess.run(["kubectl", "exec", "-n", "streaminsight-data", "deploy/nats-box", "--kubeconfig=" + KC, "--", "nats", "--server",
                "nats://nats.streaminsight-data.svc:4222", "pub", f"si.v1.capture.group.{gid}.ended", msg], check=True, capture_output=True)
tpub = time.time()
stopped = {}
while time.time() - tpub < 30:
    s = status()
    for k in ids:
        if k not in stopped and not s[k]["recording"]:
            stopped[k] = round(time.time() - tpub, 2)
    if len(stopped) >= 2 and pol == "stop_all": break
    time.sleep(0.25)
time.sleep(2)
s = status()
print("stopped after publish (s):", stopped)
for k in ids:
    lr = s[k]["last_recording"] or {}
    print(k, "recording" if s[k]["recording"] else "stopped", lr.get("reason"), (lr.get("measured") or {}).get("end_reason"))
if pol == "continue":
    print("stop all:", call("POST", "/api/capture/stop", {"group_id": gid})[:2])
else:
    for k in ids:
        if s[k]["recording"]:
            print("cleanup stop", k, call("POST", "/api/capture/stop", {"stream_id": k})[:2])
