#!/usr/bin/env python3
"""Compare two completed PQ job documents (legacy vs pq-service). Exit 0 when equal within tolerance.
usage: compare_results.py legacy.json pq.json legacy.csv pq.csv <extended:true|false>"""
import csv
import json
import sys

lj, pj = (json.load(open(p)) for p in sys.argv[1:3])
lc, pc = (list(csv.reader(open(p))) for p in sys.argv[3:5])
extended = sys.argv[5] == "true"
lr, pr = lj["result"], pj["result"]
problems = []


def need(cond, msg):
    if not cond:
        problems.append(msg)


for key in ("offset_s", "ref_step", "dis_step", "phase", "events"):
    need(lr["alignment"].get(key) == pr["alignment"].get(key), f"alignment.{key}: {lr['alignment'].get(key)!r} != {pr['alignment'].get(key)!r}")
for key in ("width", "height", "pix_fmt", "bit_depth", "rate", "frames", "extended"):
    need(lr["compare"].get(key) == pr["compare"].get(key), f"compare.{key}: {lr['compare'].get(key)!r} != {pr['compare'].get(key)!r}")
need(pr["compare"].get("extended") == extended, "extended flag not honoured")
for name, ls in lr["summary"].items():
    ps = pr["summary"].get(name)
    for k, v in (ls.items() if isinstance(ls, dict) else []):
        if isinstance(v, (int, float)) and ps is not None:
            t = 1e-4 if name in ("ssim", "ms_ssim") else 0.01
            need(k in ps and abs(v - ps[k]) <= t, f"summary.{name}.{k}: {v} vs {ps.get(k)}")
for k in ("vmaf", "vmaf_harmonic", "vmaf_min", "vmaf_p5", "vmaf_neg", "psnr_y", "ssim", "ms_ssim", "frames", "offset_s", "events", "warnings", "output_format"):
    a, b = lj["summary"].get(k), pj["summary"].get(k)
    if isinstance(a, float) and isinstance(b, float):
        need(abs(a - b) <= (1e-4 if k in ("ssim", "ms_ssim") else 0.01), f"job summary {k}: {a} vs {b}")
    else:
        need(a == b, f"job summary {k}: {a!r} vs {b!r}")
if extended:
    need("vmaf_neg" in pr["summary"] and "ms_ssim" in pr["summary"], "extended=true must add vmaf_neg and ms_ssim")
lf, pf = lr["frames"], pr["frames"]
need(set(lf) == set(pf), f"frame arrays differ: {sorted(lf)} vs {sorted(pf)}")
for key in lf:
    if key in pf:
        need(len(lf[key]) == len(pf[key]), f"frames.{key} length {len(lf[key])} vs {len(pf[key])}")
if "vmaf" in lf and len(lf["vmaf"]) == len(pf["vmaf"]):
    worst = max((abs(a - b) for a, b in zip(lf["vmaf"], pf["vmaf"])), default=0.0)
    need(worst <= 0.05, f"max |delta vmaf| per frame {worst}")
need(lc[0] == pc[0], f"CSV header: {lc[0]} vs {pc[0]}")
need(len(lc) == len(pc), f"CSV rows {len(lc)} vs {len(pc)}")
if lc[0] == pc[0] and len(lc) == len(pc):
    for row_l, row_p in zip(lc[1:], pc[1:]):
        for col, a, b in zip(lc[0], row_l, row_p):
            try:
                t = 1e-3 if col.startswith("ssim") or col == "ms_ssim" else 0.06 if col != "output_picture" else 0
                if col.endswith("_time_s"):
                    t = 1e-6
                if abs(float(a) - float(b)) > t:
                    problems.append(f"CSV {col}: {a} vs {b}")
                    break
            except ValueError:
                if a != b:
                    problems.append(f"CSV {col}: {a!r} vs {b!r}")
                    break
        if problems and problems[-1].startswith("CSV"):
            break
for p in problems[:15]:
    print("  -", p)
sys.exit(1 if problems else 0)
