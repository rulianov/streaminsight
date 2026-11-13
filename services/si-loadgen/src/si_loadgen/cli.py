"""`python -m si_loadgen <command>`: pace | assets | mcast-tx | srt-gen | kvsim | synth | drive | guard | collect | nodeprobe | reap | version."""
from __future__ import annotations

import json
import os
import sys
import time

from . import __version__

COMMANDS = ("pace", "assets", "mcast-tx", "srt-gen", "kvsim", "synth", "drive", "guard", "collect", "nodeprobe", "reap", "nats-setup", "pgcaps", "version")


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
        from .drive import CR_CAP_C4, ClusterEnv, NodeBudget, headroom, hold_seconds, hs_action, rollout_action, run_stage, steps_for
        from .kubeapi import BenchGuardKube, KubeApi
        plan = json.load(open(_env("C14_PLAN", "/etc/c14/plan.json")))
        h = headroom(int(plan["pods_at_g0"]), plan.get("a5", False))
        budget = NodeBudget(int(plan["allocatable_cpu_m"]), int(plan["allocatable_mem"]), int(plan["nonbench_cpu_m"]), int(plan["nonbench_mem"]), int(plan["quota_pods"]))
        kube = BenchGuardKube(KubeApi())
        from .events import EventPublisher
        publish = EventPublisher(os.environ.get("C14_NATS_URL", ""))        # the collector and the guard read the stage windows from c14.driver.event; the Job log keeps the same lines
        code = 0
        for stage in [s for s in _env("STAGE").split(",") if s]:
            cfg = plan["stages"][stage]
            ns = cfg.get("namespace", "si-c14-bench")
            env = ClusterEnv(kube, ns, "sleep" if stage == "P" else "d", int(cfg.get("mbps", 0)), plan.get("sleep_image", ""), enabled_max=cfg.get("enabled_max"),
                             cr_cap=CR_CAP_C4 if stage == "C4" else None, hs_namespace=cfg.get("hs_namespace", "si-c14-bench"), publish=publish)
            action = None
            if stage in ("C3", "R"):
                base = plan.get("probe_image") or _env("C14_PROBE_IMAGE")
                new = cfg.get("rollout_image") or plan.get("rollout_image") or (base + "-c3" if stage == "C3" else "")
                if not new or new == base:
                    print(json.dumps({"stage": stage, "status": "refused", "reason": "no distinct rollout image (plan.rollout_image)"}), flush=True)
                    return 2
                action = lambda n, watch, reasons, _s=stage, _b=base, _n=new, _e=env: rollout_action(_e, _s, _b, _n, watch, reasons, track_restarts=(_s == "R"))       # noqa: E731
            elif stage == "C4":
                action = lambda n, watch, reasons, _e=env: hs_action(_e, "C4", hold_seconds("C4", n, True), watch, reasons)                  # noqa: E731
            if stage in ("C3", "R"):
                env.ensure_rollout(plan.get("probe_image") or _env("C14_PROBE_IMAGE"))                  # the object exists before the first pod: the operator reads one image only
            result = run_stage(stage, cfg.get("steps") or steps_for(stage, h), float(cfg.get("mbps", 0)), env, budget, int(plan["pods_at_g0"]), plan.get("a5", False),
                               fake=bool(cfg.get("fake")), real_cap=cfg.get("enabled_max"), hold_action=action)
            print(json.dumps(result.__dict__, default=str), flush=True)
            if result.status != "pass":
                code = 1
                break                                           # a failed or aborted stage ends the sequence (the guard has already run L1)
        publish.close()
        return code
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
    if cmd == "pgcaps":
        from .pgcaps import main as pgcaps
        return pgcaps(args)
    if cmd == "nats-setup":
        import asyncio
        from .natssetup import setup
        streams = json.loads(_env("C14_STREAMS"))
        print(json.dumps(asyncio.run(setup(_env("C14_NATS_URL"), streams))))
        return 0
    if cmd == "reap":
        from .kubeapi import BenchGuardKube, KubeApi
        from .reap import main_json, run_once
        print(main_json(run_once(BenchGuardKube(KubeApi()), time.time(), log=lambda *a, **k: print(json.dumps({"reaper": a, **k}), flush=True))))
        return 0
    return 2


if __name__ == "__main__":
    sys.exit(main())
