# L vs P endpoint parity from inside the cluster. argv: LSVC PSVC UPLOAD_DIR CAPTURE_DIR RUN
L, P, UP, CAPS, RUN = sys.argv[1:6]
times = []
def both(method, path, body=None, headers=None, expect_served=True):
    a = http_req(L, path, method, body, headers); b = http_req(P, path, method, body, headers)
    times.append((method + " " + path.split("?")[0], a[3], b[3]))
    return a, b
def same(label, method, path, body=None, headers=None, ignore_body=False, served=True, hdrs=("content-type", "cache-control", "content-length", "content-range", "accept-ranges", "content-disposition")):
    a, b = both(method, path, body, headers)
    probs = []
    if a[0] == 0 and b[0] == 0:
        ok(f"{label}: both drop the connection (same on L and P)"); return a, b
    if a[0] != b[0]: probs.append(f"status L {a[0]} P {b[0]}")
    elif not ignore_body and a[2] != b[2]: probs.append("body differs")
    for h in hdrs:
        if a[1].get(h) != b[1].get(h): probs.append(f"header {h}: L={a[1].get(h)!r} P={b[1].get(h)!r}")
    if served and b[1].get("x-served-by") != "media-catalog": probs.append("P lacks X-Served-By: media-catalog")
    if a[1].get("x-served-by"): probs.append("L has X-Served-By")
    check(not probs, f"{label}: {a[0]} equal ({len(b[2])} bytes)" if not probs else f"{label}", "; ".join(probs) + f" L={a[2][:120]!r} P={b[2][:120]!r}")
    return a, b
q = urllib.parse.quote
def cap(n): return f"{CAPS}/{n}"
def up(n): return f"{UP}/{n}"
# ---- list ----
def lists_equal():
    a = jget(L, "/api/files")[1]; b = jget(P, "/api/files")[1]
    a["files"] = [f for f in a["files"] if f["name"] != f"si5-{RUN}-out.ts"]
    return a == b
t0 = time.time()
while not lists_equal() and time.time() - t0 < 30: time.sleep(1)
print(f"  lists converged after {time.time() - t0:.0f} s (import interval 10 s)")
a, b = both("GET", "/api/files")
fa, fb = json.loads(a[2]), json.loads(b[2])
dang = [f for f in fa["files"] if f["name"] == f"si5-{RUN}-out.ts"]
fa["files"] = [f for f in fa["files"] if f["name"] != f"si5-{RUN}-out.ts"]
check(a[0] == b[0] == 200 and json.dumps(fa, separators=(",", ":")) == json.dumps(fb, separators=(",", ":")) and a[1].get("cache-control") == b[1].get("cache-control") == "no-store" and b[1].get("x-served-by") == "media-catalog",
      f"GET /api/files equal, incl. meta ({len(fb['files'])} files)", f"L {len(fa['files'])} P {len(fb['files'])}")
check(len(dang) == 1 and not any(f["name"] == f"si5-{RUN}-out.ts" for f in fb["files"]),
      "KNOWN DIFFERENCE (by design): a symlink into legacy-core-data/config is listed by legacy-core only; the catalog does not mount legacy-core-data, the link dangles there")
print(f"  roots {fa['roots']}; with meta: {sum(1 for f in fb['files'] if f['meta'])}")
same("HEAD /api/files", "HEAD", "/api/files", hdrs=("content-type", "cache-control"))
# ---- metadata errors (state-free) ----
j = {"Content-Type": "application/json"}
c1 = cap(f"si5-{RUN}-c1.ts")
for label, body in [("title 121 chars", {"path": c1, "title": "x" * 121}), ("reference 65 chars", {"path": c1, "reference": "x" * 65}),
                    ("description 2001 chars", {"path": c1, "description": "x" * 2001}), ("title not text", {"path": c1, "title": 5}),
                    ("missing path", {"title": "a"}), ("path outside roots", {"path": "/etc/hostname", "title": "a"}),
                    ("nonexistent file", {"path": cap("si5-nope.ts"), "title": "a"}), ("empty path", {"path": ""}), ("relative path", {"path": "captures/x.ts"})]:
    same(f"POST /api/capture/meta {label}", "POST", "/api/capture/meta", json.dumps(body), j)
same("POST /api/capture/meta invalid JSON", "POST", "/api/capture/meta", "{not json", j)
same("POST /api/capture/meta body > 1 MiB", "POST", "/api/capture/meta", "x" * (1 << 20 | 1), j)
same("POST /api/capture/meta on a symlink to outside", "POST", "/api/capture/meta", json.dumps({"path": cap(f"si5-{RUN}-out.ts"), "title": "a"}), j)
# ---- traversal and validation (download + delete) ----
paths = [("captures/../config/config.json", f"{CAPS}/../config/config.json"), ("%2e%2e encoded", f"{CAPS}/%2e%2e/config/config.json"),
         ("streamscope.db", "/var/lib/streamscope/streamscope.db"), ("symlink outside roots (config.json)", cap(f"si5-{RUN}-out.ts")), ("symlink outside roots (pq/ file)", cap(f"si5-{RUN}-out2.ts")), ("relative path", f"captures/si5-{RUN}-c1.ts"),
         ("empty path", ""), ("nonexistent", cap("si5-nope.ts")), ("notes.txt", cap(f"si5-{RUN}-notes.txt")), ("directory", CAPS), ("etc hostname", "/etc/hostname")]
for lbl, p in paths:
    same(f"GET download ?path={lbl}", "GET", "/api/capture/download?path=" + q(p, safe="/%") if "%2e" in lbl else "/api/capture/download?path=" + q(p, safe=""))
same("GET download without path", "GET", "/api/capture/download")
same("GET download format=foo", "GET", "/api/capture/download?path=" + q(c1) + "&format=foo")
same("GET download format=pcap without a pcap", "GET", "/api/capture/download?path=" + q(cap(f"si5-{RUN}-c2.ts")) + "&format=pcap")
for lbl, p in [("symlink inside captures", cap(f"si5-{RUN}-link.ts")), ("nested sub/n.ts", cap(f"sub/si5-{RUN}-n.ts")), ("an upload", up(f"si5-{RUN}-u1.ts")),
               ("notes.txt", cap(f"si5-{RUN}-notes.txt")), ("outside roots", "/etc/hostname"), ("nonexistent", cap("si5-nope.ts")), ("symlink outside", cap(f"si5-{RUN}-out.ts")),
               ("empty", ""), ("traversal", f"{CAPS}/../config/config.json"), ("a directory", CAPS)]:
    same(f"DELETE /api/capture {lbl}", "DELETE", "/api/capture", json.dumps({"path": p}), j)
same("DELETE /api/capture invalid JSON", "DELETE", "/api/capture", "{x", j)
same("DELETE /api/capture {} ", "DELETE", "/api/capture", "{}", j)
# ---- downloads and Range ----
size = 5000 * 188
dl = "/api/capture/download?path=" + q(c1)
same("download full", "GET", dl)
for r in ["bytes=0-99", "bytes=100-", "bytes=-100", f"bytes={size}-", f"bytes={size - 1}-", "bytes=0-0", f"bytes=5-{size + 100}", "bytes=abc", "bytes=-", "bytes=9-3"]:
    same(f"download Range {r}", "GET", dl, headers={"Range": r})
same("download HEAD", "HEAD", dl)
same("download pcap (sibling present)", "GET", "/api/capture/download?path=" + q(c1) + "&format=pcap")
same("download pcap Range", "GET", "/api/capture/download?path=" + q(c1) + "&format=pcap", headers={"Range": "bytes=10-19"})
same("download upper-case x.TS", "GET", "/api/capture/download?path=" + q(cap(f"si5-{RUN}-x.TS")))
same("download via symlink inside captures", "GET", "/api/capture/download?path=" + q(cap(f"si5-{RUN}-link.ts")))
same("download unicode/space name", "GET", "/api/capture/download?path=" + q(cap(f"si5-{RUN} é ü.ts")))
# ---- upload (error paths and success; same names on both sides, so the file ends up identical) ----
body = bytes([0x47, 0x01, 0x00, 0x10]) + bytes(184)
body = body * 40
import re
def upl(label, hdrs, data=body, ignore_body=True):
    a, b = both("POST", "/api/upload", data, hdrs)
    strip = lambda x: re.sub(rb',"analysis_id":\d+', b',"analysis_id":N', x)
    probs = []
    if a[0] != b[0]: probs.append(f"status L {a[0]} P {b[0]}")
    elif strip(a[2]) != strip(b[2]): probs.append("body differs")
    for h in ("content-type", "cache-control"):
        if a[1].get(h) != b[1].get(h): probs.append(f"header {h}")
    if b[1].get("x-served-by") != "media-catalog": probs.append("P lacks X-Served-By")
    check(not probs, f"{label}: {a[0]} equal (analysis_id aside)", "; ".join(probs) + f" L={a[2][:100]!r} P={b[2][:100]!r}")
    return a, b
a, b = upl("upload ok with metadata", {"X-Filename": f"si5-{RUN}-par.ts", "X-Capture-Title": "Par%20title", "X-Capture-Reference": "R1", "X-Capture-Description": "d%C3%A9j%C3%A0"})
ja, jb = json.loads(a[2]), json.loads(b[2])
check(ja["path"] == jb["path"] and isinstance(ja.get("analysis_id"), int) and isinstance(jb.get("analysis_id"), int), "upload ok: same path, analysis_id set on both", (ja, jb))
upl("upload traversal name ../../x", {"X-Filename": f"../../si5-{RUN}-trav.ts"})
upl("upload hidden name", {"X-Filename": ".h.ts"})
upl("upload a.mp4 (unsupported)", {"X-Filename": "a.mp4"})
upl("upload empty X-Filename", {"X-Filename": ""})
upl("upload title 121 chars", {"X-Filename": f"si5-{RUN}-par.ts", "X-Capture-Title": "x" * 121})
upl("upload Content-Length 0", {"X-Filename": f"si5-{RUN}-par.ts"}, data=b"")
upl("upload no X-Filename (capture.ts)", {}, ignore_body=False)
# header-only oversize: no body is sent
for base, nm in ((L, "L"), (P, "P")):
    h, p, _ = split(base); c = http.client.HTTPConnection(h, p, timeout=20)
    c.putrequest("POST", "/api/upload"); c.putheader("X-Filename", f"si5-{RUN}-big.ts"); c.putheader("Content-Length", "53687091201"); c.endheaders()
    r = c.getresponse(); globals()["big" + nm] = (r.status, r.read()); c.close()
check(bigL == bigP and bigL[0] == 400 and b"invalid upload size" in bigL[1], "upload Content-Length 50 GiB+1 header only: 400 invalid upload size on L and P", (bigL, bigP))
# ---- unknown paths inside the routed set ----
same("POST unknown under /api/files", "POST", "/api/files", "{}", j, ignore_body=True)
# ---- timing summary (informational) ----
agg = {}
for k, a_, b_ in times: agg.setdefault(k, []).append((a_, b_))
print("  timing (median seconds, L vs P):")
for k, v in agg.items(): print(f"    {k:42s} L {pctl([x[0] for x in v], .5):.3f}  P {pctl([x[1] for x in v], .5):.3f}  n={len(v)}")
finish()
