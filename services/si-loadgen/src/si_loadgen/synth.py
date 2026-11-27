"""Telemetry synthesizer (stage T): probe-shaped `si.telemetry.sample` messages for N sources at 1 Hz into the BENCH NATS (never the shared one: the guard checks the URL).
Shape = docs/design/cycle12-probe-worker.md 3.1 as in tests/cycle9/d_synth.py; ts = send time so the writer lag is applied_at - ts. Msg-Id probe/<source>/<boot>/s/<seq> as the real probe (a shared id makes JetStream drop every source but one)."""
from __future__ import annotations

import json
import random
import time
import uuid
from typing import Any

NET = ("iat_jitter_ms", "iat_max_ms", "df_ms", "mlr_pps", "loss_ts_packets", "pcr_oj_ms", "pcr_ac_ns", "pcr_drift_ppm", "rtp_jitter_ms", "receiver_lag_ms",
       "sample_interval_s", "socket_drops", "socket_drops_total", "telemetry_drops", "receiver_cpu_percent", "receiver_rss_bytes")
SHARED_NATS_HINT = "streaminsight-data"


def sample_message(source_id: str, seq: int, ts: float, boot: str, rng: random.Random, shadow: bool = False, active: bool = True,
                   pod: str = "synth", node: str = "synth") -> tuple[bytes, str]:
    row = {"ts": ts, "bitrate_bps": rng.uniform(1e6, 8e6), "packets": seq * 700, "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
           "pcr_interval_max_ms": rng.uniform(0, 40), **{c: rng.uniform(0, 100) for c in NET}}
    env = {"schema": "si.telemetry.sample", "v": 1, "id": str(uuid.uuid4()), "ts": ts, "source_id": source_id, "producer": "probe-worker@synth",
           "data": {"origin": "probe", "shadow": shadow, "active": active, "pod": pod, "node": node, "boot": boot, "seq": seq, "status": "running",
                    "row": row, "srt": None, "publisher_drops": 0}}
    return json.dumps(env, separators=(",", ":")).encode(), f"probe/{source_id}/{boot}/s/{seq}"


SHARED_NATS_NAMES = ("nats.streaminsight-data.svc", "nats.streaminsight-data.svc.cluster.local")


def _resolve(host: str) -> set[str]:
    import socket
    try:
        return {info[4][0] for info in socket.getaddrinfo(host, None)}
    except OSError:
        return set()


def refuse_shared(url: str, resolve: Any = _resolve, extra_ips: str | None = None) -> None:
    """Refuse the shared NATS however it is spelled: its name (`streaminsight-data`), ANY IP literal that is not loopback or an allow-listed bench address (the ClusterIP or pod IP of the
    shared service would get past a name check), the IPs of `C14_SHARED_NATS_IPS`, or a host name that resolves to an address the shared service names resolve to."""
    import ipaddress
    import os
    from urllib.parse import urlparse
    if SHARED_NATS_HINT in url:
        raise SystemExit(f"refusing to publish synthetic telemetry to {url}: that is the shared NATS (the bench uses its own)")
    host = (urlparse(url if "://" in url else "nats://" + url).hostname or "").strip("[]")
    allow = {x.strip() for x in os.environ.get("C14_BENCH_NATS_IPS", "").split(",") if x.strip()}
    shared_ips = {x.strip() for x in (extra_ips if extra_ips is not None else os.environ.get("C14_SHARED_NATS_IPS", "")).split(",") if x.strip()}
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        if str(ip) in shared_ips:
            raise SystemExit(f"refusing {url}: {ip} is an address of the shared NATS")
        if not ip.is_loopback and str(ip) not in allow:
            raise SystemExit(f"refusing {url}: a bare IP address ({ip}) could be the shared NATS service or pod; use the bench service name (c14-nats.si-c14-bench.svc) or list it in C14_BENCH_NATS_IPS")
        return
    mine = resolve(host)
    if mine & shared_ips:
        raise SystemExit(f"refusing {url}: {host} resolves to an address of the shared NATS")
    theirs = set().union(*(resolve(n) for n in SHARED_NATS_NAMES)) if mine else set()
    if mine & theirs:
        raise SystemExit(f"refusing {url}: {host} resolves to the same address as the shared NATS service")


async def load(url: str, sources: int, seconds: float, rate: float = 1.0, prefix: str = "c14-", report_every: int = 60,
               clock: Any = time.time, ids: list[str] | None = None) -> dict[str, Any]:                  # pragma: no cover (needs NATS)
    import asyncio

    import nats
    refuse_shared(url)
    nc = await nats.connect(url, connect_timeout=5, max_reconnect_attempts=-1, name="c14-synth")
    js = nc.jetstream()
    rng, boot = random.Random(1), uuid.uuid4().hex[:8]
    ids = ids or [f"{prefix}{i:04d}" for i in range(sources)]
    sent, t0, pending = 0, clock(), []
    for tick in range(int(seconds * rate)):
        slot = t0 + tick / rate
        for i, sid in enumerate(ids):
            delay = slot + i / (len(ids) * rate) - clock()
            if delay > 0:
                await asyncio.sleep(delay)
            body, mid = sample_message(sid, tick + 1, clock(), boot, rng)
            pending.append(asyncio.ensure_future(js.publish(f"si.v1.telemetry.sample.{sid}", body, headers={"Nats-Msg-Id": mid})))
            sent += 1
            if len(pending) >= 500:
                await asyncio.gather(*pending)
                pending = []
        if tick % report_every == report_every - 1:
            print(json.dumps({"tick": tick + 1, "sent": sent, "behind_s": round(clock() - (t0 + (tick + 1) / rate), 3)}), flush=True)
    if pending:
        await asyncio.gather(*pending)
    await nc.close()
    return {"done": True, "sent": sent, "sources": len(ids), "first_ts": t0, "last_ts": clock()}
