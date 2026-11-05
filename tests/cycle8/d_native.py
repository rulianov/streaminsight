"""Native rows (10.3 second bullet / 10.6 native): for every ts-analysis analysis whose events are still in EVENTS, P's rows for analysis_id equal result.scte35.
    d_native.py reports                      all completed analyses with scte35 events (GET only on ts-analysis)
    d_native.py one <analysis_id> <timeout>  wait for one analysis to finish and compare (seconds from analysis.done to the last row visible in P)
    d_native.py run <path> <timeout>         POST /api/analyze on ts-analysis (one new analysis, nothing deleted), then as `one`"""
import json
import sys
import time

from lib8 import P, TA, bad, check, finish, http_req, jget, ok

import os
import psycopg


def rows_for(aid, rep=None):
    """Rows of the analysis. analysis_id alone is ambiguous: ts-analysis restarts its ids at 1,000,000 whenever its table is empty at migrate time (FINDING-1), so rows of an OLDER, deleted
    analysis can carry the same analysis_id. The report narrows the match: same file name (stream_id) and event ts not before the analysis start."""
    c = psycopg.connect(os.environ["SC_DB_URL"], autocommit=True)
    if rep is None:
        return c.execute("SELECT data, stream_id, event_uuid, id FROM scte35 WHERE analysis_id = %s ORDER BY id", (aid,)).fetchall()
    return c.execute("SELECT data, stream_id, event_uuid, id FROM scte35 WHERE analysis_id = %s AND stream_id = %s AND ts >= %s ORDER BY id",
                     (aid, "file:" + os.path.basename(rep["path"]), rep["ts"] - 1)).fetchall()


def compare(aid, rep):
    ev = (rep.get("result") or {}).get("scte35") or []
    rows = rows_for(aid, rep)
    if not ev and not rows:
        return None
    # row order is id order = ingest order = Nats-Msg-Id index order for one analysis
    same_count = len(rows) == len(ev)
    texts = sorted(r[0] for r in rows)
    want = sorted(json.dumps(e) for e in ev)
    return same_count, texts == want, len(ev), len(rows)


if sys.argv[1] == "reports":
    s, lst = jget(TA, "/api/analyses")
    check(s == 200 and isinstance(lst, list), f"GET /api/analyses via the Service ({len(lst or [])} analyses)")
    ids = [a["id"] for a in lst or [] if a["id"] >= 1_000_000 and a.get("status") == "complete"]
    tested = bad_n = 0
    for aid in ids:
        s, rep = jget(TA, f"/api/analysis/{aid}")
        if s != 200 or not rep:
            continue
        r = compare(aid, rep)
        if r is None:
            continue
        tested += 1
        if not (r[0] and r[1]):
            bad_n += 1
            print(f"info: analysis {aid}: events in report {r[2]}, rows in P {r[3]}, data texts equal {r[1]}")
    if tested == 0:
        print("info: NOT TESTED: no existing completed analysis has SCTE-35 events (the cycle 6 test analyses were deleted; the id-reuse rows in P belong to them, FINDING-1)")
    check(bad_n == 0, f"every compared analysis: row count and data equal result.scte35 ({tested - bad_n}/{tested}); mismatches may be analyses older than the EVENTS retention or the two skipped bad messages", f"{bad_n} differ")
    finish()
elif sys.argv[1] in ("one", "run"):
    if sys.argv[1] == "run":                 # run <path> <timeout>: POST /api/analyze (creates one analysis; deletes nothing), then as `one`
        st, resp = jget(TA, "/api/analyze", "POST", {"path": sys.argv[2]})
        check(st in (200, 201, 202) and resp and "analysis_id" in resp, f"POST /api/analyze {sys.argv[2]} -> {st}", str(resp))
        sys.argv[2] = str((resp or {}).get("analysis_id", 0))
    aid, tmo = int(sys.argv[2]), float(sys.argv[3])
    t0 = time.time()
    done_at = None
    while time.time() - t0 < tmo:
        s, rep = jget(TA, f"/api/analysis/{aid}")
        if s == 200 and rep and rep.get("status") in ("complete", "failed"):
            done_at = time.time()
            break
        time.sleep(0.5)
    check(done_at is not None, f"analysis {aid} finished", str(rep and rep.get("status")))
    if done_at:
        exp = len((rep.get("result") or {}).get("scte35") or [])
        seen = None
        while time.time() - done_at < 15:
            if len(rows_for(aid, rep)) >= exp:
                seen = time.time() - done_at
                break
            time.sleep(0.25)
        if exp == 0:
            check(len(rows_for(aid, rep)) == 0, f"analysis {aid} has no SCTE-35 events (the clip has no cues): no rows in P, nothing published")
            print("info: no cue-bearing clip available without writing to legacy-core's volume; native end-to-end latency is covered on the scratch pipeline (d_dedupe.py) and by `reports`")
        else:
            check(seen is not None and seen <= 5, f"all {exp} events visible in P within 5 s of completion ({seen if seen is None else round(seen, 2)} s)")
            r = compare(aid, rep)
            check(r and r[0] and r[1], f"rows for analysis_id {aid} equal result.scte35 (count and data text)", str(r))
    finish()
