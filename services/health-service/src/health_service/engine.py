"""The rule engine (design 4.2): the vendored legacy detector (`rules_vendored._detect`) over a per-node persisted `State`, plus the deliberate
deviations and the additive rules. Pure: no database, no NATS, no clock of its own (the SAMPLE time drives everything). `process` returns the events and
the new persistable state; the runtime commits both in one transaction (a failed transaction drops the engine's in-memory node and reloads from
PostgreSQL, never half-applied memory).

Deviations from the monolith (all deliberate, tested in tests/test_engine.py and tests/test_replay_parity.py):
1. state survives restarts and failover (legacy lost it, so a condition still present re-fired and its recovery was never sent);
2. a changed boot time discards the counter baselines (no negative delta, no event) and raises HOST_REBOOT; a counter that decreases without a boot
   change (driver reload, NIC replaced) resets only its own baseline and is counted;
3. `<node>: ` prefix in messages when there is more than one node (HS_NODE_IN_MESSAGE=auto); with one node the text is byte-identical to legacy;
4. HOST_REBOOT per node, legacy text without the service-lifecycle suffix; the stamp uses the display timezone;
5. DISK_LOW also for PVC disks (node `cluster`);
6. additive rules RMEM_MAX_LOW, NODE_STALE, SOURCE_UNSCHEDULABLE (flags), SERVICE_CRASH (pods) - `_threshold`-style hysteresis with `_OK` recoveries;
7. TELEMETRY_LOSS (cycle 19, node `cluster`): the monolith's `HealthSampler._detect_telemetry`, same codes, text and 60 s coalescing (`_counter`)."""
from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field
from typing import Any, Callable
from zoneinfo import ZoneInfo

from . import rules_clock
from .rules_vendored import DISK_FREE_PERCENT, _counter, _detect, _threshold
from .state import State

CLUSTER = "cluster"
CLOCK_STEP_S = 60.0


@dataclass
class Event:
    ts: float
    node: str
    severity: str
    source: str
    code: str
    message: str


@dataclass
class NodeRuntime:
    state: State = field(default_factory=State)
    boot_time: float | None = None
    last_sample_ts: float | None = None
    last_seq: int | None = None
    first_seen: float | None = None
    persisted: dict[str, Any] | None = None


@dataclass
class Result:
    events: list[Event]
    state: dict[str, Any]
    boot_time: float | None
    last_sample_ts: float
    last_seq: int


def stamp(t: float, zone: ZoneInfo) -> str:
    """`time.strftime("%Y-%m-%d %H:%M:%S %Z", time.localtime(t))` of the legacy HOST_REBOOT text, in the display zone."""
    return dt.datetime.fromtimestamp(t, zone).strftime("%Y-%m-%d %H:%M:%S %Z")


def counters_from(value: dict[str, Any]) -> dict[str, int]:
    """The four numbers legacy `kernel_counters()` read, from the node sample (keys appear only when the file was readable, as in legacy)."""
    out: dict[str, int] = {}
    kernel = value.get("kernel") or {}
    udp = kernel.get("udp") or {}
    if udp:
        out["udp_rcvbuf_errors"] = int(udp.get("RcvbufErrors", 0))
        out["udp_in_errors"] = int(udp.get("InErrors", 0))
    if kernel.get("oom_kill") is not None:
        out["oom_kill"] = int(kernel["oom_kill"])
    soft = kernel.get("softnet")
    if soft and (soft.get("processed") or soft.get("dropped") or soft.get("time_squeeze") or "dropped" in soft):
        out["softnet_dropped"] = int(soft.get("dropped", 0))
    return out


def detect_report(value: dict[str, Any], disks: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    """The part of the legacy report `_detect` reads."""
    return {"cpu": {"percent": float((value.get("cpu") or {}).get("percent") or 0.0)},
            "memory": {"used_percent": float((value.get("memory") or {}).get("used_percent") or 0.0)},
            "swap": {"used_percent": float((value.get("swap") or {}).get("used_percent") or 0.0),
                     "total_bytes": int((value.get("swap") or {}).get("total_bytes") or 0)},
            "interfaces": [{"name": n["name"], "up": n.get("up"), "rx_drops": int(n.get("rx_drops", 0)), "rx_errors": int(n.get("rx_errors", 0))}
                           for n in value.get("interfaces") or []],
            "disks": value.get("disks", []) if disks is None else disks}


class Engine:
    def __init__(self, zone: Callable[[], ZoneInfo], node_in_message: Callable[[], bool], rmem_min: int = 134217728, rmem_flag: bool = True,
                 on_counter_reset: Callable[[], None] = lambda: None) -> None:
        self.zone, self.node_in_message, self.rmem_min, self.rmem_flag = zone, node_in_message, rmem_min, rmem_flag
        self.on_counter_reset = on_counter_reset
        self.nodes: dict[str, NodeRuntime] = {}

    # ------------------------------------------------------------------ node lifecycle
    def load(self, node: str, state: dict[str, Any] | None, boot_time: float | None, last_sample_ts: float | None, last_seq: int | None,
             first_seen: float | None = None) -> None:
        self.nodes[node] = NodeRuntime(State.from_json(state), boot_time, last_sample_ts, last_seq, first_seen, state)

    def drop(self, node: str) -> None:
        self.nodes.pop(node, None)

    def known(self, node: str) -> bool:
        return node in self.nodes

    def runtime(self, node: str) -> NodeRuntime:
        return self.nodes[node]

    # ------------------------------------------------------------------ one node sample
    def process(self, node: str, value: dict[str, Any], multicast: bool = False) -> Result:
        rt = self.nodes[node]
        st = rt.state
        at = float(value["at"])
        boot = value.get("boot_time")
        st.out = []
        events: list[Event] = []
        # a clock step backwards of more than a minute must not suppress counter events for longer than the window
        if rt.last_sample_ts is not None and at < rt.last_sample_ts - CLOCK_STEP_S:
            st.emitted.clear()
        rules_clock.set_time(at)
        # deviation 2: boot change
        rebooted = boot is not None and rt.boot_time is not None and abs(float(boot) - rt.boot_time) > 1.0
        if rebooted:
            st.counters, st.nic = {}, {}
        if boot is not None and rt.last_sample_ts and float(boot) > rt.last_sample_ts:
            zone = self.zone()
            events.append(Event(float(boot), node, "warning", "host", "HOST_REBOOT",
                                f"Host booted at {stamp(float(boot), zone)}; last sample before it {stamp(rt.last_sample_ts, zone)}"))
        now = counters_from(value)
        for key, before in st.counters.items():                    # a decrease without a reboot: driver reload, replaced NIC (legacy ignores the negative delta)
            if not rebooted and key in now and now[key] < before:
                self.on_counter_reset()
        st.now_counters = now
        host_ok = value.get("cpu") is not None and value.get("memory") is not None and value.get("swap") is not None
        if host_ok:
            _detect(st, detect_report(value))
        else:                                                      # the host group failed: counters and NICs are still evaluated, the percent rules are not
            _detect(st, detect_report({**value, "cpu": {"percent": 0.0}, "memory": {"used_percent": 0.0}, "swap": {"used_percent": 0.0, "total_bytes": 0}}))
        self._additive(node, st, value, at, multicast)
        for ts, severity, source, code, message in st.out:
            events.append(Event(ts, node, severity, source, code, message))
        st.out = []
        st.now_counters = {}
        if rt.last_sample_ts is None or at > rt.last_sample_ts:
            rt.last_sample_ts = at
        rt.boot_time = float(boot) if boot is not None else rt.boot_time
        rt.last_seq = int(value["seq"])
        if rt.first_seen is None:
            rt.first_seen = at
        result = Result(self._prefix(events), st.to_json(), rt.boot_time, rt.last_sample_ts, rt.last_seq)
        rt.persisted = result.state
        return result

    def _prefix(self, events: list[Event]) -> list[Event]:
        if self.node_in_message():
            for e in events:
                if e.node != CLUSTER:
                    e.message = f"{e.node}: {e.message}"
        return events

    # ------------------------------------------------------------------ additive rules (design 4.2.6)
    def _additive(self, node: str, st: State, value: dict[str, Any], at: float, multicast: bool) -> None:
        if self.rmem_flag and multicast:
            rmem = (value.get("net_core") or {}).get("rmem_max")
            if rmem is not None:
                low = int(rmem) < self.rmem_min
                _threshold(st, "RMEM_MAX_LOW", 1.0 if low else 0.0, 1.0, 0.5, 1, "warning", "kernel",
                           f"net.core.rmem_max is {int(rmem)} bytes, below the {self.rmem_min} bytes multicast receivers need (UDP drops likely)")
        if "NODE_STALE" in st.active and st.active["NODE_STALE"]:   # a sample arrived: the agent is back
            st.active["NODE_STALE"] = False
            st.out.append((at, "info", "host", "NODE_STALE_OK", "Recovered: node-agent is publishing samples again"))

    def check_stale(self, node: str, silent_s: float, ready: bool, stale_s: float, now: float) -> Result | None:
        """NODE_STALE: no sample for `stale_s` (receive-time clock of the leader, not the node's) from a Ready node (agent down). Runs from the tick."""
        rt = self.nodes.get(node)
        if rt is None or rt.last_sample_ts is None or not ready:
            return None
        st = rt.state
        if silent_s >= stale_s and not st.active.get("NODE_STALE"):
            st.active["NODE_STALE"] = True
            ev = [Event(now, node, "warning", "host", "NODE_STALE", f"No health sample from node-agent for {int(silent_s)} s")]
            result = Result(self._prefix(ev), st.to_json(), rt.boot_time, rt.last_sample_ts, rt.last_seq or 0)
            rt.persisted = result.state
            return result
        return None

    # ------------------------------------------------------------------ cluster scope: PVC disks and pod restarts
    def process_cluster(self, now: float, disks: list[dict[str, Any]], pods: list[dict[str, Any]] | None = None, crash_flag: bool = True,
                        unschedulable: dict[str, bool] | None = None, telemetry: dict[str, int] | None = None) -> Result | None:
        rt = self.nodes.setdefault(CLUSTER, NodeRuntime())
        st = rt.state
        st.out = []
        rules_clock.set_time(now)
        low, ok = DISK_FREE_PERCENT
        for disk in disks:
            free = 100 - disk["used_percent"]
            _threshold(st, f"DISK_LOW:{disk['label']}", -free, -low, -ok, 1, "warning", "disk",
                       f"{disk['label']} volume {disk['path']}: {{value:.0f}}% free", shown=free)
        if crash_flag and pods is not None:
            self._pod_restarts(st, pods, now)
        if unschedulable is not None:
            self._unschedulable(st, unschedulable, now)
        self._telemetry(st, telemetry or {})
        events = [Event(ts, CLUSTER, sev, src, code, msg) for ts, sev, src, code, msg in st.out]
        st.out = []
        state = st.to_json()
        if not events and state == rt.persisted:
            return None
        rt.persisted = state
        return Result(events, state, None, now, 0)

    @staticmethod
    def _pod_restarts(st: State, pods: list[dict[str, Any]], now: float) -> None:
        """SERVICE_CRASH (Q3): a StreamInsight pod (not a probe: probes raise RECEIVER_RESTART) restarted after a crash or out-of-memory kill."""
        seen = st.extra.setdefault("restarts", {})
        live = set()
        for pod in pods:
            uid, count = pod["uid"], int(pod["restarts"])
            live.add(uid)
            before = seen.get(uid)
            seen[uid] = count
            if before is None or count <= before:
                continue
            reason = pod.get("reason") or "Error"
            if reason == "Completed" and not pod.get("exit_code"):
                continue
            st.out.append((now, "critical", "service", "SERVICE_CRASH",
                           f"{pod['namespace']}/{pod['name']} restarted after {reason} (exit code {pod.get('exit_code', 0)}); {count} restart(s) in total"))
        for uid in [u for u in seen if u not in live]:
            del seen[uid]

    @staticmethod
    def _unschedulable(st: State, flags: dict[str, bool], now: float) -> None:
        for source, bad in flags.items():
            _threshold(st, f"SOURCE_UNSCHEDULABLE:{source}", 1.0 if bad else 0.0, 1.0, 0.5, 1, "warning", "input",
                       f"Input {source} cannot be scheduled (no node fits its resources or interface)")

    @staticmethod
    def _telemetry(st: State, fresh: dict[str, int]) -> None:
        """Deviation 7: `HealthSampler._detect_telemetry` of the monolith over the persisted State (fresh = new receiver losses per input)."""
        codes = {f"TELEMETRY_LOSS:{key}" for key in fresh} | {code for code, count in st.pending.items() if code.startswith("TELEMETRY_LOSS:") and count}
        for code in sorted(codes):
            key = code.split(":", 1)[1]
            name = key.replace("{", "{{").replace("}", "}}")
            _counter(st, code, fresh.get(key, 0), "warning", "receiver",
                     f"{name}: {{count}} receiver update(s) lost; StreamInsight did not read the receiver's telemetry in time")
