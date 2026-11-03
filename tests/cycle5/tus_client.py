# tus 1.0.0 client with resume for a deterministic stream (runs in the tools pod, in the background; progress lines go to stdout).
# argv: BASE SIZE_BYTES SEED NAME CHUNK_BYTES [analyze true|false] [meta title]
# Events: CREATED id | HEAD offset pod status | PATCH start offset pod | PATCH end offset status | SENT bytes | ERR ... | RESUME offset gap_s | DONE path | VERIFY ...
base, size, seed, name, chunk = sys.argv[1], int(sys.argv[2]), sys.argv[3].encode(), sys.argv[4], int(sys.argv[5])
analyze = sys.argv[6] if len(sys.argv) > 6 else "false"
import base64
def b64(x): return base64.b64encode(x.encode()).decode()
def say(*a): print(f"{time.time():.3f}", *a, flush=True)
TUS = {"Tus-Resumable": "1.0.0"}
say("EXPECT computing sha256 of the stream"); exp = expected_sha(seed, size); say("EXPECT", exp)
s, h, b, t = http_req(base, "/v1/uploads", "POST", None, {**TUS, "Upload-Length": str(size), "Upload-Metadata": f"filename {b64(name)},title {b64('tus big')},analyze {b64(analyze)}"})
assert s == 201, (s, b)
loc = h["location"]; say("CREATED", loc, "expires", h.get("upload-expires"))
hh, pp, _ = split(base)
err_at = None; t_start = time.time(); sent_total = 0
while True:
    # HEAD (retry until the server answers with an offset)
    off = None; deadline = time.time() + 300
    while time.time() < deadline:
        try:
            c = http.client.HTTPConnection(hh, pp, timeout=60); c.request("HEAD", loc, headers=TUS); r = c.getresponse(); r.read()
            say("HEAD", r.getheader("Upload-Offset"), r.getheader("X-SI-Pod"), r.status)
            if r.status == 200: off = int(r.getheader("Upload-Offset")); break
            c.close()
        except Exception as e:
            say("ERR HEAD", repr(e)[:100])
        time.sleep(1)
    assert off is not None, "no offset within 300 s"
    if err_at: say("RESUME", off, f"{time.time() - err_at:.1f}"); err_at = None
    if off >= size: break
    end = min(size, off + chunk); pod = r.getheader("X-SI-Pod")
    say("PATCH start", off, pod)
    try:
        c.putrequest("PATCH", loc); [c.putheader(k, v) for k, v in {**TUS, "Content-Type": "application/offset+octet-stream", "Upload-Offset": str(off), "Content-Length": str(end - off)}.items()]; c.endheaders()
        last = time.time(); n = 0
        for piece in stream(seed, off, end):
            c.send(piece); n += len(piece)
            if time.time() - last > 1: say("SENT", off + n, pod); last = time.time()
        r = c.getresponse(); r.read(); say("PATCH end", r.getheader("Upload-Offset"), r.status, r.getheader("X-SI-Path") or "")
        if r.status == 409: say("CONFLICT", r.getheader("Upload-Offset"))
        c.close()
    except Exception as e:
        say("ERR PATCH", repr(e)[:120], "sent_in_chunk", n); err_at = time.time()
        try: c.close()
        except Exception: pass
dt = time.time() - t_start
s, h, b, t = http_req(base, loc, "GET")
info = json.loads(b); say("INFO", json.dumps(info))
say("DONE", info.get("path"), f"{size / dt / 1e6:.0f} MB/s average incl. kills")
st, n, got = download_sha(base, info["path"], 1800)
say("VERIFY", "status", st, "bytes", n, "sha256", got, "expected", exp, "EQUAL" if (got == exp and n == size) else "MISMATCH")
