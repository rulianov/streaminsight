"""N1/N2 evaluation: compares probe samples of source ids A and B (two probes on the same multicast group) over [now - window, now - 5 s] from TELEMETRY:
aligned bitrate means, counter increments (cc/tei/sync), sample counts. Usage: d_n.py <A> <B> <window_s> [exact]"""
import sys
sys.path.insert(0, "/work")
from lib12 import *
import datetime
A, B, win = sys.argv[1], sys.argv[2], float(sys.argv[3])
exact = len(sys.argv) > 4

async def main():
    import nats
    from nats.js.api import ConsumerConfig, DeliverPolicy
    nc = await nats.connect(NATS, connect_timeout=5)
    js = nc.jetstream()
    end = time.time() - 5
    start = end - win
    st = datetime.datetime.fromtimestamp(start - 3, datetime.timezone.utc).isoformat().replace("+00:00", "Z")
    rows = {A: [], B: []}
    for sid in (A, B):
        sub = await js.subscribe(f"si.v1.telemetry.sample.{sid}", stream="TELEMETRY", ordered_consumer=True,
                                 config=ConsumerConfig(deliver_policy=DeliverPolicy.BY_START_TIME, opt_start_time=st))
        while True:
            try:
                m = await sub.next_msg(timeout=3)
            except Exception:  # noqa: BLE001
                break
            r = json.loads(m.data)["data"]["row"]
            if r["ts"] > end:
                break                                         # live stream: stop at the end of the window instead of waiting for silence
            rows[sid].append((r["ts"], r["bitrate_bps"], r["cc_errors"], r["tei_errors"], r["sync_errors"], r.get("socket_drops_total")))
    await nc.close()
    for sid in (A, B):
        rows[sid] = sorted(x for x in rows[sid] if start <= x[0] <= end)
    ra, rb = rows[A], rows[B]
    info(f"  samples: {A}={len(ra)} {B}={len(rb)} in {win:.0f} s")
    check(f"both receive (>= 90% of the seconds): {len(ra)}/{len(rb)}", len(ra) > 0.9 * win and len(rb) > 0.9 * win)
    bi = 0
    pairs = []
    for x in ra:
        while bi < len(rb) and rb[bi][0] < x[0] - 0.5:
            bi += 1
        if bi < len(rb) and abs(rb[bi][0] - x[0]) <= 0.5:
            pairs.append((x, rb[bi]))
    if pairs:
        ma = sum(p[0][1] for p in pairs) / len(pairs)
        mb = sum(p[1][1] for p in pairs) / len(pairs)
        d = abs(ma - mb) / ma * 100
        check(f"aligned bitrate mean difference {d:.4f}% < 0.1% (n={len(pairs)})", d < 0.1)
    def inc(rs, i):
        t, p = 0, None
        for r in rs:
            if p is not None:
                t += r[i] - p if r[i] >= p else r[i]
            p = r[i]
        return t
    for i, nm in ((2, "cc_errors"), (3, "tei_errors"), (4, "sync_errors")):
        a, b = inc(ra, i), inc(rb, i)
        check(f"{nm} increments equal ({a} vs {b})" if exact else f"{nm} increments ({a} vs {b}) within 1", a == b if exact else abs(a - b) <= 1)
    check("socket_drops_total 0 on both", max([x[5] or 0 for x in ra + rb] or [0]) == 0)
run(main())
print(f"-- {PASSED} passed, {FAILED} failed")
sys.exit(1 if FAILED else 0)
