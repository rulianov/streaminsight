"""2.10.0 acceptance checks C1, C2 and D1 to D4 on the single-process application: nothing is cut, and the server filters
Records and CSV by the same rules as the page."""
import csv
import io
import json
import tempfile
import threading
import time
import unittest
import urllib.parse
import urllib.request
from collections import Counter
from http.server import ThreadingHTTPServer
from pathlib import Path

from streamscope import history, notify, tr101290
from streamscope.app import ExtApiHandler
from streamscope.monitor import MonitorManager
from streamscope.store import Store

INSERT = "INSERT INTO alarms(ts,stream_id,priority,code,message,pid,value) VALUES(?,?,?,?,?,?,NULL)"


class ApiTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.store = Store(Path(cls.tmp.name) / "t.db")
        cls.now = int(time.time())
        rows = []
        for code, (urgency, _label) in notify.ALARMS.items():
            rows.append((cls.now - 5000, "ch-a", urgency, code, f"{code} detected", 101))
        # many separate alarms of one viewer type, so that the old list would be cut before any technical one
        rows += [(cls.now - 100_000 - k * 60, "ch-b", 1, "SILENT_AUDIO", "No sound on the audio", 202) for k in range(2500)]
        rows += [(cls.now - 900_000, "ch-b", 1, "CC_ERROR", "a word that is in one old message: xylophone 100%_done", 300)]
        cls.store.db.executemany(INSERT, rows)
        cls.store.db.commit()
        cls.rows = rows
        manager = MonitorManager.__new__(MonitorManager)
        manager.store, manager.workers = cls.store, {}
        manager.settings = {"access_log": False, "streams": [{"id": "ch-a", "name": "Test A"}]}
        handler = type("H", (ExtApiHandler,), {"manager": manager, "log_message": lambda *a: None})
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), handler)
        threading.Thread(target=cls.httpd.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.tmp.cleanup()

    def open(self, path, **query):
        url = f"http://127.0.0.1:{self.httpd.server_address[1]}{path}?" + urllib.parse.urlencode(query)
        return urllib.request.urlopen(url, timeout=30)

    def get(self, path, **query):
        with self.open(path, **query) as r:
            return json.loads(r.read())

    def csv(self, **query):
        with self.open("/api/alarms/export.csv", **{"since": self.now - 30 * 86400, "until": self.now + 1, **query}) as r:
            total = int(r.headers["X-Total-Count"])
            rows = list(csv.DictReader(io.StringIO(r.read().decode())))
        self.assertEqual(len(rows), total)
        return rows

    def window(self, **more):
        return {"since": self.now - 30 * 86400, "until": self.now + 1, **more}

    def records(self, **query):
        return self.get("/api/alarms/records", **self.window(limit=5000, **query))

    def test_every_alarm_is_listed(self):            # D1
        doc = self.get("/api/alarms/episodes", **self.window(format="columns"))
        at = {name: i for i, name in enumerate(doc["columns"])}
        counts = Counter()
        for row in doc["rows"]:
            counts[doc["codes"][row[at["code"]]]] += row[at["alarms"]]
        self.assertEqual(set(counts), set(notify.ALARMS))
        self.assertEqual(counts["SILENT_AUDIO"], 2501)
        self.assertEqual(dict(counts), {code: alarms for code, alarms, _records in doc["totals"]["by_code"]})
        self.assertEqual(sum(row[at["records"]] for row in doc["rows"]), len(self.rows))
        old = self.get("/api/alarms/episodes", **self.window(limit=10))
        self.assertTrue(old["truncated"])
        self.assertEqual({"group", "tr", "priority"} - set(old["rows"][0]), set())

    def test_above_the_limit_alarms_are_joined_not_dropped(self):       # D2
        filters = {"since": self.now - 30 * 86400, "until": self.now + 1, "stream_ids": [], "codes": [], "priorities": []}
        doc = history.episodes_columns(self.store, filters, time.time(), limit=100)
        self.assertLessEqual(len(doc["rows"]), 100)
        self.assertGreater(doc["joined_s"], 0)
        at = {name: i for i, name in enumerate(doc["columns"])}
        self.assertEqual(sum(row[at["records"]] for row in doc["rows"]), len(self.rows))
        self.assertEqual(sum(row[at["alarms"]] for row in doc["rows"]), len(self.rows))
        keys = {(doc["streams"][r[at["stream"]]], doc["codes"][r[at["code"]]], r[at["pid"]]) for r in doc["rows"]}
        self.assertEqual(keys, {(r[1], r[3], r[5]) for r in self.rows})

    def test_search(self):                           # C1, C2
        def codes(text, **more):
            found = self.records(q=text, **more)
            self.assertEqual({r["alarm"] for r in self.csv(q=text, **more)}, {r["code"] for r in found["rows"]}, text)
            return {r["code"] for r in found["rows"]}
        for text in ("cc", "CC_ERROR", "1.4", "continuity", "packets missing"):
            self.assertIn("CC_ERROR", codes(text), text)
            self.assertNotIn("PCR_ACCURACY", codes(text), text)
        self.assertEqual(codes("3.1"), {"NIT_ACTUAL_ERROR", "NIT_OTHER_ERROR"})   # its old number; not 3.10
        self.assertEqual(codes("3.5"), {"SDT_ERROR", "SDT_OTHER_ERROR"})
        self.assertEqual(codes("p3"), set(tr101290.codes("P3")))
        self.assertIn("SILENT_AUDIO", codes("silent"))
        self.assertEqual(codes("xylophone"), {"CC_ERROR"})
        self.assertEqual(self.records(q="100%_done")["total"], 1)   # SQL signs are plain text
        self.assertEqual(self.records(q="%")["total"], 0)
        self.assertEqual(self.records(q="x' OR 1=1 --")["total"], 0)
        self.assertEqual(codes("test", q_streams="0:ch-a"), set(notify.ALARMS))
        periods = self.get("/api/alarms/matches", **self.window(q="xylophone cc"))["words"]
        self.assertEqual([(w["word"], [p[:3] for p in w["periods"]]) for w in periods],
                         [("xylophone", [["ch-b", "CC_ERROR", 300]]), ("cc", [])])

    def test_filters_apply_together(self):
        self.assertEqual({r["code"] for r in self.records(groups="P1", exclude_codes="CC_ERROR")["rows"]},
                         set(tr101290.codes("P1")) - {"CC_ERROR"})
        other = self.records(groups="other", pid="202")
        self.assertEqual((other["total"], {r["group"] for r in other["rows"]}), (2500, {"other"}))
        self.assertEqual(self.records(codes="CC_ERROR", pid="none")["total"], 0)
        for bad in ({"groups": "P4"}, {"pid": "x"}, {"q": "a" * 201}):
            with self.assertRaises(urllib.error.HTTPError) as caught:
                self.records(**bad)
            self.assertEqual(caught.exception.code, 400, bad)

    def test_csv_and_records_are_complete(self):     # D3, D4
        rows = self.csv(names=json.dumps({"ch-b": "Test BB"}))
        self.assertEqual(len(rows), len(self.rows))
        self.assertEqual(list(rows[0]), ["time_utc", "priority", "input", "input_name", "alarm", "pid", "message", "value",
                                         "tr_number", "tr_name", "urgency"])
        self.assertEqual({(r["input"], r["input_name"]) for r in rows}, {("ch-a", "Test A"), ("ch-b", "Test BB")})
        cc = next(r for r in rows if r["alarm"] == "CC_ERROR")
        self.assertEqual((cc["priority"], cc["tr_number"], cc["urgency"]), ("P1", "1.4", "1"))
        seen, before, added = [], "", False
        while True:
            page = self.get("/api/alarms/records", since=self.now - 30 * 86400, until=self.now + 100, limit=400,
                            codes="SILENT_AUDIO", **({"before": before} if before else {}))
            seen += [r["id"] for r in page["rows"]]
            before = page["next"]
            if not before:
                break
            if not added:                            # a new record arrives while somebody pages
                added = True
                self.store.db.execute(INSERT, (self.now + 10, "ch-b", 1, "SILENT_AUDIO", "new", 202))
                self.store.db.commit()
        self.assertEqual((len(seen), len(set(seen))), (2501, 2501))
        self.store.db.execute("DELETE FROM alarms WHERE ts=?", (self.now + 10,))
        self.store.db.commit()


if __name__ == "__main__":
    unittest.main()
