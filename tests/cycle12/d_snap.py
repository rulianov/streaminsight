import sys
sys.path.insert(0, "/work")
from lib12 import *
key = sys.argv[1]
async def main():
    nc = await nats_connect()
    kv = await (nc.jetstream()).key_value("SOURCE_STATE_SHADOW")
    try:
        v = json.loads((await kv.get(key)).value)
    except Exception as exc:  # noqa: BLE001
        print(json.dumps({"error": type(exc).__name__})); return
    m = v.get("metrics") or {}
    print(json.dumps({"status": v.get("status"), "boot": v.get("boot"), "pid": v.get("receiver_pid"), "packets": m.get("packets"), "bytes": m.get("bytes"), "bps": m.get("bitrate_bps"),
                      "pub": v.get("published_at"), "age": round(time.time() - v.get("published_at", 0), 1), "publisher_drops": v.get("publisher_drops"), "meta_failures": v.get("probe_meta_failures"),
                      "analysis_failures": v.get("analysis_failures"), "restarts": v.get("receiver_restarts"), "now": time.time()}))
    await nc.close()
run(main())
