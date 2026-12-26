"""Deterministic `compute()` input for the method tests (no database)."""
from __future__ import annotations

import random

T0 = 1_780_000_200 - 1_780_000_200 % 900        # a quarter-hour start
DAY = 86400


def legacy_data(seed: int = 3, days: int = 3) -> dict:
    """Intervals, 15-minute rows, codes, history, maintenance and events of three inputs over `days` days."""
    rng = random.Random(seed)
    end = T0 + days * DAY
    intervals, buckets, codes = {}, [], []
    for sid in ("aaa", "bbb", "ccc"):
        t, ivs = float(T0), []
        while t < end:
            up = rng.uniform(600, 20000)
            ivs.append([t, min(t + up, end), "up", ""])
            t += up
            if t >= end:
                break
            state = "unknown" if rng.random() < 0.15 else "no_signal"
            gap = rng.choice((3.0, 9.0, 11.0, 45.0, 700.0)) + rng.random()
            ivs.append([t, min(t + gap, end), state, "no packets" if state == "no_signal" else ""])
            t += gap
        intervals[sid] = ivs
        for b in range(T0, end, 900):
            n = rng.randrange(800, 900)
            buckets.append({"stream_id": sid, "bucket": b, "up_s": float(n), "errored_s": float(rng.choice((0, 0, 1, 7))),
                            "br_n": n, "br_sum": n * 5e6, "br_min": 4e6, "br_max": 6e6, "loss_ts": rng.randrange(3),
                            "cc": rng.randrange(3), "tei": 0, "sync": 0, "socket_drops": 0, "df_max": 5.0, "mlr_max": None,
                            "pcr_oj_max": 1.0})
            if rng.random() < 0.05:
                codes.append((sid, b, "alarm", "CC_ERROR", 1, rng.randrange(1, 5)))
    history = {"ccc": [{"ts": T0 + 90000.0, "stream_id": "ccc", "name": "Gamma", "enabled": 0, "removed": 0},
                       {"ts": T0 + 100000.0, "stream_id": "ccc", "name": "Gamma", "enabled": 1, "removed": 0}]}
    return {
        "now": float(end + 7200), "instance": "test", "version": "x",
        "streams": {s: {"id": s, "name": n, "protocol": "udp"} for s, n in (("aaa", "Alpha"), ("bbb", "Beta"), ("ccc", "Gamma"))},
        "intervals": intervals, "buckets": buckets, "codes": codes, "history": history,
        "sets": [{"id": "set00001", "name": "Pair", "inputs": ["aaa", "bbb"]}],
        "maintenance": [{"id": "win00001", "scope": {"inputs": ["bbb"]}, "recurrence": "none", "start": T0 + 30000.0,
                         "end": T0 + 60000.0}],
        "events": [{"ts": T0 + 50.0, "severity": "info", "code": "SERVICE_START", "message": "start"}],
        "host": {"cpu_p95": 10.0, "cpu_max": 20.0, "memory_max": 30.0, "n": 5},
        "coverage": {"data_from": float(T0), "backfill": {"done": True}, "tr101290_exact_from": float(T0), "tail_from": None},
    }


DEFINITIONS = {
    "all": {"name": "All", "scope": {"all": True}},
    "strict": {"name": "Strict", "scope": {"sets": ["set00001"]},
               "options": {"unknown_as": "down", "outage_min_s": 20, "merge_gap_s": 3, "sla_target_pct": 99.0}},
    "short": {"name": "Short", "scope": {"inputs": ["aaa"]}, "options": {"merge_gap_s": 20, "maintenance": "ignore"}},
}
PERIOD = {"from": float(T0 + 900), "to": float(T0 + 3 * DAY - 1800), "label": "three days", "preset": "custom"}
ZONE = "America/New_York"
