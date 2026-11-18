"""The Teams, Slack and Telegram payloads and public views must stay byte for byte what 0.14.1 produced.

golden/webhooks.json was generated from the 0.14.1 notify.py (commit 2e6fb4d) with a fixed clock and TZ=America/New_York.
To rebuild it from a baseline copy:  BASELINE=/path/to/old/notify.py python tests/cycle17/test_webhooks_unchanged.py"""
import importlib.util
import json
import os
import sys
import time
import unittest
from pathlib import Path

GOLDEN = Path(__file__).resolve().parent / "golden" / "webhooks.json"
TEAMS = "https://prod-12.westus.logic.azure.com:443/workflows/abc/triggers/manual/paths/invoke?sig=SECRETSIG"
SLACK = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
TOKEN = "123456789:AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"
CHANNELS = [{"id": "aaaaaaaa", "type": "teams", "name": "T", "enabled": True, "url": TEAMS},
            {"id": "bbbbbbbb", "type": "slack", "name": "S", "enabled": True, "url": SLACK},
            {"id": "cccccccc", "type": "telegram", "name": "G", "enabled": True, "bot_token": TOKEN, "chat_id": "-1001234567890", "thread_id": 3}]
NOW = 1_700_000_000.0
CFG = {"public_url": "http://10.0.0.1", "instance_name": "probe"}


def items():
    base = {"severity": "critical", "subject": "HBO <East>", "title": "No signal", "text": "No packets & more", "meta": ["P1 · NO_SIGNAL", "Oct 29 14:03:21 UTC"],
            "ts": NOW, "link": "http://10.0.0.1/#alarms/hbo", "code": "NO_SIGNAL", "priority": 1}
    many = [{**base, "subject": f"in{n}", "severity": ("critical", "warning", "info", "ok", "repeat")[n % 5], "ts": NOW + n} for n in range(11)]
    return {"single": [base], "no-link": [{**base, "link": ""}], "ok": [{**base, "severity": "ok", "title": "Input restored"}], "many": many}


def build(module):
    out = {}
    for channel in CHANNELS:
        for name, batch in items().items():
            for label, cfg in (("link", CFG), ("nolink", {"public_url": "", "instance_name": "probe"})):
                out[f"{channel['type']}/{name}/{label}"] = list(module.render(channel, batch, cfg))
    out["public"] = [module.public_channel(c) for c in CHANNELS]
    return json.loads(json.dumps(out))


def setUpModule():
    os.environ["TZ"] = "America/New_York"
    time.tzset()


class Webhooks(unittest.TestCase):
    def test_payloads_and_public_views_equal_the_0_14_1_golden(self):
        from streamscope import notify
        golden = json.loads(GOLDEN.read_text())
        current = build(notify)
        self.assertEqual(sorted(current), sorted(golden))
        for key in golden:
            self.assertEqual(current[key], golden[key], key)

    def test_the_telegram_token_is_still_replaced_by_token_in_errors(self):
        from streamscope.notify import DeliveryError, Notifier
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            def send(url, payload):
                raise DeliveryError(f"bad {TOKEN}", retry=False)
            notifier = Notifier(Path(d) / "n.json", list, send=send, threaded=False, clock=lambda: NOW)
            notifier.save({"channels": [{"id": "cccccccc", "type": "telegram", "name": "G", "bot_token": TOKEN, "chat_id": "-100"}]})
            channel = notifier.settings["channels"][0]
            error = notifier._deliver(channel, "u", {}, "t", "s", 1, attempts=1)
            self.assertEqual(error, "bad <token>")


if __name__ == "__main__":
    baseline = os.environ.get("BASELINE")
    if baseline:
        os.environ["TZ"] = "America/New_York"
        time.tzset()
        spec = importlib.util.spec_from_file_location("notify_baseline", baseline)
        module = importlib.util.module_from_spec(spec)
        sys.modules["notify_baseline"] = module
        spec.loader.exec_module(module)
        GOLDEN.write_text(json.dumps(build(module), indent=1, sort_keys=True) + "\n")
        print("wrote", GOLDEN)
    else:
        unittest.main()
