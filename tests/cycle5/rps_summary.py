from collections import Counter
rows = [l.split() for l in open("/tmp/rps.log").read().splitlines() if len(l.split()) == 4]
c = Counter((r[1], r[2]) for r in rows); lat = [int(r[3]) for r in rows]
nonok = [r for r in rows if not r[2].startswith("2")]
print(f"requests {len(rows)}; by kind/status {dict(c)}; non-2xx {len(nonok)}; p50 {pctl(lat, .5)} ms p95 {pctl(lat, .95)} ms max {max(lat) if lat else 0} ms")
for r in nonok[:10]: print("  non-2xx:", r)
print("SUMMARY", len(rows), len(nonok))
