# Metadata bridge (write-through L<-P, import L->P, on-demand import) and route ownership through the gateway. argv: L P G CAPS RUN
L, P, G, CAPS, RUN = sys.argv[1:6]
j = {"Content-Type": "application/json"}
def meta_of(base, path):
    d = jget(base, "/api/files")[1]
    return next((f["meta"] for f in d["files"] if f["path"] == path), "MISSING")
def wait_for(fn, t=30):
    t0 = time.time()
    while time.time() - t0 < t:
        v = fn()
        if v: return time.time() - t0
        time.sleep(0.25)
    return None
c3 = f"{CAPS}/si5-{RUN}-c3.ts"
# 1. written through P -> visible on L within 5 s, equal except updated (and source)
s, d, h, t = jget(P, "/api/capture/meta", method="POST", body=json.dumps({"path": c3, "title": "via-P", "reference": "RP", "description": "dP"}), headers=j)
check(s == 200 and d and d["title"] == "via-P" and set(d) == {"path", "title", "reference", "description", "source", "created", "updated"}, "POST /api/capture/meta on P returns the legacy row shape", (s, d))
dt = wait_for(lambda: (meta_of(L, c3) or {}).get("title") == "via-P" if isinstance(meta_of(L, c3), dict) else False, 8)
check(dt is not None and dt <= 5, f"write-through: P write visible in L within 5 s ({dt and round(dt, 2)} s)")
ml, mp = meta_of(L, c3), meta_of(P, c3)
check(isinstance(ml, dict) and all(ml[k] == mp[k] for k in ("path", "title", "reference", "description", "source")), "L and P rows equal except created/updated", (ml, mp))
# 2. written on L -> visible on P within 10 s (+ jitter)
s, d, h, t = jget(L, "/api/capture/meta", method="POST", body=json.dumps({"path": c3, "title": "via-L", "reference": "RL", "description": "dL"}), headers=j)
dt = wait_for(lambda: isinstance(meta_of(P, c3), dict) and meta_of(P, c3)["title"] == "via-L", 15)
check(dt is not None and dt <= 11, f"import: L write visible in P within one interval ({dt and round(dt, 1)} s)")
# 3. no write loop: updated stays put after another interval
u1 = meta_of(P, c3)["updated"]; ul = meta_of(L, c3)["updated"]; time.sleep(22)
check(meta_of(P, c3)["updated"] == u1 and meta_of(L, c3)["updated"] == ul, "no write loop between importer and write-through (updated unchanged over 22 s)")
# 4. source of uploads: P keeps "Uploaded file" (known gap on L)
up = f"/var/lib/streamscope/uploads/si5-{RUN}-par.ts"
mp = meta_of(P, up); ml = meta_of(L, up)
print(f"  upload meta P={mp and mp.get('source')!r} L={ml and ml.get('source')!r}")
check(isinstance(mp, dict) and mp["source"] == "Uploaded file", "P lists uploads with source 'Uploaded file'")
# 5. route ownership through the gateway (traefik Service)
def hdr(method, path, body=None, headers=None, base=G):
    s, h, b, t = http_req(base, path, method, body, headers); return s, h.get("x-served-by", ""), b
for lbl, m, pth, body in [("GET /api/files", "GET", "/api/files", None), ("GET /api/capture/download", "GET", f"/api/capture/download?path={q}", None) if False else ("GET /api/capture/download", "GET", "/api/capture/download?path=x", None),
                          ("POST /api/capture/meta", "POST", "/api/capture/meta", "{}"), ("POST /api/upload", "POST", "/api/upload", ""), ("DELETE /api/capture", "DELETE", "/api/capture", "{}"),
                          ("GET /v1/files", "GET", "/v1/files", None), ("GET /v1/uploads/x (tus)", "HEAD", "/v1/uploads/x", None), ("OPTIONS /v1/uploads", "OPTIONS", "/v1/uploads", None)]:
    s, sb, b = hdr(m, pth, body, {"Tus-Resumable": "1.0.0"} if "uploads" in pth else (j if body is not None else None))
    check(sb == "media-catalog", f"gateway: {lbl} -> X-Served-By media-catalog (status {s})", (s, sb, b[:80]))
for lbl, m, pth, body, who in [("POST /api/capture (no stream)", "POST", "/api/capture", "{}", ""), ("POST /api/capture/stop", "POST", "/api/capture/stop", '{"stream_id":"nope"}', ""),
                          ("POST /api/capture/trigger", "POST", "/api/capture/trigger", '{"stream_id":"nope"}', ""), ("GET /v1/filesX (segment match)", "GET", "/v1/filesX", None, ""),
                          ("GET /api/capture", "GET", "/api/capture", None, ""), ("PUT /api/capture", "PUT", "/api/capture", "{}", ""), ("GET /api/status", "GET", "/api/status", None, ""),
                          ("GET /v1/other", "GET", "/v1/other", None, "")]:
    s, sb, b = hdr(m, pth, body, j if body else None)
    check(sb != "media-catalog", f"gateway: {lbl} stays with legacy-core/other (status {s}, X-Served-By '{sb}')", (s, sb, b[:80]))
s, sb, b = hdr("POST", "/api/capture", "{}", j); sl = http_req(L, "/api/capture", "POST", "{}", j)
check((s, b) == (sl[0], sl[2]), "POST /api/capture {} through the gateway equals legacy-core's answer", (s, b[:80], sl[0], sl[2][:80]))
for lbl, pth, who in [("/api/media/info", "/api/media/info?path=x", "media-inspector"), ("/api/media/jobs/x", "/api/media/jobs/x", "media-batch"), ("/api/pq/jobs", "/api/pq/jobs", "pq"), ("/api/analyses", "/api/analyses", "ts-analysis")]:
    s, sb, b = hdr("GET", pth); check(sb != "media-catalog", f"gateway: {lbl} keeps its owner ('{sb}' status {s})")
# 6. a real buffer capture through the GATEWAY (POST /api/capture reaches legacy-core) with a title; the catalog lists it with the title on the first request
t0 = time.time()
s, sb, b = hdr("POST", "/api/capture", json.dumps({"stream_id": "hallmark", "analyze": False, "meta": {"title": "Real capture", "reference": "RC"}}), j)
try: cj = json.loads(b)
except Exception: cj = {}
check(s == 201 and sb == "" and cj.get("path"), f"real buffer capture via the gateway reaches legacy-core (201, {cj.get('path')}, {time.time() - t0:.1f} s)", (s, sb, b[:200]))
if cj.get("path"):
    print("TRACK " + cj["path"])
    m = meta_of(P, cj["path"])
    check(isinstance(m, dict) and m.get("title") == "Real capture", "catalog lists a fresh titled capture WITH its title on the first request (on-demand import)", m)
    s2, d2, h2, t2 = jget(P, "/api/files")
    f = next((x for x in d2["files"] if x["path"] == cj["path"]), None)
    check(f is not None and f["deletable"] is True and f["size"] > 0, f"capture listed: size {f and f['size']}, deletable")
    s, h, body, t = http_req(G, "/api/capture/download?path=" + urllib.parse.quote(cj["path"]), headers={"Range": "bytes=0-187"})
    check(s == 206 and len(body) == 188 and body[0] == 0x47 and h.get("x-served-by") == "media-catalog", "range download of the capture via the gateway: 206, TS sync byte", (s, h))
finish()
