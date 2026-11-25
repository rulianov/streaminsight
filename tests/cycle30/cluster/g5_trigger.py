"""G5 (trigger part): single trigger arm, status shape, disarm; and a single trigger that fires (name without group suffix, no origin)."""
import json, time
from lib30 import *
SID = "NEWS1-SRT-DIRECT-MAIN"
body = {"stream_id": SID, "alarm": True, "alarm_priority": 3, "alarm_codes": ["UNREFERENCED_PID"], "pre_s": 5, "post_s": 5, "analyze": False, "meta": {"title": MARK + " g5trig"}}
st, js, _ = call("POST", "/api/capture/trigger", {**body, "alarm": False}); print("no condition:", st, js)
st, js, _ = call("POST", "/api/capture/trigger", body); print("arm", st, sorted(js), "group" in js, "group" in (js.get("trigger") or {}))
time.sleep(0.5)
t = time.time()
while time.time() - t < 40 and not status()[SID]["recording"]: time.sleep(0.5)
r = status()[SID]["recording"]; print("fired -> recording", bool(r), r and r["name"], r and "group" in r)
while status()[SID]["recording"]: time.sleep(1)
time.sleep(2)
lr = status()[SID]["last_recording"]; print(lr["name"], lr["bytes"], lr["reason"], "group" in lr)
fl = [f for f in files() if f["name"] == lr["name"]]; print("origin", fl[0]["meta"].get("origin"))
open("/private/tmp/claude-501/-Users-rulianov-AppDevelopment-Claude-streaminsight/ff8aa490-7f37-4225-818e-5102f3da1736/scratchpad/paths", "a").write(lr["path"] + "\n")
st, js, _ = call("POST", "/api/capture/trigger", {**body, "pre_s": 5}); print("re-arm", st)
st, js, _ = call("DELETE", "/api/capture/trigger", {"stream_id": SID}); print("disarm", st, js)
