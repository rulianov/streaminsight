"""G7: probe impact of a 4-member group for 10 min at the inputs' real bitrates. Output: JSON lines to argv[1]."""
import json, subprocess, sys, time, statistics
from lib30 import *
KC = "$HOME/.kube/k3s.yaml"
out = open(sys.argv[1], "w")
BASE_S, REC_S, AFTER_S = 150, 600, 90
ids = ["la", "euronews", "sports1", "hbo"]
ctrl = ["tsn", "SPORTS2"]   # controls, not recorded
keys = {}
for l in subprocess.run(["./nats.sh", "kv", "ls", "SOURCE_STATE"], capture_output=True, text=True).stdout.split():
    keys[l] = l

def kvsize(sid):
    k = [x for x in keys if x.startswith("ls-" + sid.lower() + "-")]
    if not k: return None
    r = subprocess.run(["./nats.sh", "kv", "get", "SOURCE_STATE", k[0], "--raw"], capture_output=True)
    return len(r.stdout)

def top():
    r = subprocess.run(["kubectl", "top", "pods", "-n", "streaminsight-ingest", "--kubeconfig=" + KC, "--no-headers"], capture_output=True, text=True).stdout
    d = {}
    for l in r.splitlines():
        p = l.split()
        if p[0].startswith("probe-ls-"):
            d[p[0]] = int(p[1].rstrip("m"))
    return d

def sample(phase):
    s = status()
    row = {"t": time.time(), "phase": phase}
    for k in ids + ctrl:
        x = s[k]
        row[k] = {"cpu": x["receiver_cpu_percent"], "drops": x["socket_drops_total"], "tdrops": x["telemetry_drops"], "age": x["receive_loop_age_s"],
                  "restarts": x["receiver_restarts"], "reconn": x["reconnects"], "rss": x["receiver_rss_bytes"], "br": (x["metrics"] or {}).get("bitrate_bps")}
    return row

def run(phase, secs, tick=10):
    end = time.time() + secs; n = 0
    while time.time() < end:
        row = sample(phase)
        if n % 3 == 0:
            row["top"] = top()
        if phase == "rec" and n % 6 == 0:
            row["kv"] = {k: kvsize(k) for k in ids}
        out.write(json.dumps(row) + "\n"); out.flush(); n += 1
        time.sleep(tick)

run("base", BASE_S)
body = {"stream_id": ids[0], "mode": "record", "duration_s": REC_S, "include_buffer": False, "analyze": False, "meta": {"title": MARK + " g7"},
        "label": "A", "companions": [{"stream_id": i, "label": l} for i, l in zip(ids[1:], "BCD")], "group": {"on_member_stop": "stop_all"}}
st, js, _ = call("POST", "/api/capture", body)
out.write(json.dumps({"start": st, "gid": js.get("group", {}).get("id"), "resp": js if st != 202 else None, "t": time.time()}) + "\n"); out.flush()
open("/private/tmp/claude-501/-Users-rulianov-AppDevelopment-Claude-streaminsight/ff8aa490-7f37-4225-818e-5102f3da1736/scratchpad/gids", "a").write(str(js.get("group", {}).get("id")) + "\n")
if st == 202:
    run("rec", REC_S + 5)
    run("after", AFTER_S)
    s = status()
    out.write(json.dumps({"final": {k: s[k]["last_recording"] for k in ids}}) + "\n")
out.write(json.dumps({"done": True}) + "\n"); out.close()
