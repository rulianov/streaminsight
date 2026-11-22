"""Local SMTP sink for the cycle 22 checks: 127.0.0.1:1025, no TLS, no auth; every message is saved as OUTDIR/<n>.eml.

    PYTHONPATH=tests python3 tests/cycle22/ui/smtp_sink.py OUTDIR"""
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from cycle17.fakes import FakeSMTP  # noqa: E402

out = Path(sys.argv[1])
out.mkdir(parents=True, exist_ok=True)
server = FakeSMTP(port=1025, auth="")
print("SMTP sink on 127.0.0.1:1025 ->", out, flush=True)
seen = 0
while True:
    time.sleep(0.5)
    while seen < len(server.messages):
        m = server.messages[seen]
        seen += 1
        (out / f"{seen}.eml").write_bytes(m["data"])
        print(f"message {seen}: from {m['from']} to {m['rcpts']} ({len(m['data']):,} bytes)", flush=True)
