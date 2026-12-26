"""`python -m probe_worker test` (2.3.0): spec file in, termination message out, nothing else."""
from __future__ import annotations

import json
import shutil
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from probe_worker import inputtest
from streamscope import input_test

from . import helpers  # noqa: F401 - switches logging off


class InputTestCommandTest(unittest.TestCase):
    def setUp(self) -> None:
        folder = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, folder)
        self.folder = Path(folder)

    def run_test(self, spec: dict[str, Any], passphrase: str | None = None) -> tuple[dict[str, Any], Any]:
        (self.folder / "spec.json").write_text(json.dumps(spec))
        if passphrase is not None:
            (self.folder / "passphrase").write_text(passphrase)
        env = {"PROBE_SPEC_FILE": str(self.folder / "spec.json"), "PROBE_TERMINATION_LOG": str(self.folder / "message")}
        with mock.patch.object(input_test, "listen", return_value=input_test.result(receiving=True)) as listen:
            self.assertEqual(inputtest.run(env), 0)
        return json.loads((self.folder / "message").read_text()), listen

    def test_listens_with_the_settings_of_the_spec(self) -> None:
        spec = {"sourceId": "input-test", "url": "srt://192.0.2.1:9000", "captureSeconds": 10,
                "link": {"mode": "caller", "encryptionBits": 128, "passphraseSecretRef": {"name": "ls-inputtest-1"}}}
        answer, listen = self.run_test(spec, "very-secret-passphrase")
        config = listen.call_args.args[0]
        self.assertEqual((config.url, config.passphrase, config.encryption_bits),
                         ("srt://192.0.2.1:9000", "very-secret-passphrase", 128))
        self.assertTrue(answer["receiving"])
        self.assertNotIn("very-secret", json.dumps(answer))

    def test_a_broken_spec_is_a_failed_result(self) -> None:
        answer, listen = self.run_test({"url": "udp://192.0.2.1:5000"})
        self.assertEqual(answer["state"], "failed")
        listen.assert_not_called()

    def test_file_inputs_are_refused(self) -> None:
        answer, listen = self.run_test({"sourceId": "x", "url": "file:///etc/passwd"})
        self.assertEqual(answer["state"], "failed")
        listen.assert_not_called()

    def test_message_fits_the_kubernetes_limit(self) -> None:
        tracks = [{"pid": 256 + n, "codec": "H.264" * 8, "language": "eng", "channels": 2} for n in range(60)]
        text = inputtest.compact({**input_test.result(), "audio": tracks, "video": tracks[:8]})
        self.assertLessEqual(len(text.encode()), 4000)
        self.assertEqual(json.loads(text)["state"], "done")


if __name__ == "__main__":
    unittest.main()
