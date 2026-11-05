import sys
sys.path.insert(0, "/work")
from lib12 import *
import datetime
sid = sys.argv[1]
async def main():
    import nats
    from nats.js.api import ConsumerConfig, DeliverPolicy
    nc = await nats.connect(NATS); js = nc.jetstream()
    st = datetime.datetime.fromtimestamp(time.time() - 1500, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    sub = await js.subscribe(f"si.v1.telemetry.sample.{sid}", stream="TELEMETRY", ordered_consumer=True, config=ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_TIME, opt_start_time=st))
    pts = []
    for _ in range(1500):
        try:
            m = await sub.next_msg(timeout=2)
        except Exception:
            break
        d = json.loads(m.data)["data"]
        if d.get("srt"):
            pts.append(d["srt"])
    await nc.close()
    mins = {}
    for p in pts:
        if p.get("connected") and not p.get("stale") and p.get("rtt_ms") is not None:
            mins.setdefault(int(p["t"] // 60) * 60, []).append(p["rtt_ms"])
    s, rep, _ = jget(L, f"/api/streams/{sid}/srt?since={time.time() - 1500}&until={time.time()}")
    hist = {int(h["t"]): h for h in rep["history"]}
    print("sample point keys:", sorted(pts[-1].keys()) if pts else None)
    for m0 in sorted(mins)[-8:]:
        a = mins[m0]
        print(m0, "P rtt avg", round(sum(a) / len(a), 3), "n", len(a), "L", {k: hist.get(m0, {}).get(k) for k in ("rtt_ms", "rtt_min_ms", "rtt_max_ms", "packetsLost", "packetsRetransmitted")})
run(main())
