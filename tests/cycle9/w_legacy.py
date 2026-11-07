"""SCRATCH legacy stand-in and REFERENCE R (pods si9s-legacy, legacy-core image = the BASELINE streamscope package): the baseline Store on a WAL SQLite file (PVC si9s-data) plus the
baseline ApiHandler with the baseline MonitorManager.bitrate_history/_worker/srt_report bound to a minimal manager, so /api/streams/{id}/series|bitrates|srt and /api/metrics answer exactly like the
monolith. A writer thread produces N sources at 1 Hz (every 4th one is an SRT input; PID rates once a minute) and keeps an in-memory 1 h history per source (the "worker" of the live branch).
/ctl: /ctl/status  /ctl/rate?n=  /ctl/restart?id=  (receiver restart: counters reset, history cleared, RECEIVER_RESTART alarm)  /ctl/clean  /ctl/delete?id=
Never run against legacy-core's data.   usage: w_legacy.py <sources> <rate-per-source> [db-path]"""
import random
import sys
import threading
import time
from collections import deque
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from streamscope.app import ApiHandler
from streamscope.monitor import MonitorManager, condense_pids
from streamscope.store import Store

N = int(sys.argv[1]) if len(sys.argv) > 1 else 6
state = {"rate": float(sys.argv[2]) if len(sys.argv) > 2 else 1.0, "rows": 0, "restarts": 0}
store = Store(sys.argv[3] if len(sys.argv) > 3 else "/data/streamscope.db")
rng = random.Random(5)
IDS = [f"c9-s{i:02d}" for i in range(N)]
SRT = {sid for i, sid in enumerate(IDS) if i % 4 == 3}
NAMES = {0: "PAT", 256: "Video", 257: "Audio", 4096: "PMT program 1"}


class Worker:
    """What the live branch asks a ProcessWorker: bitrate_history(seconds), pid_names(), srt_report()."""

    def __init__(self, sid):
        self.sid, self.history, self.lock, self.last_srt = sid, deque(maxlen=3600), threading.Lock(), None
        self.packets = 0

    def add(self, t, bitrate, pids):
        with self.lock:
            self.history.append({"t": round(t, 3), "ts": round(bitrate), "pids": {p: round(v) for p, v in pids.items()}})

    def bitrate_history(self, seconds):
        cutoff = time.time() - seconds
        with self.lock:
            samples = [s for s in self.history if s["t"] >= cutoff]
        return condense_pids(samples, self.pid_names(), 1)

    def pid_names(self):
        return dict(NAMES)

    def srt_report(self):
        if self.sid not in SRT:
            raise ValueError("this input is not an SRT or RIST input")
        return {"available": True, "connected": True, "tool": "srt-live-transmit", "protocol": "SRT", "rtt_ms": (self.last_srt or {}).get("rtt_ms")}

    def state(self):
        return {"id": self.sid, "enabled": True, "status": "running", "pid_names": self.pid_names(), "protocol": "srt" if self.sid in SRT else "udp"}


workers = {sid: Worker(sid) for sid in IDS}


class Workers:
    def get(self, sid):
        return workers.get(sid)


class Manager:
    bitrate_history = MonitorManager.bitrate_history
    _worker = MonitorManager._worker
    srt_report = MonitorManager.srt_report

    def __init__(self):
        self.store, self.workers, self.settings = store, Workers(), {"access_log": False}

    def streams(self):
        return [w.state() for w in workers.values()]


manager = Manager()


def writer():
    t_next = time.time()
    n = 0
    while True:
        now = time.time()
        if now < t_next:
            if t_next - now > 1.0 / max(state["rate"], 1e-6) + 1.0:
                t_next = now
            time.sleep(min(0.05, t_next - now))
            continue
        t_next = min(t_next, now) + 1.0 / max(state["rate"], 1e-6)   # a rate raised via /ctl/rate takes effect at once (t_next was pushed 10,000 s ahead by the start rate 0.0001)
        n += 1
        for sid in IDS:
            t = time.time()
            w = workers[sid]
            w.packets += 700
            bitrate = rng.uniform(1e6, 8e6)
            net = {c: rng.uniform(0, 100) for c in Store.NETWORK_COLUMNS}
            sample = {"sampled_at": t, "bitrate_bps": bitrate, "packets": w.packets, "cc_errors": rng.randrange(2), "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
                      "pcr_interval_max_ms": rng.uniform(0, 40), "network": net}
            if sid in SRT:
                w.last_srt = {"connected": True, "stale": False, "t": t, "rtt_ms": rng.uniform(1, 80), "buffer_ms": rng.uniform(0, 5000), "latency_ms": 120.0,
                              "rate_mbps": rng.uniform(1, 40), "packetsUnique": rng.randrange(2000), "packetsLost": rng.randrange(3), "packetsDropped": 0,
                              "packetsRetransmitted": rng.randrange(4), "packetsBelated": 0}
                sample["srt"] = w.last_srt
            pids = {p: rng.uniform(1e3, 1e6) for p in NAMES}
            store.metric(sid, sample)
            w.add(t, bitrate, pids)
            if n % 60 == 0:
                store.pid_metrics(sid, t, dict(pids))
            state["rows"] += 1


class Ctl(ApiHandler):
    manager = manager
    static_root = Path("/nonexistent")

    def log_message(self, *a):
        pass

    def do_GET(self):
        u = urlparse(self.path)
        if not u.path.startswith("/ctl/"):
            return ApiHandler.do_GET(self)
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        cmd = u.path[5:]
        if cmd == "status":
            out = dict(state)
        elif cmd == "rate":
            state["rate"] = float(q["n"])
            out = {"rate": state["rate"]}
        elif cmd == "restart":
            w = workers[q["id"]]
            w.packets = 0
            with w.lock:
                w.history.clear()
            store.alarm(q["id"], 1, "RECEIVER_RESTART", "receiver restarted (test)", None, None)
            state["restarts"] += 1
            out = {"restarted": q["id"]}
        elif cmd == "clean":
            out = store.clean_database()
        elif cmd == "delete":
            out = store.delete_stream_history(q["id"])
        else:
            return self._json({"error": "unknown"}, 404)
        self._json(out)


if __name__ == "__main__":
    threading.Thread(target=writer, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), Ctl).serve_forever()
