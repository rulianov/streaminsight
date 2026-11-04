"""G7: a FAKE probe on the real NATS (core request-reply) answers si.v1.probe.cmd.si11-fake.>; probe-gateway (G) routes to it because the LiveSource CR
si11-fake has annotation streaminsight.io/engine=probe. Runs in a pod with nats-py (probe-gateway image). argv: <G base url> [<G scratch url>]."""
import asyncio, json, sys, threading, time
sys.path.insert(0, "/work")
from lib11 import *
import nats
GW = sys.argv[1] if len(sys.argv) > 1 else G
SID, OFF = "si11-fake", "si11-fake-off"
JPEG = b"\xff\xd8\xff\xe0" + b"fakejpeg" * 40 + b"\xff\xd9"
seen = []; mode = {"slow": 0.0, "pid_err": False, "thumb_delay": 0.0}
loop = asyncio.new_event_loop(); state = {}

async def handler(msg):
    verb = msg.subject.rsplit(".", 1)[-1]
    body = json.loads(msg.data or b"{}")
    seen.append((verb, dict(msg.headers or {}), body))
    if mode["slow"]:
        await asyncio.sleep(mode["slow"])
    if verb == "thumbnail":
        if mode["thumb_delay"]: await asyncio.sleep(mode["thumb_delay"])
        await state["nc"].publish(msg.reply, JPEG, headers={"Si-Content-Type": "image/jpeg", "Si-Status": "200", "Si-Header-X-Thumbnail-Age": "0.5", "Si-Header-X-Thumbnail-Program": "1", "Si-Header-X-Thumbnail-PID": "256"})
    elif verb == "pidstats" and mode["pid_err"]:
        await msg.respond(json.dumps({"ok": False, "status": 400, "error": "boom from the probe"}).encode())
    elif verb == "pidstats":
        await msg.respond(json.dumps({"ok": True, "result": {"seconds": body["args"].get("seconds"), "pids": [{"pid": 256}]}}).encode())
    elif verb == "capture":
        await msg.respond(json.dumps({"ok": True, "result": {"path": "/captures/fake.ts", "analysis_id": None}}).encode())
    elif verb == "record_start":
        await msg.respond(json.dumps({"ok": True, "result": {"recording": True, "path": "/captures/fake-rec.ts"}}).encode())
    elif verb == "record_stop":
        await msg.respond(json.dumps({"ok": True, "result": {"stopped": True}}).encode())
    elif verb == "trigger_arm":
        await msg.respond(json.dumps({"ok": True, "result": {"armed": True}}).encode())
    elif verb == "trigger_disarm":
        await msg.respond(json.dumps({"ok": True, "result": {"armed": False}}).encode())
    elif verb == "state":
        await msg.respond(json.dumps({"ok": True, "result": {"status": "running"}}).encode())
    else:
        await msg.respond(json.dumps({"ok": False, "status": 400, "error": "unknown verb"}).encode())

async def start():
    state["nc"] = await nats.connect("nats://nats.streaminsight-data.svc:4222")
    state["sub"] = await state["nc"].subscribe(f"si.v1.probe.cmd.{SID}.>", cb=handler)
async def stop():
    await state["sub"].unsubscribe(); await state["nc"].flush()
def run(coro): return asyncio.run_coroutine_threadsafe(coro, loop).result(10)
threading.Thread(target=loop.run_forever, daemon=True).start()
run(start())
time.sleep(6)           # the gateway informer must see the CRs (watch is immediate; this is slack)
def count(verb): return sum(1 for v, _, _ in seen if v == verb)

# thumbnail: binary reply -> image + the three headers
r = req(GW, "GET", f"/api/streams/{SID}/thumbnail")
check("thumbnail via NATS: 200 image/jpeg with the probe's bytes and X-Thumbnail-Age/Program/PID", r.status == 200 and r.headers.get("content-type") == "image/jpeg" and r.body == JPEG and r.headers.get("x-thumbnail-age") == "0.5" and r.headers.get("x-thumbnail-program") == "1" and r.headers.get("x-thumbnail-pid") == "256", f"{r.status} {r.headers}")
check("X-Served-By probe-gateway, X-SI-Upstream probe", r.headers.get("x-served-by") == "probe-gateway" and r.headers.get("x-si-upstream") == "probe", str({k: v for k, v in r.headers.items() if k.startswith('x-')}))
h = [hd for v, hd, _ in seen if v == "thumbnail"][0]
check("request carries Si-Request-Id and Si-Timeout-Ms=5000", "Si-Request-Id" in h and h.get("Si-Timeout-Ms") == "5000", str(h))
# single flight: 10 parallel GETs -> 1 NATS request
time.sleep(1.2); n0 = count("thumbnail"); mode["thumb_delay"] = 0.4
res = []
ts = [threading.Thread(target=lambda: res.append(req(GW, "GET", f"/api/streams/{SID}/thumbnail"))) for _ in range(10)]
[t.start() for t in ts]; [t.join() for t in ts]; mode["thumb_delay"] = 0
n1 = count("thumbnail") - n0
check(f"single flight: 10 parallel thumbnail GETs made {n1} NATS request(s) (1 per gateway pod at most; G has 2 pods)", 1 <= n1 <= 2 and all(x.status == 200 and x.body == JPEG for x in res), f"n={n1} statuses={[x.status for x in res]}")
# pidstats: json result, seconds clamp, error relay
r = req(GW, "GET", f"/api/streams/{SID}/pidstats?seconds=1")
check("pidstats: JSON result passed through, seconds clamped to 10", r.status == 200 and r.json()["seconds"] == 10, f"{r.status} {r.text()[:100]}")
mode["pid_err"] = True
r = req(GW, "GET", f"/api/streams/{SID}/pidstats"); mode["pid_err"] = False
check("probe error {ok:false,status:400} relayed as 400 {error}", r.status == 400 and r.json() == {"error": "boom from the probe"}, f"{r.status} {r.text()}")
# capture family
r = req(GW, "POST", "/api/capture", {"stream_id": SID, "analyze": False, "meta": {"x": 1}})
check("capture (buffer): 201 with the probe's result", r.status == 201 and r.json()["path"] == "/captures/fake.ts", f"{r.status} {r.text()[:100]}")
a = [b for v, _, b in seen if v == "capture"][-1]["args"]; check("capture args carry meta and analyze=false", a == {"meta": {"x": 1}, "analyze": False}, str(a))
r = req(GW, "POST", "/api/capture", {"stream_id": SID, "mode": "record", "duration_s": 5, "analyze": False})
check("record: 202 via verb record_start", r.status == 202 and r.json()["recording"] is True and count("record_start") == 1, f"{r.status} {r.text()[:100]}")
r = req(GW, "POST", "/api/capture/stop", {"stream_id": SID}); check("stop: 200 via record_stop", r.status == 200 and count("record_stop") == 1, f"{r.status} {r.text()[:100]}")
r = req(GW, "POST", "/api/capture/trigger", {"stream_id": SID, "alarm": True}); check("trigger arm: 201 via trigger_arm", r.status == 201 and count("trigger_arm") == 1, f"{r.status} {r.text()[:100]}")
r = req(GW, "DELETE", "/api/capture/trigger", {"stream_id": SID}); check("trigger disarm: 200 {trigger: ...}", r.status == 200 and r.json() == {"trigger": {"armed": False}}, f"{r.status} {r.text()[:100]}")
# a probe-engine id still reaches legacy for ids it does not know, and a missing stream_id is forwarded unchanged
r = req(GW, "POST", "/api/capture", {}); l = req(L, "POST", "/api/capture", {})
check("missing stream_id is forwarded to legacy (same answer)", same(r, l)[0], same(r, l)[1])
# disabled CR: legacy texts, and nothing published
nbefore = len(seen)
r = req(GW, "GET", f"/api/streams/{OFF}/thumbnail"); check("disabled CR thumbnail: 200 {eligible:false, reason:'Input is disabled'}", r.status == 200 and r.json() == {"eligible": False, "reason": "Input is disabled"}, f"{r.status} {r.text()}")
r = req(GW, "GET", f"/api/streams/{OFF}/pidstats"); check("disabled CR pidstats: 400 'input is not running'", r.status == 400 and r.json() == {"error": "input is not running"}, f"{r.status} {r.text()}")
r = req(GW, "POST", "/api/capture", {"stream_id": OFF}); check("disabled CR capture: 400 'stream is not running'", r.status == 400 and r.json() == {"error": "stream is not running"}, f"{r.status} {r.text()}")
check("no NATS request for the disabled CR", len(seen) == nbefore)
# /v1/probe
r = req(GW, "POST", f"/v1/probe/{SID}/state", {}); check("/v1/probe/si11-fake/state -> 200 result", r.status == 200 and r.json() == {"status": "running"}, f"{r.status} {r.text()}")
r = req(GW, "POST", "/v1/probe/hbo/state", {}); check("/v1/probe/<legacy id>/state -> 409 'source is run by legacy-core'", r.status == 409 and r.json() == {"error": "source is run by legacy-core"}, f"{r.status} {r.text()}")
r = req(GW, "POST", "/v1/probe/si11-nope/state", {}); check("/v1/probe/<unknown id>/state -> 404 'unknown input'", r.status == 404, f"{r.status} {r.text()}")
r = req(GW, "POST", f"/v1/probe/{SID}/nonsense", {}); check("/v1/probe unknown verb -> 404", r.status == 404, f"{r.status} {r.text()}")
# timeout: the fake sleeps longer than the 5 s thumbnail budget
time.sleep(1.2); mode["slow"] = 7.0
t0 = time.time(); r = req(GW, "GET", f"/api/streams/{SID}/thumbnail", timeout=20); dt = time.time() - t0; mode["slow"] = 0
check(f"timeout: 400 'receiver command timed out' after {dt:.1f} s (budget 5 s)", r.status == 400 and r.json() == {"error": "receiver command timed out"} and 4.5 <= dt <= 7, f"{r.status} {r.text()} {dt:.1f}")
time.sleep(8)
# no responders: the fake goes away
run(stop()); time.sleep(0.5)
lat = []
for _ in range(5):
    r = req(GW, "GET", f"/api/streams/{SID}/pidstats?seconds=60"); lat.append(r.ms)
check("no responders: 400 'receiver is starting or restarting; retry shortly'", r.status == 400 and r.json() == {"error": "receiver is starting or restarting; retry shortly"}, f"{r.status} {r.text()}")
check(f"no responders answered fast (median {pct(lat, 50):.0f} ms, max {max(lat):.0f} ms; gate < 100 ms)", max(lat) < 100, str([round(x) for x in lat]))
r = req(GW, "POST", "/api/capture", {"stream_id": SID}); check("no responders on capture: same text", r.status == 400 and r.json() == {"error": "receiver is starting or restarting; retry shortly"}, f"{r.status} {r.text()}")
m = metrics_of(GW)
info("  gateway counters: " + json.dumps({k: v for k, v in m.items() if "nats" in k}))
sys.exit(finish())
