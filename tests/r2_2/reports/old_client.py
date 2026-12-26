"""Run with PYTHONPATH on the 2.1.0 sources (test_docker.py): what 2.1.0 does with its database.

    python old_client.py <database> <first sample ts> <seconds> <now>

Writes one sample per second for input "a", rolls up and prints the report of the written time as JSON.
"""
import json
import sys
import threading
from pathlib import Path

import streamscope
from streamscope.notify import Notifier
from streamscope.reporting.api import ReportService
from streamscope.store import Store

database, first, seconds, now = Path(sys.argv[1]), float(sys.argv[2]), int(sys.argv[3]), float(sys.argv[4])


class Manager:
    settings = {"database": str(database), "timezone": "UTC",
                "streams": [{"id": "a", "name": "A", "url": "udp://239.0.0.1:5000", "enabled": True}]}
    store = Store(database)
    lock = threading.Lock()
    notifier = Notifier(database.with_name("notifications.json"), lambda: [], threaded=False)

    def streams(self):
        return [{"id": "a", "status": "running"}]


manager = Manager()
for i in range(seconds):
    ts = first + i
    manager.store.metric("a", {"sampled_at": ts, "bitrate_bps": 0.0 if 100 <= i < 160 else 5e6, "packets": i * 1000,
                               "cc_errors": 0, "tei_errors": 0, "sync_errors": 0, "rtp_loss": 0,
                               "pcr_interval_max_ms": 30.0, "network": {}})
service = ReportService(manager)
while service.rollup.live(now):
    pass
while service.rollup.backfill_once(now):
    pass
definition = service.resolve({"definition": {"name": "old", "range": {"preset": "custom", "from": sys.argv[5],
                                                                      "to": sys.argv[6]}, "timezone": "utc"}})
report = service.report(definition, now)
print(json.dumps({"down_s": report["summary"]["down_s"], "version_file": streamscope.__file__}))
