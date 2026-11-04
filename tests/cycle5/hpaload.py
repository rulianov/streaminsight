# Bounded list/metadata load against BASE: THREADS threads of GET /api/files (+ a PUT-free mix of Range downloads) for SECONDS. argv: BASE SECONDS THREADS
import threading
base, secs, nth = sys.argv[1], float(sys.argv[2]), int(sys.argv[3])
end = time.time() + secs; cnt = [0, 0]; lock = threading.Lock(); lat = []
def w():
    while time.time() < end:
        s, h, b, t = http_req(base, "/api/files", timeout=60)
        with lock:
            cnt[0] += 1; cnt[1] += (s != 200); lat.append(t)
ths = [threading.Thread(target=w) for _ in range(nth)]; [t.start() for t in ths]; [t.join() for t in ths]
print(f"requests {cnt[0]} errors {cnt[1]} rps {cnt[0]/secs:.1f} p50 {pctl(lat, .5)*1000:.0f} ms p95 {pctl(lat, .95)*1000:.0f} ms")
check(cnt[1] == 0, f"no errors under the list load ({cnt[0]} requests)")
finish()
