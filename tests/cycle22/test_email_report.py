"""Cycle 22 W2: report mails (notify.build_message attachments, Notifier.send_report, scheduled delivery, budget)."""
import email
import time
import unittest
from email import policy

from cycle17.fakes import FakeSMTP
from cycle22 import helpers
from streamscope import notify
from streamscope.notify import Notifier, build_message, send_email
from streamscope.reporting import periods
from streamscope.reporting import render as r
from streamscope.reporting.schedule import Scheduler

RELAY = {"type": "email", "name": "NOC mail", "host": "mail.test", "port": 25, "security": "none", "auth": "none",
         "from_addr": "alerts@corp.com", "to": "ops@corp.com", "min_interval_s": 0}


class Message(unittest.TestCase):
    def test_attachments_are_base64_parts(self):
        channel = notify.normalise_channel(RELAY, {})
        payload = {"subject": "Report", "text": "hello", "html": "<p>hello</p>",
                   "attachments": [("report-x-2026-11-20.xlsx", r.MIME["xlsx"], b"PK\x03\x04binary\x00"),
                                   ("report-x.html", "text/html", "<b>é</b>".encode())]}
        msg = email.message_from_bytes(build_message(channel, payload).as_bytes(), policy=policy.default)
        parts = list(msg.iter_attachments())
        self.assertEqual([p.get_filename() for p in parts], ["report-x-2026-11-20.xlsx", "report-x.html"])
        self.assertEqual(parts[0].get_content(), b"PK\x03\x04binary\x00")
        self.assertEqual(parts[0]["Content-Transfer-Encoding"], "base64")
        self.assertEqual(msg.get_body(("plain",)).get_content().strip(), "hello")

    def test_without_attachments_unchanged(self):
        channel = notify.normalise_channel(RELAY, {})
        payload = {"subject": "S", "text": "t", "html": "<p>t</p>"}
        msg = build_message(channel, payload)
        self.assertEqual(msg.get_content_type(), "multipart/alternative")


class Delivery(unittest.TestCase):
    def setUp(self):
        self.smtp = FakeSMTP()
        self.work = helpers.Workdir()
        sender = lambda c, p: send_email(c, p, timeout=5, smtp_override=self.smtp.target)  # noqa: E731
        self.notifier = Notifier(self.work.path / "notifications.json", lambda: [], send_email=sender, threaded=False)
        self.notifier.save({"enabled": False, "channels": [{**RELAY, "id": "eeeeeeee"}], "rules": []})
        self.m, self.svc = helpers.service(self.work.path, [helpers.stream("a")], notifier=self.notifier)
        now = time.time()
        helpers.insert_rows(self.m.store, [(now - 3 * 86400 + i * 2, "a", 5e6, 0, 0, 0, 0) for i in range(3 * 43200 - 100)])

    def tearDown(self):
        self.smtp.close()
        self.work.cleanup()

    def test_send_now_and_test_address(self):
        saved = self.svc.save("definitions", {"definition": {
            "name": "Daily NOC", "scope": {"all": True}, "range": {"preset": "yesterday"},
            "schedule": {"enabled": True, "freq": "daily", "at": "07:00", "destinations": ["eeeeeeee"], "attach": ["pdf", "csv"]}}})
        res = self.svc.send_now(saved["id"], "boss@corp.com")
        self.assertTrue(res["ok"], res)
        self.assertEqual(len(self.smtp.messages), 1)
        msg = self.smtp.messages[0]
        self.assertEqual(msg["rcpts"], ["boss@corp.com"])
        parsed = email.message_from_bytes(msg["data"], policy=policy.default)
        names = [p.get_filename() for p in parsed.iter_attachments()]
        if r.pdf_available():
            self.assertTrue(any(n.endswith(".pdf") for n in names))
        else:  # design 8.1: no WeasyPrint -> XLSX and HTML instead of PDF
            self.assertTrue(any(n.endswith(".xlsx") for n in names), names)
        self.assertIn("Daily NOC", parsed["Subject"])
        run = self.svc.rs.run(res["run_id"])
        self.assertEqual(run["status"], "done")
        self.assertEqual(run["trigger"], "manual")

    def test_budget_leaves_big_files_out(self):
        saved = self.svc.save("definitions", {"definition": {
            "name": "Big", "schedule": {"enabled": True, "destinations": ["eeeeeeee"], "attach": ["xlsx"]}}})
        old = r.ATTACHMENT_BUDGET
        import streamscope.reporting.render.outputs as outputs
        outputs.fit_attachments.__defaults__ = (10,)
        try:
            res = self.svc.send_now(saved["id"])
        finally:
            outputs.fit_attachments.__defaults__ = (old,)
        self.assertTrue(res["ok"])
        run = self.svc.rs.run(res["run_id"])
        self.assertTrue(run["left_out"])
        parsed = email.message_from_bytes(self.smtp.messages[-1]["data"], policy=policy.default)
        self.assertEqual(list(parsed.iter_attachments()), [])
        self.assertIn("Not attached", parsed.get_body(("plain",)).get_content())

    def test_scheduler_sends_once_per_period(self):
        now = time.time()
        zone = "America/New_York"
        saved = self.svc.save("definitions", {"definition": {
            "name": "Sched", "schedule": {"enabled": True, "freq": "daily", "at": "00:01", "destinations": ["eeeeeeee"],
                                          "attach": ["csv"]}}})
        # pretend the schedule was enabled three days ago: three missed runs, each sent once
        with self.svc.store.lock, self.svc.store.db:
            import json
            row = self.svc.store.db.execute("SELECT data FROM rpt_definitions WHERE id=?", (saved["id"],)).fetchone()
            data = json.loads(row[0])
            data["schedule"]["since"] = now - 3 * 86400 + 600
            self.svc.store.db.execute("UPDATE rpt_definitions SET data=? WHERE id=?", (json.dumps(data), saved["id"]))
        sch = Scheduler(self.svc)
        expected = len(periods.run_instants(data["schedule"], zone, data["schedule"]["since"], now))
        self.assertEqual(sch.tick(now), expected)
        self.assertEqual(sch.tick(now + 1), 0)  # restart/second tick: no duplicate
        self.assertEqual(len(self.smtp.messages), expected)
        runs = [x for x in self.svc.rs.runs(20) if x["trigger"] == "schedule"]
        self.assertEqual(len({x["period_start"] for x in runs}), expected)


if __name__ == "__main__":
    unittest.main()
