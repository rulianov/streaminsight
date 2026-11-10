"""Guard decision engine (design docs/cycle14-scale-benchmark.md section 7). Pure: a stream of 5 s samples in, a decision out; no I/O, injected clock.

A sample is a flat dict of measures (missing key = not measured = ignored, never a pass or a fail by itself; the guard loop reports unmeasured keys as a warning).
  HOLD  : the driver stops adding load and keeps the step; it resumes after the condition has been clear for `resume_clear_s` (120 s). At most 2 HOLDs per stage,
          the third is an ABORT.
  ABORT : teardown L1 at once, the stage fails, the guard keeps watching until the node is back to baseline.
`sustain_s` = how long the condition must hold before it counts (the table's "for 30 s"); the rolling averages of the table (CPU 60 s, k3s 2 min) are computed by the
sampler (nodeprobe) and arrive as the measure.
"""
from __future__ import annotations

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

    def level(self, value: float) -> int:
        def bad(limit: float | None) -> bool:
            if limit is None:
                return False
            return value > limit if self.direction == HIGH else value < limit
        return 2 if bad(self.abort) else 1 if bad(self.hold) else 0


# Section 7 table. Absolute thresholds unless the metric name says "_over_baseline" (the collector subtracts the G0 baseline).
DEFAULT_RULES: tuple[Rule, ...] = (
    Rule("node_cpu", "node_cpu_busy_pct", HIGH, 75, 85, abort_sustain_s=30, what="node CPU busy, 60 s average"),
    Rule("softirq_cpu", "softirq_max_cpu_pct", HIGH, 60, 80, what="softirq share on any one CPU, 30 s"),
    Rule("psi_cpu", "psi_cpu_some_avg10", HIGH, 20, 40, what="PSI cpu some avg10"),
    Rule("mem_available", "mem_available_gib", LOW, 12, 8, what="MemAvailable"),
    Rule("psi_mem", "psi_mem_full_avg10", HIGH, 1, 5, what="PSI memory full avg10"),
    Rule("rootfs_free_gb", "rootfs_free_gb", LOW, 30, 22, what="root filesystem free (GB)"),
    Rule("rootfs_free_pct", "rootfs_free_pct", LOW, None, 20, what="root filesystem free (percent)"),
    Rule("pods", "pods_nonterminal", HIGH, 222, 228, what="non-terminal pods on the node (ceiling 225; 235 with A5)"),
    Rule("real_pod_incident", "real_pod_incidents", HIGH, None, 0, what="a real pod restarted, was OOM-killed, evicted or Pending"),
    Rule("real_sources", "real_sources_bad", HIGH, 0, 0, abort_sustain_s=30, what="a real source left running, drops, or lag p99 above 50 ms"),
    Rule("udp_errors", "udp_errors_over_baseline", HIGH, None, 0, what="node UDP RcvbufErrors/InErrors above the G0 rate, excluding bench sockets"),
    Rule("pg_backends", "pg_backends", HIGH, 65, 80, what="PostgreSQL client backends (si-pg)"),
    Rule("shared_nats_growth", "shared_nats_growth_mib", HIGH, 20, 50, what="shared NATS JetStream bytes over baseline"),
    Rule("shared_nats_reserved", "shared_nats_reserved_mib", HIGH, None, 3040, what="shared NATS reserved storage"),
    Rule("bench_nats", "bench_nats_pct", HIGH, 75, 90, what="bench NATS store of its emptyDir"),
    Rule("api_mut_p99", "api_mutating_p99_s", HIGH, 1.0, 3.0, what="API mutating latency p99, 60 s"),
    Rule("api_errors", "api_errors_60s", HIGH, None, 5, what="HTTP 429/5xx in 60 s"),
    Rule("api_list_p99", "api_list_p99_s", HIGH, 5.0, 15.0, what="API LIST latency p99 (namespace scope), 60 s"),
    Rule("k3s_cpu", "k3s_cpu_cores", HIGH, 6, 12, what="k3s server CPU, 2 min average"),
    Rule("kine", "kine_growth_gib", HIGH, 1, 2, what="kine state.db + WAL growth over baseline"),
    Rule("readyz", "readyz_failures_30s", HIGH, None, 1, what="apiserver /readyz failed twice in 30 s"),
    Rule("nodeprobe", "nodeprobe_age_s", HIGH, 20, 60, what="the node sampler went silent: the guard is blind"),
)

# The 13 real sources and legacy-core are protected by these rules; the A5 window raises the pod ceiling.
A5_RULES = {"pods": (222 + 10, 236 - 1)}


@dataclass
class Decision:
    state: str                                          # run | hold | abort
    reasons: list[str] = field(default_factory=list)
    holds: int = 0
    unmeasured: list[str] = field(default_factory=list)


class Guard:
    def __init__(self, rules: tuple[Rule, ...] = DEFAULT_RULES, clock: Callable[[], float] = None, resume_clear_s: float = 120.0, max_holds: int = 2,
                 a5: bool = False) -> None:
        import time
        self.clock = clock or time.monotonic
        self.rules = tuple(self._a5(r) for r in rules) if a5 else rules
        self.resume_clear_s, self.max_holds = resume_clear_s, max_holds
        self.state = "run"
        self.holds = 0
        self.aborted_reason: list[str] = []
        self._since: dict[tuple[str, int], float] = {}
        self._clear_since: float | None = None

    @staticmethod
    def _a5(rule: Rule) -> Rule:
        if rule.name == "pods":
            return Rule(rule.name, rule.metric, rule.direction, 232, 235, what="non-terminal pods (A5 window: ceiling 235)")
        return rule

    def stage_start(self) -> None:
        """New stage: the HOLD budget is per stage. An abort is never cleared."""
        if self.state != "abort":
            self.state, self.holds, self._clear_since = "run", 0, None

    def _levels(self, sample: Mapping[str, float], now: float) -> tuple[list[str], list[str], list[str]]:
        abort_reasons: list[str] = []
        hold_reasons: list[str] = []
        unmeasured: list[str] = []
        for rule in self.rules:
            value = sample.get(rule.metric)
            if value is None:
                unmeasured.append(rule.metric)
                for lvl in (1, 2):
                    self._since.pop((rule.name, lvl), None)
                continue
            level = rule.level(value)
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
