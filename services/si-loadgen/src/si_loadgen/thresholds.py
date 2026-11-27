"""Guard decision engine (design docs/design/cycle14-scale-benchmark.md section 7). Pure: a stream of 5 s samples in, a decision out; no I/O, injected clock.

A sample is a flat dict of measures (missing key = not measured = ignored, never a pass or a fail by itself; the guard loop reports unmeasured keys as a warning).
  HOLD  : the driver stops adding load and keeps the step; it resumes after the condition has been clear for `resume_clear_s` (120 s). At most 2 HOLDs per stage,
          the third is an ABORT.
  ABORT : teardown L1 at once, the stage fails, the guard keeps watching until the node is back to baseline.
`sustain_s` = how long the condition must hold before it counts (the table's "for 30 s"); the rolling averages of the table (CPU 60 s, k3s 2 min) are computed by the
sampler (nodeprobe) and arrive as the measure.
"""
from __future__ import annotations

import math

from dataclasses import dataclass, field
from typing import Callable, Mapping

HIGH, LOW = "high", "low"            # the measure is bad when it is above / below the threshold


@dataclass(frozen=True)
class Rule:
    name: str
    metric: str
    direction: str
    hold: float | None
    abort: float | None
    abort_sustain_s: float = 0.0
    hold_sustain_s: float = 0.0
    what: str = ""
    inclusive: bool = False         # the table says ">=" (pods): the limit itself is already bad
    critical: bool = False          # unmeasured for longer than the grace period = HOLD (fail closed), never a silent pass
    max_episodes: int = 0           # > 0: this many separate episodes in one stage = ABORT ("two reconnects in one stage")

    def level(self, value: float) -> int:
        def bad(limit: float | None) -> bool:
            if limit is None:
                return False
            if self.direction == HIGH:
                return value >= limit if self.inclusive else value > limit
            return value <= limit if self.inclusive else value < limit
        return 2 if bad(self.abort) else 1 if bad(self.hold) else 0


# Section 7 table. Absolute thresholds unless the metric name says "_over_baseline" (the collector subtracts the G0 baseline).
DEFAULT_RULES: tuple[Rule, ...] = (
    Rule("node_cpu", "node_cpu_busy_pct", HIGH, 75, 85, abort_sustain_s=30, critical=True, what="node CPU busy, 60 s average"),
    Rule("softirq_cpu", "softirq_max_cpu_pct", HIGH, 60, 80, critical=True, what="softirq share on any one CPU, 30 s"),
    Rule("psi_cpu", "psi_cpu_some_avg10", HIGH, 20, 40, what="PSI cpu some avg10"),
    Rule("mem_available", "mem_available_gib", LOW, 12, 8, critical=True, what="MemAvailable"),
    Rule("psi_mem", "psi_mem_full_avg10", HIGH, 1, 5, what="PSI memory full avg10"),
    Rule("rootfs_free_gb", "rootfs_free_gb", LOW, 30, 22, critical=True, what="root filesystem free (GB)"),
    Rule("rootfs_free_pct", "rootfs_free_pct", LOW, None, 20, what="root filesystem free (percent)"),
    Rule("pods", "pods_nonterminal", HIGH, 222, 228, inclusive=True, critical=True, what="non-terminal pods on the node (ceiling 225; 235 with A5)"),
    Rule("real_pod_incident", "real_pod_incidents", HIGH, None, 0, critical=True, what="a real pod restarted, was OOM-killed, evicted or Pending"),
    Rule("real_sources", "real_sources_bad", HIGH, 0, 0, abort_sustain_s=30, max_episodes=2, critical=True, what="a real source left running, drops, or lag p99 above 50 ms"),
    Rule("udp_errors", "udp_errors_over_baseline", HIGH, None, 0, critical=True, what="node UDP RcvbufErrors/InErrors above the G0 rate, excluding bench sockets"),
    Rule("pg_backends", "pg_backends", HIGH, 65, 80, critical=True, what="PostgreSQL client backends (si-pg)"),
    Rule("shared_nats_growth", "shared_nats_growth_mib", HIGH, 20, 50, critical=True, what="shared NATS JetStream bytes over baseline"),
    Rule("shared_nats_reserved", "shared_nats_reserved_mib", HIGH, None, 3040, critical=True, what="shared NATS reserved storage"),
    Rule("bench_nats", "bench_nats_pct", HIGH, 75, 90, critical=True, what="bench NATS store of its emptyDir"),
    Rule("api_mut_p99", "api_mutating_p99_s", HIGH, 1.0, 3.0, what="API mutating latency p99, 60 s"),
    Rule("api_errors", "api_errors_60s", HIGH, None, 5, critical=True, what="HTTP 429/5xx in 60 s"),
    Rule("api_list_p99", "api_list_p99_s", HIGH, 5.0, 15.0, what="API LIST latency p99 (namespace scope), 60 s"),
    Rule("k3s_cpu", "k3s_cpu_cores", HIGH, 6, 12, what="k3s server CPU, 2 min average"),
    Rule("kine", "kine_growth_gib", HIGH, 1, 2, what="kine state.db + WAL growth over baseline"),
    Rule("readyz", "readyz_failures_30s", HIGH, None, 1, critical=True, what="apiserver /readyz failed twice in 30 s"),
    Rule("nodeprobe", "nodeprobe_age_s", HIGH, 20, 60, critical=True, what="the node sampler went silent: the guard is blind"),
)

# The 13 real sources and legacy-core are protected by these rules; the A5 window raises the pod ceiling.
A5_RULES = {"pods": (222 + 10, 236)}          # inclusive: HOLD at >= 232, ABORT at >= 236 (ceiling 235)


@dataclass
class Decision:
    state: str                                          # run | hold | abort
    reasons: list[str] = field(default_factory=list)
    holds: int = 0
    unmeasured: list[str] = field(default_factory=list)


class Guard:
    def __init__(self, rules: tuple[Rule, ...] = DEFAULT_RULES, clock: Callable[[], float] = None, resume_clear_s: float = 120.0, max_holds: int = 2,
                 a5: bool = False, unmeasured_grace_s: float | None = 30.0) -> None:
        """`unmeasured_grace_s`: a CRITICAL rule whose metric has been missing for this long is a HOLD ("unmeasured: fail closed"); None switches the rule off (unit tests of one rule)."""
        import time
        self.clock = clock or time.monotonic
        self.unmeasured_grace_s = unmeasured_grace_s
        self.rules = tuple(self._a5(r) for r in rules) if a5 else rules
        self.resume_clear_s, self.max_holds = resume_clear_s, max_holds
        self.state = "run"
        self.holds = 0
        self.aborted_reason: list[str] = []
        self._since: dict[tuple[str, int], float] = {}
        self._clear_since: float | None = None
        self._episodes: dict[str, int] = {}                 # rule name -> separate episodes (rising edges) in this stage
        self._active: dict[str, bool] = {}

    @staticmethod
    def _a5(rule: Rule) -> Rule:
        if rule.name == "pods":
            hold, abort = A5_RULES["pods"]
            return Rule(rule.name, rule.metric, rule.direction, hold, abort, inclusive=True, critical=True, what="non-terminal pods (A5 window: ceiling 235)")
        return rule

    def stage_start(self) -> None:
        """New stage: the HOLD budget is per stage. An abort is never cleared."""
        if self.state != "abort":
            self.state, self.holds, self._clear_since = "run", 0, None
        self._episodes, self._active = {}, {}

    def _levels(self, sample: Mapping[str, float], now: float) -> tuple[list[str], list[str], list[str]]:
        abort_reasons: list[str] = []
        hold_reasons: list[str] = []
        unmeasured: list[str] = []
        for rule in self.rules:
            value = sample.get(rule.metric)
            if isinstance(value, float) and not math.isfinite(value):
                value = None                                       # NaN / inf compare false with every limit: unmeasured
            if value is None:
                unmeasured.append(rule.metric)
                for lvl in (1, 2):
                    self._since.pop((rule.name, lvl), None)
                self._active[rule.name] = False
                if rule.critical and self.unmeasured_grace_s is not None:
                    since = self._since.setdefault((rule.name, 0), now)
                    if now - since >= self.unmeasured_grace_s:
                        hold_reasons.append(f"{rule.name}: {rule.metric} not measured for {now - since:.0f} s (critical: fail closed)")
                continue
            self._since.pop((rule.name, 0), None)
            level = rule.level(value)
            if rule.max_episodes:
                if level >= 1 and not self._active.get(rule.name):
                    self._episodes[rule.name] = self._episodes.get(rule.name, 0) + 1
                self._active[rule.name] = level >= 1
                if level >= 1 and self._episodes.get(rule.name, 0) >= rule.max_episodes:
                    abort_reasons.append(f"{rule.name}: {rule.metric}={value:g}, episode {self._episodes[rule.name]} in this stage (the limit is {rule.max_episodes}: two in one stage abort)")
                    continue
            for lvl in (1, 2):
                if level >= lvl:
                    self._since.setdefault((rule.name, lvl), now)
                else:
                    self._since.pop((rule.name, lvl), None)
            text = f"{rule.name}: {rule.metric}={value:g}"
            if level == 2 and now - self._since[(rule.name, 2)] >= rule.abort_sustain_s:
                abort_reasons.append(text + f" > abort {rule.abort:g}" if rule.direction == HIGH else text + f" < abort {rule.abort:g}")
            elif level >= 1 and rule.hold is not None and now - self._since[(rule.name, 1)] >= rule.hold_sustain_s:
                hold_reasons.append(text + (f" > hold {rule.hold:g}" if rule.direction == HIGH else f" < hold {rule.hold:g}"))
            elif level == 2 and rule.hold is None:
                pass                                        # abort level still inside its sustain window and no hold level defined
            elif level == 2:
                hold_reasons.append(text + " (abort pending sustain)")
        return abort_reasons, hold_reasons, unmeasured

    def evaluate(self, sample: Mapping[str, float]) -> Decision:
        now = self.clock()
        abort_reasons, hold_reasons, unmeasured = self._levels(sample, now)
        if self.state == "abort":
            return Decision("abort", self.aborted_reason, self.holds, unmeasured)
        if abort_reasons:
            self.state, self.aborted_reason = "abort", abort_reasons
            return Decision("abort", abort_reasons, self.holds, unmeasured)
        if hold_reasons:
            self._clear_since = None
            if self.state == "run":
                self.holds += 1
                if self.holds > self.max_holds:
                    self.state, self.aborted_reason = "abort", [f"third HOLD in one stage ({self.holds}): " + "; ".join(hold_reasons)]
                    return Decision("abort", self.aborted_reason, self.holds, unmeasured)
                self.state = "hold"
            return Decision("hold", hold_reasons, self.holds, unmeasured)
        if self.state == "hold":
            if self._clear_since is None:
                self._clear_since = now
            if now - self._clear_since >= self.resume_clear_s:
                self.state, self._clear_since = "run", None
            else:
                return Decision("hold", ["clear, waiting to resume"], self.holds, unmeasured)
        return Decision("run", [], self.holds, unmeasured)


def at_baseline(sample: Mapping[str, float], baseline: Mapping[str, float], cpu_tol_pct: float = 10.0, mem_tol_gib: float = 2.0, pods_extra: int = 0) -> bool:
    """After an ABORT the guard keeps watching until the node is back to baseline: CPU +-10 % (percent of baseline), memory +-2 GiB, pods = baseline + bench infra."""
    try:
        cpu_ok = abs(sample["node_cpu_busy_pct"] - baseline["node_cpu_busy_pct"]) <= max(1.0, baseline["node_cpu_busy_pct"] * cpu_tol_pct / 100.0)
        mem_ok = abs(sample["mem_available_gib"] - baseline["mem_available_gib"]) <= mem_tol_gib
        pods_ok = sample["pods_nonterminal"] <= baseline["pods_nonterminal"] + pods_extra
    except KeyError:
        return False
    return cpu_ok and mem_ok and pods_ok
