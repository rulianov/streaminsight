# DELETE /api/capture on P: in-use refusal (delegated to legacy-core and the ts-analysis checker), success shape, metadata removal. argv: L P G CAPS RUN
L, P, G, CAPS, RUN = sys.argv[1:6]
j = {"Content-Type": "application/json"}
def listing(base):
    for _ in range(4):
        s, doc, h, t = jget(base, "/api/files", timeout=300)
        if doc: return {f["path"]: f for f in doc["files"]}
        print(f"  (list on {base} gave status {s}; retrying)"); time.sleep(3)
    return {}
def delete(base, path): s, d, h, t = jget(base, "/api/capture", method="DELETE", body=json.dumps({"path": path}), headers=j); return s, d
def post(base, path, obj): s, d, h, t = jget(base, path, method="POST", body=json.dumps(obj), headers=j); return s, d
# ---- 1. active recording ----
s, d = post(L, "/api/capture", {"stream_id": "hallmark", "mode": "record", "duration_s": 90, "analyze": False, "meta": {"title": "DelRec", "reference": "DR"}})
check(s == 202 and d and d.get("path"), "recording started on hallmark (202)", (s, d))
rec = d["path"]; print("TRACK " + rec); time.sleep(4)
sl, dl = delete(L, rec); sp, dp = delete(P, rec)
check(sl == sp == 400 and dl == dp and dp == {"error": "stop the active recording before deleting it"}, "DELETE of the file being recorded: 400 'stop the active recording before deleting it' on L and P", (sl, dl, sp, dp))
check(rec in listing(P) and rec in listing(L) and listing(P)[rec]["size"] > 0, "the file is still there (and growing)")
s, d = post(L, "/api/capture/stop", {"stream_id": "hallmark"}); check(s == 200, "recording stopped", (s, d))
time.sleep(3)
fl = listing(P)[rec]; check(fl["meta"] and fl["meta"]["title"] == "DelRec" and fl["meta"]["source"].startswith("Live recording"), "P lists the recording with its title and legacy source text", fl["meta"])
size = fl["size"]
s, d = delete(P, rec)
check(s == 200 and d == {"deleted": True, "path": rec, "bytes": size}, f"DELETE through P after the stop: 200 legacy shape, bytes == size ({size})", (s, d))
check(rec not in listing(P) and rec not in listing(L), "file gone from the P and L lists")
print("DELETED " + rec)
time.sleep(12)
check(rec not in listing(P), "importer does not resurrect the row/file after a further import interval")
# ---- 2. running analysis on legacy-core (the check happens in legacy-core, under its locks) ----
big = f"{CAPS}/si5-big.ts"
s, d = post(L, "/api/analyze", {"path": big})
check(s == 202 and d and d.get("analysis_id"), "analysis of a large capture started on L", (s, d))
aid = d["analysis_id"]; print("TRACKA L %s" % aid)
sl, dl = delete(L, big); sp, dp = delete(P, big)
check(sl == sp == 400 and dl == dp and "analysis to finish" in (dp or {}).get("error", ""), "DELETE during a legacy analysis: same 400 text on L and P", (sl, dl, sp, dp))
t0 = time.time()
while time.time() - t0 < 300:
    s, d, h, t = jget(L, f"/api/analysis/{aid}")
    if d and d.get("status") in ("complete", "failed"): break
    time.sleep(2)
print(f"  legacy analysis finished after {time.time() - t0:.0f} s: {d and d.get('status')}")
# ---- 3. running analysis in ts-analysis (the checker GET /v1/in-use) ----
s, d = post(G, "/api/analyze", {"path": big}); check(s == 202 and d and d.get("analysis_id"), "analysis via the gateway (owned by ts-analysis) started", (s, d))
bid = d["analysis_id"]; print("TRACKA P %s" % bid)
s, d, h, t = jget("http://ts-analysis-api.streaminsight-ingest.svc.cluster.local", "/v1/in-use?path=" + urllib.parse.quote(big))
print(f"  in-use checker answers: {s} {d}")
sp, dp = delete(P, big)
check(sp == 400 and "analysis to finish" in (dp or {}).get("error", ""), "DELETE during a ts-analysis analysis: refused by the in-use checker", (sp, dp))
t0 = time.time()
while time.time() - t0 < 300:
    s, d, h, t = jget(G, f"/api/analysis/{bid}")
    if d and d.get("status") in ("complete", "failed"): break
    time.sleep(2)
print(f"  ts-analysis analysis finished after {time.time() - t0:.0f} s: {d and d.get('status')}")
time.sleep(3)
s, dd = delete(P, big)
check(s == 200 and dd and dd.get("deleted") is True and dd.get("bytes") == 600027568, "after both analyses finished the large capture is deletable through P (200, bytes)", (s, dd))
finish()
