#!/usr/bin/env python3
"""Compare two analysis detail documents (docs/design/cycle6-ts-analysis.md 7.4).
usage: report_cmp.py A.json B.json [--ignore PATH]... [--roundtrip]
PATH is slash separated with * for every list element, e.g. result/alarms/*/timestamp. Volatile fields (always ignored):
  id, ts, result/alarms/*/timestamp, result/scte35/*/timestamp.
Equal = the objects are equal after removing the ignored fields AND the key order is equal at every level.
Also compares the compact re-serialisations of the stripped documents byte for byte (order preserved), prints sizes.
--roundtrip: also checks that B's raw bytes are the compact JSON of its own parse (the stored text is the legacy text, not jsonb).
Exit 0 equal, 1 different. Prints at most 15 differing paths."""
import json
import sys

VOLATILE = ["id", "ts", "result/alarms/*/timestamp", "result/scte35/*/timestamp"]


def strip(node, parts):
    if not parts:
        return
    head, rest = parts[0], parts[1:]
    if head == "*":
        if isinstance(node, list):
            for item in node:
                strip(item, rest)
    elif isinstance(node, dict) and head in node:
        if not rest:
            del node[head]
        else:
            strip(node[head], rest)


def walk(a, b, path, out):
    if len(out) >= 15:
        return
    if isinstance(a, dict) and isinstance(b, dict):
        if list(a) != list(b):
            only_a, only_b = [k for k in a if k not in b], [k for k in b if k not in a]
            out.append(f"{path or '/'}: key order/set differs (only A {only_a[:5]}, only B {only_b[:5]}, order differs {not only_a and not only_b})")
        for k in a:
            if k in b:
                walk(a[k], b[k], f"{path}/{k}", out)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: list length {len(a)} != {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            walk(x, y, f"{path}/{i}", out)
    elif a != b or type(a) is not type(b):
        out.append(f"{path}: {str(a)[:70]!r} != {str(b)[:70]!r}")


def main() -> int:
    args = sys.argv[1:]
    ignore, roundtrip, files = list(VOLATILE), False, []
    while args:
        a = args.pop(0)
        if a == "--ignore":
            ignore.append(args.pop(0))
        elif a == "--roundtrip":
            roundtrip = True
        else:
            files.append(a)
    raw_a, raw_b = open(files[0], "rb").read(), open(files[1], "rb").read()
    a, b = json.loads(raw_a), json.loads(raw_b)
    rc = 0
    if roundtrip:
        again = json.dumps(b, separators=(",", ":"), default=str).encode()
        if again != raw_b:
            print("ROUNDTRIP: B's raw body is not the compact JSON of its own parse"); rc = 1
    for doc in (a, b):
        for p in ignore:
            strip(doc, p.split("/"))
    out: list[str] = []
    walk(a, b, "", out)
    ca, cb = json.dumps(a, separators=(",", ":")), json.dumps(b, separators=(",", ":"))
    print(f"sizes: A {len(raw_a)} B {len(raw_b)}; stripped re-serialisation {'equal' if ca == cb else 'DIFFERENT'} ({len(ca)} / {len(cb)} bytes)")
    if out or ca != cb:
        for line in out:
            print("  DIFF", line)
        rc = 1
    print("EQUAL" if rc == 0 else "DIFFERENT")
    return rc


sys.exit(main())
