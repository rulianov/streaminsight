"""Helpers for the cycle 30 cluster gates (HTTP only, lab cluster)."""
import json, time, urllib.request, urllib.error

H = "http://streaminsight.example.org"
MARK = "c30t"  # every object created by these tests carries this in its name


def call(method, path, body=None, timeout=90):
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(H + path, data=data, method=method,
                                 headers={"Content-Type": "application/json"})
    t = time.time()
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            raw = r.read(); st = r.status
    except urllib.error.HTTPError as e:
        raw = e.read(); st = e.code
    ms = (time.time() - t) * 1000
    try:
        js = json.loads(raw)
    except Exception:
        js = raw[:300]
    return st, js, ms


def status():
    return {s["id"]: s for s in call("GET", "/api/status")[1]["streams"]}


def files():
    return call("GET", "/api/files")[1]["files"]


def my_files(gids=()):
    return [f for f in files() if any(g in f.get("name", "") or g in f.get("path", "") for g in gids)]
