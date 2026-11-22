"""The source composition (design 4.4, 7.1): the selection is a COPY of the notifier's; compare it with notification_service.feeds on a grid."""
from __future__ import annotations

import sys
import unittest
from pathlib import Path

from health_service import crmap, selection
from health_service.selection import SourceFeed, compose, select

from .fakes import cr

ROOT = Path(__file__).resolve().parents[3]
NOW = 10_000.0


def probe_entry(published=NOW, **kw):
    return {"engine_hint": "probe", "active": True, "shadow": False, "published_at": published, "status": "running", "pod": "p1", "pod_uid": "u", "node": "n1",
            "cr_name": "c", "boot": "b", "name": "Ch", "enabled": True, "metrics": {"bitrate_bps": 5}, "receiver_pid": 12, **kw}


def legacy_entry(polled=NOW, **kw):
    return {"engine_hint": "legacy", "polled_at": polled, "status": "running", "name": "Ch", "enabled": True, "metrics": {"bitrate_bps": 5}, **kw}


class Select(unittest.TestCase):
    def test_kinds(self):
        probe_cr = cr("c", "s", record="probe", engine="probe")
        legacy_cr = cr("c", "s")
        args = (NOW, 10.0, 10.0)
        self.assertEqual(select(probe_cr, probe_entry(), True, *args), "probe")
        self.assertEqual(select(probe_cr, probe_entry(published=NOW - 11), True, *args), "restarting")
        self.assertEqual(select(probe_cr, probe_entry(active=False), True, *args), "restarting")
        self.assertEqual(select(probe_cr, probe_entry(shadow=True), True, *args), "restarting")
        self.assertEqual(select(probe_cr, None, True, *args), "restarting")
        self.assertEqual(select(legacy_cr, legacy_entry(), True, *args), "legacy")
        self.assertEqual(select(legacy_cr, legacy_entry(), False, *args), "frozen")
        self.assertEqual(select(legacy_cr, legacy_entry(polled=NOW - 11), True, *args), "frozen")
        self.assertEqual(select(legacy_cr, None, True, *args), "frozen")
        self.assertEqual(select(legacy_cr, probe_entry(), True, *args), "frozen")      # a probe entry never answers for a legacy-record source

    def test_equal_to_the_notifier_selection_on_a_grid(self):
        sys.path.insert(0, str(ROOT / "services" / "notification-service" / "src"))
        try:
            from notification_service.feeds import Feeds
        except Exception as exc:                                  # noqa: BLE001
            self.skipTest(f"notification_service is not importable: {exc}")
        finally:
            sys.path.pop(0)
        grid = 0
        for record in (None, "probe", "legacy"):
            for engine in (None, "probe", "legacy"):
                for enabled in (True, False):
                    for entry in (None, probe_entry(), probe_entry(published=NOW - 11), probe_entry(active=False), probe_entry(shadow=True), legacy_entry(),
                                  legacy_entry(polled=NOW - 11)):
                        for bridge_ok in (True, False):
                            c = cr("c", "s", record=record, engine=engine, enabled=enabled)
                            f = Feeds(10.0, 10.0, clock=lambda: NOW)
                            f.set_crs([c])
                            if entry is not None:
                                f.on_state("c", entry)
                            f.set_kv(True, True)
                            f.on_bridge({"ok": bridge_ok, "polled_at": NOW})
                            theirs = f.streams()[0]
                            their_kind = "frozen" if theirs.get("frozen") else "restarting" if theirs.get("status") == "restarting" else "serve"
                            kind = select(c, entry, bridge_ok, NOW, 10.0, 10.0)
                            self.assertEqual(their_kind, "serve" if kind in ("probe", "legacy") else kind, (record, engine, enabled, entry, bridge_ok))
                            grid += 1
        self.assertGreater(grid, 200)


class Compose(unittest.TestCase):
    def feed(self):
        f = SourceFeed(clock=lambda: NOW)
        f.on_bridge({"ok": True, "polled_at": NOW})
        return f

    def test_order_by_position_then_name_and_only_crs_with_a_source_id(self):
        f = self.feed()
        crs = [cr("b", "B", position=2), cr("a", "A", position=2), cr("c", "C", position=1), {"metadata": {"name": "z"}, "spec": {}}]
        self.assertEqual([r["id"] for r in compose(crs, f, NOW)], ["C", "A", "B"])

    def test_disabled_and_unknown_handling(self):
        f = self.feed()
        rows = compose([cr("a", "A", enabled=False), cr("b", "B", record="probe", engine="probe")], f, NOW)
        self.assertEqual(rows[0]["public"]["status"], "disabled")
        self.assertEqual(rows[0]["kind"], "disabled")
        self.assertEqual(rows[1]["public"]["status"], "restarting")
        self.assertEqual(rows[1]["public"]["id"], "B")

    def test_probe_item_hides_the_internal_fields_but_the_full_row_keeps_them(self):
        f = self.feed()
        f.on_state("a", probe_entry())
        row = compose([cr("a", "A", record="probe", engine="probe")], f, NOW)[0]
        for key in selection.INTERNAL_KEYS:
            self.assertNotIn(key, row["public"])
        self.assertEqual(row["public"]["status"], "running")
        self.assertEqual(row["public"]["receiver_pid"], 12)
        self.assertEqual(row["full"]["pod"], "p1")

    def test_rcvbuf_bytes_is_part_of_the_public_item_like_legacy(self):                      # D-6
        f = self.feed()
        f.on_state("a", probe_entry(rcvbuf_bytes=268435456))
        f.on_state("l", legacy_entry(rcvbuf_bytes=268435456, socket_drops_total=3))
        rows = compose([cr("a", "A", record="probe", engine="probe"), cr("l", "L")], f, NOW)
        self.assertEqual([r["kind"] for r in rows], ["probe", "legacy"])
        for row in rows:
            self.assertEqual(row["public"]["rcvbuf_bytes"], 268435456)
        self.assertNotIn("rcvbuf_bytes", selection.INTERNAL_KEYS)
        self.assertEqual(rows[1]["public"]["socket_drops_total"], 3)

    def test_a_frozen_legacy_source_is_served_with_its_last_entry(self):
        f = SourceFeed(clock=lambda: NOW)
        f.on_bridge({"ok": False, "polled_at": NOW - 100})
        f.on_state("a", legacy_entry(polled=NOW - 100))
        row = compose([cr("a", "A")], f, NOW)[0]
        # cycle 23 C1: served with its last entry, but a "running" status 100 s old is "unresponsive" (monolith receiver.py rule, > 5 s)
        self.assertEqual((row["kind"], row["public"]["status"]), ("frozen", "unresponsive"))
        self.assertEqual(row["public"]["error"], selection.UNRESPONSIVE_ERROR)
        self.assertGreaterEqual(row["public"]["snapshot_age_s"], 100)
        row = compose([cr("nobody", "N")], f, NOW)[0]
        self.assertEqual(row["public"]["status"], "restarting")

    def test_frozen_entry_turns_unresponsive_only_after_five_seconds(self):          # cycle 23 C1
        for polled, legacy_age, expected in ((NOW - 3, 1.0, "running"), (NOW - 4, 1.5, "unresponsive"), (NOW - 30, 0.2, "unresponsive")):
            with self.subTest(polled=polled, legacy_age=legacy_age):
                f = SourceFeed(clock=lambda: NOW)
                f.on_bridge({"ok": False, "polled_at": polled})
                f.on_state("a", legacy_entry(polled=polled, snapshot_age_s=legacy_age))
                row = compose([cr("a", "A")], f, NOW)[0]
                self.assertEqual((row["kind"], row["public"]["status"]), ("frozen", expected))
                self.assertEqual(row["public"]["snapshot_age_s"], round(legacy_age + NOW - polled, 2))
        f = SourceFeed(clock=lambda: NOW)
        f.on_bridge({"ok": False, "polled_at": NOW - 60})
        f.on_state("a", legacy_entry(polled=NOW - 60, status="failed", error="boom"))
        row = compose([cr("a", "A")], f, NOW)[0]
        self.assertEqual((row["public"]["status"], row["public"]["error"]), ("failed", "boom"))     # only "running" is re-labelled

    def test_snapshot_age_for_live_entries(self):                                      # cycle 23 C2
        f = self.feed()
        f.on_state("a", probe_entry(published=NOW - 1.5))
        f.on_state("l", legacy_entry(polled=NOW - 2, snapshot_age_s=0.4))
        rows = compose([cr("a", "A", record="probe", engine="probe"), cr("l", "L")], f, NOW)
        self.assertEqual([(r["kind"], r["public"]["status"], r["public"]["snapshot_age_s"]) for r in rows],
                         [("probe", "running", 1.5), ("legacy", "running", 2.4)])

    def test_operator_status_is_carried(self):
        f = self.feed()
        row = compose([cr("a", "A", record="probe", engine="probe", status={"phase": "Unschedulable", "reason": "NoFit", "podName": "p", "nodeName": "n1",
                                                                              "restarts": {"count": 2}, "conditions": [{"type": "Resized"}]})], f, NOW)[0]
        self.assertEqual((row["phase"], row["reason"], row["pod_name"], row["node_name"], row["container_restarts"]), ("Unschedulable", "NoFit", "p", "n1", 2))


class CrMap(unittest.TestCase):
    SPECS = [{"sourceId": "a", "displayName": "A", "url": "srt://h:1", "interface": "bond0", "enabled": True, "expectedBitrateBps": 5, "captureSeconds": 30, "position": 1,
              "limits": {"bitrateTolerancePercent": 10, "dfMs": 5, "pcrJitterMs": 3, "pcrAccuracyAlarm": False},
              "link": {"mode": "listener", "latencyMs": 120, "encryptionBits": 128, "ristBufferMs": 7, "passphraseSecretRef": {"name": "s"}}},
             {"sourceId": "b"}, {"sourceId": "c", "enabled": False, "limits": {}, "link": {}}]

    def test_equal_to_source_registry_crmap(self):
        sys.path.insert(0, str(ROOT / "services" / "source-registry" / "src"))
        try:
            from source_registry import crmap as theirs
        except Exception as exc:                                  # noqa: BLE001
            self.skipTest(f"source_registry is not importable: {exc}")
        finally:
            sys.path.pop(0)
        for spec in self.SPECS:
            with self.subTest(spec["sourceId"]):
                self.assertEqual(crmap.public_config(spec), theirs.public_view(theirs.from_spec(spec)))

    def test_public_config_hides_the_passphrase_and_says_whether_one_is_set(self):
        pub = crmap.public_config(self.SPECS[0])
        self.assertNotIn("passphrase", pub)
        self.assertTrue(pub["passphrase_set"])
        self.assertFalse(crmap.public_config(self.SPECS[1])["passphrase_set"])


if __name__ == "__main__":
    unittest.main()
