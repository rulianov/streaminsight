"""kvsim (stages C2-C4): behaves like probe-worker 1.1.0 on the bench NATS for pods that kwok marks Running on fake nodes.

For every such pod: KV `SOURCE_STATE_SHADOW` put every 2 s with the real value shape (`state.kv.schema.json`), telemetry 1 Hz on `si.v1.telemetry.sample.<source>`, and the pod's
control subject `si.v1.probe.ctl.<pod_uid>.set_active` answered with the real Control semantics, so make-before-break rollouts on fake nodes complete exactly as on real ones.
Sharded: `--shard i/n` simulates the pods whose uid hash falls in the shard (one kvsim pod per 1,000 simulated sources).
"""
from __future__ import annotations

import hashlib
import json
import random
import time
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from .synth import refuse_shared, sample_message

KV_BUCKET = "SOURCE_STATE_SHADOW"
CTL_PREFIX = "si.v1.probe.ctl."


@dataclass
class SimPod:
    pod: str
    uid: str
    source_id: str
    cr_name: str
    node: str
    active: bool
    boot: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    seq: int = 0
    epoch: int = -1


def in_shard(uid: str, index: int, count: int) -> bool:
    return int(hashlib.sha256(uid.encode()).hexdigest(), 16) % count == index


def pod_from_object(obj: dict[str, Any]) -> SimPod | None:
    """A bench pod object -> SimPod, or None if kwok has not marked it Running or it is not an operator-made probe pod."""
    meta, status = obj.get("metadata") or {}, obj.get("status") or {}
    ann, labels = meta.get("annotations") or {}, meta.get("labels") or {}
    if status.get("phase") != "Running" or meta.get("deletionTimestamp") or not labels.get("streaminsight.io/cr"):
        return None
    try:
        spec = json.loads(ann.get("streaminsight.io/spec") or "{}")
    except ValueError:
        spec = {}
    source_id = spec.get("sourceId") or labels["streaminsight.io/cr"]
    return SimPod(pod=meta["name"], uid=meta["uid"], source_id=source_id, cr_name=labels["streaminsight.io/cr"], node=(obj.get("spec") or {}).get("nodeName", "kwok"),
                  active=ann.get("streaminsight.io/active", "true") == "true")


def kv_value(p: SimPod, now: float, rng: random.Random, shadow: bool = True, version: str = "1.2.0-sim") -> dict[str, Any]:
    """The state document, 2-5 KB like a real probe's (a pid table makes the size realistic), keys per state.kv.schema.json."""
    pids = {str(0x100 + i): {"packets": rng.randrange(10**6), "bitrate_bps": rng.uniform(1e4, 5e6), "cc_errors": 0} for i in range(24)}
    return {"id": p.source_id, "name": p.source_id, "url": "udp://127.0.0.1:0", "status": "running", "error": None, "pod": p.pod, "pod_uid": p.uid, "node": p.node,
            "boot": p.boot, "cr_name": p.cr_name, "shadow": shadow, "active": p.active, "published_at": now, "engine_hint": "probe", "publisher_drops": 0,
            "probe_meta_failures": 0, "analysis_failures": 0, "receiver_restarts": 0, "rcvbuf_bytes": 134217728, "version": version,
            "metrics": {"bitrate_bps": rng.uniform(1e6, 8e6), "packets": p.seq * 700, "cc_errors": 0, "pid_packets": pids},
            "cgroup": {"memory_current": 150 * 2**20, "inactive_file": 10 * 2**20, "memory_max": None, "oom_kill": 0}}


def control_reply(p: SimPod, payload: bytes) -> bytes:
    """Same rules as probe_worker.control.Control: strictly monotonic epoch, equal epoch with a different value is a 409, idempotent retries succeed."""
    def fail(status: int, text: str) -> bytes:
        return json.dumps({"ok": False, "status": status, "error": text}, separators=(",", ":")).encode()
    try:
        doc = json.loads(payload or b"")
    except ValueError:
        return fail(400, "invalid probe control request")
    args = doc.get("args") if isinstance(doc, dict) else None
    if not (isinstance(doc, dict) and set(doc) == {"v", "args"} and doc["v"] == 1 and isinstance(args, dict) and set(args) == {"active", "epoch"}
            and type(args["active"]) is bool and type(args["epoch"]) is int):
        return fail(400, "set_active needs boolean active and integer epoch")
    active, epoch = args["active"], args["epoch"]
    if epoch < p.epoch or (epoch == p.epoch and active != p.active):
        return fail(409, "stale epoch")
    p.active, p.epoch = active, epoch
    return json.dumps({"ok": True, "result": {"active": active, "epoch": epoch}}, separators=(",", ":")).encode()


class Simulator:
    """The pod set and the due-times; the async shell (`run`) feeds it from a pod watch and publishes what `due()` returns."""

    def __init__(self, shard: tuple[int, int] = (0, 1), kv_every_s: float = 2.0, tel_every_s: float = 1.0, clock: Callable[[], float] = time.time) -> None:
        self.shard, self.kv_every, self.tel_every, self.clock = shard, kv_every_s, tel_every_s, clock
        self.pods: dict[str, SimPod] = {}
        self._next_kv: dict[str, float] = {}
        self._next_tel: dict[str, float] = {}
        self.rng = random.Random(7)

    def apply(self, event_type: str, obj: dict[str, Any]) -> None:
        uid = (obj.get("metadata") or {}).get("uid", "")
        if not uid or not in_shard(uid, *self.shard):
            return
        sim = None if event_type == "DELETED" else pod_from_object(obj)
        if sim is None:
            self.pods.pop(uid, None)                          # deleted, terminating or not Running: its publications stop
            self._next_kv.pop(uid, None)
            self._next_tel.pop(uid, None)
            return
        known = self.pods.get(uid)
        if known is None:
            self.pods[uid] = sim
            now = self.clock()
            self._next_kv[uid] = now + self.rng.uniform(0, self.kv_every)           # spread the first puts
            self._next_tel[uid] = now + self.rng.uniform(0, self.tel_every)
        else:
            known.active = known.active if known.epoch >= 0 else sim.active           # the control verb wins over the annotation, as in the probe

    def due(self) -> tuple[list[tuple[str, bytes]], list[tuple[str, bytes, str]]]:
        """(kv puts [(key, value-json)], telemetry [(subject, body, msg-id)]) that are due now."""
        now = self.clock()
        kv: list[tuple[str, bytes]] = []
        tel: list[tuple[str, bytes, str]] = []
        for uid, p in self.pods.items():
            if now >= self._next_kv[uid]:
                self._next_kv[uid] = self._next_kv[uid] + self.kv_every if self._next_kv[uid] + self.kv_every > now else now + self.kv_every
                kv.append((p.cr_name, json.dumps(kv_value(p, now, self.rng), separators=(",", ":")).encode()))
            if now >= self._next_tel[uid] and p.active:
                self._next_tel[uid] = self._next_tel[uid] + self.tel_every if self._next_tel[uid] + self.tel_every > now else now + self.tel_every
                p.seq += 1
                body, mid = sample_message(p.source_id, p.seq, now, p.boot, self.rng, shadow=True, pod=p.pod, node=p.node)
                tel.append((f"si.v1.telemetry.sample.{p.source_id}", body, mid))
        return kv, tel


async def run(nats_url: str, namespace: str, shard: tuple[int, int] = (0, 1)) -> int:                    # pragma: no cover (needs NATS and an API server)
    import asyncio
    import threading

    import nats

    from .kubeapi import KubeApi
    refuse_shared(nats_url)
    api, sim = KubeApi(), Simulator(shard)
    nc = await nats.connect(nats_url, connect_timeout=5, max_reconnect_attempts=-1, name="c14-kvsim")
    js = nc.jetstream()
    loop = asyncio.get_running_loop()

    async def control(msg: Any) -> None:
        uid = msg.subject[len(CTL_PREFIX):].split(".")[0]
        pod = sim.pods.get(uid)
        if pod is not None:
            await msg.respond(control_reply(pod, msg.data))

    await nc.subscribe(CTL_PREFIX + "*.set_active", cb=control)

    def watch() -> None:
        path = f"/api/v1/namespaces/{namespace}/pods"
        while True:
            try:
                listing = api.get(path, {"labelSelector": "app.kubernetes.io/managed-by=source-controller"})
                for obj in listing.get("items", []):
                    loop.call_soon_threadsafe(sim.apply, "ADDED", obj)
                rv = (listing.get("metadata") or {}).get("resourceVersion", "")
                print(json.dumps({"event": "kvsim.watch_listed", "pods": len(listing.get("items", []))}), flush=True)
                for ev in api.watch(path, {"labelSelector": "app.kubernetes.io/managed-by=source-controller", "resourceVersion": rv}):
                    if ev.get("type") in ("ADDED", "MODIFIED", "DELETED"):
                        loop.call_soon_threadsafe(sim.apply, ev["type"], ev["object"])
            except Exception as exc:                           # noqa: BLE001  (relist after any watch failure)
                print(json.dumps({"event": "kvsim.watch_error", "error": repr(exc)}), flush=True)
                time.sleep(2)
    threading.Thread(target=watch, daemon=True).start()
    while True:
        kv, tel = sim.due()
        for key, value in kv:
            await nc.publish(f"$KV.{KV_BUCKET}.{key}", value)
        for subject, body, mid in tel:
            await js.publish_async(subject, body, headers={"Nats-Msg-Id": mid}) if hasattr(js, "publish_async") else await js.publish(subject, body, headers={"Nats-Msg-Id": mid})
        await asyncio.sleep(0.05)
