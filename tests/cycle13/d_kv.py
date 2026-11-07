"""d_kv.py <bucket> <cr-name>: one compact line of the KV state (no URLs): `KV <cr> <status> <pod> <uid> <boot> <receiver_pid> <bitrate> <active> <shadow> <memory_current> <oom_kill>`."""
from lib13 import *

bucket, key = sys.argv[1], sys.argv[2]


async def main():
    v = await kv_get(bucket, key)
    if v is None:
        print(f"KV {key} missing")
        return
    m, cg = v.get("metrics") or {}, v.get("cgroup") or {}
    print("KV", key, v.get("status"), v.get("pod"), v.get("pod_uid"), v.get("boot"), v.get("receiver_pid"), int(m.get("bitrate_bps") or 0), v.get("active"), v.get("shadow"),
          cg.get("memory_current"), cg.get("oom_kill"), "recording" if v.get("recording") else "-")

run(main())
