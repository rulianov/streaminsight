import io
import json
import unittest
from contextlib import redirect_stdout

from si_loadgen.collect import reduce_apiserver
from si_loadgen.events import EventPublisher


class Events(unittest.TestCase):
    def test_without_a_nats_url_the_event_is_only_printed(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            p = EventPublisher("")
            p({"event": "stage.start", "stage": "P"})
            p.close()
        self.assertEqual(json.loads(buf.getvalue())["event"], "stage.start")
        self.assertEqual(p.lost, 0)

    def test_an_unreachable_nats_never_stops_the_stage_and_counts_the_loss(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            p = EventPublisher("nats://127.0.0.1:1")
            p({"event": "step.start"})
        self.assertEqual(p.lost, 1)
        self.assertIn("step.start", buf.getvalue())


class ReduceApiserver(unittest.TestCase):
    def test_keeps_only_the_series_the_figures_read(self):
        rows = [
            ["apiserver_request_duration_seconds_bucket", {"verb": "GET", "resource": "pods", "le": "1"}, 1],
            ["apiserver_request_duration_seconds_bucket", {"verb": "LIST", "resource": "pods", "le": "1"}, 1],
            ["apiserver_request_duration_seconds_bucket", {"verb": "PATCH", "resource": "leases", "le": "1"}, 1],
            ["apiserver_response_sizes_sum", {"verb": "LIST", "resource": "pods"}, 1],
            ["apiserver_response_sizes_sum", {"verb": "LIST", "resource": "secrets"}, 1],
            ["apiserver_request_total", {"code": "200", "verb": "GET"}, 1],
            ["apiserver_request_total", {"code": "429", "verb": "GET"}, 1],
            ["apiserver_storage_objects", {"resource": "pods"}, 5],
        ]
        kept = [(r[0], r[1].get("verb"), r[1].get("code")) for r in reduce_apiserver(rows)]
        self.assertEqual(len(kept), 5)
        self.assertNotIn(("apiserver_request_duration_seconds_bucket", "GET", None), kept)
        self.assertIn(("apiserver_request_total", "GET", "429"), kept)

    def test_histogram_series_are_summed_over_the_labels_the_figures_do_not_use(self):
        rows = [["apiserver_request_duration_seconds_bucket", {"verb": "LIST", "resource": r, "scope": "namespace", "le": "1", "group": g}, 2] for r in ("pods", "secrets", "cm") for g in ("", "x")]
        out = [x for x in reduce_apiserver(rows) if x[0].endswith("_bucket")]
        self.assertEqual(len(out), 2)
        by_res = {x[1]["resource"]: x[2] for x in out}
        self.assertEqual(by_res, {"pods": 4.0, "": 8.0})


if __name__ == "__main__":
    unittest.main()
