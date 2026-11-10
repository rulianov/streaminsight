#!/usr/bin/env python3
"""Stage M runs 1-7 (design section 8 and 4.1): the manifests of one run and the run plan. PURE except for the CLI, which only prints JSON for `kubectl apply`.

    mrun.py plan --h <H>                              the runs (name, sockets, bind, ports) that fit the pod headroom, as JSON
    mrun.py crs  --run <N> --h <H>                    the bench LiveSources of run N (kind List)
    mrun.py pods --run <N> --h <H> --image <probe-bench image> --node <node> --crs <file>
                                                      the probe Pods of run N, rendered from the bench pod template by the cycle 12 fixture renderer; <file> is the
                                                      `kubectl get livesources -o json` of the created CRs (the owner references need their uids)

The seven runs: sockets 50, 100 and min(235, H) on ONE port with INADDR_ANY then with the group bind (runs 1-6), then 100 sockets on 100 distinct ports (run 7, INADDR_ANY).
Pods are hostNetwork multicast-host probes on the dummy interface `si-bench0` pinned to the one node by hostname (the production label `streaminsight.io/if-media` says bond0 and is
not touched); the bench operator is scaled to 0 during M. Every object carries streaminsight.io/bench=c14.
"""
from __future__ import annotations

import argparse
import copy
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "services" / "si-loadgen" / "src"))
sys.path.insert(0, str(ROOT / "tests" / "cycle12" / "fixture"))

from si_loadgen.drive import livesource                       # noqa: E402
from si_loadgen.mcast import BENCH_IF, group_address          # noqa: E402

NAMESPACE = "si-c14-bench"
BASE_PORT = 5000
MBPS = 5
BENCH_TEMPLATES = ROOT / "deploy" / "si-loadgen" / "bench-templates" / "bench"


def runs(h: int) -> list[dict[str, Any]]:
    """The run list; a run whose socket count exceeds the pod headroom H is dropped (the last same-port pair then uses min(235, H))."""
    top = min(235, h)
    plan = [(50, "any", False), (50, "group", False), (100, "any", False), (100, "group", False), (top, "any", False), (top, "group", False), (100, "any", True)]
    out, seen = [], set()
    for sockets, bind, distinct in plan:
        key = (sockets, bind, distinct)
        if sockets > h or sockets < 1 or key in seen:
            continue
        seen.add(key)
        idx = len(out) + 1
        out.append({"run": idx, "name": f"m{idx}-{bind}-{sockets}" + ("-ports" if distinct else ""), "sockets": sockets, "bind": bind, "distinct_ports": distinct,
                    "groups": f"1-{sockets}", "port": BASE_PORT})
    return out


def step0() -> dict[str, Any]:
    """The isolation proof: one sender group, one probe (CR c14-m0-001), INADDR_ANY, 60 s."""
    return {"run": 0, "name": "m0-step0", "sockets": 1, "bind": "any", "distinct_ports": False, "groups": "1-1", "port": BASE_PORT}


def port_for(run: dict[str, Any], i: int) -> int:
    """Group index i (1-based) -> destination port: one port, or one port per group (the sender uses base + group index, mcast.run)."""
    return BASE_PORT + i if run["distinct_ports"] else BASE_PORT


def cr_name(run: dict[str, Any], i: int) -> str:
    return f"c14-m{run['run']}-{i:03d}"


def crs(run: dict[str, Any]) -> list[dict[str, Any]]:
    out = []
    for i in range(1, run["sockets"] + 1):
        name = cr_name(run, i)
        cr = livesource(name, name, f"udp://{group_address(i)}:{port_for(run, i)}", NAMESPACE, enabled=True, position=i, bitrate_bps=MBPS * 1_000_000,
                        labels={"streaminsight.io/bench-role": "workload", "streaminsight.io/m-run": str(run["run"])})
        cr["spec"]["interface"] = BENCH_IF
        cr["spec"]["bindGroupAddress"] = run["bind"] == "group"
        out.append(cr)
    return out


def _fixture() -> Any:
    import yaml
    import fixture as fx
    fx.template = lambda: yaml.safe_load((BENCH_TEMPLATES / "pod-template.yaml").read_text())
    fx.variants = lambda: yaml.safe_load((BENCH_TEMPLATES / "pod-variants.yaml").read_text())
    return fx


def render_pod(cr: dict[str, Any], image: str, node: str, run: dict[str, Any]) -> dict[str, Any]:
    """The cycle 12 renderer over the BENCH template (namespace, priority class and bench labels are already in it), then: pin by hostname, mark the run."""
    fx = _fixture()
    version = image.rsplit(":", 1)[-1]
    pod = fx.render(copy.deepcopy(cr), image, version, float(MBPS))
    pod["metadata"]["namespace"] = NAMESPACE
    pod["metadata"]["labels"]["streaminsight.io/m-run"] = str(run["run"])
    pod["spec"]["nodeSelector"] = {"kubernetes.io/hostname": node}
    return pod


def pods(run: dict[str, Any], created: dict[str, Any], image: str, node: str) -> list[dict[str, Any]]:
    mine = {c["metadata"]["name"]: c for c in created.get("items", [])}
    out = []
    for cr in crs(run):
        have = mine.get(cr["metadata"]["name"])
        if have is None:
            raise SystemExit(f"CR {cr['metadata']['name']} was not created")
        cr["metadata"]["uid"] = have["metadata"]["uid"]
        out.append(render_pod(cr, image, node, run))
    return out


def main(argv: list[str]) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("what", choices=("plan", "crs", "pods"))
    ap.add_argument("--h", type=int, required=True)
    ap.add_argument("--run", type=int)
    ap.add_argument("--image", default="")
    ap.add_argument("--node", default=os.environ.get("C14_NODE", "tsanalyzer"))
    ap.add_argument("--crs")
    a = ap.parse_args(argv)
    plan = runs(a.h)
    if a.what == "plan":
        print(json.dumps(plan))
        return 0
    run = step0() if a.run == 0 else next((r for r in plan if r["run"] == a.run), None)
    if run is None:
        print(f"run {a.run} is not in the plan for H={a.h}", file=sys.stderr)
        return 2
    items = crs(run) if a.what == "crs" else pods(run, json.load(open(a.crs)), a.image, a.node) if a.crs and a.image else None
    if items is None:
        print("pods needs --image and --crs", file=sys.stderr)
        return 2
    print(json.dumps({"apiVersion": "v1", "kind": "List", "items": items}))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
