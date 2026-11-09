"""Gate G1 (unit): 25 scripted sample sequences through the UNMODIFIED monolith `HealthSampler._detect` (fake store, patched `kernel_counters`, fake clock)
and through the service engine; the `(severity, source, code, message)` sequences must be identical at every step (design 10)."""
from __future__ import annotations

import os
import random
import types
import unittest
from pathlib import Path
from zoneinfo import ZoneInfo

from health_service.engine import Engine

from .fakes import disk, nic, node_value

HERE = Path(__file__).resolve()
ORIGINAL = next((p for p in (os.environ.get("HS_BASELINE_HEALTH", ""), str(HERE.parents[3] / "src" / "streamscope" / "health.py")) if p and Path(p).is_file()), None)
T0 = 1_762_700_000.0
STEP = 5.0


def sample(i: int, **kw) -> dict:
    """One scenario sample: cpu, mem, swap, swap_total, udp_rcvbuf, udp_in, softnet, oom, nics (list of (name, up, drops, errors)), disks (list of (label, used))."""
    return {"at": T0 + i * STEP, **kw}


def seq(n: int, fn) -> list[dict]:
    return [sample(i, **fn(i)) for i in range(n)]


def scenarios() -> dict[str, list[dict]]:
    s: dict[str, list[dict]] = {}
    s["cpu up down"] = seq(14, lambda i: {"cpu": 95.0 if 2 <= i <= 6 else 40.0})
    s["cpu hover at the limit"] = seq(30, lambda i: {"cpu": 90.0 if i % 2 else 80.5})
    s["cpu streak reset"] = seq(12, lambda i: {"cpu": 95.0 if i in (1, 2, 5, 6, 7, 8) else 10.0})
    s["memory up down"] = seq(12, lambda i: {"mem": 92.0 if 2 <= i <= 5 else 50.0})
    s["memory hover"] = seq(20, lambda i: {"mem": 90.0 if i % 3 == 0 else 86.0})
    s["swap used"] = seq(12, lambda i: {"swap": 60.0 if 1 <= i <= 6 else 0.0, "swap_total": 1000})
    s["swap without swap space"] = seq(8, lambda i: {"swap": 99.0, "swap_total": 0})
    s["disk low and recover"] = seq(10, lambda i: {"disks": [("Database", 95.0 if 2 <= i <= 5 else 60.0)]})
    s["disk hover"] = seq(14, lambda i: {"disks": [("Database", 89.0 if i % 2 else 88.5)]})
    s["two disks"] = seq(10, lambda i: {"disks": [("Database", 95.0 if i == 2 else 50.0), ("Captures", 95.0 if 4 <= i <= 6 else 50.0)]})
    s["nic down up"] = seq(10, lambda i: {"nics": [("bond0", not (3 <= i <= 5), 0, 0)]})
    s["nic up unknown"] = seq(8, lambda i: {"nics": [("bond0", None if i < 4 else True, 0, 0)]})
    s["nic rx drops burst"] = seq(10, lambda i: {"nics": [("bond0", True, 0 if i < 3 else 500, 0)]})
    s["nic rx errors"] = seq(10, lambda i: {"nics": [("bond0", True, 0, 3 * i)]})
    s["two nics"] = seq(14, lambda i: {"nics": [("bond0", True, 7 * i, 0), ("eth1", i < 6, 0, 2 * i)]})
    s["udp drops burst"] = seq(12, lambda i: {"udp_rcvbuf": 0 if i < 3 else 10_000, "udp_in": 0 if i < 3 else 10_000})
    s["udp drops inside the 60 s window"] = seq(20, lambda i: {"udp_rcvbuf": 100 * i, "udp_in": 100 * i})
    s["udp drops across the window"] = seq(30, lambda i: {"udp_rcvbuf": 50 * i if i < 20 else 1000, "udp_in": 50 * i if i < 20 else 1000})
    s["softnet drops"] = seq(16, lambda i: {"softnet": 0 if i < 4 else 13 * i})
    s["oom kill"] = seq(16, lambda i: {"oom": 0 if i < 5 else 2})
    s["udp other errors"] = seq(16, lambda i: {"udp_rcvbuf": 0, "udp_in": 7 * i})
    s["counter decrease"] = seq(12, lambda i: {"udp_rcvbuf": 500 if i < 5 else 20, "udp_in": 500 if i < 5 else 20, "oom": 3 if i < 5 else 0})
    s["sustained counter over many windows"] = seq(60, lambda i: {"udp_rcvbuf": 40 * i, "udp_in": 40 * i, "softnet": 9 * i})
    s["cpu and memory together"] = seq(12, lambda i: {"cpu": 95.0 if 1 <= i <= 6 else 5.0, "mem": 95.0 if 2 <= i <= 4 else 10.0, "swap": 70.0, "swap_total": 5})
    rng = random.Random(15)
    fuzz = []
    c = {"udp_rcvbuf": 0, "udp_in": 0, "softnet": 0, "oom": 0, "d0": 0, "e0": 0}
    for i in range(120):
        for k in ("udp_rcvbuf", "softnet", "oom", "d0", "e0"):
            c[k] += rng.choice([0, 0, 0, 0, 1, 5, 40])
        c["udp_in"] = c["udp_rcvbuf"] + rng.choice([0, 0, 0, 3])
        fuzz.append(sample(i, cpu=rng.choice([10.0, 85.0, 91.0, 99.0]), mem=rng.choice([10.0, 86.0, 91.0]), swap=rng.choice([0.0, 45.0, 55.0]), swap_total=100,
                           udp_rcvbuf=c["udp_rcvbuf"], udp_in=c["udp_in"], softnet=c["softnet"], oom=c["oom"],
                           nics=[("bond0", rng.choice([True, True, False]), c["d0"], c["e0"])], disks=[("Database", rng.choice([50.0, 91.0, 89.5, 87.0]))]))
    s["fuzz seed 15"] = fuzz
    return s


def legacy_report(smp: dict) -> dict:
    return {"cpu": {"percent": smp.get("cpu", 10.0)}, "memory": {"used_percent": smp.get("mem", 10.0)},
            "swap": {"used_percent": smp.get("swap", 0.0), "total_bytes": smp.get("swap_total", 0)},
            "interfaces": [{"name": n, "up": up, "rx_drops": d, "rx_errors": e} for n, up, d, e in smp.get("nics", [])],
            "disks": [{"label": label, "path": f"/data/{label}", "used_percent": used} for label, used in smp.get("disks", [])]}


def engine_value(smp: dict, i: int) -> dict:
    return node_value(at=smp["at"], seq=i + 1, cpu=smp.get("cpu", 10.0), mem=smp.get("mem", 10.0), swap=smp.get("swap", 0.0), swap_total=smp.get("swap_total", 0),
                      udp_rcvbuf=smp.get("udp_rcvbuf", 0), udp_in=smp.get("udp_in", 0), softnet_dropped=smp.get("softnet", 0), oom=smp.get("oom", 0),
                      nics=[{"name": n, "up": up, "rx_drops": d, "rx_errors": e} for n, up, d, e in smp.get("nics", [])],
                      disks=[{"label": label, "path": f"/data/{label}", "used_percent": used} for label, used in smp.get("disks", [])])


class FakeStore:
    def __init__(self):
        self.rows = []

    def event(self, severity, source, code, message, timestamp=None):
        self.rows.append((severity, source, code, message))


@unittest.skipUnless(ORIGINAL, "the baseline health.py is not available")
class ReplayParity(unittest.TestCase):
    def setUp(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location("legacy_health_under_test", ORIGINAL)
        self.legacy = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.legacy)

    def run_legacy(self, samples):
        clock = types.SimpleNamespace(now=0.0)
        self.legacy.time = types.SimpleNamespace(time=lambda: clock.now)
        cur = {}
        self.legacy.kernel_counters = lambda: dict(cur)
        store = FakeStore()
        sampler = self.legacy.HealthSampler({}, store)
        out = []
        for smp in samples:
            clock.now = smp["at"]
            cur.clear()
            cur.update(udp_rcvbuf_errors=smp.get("udp_rcvbuf", 0), udp_in_errors=smp.get("udp_in", 0), oom_kill=smp.get("oom", 0), softnet_dropped=smp.get("softnet", 0))
            store.rows = []
            sampler._detect(legacy_report(smp))
            out.append(list(store.rows))
        return out

    def run_service(self, samples):
        eng = Engine(lambda: ZoneInfo("UTC"), lambda: False)
        eng.load("n", None, None, None, None)
        out = []
        for i, smp in enumerate(samples):
            res = eng.process("n", engine_value(smp, i))
            out.append([(e.severity, e.source, e.code, e.message) for e in res.events])
        return out

    def test_every_scenario_gives_the_same_events_step_by_step(self):
        sc = scenarios()
        self.assertGreaterEqual(len(sc), 25)
        total = 0
        for name, samples in sc.items():
            with self.subTest(name):
                a, b = self.run_legacy(samples), self.run_service(samples)
                self.assertEqual(a, b)
                total += sum(len(x) for x in a)
        self.assertGreater(total, 60)                               # the scripts really exercise the rules

    def test_scenarios_cover_every_event_code(self):
        seen = set()
        for samples in scenarios().values():
            for step in self.run_service(samples):
                seen.update(code for _s, _src, code, _m in step)
        for code in ("HIGH_CPU", "HIGH_CPU_OK", "HIGH_MEMORY", "SWAP_IN_USE", "DISK_LOW", "DISK_LOW_OK", "NIC_DOWN", "NIC_DOWN_OK", "NIC_RX_DROPS", "NIC_RX_ERRORS",
                     "KERNEL_UDP_DROPS", "KERNEL_BACKLOG_DROPS", "OOM_KILL", "KERNEL_UDP_ERRORS"):
            self.assertIn(code, seen)

    def test_state_through_json_between_every_sample_changes_nothing(self):
        """A restart or failover after EVERY sample (state persisted and reloaded) gives the same events as an uninterrupted engine."""
        for name, samples in scenarios().items():
            with self.subTest(name):
                whole = self.run_service(samples)
                eng = Engine(lambda: ZoneInfo("UTC"), lambda: False)
                eng.load("n", None, None, None, None)
                parts = []
                for i, smp in enumerate(samples):
                    res = eng.process("n", engine_value(smp, i))
                    parts.append([(e.severity, e.source, e.code, e.message) for e in res.events])
                    rt = eng.runtime("n")
                    eng.drop("n")
                    eng.load("n", __import__("json").loads(__import__("json").dumps(res.state)), rt.boot_time, rt.last_sample_ts, rt.last_seq)
                self.assertEqual(whole, parts)


if __name__ == "__main__":
    unittest.main()
