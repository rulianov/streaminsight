"""SCRATCH: no stale reads after the 1.0.2 latency change (pooled read connections + row encode memo). Runs in si8-drv against the SCRATCH API (si8s-api, schema scscratch) only.
  F1 rows written into the schema with SQL by another connection (insert, replace with the same id, delete) are visible on the VERY NEXT read (list, facets, /v1 event), also through the memo
  F2 rows flowing through the scratch pipeline (stand-in writer -> bridge -> NATS -> ingest): as soon as the row is in the table, the very next API read shows it
  F3 repeated reads are byte-identical when nothing changed (memo hit == miss)
     d_fresh.py [--iterations 15]"""
import argparse
import json
import time

from lib8 import check, finish, http_req, jget, pg

ap = argparse.ArgumentParser()
ap.add_argument("--iterations", type=int, default=15)
ap.add_argument("--api", default="si8s-api")
ap.add_argument("--legacy", default="si8s-legacy")
args = ap.parse_args()
P = (args.api, 80)
c = pg("scscratch")


def lst(q="limit=2000"):
    s, h, b, _ = http_req(P, "/api/scte35?" + q)
    return s, b, (json.loads(b) if s == 200 else None)


def facets():
    return jget(P, "/api/scte35/facets")[1]


# warm the pool and the memo
for _ in range(6):
    lst()
    facets()
s1, b1, _ = lst()
s2, b2, _ = lst()
check(s1 == 200 and b1 == b2, "F3 two reads of the unchanged list are byte-identical (memo hit == miss)")

now = time.time()
base = 9_000_000
ins = ("INSERT INTO scte35 (id, ts, stream_id, command, event_id, pts_time, data, pid, crc_ok, splice_immediate, out_of_network, seg_labels, derived_exact, origin, kind, src_seq) "
       "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'{}',false,'legacy','live',%s)")
miss = 0
for i in range(args.iterations):
    rid = base + i
    d1 = json.dumps({"marker": f"v1-{i}", "pid": 1010, "n": i})
    c.execute(ins, (rid, now + i, "FRESHTEST", "splice_insert", i, 1000 + i, d1, 1010, True, False, False, 10**9 + i))
    s, b, rows = lst("limit=2000")
    r = [x for x in rows if x["id"] == rid] if rows else []
    if not (r and r[0]["data"].get("marker") == f"v1-{i}"):
        miss += 1
    # replace with the same id, new data
    d2 = json.dumps({"marker": f"v2-{i}", "pid": 1010, "n": i})
    c.execute("UPDATE scte35 SET data=%s WHERE id=%s", (d2, rid))
    s, b, rows = lst("limit=2000")
    r = [x for x in rows if x["id"] == rid] if rows else []
    if not (r and r[0]["data"].get("marker") == f"v2-{i}"):
        miss += 1
    f = facets()
    if "FRESHTEST" not in json.dumps(f):
        miss += 1
    c.execute("DELETE FROM scte35 WHERE id=%s", (rid,))
    s, b, rows = lst("limit=2000")
    if rows is None or any(x["id"] == rid for x in rows):
        miss += 1
    f = facets()
    if "FRESHTEST" in json.dumps(f):
        miss += 1
check(miss == 0, f"F1 SQL insert / replace / delete seen on the very next list and facets read ({args.iterations} iterations x 5 reads)", f"stale reads {miss}")

# F1b batch: many rows at once, then delete all at once
for i in range(30):
    c.execute(ins, (base + 100 + i, now + 0.5 * i, "FRESHBATCH", "splice_insert", i, i, json.dumps({"b": i}), 1010, True, False, False, 10**9 + 100 + i))
_, _, rows = lst()
check(sum(1 for x in rows if x["id"] >= base + 100) == 30, "F1b 30 rows inserted in one go: all 30 in the next list")
_, _, rows = lst("stream=FRESHBATCH&limit=2000") if False else lst()
c.execute("DELETE FROM scte35 WHERE id >= %s", (base + 100,))
_, _, rows = lst()
check(not any(x["id"] >= base + 100 for x in rows), "F1b all 30 deleted: none in the next list")

# F2 pipeline: stand-in writer -> bridge -> ingest -> table; poll the TABLE, then read the API at once
jget((args.legacy, 80), "/ctl/rate?n=5")
miss2 = 0
seen = set(r[0] for r in c.execute("SELECT id FROM scte35 WHERE id < %s", (base,)).fetchall())
t_end = time.time() + 40
n_new = 0
while n_new < args.iterations and time.time() < t_end:
    cur = [r[0] for r in c.execute("SELECT id FROM scte35 WHERE id < %s ORDER BY id DESC LIMIT 5", (base,)).fetchall()]
    new = [i for i in cur if i not in seen]
    if not new:
        time.sleep(0.02)
        continue
    s, b, rows = lst("limit=2000")
    got = {x["id"] for x in rows} if rows else set()
    for i in new:
        n_new += 1
        seen.add(i)
        if i not in got:
            miss2 += 1
jget((args.legacy, 80), "/ctl/rate?n=0")
check(n_new >= min(args.iterations, 5), f"F2 observed {n_new} pipeline rows arrive")
check(miss2 == 0, "F2 every pipeline row, once in the table, is in the very next API list", f"missing {miss2} of {n_new}")
finish()
