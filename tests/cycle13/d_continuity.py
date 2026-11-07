"""d_continuity.py <bucket> <cr-name> <seconds> [interval]: sample the KV state of one source and prove the receiver was never disturbed.
Pass when over the whole interval: one boot id and one receiver_pid, status always running, bitrate never 0, the packet counter never goes backwards,
receiver_restarts unchanged, the pod uid unchanged. Prints the bitrate range and, last, a `SAMPLES n bitrate_min bitrate_max` line."""
from lib13 import *

bucket, key, seconds = sys.argv[1], sys.argv[2], float(sys.argv[3])
interval = float(sys.argv[4]) if len(sys.argv) > 4 else 1.0


async def main():
    nc = await nats_connect()
    kv = await nc.jetstream().key_value(bucket)
    seen, end = [], time.time() + seconds
    while time.time() < end:
        try:
            seen.append(json.loads((await kv.get(key)).value))
        except Exception:                                      # noqa: BLE001
            seen.append(None)
        await asyncio.sleep(interval)
    await nc.close()
    good = [s for s in seen if s]
    check("KV readable at every sample", len(good) == len(seen), f"{len(seen) - len(good)} missing")
    check("one boot id", len({s.get("boot") for s in good}) == 1)
    check("one receiver_pid", len({s.get("receiver_pid") for s in good}) == 1)
    check("one pod uid", len({s.get("pod_uid") for s in good}) == 1)
    check("status running throughout", all(s.get("status") == "running" for s in good), str({s.get("status") for s in good}))
    rates = [int((s.get("metrics") or {}).get("bitrate_bps") or 0) for s in good]
    check("no sample with bitrate 0", all(r > 0 for r in rates), f"min {min(rates or [0])}")
    packets = [(s.get("metrics") or {}).get("packets") for s in good if (s.get("metrics") or {}).get("packets") is not None]
    check("packet counter monotonic", all(b >= a for a, b in zip(packets, packets[1:])))
    check("receiver_restarts unchanged", len({s.get("receiver_restarts") for s in good}) == 1)
    print("SAMPLES", len(good), min(rates or [0]), max(rates or [0]))

run(main())
finish()
