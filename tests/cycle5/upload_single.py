# Single-request legacy upload of a deterministic stream through a base URL (gateway). argv: BASE SIZE_BYTES NAME SEED [expect]
base, size, name, seed = sys.argv[1], int(sys.argv[2]), sys.argv[3], sys.argv[4].encode()
import socket
h, p, _ = split(base)
c = http.client.HTTPConnection(h, p, timeout=1800)
c.putrequest("POST", "/api/upload"); c.putheader("X-Filename", name); c.putheader("X-Capture-Title", "Big%20upload"); c.putheader("X-Capture-Reference", "BU")
c.putheader("Content-Length", str(size)); c.endheaders()
t0 = time.time(); sent = 0
try:
    for b in stream(seed, 0, size, ts=True):
        c.send(b); sent += len(b)
except Exception as e:
    print(f"  send failed after {sent} bytes ({time.time() - t0:.0f} s): {e!r}")
    try:
        r = c.getresponse(); print("  server had answered:", r.status, r.read()[:200], r.getheader("X-Served-By"))
    except Exception as e2:
        print("  no response:", repr(e2))
    bad(f"single POST of {size/2**30:.2f} GiB failed after {sent} bytes"); finish()
r = c.getresponse(); body = r.read(); dt = time.time() - t0
print(f"  single POST of {size/2**30:.2f} GiB: {r.status} in {dt:.0f} s = {size/dt/1e6:.0f} MB/s ({size*8/dt/1e6:.0f} Mb/s) {body[:150]!r} served-by {r.getheader('X-Served-By')} pod {r.getheader('X-SI-Pod')}")
d = json.loads(body)
check(r.status == 201 and d.get("path", "").endswith(name) and isinstance(d.get("analysis_id"), int), "2 GiB single POST through the gateway: 201 with path and analysis_id", (r.status, body[:200]))
s, n, hexd = download_sha(base, d["path"])
exp = expected_sha(seed, size, ts=True)
check(s == 200 and n == size and hexd == exp, f"download sha256 equals the client's ({hexd[:16]}, {n} bytes)", (s, n, hexd, exp))
print("PATH " + d["path"] + " AID %s" % d.get("analysis_id"))
finish()
