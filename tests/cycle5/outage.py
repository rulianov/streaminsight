# Dependency outages on a scratch pod (CAT_DB_SCHEMA=catscratch). argv: MODE URL [extra]
mode, S = sys.argv[1], sys.argv[2]
import base64
b64 = lambda x: base64.b64encode(x.encode()).decode()
TUS = {"Tus-Resumable": "1.0.0"}
j = {"Content-Type": "application/json"}
if mode == "db-down":
    s, d, h, t = jget(S, "/healthz"); check(s == 200, "PostgreSQL unreachable: /healthz still 200 (the pod is not restarted)", s)
    s, h2, b, t = http_req(S, "/readyz"); check(s == 503, f"PostgreSQL unreachable: /readyz 503 ({t:.1f} s) -> out of rotation, the gateway answers 503", (s, b[:120]))
    s, h2, b, t = http_req(S, "/api/files"); print(f"  /api/files with the database down: {s} {b[:100]!r} ({t:.1f} s)")
    s, h2, b, t = http_req(S, "/api/capture/download?path=/var/lib/streamscope/captures/si5-t1-c1.ts", headers={"Range": "bytes=0-9"}); print(f"  download with the database down: {s} ({t:.1f} s)")
    check(s in (200, 206), "downloads do not need the database", s)
    s, h2, b, t = http_req(S, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": "10", "Upload-Metadata": f"filename {b64('si5-x.ts')}"}); check(s >= 500 and t < 15, f"tus create with the database down fails fast: {s} in {t:.1f} s", (s, b[:100]))
elif mode == "analysis-down":
    # upload with the analysis service unreachable: the file is stored (meta + rename happen first), the answer shows the error
    body = (bytes([0x47, 1, 0, 0x10]) + bytes(184)) * 20
    s, h, b, t = http_req(S, "/api/upload", "POST", body, {"X-Filename": "si5-noanalysis.ts", "X-Capture-Title": "no analysis"})
    print(f"  POST /api/upload with the analysis service down: {s} {b[:120]!r} ({t:.1f} s)")
    check(t < 20, f"answers within 20 s ({t:.1f} s)")
    s2, d, h2, t2 = jget(S, "/api/files"); f = next((x for x in d["files"] if x["name"] == "si5-noanalysis.ts"), None)
    check(f is not None and f["meta"] and f["meta"]["source"] == "Uploaded file", "the file is stored and listed with its metadata even though analysis failed", f)
    s, h, b, t = http_req(S, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": str(len(body)), "Upload-Metadata": f"filename {b64('si5-noanalysis2.ts')},analyze {b64('true')}"}); loc = h["location"]
    s, h, b, t = http_req(S, loc, "PATCH", body, {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": "0"})
    check(s == 204 and h.get("upload-offset") == str(len(body)), f"tus upload completes with the analysis service down (204, X-SI-Analysis-Id {h.get('x-si-analysis-id')})", (s, h))
elif mode == "expiry":
    data = b"e" * 4000
    s, h, b, t = http_req(S, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": "8000", "Upload-Metadata": f"filename {b64('si5-expire.ts')}"}); loc = h["location"]; uid = loc.rsplit("/", 1)[1]
    s, h, b, t = http_req(S, loc, "PATCH", data, {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": "0"}); check(s == 204, "half uploaded", s)
    s, h, b, t = http_req(S, loc, "HEAD", None, TUS); check(s == 200 and h.get("upload-offset") == "4000", "HEAD before expiry: offset 4000")
    print("UID " + uid)
    time.sleep(float(sys.argv[3]))
    s, h, b, t = http_req(S, loc, "HEAD", None, TUS); check(s == 410, f"HEAD after the expiry: 410 Gone ({s})")
    s, h, b, t = http_req(S, loc, "PATCH", data, {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": "4000"}); check(s == 410, f"PATCH after the expiry: 410 ({s})")
finish()
