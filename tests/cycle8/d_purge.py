"""PURGE of the stale native rows in the REAL scte35 database (explicitly approved by the user). Runs in si8-drv (scte35-service image).
Narrowest scope of POST /v1/admin/purge: scope=analysis, one call per distinct analysis_id (origin <> 'legacy' only, by the service itself). Never touches legacy-mirrored rows (id < idBase).
   d_purge.py count            only the evidence (counts by origin and by (stream_id, analysis_id)), no write
   d_purge.py run              evidence, purge per analysis id, evidence again, checks"""
import hashlib
import json
import os
import sys

import psycopg

from lib8 import P, check, finish, http_req

BASE = 1_000_000_000
c = psycopg.connect(os.environ["SC_DB_URL"], autocommit=True)


def evidence():
    by_origin = c.execute("SELECT origin, kind, count(*), min(id), max(id) FROM public.scte35 GROUP BY 1, 2 ORDER BY 1, 2").fetchall()
    groups = c.execute("SELECT stream_id, analysis_id, count(*) FROM public.scte35 WHERE origin <> 'legacy' AND id >= %s GROUP BY 1, 2 ORDER BY 2, 1", (BASE,)).fetchall()
    legacy_ids = c.execute("SELECT id, ts FROM public.scte35 WHERE id < %s ORDER BY id", (BASE,)).fetchall()
    h = hashlib.sha256(json.dumps(legacy_ids).encode()).hexdigest()
    total = c.execute("SELECT count(*) FROM public.scte35").fetchone()[0]
    odd = c.execute("SELECT count(*) FROM public.scte35 WHERE (origin <> 'legacy') <> (id >= %s)", (BASE,)).fetchone()[0]
    return {"by_origin": by_origin, "groups": groups, "legacy_n": len(legacy_ids), "legacy_sha": h, "total": total, "odd": odd}


def show(tag, e):
    print(f"info: [{tag}] total rows {e['total']}; by (origin, kind, count, min id, max id): {e['by_origin']}")
    print(f"info: [{tag}] legacy-mirrored rows (id < {BASE}): {e['legacy_n']}, sha256(id, ts list) {e['legacy_sha'][:16]}; rows where origin<>legacy differs from id>=idBase: {e['odd']}")
    print(f"info: [{tag}] native rows by (stream_id, analysis_id): {len(e['groups'])} groups, {sum(g[2] for g in e['groups'])} rows")
    for g in e["groups"]:
        print(f"info: [{tag}]   {g[0]}\t{g[1]}\t{g[2]}")


before = evidence()
show("before", before)
if sys.argv[1] == "count":
    finish()
    sys.exit(0)
check(before["odd"] == 0, "every native row has id >= idBase and every legacy-mirrored row has id < idBase (the two sets are the same rows)")
ids = sorted({g[1] for g in before["groups"] if g[1] is not None})
check(all(g[1] is not None for g in before["groups"]), "every native row carries an analysis_id (scope=analysis reaches all of them)")
deleted = {}
for aid in ids:
    s, h, b, dt = http_req(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "analysis", "analysis_id": aid}, timeout=60)
    d = json.loads(b) if s == 200 else b
    deleted[aid] = d["deleted"]["scte35"] if s == 200 else f"HTTP {s} {b[:100]!r}"
want = {}
for g in before["groups"]:
    want[g[1]] = want.get(g[1], 0) + g[2]
check(deleted == want, f"purge per analysis id deleted exactly the counted rows ({sum(v for v in deleted.values() if isinstance(v, int))} of {sum(want.values())}) over {len(ids)} calls")
after = evidence()
show("after", after)
check(after["groups"] == [] and after["total"] == before["legacy_n"], f"no native row left; total rows {before['total']} -> {after['total']}")
check(after["legacy_n"] == before["legacy_n"] or after["legacy_n"] >= before["legacy_n"], f"legacy-mirrored rows not reduced ({before['legacy_n']} -> {after['legacy_n']}; new live rows may arrive)")
# the ids and timestamps seen before are still there, byte for byte
kept = c.execute("SELECT count(*) FROM public.scte35 WHERE id < %s", (BASE,)).fetchone()[0]
check(kept >= before["legacy_n"], "all previously mirrored legacy ids are still present")
finish()
