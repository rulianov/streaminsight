"""Lease leader election: coordination.k8s.io Lease `notification-service` in the release namespace, 15 s duration, renew every 10 s, retry every 2 s.
A COPY of source-controller's leader.py (cycle 13; same logic, same names). Compare-and-swap through resourceVersion (409 on a lost race). A leader
that cannot renew within the duration steps down: the process exits at once (see runtime.py). The PostgreSQL epoch (store.py) fences the rest: a
paused old leader whose Lease expired cannot commit a tick after the new leader bumped the epoch."""
from __future__ import annotations

import datetime as dt
import time
from typing import Any, Callable

from .kube import Conflict, Kube, KubeError


def _stamp(epoch: float) -> str:
    return dt.datetime.fromtimestamp(epoch, dt.timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


def _parse(text: str | None) -> float:
    if not text:
        return 0.0
    try:
        return dt.datetime.fromisoformat(text.replace("Z", "+00:00")).timestamp()
    except ValueError:
        return 0.0


class LeaderElector:
    def __init__(self, kube: Kube, namespace: str, name: str, identity: str, duration_s: float = 15.0, renew_s: float = 10.0,
                 retry_s: float = 2.0, clock: Callable[[], float] = time.time) -> None:
        self.kube, self.ns, self.name, self.identity = kube, namespace, name, identity
        self.duration_s, self.renew_s, self.retry_s, self.clock = duration_s, renew_s, retry_s, clock
        self.leader = False
        self.last_renew = 0.0
        self.transitions = 0
        self.stopped = False                                  # set by release(): never acquire or renew again (SIGTERM)

    def _body(self, resource_version: str | None, acquire_time: str, transitions: int) -> dict[str, Any]:
        meta: dict[str, Any] = {"name": self.name, "namespace": self.ns}
        if resource_version:
            meta["resourceVersion"] = resource_version
        return {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": meta,
                "spec": {"holderIdentity": self.identity, "leaseDurationSeconds": int(self.duration_s), "acquireTime": acquire_time,
                         "renewTime": _stamp(self.clock()), "leaseTransitions": transitions}}

    def try_acquire_or_renew(self) -> bool:
        """One attempt. True when this instance holds the Lease afterwards."""
        if self.stopped:
            return self._lost()
        now = self.clock()
        try:
            lease = self.kube.get_lease(self.ns, self.name)
            if lease is None:
                self.kube.create_lease(self.ns, self._body(None, _stamp(now), 0))
                return self._won(now, 0)
            spec = lease.get("spec") or {}
            holder = spec.get("holderIdentity")
            expired = now - _parse(spec.get("renewTime")) > float(spec.get("leaseDurationSeconds") or self.duration_s)
            transitions = int(spec.get("leaseTransitions") or 0)
            if holder == self.identity:
                self.kube.replace_lease(self.ns, self.name, self._body(lease["metadata"]["resourceVersion"], spec.get("acquireTime") or _stamp(now), transitions))
                return self._won(now, transitions)
            if holder and not expired:
                return self._lost()
            self.kube.replace_lease(self.ns, self.name, self._body(lease["metadata"]["resourceVersion"], _stamp(now), transitions + 1))
            return self._won(now, transitions + 1)
        except Conflict:
            return self._lost()
        except KubeError:
            # API trouble: keep leadership only until the lease would have expired for everybody else
            if self.leader and now - self.last_renew < self.duration_s:
                return True
            return self._lost()

    def _won(self, now: float, transitions: int) -> bool:
        self.leader, self.last_renew, self.transitions = True, now, transitions
        return True

    def _lost(self) -> bool:
        self.leader = False
        return False

    def release(self) -> None:
        """Hand the Lease back at once (SIGTERM) so the standby takes over without waiting for the expiry: holder cleared, duration 1 s, renew time in
        the past. After this the elector never renews again (cluster test F-10: the old leader kept renewing for 14 s after SIGTERM)."""
        self.stopped = True
        was_leader, self.leader = self.leader, False
        try:
            lease = self.kube.get_lease(self.ns, self.name)
            if lease and (lease.get("spec") or {}).get("holderIdentity") == self.identity:
                body = self._body(lease["metadata"]["resourceVersion"], (lease["spec"].get("acquireTime") or _stamp(self.clock())), self.transitions)
                body["spec"].update(holderIdentity=None, leaseDurationSeconds=1, renewTime=_stamp(0))
                self.kube.replace_lease(self.ns, self.name, body)
        except KubeError:
            pass
        del was_leader
