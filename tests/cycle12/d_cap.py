"""NATS capture request straight to a scratch probe (no gateway, the scratch pod has no CR): d_cap.py <source id> <analyze 0|1> -> prints the timing and the reply."""
import sys
sys.path.insert(0, "/work")
from lib12 import *
sid, analyze = sys.argv[1], sys.argv[2] == "1"
async def main():
    nc = await nats_connect()
    t0 = time.time()
    try:
        r = await nc.request(f"si.v1.probe.cmd.{sid}.capture", json.dumps({"v": 1, "args": {"meta": {"title": "c12 F3F4", "reference": "r", "description": "d"}, "analyze": analyze}}).encode(),
                             timeout=30, headers={"Si-Timeout-Ms": "30000"})
        d = json.loads(r.data)
        print(f"REPLY {time.time() - t0:.2f}s {json.dumps(d)[:200]}")
    except Exception as exc:  # noqa: BLE001
        print(f"ERR {type(exc).__name__} {time.time() - t0:.2f}s")
    await nc.close()
run(main())
