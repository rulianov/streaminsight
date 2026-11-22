"""Cycle 23: the containerised counterparts of the W1/W2 changes.

- The LiveSource mapping copies (source-registry, probe-worker, health-service) carry the two new input settings, write them to the
  CR spec only when they differ from the defaults (so the current CRD, which does not list them, still round-trips default inputs),
  and all three copies agree.
- notification-service matches rules on upper-case codes and its vendored notifier equals the monolith's (A6).
"""
from __future__ import annotations

import importlib
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
for service, package in (("source-registry", "source_registry"), ("probe-worker", "probe_worker"),
                         ("health-service", "health_service"), ("notification-service", "notification_service")):
    path = str(ROOT / "services" / service / "src")
    if path not in sys.path:
        sys.path.append(path)


def _module(name):
    try:
        return importlib.import_module(name)
    except ImportError:  # a service dependency (kubernetes, psycopg, nats) is not installed here
        return None


registry = _module("source_registry.crmap")
probe = _module("probe_worker.crmap")
health = _module("health_service.crmap")
vendored = _module("notification_service.notify_vendored")


@unittest.skipUnless(registry, "source_registry is not importable")
class CrMapping(unittest.TestCase):
    def item(self, **extra):
        return registry.full_item({"id": "a", "name": "A", "url": "udp://239.1.1.1:5000", **extra})

    def test_defaults_stay_out_of_the_spec_and_come_back(self):
        spec = registry.to_spec(self.item(), 0, None)
        self.assertNotIn("pcrRepetitionLimitMs", spec["limits"])
        self.assertNotIn("psiProfile", spec["limits"])
        back = registry.from_spec(spec)
        self.assertEqual((back["pcr_repetition_limit_ms"], back["psi_profile"]), (40.0, "atsc"))
        self.assertTrue(registry.public_equal(back, self.item()))

    def test_non_default_settings_round_trip(self):
        item = self.item(pcr_repetition_limit_ms=100.0, psi_profile="dvb")
        spec = registry.to_spec(item, 3, None)
        self.assertEqual((spec["limits"]["pcrRepetitionLimitMs"], spec["limits"]["psiProfile"]), (100.0, "dvb"))
        self.assertTrue(registry.public_equal(registry.from_spec(spec), item))
        self.assertEqual(registry.storable_problem({**item, "psi_profile": 7}), "psi_profile must be text")

    @unittest.skipUnless(probe and health, "probe_worker / health_service are not importable")
    def test_the_three_copies_agree(self):
        for extra in ({}, {"pcr_repetition_limit_ms": 100.0}, {"psi_profile": "dvb"}):
            spec = registry.to_spec(self.item(**extra), 0, None)
            expected = registry.from_spec(spec)
            with self.subTest(extra=extra):
                self.assertEqual(probe.spec_to_legacy(spec), expected)
                got = health.from_spec(spec)
                self.assertEqual({k: got[k] for k in ("pcr_repetition_limit_ms", "psi_profile")},
                                 {k: expected[k] for k in ("pcr_repetition_limit_ms", "psi_profile")})


@unittest.skipUnless(vendored, "notification_service is not importable")
class VendoredNotifier(unittest.TestCase):
    def test_vendored_catalogue_and_rule_migration_match_the_monolith(self):
        from streamscope import notify
        self.assertEqual(vendored.ALARMS, notify.ALARMS)
        settings = {"channels": [{"id": "aaaaaaaa", "type": "slack", "name": "NOC",
                                  "url": "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"}],
                    "rules": [{"name": "r", "channels": ["aaaaaaaa"], "codes": ["CC_error", "pid_error"]}]}
        self.assertEqual(vendored.normalise(settings, {})["rules"][0]["codes"], ["CC_ERROR", "PID_ERROR"])
        self.assertEqual(notify.normalise(settings, {})["rules"][0]["codes"], ["CC_ERROR", "PID_ERROR"])


if __name__ == "__main__":
    unittest.main()
