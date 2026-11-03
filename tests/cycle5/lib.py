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
