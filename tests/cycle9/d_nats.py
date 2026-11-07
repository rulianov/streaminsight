"""NATS admin helper (nats-py), run in si9-drv. The server is the first argument (shared NATS = read-only use; scratch NATS = anything).
    d_nats.py <server> info [stream]                  stream state + config (JSON)
    d_nats.py <server> subjects [filter]              message counts per subject (JSON)
    d_nats.py <server> setup                          scratch only: create TELEMETRY (si.v1.telemetry.>, 2 m dedupe, 10 min, 768 MiB) and KV SI_LEGACY_BRIDGE
    d_nats.py <server> kv <bucket> <key>              {revision, value}
    d_nats.py <server> pub <subject> <json> [msg-id [shadow]]   JetStream publish -> PubAck JSON
    d_nats.py <server> req <subject> <json>           core request
"""
import asyncio
import json
import sys

import nats
from nats.js.api import StreamConfig


async def main():
    server, cmd, args = sys.argv[1], sys.argv[2], sys.argv[3:]
    nc = await nats.connect(server, connect_timeout=5)
    js = nc.jetstream()
    try:
        if cmd == "info":
            si = await js.stream_info(args[0] if args else "TELEMETRY")
            print(json.dumps({"messages": si.state.messages, "bytes": si.state.bytes, "first_seq": si.state.first_seq, "last_seq": si.state.last_seq,
                              "subjects": si.config.subjects, "max_bytes": si.config.max_bytes, "max_age": si.config.max_age,
                              "duplicate_window": si.config.duplicate_window, "consumers": si.state.consumer_count}))
        elif cmd == "subjects":
            si = await js.stream_info("TELEMETRY", subjects_filter=args[0] if args else ">")
            print(json.dumps(si.state.subjects or {}))
        elif cmd == "setup":
            await js.add_stream(StreamConfig(name="TELEMETRY", subjects=["si.v1.telemetry.>"], duplicate_window=120, max_age=600, max_bytes=768 * 1024 * 1024))
            await js.create_key_value(bucket="SI_LEGACY_BRIDGE", history=1)
            print("ok")
        elif cmd == "kv":
            kv = await js.key_value(args[0])
            e = await kv.get(args[1])
            print(json.dumps({"revision": e.revision, "value": json.loads(e.value)}))
        elif cmd == "pub":
            hdr = {}
            if len(args) > 2:
                hdr["Nats-Msg-Id"] = args[2]
            if len(args) > 3:
                hdr["Si-Shadow"] = args[3]
            ack = await js.publish(args[0], args[1].encode(), headers=hdr or None)
            print(json.dumps({"seq": ack.seq, "duplicate": bool(ack.duplicate), "stream": ack.stream}))
        elif cmd == "req":
            r = await nc.request(args[0], args[1].encode(), timeout=5)
            print(r.data.decode())
        else:
            raise SystemExit("unknown command")
    finally:
        await nc.close()


asyncio.run(main())
