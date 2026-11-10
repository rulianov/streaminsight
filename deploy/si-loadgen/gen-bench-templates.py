#!/usr/bin/env python3
"""Generate the bench pod templates from the PRODUCTION template, with exactly the changes of design section 5:
  1. priorityClassName si-probe -> si-bench (negative, never preempts)
  2. metadata.namespace streaminsight-ingest -> the bench namespace
  3. (cp only) toleration kwok.x-k8s.io/node=fake:NoSchedule + required nodeAffinity kwok.x-k8s.io/node In [fake]
  4. two labels, streaminsight.io/bench=c14 and streaminsight.io/bench-role=workload: the teardown (guard, reaper, cleanup) and BenchGuardKube only touch labelled objects, so the
     pods the operator creates must carry them (deviation from the design's "exactly three changes", needed by its own safety rule)
`pod-variants.yaml` is copied unchanged. tests/cycle14/test_charts.py asserts the diff, so the bench measures the production template.
Usage: deploy/si-loadgen/gen-bench-templates.py [--check]   (--check exits 1 when the committed files are stale)"""
from __future__ import annotations

import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
PROD = HERE.parent / "probe-worker"
OUT = HERE / "bench-templates"
BENCH_NS, CP_NS = "si-c14-bench", "si-c14-cp"
LABELS = "    streaminsight.io/bench: c14\n    streaminsight.io/bench-role: workload\n"
KWOK_AFFINITY = """  affinity:                                # cycle 14 (cp only): run ONLY on kwok fake nodes
    nodeAffinity:
      requiredDuringSchedulingIgnoredDuringExecution:
        nodeSelectorTerms:
          - matchExpressions:
              - { key: kwok.x-k8s.io/node, operator: In, values: [fake] }
"""


def render(namespace: str, kwok: bool) -> str:
    text = (PROD / "pod-template.yaml").read_text()
    for old, new in (("priorityClassName: si-probe", "priorityClassName: si-bench"), ("  namespace: streaminsight-ingest\n", f"  namespace: {namespace}\n")):
        if text.count(old) != 1:
            raise SystemExit(f"production template changed: {old!r} found {text.count(old)} times")
    text = text.replace("priorityClassName: si-probe", "priorityClassName: si-bench").replace("  namespace: streaminsight-ingest\n", f"  namespace: {namespace}\n")
    label_anchor = "    app.kubernetes.io/name: probe-worker\n"
    if text.count(label_anchor) != 1:
        raise SystemExit("production template changed: label anchor not found")
    text = text.replace(label_anchor, label_anchor + LABELS)
    if kwok:
        anchor = "  tolerations:                             # plan 5.6: leave an unreachable node after 30 s\n"
        if text.count(anchor) != 1:
            raise SystemExit("production template changed: toleration anchor not found")
        text = text.replace(anchor, KWOK_AFFINITY + anchor)
        marker = "    - { key: node.kubernetes.io/not-ready, operator: Exists, effect: NoExecute, tolerationSeconds: 30 }\n"
        text = text.replace(marker, marker + "    - { key: kwok.x-k8s.io/node, operator: Equal, value: fake, effect: NoSchedule }       # cycle 14 (cp only)\n")
    return text


def files() -> dict[str, str]:
    variants = (PROD / "pod-variants.yaml").read_text()
    return {"bench/pod-template.yaml": render(BENCH_NS, False), "bench/pod-variants.yaml": variants,
            "cp/pod-template.yaml": render(CP_NS, True), "cp/pod-variants.yaml": variants}


def main() -> int:
    check = "--check" in sys.argv
    stale = []
    for rel, text in files().items():
        path = OUT / rel
        if check:
            if not path.exists() or path.read_text() != text:
                stale.append(rel)
        else:
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_text(text)
    if stale:
        print("stale: " + ", ".join(stale), file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
