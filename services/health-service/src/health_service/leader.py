"""Lease leader election: coordination.k8s.io Lease `health-service` in the release namespace, 15 s duration, renew every 10 s, retry every 2 s.
A COPY of source-controller's leader.py (cycle 13; same logic, same names). Compare-and-swap through resourceVersion (409 on a lost race). A leader
that cannot renew within the duration steps down: the process exits at once (see runtime.py). The PostgreSQL epoch (store.py) fences the rest: a
paused old leader whose Lease expired cannot commit a tick after the new leader bumped the epoch."""
from __future__ import annotations

import datetime as dt
import time
from typing import Any, Callable

from .kube import Conflict, Kube, KubeError
from .log import log


def _stamp(epoch: float) -> str:
    """MicroTime text. The microseconds are never 0: the `kubernetes` client turns the string into a datetime and back with `isoformat()`, which DROPS a zero
    fraction ("1970-01-01T00:00:00+00:00"), and the API server rejects a MicroTime without exactly six fraction digits (422). That is what made
    `release()` fail silently in cluster test 1.0.0 (renewTime = epoch 0 exactly)."""
    moment = dt.datetime.fromtimestamp(epoch, dt.timezone.utc)
    if moment.microsecond == 0:
        moment = moment.replace(microsecond=1)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.%f") + "Z"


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
                "spec": {"holderIdentity": self.identity, "leaseDurationSeconds": int(self.duration_s), "acquireTime": _stamp(_parse(acquire_time)) if acquire_time else _stamp(self.clock()),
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

    def release(self) -> bool:
        """Hand the Lease back at once (SIGTERM) so the standby takes over without waiting for the expiry: holder cleared, duration 1 s, renew time in
        the past. After this the elector never renews again (cluster test F-10: the old leader kept renewing for 14 s after SIGTERM).
        Returns True when the Lease was written (or was not ours any more). A 409 (a renewal of the Lease thread was in flight) is retried with a fresh read;
        any other API error is LOGGED (cluster test D-4: the old swallow-everything `except` hid a 422 for a whole cycle)."""
        self.stopped = True
        self.leader = False
        for attempt in range(1, 4):
            try:
                lease = self.kube.get_lease(self.ns, self.name)
                if not lease or (lease.get("spec") or {}).get("holderIdentity") != self.identity:
                    log("lease.release", result="not-holder", attempt=attempt)
                    return True
                spec = lease.get("spec") or {}
                body = self._body(lease["metadata"]["resourceVersion"], spec.get("acquireTime") or _stamp(self.clock()), self.transitions)
                body["spec"].update(holderIdentity=None, leaseDurationSeconds=1, renewTime=_stamp(self.clock() - 3600))
                self.kube.replace_lease(self.ns, self.name, body)
                log("lease.released", attempt=attempt)
                return True
            except Conflict:
                continue
            except KubeError as exc:
                log("lease.release_failed", level="error", attempt=attempt, status=exc.status, reason=exc.reason[:120])
        return False
