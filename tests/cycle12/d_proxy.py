"""TCP proxy for blackhole tests (F1): listens on :4222 and forwards to the real NATS. While the flag file /work/bh exists, bytes in BOTH directions are read and discarded and new connections are
accepted but never answered (a blackhole: the peer sees an established connection that does not answer). When the flag disappears, every connection that was open during the blackhole is closed
(clients reconnect) and forwarding resumes. The shared NATS server is never touched."""
import asyncio
import os
import sys
import time

UP = ("nats.streaminsight-data.svc", 4222)
FLAG = "/work/bh"
held: set = set()


async def pipe(r, w, other_w, tag):
    try:
        while True:
            data = await r.read(65536)
            if not data:
                break
            if os.path.exists(FLAG):
                continue                                   # blackhole: swallow
            other_w.write(data)
            await other_w.drain()
    except Exception:  # noqa: BLE001
        pass
    finally:
        for x in (w, other_w):
            try:
                x.close()
            except Exception:  # noqa: BLE001
                pass


async def handle(cr, cw):
    if os.path.exists(FLAG):                               # new connection during a blackhole: accept, never answer
        held.add(cw)
        while os.path.exists(FLAG):
            await asyncio.sleep(0.2)
        held.discard(cw)
        cw.close()
        return
    try:
        ur, uw = await asyncio.open_connection(*UP)
    except Exception:  # noqa: BLE001
        cw.close()
        return
    held.add(cw)
    held.add(uw)
    await asyncio.gather(pipe(cr, cw, uw, "c2s"), pipe(ur, uw, cw, "s2c"))
    held.discard(cw)
    held.discard(uw)


async def watcher():
    was = False
    while True:
        now = os.path.exists(FLAG)
        if was and not now:                                # blackhole lifted: drop the connections that lived through it
            for w in list(held):
                try:
                    w.close()
                except Exception:  # noqa: BLE001
                    pass
            held.clear()
            print(time.strftime("%T"), "blackhole lifted: closed held connections", flush=True)
        if now and not was:
            print(time.strftime("%T"), "blackhole on", flush=True)
        was = now
        await asyncio.sleep(0.2)


async def tarpit(cr, cw):
    await asyncio.sleep(3600)


async def main():
    if len(sys.argv) > 1 and sys.argv[1] == "tarpit":     # accepts connections on the given port and never answers (a hung HTTP dependency)
        srv = await asyncio.start_server(tarpit, "0.0.0.0", int(sys.argv[2]))
        print("tarpit up", flush=True)
        await srv.serve_forever()
    srv = await asyncio.start_server(handle, "0.0.0.0", 4222)
    print("proxy up", flush=True)
    await asyncio.gather(srv.serve_forever(), watcher())

asyncio.run(main())
