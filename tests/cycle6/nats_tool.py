#!/usr/bin/env python3
"""NATS JetStream helper, run INSIDE a ts-analysis pod (nats-py is in the image):
  kubectl exec -i deploy/ts-analysis-api -- python - <cmd> [args] < nats_tool.py
Commands (all read-only except `publish-dup` and `purge`):
  info                      stream EVENTS config and state as one JSON line
  dump <subject-filter> [--from-seq N] [--analysis ID]   stored messages matching the filter (from stream sequence N on, only those of analysis ID) as JSON lines {seq, subject, headers, data}
  last-seq                  last sequence number of the stream
  publish-dup <subject> <msg-id> <payload-file-or-text>   re-publish one message with Nats-Msg-Id (dedupe test); prints the PubAck
  purge                     purge ALL messages of EVENTS (99-cleanup.sh with PURGE_EVENTS=1 only: the stream holds nothing but test messages until cycle 8)
env: NATS_URL (default nats://nats.streaminsight-data.svc:4222)"""
import asyncio
import json
import os
import sys

import nats
from nats.js.api import ConsumerConfig, DeliverPolicy


async def main() -> int:
    cmd, args = sys.argv[1], sys.argv[2:]
    nc = await nats.connect(os.environ.get("NATS_URL", "nats://nats.streaminsight-data.svc:4222"), connect_timeout=3)
    js = nc.jetstream()
    try:
        if cmd == "info":
            si = await js.stream_info("EVENTS")
            c, s = si.config, si.state
            print(json.dumps({"subjects": list(c.subjects), "retention": str(c.retention), "storage": str(c.storage),
                              "max_age_s": c.max_age, "max_bytes": c.max_bytes, "duplicate_window_s": c.duplicate_window,
                              "replicas": c.num_replicas, "messages": s.messages, "bytes": s.bytes, "first_seq": s.first_seq,
                              "last_seq": s.last_seq, "consumers": s.consumer_count}))
        elif cmd == "last-seq":
            print((await js.stream_info("EVENTS")).state.last_seq)
        elif cmd == "dump":
            from_seq = int(args[args.index("--from-seq") + 1]) if "--from-seq" in args else 0
            only = int(args[args.index("--analysis") + 1]) if "--analysis" in args else None
            cfg = ConsumerConfig(inactive_threshold=30)
            if from_seq:
                cfg = ConsumerConfig(inactive_threshold=30, deliver_policy=DeliverPolicy.BY_START_SEQUENCE, opt_start_seq=from_seq)
            sub = await js.pull_subscribe(args[0], stream="EVENTS", config=cfg)
            while True:
                try:
                    msgs = await sub.fetch(500, timeout=2)
                except nats.errors.TimeoutError:
                    break
                for m in msgs:
                    if only is not None and json.loads(m.data).get("data", {}).get("analysis_id") != only:
                        await m.ack()
                        continue
                    print(json.dumps({"seq": m.metadata.sequence.stream, "subject": m.subject,
                                      "headers": dict(m.headers or {}), "data": m.data.decode()}))
                    await m.ack()
            await sub.unsubscribe()
        elif cmd == "publish-dup":
            payload = open(args[2]).read() if os.path.exists(args[2]) else args[2]
            ack = await js.publish(args[0], payload.encode(), headers={"Nats-Msg-Id": args[1]})
            print(json.dumps({"seq": ack.seq, "duplicate": bool(ack.duplicate)}))
        elif cmd == "purge":
            await js.purge_stream("EVENTS")
            print("purged")
        else:
            print("unknown command", file=sys.stderr)
            return 2
    finally:
        await nc.close()
    return 0


sys.exit(asyncio.run(main()))
