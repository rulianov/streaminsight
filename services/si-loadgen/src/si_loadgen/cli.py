"""`python -m si_loadgen <command>`: pace | assets | mcast-tx | srt-gen | kvsim | synth | drive | guard | collect | nodeprobe | reap | version."""
from __future__ import annotations

import json
import os
import sys
import time

from . import __version__

COMMANDS = ("pace", "assets", "mcast-tx", "srt-gen", "kvsim", "synth", "drive", "guard", "collect", "nodeprobe", "reap", "version")


def _env(name: str, default: str | None = None) -> str:
    value = os.environ.get(name, default)
    if value is None:
        raise SystemExit(f"{name} is required")
    return value


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    cmd = args.pop(0) if args else ""
    if cmd not in COMMANDS:
        print("usage: python -m si_loadgen " + " | ".join(COMMANDS), file=sys.stderr)
        return 2
    if cmd == "version":
        print(__version__)
        return 0
    if cmd == "pace":
        from .pacer import main as pace
        return pace(args)
    if cmd == "assets":
        import argparse
        ap = argparse.ArgumentParser(prog="assets")
        ap.add_argument("--out", required=True)
        ap.add_argument("--profiles", default="5,20,50")
        ap.add_argument("--seconds", type=int, default=10)
        a = ap.parse_args(args)
        from .assets import build
        print(json.dumps(build(a.out, [int(p) for p in a.profiles.split(",")], a.seconds)))
        return 0
    if cmd == "mcast-tx":
        from .mcast import run
        return run(_env("C14_ASSET", "/opt/si-loadgen/ts/5.ts"), _env("C14_GROUPS", "1-50"), int(_env("C14_PORT", "5000")), _env("C14_DISTINCT_PORTS", "0") == "1", float(_env("C14_MBPS", "5")))
    if cmd == "srt-gen":
        from .srtgen import run
        return run(_env("C14_ASSET", "/opt/si-loadgen/ts/20.ts"), float(_env("C14_MBPS", "20")), int(_env("C14_LISTENERS", "25")))
    if cmd == "kvsim":
        import asyncio
        from .kvsim import run
        i, _, n = _env("C14_SHARD", "0/1").partition("/")
        return asyncio.run(run(_env("C14_NATS_URL"), _env("C14_NAMESPACE", "si-c14-cp"), (int(i), int(n))))
    if cmd == "synth":
        import asyncio
        from .synth import load
        print(json.dumps(asyncio.run(load(_env("C14_NATS_URL"), int(_env("C14_SOURCES", "2000")), float(_env("C14_SECONDS", "2100"))))))
        return 0
    if cmd == "drive":
        from .drive import ClusterEnv, NodeBudget, headroom, run_stage, steps_for
        from .kubeapi import BenchGuardKube, KubeApi
        stage = _env("STAGE")
        plan = json.load(open(_env("C14_PLAN", "/etc/c14/plan.json")))
        cfg = plan["stages"][stage]
        h = headroom(int(plan["pods_at_g0"]), plan.get("a5", False))
        budget = NodeBudget(int(plan["allocatable_cpu_m"]), int(plan["allocatable_mem"]), int(plan["nonbench_cpu_m"]), int(plan["nonbench_mem"]), int(plan["quota_pods"]))
        kube = BenchGuardKube(KubeApi())
        kind = "sleep" if stage == "P" else "d"
        env = ClusterEnv(kube, "si-c14-bench", kind, int(cfg.get("mbps", 0)), plan.get("sleep_image", ""))
        result = run_stage(stage, cfg.get("steps") or steps_for(stage, h), float(cfg.get("mbps", 0)), env, budget, int(plan["pods_at_g0"]), plan.get("a5", False))
        print(json.dumps(result.__dict__, default=str))
        return 0 if result.status == "pass" else 1
    if cmd == "guard":
        from .guard import run
        return run()
    if cmd == "collect":
        from .collect import run
        scrapes = dict(kv.split("=", 1) for kv in _env("C14_SCRAPE", "").split(",") if "=" in kv)
        return run(_env("C14_NATS_URL"), _env("C14_RESULTS", "/results/c14.jsonl"), scrapes)
    if cmd == "nodeprobe":
        from .nodeprobe import run
        return run(_env("C14_NATS_URL"))
    if cmd == "reap":
        from .kubeapi import BenchGuardKube, KubeApi
        from .reap import main_json, run_once
        print(main_json(run_once(BenchGuardKube(KubeApi()), time.time(), log=lambda *a, **k: print(json.dumps({"reaper": a, **k}), flush=True))))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
