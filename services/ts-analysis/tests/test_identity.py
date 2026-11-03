"""Pins the reused baseline functions (sha256 of their source) and the few legacy shapes the service reproduces.

If a digest changes, the installed streamscope differs from baseline 1eab3b9: review the reuse (and the copied branches of
do_GET/do_POST/do_DELETE in api.py) before updating the digest."""
from __future__ import annotations

import hashlib
import inspect
import re
import unittest

from streamscope import psi_export
from streamscope.app import ApiHandler
from streamscope.monitor import MonitorManager
from streamscope.store import Store
from streamscope.worker import run_job

from ts_analysis import adapters, api, events, worker
from ts_analysis.store import REAPED_TEXT

BASELINE_DIGESTS = {
    # reused, called unbound or inherited
    ApiHandler._psi_export: "022538c6859bf7f205504236e72bad186c7b61f3ef88b3269a5adc22756fe6d9",
    ApiHandler._send: "ce62ec10683a5edfe468cc56e4a005a8e58d9c279155976ec0b180a6c9875873",
    ApiHandler._json: "3cfa26bf5ee80acb22dd19d23706318586b8cc25f310a0cfbab5873f54756342",
    ApiHandler._request_json: "e1bbfdbb4d6864f414793c999792fe26a508ead785b8a92ec476fc1c4409a762",
    ApiHandler._query: "353ab1b1719ac60f7bdede9e2dad75f028a1542c78c8f470ff6b8ddf0dea0dbc",
    ApiHandler._media: "6d60b0a22b080b9301a65daa90c3d15d1245421f3030d41dafe283954a3e337b",
    MonitorManager.resolve_media: "fdb487d5b2fbde1c447533cb29beda4c2d0837443a1fd01a3794e0eea8647662",
    run_job: "b7e63b63c543291b166c7f1e1b0e5664c71883db1190e142441cc52e33204a34",
    psi_export.select: "e5dd616882d5e937468f77234edc308129585811cb764abcf0978453865eba97",
    psi_export.to_bin: "3c4a84dd23eb93cecfe011d970c28b055a116e75c6eee780574b0020cac88f81",
    psi_export.to_generic_xml: "67208b281412895ce8ab5505688235d648d251986b4b67b329cb9d3de0e6bc27",
    psi_export.to_decoded_xml: "f631856cdb32e817a171235924ea700d908c1bbb294f39423fe7b18640be6ed1",
    # copied (branches of these are reproduced in api.py: a change here means the copies must be reviewed)
    ApiHandler.do_GET: "60c696cd4772d0188217581000d4e0b875e5bd1db765400649cabcd7acc7f76b",
    ApiHandler.do_POST: "fbdf8f8dc0ba99f82170b1cb967387368a170deea27a3b8cff519e4ad9384157",
    ApiHandler.do_DELETE: "35e81d995559a5cf58f119e15571e03ae27120f3fd09fd81d41fcd05bd60e911",
}


class IdentityTest(unittest.TestCase):
    def test_originals_are_unchanged_in_the_baseline(self):
        for func, digest in BASELINE_DIGESTS.items():
            got = hashlib.sha256(inspect.getsource(func).encode()).hexdigest()
            self.assertEqual(got, digest, f"{func.__qualname__} changed in the installed streamscope; review the copy")

    def test_handler_reuses_the_baseline_functions_unchanged(self):
        h = api.make_handler(api.make_context(
            api.Config.from_env({"TA_DB_URL": "x", "TA_LEGACY_URL": ""}), None, adapters.MetaCache("")))
        self.assertTrue(issubclass(h, ApiHandler))
        for name in ("_psi_export", "_send", "_json", "_query", "_media"):
            self.assertIs(getattr(h, name), getattr(ApiHandler, name), name)
        self.assertIs(adapters.Files.resolve_media, MonitorManager.resolve_media)
        self.assertIs(worker.run_job, run_job)                       # the analysis goes through the child process

    def test_worker_never_calls_analyze_file_in_process(self):
        self.assertNotIn("analyze_file", inspect.getsource(worker))

    def test_reaped_text_is_the_legacy_text(self):
        self.assertIn(f"error='{REAPED_TEXT}'", inspect.getsource(Store))

    def test_file_source_id_is_the_legacy_stream_id(self):
        legacy = inspect.getsource(MonitorManager.analyze_async)
        self.assertIn('f"file:{file_path.name}"', legacy)
        self.assertEqual(events.source_id("/a/b/c.d.ts"), "file:c.d.ts")

    def test_legacy_list_columns_and_detail_order(self):
        self.assertIn('columns = "id,ts,path,status,error" if table == "analyses"', inspect.getsource(Store.rows))
        self.assertIn("SELECT * FROM analyses WHERE id=?", inspect.getsource(Store.analysis))
        self.assertTrue(re.search(r"result TEXT, error TEXT", inspect.getsource(Store.__init__)))     # column order of SELECT *

    def test_legacy_report_text_is_plain_json_dumps(self):
        self.assertIn("json.dumps(result) if result else None", inspect.getsource(Store.finish_analysis))


if __name__ == "__main__":
    unittest.main()
