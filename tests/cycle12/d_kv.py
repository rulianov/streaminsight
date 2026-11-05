import sys
sys.path.insert(0, "/work")
from lib12 import *

bucket = sys.argv[1] if len(sys.argv) > 1 else "SOURCE_STATE_SHADOW"
only = set(sys.argv[2:])

async def main():
    nc = await nats_connect()
    js = nc.jetstream()
    kv = await js.key_value(bucket)
    now = time.time()
    rows = []
    for key in sorted(await kv.keys()):
        if only and key not in only:
            continue
        e = await kv.get(key)
        v = json.loads(e.value)
        m = v.get("metrics") or {}
        rows.append((key, v.get("status"), round(m.get("bitrate_bps") or 0), round(now - v.get("published_at", 0), 1), m.get("timestamp_source"), v.get("rcvbuf_bytes"),
                     v.get("publisher_drops"), v.get("socket_drops_total", m.get("socket_drops_total")), v.get("receiver_restarts"), v.get("shadow"), v.get("boot", "")[:8]))
    for r in rows:
        print("KV " + " ".join(str(x) for x in r))
    await nc.close()
run(main())
