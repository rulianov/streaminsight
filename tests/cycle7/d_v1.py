"""The additive /v1 API (design 4): keyset paging, filters, stats, ack/unack (ids, bulk filter with until), admin resync, purge of native rows, report
xlsx/xls/csv, probe-origin events (dedupe by event id, shadow, poison message). Full suite on the SCRATCH pipeline; --real runs the read-only calls
plus one ack/unack round trip on 3 legacy ids of the real service (restored at the end).
    d_v1.py --p si7s-api --nats nats://si7s-nats:4222 --l si7s-legacy --schema alscratch [--big]
    d_v1.py --real"""
import argparse
import asyncio
import csv
import io
import json
import time
import uuid

from lib7 import L, P, B, bad, check, finish, http_req, jget, ok, pg

ap = argparse.ArgumentParser()
ap.add_argument("--p", default="")
ap.add_argument("--l", default="")
ap.add_argument("--nats", default="")
ap.add_argument("--schema", default="public")
ap.add_argument("--real", action="store_true")
ap.add_argument("--big", action="store_true", help="expects > 65,535 rows in the window (xls limit test)")
args = ap.parse_args()
if args.p:
    P = (args.p, 80)
if args.l:
    L = (args.l, 80)
st, stats = jget(P, "/v1/alarms/stats")
check(st == 200 and {"rows", "legacy_rows", "window_start_ts", "last_seq", "stream_last_seq", "ingest_lag_s", "last_antientropy_at", "mismatched_blocks"} <= set(stats or {}),
      "GET /v1/alarms/stats has the documented keys", str(stats))
wst = stats["window_start_ts"]
U = time.time() - 5
base = f"since={wst}&until={U}"

# ---- read endpoints --------------------------------------------------------------------------------------------------------------
s, full = jget(P, f"/v1/alarms?{base}&limit=10000")
items = full["items"]
check(s == 200 and items and set(items[0]) == {"id", "ts", "stream_id", "priority", "code", "message", "pid", "value", "acknowledged", "origin"},
      f"GET /v1/alarms: {len(items)} items, legacy row shape + origin")
order_ok = all((a["ts"], a["id"]) >= (b["ts"], b["id"]) for a, b in zip(items, items[1:]))
check(order_ok, "order is (ts desc, id desc)")
pages, before, seen = 0, None, []
while True:
    s, pg_ = jget(P, f"/v1/alarms?{base}&limit=37" + (f"&before_id={before}" if before else ""))
    pages += 1
    seen += [r["id"] for r in pg_["items"]]
    before = pg_["next_before_id"]
    if before is None or pages > 5000:
        break
total_rows = len(items) if len(items) < 10000 else None
check(len(seen) == len(set(seen)) and (total_rows is None or seen == [r["id"] for r in items]),
      f"keyset paging with limit 37: {pages} pages, {len(seen)} ids, no duplicates, equal to the one-shot list" if total_rows else f"keyset paging: {pages} pages, no duplicates")
for q_, why in (("limit=-1", "negative limit"), ("limit=x", "limit=x"), ("acknowledged=2", "acknowledged=2"), ("origin=foo", "origin=foo"), ("before_id=x", "before_id=x")):
    check(http_req(P, f"/v1/alarms?{base}&{q_}")[0] == 400, f"400 for {why}")
check(http_req(P, f"/v1/alarms?{base}&limit=0")[2] and json.loads(http_req(P, f"/v1/alarms?{base}&limit=0")[2])["items"] == [], "limit=0 -> empty items")
for ep in ("summary", "timeline"):
    a = http_req(P, f"/api/alarms/{ep}?{base}")
    b = http_req(P, f"/v1/alarms/{ep}?{base}")
    check(a[0] == 200 and a[2] == b[2], f"/v1/alarms/{ep} == /api/alarms/{ep} (legacy shape)")
fa, fb = http_req(P, "/v1/alarms/facets?since=%f" % wst), http_req(P, "/api/alarms/facets?since=%f" % wst)
check(fa[0] == 200 and json.loads(fa[2]).keys() == json.loads(fb[2]).keys(), "/v1/alarms/facets has the legacy keys")
check(jget(P, "/v1/alarms?origin=legacy&limit=5")[1]["items"] != [], "origin=legacy filter")

# ---- ack / unack -------------------------------------------------------------------------------------------------------------------
ids = [r["id"] for r in items[:3]]
before_ack = {r["id"]: r for r in items}
s, r = jget(P, "/v1/alarms/ack", "POST", {"ids": ids, "by": "si7-test"})
check(s == 200 and r == {"acknowledged": 3}, "ack 3 ids -> acknowledged 3", f"{s} {r}")
lst = jget(P, f"/api/alarms/list?{base}&limit=10000")[1]
acked = {x["id"] for x in lst if x["acknowledged"] == 1}
check(acked == set(ids), "acknowledged=1 in /api/alarms/list for exactly those ids", f"{sorted(acked)[:6]}")
check(jget(P, "/v1/alarms/ack", "POST", {"ids": ids})[1] == {"acknowledged": 0}, "ack again is idempotent (0 newly acknowledged)")
check({x["id"] for x in jget(P, f"/v1/alarms?{base}&acknowledged=1&limit=100")[1]["items"]} == set(ids), "acknowledged=1 filter on /v1/alarms")
if not args.real and not args.l:
    pass
if args.l:     # the legacy stand-in is untouched: rows still acknowledged 0
    ll = jget(L, f"/api/alarms/list?{base}&limit=10000")[1]
    check(all(x["acknowledged"] == 0 for x in ll), "legacy stand-in rows still acknowledged 0 (nothing written to legacy)")
check(jget(P, "/v1/alarms/unack", "POST", {"ids": ids})[1] == {"unacknowledged": 3}, "unack 3 ids")
check(all(x["acknowledged"] == 0 for x in jget(P, f"/api/alarms/list?{base}&limit=10000")[1]), "all rows acknowledged 0 again")
for bad_body, why in (({}, "no ids/filter"), ({"ids": [], }, "empty ids"), ({"ids": ["a"]}, "non-int ids"), ({"ids": [1], "filter": {}, "until": 1}, "both ids and filter"),
                      ({"filter": {"stream_id": "x"}}, "filter without until"), ({"filter": {"nope": 1}, "until": 1}, "unknown filter key"), ({"ids": [0]}, "id 0")):
    check(http_req(P, "/v1/alarms/ack", "POST", bad_body)[0] == 400, f"ack rejects {why} (400)")
if not args.real:
    # bulk ack with a filter and `until`: a newer alarm of the same (stream, code) stays unacked
    sid, code = items[len(items) // 2]["stream_id"], items[len(items) // 2]["code"]
    cut = items[len(items) // 2]["ts"] + 0.0005
    pc = pg()
    pc.execute(f"SET search_path TO {args.schema}")
    q1 = "SELECT count(*) FROM alarms WHERE stream_id=%s AND code=%s AND ts >= %s AND ts <= %s"
    n_expect = pc.execute(q1, (sid, code, wst, cut)).fetchone()[0]
    n_newer = pc.execute("SELECT count(*) FROM alarms WHERE stream_id=%s AND code=%s AND ts > %s", (sid, code, cut)).fetchone()[0]
    s, r = jget(P, "/v1/alarms/ack", "POST", {"filter": {"stream_id": sid, "code": code, "since": wst}, "until": cut, "by": "si7-test"})
    check(s == 200 and r == {"acknowledged": n_expect}, f"bulk ack (stream+code, until) acknowledged {n_expect}", f"{s} {r}")
    n_acked = pc.execute("SELECT count(*) FROM alarms WHERE acknowledged=1").fetchone()[0]
    n_acked_late = pc.execute("SELECT count(*) FROM alarms WHERE acknowledged=1 AND (ts > %s OR stream_id <> %s OR code <> %s)", (cut, sid, code)).fetchone()[0]
    check(n_acked == n_expect and n_acked_late == 0, "exactly the rows of that (stream, code) up to `until` are acknowledged (checked in the database)", f"{n_acked} {n_acked_late}")
    check(n_newer > 0, f"{n_newer} newer alarms of the same (stream, code) are NOT acknowledged" if n_acked_late == 0 else "newer alarms were acknowledged")
    s, r = jget(P, "/v1/alarms/unack", "POST", {"filter": {"stream_id": sid, "code": code, "since": wst}, "until": cut})
    check(r == {"unacknowledged": n_expect} and pc.execute("SELECT count(*) FROM alarms WHERE acknowledged=1").fetchone()[0] == 0, "bulk unack restores them", str(r))
    # the acked event reached the stream
    if args.nats:
        import nats
        async def evcount():
            nc = await nats.connect(args.nats)
            si = await nc.jetstream().stream_info("EVENTS", subjects_filter="si.v1.alarm.>")
            await nc.close()
            return si.state.subjects or {}
        subj = asyncio.run(evcount())
        time.sleep(1)
        check(subj.get("si.v1.alarm.acked", 0) >= 3, f"si.v1.alarm.acked messages in the stream ({subj.get('si.v1.alarm.acked', 0)})")
else:
    time.sleep(0.2)

# ---- admin resync -----------------------------------------------------------------------------------------------------------------------
t0 = jget(P, "/v1/alarms/stats")[1].get("last_antientropy_at") or 0
s, r = jget(P, "/v1/admin/resync", "POST", {})
check(s == 202 and r == {"requested": True}, "POST /v1/admin/resync -> 202")
dl = time.time() + 70
t1 = t0
while time.time() < dl and t1 <= t0:
    time.sleep(2)
    t1 = jget(P, "/v1/alarms/stats")[1].get("last_antientropy_at") or 0
check(t1 > t0, f"anti-entropy round ran after the admin resync ({t1 - t0:.0f} s later)")

# ---- report ------------------------------------------------------------------------------------------------------------------------------
n_expect = len(jget(P, f"/v1/alarms?{base}&limit=10000")[1]["items"])
rep = http_req(P, f"/v1/alarms/report?format=csv&{base}&limit=10000")
rows = list(csv.reader(io.StringIO(rep[2].decode())))
cd = rep[1].get("content-disposition", "")
check(rep[0] == 200 and len(rows) - 1 == n_expect and rows[0] == ["time", "priority", "input", "alarm", "pid", "message", "value"], f"csv report: header + {n_expect} rows == /v1/alarms", f"{rep[0]} {len(rows) - 1}")
check(cd.startswith('attachment; filename="streaminsight-alarms-') and cd.endswith('.csv"'), "Content-Disposition attachment filename", cd)
import openpyxl
xr = http_req(P, f"/v1/alarms/report?format=xlsx&{base}&limit=10000")
wb = openpyxl.load_workbook(io.BytesIO(xr[2]), read_only=True)
ws = wb["Alarms"]
nx = sum(1 for _ in ws.iter_rows()) - 1
check(xr[0] == 200 and nx == n_expect and wb.sheetnames == ["Alarms", "Summary"], f"xlsx report: sheets Alarms+Summary, {nx} alarm rows == {n_expect}")
srows = len(jget(P, f"/api/alarms/summary?{base}")[1]["rows"])
check(sum(1 for _ in wb["Summary"].iter_rows()) - 1 == srows, f"xlsx Summary sheet has {srows} rows == /api/alarms/summary")
import xlrd
if n_expect < 65535:
    xs = http_req(P, f"/v1/alarms/report?format=xls&{base}&limit=10000")
    book = xlrd.open_workbook(file_contents=xs[2])
    check(xs[0] == 200 and book.sheet_by_name("Alarms").nrows - 1 == n_expect, f"xls report read back with xlrd: {book.sheet_by_name('Alarms').nrows - 1} rows == {n_expect}")
check(http_req(P, f"/v1/alarms/report?format=pdf&{base}")[0] == 400, "report format=pdf -> 400")
if args.big:
    rr = http_req(P, f"/v1/alarms/report?format=xls&{base}&limit=200000", timeout=120)
    check(rr[0] == 400 and b"too many rows for xls; use xlsx" in rr[2], "xls over 65,535 rows -> 400 'too many rows for xls; use xlsx'", f"{rr[0]} {rr[2][:100]}")
    rx = http_req(P, f"/v1/alarms/report?format=xlsx&{base}&limit=200000", timeout=300)
    wb = openpyxl.load_workbook(io.BytesIO(rx[2]), read_only=True)
    nbig = sum(1 for _ in wb["Alarms"].iter_rows()) - 1
    total = jget(P, "/v1/alarms/stats")[1]["rows"]
    check(rx[0] == 200 and nbig > 65535, f"xlsx report with {nbig} rows (over the xls limit) is readable ({rx[2].__len__() // 1024} KiB, {rx[3]:.1f} s)")

# ---- native (probe-origin) rows, scratch only -----------------------------------------------------------------------------------------------
if not args.real and args.nats:
    import nats

    def env(stream, code, ts, eid=None, shadow=False, pid=None):
        return {"schema": "si.alarm.raised", "v": 1, "id": eid or str(uuid.uuid4()), "ts": ts, "source_id": stream, "producer": "si7-test",
                "data": {"origin": "probe", "priority": 2, "code": code, "message": f"native {code}", "pid": pid, "value": 1.5, "acknowledged": 0, "shadow": shadow,
                         "bridged_at": time.time()}}

    async def publish():
        nc = await nats.connect(args.nats)
        js = nc.jetstream()
        t = wst - 7200
        evs = [env("si7-nat-A", "NATIVE_A", t + i) for i in range(5)] + [env("si7-nat-B", "NATIVE_B", t + 10 + i) for i in range(3)]
        dup_id = str(uuid.uuid4())
        evs += [env("si7-nat-A", "NATIVE_DUP", t + 20, eid=dup_id), env("si7-nat-A", "NATIVE_DUP", t + 20, eid=dup_id), env("si7-nat-A", "NATIVE_SHADOW", t + 30, shadow=True)]
        for e in evs:
            await js.publish("si.v1.alarm.raised", json.dumps(e).encode())      # no Nats-Msg-Id: only the envelope id dedupes
        await js.publish("si.v1.alarm.raised", b"{not json")                      # poison message
        await js.publish("si.v1.alarm.raised", json.dumps({"schema": "wrong", "v": 1, "data": {}}).encode())
        await nc.close()
    m0 = http_req(("si7s-ingest", 80), "/metrics")[2].decode()
    asyncio.run(publish())
    time.sleep(3)
    nat = jget(P, f"/v1/alarms?origin=probe&since={wst - 8000}&until={wst}&limit=100")[1]["items"]
    byc = {}
    for x in nat:
        byc[x["code"]] = byc.get(x["code"], 0) + 1
    check(byc == {"NATIVE_A": 5, "NATIVE_B": 3, "NATIVE_DUP": 1}, f"probe events stored with native ids; duplicate event id stored once; shadow not stored: {byc}")
    check(all(x["id"] >= 1_000_000_000 for x in nat) and all(x["origin"] == "probe" for x in nat), "native ids >= 1,000,000,000, origin probe")
    m1 = http_req(("si7s-ingest", 80), "/metrics")[2].decode()
    rej = lambda m: sum(float(l.split()[-1]) for l in m.splitlines() if l.startswith("alarms_events_rejected_total"))
    check(rej(m1) - rej(m0) >= 2, f"poison messages counted in alarms_events_rejected_total (+{rej(m1) - rej(m0):.0f}) and skipped; ingest still running")
    lc = jget(P, "/v1/alarms/stats")[1]
    check(lc["ingest_lag_s"] is not None and lc["ingest_lag_s"] < 5, "ingest continues after the poison messages")
    rows_before = lc["legacy_rows"]
    s, r = jget(P, "/v1/admin/purge", "POST", {"confirmation": "x", "scope": "all"})
    check(s == 400, "purge without the DELETE confirmation -> 400")
    s, r = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "stream"})
    check(s == 400, "purge scope=stream without stream_id -> 400")
    s, r = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "stream", "stream_id": "si7-nat-A"})
    check(s == 200 and r["deleted"]["alarms"] == 6, f"purge scope=stream si7-nat-A deleted the 6 native rows of that stream: {r}")
    left = jget(P, f"/v1/alarms?origin=probe&since={wst - 8000}&until={wst}&limit=100")[1]["items"]
    check({x["stream_id"] for x in left} == {"si7-nat-B"}, "the other native stream is untouched")
    s, r = jget(P, "/v1/admin/purge", "POST", {"confirmation": "DELETE", "scope": "all"})
    check(s == 200 and r["deleted"]["alarms"] == 3, f"purge scope=all deleted the remaining native rows: {r}")
    check(jget(P, "/v1/alarms/stats")[1]["legacy_rows"] >= rows_before, "legacy rows untouched by purge scope=all")
if args.real:
    c = pg()
    n = c.execute("SELECT count(*) FROM alarms WHERE origin <> 'legacy' OR acknowledged <> 0").fetchone()[0]
    check(n == 0, "real service: no native rows and no acknowledged rows left behind")
finish()
