"""P2: every error of section 6.3 reachable on the cluster, plus single-capture error shapes. Requests that must fail (nothing recorded)."""
import json
from lib30 import *
def req(name, body, exp_status, exp_text, path="/api/capture", method="POST"):
    st, js, ms = call(method, path, body)
    err = js.get("error") if isinstance(js, dict) else str(js)
    ok = st == exp_status and (exp_text in (err or ""))
    print(("PASS " if ok else "FAIL ") + name, st, repr(err), f"{ms:.0f}ms")
    if st in (200, 201, 202): print("   !! unexpectedly succeeded:", json.dumps(js)[:300])
    return ok
R=[]
base = {"stream_id": "hallmark", "mode": "record", "duration_s": 5, "analyze": False}
R.append(req("duplicate companion", {**base, "companions": [{"stream_id": "tsn"}, {"stream_id": "tsn"}]}, 400, "each input can be in the group once"))
R.append(req("companion equals main", {**base, "companions": [{"stream_id": "hallmark"}]}, 400, "each input can be in the group once"))
R.append(req("too many (5)", {**base, "companions": [{"stream_id": i} for i in ("tsn","SPORTS2","hbo","sports1")]}, 400, "a group can have at most 4 streams"))
R.append(req("unknown companion", {**base, "companions": [{"stream_id": "nope-c30t"}]}, 400, "unknown input"))
# empty companions = a single capture (202, no group): see g5
R.append(req("member busy", {**base, "companions": [{"stream_id": "la"}]}, 400, "is already recording; stop it first"))
R.append(req("main busy", {**base, "stream_id": "la", "companions": [{"stream_id": "tsn"}]}, 400, "already recording"))
R.append(req("pre-roll over ring (trigger pre 90 > 60)", {"stream_id": "hallmark", "mode": "trigger", "packet_loss": True, "pre_s": 90, "post_s": 5, "companions": [{"stream_id": "tsn"}], "group": {"watch": "main"}}, 400, "rolling buffer", path="/api/capture/trigger"))
R.append(req("bad watch", {"stream_id": "hallmark", "packet_loss": True, "pre_s": 5, "post_s": 5, "companions": [{"stream_id": "tsn"}], "group": {"watch": "bogus"}}, 400, "", path="/api/capture/trigger"))
R.append(req("trigger no condition (group)", {"stream_id": "hallmark", "pre_s": 5, "post_s": 5, "companions": [{"stream_id": "tsn"}], "group": {"watch": "main"}}, 400, "", path="/api/capture/trigger"))
R.append(req("label too long", {**base, "label": "x"*40, "companions": [{"stream_id": "tsn"}]}, 400, ""))
R.append(req("companions not a list", {**base, "companions": "tsn"}, 400, ""))
R.append(req("stop unknown group", {"group_id": "gabcdef"}, 404, "no running group gabcdef", path="/api/capture/stop"))
R.append(req("stop malformed group id", {"group_id": "../x"}, 404, "no running group", path="/api/capture/stop"))
R.append(req("disarm unknown group", {"group_id": "gabcdef"}, 404, "no running group gabcdef", path="/api/capture/trigger", method="DELETE"))
R.append(req("missing stream_id with companions", {"mode": "record", "companions": [{"stream_id": "tsn"}]}, 400, "unknown input"))
st, js, ms = call("GET", "/api/capture/capabilities"); print("capabilities", st, js, f"{ms:.0f}ms")
print("SUMMARY", sum(R), "/", len(R))
