# Shared helpers, prepended to every in-pod python script of tests/cycle5 (see T() in common.sh). Python 3 stdlib only.
import hashlib, http.client, json, os, sys, time, urllib.parse
FAILS = 0
def ok(m): print("PASS: " + m, flush=True)
def bad(m):
    global FAILS; FAILS += 1; print("FAIL: " + m, flush=True)
def check(cond, m, detail=""):
    (ok if cond else bad)(m + ("" if cond or not detail else "  [" + str(detail)[:300] + "]"))
def split(url):
    u = urllib.parse.urlsplit(url); return u.hostname, u.port or 80, (u.path or "") + (("?" + u.query) if u.query else "")
def http_req(base, path, method="GET", body=None, headers=None, timeout=120, read=True):
    """-> (status, {lowercase header: value}, body bytes, seconds). status 0 = no answer."""
    h, p, _ = split(base)
    t0 = time.time()
    try:
        c = http.client.HTTPConnection(h, p, timeout=timeout)
        hd = dict(headers or {})
        if isinstance(body, str): body = body.encode()
        c.request(method, path, body=body, headers=hd)
        r = c.getresponse()
        data = r.read() if read and method != "HEAD" else b""
        hdr = {k.lower(): v for k, v in r.getheaders()}
        c.close()
        return r.status, hdr, data, time.time() - t0
    except Exception as e:
        return 0, {}, repr(e).encode(), time.time() - t0
def jget(base, path, **kw):
    s, h, b, t = http_req(base, path, **kw)
    try: return s, json.loads(b), h, t
    except Exception: return s, None, h, t
def pctl(v, q):
    v = sorted(v); return v[min(len(v) - 1, int(round(q * (len(v) - 1))))] if v else 0
def finish():
    print(f"-- {FAILS} failed"); sys.exit(1 if FAILS else 0)
# ---- deterministic, non-sparse, seekable data: block i (1 MiB) = SHAKE-256(seed || i) expanded to 1 MiB (BLAKE2b-seeded) ----
BLK = 1 << 20
def block(seed, i, ts=False):
    d = bytearray(hashlib.shake_256(hashlib.blake2b(seed + str(i).encode(), digest_size=32).digest()).digest(BLK))
    if ts:
        d[0::188] = b"\x47" * len(d[0::188])
    return bytes(d)
def stream(seed, start, end, ts=False):
    """yield the bytes [start, end) of the infinite stream (1 MiB pieces)"""
    pos = start
    while pos < end:
        i, o = divmod(pos, BLK)
        b = block(seed, i, ts)[o:o + min(BLK - o, end - pos)]
        yield b; pos += len(b)
def expected_sha(seed, size, ts=False):
    h = hashlib.sha256()
    for b in stream(seed, 0, size, ts): h.update(b)
    return h.hexdigest()
def download_sha(base, path, timeout=900):
    h, p, _ = split(base); c = http.client.HTTPConnection(h, p, timeout=timeout)
    c.request("GET", "/api/capture/download?path=" + urllib.parse.quote(path)); r = c.getresponse()
    s = hashlib.sha256(); n = 0
    while True:
        b = r.read(1 << 20)
        if not b: break
        s.update(b); n += len(b)
    c.close(); return r.status, n, s.hexdigest()
