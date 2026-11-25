"""G5: single capture regression (cycle 11 G4 set) on the lab cluster."""
import json, time, urllib.parse
from lib30 import *
res = []
def chk(name, ok, info=""):
    res.append((name, ok)); print(("PASS " if ok else "FAIL ") + name, info)

SID = "euronews"
meta = {"title": MARK + " g5", "reference": MARK}
st, js, ms = call("POST", "/api/capture", {"stream_id": SID, "mode": "buffer", "meta": meta})
chk("buffer 201 keys", st == 201 and set(js) >= {"path", "analysis_id"} and "group" not in js, (st, list(js)))
bufpath = js.get("path")
st, js, ms = call("POST", "/api/capture", {"stream_id": SID, "mode": "record", "duration_s": 30, "meta": meta, "analyze": False})
chk("record 202 single shape (no group)", st == 202 and "group" not in js and js.get("duration_s") == 30, (st, sorted(js)))
recpath = js.get("path")
time.sleep(4)
st, js, _ = call("POST", "/api/capture/stop", {"stream_id": SID})
chk("stop by stream_id 200", st == 200 and js.get("reason") == "stopped manually" and "group" not in js, (st, js.get("reason"), sorted(js)))
st, js, _ = call("POST", "/api/capture/trigger", {"stream_id": SID, "capture_seconds": 10, "pre_s": 5, "post_s": 5, "condition": "packet_loss", "meta": meta})
print(st, js)
armed = st in (200, 201)
chk("trigger arm", armed, (st, str(js)[:200]))
if armed:
    s = status()[SID]; chk("status trigger present, no group", bool(s["trigger"]) and not (s["trigger"].get("group")), str(s["trigger"])[:300])
st, js, _ = call("DELETE", "/api/capture/trigger", {"stream_id": SID}); chk("trigger disarm 200", st == 200, (st, str(js)[:150]))
st, js, _ = call("POST", "/api/capture", {"mode": "buffer"}); chk("missing stream_id 400", st == 400, (st, js))
st, js, _ = call("POST", "/api/capture", {"stream_id": "nope-xx", "mode": "buffer"}); chk("unknown id 4xx", 400 <= st < 500, (st, js))
st, js, _ = call("POST", "/api/capture/stop", {"stream_id": SID}); chk("stop idle 4xx", 400 <= st < 500, (st, js))
# download
for p in (bufpath, recpath):
    if not p: continue
    q = urllib.parse.quote(p)
    r = urllib.request.urlopen(H + "/api/capture/download?path=" + q, timeout=60)
    n = len(r.read()); chk("download " + p.split('/')[-1], r.status == 200 and n > 0, n)
    fl = [f for f in files() if f["path"] == p]
    chk("listed in /api/files without origin", len(fl) == 1 and not fl[0]["meta"].get("origin"), fl and fl[0]["meta"].get("origin"))
    st, js, _ = call("DELETE", "/api/capture", {"path": p}); chk("delete " + p.split('/')[-1], st == 200, (st, js))
    chk("gone", not [f for f in files() if f["path"] == p])
print("SUMMARY", sum(1 for _, o in res if o), "/", len(res))
