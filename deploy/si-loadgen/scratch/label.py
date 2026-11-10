#!/usr/bin/env python3
"""Label every object of a rendered chart for the benchmark (`streaminsight.io/bench=c14`), so teardown by label finds it, and put its pods on the bench priority class.

    helm template c14-hs deploy/health-service -n si-c14-bench -f deploy/si-loadgen/scratch/hs-values.yaml | label.py [--only-kind Job] [--skip-kind Job] | kubectl -n si-c14-bench apply -f -

Pure stdin -> stdout (PyYAML). SAFETY: refuses (exit 3) any namespaced object whose explicit namespace is not si-c14-bench / si-c14-cp, and any cluster-scoped kind except ClusterRole and
ClusterRoleBinding (the health-service node reader). Pod templates get `streaminsight.io/bench-role: workload`, `c14-pg: rw` (the PostgreSQL egress of the bench NetworkPolicy) and
`priorityClassName: si-bench`. Helm hook annotations are kept (harmless under kubectl apply; the caller applies the migrate Job first on purpose).
"""
from __future__ import annotations

import sys

import yaml

BENCH = {"streaminsight.io/bench": "c14"}
NAMESPACES = ("si-c14-bench", "si-c14-cp")
CLUSTER_KINDS = ("ClusterRole", "ClusterRoleBinding")
CLUSTER_SCOPED = CLUSTER_KINDS + ("Namespace", "Node", "PersistentVolume", "StorageClass", "PriorityClass", "CustomResourceDefinition", "ClusterRoleBinding")
TEMPLATED = ("Deployment", "StatefulSet", "Job", "DaemonSet")


class Refused(Exception):
    pass


def label(doc: dict) -> dict:
    kind, meta = doc.get("kind", ""), doc.setdefault("metadata", {})
    ns = meta.get("namespace")
    if kind in CLUSTER_SCOPED:
        if kind not in CLUSTER_KINDS:
            raise Refused(f"cluster-scoped {kind}/{meta.get('name')} is not allowed")
    elif ns is not None and ns not in NAMESPACES:
        raise Refused(f"{kind}/{meta.get('name')} is in namespace {ns!r}, not a bench namespace")
    if kind not in CLUSTER_KINDS and ns is None:
        meta["namespace"] = NAMESPACES[0]          # explicit: the caller applies WITHOUT -n (objects of si-c14-cp sit in the same file; kubectl refuses -n X with an object of namespace Y)
    meta.setdefault("labels", {}).update(BENCH)
    templ = None
    if kind in TEMPLATED:
        templ = doc["spec"]["template"]
    elif kind == "CronJob":
        templ = doc["spec"]["jobTemplate"]["spec"]["template"]
        doc["spec"]["jobTemplate"].setdefault("metadata", {}).setdefault("labels", {}).update(BENCH)
    if templ is not None:
        t = templ.setdefault("metadata", {}).setdefault("labels", {})
        t.update({**BENCH, "streaminsight.io/bench-role": "workload", "c14-pg": "rw"})
        templ.setdefault("spec", {})["priorityClassName"] = "si-bench"
        meta["labels"]["streaminsight.io/bench-role"] = "workload"
    elif kind == "Pod":
        meta["labels"].update({"streaminsight.io/bench-role": "workload", "c14-pg": "rw"})
        doc.setdefault("spec", {})["priorityClassName"] = "si-bench"
    return doc


def main(argv: list[str]) -> int:
    only = argv[argv.index("--only-kind") + 1] if "--only-kind" in argv else None
    skip = argv[argv.index("--skip-kind") + 1] if "--skip-kind" in argv else None
    out = []
    try:
        for doc in yaml.safe_load_all(sys.stdin.read()):
            if not doc:
                continue
            doc = label(doc)
            if (only and doc["kind"] != only) or (skip and doc["kind"] == skip):
                continue
            out.append(doc)
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 3
    sys.stdout.write(yaml.safe_dump_all(out, sort_keys=False))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
