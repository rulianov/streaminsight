"""d_natscap.py <seconds> <outfile> : subscribe to '>' on the shared NATS and append every message (subject, headers, payload as hex-free raw) to the file (JSON lines, base64 payload)."""
import asyncio, base64, json, sys, time
import nats
secs, out = float(sys.argv[1]), sys.argv[2]
async def main():
    nc = await nats.connect("nats://nats.streaminsight-data.svc:4222"); n = 0
    f = open(out, "w")
    async def cb(m):
        nonlocal n; n += 1
        f.write(json.dumps({"s": m.subject, "h": dict(m.headers or {}), "d": base64.b64encode(m.data).decode()}) + "\n"); f.flush()
    await nc.subscribe(">", cb=cb)
    await asyncio.sleep(secs); await nc.drain(); f.close(); print("captured", n, "messages")
asyncio.run(main())
