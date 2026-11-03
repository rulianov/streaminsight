# Small real TS through tus (analyze=true): two PATCHes, offset checks, X-SI-Analysis-Id, analysis completes. argv: P G SRC_PATH NAME
P, G, src, name = sys.argv[1:5]
import base64
b64 = lambda x: base64.b64encode(x.encode()).decode()
TUS = {"Tus-Resumable": "1.0.0"}
s, h, data, t = http_req(P, "/api/capture/download?path=" + urllib.parse.quote(src), timeout=300)
check(s == 200 and len(data) > 100000, f"source TS downloaded from the catalog ({len(data)} bytes)", s)
n = len(data)
s, h, b, t = http_req(P, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": str(n), "Upload-Metadata": f"filename {b64(name)},title {b64('tus small')},reference {b64('TS')},description {b64('d')},analyze {b64('true')}"})
check(s == 201 and h.get("location", "").startswith("/v1/uploads/") and h.get("tus-resumable") == "1.0.0" and "upload-expires" in h, "tus create: 201 Location, Tus-Resumable, Upload-Expires", (s, h))
loc = h["location"]; half = n // 2 + 7
s, h, b, t = http_req(P, loc, "PATCH", data[:half], {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": "0"})
check(s == 204 and h.get("upload-offset") == str(half), f"first PATCH: 204, Upload-Offset {half}", (s, h))
s, h, b, t = http_req(P, loc, "HEAD", None, TUS); check(s == 200 and h.get("upload-offset") == str(half) and h.get("upload-length") == str(n), "HEAD reports the stored offset and length", (s, h))
s, h, b, t = http_req(P, loc, "PATCH", data[half + 1:half + 100], {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": str(half + 1)})
check(s == 409 and h.get("upload-offset") == str(half), "PATCH at a wrong offset: 409 with the real Upload-Offset", (s, h))
s, h, b, t = http_req(P, loc, "PATCH", data[half:], {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": str(half)})
aid = h.get("x-si-analysis-id"); path = h.get("x-si-path")
check(s == 204 and h.get("upload-offset") == str(n) and path and aid, f"final PATCH: 204, X-SI-Path {path}, X-SI-Analysis-Id {aid}", (s, h))
s, d, h, t = jget(P, loc, headers=TUS); check(d and d.get("status") == "complete" and d.get("analysis_id") == int(aid), "GET /v1/uploads/<id>: status complete with analysis_id", d)
s, h, b, t = http_req(P, loc, "PATCH", b"x", {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": str(n)})
check(s in (400, 403, 409, 410), f"PATCH after completion refused ({s})")
s, h2, back, t = http_req(P, "/api/capture/download?path=" + urllib.parse.quote(path)); check(back == data, "stored file equals the source bytes")
s, d, h, t = jget(P, "/api/files"); m = next((f["meta"] for f in d["files"] if f["path"] == path), None)
check(m and m["source"] == "Uploaded file" and m["title"] == "tus small" and m["reference"] == "TS", "metadata from Upload-Metadata, source 'Uploaded file'", m)
print("PATH " + path + " AID " + aid)
t0 = time.time(); st = None
while time.time() - t0 < 300:
    s, d, h, t = jget(G, f"/api/analysis/{aid}")
    st = d and d.get("status")
    if st in ("complete", "failed"): break
    time.sleep(2)
check(st == "complete", f"the analysis started by the upload completes ({st}, {time.time() - t0:.0f} s)")
# tus protocol details
s, h, b, t = http_req(P, "/v1/uploads", "OPTIONS"); check(s == 204 and h.get("tus-version") == "1.0.0" and "creation" in h.get("tus-extension", "") and h.get("tus-max-size") == "53687091200", "OPTIONS: Tus-Version 1.0.0, extensions, Tus-Max-Size 50 GiB", h)
s, h, b, t = http_req(P, "/v1/uploads", "POST", None, {"Upload-Length": "10"}); check(s == 412, "POST without Tus-Resumable: 412", s)
s, h, b, t = http_req(P, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": str(53687091201), "Upload-Metadata": f"filename {b64('x.ts')}"}); check(s == 413, "Upload-Length above 50 GiB: 413", s)
s, h, b, t = http_req(P, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": "10", "Upload-Metadata": f"filename {b64('x.mp4')}"}); check(s == 400 and b"unsupported capture file name" in b, "unsupported file name: 400", (s, b[:80]))
s, h, b, t = http_req(P, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": "0", "Upload-Metadata": f"filename {b64('x.ts')}"}); check(s == 400 and b"invalid upload size" in b, "Upload-Length 0: 400 invalid upload size", (s, b[:80]))
s, h, b, t = http_req(P, "/v1/uploads", "POST", None, {**TUS, "Upload-Defer-Length": "1"}); check(s == 400, "Upload-Defer-Length unsupported: 400", s)
for bad_id in ("x", "..%2fx", "00000000-0000-0000-0000-000000000000"):
    s, h, b, t = http_req(P, "/v1/uploads/" + bad_id, "HEAD", None, TUS); check(s == 404, f"HEAD /v1/uploads/{bad_id}: 404", s)
s, h, b, t = http_req(P, "/v1/uploads/../x", "HEAD", None, TUS); check(s in (404, 400), f"HEAD /v1/uploads/../x: {s}")
# termination
s, h, b, t = http_req(P, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": "1000", "Upload-Metadata": f"filename {b64('si5-term.ts')}"}); loc2 = h["location"]
s, h, b, t = http_req(P, loc2, "DELETE", None, TUS); check(s == 204, "DELETE (termination): 204", s)
s, h, b, t = http_req(P, loc2, "HEAD", None, TUS); check(s in (404, 410), f"HEAD after termination: {s}")
finish()
