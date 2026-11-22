"""Runs the real monolith on 127.0.0.1:18023 with synthetic data for the cycle 23 W3/W4 checks (Overview truthfulness, SCTE-35 tab).

    PYTHONPATH=src:tests python3 tests/cycle23/ui/run_local.py WORKDIR [--scte N]

* Four UDP inputs on 127.0.0.1; a sender thread feeds `sports1`, `la` and `hallmark` with the synthetic TS of tests/cycle23/synth.py at wall-clock
  pace, `sports2` gets nothing (a real signal loss).
* A fifth input `link` is an srt:// listener (no sender): its state is overlaid as running so the SRT/RIST n/a rules show.
* WORKDIR/overlay.json ({"<input id>": {...}}) is merged into each receiver's state on every read, as in cycle 19. Extra key
  `last_packet_age_s` sets `last_packet_at` relative to now. The default overlay gives `la` telemetry losses that grow while the page is
  open (a monitoring problem), `hallmark` an active P1 and 991 lifetime CC errors, `link` a running SRT state.
* --scte N (default 21178, the lab count) seeds N stored SCTE-35 events (3/4 time_signal 0x34, 1/4 splice_insert) before the start, and
  `hallmark` gets stored CC totals 100 -> 991 inside the last 15 minutes.
Nothing here touches a real StreamInsight."""
import base64
import json
import random
import socket
import sys
import threading
import time
from pathlib import Path

TIME_SIGNAL = base64.b64decode("/DA0AAAAAAAA///wBQb+cr0AUAAeAhxDVUVJSAAAjn/PAAGlmbAICAAAAAAsoKGKNAIAmsnRfg==")
SPLICE_INSERT = bytes.fromhex("fc302000000000000000fff00f05000000007ffffe014973d8000c000000004da818e9")
PORTS = {"sports1": 15231, "la": 15232, "hallmark": 15233, "sports2": 15234}
FED = ("sports1", "la", "hallmark")


def seed(db: Path, n: int) -> None:
    from streamscope import psi
    from streamscope.store import Store

    store = Store(db)
    if store.db.execute("SELECT count(*) FROM scte35").fetchone()[0]:
        return
    now, rng = time.time(), random.Random(23)
    with store.lock:
        for i in range(n):
            section = SPLICE_INSERT if i % 4 == 0 else TIME_SIGNAL
            event = psi.decode_scte35(section)
            event.update({"pid": rng.choice([500, 1010]), "program_number": 1, "packet": rng.randrange(10 ** 7), "stream_time_s": rng.random() * 1e5,
                          "timestamp": now - (n - i) * 60, "raw_hex": section.hex()})
            event["summary"] = {**psi.scte35_summary(event), "preroll_s": round(rng.uniform(2, 8), 3)}
            store.db.execute("INSERT INTO scte35(ts,stream_id,command,event_id,pts_time,data) VALUES(?,?,?,?,?,?)",
                             (event["timestamp"], rng.choice(["sports1", "la", "hallmark", "hallmark-161"]), event["command"],
                              event["summary"]["event_id"], event["summary"]["pts_time"], json.dumps(event)))
        sample = {"bitrate_bps": 1e6, "packets": 1, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0, "pcr_interval_max_ms": 30}
        store.db.commit()
    store.metric("hallmark", {**sample, "sampled_at": now - 800, "cc_errors": 100})
    store.metric("hallmark", {**sample, "sampled_at": now - 700, "cc_errors": 991})


def sender(stop: threading.Event) -> None:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    from cycle23.synth import Mux

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    gens = {name: Mux(seconds=1e9, data_period=None).packets() for name in FED}
    start = time.time()
    buffers = {name: [] for name in FED}
    while not stop.is_set():
        for name, gen in gens.items():
            while True:
                t, packet = next(gen)
                buffers[name].append(packet)
                if len(buffers[name]) == 7:
                    sock.sendto(b"".join(buffers[name]), ("127.0.0.1", PORTS[name]))
                    buffers[name] = []
                if t > time.time() - start:
                    break
        time.sleep(0.01)


def main() -> None:
    work = Path(sys.argv[1]).resolve()
    work.mkdir(parents=True, exist_ok=True)
    count = int(sys.argv[sys.argv.index("--scte") + 1]) if "--scte" in sys.argv else 21178
    config = {
        "http_bind": "127.0.0.1", "http_port": 18023, "access_log": False, "database": str(work / "streamscope.db"),
        "capture_dir": str(work / "captures"), "upload_dir": str(work / "uploads"), "cache_dir": str(work / "cache"), "media_dirs": [],
        "retention_days": 365, "storage_scan_interval_s": 600,
        "streams": [{"id": name, "name": name.upper() if name != "hallmark" else "Hallmark", "url": f"udp://127.0.0.1:{port}", "enabled": True}
                    for name, port in PORTS.items()]
                   + [{"id": "link", "name": "Link (SRT)", "url": "srt://127.0.0.1:15299?mode=listener", "enabled": True}],
    }
    (work / "config.json").write_text(json.dumps(config, indent=2))
    overlay_file = work / "overlay.json"
    if not overlay_file.exists():
        overlay_file.write_text(json.dumps({
            "hallmark": {"active_alarms": [{"code": "CC_ERROR", "pid": 256, "priority": 1, "message": "Continuity count error on PID 256",
                                            "since": time.time() - 40, "last_seen": time.time(), "raised_at": time.time() - 38, "reports": 7}],
                         "metrics_extra": {"cc_errors": 991}},
            "link": {"status": "running", "error": "", "last_packet_age_s": 0.4, "metrics_extra": {"bitrate_bps": 4.2e6, "mlr_pps": 0, "cc_errors": 0}},
        }, indent=1))
    seed(work / "streamscope.db", count)
    stop = threading.Event()
    threading.Thread(target=sender, args=(stop,), daemon=True).start()

    from streamscope import app, receiver

    original = receiver.ProcessWorker.state
    started = time.time()

    def state(self):
        result = original(self)
        try:
            extra = json.loads(overlay_file.read_text()).get(self.config.id, {})
        except (OSError, ValueError):
            extra = {}
        extra = dict(extra)
        if "last_packet_age_s" in extra:
            result["last_packet_at"] = time.time() - extra.pop("last_packet_age_s")
        if "metrics_extra" in extra:
            result["metrics"] = {**(result.get("metrics") or {}), **extra.pop("metrics_extra")}
        if self.config.id == "la":                       # a growing lifetime counter: recent telemetry loss after the first sample
            result["telemetry_drops"] = 16 + int((time.time() - started) // 20)
        result.update(extra)
        return result
    receiver.ProcessWorker.state = state
    sys.argv = ["streamscope", "--config", str(work / "config.json")]
    print("monolith on http://127.0.0.1:18023/  work dir", work, flush=True)
    app.main()


if __name__ == "__main__":
    main()
