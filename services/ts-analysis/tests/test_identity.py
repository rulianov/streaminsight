"""Pins the reused baseline functions (sha256 of their source) and the few legacy shapes the service reproduces.

If a digest changes, the installed streamscope differs from the baseline these pins were reviewed against (the one place that
names it is the repository's src/): review the reuse (and the copied branches of do_GET/do_POST/do_DELETE in api.py)
before updating the digest.

Review for ts-analysis 1.4.0 (monolith 0.18, baseline moved from d8d1c6d / 0.16 to the cycle 25 commit): the do_GET and do_POST digests changed (do_DELETE did not). Compared
with 0.16 the analysis branches of both are unchanged except the two cycle 25 additions this service reproduces (the `/pes-table` branch before the generic
detail branch, and `pestable.public_result` on the detail); the 0.17 changes are cache routes (/api/cache*, /api/health) and the proxy request/file serving,
none of which the service implements. New pins: `_pes_table` (reused unchanged through the inherited method), `pestable.public_result`, `pestable.table`.

Earlier review (ts-analysis 1.3.1, monolith 0.16): _json now sends through _send_json_bytes (gzip over GZIP_MIN_BYTES when the
request accepts it; the list relays use it too); resolve_media accepts video files in settings["pq_dir"] references/outputs/inbox
(adapters.Files provides pq_dir and cache_dir); _media gained the moved-inbox fallback (not used: /api/analyze resolves with
resolve_media, as analyze_async does); do_GET/do_POST/do_DELETE changed only outside the analysis branches."""
# cycle 27: resolve_media (TS by content in the pq roots) and do_DELETE (only the /api/capture branch gained the PQ in-use check; the analysis
# branches the service copies are unchanged) re-pinned after reading the diff.
# 2.1.0: do_GET re-pinned after reading the diff: it gained /api/alarms/spans and the format=columns branch of /series and
# /bitrates (the Timeline); the analysis branches the service copies are unchanged.
from __future__ import annotations

import hashlib
import inspect
import re
import unittest

from streamscope import pestable, psi_export
from streamscope.app import ApiHandler
from streamscope.monitor import MonitorManager
from streamscope.store import Store
from streamscope.worker import run_job

from ts_analysis import adapters, api, events, worker
from ts_analysis.store import REAPED_TEXT

BASELINE_DIGESTS = {
    # reused, called unbound or inherited
    ApiHandler._psi_export: "022538c6859bf7f205504236e72bad186c7b61f3ef88b3269a5adc22756fe6d9",
    ApiHandler._pes_table: "73ad75dbfed24d898fa191314dd7557f572b247467a93d90165741099be3d85f",       # 1.4.0, monolith 0.18
    pestable.public_result: "2cc5c65ced11bbb3db82341f03f0c0160e880ffb5ce7e4f13784eb7e4df1bb1f",
    pestable.table: "93250ec915d6cd2be3d648a99c3d0e78b334ec57da8231c512f612871888e406",
    ApiHandler._send: "ce62ec10683a5edfe468cc56e4a005a8e58d9c279155976ec0b180a6c9875873",
    ApiHandler._json: "26779b35d13ce3482d393d63df595c1c90f99de6e320759e75218ea02ef4ce58",
    ApiHandler._send_json_bytes: "4486c6e221473002244505fa1c8f24d2a4aef6822c3f8e7b9c5fdb0388eff1c4",
    ApiHandler._accepts_gzip: "9bf19bf20b3c068868480b933716c8adbced4ba0cfdfcddd04aefb18b2ff182e",
    ApiHandler._request_json: "e1bbfdbb4d6864f414793c999792fe26a508ead785b8a92ec476fc1c4409a762",
    ApiHandler._query: "353ab1b1719ac60f7bdede9e2dad75f028a1542c78c8f470ff6b8ddf0dea0dbc",
    ApiHandler._media: "587d712f35840e1687e427ceadf5172f66b057a21dcfbc495e52dd7d6c3f24af",
    MonitorManager.resolve_media: "b9cdafa5bf473e7a8af718a5b47914529b8c51153ef594aff2a01f4b030794e2",
    run_job: "b7e63b63c543291b166c7f1e1b0e5664c71883db1190e142441cc52e33204a34",
    psi_export.select: "e5dd616882d5e937468f77234edc308129585811cb764abcf0978453865eba97",
    psi_export.to_bin: "3c4a84dd23eb93cecfe011d970c28b055a116e75c6eee780574b0020cac88f81",
    psi_export.to_generic_xml: "67208b281412895ce8ab5505688235d648d251986b4b67b329cb9d3de0e6bc27",
    psi_export.to_decoded_xml: "f631856cdb32e817a171235924ea700d908c1bbb294f39423fe7b18640be6ed1",
    # copied (branches of these are reproduced in api.py: a change here means the copies must be reviewed)
    ApiHandler.do_GET: "372ffbeb5e0a91d2da28190460632ca08a1cd6b9c0f2ec87404a1e13210cba6f",
    ApiHandler.do_POST: "9e4967e901edccffa4a6895b2401aba3dde1dceb56bf1d07ef2dcd570ef1470f",
    ApiHandler.do_DELETE: "7c0daae5c106dac5d911ff06306a9c1d6f6c5803dd7cf8e403866b8f47bbcf95",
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
        for name in ("_psi_export", "_pes_table", "_send", "_json", "_send_json_bytes", "_accepts_gzip", "_query", "_media"):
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
