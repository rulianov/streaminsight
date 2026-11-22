"""Cycle 23 W3: store and SCTE-35 API (U5 index, fields=summary, incremental since, gzip; U6 facets over one base; U7 truncation flag;
A12 out/in from the segmentation type and MID expansion). Stdlib only: a real Store on a temporary SQLite behind the real ApiHandler."""
from __future__ import annotations

import base64
import gzip
import http.client
import json
import tempfile
import threading
import time
import unittest
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import psi
from streamscope.app import GZIP_MIN_BYTES, ApiHandler
from streamscope.psi import SEGMENTATION_IN, SEGMENTATION_OUT, SEGMENTATION_TYPES, decode_scte35, scte35_brief, scte35_direction
from streamscope.store import Store

ROOT = Path(__file__).resolve().parents[2]
TIME_SIGNAL = base64.b64decode("/DA0AAAAAAAA///wBQb+cr0AUAAeAhxDVUVJSAAAjn/PAAGlmbAICAAAAAAsoKGKNAIAmsnRfg==")   # SCTE 35 sample 14.2, 0x34
SPLICE_INSERT = bytes.fromhex("fc302000000000000000fff00f05000000007ffffe014973d8000c000000004da818e9")
SUMMARY_KEYS = {"id", "ts", "stream_id", "command", "pid", "event_id", "out", "out_source", "immediate", "pts_s", "pts", "preroll_s",
                "duration_s", "auto_return", "segmentation", "stream_time_s", "packet", "crc_ok"}


def live_event(section: bytes, ts: float, pid: int = 500) -> dict:
    event = decode_scte35(section)
    event.update({"pid": pid, "program_number": 1, "packet": 1234, "byte_offset": 1234 * 188, "stream_time_s": 12.5, "timestamp": ts,
                  "raw_hex": section.hex()})
    event["summary"] = {**psi.scte35_summary(event), "preroll_s": 4.0}
    return event


def segmentation_event(type_id: int, ts: float, command: str = "time_signal") -> dict:
    return {"command": command, "pid": 500, "timestamp": ts, "detail": {}, "crc_ok": True,
            "descriptors": [{"tag": 2, "segmentation_type_id": type_id, "segmentation_type_hex": f"0x{type_id:02X}",
                             "segmentation_type": SEGMENTATION_TYPES.get(type_id, "Reserved")}]}


class Server:
    def __init__(self, store: Store) -> None:
        handler = type("H", (ApiHandler,), {"manager": type("M", (), {"store": store, "settings": {}})()})
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        self.httpd.daemon_threads = True
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def get(self, path: str, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.httpd.server_address[1], timeout=30)
        conn.request("GET", path, headers=headers or {})
        r = conn.getresponse()
        body = r.read()
        conn.close()
        return r.status, {k.lower(): v for k, v in r.getheaders()}, body

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


class Base(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="c23w3-"))
        self.store = Store(self.tmp / "s.db")
        self.server = Server(self.store)
        self.now = time.time()

    def tearDown(self) -> None:
        self.server.close()

    def seed(self, n: int, start: float | None = None) -> None:
        start = self.now - n if start is None else start
        for i in range(n):
            section = TIME_SIGNAL if i % 4 else SPLICE_INSERT
            self.store.scte35(["sports1", "la"][i % 2], live_event(section, start + i, pid=[500, 1010, 111][i % 3]))

    def json(self, path: str, status: int = 200):
        code, headers, body = self.server.get(path)
        self.assertEqual(code, status, body[:300])
        return json.loads(body), headers


class Indexes(Base):
    def plan(self, sql: str, args: tuple) -> str:
        return " | ".join(r[-1] for r in self.store.db.execute("EXPLAIN QUERY PLAN " + sql, args).fetchall())

    def test_list_queries_use_the_new_indexes(self):
        base = "SELECT * FROM scte35 WHERE ts>=? AND ts<=?{} ORDER BY ts DESC, id ASC LIMIT ?"
        self.assertIn("USING INDEX scte35_ts", self.plan(base.format(""), (0, 1e12, 10)))
        self.assertIn("USING INDEX scte35_stream_ts", self.plan(base.format(" AND stream_id=?"), (0, 1e12, "sports1", 10)))
        self.assertIn("USING INDEX scte35_command_ts", self.plan(base.format(" AND command=?"), (0, 1e12, "time_signal", 10)))
        for plan in (self.plan(base.format(""), (0, 1e12, 10)), self.plan(base.format(" AND stream_id=?"), (0, 1e12, "x", 10))):
            self.assertNotIn("TEMP B-TREE", plan)              # the index order is the answer order: no sort

    def test_indexes_are_created_on_an_existing_database(self):
        self.store.db.execute("DROP INDEX scte35_ts")
        self.store.db.commit()
        again = Store(self.tmp / "s.db")
        names = {r[0] for r in again.db.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='scte35'")}
        self.assertTrue({"scte35_ts", "scte35_stream_ts", "scte35_command_ts"} <= names)


class Summary(Base):
    def test_summary_rows_carry_only_the_documented_keys_and_match_the_full_rows(self):
        self.seed(40)
        full, _ = self.json("/api/scte35?limit=50")
        brief, _ = self.json("/api/scte35?limit=50&fields=summary")
        self.assertEqual([r["id"] for r in brief], [r["id"] for r in full])
        for b, f in zip(brief, full):
            self.assertLessEqual(set(b), SUMMARY_KEYS)
            self.assertEqual(b, scte35_brief(f))
            self.assertEqual((b["ts"], b["stream_id"], b["command"]), (f["ts"], f["stream_id"], f["data"]["command"]))
        ts = next(b for b in brief if b["command"] == "time_signal")
        self.assertEqual((ts["out"], ts["out_source"], ts["segmentation"]), (True, "segmentation", "0x34 Provider Placement Opportunity Start"))
        si = next(b for b in brief if b["command"] == "splice_insert")
        self.assertEqual((si["out"], si["out_source"]), (True, "splice_insert"))
        self.assertLess(len(json.dumps(brief)), len(json.dumps(full)) / 2)

    def test_bad_fields_is_400_and_empty_means_full(self):
        self.seed(3)
        self.json("/api/scte35?fields=everything", 400)
        rows, _ = self.json("/api/scte35?fields=")
        self.assertIn("data", rows[0])

    def test_incremental_since_returns_only_newer_rows(self):
        self.seed(30)
        rows, _ = self.json("/api/scte35?fields=summary")
        newest = rows[0]["ts"]
        self.store.scte35("sports1", live_event(TIME_SIGNAL, newest + 5))
        fresh, _ = self.json(f"/api/scte35?fields=summary&since={newest}")
        self.assertEqual([r["ts"] for r in fresh], [newest + 5, newest])        # since is inclusive: the client merges by id

    def test_one_event_by_id(self):
        self.seed(3)
        rows, _ = self.json("/api/scte35?fields=summary")
        item, _ = self.json(f"/api/scte35/{rows[1]['id']}")
        self.assertEqual(list(item), ["id", "ts", "stream_id", "command", "event_id", "pts_time", "data"])
        self.assertEqual(item["data"]["raw_hex"], (TIME_SIGNAL if rows[1]["command"] == "time_signal" else SPLICE_INSERT).hex())
        missing, _ = self.json("/api/scte35/999999", 404)
        self.assertEqual(missing, {"error": "SCTE-35 event not found"})
        self.assertEqual(self.server.get("/api/scte35/abc")[0], 404)

    def test_out_of_network_filter_uses_the_direction(self):
        for i, type_id in enumerate((0x34, 0x35, 0x01, 0x22, 0x23)):
            self.store.scte35("s", segmentation_event(type_id, self.now - 10 + i))
        out, _ = self.json("/api/scte35?out_of_network=1&fields=summary")
        back, _ = self.json("/api/scte35?out_of_network=0&fields=summary")
        self.assertEqual(sorted(r["segmentation"][:4] for r in out), ["0x22", "0x34"])
        self.assertEqual(sorted(r["segmentation"][:4] for r in back), ["0x01", "0x23", "0x35"])


class Truncation(Base):
    def test_flag_when_the_candidate_scan_did_not_fill_the_limit(self):
        self.seed(30)
        old = Store.SCTE_CANDIDATES
        Store.SCTE_CANDIDATES = 10
        try:
            _, headers = self.json("/api/scte35?pid=500&limit=100")
            self.assertEqual(headers.get("x-si-truncated"), "1")
            _, headers = self.json("/api/scte35?pid=500&limit=2")          # the limit was filled: nothing unseen matters
            self.assertIsNone(headers.get("x-si-truncated"))
            _, headers = self.json("/api/scte35?limit=100")                # no post filter: plain LIMIT
            self.assertIsNone(headers.get("x-si-truncated"))
        finally:
            Store.SCTE_CANDIDATES = old


class Gzip(Base):
    def test_large_answers_are_gzipped_when_accepted(self):
        self.seed(60)
        plain = self.server.get("/api/scte35")
        self.assertGreater(len(plain[2]), GZIP_MIN_BYTES)
        self.assertIsNone(plain[1].get("content-encoding"))
        self.assertEqual(plain[1].get("vary"), "Accept-Encoding")
        for accept, gz in (("gzip", True), ("gzip, deflate, br", True), ("br;q=1.0, gzip;q=0.8", True), ("gzip;q=0", False),
                           ("deflate", False), ("identity", False)):
            with self.subTest(accept=accept):
                status, headers, body = self.server.get("/api/scte35", {"Accept-Encoding": accept})
                self.assertEqual(status, 200)
                self.assertEqual(headers.get("content-encoding"), "gzip" if gz else None)
                self.assertEqual(gzip.decompress(body) if gz else body, plain[2])
                self.assertEqual(int(headers["content-length"]), len(body))

    def test_small_answers_stay_plain(self):
        self.seed(2)
        status, headers, body = self.server.get("/api/scte35?fields=summary", {"Accept-Encoding": "gzip"})
        self.assertLess(len(body), GZIP_MIN_BYTES)
        self.assertIsNone(headers.get("content-encoding"))
        self.assertIsNone(headers.get("vary"))


class Facets(Base):
    def reference(self) -> dict:
        """The old Python loop over EVERY row (newest first), i.e. what U6 asks for."""
        pids, labels = Counter(), Counter()
        for (data,) in self.store.db.execute("SELECT data FROM scte35 ORDER BY ts DESC, id ASC"):
            event = json.loads(data)
            if event.get("pid") is not None:
                pids[event["pid"]] += 1
            labels.update(Store._scte_labels(event))
        return {"pids": [{"pid": p, "count": c} for p, c in sorted(pids.items())],
                "segmentation_types": [{"label": label, "count": c} for label, c in labels.most_common()]}

    def test_all_four_counts_cover_every_row(self):
        self.seed(5100)                                                   # more than the old 5 000-event base
        facets, _ = self.json("/api/scte35/facets")
        total = sum(s["count"] for s in facets["streams"])
        self.assertEqual(total, 5100)
        self.assertEqual(sum(c["count"] for c in facets["commands"]), total)
        self.assertEqual(sum(p["count"] for p in facets["pids"]), total)
        self.assertEqual(sum(s["count"] for s in facets["segmentation_types"]), 3825)   # one descriptor per time_signal (3 of 4)
        self.assertEqual({k: facets[k] for k in ("pids", "segmentation_types")}, self.reference())

    def test_json1_path_equals_the_python_loop_on_odd_rows(self):
        self.seed(8)
        odd = [{"pid": 1010.0}, {"pid": True}, {"pid": 2 ** 40}, {"pid": None}, {"descriptors": None}, {"descriptors": {}},
               {"descriptors": [{"tag": 2}, {"tag": 2, "segmentation_type_hex": "0x01"}, {"tag": "2", "segmentation_type": "x"},
                                {"tag": 2, "segmentation_type_hex": 5, "segmentation_type": None}]},
               {"descriptors": [{"tag": 2, "segmentation_type_hex": "0x34", "segmentation_type": "a\u0000b é \U0001f600"}] * 2},
               {"descriptors": [{"tag": 2.0, "segmentation_type_hex": "0x35", "segmentation_type": "float tag"}]}]
        for i, extra in enumerate(odd):
            self.store.scte35("odd", {**segmentation_event(0x34, self.now + i), **extra})
        facets, _ = self.json("/api/scte35/facets")
        self.assertEqual({k: facets[k] for k in ("pids", "segmentation_types")}, self.reference())

    def test_non_object_rows_fail_like_before(self):
        self.seed(3)
        self.store.db.execute("INSERT INTO scte35(ts,stream_id,command,data) VALUES(?,?,?,?)", (self.now, "x", "y", "[1]"))
        self.store.db.commit()
        with self.assertRaises(AttributeError):
            self.store.scte35_facets()

    def test_the_answer_is_cached_until_the_table_changes(self):
        self.seed(10)
        first = self.store.scte35_facets()
        self.store.db.execute("UPDATE scte35 SET stream_id='zzz'")           # not something the app does: proves the cache is used
        self.store.db.commit()
        self.assertEqual(self.store.scte35_facets(), first)
        self.store.scte35("new", live_event(TIME_SIGNAL, self.now + 100))
        self.assertIn("new", [s["stream_id"] for s in self.store.scte35_facets()["streams"]])

    def test_equal_counts_order_by_name_descending(self):
        for i, stream in enumerate(["b", "a", "c", "a", "b", "c"]):
            self.store.scte35(stream, segmentation_event(0x34, self.now + i))
        facets, _ = self.json("/api/scte35/facets")
        self.assertEqual([s["stream_id"] for s in facets["streams"]], ["c", "b", "a"])


class Direction(unittest.TestCase):
    def test_every_segmentation_type(self):
        for type_id in range(256):
            with self.subTest(type_id=hex(type_id)):
                out, source = scte35_direction(segmentation_event(type_id, 0))
                expected = True if type_id in SEGMENTATION_OUT else False if type_id in SEGMENTATION_IN else None
                self.assertEqual((out, source), (expected, "segmentation" if expected is not None else None))
        self.assertEqual(sorted(SEGMENTATION_OUT), [0x10, 0x20, 0x22, 0x30, 0x32, 0x34, 0x36, 0x38, 0x3A, 0x40, 0x44, 0x46])

    def test_hex_only_descriptors_and_first_directional_descriptor_wins(self):
        event = {"command": "time_signal", "descriptors": [{"tag": 2, "segmentation_type_hex": "0x01"},
                                                           {"tag": 2, "segmentation_type_hex": "0x35"},
                                                           {"tag": 2, "segmentation_type_hex": "0x34"}]}
        self.assertEqual(scte35_direction(event), (False, "segmentation"))

    def test_splice_insert_flag_wins_and_odd_values_are_safe(self):
        event = {**segmentation_event(0x34, 0, "splice_insert"), "detail": {"out_of_network": False}}
        self.assertEqual(scte35_direction(event), (False, "splice_insert"))
        for odd in (None, [], "x", {"detail": [1]}, {"descriptors": "abc"}, {"descriptors": [None, 3, {"tag": 2, "segmentation_type_hex": "zz"}]}):
            self.assertEqual(scte35_direction(odd), (None, None))
            self.assertIsInstance(scte35_brief({"id": 1, "ts": 0, "stream_id": "s", "command": "c", "data": odd}), dict)

    def test_decoded_time_signal_summary_has_the_direction(self):
        summary = psi.scte35_summary(decode_scte35(TIME_SIGNAL))
        self.assertEqual((summary["out_of_network"], summary["out_source"]), (True, "segmentation"))


class Mid(unittest.TestCase):
    def test_mid_upid_is_expanded(self):
        from streamscope.psi import _mid_upids
        items = _mid_upids(bytes([0x03, 3]) + b"ABC" + bytes([0x0A, 2, 0x12, 0x34]) + bytes([0x0F, 9]) + b"short")
        self.assertEqual([(i["upid_type_name"], i.get("upid"), i["upid_hex"]) for i in items],
                         [("Ad-ID", "ABC", "414243"), ("EIDR", None, "1234"), ("URI", None, b"short".hex())])
        self.assertEqual(items[2]["decode_error"], "truncated MID item")


class Vendored(unittest.TestCase):
    def test_scte35_service_copy_is_current(self):
        import importlib.util
        tool = ROOT / "services/scte35-service/tools/vendor_brief.py"
        spec = importlib.util.spec_from_file_location("vendor_brief", tool)
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        current = (ROOT / "services/scte35-service/src/scte35_service/brief_vendored.py").read_text()
        self.assertEqual(current, module.render((ROOT / "src/streamscope/psi.py").read_text()))


if __name__ == "__main__":
    unittest.main()
