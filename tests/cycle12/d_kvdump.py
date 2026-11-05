import sys
sys.path.insert(0, "/work")
from lib12 import *
key = sys.argv[1]
async def main():
    nc = await nats_connect(); kv = await (nc.jetstream()).key_value("SOURCE_STATE_SHADOW")
    v = json.loads((await kv.get(key)).value)
    def walk(o, p=""):
        if isinstance(o, dict):
            for k, x in o.items():
                if k in ("pid_packets", "pes_timing", "pid_names", "thumbnail"): print(p + k, "<skipped>"); continue
                walk(x, p + k + ".")
        else:
            s = json.dumps(o)
            print(p[:-1], "=", s[:90] if "url" not in p else "<url>")
    walk(v)
    print("SIZE", len(json.dumps(v)))
    await nc.close()
run(main())
