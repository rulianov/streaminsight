"""Create the streams and KV buckets of the BENCH NATS (design section 3): TELEMETRY (10 min / 1 GiB), EVENTS (1 h / 256 MiB), KV SOURCE_STATE_SHADOW, SOURCE_STATE (ttl 90 s),
KV C14_RESULTS. Refuses the shared NATS."""
from __future__ import annotations

import re
from typing import Any

from .synth import refuse_shared


def seconds(text: str) -> float:
    m = re.fullmatch(r"(\d+)(s|m|h)", text)
    if not m:
        raise ValueError(f"bad duration {text!r}")
    return int(m.group(1)) * {"s": 1, "m": 60, "h": 3600}[m.group(2)]


def stream_specs(streams: dict[str, Any]) -> dict[str, dict[str, Any]]:
    """{name: config kwargs} for nats-py. Subjects as the production streams (deploy/platform/nats/streams.yaml)."""
    return {
        "TELEMETRY": {"kind": "stream", "subjects": ["si.v1.telemetry.>"], "max_age": seconds(streams["telemetry"]["maxAge"]), "max_bytes": int(streams["telemetry"]["maxBytes"]),
                      "duplicate_window": 120.0},
        "EVENTS": {"kind": "stream", "subjects": ["si.v1.scte35.>", "si.v1.analysis.>", "si.v1.alarm.>", "si.v1.health.>"], "max_age": seconds(streams["events"]["maxAge"]),
                   "max_bytes": int(streams["events"]["maxBytes"]), "duplicate_window": 120.0},
        "SOURCE_STATE_SHADOW": {"kind": "kv", "history": 1, "max_bytes": int(streams["kvStateShadow"]["maxBytes"])},
        "SOURCE_STATE": {"kind": "kv", "history": 1, "ttl": seconds(streams["kvState"]["ttl"]), "max_bytes": int(streams["kvState"]["maxBytes"])},
        "C14_RESULTS": {"kind": "kv", "history": 1, "max_bytes": int(streams["kvResults"]["maxBytes"])},
        # the scratch health-service of stage C4 (chart refuses its own release on the production bucket names)
        "NODE_STATE_C14": {"kind": "kv", "history": 1, "max_bytes": 16 * 2**20},
        "SOURCE_STATE_C14": {"kind": "kv", "history": 1, "max_bytes": 16 * 2**20},
        "SI_LEGACY_BRIDGE_C14": {"kind": "kv", "history": 1, "max_bytes": 16 * 2**20},
    }


async def setup(url: str, streams: dict[str, Any]) -> list[str]:                  # pragma: no cover (needs NATS)
    import nats
    from nats.js.api import KeyValueConfig, StreamConfig
    refuse_shared(url)
    nc = await nats.connect(url, connect_timeout=5)
    js = nc.jetstream()
    made = []
    for name, spec in stream_specs(streams).items():
        if spec["kind"] == "stream":
            await js.add_stream(StreamConfig(name=name, subjects=spec["subjects"], max_age=spec["max_age"], max_bytes=spec["max_bytes"], duplicate_window=spec["duplicate_window"],
                                             storage="file"))
        else:
            await js.create_key_value(KeyValueConfig(bucket=name, history=spec["history"], ttl=spec.get("ttl"), max_bytes=spec["max_bytes"], storage="file"))
        made.append(name)
    await nc.close()
    return made
