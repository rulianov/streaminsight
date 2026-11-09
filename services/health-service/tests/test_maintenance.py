"""Clean-database fan-out (design 8, gate G8 logic against stub owners): scopes, legacy error texts, refusal while analyses run, owner down -> 502 naming
it, retry completes, key mapping, before_ts, audit rows, one clean at a time."""
from __future__ import annotations

import contextlib
import unittest

from health_service.config import Config
from health_service.maintenance import Cleaner, validate
from health_service.store import Busy

from .fakes import Owners

LEG, TA, AL, SC, MS = ("http://legacy", "http://ts", "http://alarm", "http://scte", "http://metrics")
CFG = Config.from_env({"HS_ANALYSIS_URL": TA, "HS_REGISTRY_URL": "http://reg", "HS_OWNERS": __import__("json").dumps([
    {"name": "legacy-core", "url": LEG, "kind": "legacy"},
    {"name": "ts-analysis", "url": TA, "kind": "purge", "map": {"analyses": "analyses"}},
    {"name": "alarm-service", "url": AL, "kind": "purge", "map": {"alarms": "alarms"}},
    {"name": "scte35-service", "url": SC, "kind": "purge", "map": {"scte35": "scte35"}},
    {"name": "metrics-service", "url": MS, "kind": "purge", "map": {"samples_1s": "metrics", "pid_1m": "pid_metrics", "srt_1m": "srt_metrics"}}])})
ALL = {"confirmation": "DELETE", "scope": "all"}


class Audit:
    def __init__(self):
        self.runs = {}
        self.n = 0

    def start(self, scope, request):
        self.n += 1
        self.runs[self.n] = {"scope": scope, "request": request, "status": None}
        return self.n

    def finish(self, run_id, status, result, owners):
        self.runs[run_id].update(status=status, result=result, owners=owners)


class FakeStore:
    def __init__(self):
        self.audit = Audit()
        self.locked = False
        self.down = False

    @contextlib.contextmanager
    def maintenance(self):
        if self.down:
            raise OSError("database unavailable")
        if self.locked:
            raise Busy("a database cleanup is already running")
        self.locked = True
        try:
            yield self.audit
        finally:
            self.locked = False


def owners_ok():
    o = Owners()
    o.routes[("GET", TA, "/v1/analyses/stats")] = (200, {"running": 0})
    o.routes[("DELETE", LEG, "/api/database")] = (200, {"deleted": {"analyses": 2, "alarms": 4, "scte35": 1, "metrics": 100, "pid_metrics": 50, "srt_metrics": 3}, "warning": "w"})
    o.routes[("POST", TA, "/v1/admin/purge")] = (200, {"deleted": {"analyses": 5}})
    o.routes[("POST", AL, "/v1/admin/purge")] = (200, {"deleted": {"alarms": 7}, "note": "x"})
    o.routes[("POST", SC, "/v1/admin/purge")] = (200, {"deleted": {"scte35": 9}})
    o.routes[("POST", MS, "/v1/admin/purge")] = (200, {"deleted": {"samples_1s": 11, "samples_1m": 12, "pid_1m": 13, "srt_1m": 14, "rollup_dirty": 15}})
    return o


def cleaner(o=None):
    o = o or owners_ok()
    store = FakeStore()
    return Cleaner(CFG, store, clock=lambda: 5000.0, call=o), store, o


class Validation(unittest.TestCase):
    def test_legacy_texts_verbatim(self):
        cases = [({"scope": "all"}, "type DELETE to confirm database cleanup"), ({"confirmation": "delete", "scope": "all"}, "type DELETE to confirm database cleanup"),
                 ({"confirmation": "DELETE"}, "scope must be all, analysis or stream"), ({"confirmation": "DELETE", "scope": "x"}, "scope must be all, analysis or stream"),
                 ({"confirmation": "DELETE", "scope": "stream"}, "select an input"), ({"confirmation": "DELETE", "scope": "stream", "stream_id": ""}, "select an input"),
                 ({"confirmation": "DELETE", "scope": "stream", "stream_id": 3}, "select an input"),
                 ({"confirmation": "DELETE", "scope": "analysis"}, "select a valid analysis record"),
                 ({"confirmation": "DELETE", "scope": "analysis", "analysis_id": 0}, "select a valid analysis record"),
                 ({"confirmation": "DELETE", "scope": "analysis", "analysis_id": True}, "select a valid analysis record"),
                 ({"confirmation": "DELETE", "scope": "analysis", "analysis_id": "5"}, "select a valid analysis record")]
        for body, text in cases:
            with self.subTest(body):
                with self.assertRaises(ValueError) as cm:
                    validate(body)
                self.assertEqual(str(cm.exception), text)

    def test_nothing_is_called_and_nothing_audited_on_a_validation_error(self):
        c, store, o = cleaner()
        with self.assertRaises(ValueError):
            c.clean({"scope": "all"})
        self.assertEqual((o.calls, store.audit.runs), ([], {}))


class ScopeAll(unittest.TestCase):
    def test_every_owner_is_purged_in_order_with_before_ts_and_counts_are_mapped(self):
        c, store, o = cleaner()
        status, body, run_id, owners = c.clean(ALL)
        self.assertEqual(status, 200)
        self.assertEqual(body, {"deleted": {"analyses": 7, "alarms": 11, "scte35": 10, "metrics": 111, "pid_metrics": 63, "srt_metrics": 17}, "warning": "w"})
        self.assertEqual(list(body["deleted"]), ["analyses", "alarms", "scte35", "metrics", "pid_metrics", "srt_metrics"])      # legacy key order
        order = [(m, b) for m, b, p, _ in o.calls if p != "/v1/analyses/stats"]
        self.assertEqual(order, [("DELETE", LEG), ("POST", TA), ("POST", AL), ("POST", SC), ("POST", MS)])
        for m, b, p, payload in o.calls:
            if p == "/v1/admin/purge":
                self.assertEqual(payload, {"confirmation": "DELETE", "scope": "all", "before_ts": 5000.0})
        self.assertEqual([x["name"] for x in owners], ["legacy-core", "ts-analysis", "alarm-service", "scte35-service", "metrics-service"])
        self.assertEqual(owners[4]["deleted"], {"samples_1s": 11, "samples_1m": 12, "pid_1m": 13, "srt_1m": 14, "rollup_dirty": 15})      # unmapped keys stay in /v1 owners[]
        self.assertEqual(store.audit.runs[run_id]["status"], 200)

    def test_running_analyses_refuse_before_anything_is_deleted(self):
        o = owners_ok()
        o.routes[("GET", TA, "/v1/analyses/stats")] = (200, {"running": 2})
        c, store, _ = cleaner(o)
        status, body, run_id, _ = c.clean(ALL)
        self.assertEqual((status, body), (400, {"error": "wait for running analyses to finish before clearing the database"}))
        self.assertEqual([x for x in o.calls if x[0] != "GET"], [])
        self.assertEqual(store.audit.runs[run_id]["status"], 400)          # failures are audited too

    def test_ts_analysis_unreachable_before_the_start_deletes_nothing(self):
        o = owners_ok()
        o.routes[("GET", TA, "/v1/analyses/stats")] = None
        c, _, _ = cleaner(o)
        status, body, _, _ = c.clean(ALL)
        self.assertEqual((status, body), (502, {"error": "ts-analysis is unavailable; nothing was deleted"}))
        self.assertEqual([x for x in o.calls if x[0] != "GET"], [])

    def test_legacy_400_is_relayed_and_stops_everything(self):
        o = owners_ok()
        o.routes[("DELETE", LEG, "/api/database")] = (400, {"error": "wait for running analyses to finish before clearing the database"})
        c, _, _ = cleaner(o)
        status, body, _, _ = c.clean(ALL)
        self.assertEqual((status, body), (400, {"error": "wait for running analyses to finish before clearing the database"}))
        self.assertEqual([x for x in o.calls if x[2] == "/v1/admin/purge"], [])

    def test_legacy_unreachable_deletes_nothing(self):
        o = owners_ok()
        o.routes[("DELETE", LEG, "/api/database")] = None
        c, _, _ = cleaner(o)
        status, body, _, _ = c.clean(ALL)
        self.assertEqual((status, body), (502, {"error": "legacy-core is unavailable; nothing was deleted"}))
        self.assertEqual([x for x in o.calls if x[2] == "/v1/admin/purge"], [])

    def test_owner_down_names_it_with_counts_so_far_and_the_retry_completes(self):
        o = owners_ok()
        o.routes[("POST", SC, "/v1/admin/purge")] = None
        c, store, _ = cleaner(o)
        status, body, _, owners = c.clean(ALL)
        self.assertEqual(status, 502)
        self.assertEqual(body["error"], "scte35-service is unavailable; records were partly deleted, retry")
        self.assertEqual(body["deleted"]["alarms"], 11)                      # legacy 4 + alarm-service 7, deleted before the failure
        self.assertEqual(owners[-1], {"name": "scte35-service", "status": 0, "deleted": {}})
        o.routes[("POST", SC, "/v1/admin/purge")] = (200, {"deleted": {"scte35": 0}})
        status, body, _, _ = c.clean(ALL)
        self.assertEqual(status, 200)
        self.assertEqual(len(store.audit.runs), 2)

    def test_an_owner_without_the_purge_route_is_a_502_not_a_silent_skip(self):
        o = owners_ok()
        o.routes[("POST", TA, "/v1/admin/purge")] = (404, {"error": "not found"})          # ts-analysis older than 1.2.0
        c, _, _ = cleaner(o)
        status, body, _, _ = c.clean(ALL)
        self.assertEqual((status, body["error"]), (502, "ts-analysis is unavailable; records were partly deleted, retry"))
        self.assertEqual([x for x in o.calls if x[1] in (AL, SC, MS)], [])

    def test_an_owner_409_because_an_analysis_started_meanwhile_is_the_legacy_400(self):
        o = owners_ok()
        o.routes[("POST", TA, "/v1/admin/purge")] = (409, {"error": "x"})
        c, _, _ = cleaner(o)
        status, body, _, _ = c.clean(ALL)
        self.assertEqual((status, body["error"]), (400, "wait for running analyses to finish before clearing the database"))

    def test_garbage_owner_answer_is_a_502(self):
        o = owners_ok()
        o.routes[("POST", AL, "/v1/admin/purge")] = (200, {"deleted": {"alarms": "x"}})
        c, _, _ = cleaner(o)
        self.assertEqual(c.clean(ALL)[0], 502)

    def test_without_legacy_core_in_the_owner_list_all_six_keys_are_still_present(self):
        cfg = Config.from_env({"HS_ANALYSIS_URL": TA, "HS_OWNERS": __import__("json").dumps([{"name": "ts-analysis", "url": TA, "kind": "purge", "map": {"analyses": "analyses"}}])})
        o = owners_ok()
        status, body, _, _ = Cleaner(cfg, FakeStore(), clock=lambda: 1.0, call=o).clean(ALL)
        self.assertEqual(body, {"deleted": {"analyses": 5, "alarms": 0, "scte35": 0, "metrics": 0, "pid_metrics": 0, "srt_metrics": 0}})


class OtherScopes(unittest.TestCase):
    def test_analysis_is_forwarded_to_ts_analysis_and_relayed(self):
        o = Owners()
        o.routes[("DELETE", TA, "/api/database")] = (400, {"error": "wait for this analysis to finish before deleting it"})
        c, _, _ = cleaner(o)
        req = {"confirmation": "DELETE", "scope": "analysis", "analysis_id": 5}
        self.assertEqual(c.clean(req)[:2], (400, {"error": "wait for this analysis to finish before deleting it"}))
        self.assertEqual(o.calls[0][3], req)
        o.routes[("DELETE", TA, "/api/database")] = (200, {"deleted": {"analyses": 1}})
        self.assertEqual(c.clean(req)[:2], (200, {"deleted": {"analyses": 1}}))

    def test_stream_goes_to_source_registry_with_the_id_encoded(self):
        o = Owners()
        o.routes[("DELETE", "http://reg", "/v1/sources/")] = (200, {"deleted": {"metrics": 3}, "counters_reset": False})
        c, _, _ = cleaner(o)
        self.assertEqual(c.clean({"confirmation": "DELETE", "scope": "stream", "stream_id": "a b/ü", "reset_counters": True})[:2], (200, {"deleted": {"metrics": 3}, "counters_reset": False}))
        self.assertEqual(o.calls[0][2], "/v1/sources/a%20b%2F%C3%BC/history?reset_counters=true")
        o.routes[("DELETE", "http://reg", "/v1/sources/")] = (400, {"error": "unknown input"})
        self.assertEqual(c.clean({"confirmation": "DELETE", "scope": "stream", "stream_id": "zz"})[:2], (400, {"error": "unknown input"}))
        o.routes[("DELETE", "http://reg", "/v1/sources/")] = None
        self.assertEqual(c.clean({"confirmation": "DELETE", "scope": "stream", "stream_id": "zz"})[0], 502)


class Concurrency(unittest.TestCase):
    def test_a_second_clean_is_refused_while_one_runs_and_database_down_fails_before_any_delete(self):
        c, store, o = cleaner()
        store.locked = True
        with self.assertRaises(Busy) as cm:
            c.clean(ALL)
        self.assertEqual(str(cm.exception), "a database cleanup is already running")
        self.assertEqual(o.calls, [])
        store.locked, store.down = False, True
        with self.assertRaises(OSError):
            c.clean(ALL)
        self.assertEqual(o.calls, [])                                       # the audit row is the first write: nothing was deleted

    def test_an_unexpected_exception_is_audited_and_reraised(self):
        o = owners_ok()
        o.routes[("DELETE", LEG, "/api/database")] = lambda payload: (_ for _ in ()).throw(RuntimeError("boom"))
        c, store, _ = cleaner(o)
        with self.assertRaises(RuntimeError):
            c.clean(ALL)
        self.assertEqual(store.audit.runs[1]["status"], 500)


if __name__ == "__main__":
    unittest.main()
