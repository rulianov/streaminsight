"""SCRATCH: publish N ts-analysis-shaped native events to the scratch NATS (si.v1.scte35.event) and wait until they are rows in the scratch schema.
    d_seed.py <count> <stream_id> <analysis_id>      prints the number of native rows afterwards"""
import asyncio
import json
import sys
import time
import uuid

import nats

from lib8 import jget, pg


async def main():
    n, stream, aid = int(sys.argv[1]), sys.argv[2], int(sys.argv[3])
    nc = await nats.connect("nats://si8s-nats:4222")
    js = nc.jetstream()
    base = jget(("si8s-legacy", 80), "/api/scte35?limit=1")[1][0]["data"]
    for i in range(n):
        t = time.time()
        e = {"schema": "si.scte35.event", "v": 1, "id": str(uuid.uuid4()), "ts": t, "source_id": stream, "producer": "ts-analysis@1.1.0",
             "data": {"origin": "file", "analysis_id": aid, "path": "/x/" + stream.split(":")[-1], "event": dict(base, timestamp=t, command="splice_insert")}}
        await js.publish("si.v1.scte35.event", json.dumps(e).encode(), headers={"Nats-Msg-Id": f"ts-analysis/{aid}/scte35/{i}/{uuid.uuid4()}"})
    await nc.close()
    c = pg("scscratch")
    for _ in range(40):
        got = c.execute("SELECT count(*) FROM scte35 WHERE analysis_id=%s", (aid,)).fetchone()[0]
        if got >= n:
            break
        time.sleep(0.5)
    print(c.execute("SELECT count(*) FROM scte35 WHERE origin <> 'legacy'").fetchone()[0])


asyncio.run(main())
