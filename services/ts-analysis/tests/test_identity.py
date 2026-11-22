"""Pins the reused baseline functions (sha256 of their source) and the few legacy shapes the service reproduces.

If a digest changes, the installed streamscope differs from the baseline these pins were reviewed against (the one place that
names it is BASELINE in prepare-context.sh): review the reuse (and the copied branches of do_GET/do_POST/do_DELETE in api.py)
before updating the digest.

Last review (ts-analysis 1.3.1, monolith 0.16): _json now sends through _send_json_bytes (gzip over GZIP_MIN_BYTES when the
request accepts it; the list relays use it too); resolve_media accepts video files in settings["pq_dir"] references/outputs/inbox
(adapters.Files provides pq_dir and cache_dir); _media gained the moved-inbox fallback (not used: /api/analyze resolves with
resolve_media, as analyze_async does); do_GET/do_POST/do_DELETE changed only outside the analysis branches."""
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
    ApiHandler._json: "26779b35d13ce3482d393d63df595c1c90f99de6e320759e75218ea02ef4ce58",
    ApiHandler._send_json_bytes: "4486c6e221473002244505fa1c8f24d2a4aef6822c3f8e7b9c5fdb0388eff1c4",
    ApiHandler._accepts_gzip: "9bf19bf20b3c068868480b933716c8adbced4ba0cfdfcddd04aefb18b2ff182e",
    ApiHandler._request_json: "e1bbfdbb4d6864f414793c999792fe26a508ead785b8a92ec476fc1c4409a762",
    ApiHandler._query: "353ab1b1719ac60f7bdede9e2dad75f028a1542c78c8f470ff6b8ddf0dea0dbc",
    ApiHandler._media: "587d712f35840e1687e427ceadf5172f66b057a21dcfbc495e52dd7d6c3f24af",
    MonitorManager.resolve_media: "09af9404fb529de69173a9a4ca5620c5194da4e49f99e704a8068026e42bad43",
    run_job: "b7e63b63c543291b166c7f1e1b0e5664c71883db1190e142441cc52e33204a34",
    psi_export.select: "e5dd616882d5e937468f77234edc308129585811cb764abcf0978453865eba97",
    psi_export.to_bin: "3c4a84dd23eb93cecfe011d970c28b055a116e75c6eee780574b0020cac88f81",
    psi_export.to_generic_xml: "67208b281412895ce8ab5505688235d648d251986b4b67b329cb9d3de0e6bc27",
    psi_export.to_decoded_xml: "f631856cdb32e817a171235924ea700d908c1bbb294f39423fe7b18640be6ed1",
    # copied (branches of these are reproduced in api.py: a change here means the copies must be reviewed)
    ApiHandler.do_GET: "44bfd259e7c818d38f58fa65ca9e5ef228775780b81ec0ee645ca4e4e9bf1db6",
    ApiHandler.do_POST: "da2e0ef480e5ac133671c636d5abc02cac15a4261d7a6e4ffd33325a89d99fd6",
    ApiHandler.do_DELETE: "ec343ce22cdfde02bc26b5a40a238655964fa224a20251bd637759aa5ff5c345",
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
        for name in ("_psi_export", "_send", "_json", "_send_json_bytes", "_accepts_gzip", "_query", "_media"):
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
