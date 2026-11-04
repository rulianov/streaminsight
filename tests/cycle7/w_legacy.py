"""SCRATCH legacy stand-in (pod si7s-legacy, alarm-service image, uid 0, scratch PVC read-write): the BASELINE Store on a WAL SQLite file plus the baseline
ApiHandler (so /api/alarms* answers exactly like the monolith), a writer thread (alarms with mixed-case streams, NULL pids, equal-ts ties) and
/ctl/* switches for the deletion tests (the production legacy-core is never touched). Never run against legacy-core's data."""
import json
import random
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from urllib.parse import parse_qs, urlparse

from streamscope.app import ApiHandler
from streamscope.store import Store

store = Store("/data/streamscope.db")
STREAMS = ["NEWS1-1", "apbio-2", "Zed", "alpha", "SPORTS1_HD", "sports1_hd"]
CODES = [("NO_SIGNAL", 1), ("CC_ERRORS", 2), ("BITRATE_LOW", 2), ("rtp_loss", 3), ("PCR_JITTER", 3), ("PTS_ERROR", 2)]
state = {"rate": float(sys.argv[1]) if len(sys.argv) > 1 else 5.0, "n": 0, "ties": len(sys.argv) > 2 and sys.argv[2] == "ties"}
rng = random.Random(7)


def one(ts=None):
    s = rng.choice(STREAMS)
    c, p = rng.choice(CODES)
    store.alarm(s, p, c, f"msg {state['n'] % 9} for {s}", rng.choice([None, 256, 257, 258]), rng.choice([None, 1, 2.5, 0.25]), timestamp=ts)
    state["n"] += 1


def writer():
    while True:
        r = state["rate"]
        if r <= 0:
            time.sleep(0.2)
            continue
        ts = time.time() if rng.random() > 0.2 else None
        one(ts)
        if state["ties"] and rng.random() < 0.1:    # an equal-ts tie (off by default: the real table holds none, see s_ties.py)
            t = time.time()
            one(t); one(t)
        time.sleep(1.0 / r)


class M:
    pass


M.store = store
M.settings = {}


class H(ApiHandler):
    manager = M()

    def do_GET(self):
        u = urlparse(self.path)
        if not u.path.startswith("/ctl/"):
            return super().do_GET()
        q = {k: v[0] for k, v in parse_qs(u.query).items()}
        op, out = u.path[5:], {}
        try:
            if op == "status":
                pass
            elif op == "rate":
                state["rate"] = float(q["n"])
            elif op == "delete_max":                # next insert reuses the id
                with store.lock:
                    out["deleted"] = store.db.execute("DELETE FROM alarms WHERE id IN (SELECT id FROM alarms ORDER BY id DESC LIMIT ?)", (int(q.get("count", 1)),)).rowcount
                    store.db.commit()
            elif op == "delete_stream":
                out["result"] = store.delete_stream_history(q["stream_id"])
            elif op == "clean_all":
                out["result"] = store.clean_database()
            elif op == "idts":                      # (id, ts) of every row with ts >= since (compact; used by d_cmp.py)
                with store.lock:
                    out["idts"] = [list(r) for r in store.db.execute("SELECT id, ts FROM alarms WHERE ts >= ? ORDER BY id", (float(q.get("since", 0)),)).fetchall()]
            elif op == "ties":
                state["ties"] = q.get("on", "1") == "1"
            elif op == "burst":
                for _ in range(int(q["n"])):
                    one()
            elif op == "prune_old":                 # shutdown-prune look-alike: delete rows older than `seconds`
                with store.lock:
                    out["deleted"] = store.db.execute("DELETE FROM alarms WHERE ts < ?", (time.time() - float(q["seconds"]),)).rowcount
                    store.db.commit()
            else:
                return self.send_error(404)
        except Exception as exc:                    # noqa: BLE001
            out["error"] = repr(exc)
        with store.lock:
            out.update(max_id=store.db.execute("SELECT max(id) FROM alarms").fetchone()[0], rows=store.db.execute("SELECT count(*) FROM alarms").fetchone()[0],
                       rate=state["rate"], written=state["n"])
        body = json.dumps(out).encode()
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *a):
        pass


if __name__ == "__main__":
    threading.Thread(target=writer, daemon=True).start()
    ThreadingHTTPServer(("0.0.0.0", 8080), H).serve_forever()
