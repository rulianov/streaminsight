"""d_gaps.py <seconds> [id-regex]: subscribe to si.v1.telemetry.sample.* and report, per source, the longest gap between two samples from ANY pod (a make-before-break publishes from both,
so the union is what a consumer sees). Prints `GAP <source> <max_gap_s> <samples>` for the busiest-gap sources and FAILs a source whose gap exceeds 5 s (G12 criterion for callers and multicast)."""
import re
from lib13 import *

seconds = float(sys.argv[1])
pattern = re.compile(sys.argv[2]) if len(sys.argv) > 2 else None


async def main():
    nc = await nats_connect()
    last, worst, count = {}, {}, {}

    async def on_msg(msg):
        sid = msg.subject.rsplit(".", 1)[-1]
        if pattern and not pattern.search(sid):
            return
        now = time.time()
        if sid in last:
            worst[sid] = max(worst.get(sid, 0.0), now - last[sid])
        last[sid] = now
        count[sid] = count.get(sid, 0) + 1

    await nc.subscribe("si.v1.telemetry.sample.*", cb=on_msg)
    await asyncio.sleep(seconds)
    await nc.close()
    for sid in sorted(worst, key=worst.get, reverse=True)[:20]:
        info(f"GAP {sid} {worst[sid]:.2f} {count[sid]}")
    bad_ones = [s for s, g in worst.items() if g > 5.0]
    check(f"no source with a telemetry gap above 5 s ({len(worst)} sources watched)", not bad_ones, ",".join(bad_ones))

run(main())
finish()
