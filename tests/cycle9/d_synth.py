"""Synthetic telemetry for the SCRATCH NATS (never the shared TELEMETRY stream), run in si9-drv.
    d_synth.py load <nats-url> --sources 2000 --seconds 2100 [--rate 1.0] [--prefix synth-]    probe-shaped samples, shadow=false, active=true, spread evenly over each second
    d_synth.py cases <nats-url>                                                                 the G8 cases (shadow, inactive, redelivery, overlap, out of range) on source c9-case
Sample shape = docs/design/cycle12-probe-worker.md 3.1 (row = the 9 fixed columns + NETWORK_COLUMNS). The generator keeps every message's ts = send time, so the writer lag is
measured as applied_at - ts. Msg-Id probe/synth/<boot>/s/<seq>.  Stream TELEMETRY has a 2 min duplicate window."""
import asyncio
import json
import random
import sys
import time
import uuid

import nats

NET = ("iat_jitter_ms", "iat_max_ms", "df_ms", "mlr_pps", "loss_ts_packets", "pcr_oj_ms", "pcr_ac_ns", "pcr_drift_ppm", "rtp_jitter_ms", "receiver_lag_ms",
       "sample_interval_s", "socket_drops", "socket_drops_total", "telemetry_drops", "receiver_cpu_percent", "receiver_rss_bytes")


def message(sid, seq, ts, boot, rng, shadow=False, active=True, srt=None):
    row = {"ts": ts, "bitrate_bps": rng.uniform(1e6, 8e6), "packets": seq * 700, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
           "pcr_interval_max_ms": rng.uniform(0, 40), **{c: rng.uniform(0, 100) for c in NET}}
    env = {"schema": "si.telemetry.sample", "v": 1, "id": str(uuid.uuid4()), "ts": ts, "source_id": sid, "producer": "probe-worker@synth",
           "data": {"origin": "probe", "shadow": shadow, "active": active, "pod": "synth", "node": "synth", "boot": boot, "seq": seq, "status": "running",
                    "row": row, "srt": srt, "publisher_drops": 0}}
    return json.dumps(env, separators=(",", ":")).encode(), f"probe/synth/{boot}/s/{seq}"


async def load(url, sources, seconds, rate, prefix):
    nc = await nats.connect(url, connect_timeout=5)
    js = nc.jetstream()
    rng = random.Random(1)
    boot = uuid.uuid4().hex[:8]
    ids = [f"{prefix}{i:04d}" for i in range(sources)]
    sent = 0
    t0 = time.time()
    pending = []
    for tick in range(int(seconds / (1 / rate))):
        slot = t0 + tick / rate
        for i, sid in enumerate(ids):
            due = slot + i / (sources * rate)
            delay = due - time.time()
            if delay > 0:
                await asyncio.sleep(delay)
            body, mid = message(sid, tick + 1, time.time(), boot, rng)
            pending.append(asyncio.ensure_future(js.publish(f"si.v1.telemetry.sample.{sid}", body, headers={"Nats-Msg-Id": mid})))
            sent += 1
            if len(pending) >= 500:
                await asyncio.gather(*pending)
                pending = []
        if tick % 60 == 59:
            print(json.dumps({"tick": tick + 1, "sent": sent, "behind_s": round(time.time() - (t0 + (tick + 1) / rate), 3)}), flush=True)
    if pending:
        await asyncio.gather(*pending)
    print(json.dumps({"done": True, "sent": sent, "sources": sources, "first_ts": t0, "last_ts": time.time()}), flush=True)
    await nc.close()


async def cases(url):
    nc = await nats.connect(url, connect_timeout=5)
    js = nc.jetstream()
    rng = random.Random(2)
    sid, boot_a, boot_b = "c9-case", "bootA", "bootB"
    t = time.time() - 60
    subj = f"si.v1.telemetry.sample.{sid}"

    async def pub(seq, ts, boot, **kw):
        body, mid = message(sid, seq, ts, boot, rng, **kw)
        hdr = {"Nats-Msg-Id": mid + kw.get("suffix", "")}
        if kw.get("shadow"):
            hdr["Si-Shadow"] = "true"
        return await js.publish(subj, body, headers=hdr)
    await pub(1, t + 0, boot_a)
    await pub(2, t + 1, boot_a)
    await pub(3, t + 2, boot_a, shadow=True)                          # shadow: skipped (header and flag)
    await pub(4, t + 3, boot_a, active=False)                         # inactive: skipped
    ack = await pub(2, t + 1, boot_a)                                 # redelivery inside the dedupe window: JetStream drops it
    print(json.dumps({"duplicate_within_window": bool(ack.duplicate)}))
    body, _ = message(sid, 2, t + 1, boot_a, rng)
    await js.publish(subj, body, headers={"Nats-Msg-Id": f"probe/synth/{boot_a}/s/2/beyond-window"})       # beyond the window: arrives twice, the key rejects it
    await pub(5, t + 4.1, boot_b)                                      # boot change within 0.5 s of the last stored ts? last stored is t+1 -> stored
    await pub(6, t + 4.3, boot_a)                                      # overlap: boot A while B is the last boot and ts < last + 0.5 -> dropped
    await pub(7, 5.0, boot_b)                                          # out of range: no partition
    await pub(8, t + 5, boot_b)
    print(json.dumps({"expected_rows": [t + 0, t + 1, t + 4.1, t + 5], "source": sid}))
    await nc.close()


def main():
    cmd, url = sys.argv[1], sys.argv[2]
    kv = dict(zip(sys.argv[3::2], sys.argv[4::2]))
    if cmd == "load":
        asyncio.run(load(url, int(kv.get("--sources", 2000)), float(kv.get("--seconds", 2100)), float(kv.get("--rate", 1.0)), kv.get("--prefix", "synth-")))
    elif cmd == "cases":
        asyncio.run(cases(url))
    else:
        raise SystemExit("unknown command")


main()
