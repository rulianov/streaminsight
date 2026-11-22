"""Cycle 22 cluster gate driver: runs INSIDE the driver pod (python:3.12-slim, stdlib only), fed on stdin by cluster-common.sh `drv`.
WRITTEN, NOT RUN by the coder. Commands (key=value arguments):

  get url=...                         -> one JSON line {"status", "body"}
  post url=... json=...               -> one JSON line {"status", "body"}
  parity a=<base> b=<base> definition=<json> [tol=1e-6]
                                      POST /api/reports/run to both (legacy-core = the monolith >= 0.16.0, report-service) and compare the report JSON
                                      field by field with the normalisation of services/report-service/tests/test_parity_monolith.py; PASS/FAIL lines
  timed url=... json=... max_s=...    POST, PASS when 200 and faster than max_s
"""
from __future__ import annotations

import json
import math
import sys
import time
import urllib.error
import urllib.request


def call(method, url, body=None, timeout=300):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method, headers={"Content-Type": "application/json"} if data else {})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read()
            status = resp.status
    except urllib.error.HTTPError as exc:
        raw, status = exc.read(), exc.code
    try:
        return status, json.loads(raw)
    except ValueError:
        return status, raw[:300].decode("utf-8", "replace")


def diff(a, b, path="$", out=None, tol=1e-6):
    out = [] if out is None else out
    if isinstance(a, dict) and isinstance(b, dict):
        for k in sorted(set(a) | set(b), key=str):
            if k not in a or k not in b:
                out.append(f"{path}.{k}: only in {'monolith' if k in a else 'report-service'}")
            else:
                diff(a[k], b[k], f"{path}.{k}", out, tol)
    elif isinstance(a, list) and isinstance(b, list):
        if len(a) != len(b):
            out.append(f"{path}: {len(a)} items vs {len(b)}")
        for i, (x, y) in enumerate(zip(a, b)):
            diff(x, y, f"{path}[{i}]", out, tol)
    elif isinstance(a, (int, float)) and isinstance(b, (int, float)) and not isinstance(a, bool) and not isinstance(b, bool):
        if not math.isclose(float(a), float(b), rel_tol=tol, abs_tol=tol):
            out.append(f"{path}: {a!r} vs {b!r}")
    elif a != b:
        out.append(f"{path}: {a!r} vs {b!r}")
    return out


def normalise(report):
    for key in ("version", "instance", "served_by", "generated"):
        report["meta"].pop(key, None)
    report["tr101290"].pop("exact_from", None)
    report["meta"]["data_notes"] = [n for n in report["meta"].get("data_notes") or [] if "TR 101 290" not in n]
    return report


def main(argv):
    cmd, args = argv[0], dict(a.split("=", 1) for a in argv[1:])
    passed = failed = 0
    if cmd == "get":
        status, body = call("GET", args["url"])
        print(json.dumps({"status": status, "body": body}))
    elif cmd == "post":
        status, body = call("POST", args["url"], json.loads(args.get("json") or "{}"))
        print(json.dumps({"status": status, "body": body}))
    elif cmd == "timed":
        started = time.monotonic()
        status, body = call("POST", args["url"], json.loads(args["json"]))
        took = time.monotonic() - started
        print(json.dumps({"status": status, "seconds": round(took, 2)}))
        if status == 200 and took <= float(args["max_s"]):
            print(f"PASS: {args['url']} answered in {took:.2f} s (<= {args['max_s']} s)")
            passed += 1
        else:
            print(f"FAIL: {args['url']} status {status} in {took:.2f} s (limit {args['max_s']} s)")
            failed += 1
    elif cmd == "parity":
        definition = json.loads(args["definition"])
        sa, a = call("POST", args["a"] + "/api/reports/run", {"definition": definition})
        sb, b = call("POST", args["b"] + "/api/reports/run", {"definition": definition})
        if sa != 200 or sb != 200:
            print(f"FAIL: run answered {sa} (monolith) / {sb} (report-service): {str(a)[:200]} / {str(b)[:200]}")
            failed += 1
        else:
            problems = diff(normalise(a["report"]), normalise(b["report"]), tol=float(args.get("tol", "1e-6")))
            for p in problems[:40]:
                print("  " + p)
            if problems:
                print(f"FAIL: {definition.get('name')}: {len(problems)} differences between the monolith and report-service")
                failed += 1
            else:
                s = a["report"]["summary"]
                print(f"PASS: {definition.get('name')}: identical report ({s['inputs']} inputs, availability {s['availability_pct']}, outages {s['outages']})")
                passed += 1
    else:
        print(f"unknown command {cmd}", file=sys.stderr)
        return 2
    print(f"-- {cmd}: {passed} passed, {failed} failed")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
