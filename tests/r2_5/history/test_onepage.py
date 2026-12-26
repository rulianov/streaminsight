"""2.5.0 one-page summary (D4): its numbers are those of the technical report, and it fits one page."""
from __future__ import annotations

import json
import unittest

from streamscope.reporting import compute, onepage, output

from tests.r2_2.reports import data


def report(method=2, sections=("onepage", "summary", "availability", "outages"), **defn):
    definition = {"name": "Weekly", "sections": list(sections), "options": {"availability_method": method}, **defn}
    return json.loads(json.dumps(compute.compute(definition, data.PERIOD, data.ZONE, data.legacy_data())))


class OnePage(unittest.TestCase):
    def test_numbers_equal_the_technical_report(self):
        for method in (1, 2):
            with self.subTest(method=method):
                doc = report(method)
                page = doc["onepage"]
                inputs = {i["id"]: i for i in doc["inputs"]}
                self.assertEqual({row["input"] for row in page["rows"]}, set(inputs))
                for row in page["rows"]:
                    full = inputs[row["input"]]
                    self.assertEqual((row["availability_pct"], row["interruptions"], row["down_s"], row["target_met"]),
                                     (full["availability_pct"], full["outages"], full["down_s"], full["sla_met"]))
                    if row["interruptions"]:
                        self.assertEqual(row["longest_s"], full["longest_outage_s"])
                        self.assertIn(row["longest_start"], [o["start"] for o in doc["outages"]
                                                             if o["input"] == row["input"]])
                values = [row["availability_pct"] for row in page["rows"]]
                self.assertEqual(values, sorted(values))
                s = doc["summary"]
                for part in (f"{s['inputs_meeting_sla']} of {s['inputs_with_data']} channels",
                             f"{s['availability_pct']:.3f} %", f"{s['outages']} interruptions",
                             output.fmt_duration(s["down_s"])):
                    self.assertIn(part, page["headline"])
                technical = dict((t.name, t) for _, t in output.tables(doc))
                key = [c.key for c in technical["Inputs"].columns]
                by_name = {row[key.index("name")]: row for row in technical["Inputs"].materialised()}
                short = technical["One page channels"]
                for row in short.materialised():
                    full = by_name[row[0]]
                    self.assertEqual((row[1].value, row[3], row[4]),
                                     (full[key.index("availability_pct")].value, full[key.index("outages")],
                                      full[key.index("down_s")]))
                self.assertLessEqual(len(short.columns), output.PAGE_COLUMNS)

    def test_one_channel(self):
        page = report(scope={"inputs": ["aaa"]})["onepage"]
        self.assertTrue(page["headline"].startswith("Alpha worked "), page["headline"])
        self.assertRegex(page["headline"], r"The longest: \w+day \d{4}-\d\d-\d\d \d\d:\d\d \(")

    def test_it_comes_first_and_the_rest_is_an_appendix(self):
        doc = report(sections=("availability", "onepage"))
        self.assertEqual(doc["meta"]["sections"][0], "onepage")
        html = output.document(doc)
        self.assertLess(html.index('id="rp-onepage"'), html.index("Technical report (appendix)"))
        self.assertLess(html.index("Technical report (appendix)"), html.index('id="rp-availability"'))
        self.assertIn(doc["onepage"]["headline"].split(".")[0], output.email(doc)[0])
        self.assertEqual(output.view(doc)["sections"][0]["id"], "onepage")

    def test_without_the_section_nothing_changes(self):
        doc = report(sections=("summary", "availability"))
        self.assertNotIn("onepage", doc)
        self.assertNotIn("appendix", output.document(doc))
        self.assertNotIn("onepage", compute.DEFAULT_SECTIONS)
        self.assertEqual(compute.NEW_SECTIONS[0], "onepage")

    def test_the_page_alone_names_no_instance_or_receiver_error(self):
        doc = report(sections=("summary",))
        doc["meta"]["instance"] = "host-192.0.2.7"
        doc["meta"]["data_notes"] = ["metrics at 192.0.2.8 is unavailable"]
        for outage in doc["outages"]:
            outage["reason"] = "input failed: cannot join 192.0.2.9:5000"
        html = output.one_page_document(doc)
        self.assertIn("input failed", html)
        for secret in ("192.0.2.", "appendix"):
            self.assertNotIn(secret, html)

    def test_no_data_and_many_channels(self):
        doc = report()
        doc["inputs"] = [{**doc["inputs"][0], "id": str(i), "name": f"ch{i:03d}"} for i in range(100)]
        page = onepage.build(doc)
        self.assertEqual((len(page["rows"]), page["more"]), (onepage.MAX_ROWS, 100 - onepage.MAX_ROWS))
        for item in doc["inputs"]:
            item.update(availability_pct=None, sla_met=None, outages=0, down_s=0.0)
        self.assertEqual(onepage.build(doc)["headline"], "There is no monitoring data for this period.")


if __name__ == "__main__":
    unittest.main()
