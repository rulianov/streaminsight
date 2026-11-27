"""Pod-addressed control subject (1.1.0): `si.v1.probe.ctl.<pod_uid>.set_active`, core NATS request-reply.

Why not a `cmd.<source_id>.set_active` verb (docs/design/cycle13-source-controller.md 10): command subjects are subscribed ONLY by the active pod and are
addressed by source, so they can neither reach an inactive new pod nor choose between the two pods of one source. The control subject is
addressed by pod uid, subscribed by every pod from start, and published only by the source-controller. `api/probe-cmd.schema.json` (byte-equal
to the probe-gateway copy) is deliberately untouched: the gateway never forwards this verb. Contract: `api/probe-ctl.schema.json`.

Request  `{"v":1,"args":{"active":bool,"epoch":int}}`   Reply `{"ok":true,"result":{"active":bool,"epoch":int}}` or `{"ok":false,"status":..,"error":..}`.
`epoch` (the operator uses unix milliseconds) is strictly monotonic per pod: a request with a lower epoch than the last accepted one is refused
with 409, an equal epoch with the same value is an idempotent success (a retry).
"""
from __future__ import annotations

import json
from typing import Any, Callable

from .bus import CommandReply
from .log import log


def _dumps(doc: dict[str, Any]) -> bytes:
    return json.dumps(doc, separators=(",", ":")).encode()


def ctl_subject(pod_uid: str) -> str:
    return f"si.v1.probe.ctl.{pod_uid}.set_active"


class Control:
    def __init__(self, pod_uid: str, apply: Callable[[bool, int], None]) -> None:
        self.pod_uid, self.apply = pod_uid, apply
        self.epoch = -1
        self.active: bool | None = None

    def __call__(self, subject: str, payload: bytes, headers: dict[str, str]) -> CommandReply:
        def fail(status: int, text: str) -> CommandReply:
            return CommandReply(_dumps({"ok": False, "status": status, "error": text}))
        if not subject.endswith(".set_active"):
            return fail(404, "unknown probe control verb")
        try:
            doc = json.loads(payload or b"")
        except ValueError:
            return fail(400, "invalid probe control request")
        args = doc.get("args") if isinstance(doc, dict) else None
        if not (isinstance(doc, dict) and set(doc) == {"v", "args"} and doc["v"] == 1 and isinstance(args, dict)
                and set(args) == {"active", "epoch"} and type(args["active"]) is bool and type(args["epoch"]) is int):
            return fail(400, "set_active needs boolean active and integer epoch")
        active, epoch = args["active"], args["epoch"]
        if epoch < self.epoch or (epoch == self.epoch and active != self.active):
            return fail(409, "stale epoch")
        if epoch > self.epoch or active != self.active:
            self.apply(active, epoch)
            log("ctl.set_active", active=active, epoch=epoch)
        self.epoch, self.active = epoch, active
        return CommandReply(_dumps({"ok": True, "result": {"active": active, "epoch": epoch}}))
