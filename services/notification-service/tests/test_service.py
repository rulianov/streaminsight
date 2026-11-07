"""Settings service: Secret-first save ordering, CAS on revision, secrets only in the Secret, revision = sha1 of the monolith's file text, import, test sends."""
from __future__ import annotations

import hashlib
import json
import unittest

from notification_service.kube import KubeError
from notification_service.notify_vendored import DeliveryError, normalise
from notification_service.service import DependencyError, SettingsService, revision_of
from notification_service.store import SettingsConflict

from .helpers import NS, SLACK, TEAMS, TOKEN, Harness, needs_db, settings


@needs_db
class ServiceTests(unittest.TestCase):
    def setUp(self):
        self.h = Harness()
        self.addCleanup(self.h.close)

    def test_secret_is_written_before_the_database_row(self):
        h = self.h
        order = []
        real_update, real_save = h.webhooks.update, h.store.save_settings
        h.webhooks.update = lambda changes, **k: (order.append("secret"), real_update(changes, **k))[1]
        h.store.save_settings = lambda *a, **k: (order.append("db"), real_save(*a, **k))[1]
        h.notifier.save(settings())
        self.assertEqual(order, ["secret", "db"])
        self.assertEqual(h.store.get_settings()["secret_rv"], h.kube.secrets[(NS, h.cfg.secret_name)]["rv"])

    def test_a_failing_secret_leaves_the_database_untouched(self):
        h = self.h
        h.kube.fail_secret = True
        with self.assertRaises(DependencyError):
            h.notifier.save(settings())
        h.kube.fail_secret = False
        self.assertEqual(h.store.get_settings()["revision"], "")
        self.assertEqual(h.store.get_settings()["cfg"]["channels"], [])

    def test_a_failing_database_write_leaves_a_repairable_secret(self):
        h = self.h
        real = h.store.save_settings
        h.store.save_settings = lambda *a, **k: (_ for _ in ()).throw(SettingsConflict("x"))
        with self.assertRaises(ValueError):
            h.notifier.save(settings())
        h.store.save_settings = real
        self.assertEqual(h.store.get_settings()["cfg"]["channels"], [])           # the row did not change
        self.assertIn("aaaaaaaa.url", h.webhooks.read()[0])                       # the key is there (orphan) ...
        h.notifier.save({"channels": []})                                          # ... and the next save removes it
        self.assertEqual(h.webhooks.read()[0], {})

    def test_revision_conflict_and_cas(self):
        h = self.h
        first = h.notifier.save(settings())
        with self.assertRaises(ValueError) as cm:
            h.notifier.save(settings(), "stale")
        self.assertEqual(str(cm.exception), "notification settings were changed elsewhere; reload the page")
        # two writers that both read `first`: the second CAS fails even without an explicit revision
        row = h.store.get_settings()
        h.notifier.save({**settings(), "group_window_s": 3}, first["revision"])
        with self.assertRaises(SettingsConflict):
            h.store.save_settings(row["cfg"], "zzz", row["revision"], row["secret_rv"], {})

    def test_revision_is_the_sha1_of_the_monolith_file_text(self):
        h = self.h
        out = h.notifier.save(settings())
        full = h.svc._with_secrets(out["settings"], h.webhooks.read()[0])               # the settings as the monolith's file would hold them
        self.assertEqual(out["revision"], hashlib.sha1((json.dumps(full, indent=2) + "\n").encode()).hexdigest()[:12])
        self.assertEqual(out["revision"], revision_of(full))
        out2 = h.notifier.save({"channels": [{**c, "name": "Renamed"} for c in out["settings"]["channels"]], "rules": out["settings"]["rules"], "enabled": True,
                                "group_window_s": 0, "max_per_minute": 60, "input_down_after_s": 10}, out["revision"])
        self.assertNotEqual(out2["revision"], out["revision"])

    def test_nothing_secret_in_the_database(self):
        h = self.h
        h.notifier.save({"channels": [{"type": "teams", "name": "T", "url": TEAMS}, {"type": "slack", "name": "S", "url": SLACK},
                                      {"type": "telegram", "name": "G", "bot_token": TOKEN, "chat_id": "-100"}]})
        rows = json.dumps([h.store.q(f"SELECT * FROM {t}") for t in ("settings", "deliveries", "pending", "windows", "channel_stats", "dead_letter", "runtime_status")], default=str)
        for secret in ("SECRETSIG", "XXXXXXXXXXXXXXXXXXXXXXXX", TOKEN, "AAHdqTcvCH1vGWJxfSeofSAs0K5PALDsawQ"):
            self.assertNotIn(secret, rows)
        fp = h.store.get_settings()["secret_fp"]
        self.assertEqual(len(fp), 3)
        self.assertTrue(all(len(v) == 16 for v in fp.values()))
        hint = [c["hint"] for c in h.notifier.public()["settings"]["channels"]]
        self.assertEqual(hint[1], "hooks.slack.com/…XXXX")

    def test_removing_a_channel_removes_its_secret_key(self):
        h = self.h
        out = h.notifier.save({"channels": [{"type": "teams", "name": "T", "url": TEAMS}, {"type": "slack", "name": "S", "url": SLACK}]})
        self.assertEqual(len(h.webhooks.read()[0]), 2)
        keep = out["settings"]["channels"][:1]
        h.notifier.save({"channels": keep}, out["revision"])
        self.assertEqual(list(h.webhooks.read()[0].values()), [TEAMS])

    def test_the_public_view_has_the_monolith_keys_in_order(self):
        pub = self.h.notifier.public()
        self.assertEqual(list(pub), ["settings", "revision", "load_error", "path", "default_instance", "catalog", "log", "stats", "heartbeat", "inputs_down", "dropped"])
        self.assertEqual(list(pub["settings"]), ["enabled", "instance_name", "public_url", "input_down_after_s", "group_window_s", "max_per_minute", "heartbeat_url",
                                                 "heartbeat_interval_s", "channels", "rules"])
        self.assertEqual(pub["default_instance"], "testhost")
        self.assertEqual(pub["path"], f"postgresql:{self.h.schema}.settings")
        saved = self.h.notifier.save({"channels": [{"type": "telegram", "name": "G", "bot_token": TOKEN, "chat_id": "-100", "thread_id": "5"}]})
        self.assertEqual(list(saved["settings"]["channels"][0]), ["id", "type", "name", "enabled", "chat_id", "thread_id", "hint", "configured"])

    def test_import_keeps_the_legacy_revision(self):
        h = self.h
        raw = json.dumps(normalise(settings(), {}), indent=2) + "\n"
        out = h.svc.import_file(raw)
        self.assertEqual(out["revision"], hashlib.sha1(raw.encode()).hexdigest()[:12])
        self.assertEqual(h.webhooks.read()[0], {"aaaaaaaa.url": SLACK})
        with self.assertRaises(ValueError):
            h.svc.import_file(json.dumps({"channels": [{"type": "teams", "name": "x", "url": "https://evil.example.com"}]}))

    def test_test_message_logs_a_delivery_and_raises_with_the_monolith_text(self):
        h = self.h
        h.notifier.save(settings())
        self.assertEqual(h.notifier.test({"id": "aaaaaaaa", "type": "slack", "name": "NOC"}), {"ok": True})
        self.assertEqual(h.notifier.log[-1]["title"], "Test notification")
        self.assertEqual(len(h.sent), 1)
        h.fail = [DeliveryError("HTTP 404: no_service", retry=False)]
        with self.assertRaises(ValueError) as cm:
            h.notifier.test({"id": "aaaaaaaa", "type": "slack", "name": "NOC"})
        self.assertEqual(str(cm.exception), "Slack rejected the test: HTTP 404: no_service")
        self.assertEqual(h.notifier.log[-1]["status"], "failed")
        self.assertEqual(h.store.stats()["aaaaaaaa"], {"sent": 1, "failed": 1, "last_ok": h.store.stats()["aaaaaaaa"]["last_ok"], "last_error": "HTTP 404: no_service",
                                                       "last_error_at": h.store.stats()["aaaaaaaa"]["last_error_at"]})
        with self.assertRaises(ValueError):
            h.notifier.test({"type": "slack", "name": "new", "url": "http://hooks.slack.com/services/a"})

    def test_test_message_is_never_claimed_by_the_leader(self):
        h = self.h
        h.notifier.save(settings())
        h.notifier.test({"id": "aaaaaaaa", "type": "slack", "name": "NOC"})
        self.assertEqual(h.store.queued_channels(), [])


if __name__ == "__main__":
    unittest.main()
