"""Test data for the 2.10.0 acceptance checks: the 2.9.0 seed (tests/r2_9/seed.py) plus every alarm type, about 25,000 alarms
and 700,000 records in 30 days on three channels.

    python tests/r2_10/seed.py DIR [--port 8951]      # then: python tests/r2_9/boot.py --config DIR/config.json
"""
import argparse
import subprocess
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))
from streamscope import notify  # noqa: E402
from streamscope.store import Store  # noqa: E402

CHANNELS, PIDS = ("ch-a", "ch-b", "ch-c"), (101, 102, 103)
ALARMS, PER_ALARM = 25_000, 28


def records(now: float):
    keys = [(channel, code, urgency, pid) for code, (urgency, _label) in notify.ALARMS.items()
            for channel in CHANNELS for pid in PIDS]
    runs = ALARMS // len(keys)
    step = 29 * 86400 / runs
    for k, (channel, code, urgency, pid) in enumerate(keys):
        for run in range(runs):
            start = now - 2 * 3600 - run * step - (k % 400) * 7
            for i in range(PER_ALARM):
                yield (start - i * 10, channel, urgency, code, f"{code} detected on PID {pid}", pid, 1)
    yield (now - 20 * 86400, "ch-c", 1, "CC_ERROR", "a word that only this old message has: xylophone", 999, 1)


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("dir")
    parser.add_argument("--port", type=int, default=8951)
    args = parser.parse_args()
    subprocess.run([sys.executable, str(ROOT / "tests" / "r2_9" / "seed.py"), args.dir, "--port", str(args.port)], check=True)
    db = Store(str(Path(args.dir).resolve() / "d" / "s.db"), 30).db
    db.executemany("INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,?)", records(time.time()))
    db.commit()
    print("records:", db.execute("SELECT COUNT(*) FROM alarms").fetchone()[0])


if __name__ == "__main__":
    main()
