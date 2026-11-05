"""RS monitor (runs in the driver pod, same node clock as the probes): follows KV key <cr> and RECEIVER_RESTART alarms of <source id> for <seconds> and prints JSON lines
{"t","k":"kv","status","bps","pid","boot","pod_uid","pub"} on every change of (status, bitrate>0, receiver_pid, boot, pod_uid) and {"t","k":"alarm","code","msg","ats"} for alarms of the source."""
import sys
sys.path.insert(0, "/work")
from lib12 import *
key, sid, secs = sys.argv[1], sys.argv[2], float(sys.argv[3])

async def main():
    nc = await nats_connect()
    kv = await (nc.jetstream()).key_value("SOURCE_STATE_SHADOW")

    async def on_alarm(m):
        try:
            d = json.loads(m.data)
        except Exception:  # noqa: BLE001
            return
        if d.get("source_id") == sid and d.get("data", {}).get("origin") == "probe":
            print(json.dumps({"t": time.time(), "k": "alarm", "code": d["data"]["code"], "msg": d["data"]["message"][:160], "ats": d["ts"], "prio": d["data"]["priority"]}), flush=True)
    await nc.subscribe("si.v1.alarm.raised", cb=on_alarm)
    last, end = None, time.time() + secs
    while time.time() < end:
        try:
            e = await kv.get(key)
            v = json.loads(e.value)
            m = v.get("metrics") or {}
            cur = (v.get("status"), (m.get("bitrate_bps") or 0) > 0, v.get("receiver_pid"), v.get("boot"), v.get("pod_uid"))
            if cur != last:
                print(json.dumps({"t": time.time(), "k": "kv", "status": cur[0], "bps": round(m.get("bitrate_bps") or 0), "pid": cur[2], "boot": (cur[3] or "")[:8], "pod_uid": (cur[4] or "")[:8], "pub": v.get("published_at")}), flush=True)
                last = cur
        except Exception as exc:  # noqa: BLE001
            cur = ("absent", False, None, None, None)
            if cur != last:
                print(json.dumps({"t": time.time(), "k": "kv", "status": "absent", "err": type(exc).__name__}), flush=True)
                last = cur
        await asyncio.sleep(0.25)
    await nc.close()
run(main())
