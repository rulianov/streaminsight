"""Test data for the Alarms page (docs/design/release-2.9.0.md): a local SQLite database with 30 days of samples for one channel,
bursts of alarms (the newest one 25 minutes old), one constant alarm, three channels and over 1000 technical alarms.

    python tests/r2_9/seed.py DIR [--port 8951]     # writes DIR/config.json and DIR/d/s.db (DIR must not hold a database yet)
    python tests/r2_9/boot.py --config DIR/config.json
    python tests/r2_9/seed.py DIR --add             # one new alarm now (acceptance check A5)
    python tests/r2_9/seed.py DIR --flood           # over 2000 more alarms in the last day (acceptance check F2)
"""
import argparse
import json
import random
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))
from streamscope.store import Store  # noqa: E402

PIDS = [101, 102, 103, 104, 105, 111, 115, 8191]
RATES = (4e6, 225e3, 203e3, 203e3, 109e3, 1e4, 9e3, 5.2e6)
AHEAD = 12  # hours of the constant alarm and of the samples written ahead of now (the server reads only up to now)
ALARM_SQL = "INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)"


def config(folder: Path, port: int) -> dict:
    channels = [{"id": i, "name": n, "url": f"udp://192.0.2.{k}:5000", "interface": "", "enabled": False}
                for k, (i, n) in enumerate((("ch-a", "Test A"), ("ch-b", "Test BB"), ("ch-c", "Test CCC")), start=1)]
    data = folder / "d"
    return {"http_bind": "127.0.0.1", "http_port": port, "database": str(data / "s.db"), "capture_dir": str(data / "c"),
            "upload_dir": str(data / "u"), "cache_dir": str(data / "k"), "retention_days": 30, "streams": channels}


def alarms(now: float) -> list[tuple]:
    rows: list[tuple] = []

    def add(t, stream, priority, code, pid, message):
        rows.append((t, stream, priority, code, message, pid, 1))

    for k in range(-AHEAD * 180, 30 * 4320):                     # the constant one; rows ahead of now keep it "still going"
        add(now - k * 20, "ch-a", 2, "PCR_REPETITION_ERROR", 101, "PCR repetition interval 45 ms")

    def burst(t, streams, big):
        for s in streams:
            for pid in ((100, 101, 102, 103, 104, 105, 111, 115) if big else (100, 115)):
                for j in range(3):
                    add(t + j * 20, s, 1, "CC_ERROR", pid, f"Continuity counter discontinuity on PID {pid}")
            for code, priority, pids in (("PACKET_LOSS", 1, (None, 115)), ("PAT_ERROR", 1, (0,)), ("PMT_ERROR", 1, (100,)),
                                         ("PCR_ACCURACY", 2, (101,)), ("PCR_DISCONTINUITY_ERROR", 2, (101,)),
                                         ("PTS_ERROR", 2, (103, 104, 105)), ("MDI_DELAY_FACTOR", 2, (None,)),
                                         ("PCR_JITTER", 3, (101,)), ("SDT_ERROR", 3, (17,))):
                for pid in pids:
                    if big or code in ("PACKET_LOSS", "PTS_ERROR"):
                        add(t, s, priority, code, pid, f"{code} detected")
                        add(t + 20, s, priority, code, pid, f"{code} detected")

    burst(now - 18 * 86400, ["ch-a", "ch-b"], True)
    burst(now - 4 * 86400, ["ch-a"], False)
    burst(now - 1500, ["ch-a"], True)
    rnd = random.Random(1)
    for _ in range(1200):
        add(now - rnd.random() * 30 * 86400, rnd.choice(["ch-b", "ch-c"]), 2, "PTS_ERROR", rnd.choice([103, 104, 201]), "PTS gap")
    return rows


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("dir")
    parser.add_argument("--port", type=int, default=8951)
    parser.add_argument("--add", action="store_true")
    parser.add_argument("--flood", action="store_true")
    args = parser.parse_args()
    folder = Path(args.dir).resolve()
    (folder / "d").mkdir(parents=True, exist_ok=True)
    database = folder / "d" / "s.db"
    existed = database.exists()
    if not (args.add or args.flood):
        if existed:
            raise SystemExit(f"{database} exists already: use an empty folder")
        (folder / "config.json").write_text(json.dumps(config(folder, args.port), indent=1))
    db = Store(str(database), 30).db
    now = time.time()
    if args.add:
        db.execute(ALARM_SQL, (now, "ch-a", 1, "PAT_ERROR", "PAT_ERROR detected", 0, 1))
    elif args.flood:
        # 2400 separate alarms (40 s apart is more than a run allows), a tenth of them on PID 111
        db.executemany(ALARM_SQL, [(now - 120 - k * 35, "ch-a", 2, "PTS_ERROR" if k % 2 else "CRC_ERROR", "flood",
                                    111 if k % 10 == 0 else 200 + k % 7, 1) for k in range(2400)])
    else:
        db.executemany("INSERT INTO metrics(ts,stream_id,bitrate_bps,packets,cc_errors,tei_errors,sync_errors,rtp_loss,"
                       "pcr_interval_max_ms) VALUES(?,?,?,?,?,?,?,?,?)",
                       [(now - k * 60, "ch-a", 1e7, 600, 0, 0, 0, 0, 30.0) for k in range(-AHEAD * 60, 30 * 1440 - 5)])
        db.executemany("INSERT INTO pid_metrics VALUES(?,?,?,?)",
                       [(now - k * 120, "ch-a", pid, rate) for k in range(-AHEAD * 30, 30 * 720 - 5) for pid, rate in zip(PIDS, RATES)])
        db.executemany(ALARM_SQL, alarms(now))
    db.commit()
    print("ok")


if __name__ == "__main__":
    main()
