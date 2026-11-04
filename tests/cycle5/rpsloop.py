# Background RPS loop in the tools pod: N rps of GET /api/files plus N rps of a Range download through BASE, until /tmp/rps.stop exists.
# Every request is a NEW connection (as a gateway balancing across pods). Log: /tmp/rps.log lines "epoch kind status ms". argv: BASE RANGE_PATH RPS
import threading
base, rpath, rps = sys.argv[1], sys.argv[2], float(sys.argv[3])
log = open("/tmp/rps.log", "w", buffering=1); lock = threading.Lock()
def one(kind):
    if kind == "list": s, h, b, t = http_req(base, "/api/files", timeout=60)
    else: s, h, b, t = http_req(base, "/api/capture/download?path=" + urllib.parse.quote(rpath), headers={"Range": "bytes=0-99"}, timeout=60)
    with lock: log.write(f"{time.time():.3f} {kind} {s} {t*1000:.0f}\n")
def gen(kind):
    nxt = time.time()
    while not os.path.exists("/tmp/rps.stop"):
        threading.Thread(target=one, args=(kind,), daemon=True).start()
        nxt += 1 / rps; time.sleep(max(0, nxt - time.time()))
ts = [threading.Thread(target=gen, args=(k,)) for k in ("list", "range")]
[t.start() for t in ts]; [t.join() for t in ts]; time.sleep(5)
