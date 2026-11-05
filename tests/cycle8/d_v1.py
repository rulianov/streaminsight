"""/v1/scte35 API (design 7) on the REAL service via the cluster Service (GET + POST /v1/admin/resync only): shape, strict validation, keyset pagination, facets window, stats, X-Served-By, no DB leak in errors.
    d_v1.py [--p host]"""
import json
import sys
import time
import urllib.parse as up

from lib8 import P, check, finish, http_req, jget

if len(sys.argv) > 2 and sys.argv[1] == "--p":
    P = (sys.argv[2], 80)
q = lambda **kw: up.urlencode({k: v for k, v in kw.items() if v is not None})
s0, st = jget(P, "/v1/scte35/stats")
check(s0 == 200 and set(st) >= {"rows", "legacy_rows", "native_rows", "window_start_ts", "last_seq", "stream_last_seq", "ingest_lag_s", "last_antientropy_at", "mismatched_blocks", "native_gap_messages"},
      "GET /v1/scte35/stats has the documented keys", str(st)[:200])
check(st["rows"] == st["legacy_rows"] + st["native_rows"], f"rows = legacy_rows + native_rows ({st['rows']})")
s, h, b, _ = http_req(P, "/v1/scte35/stats")
check(h.get("x-served-by") == "scte35-service", f"X-Served-By: scte35-service on /v1 ({h.get('x-served-by')})")
s, h, b, _ = http_req(P, "/api/scte35?limit=1")
check(h.get("x-served-by") == "scte35-service" and h.get("cache-control") == "no-store" and h.get("content-type", "").startswith("application/json"), "legacy endpoint: X-Served-By, Cache-Control no-store, JSON")
# pagination with a keyset cursor over the whole table (closed enough: compare against stats taken before/after)
items, cur, pages = [], None, 0
while True:
    s, d = jget(P, "/v1/scte35/events?" + q(limit=1000, before=cur))
    if s != 200:
        check(False, f"/v1/scte35/events page {pages + 1} -> {s}")
        break
    pages += 1
    items += d["items"]
    cur = d["next"]
    if not cur:
        break
s1, st1 = jget(P, "/v1/scte35/stats")
keys = [(-x["ts"], x["id"]) for x in items]
check(keys == sorted(keys), f"{len(items)} items over {pages} pages arrive in (ts DESC, id ASC) order")
check(len({x["id"] for x in items}) == len(items), "no id appears twice across pages")
check(st["rows"] <= len(items) <= st1["rows"], f"all rows paged ({len(items)} between stats {st['rows']} and {st1['rows']})")
check(set(items[0]) >= {"id", "ts", "stream_id", "command", "event_id", "pts_time", "data", "origin", "kind", "analysis_id"}, "item keys = legacy row shape + origin, kind, analysis_id")
nat = [x for x in items if x["origin"] == "analysis"]
check(all(x["id"] >= 10**9 and x["analysis_id"] is not None for x in nat) and all(x["id"] < 10**9 for x in items if x["origin"] == "legacy"), "native ids >= 1e9 with analysis_id; legacy ids < 1e9")
s, d = jget(P, "/v1/scte35/events?" + q(origin="analysis", limit=10000))
check(s == 200 and abs(len(d["items"]) - st["native_rows"]) <= 20, f"origin=analysis rows ({len(d['items'])}) ~ native_rows ({st['native_rows']})")
s, d = jget(P, "/v1/scte35/events?" + q(kind="file", limit=5))
check(s == 200 and all(x["kind"] == "file" for x in d["items"]), "kind=file filter")
# single event
x = items[len(items) // 2]
s, d = jget(P, f"/v1/scte35/events/{x['id']}")
check(s == 200 and d["id"] == x["id"] and d["data"] == x["data"], f"GET /v1/scte35/events/{x['id']} equals the paged item")
s, d = jget(P, "/v1/scte35/events/999999999999")
check(s == 404 and d == {"error": "not found"}, "unknown id -> 404 {error}")
s, d = jget(P, "/v1/scte35/events/abc")
check(s == 400, "non-integer id -> 400")
# strict validation: every legacy quirk is a 400 on /v1
for bad_q in ("limit=0", "limit=10001", "limit=abc", "since=x", "until=x", "since=nan", "event_id=x", "pid=x", "immediate=x", "before=garbage", "out_of_network=maybe"):
    s, h, b, _ = http_req(P, "/v1/scte35/events?" + bad_q)
    check(s == 400 and b"Traceback" not in b and b"psycopg" not in b, f"/v1/scte35/events?{bad_q} -> 400 {b[:70]!r}")
s, d = jget(P, "/v1/scte35/events?" + q(pid=1010, limit=3))
check(s == 200 and all(x["data"].get("pid") == 1010 for x in d["items"]), "pid filter pushed into SQL")
s, d = jget(P, "/v1/scte35/events?" + q(command="splice_insert", limit=3))
check(s == 200 and all(x["command"] == "splice_insert" for x in d["items"]), "command filter")
# windowed facets: legacy shape
now = time.time()
s, d = jget(P, "/v1/scte35/facets?" + q(since=now - 7 * 86400, until=now))
check(s == 200 and set(d) == {"streams", "commands", "pids", "segmentation_types"}, "GET /v1/scte35/facets has the legacy shape")
s, d2 = jget(P, "/v1/scte35/facets?" + q(since=now + 3600, until=now + 7200))
check(s == 200 and d2["streams"] == [] and d2["commands"] == [], "facets over an empty window are empty")
s, h, b, _ = http_req(P, "/v1/scte35/facets?since=x")
check(s == 400, "facets since=x -> 400")
# unknown /v1 path, unsupported method
s, d = jget(P, "/v1/scte35/nothing")
check(s == 404 and d == {"error": "not found"}, "unknown /v1 path -> 404 JSON")
s, h, b, _ = http_req(P, "/v1/scte35/events", "DELETE")
check(s in (404, 405), f"DELETE /v1/scte35/events is not an action ({s})")
# admin resync (POST on the REAL service: sets the flag; harmless)
a0 = st["last_antientropy_at"]
t0 = time.time()
s, d = jget(P, "/v1/admin/resync", "POST", {})
check(s in (200, 202), f"POST /v1/admin/resync -> {s} {d}")
dt = None
while time.time() - t0 < 90:
    time.sleep(0.5)
    a1 = jget(P, "/v1/scte35/stats")[1]["last_antientropy_at"]
    if a1 and a1 > a0:
        dt = time.time() - t0
        break
check(dt is not None and (dt <= 15 or (t0 - a0) > 40), f"resync runs the anti-entropy round at once ({dt if dt is None else round(dt, 1)} s; periodic round was due in {60 - (t0 - a0):.0f} s)")
s, d = jget(P, "/v1/admin/resync", "GET")
check(s in (404, 405), f"GET /v1/admin/resync is not an action ({s})")
s, h, b, _ = http_req(P, "/metrics")
txt = b.decode()
check(s == 200 and "scte35_" in txt and "postgresql://" not in txt and "password" not in txt.lower(), "GET /metrics: scte35_ metrics, no connection string / password")
finish()
