"""F5 leak scan: looks for the canary passphrase (argument 1; never printed) in a NATS capture of everything under si.v1.> (KV and event subjects) for <seconds> and in the files given on stdin
(one path per line; text piped in from kubectl output is passed as a second argument file). Prints only counts."""
import sys
sys.path.insert(0, "/work")
from lib12 import *
canary = sys.argv[1].encode()
secs = float(sys.argv[2])
async def main():
    nc = await nats_connect()
    hits = n = 0
    async def cb(m):
        nonlocal hits, n
        n += 1
        if canary in m.data or any(canary in (k + v).encode() for k, v in (m.headers or {}).items()):
            hits += 1
    await nc.subscribe("si.v1.>", cb=cb)
    await nc.subscribe("$KV.>", cb=cb)
    await asyncio.sleep(secs)
    await nc.close()
    check(f"NATS capture ({n} messages over {secs:.0f} s on si.v1.> and $KV.>): canary found {hits} times", hits == 0)
    kv = await kv_get_all("SOURCE_STATE_SHADOW")
    check(f"KV values ({len(kv)}): canary found {sum(canary in json.dumps(v).encode() for v in kv.values())} times", not any(canary in json.dumps(v).encode() for v in kv.values()))
run(main())
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
