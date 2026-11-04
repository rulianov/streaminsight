"""NATS admin helper (nats-py), run in si7-drv. The server is the first argument (shared NATS = read-only use; scratch NATS = anything).
    d_nats.py <server> info [stream]                  stream state + config (JSON)
    d_nats.py <server> subjects [filter]              message counts per subject (JSON)
    d_nats.py <server> setup                          scratch only: create EVENTS (si.v1.alarm.>, 2 m dedupe) and KV SI_LEGACY_BRIDGE
    d_nats.py <server> kv <bucket> <key>              {revision, value}
    d_nats.py <server> pub <subject> <json> [msg-id]  JetStream publish -> PubAck JSON
    d_nats.py <server> rmm <seq> [seq...]             delete stream messages (scratch only)
    d_nats.py <server> dump <from_seq> [subject-filter]  one JSON line per message: seq, subject, hdr, data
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
            si = await js.stream_info(args[0] if args else "EVENTS")
            print(json.dumps({"messages": si.state.messages, "bytes": si.state.bytes, "first_seq": si.state.first_seq, "last_seq": si.state.last_seq,
                              "subjects": si.config.subjects, "max_bytes": si.config.max_bytes, "max_age": si.config.max_age,
                              "duplicate_window": si.config.duplicate_window, "storage": str(si.config.storage), "num_deleted": si.state.num_deleted}))
        elif cmd == "subjects":
            si = await js.stream_info("EVENTS", subjects_filter=args[0] if args else ">")
            print(json.dumps(si.state.subjects or {}))
        elif cmd == "setup":
            await js.add_stream(StreamConfig(name="EVENTS", subjects=["si.v1.alarm.>"], duplicate_window=120, max_bytes=64 * 1024 * 1024))
            await js.create_key_value(bucket="SI_LEGACY_BRIDGE", history=1)
            print("ok")
        elif cmd == "kv":
            kv = await js.key_value(args[0])
            e = await kv.get(args[1])
            print(json.dumps({"revision": e.revision, "value": json.loads(e.value)}))
        elif cmd == "pub":
            hdr = {"Nats-Msg-Id": args[2]} if len(args) > 2 else None
            ack = await js.publish(args[0], args[1].encode(), headers=hdr)
            print(json.dumps({"seq": ack.seq, "duplicate": bool(ack.duplicate), "stream": ack.stream}))
        elif cmd == "rmm":
            for s in args:
                await js.delete_msg("EVENTS", int(s))
            print("deleted", len(args))
        elif cmd == "dump":
            start, filt = int(args[0]), (args[1] if len(args) > 1 else None)
            si = await js.stream_info("EVENTS")
            for seq in range(start, si.state.last_seq + 1):
                try:
                    m = await js.get_msg("EVENTS", seq)
                except Exception:        # noqa: BLE001  (deleted)
                    continue
                if filt and not _match(filt, m.subject):
                    continue
                print(json.dumps({"seq": m.seq, "subject": m.subject, "hdr": dict(m.headers or {}), "data": json.loads(m.data)}))
        elif cmd == "purge_to":
            await js.purge_stream("EVENTS", seq=int(args[0]))
            print("purged below", args[0])
        elif cmd == "req":
            r = await nc.request(args[0], args[1].encode(), timeout=5)
            print(r.data.decode())
    finally:
        await nc.close()


def _match(filt, subject):
    f, s = filt.split("."), subject.split(".")
    for i, tok in enumerate(f):
        if tok == ">":
            return True
        if i >= len(s) or (tok != "*" and tok != s[i]):
            return False
    return len(f) == len(s)


asyncio.run(main())
