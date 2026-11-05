import sys
sys.path.insert(0, "/work")
from lib12 import *

async def main():
    nc = await nats_connect()
    js = nc.jetstream()
    kv = await js.key_value("SOURCE_STATE_SHADOW")
    st = await kv.status()
    info(f"bucket {st.bucket} history={st.history} ttl={st.ttl}s values={st.values}")
    si = await js.stream_info("KV_SOURCE_STATE_SHADOW")
    c = si.config
    info(f"stream max_bytes={c.max_bytes} max_msg_size={c.max_msg_size} storage={c.storage} replicas={c.num_replicas} max_age={c.max_age}")
    check("KV SOURCE_STATE_SHADOW exists, history 1", st.history == 1)
    check("KV max-age 90 s (deployed value; design said 30 s)", abs(st.ttl - 90) < 1 or st.ttl == 90, f"ttl={st.ttl}")
    check("KV max value size 64 KiB", c.max_msg_size == 65536, f"max_msg_size={c.max_msg_size}")
    for s in ("TELEMETRY", "EVENTS"):
        i = await js.stream_info(s)
        info(f"{s} bytes={i.state.bytes} msgs={i.state.messages} max_bytes={i.config.max_bytes} max_age={i.config.max_age}")
    await nc.close()
run(main())
finish()
