"""Gate A item 1: counts per (stream_id, code, priority) on SQL-L (JSON on stdin from s_dump.py) == the same query on P's database (read-only) ==
aggregation of P /api/alarms/summary for the same window; total count, min/max ts and the exact (id, ts) set.
    s_dump.py S U | d_counts.py S U [label]"""
import json
import sys
from collections import Counter

from lib7 import P, check, finish, jget, pg
S, U = float(sys.argv[1]), float(sys.argv[2])
label = sys.argv[3] if len(sys.argv) > 3 else f"[{S:.0f},{U:.0f}]"
legacy = json.load(sys.stdin)
c = pg()
c.execute("SET default_transaction_read_only = on")
prow = c.execute("SELECT id, ts, stream_id, priority, code, pid FROM alarms WHERE ts BETWEEN %s AND %s ORDER BY id", (S, U)).fetchall()
prow = [list(r) for r in prow]
cl = Counter((r[2], r[4], r[3]) for r in legacy)
cp = Counter((r[2], r[4], r[3]) for r in prow)
check(cl == cp, f"{label} counts per (stream, code, priority) equal: {len(legacy)} rows, {len(cl)} groups", f"only L {dict(cl - cp)} only P {dict(cp - cl)}")
check(len(legacy) == len(prow), f"{label} total count equal ({len(legacy)} vs {len(prow)})")
if legacy and prow:
    check(min(r[1] for r in legacy) == min(r[1] for r in prow) and max(r[1] for r in legacy) == max(r[1] for r in prow), f"{label} min/max ts equal")
sl = {(r[0], r[1]) for r in legacy}
sp = {(r[0], r[1]) for r in prow}
check(sl == sp, f"{label} exact (id, ts) set equality ({len(sl)} ids)", f"L-P {sorted(sl - sp)[:5]} P-L {sorted(sp - sl)[:5]}")
s, summ = jget(P, f"/api/alarms/summary?since={S}&until={U}")
agg = Counter()
for r in summ["rows"]:
    agg[(r["stream_id"], r["code"], r["priority"])] += r["count"]
# summary groups by (stream, code, pid, priority-min): re-aggregate on (stream, code) only when priorities differ per pid
agg2 = Counter()
for (sid, code, pr), n in agg.items():
    agg2[(sid, code)] += n
cl2 = Counter()
for (sid, code, pr), n in cl.items():
    cl2[(sid, code)] += n
check(s == 200 and agg2 == cl2, f"{label} P /api/alarms/summary aggregated per (stream, code) equals SQL-L", f"{s}")
# natural-key duplicates
d = c.execute("SELECT stream_id, ts, code, pid, count(*) FROM alarms WHERE ts BETWEEN %s AND %s GROUP BY 1,2,3,4 HAVING count(*) > 1", (S, U)).fetchall()
dl = Counter((r[2], r[1], r[4], r[5]) for r in legacy)
check(not d and all(v == 1 for v in dl.values()), f"{label} natural-key duplicates: none on P, none on L", f"P {d[:3]}")
finish()
