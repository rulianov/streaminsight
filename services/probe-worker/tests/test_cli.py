"""`python -m probe_worker ...` as the container runs it: exit codes, check-spec, and a real process that receives, publishes and stops on SIGTERM."""
from __future__ import annotations

import json
import os
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import unittest
from pathlib import Path

from .fake_nats import FakeNats
from .helpers import datagram, wait_until
from .sigprobe import needs_child_signals

CANARY = "Canary-Passphrase-1d2e3f4a"


def env_for(root: Path, spec: dict | None, **extra: str) -> dict[str, str]:
    (root / "spec").mkdir(exist_ok=True)
    if spec is not None:
        (root / "spec" / "spec.json").write_text(json.dumps(spec))
    env = {k: v for k, v in os.environ.items() if not k.startswith("PROBE_")}
    env.update({"PYTHONPATH": os.pathsep.join(os.path.abspath(p) for p in sys.path if p), "PROBE_SPEC_FILE": str(root / "spec" / "spec.json"),
                "PROBE_RUN_DIR": str(root / "run"), "PROBE_CAPTURE_DIR": str(root / "captures"), "PROBE_THUMBNAIL_SLOTS": "1",
                "PROBE_TS_ANALYSIS_URL": "", "PROBE_CATALOG_URL": "", "PROBE_STATE_INTERVAL_S": "0.3", "PROBE_SOURCE_NAME": "ls-cli-0123456789",
                "POD_NAME": "probe-cli", "POD_UID": "uid-cli", "NODE_NAME": "n", **extra})
    return env


def run(args: list[str], env: dict[str, str], timeout: float = 30.0) -> subprocess.CompletedProcess:
    return subprocess.run([sys.executable, "-W", "ignore", "-m", "probe_worker", *args], env=env, capture_output=True, text=True, timeout=timeout)


class CliTests(unittest.TestCase):
    def test_usage_and_unknown_commands_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = env_for(Path(tmp), None)
            for args in (["bogus"], ["run", "extra"], ["nodeprep", "--wrong"]):
                self.assertEqual(run(args, env).returncode, 2, args)

    def test_invalid_spec_exits_2_with_field_names_and_no_values(self):
        with tempfile.TemporaryDirectory() as tmp:
            secret_url = f"srt://10.9.9.9:1?passphrase={CANARY}"
            env = env_for(Path(tmp), {"url": secret_url})                       # no sourceId
            out = run(["run"], env)
            self.assertEqual(out.returncode, 2)
            self.assertIn('"fields": ["sourceId"]', out.stdout)
            self.assertNotIn(CANARY, out.stdout + out.stderr)
            self.assertNotIn("10.9.9.9", out.stdout + out.stderr)
            env = env_for(Path(tmp), {"sourceId": "la", "url": "udp://239.1.1.1:5000", "enabled": False})
            self.assertEqual(run(["run"], env).returncode, 2)                    # a disabled source never gets a pod
            check = run(["check-spec"], env)
            self.assertEqual(check.returncode, 2)
            self.assertIn("['enabled']", check.stderr)

    def test_check_spec_prints_no_url(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = env_for(Path(tmp), {"sourceId": "la", "url": "srt://10.1.2.3:9000?passphrase=" + CANARY, "interface": "", "enabled": True})
            out = run(["check-spec"], env)
            self.assertEqual(out.returncode, 0, out.stderr)
            self.assertIn("source_id=la scheme=srt", out.stdout)
            self.assertNotIn(CANARY, out.stdout + out.stderr)
            self.assertNotIn("10.1.2.3", out.stdout)

    def test_nodeprep_reports_the_slot_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = env_for(Path(tmp), None, PROBE_SLOT_DIR=str(Path(tmp) / "slots"), PROBE_THUMBNAIL_SLOTS="2")
            self.assertEqual(run(["nodeprep"], env).returncode, 1)               # missing
            slots = Path(tmp) / "slots"
            slots.mkdir()
            slots.chmod(0o777)
            for i in range(2):
                (slots / f"slot-{i}").touch()
                (slots / f"slot-{i}").chmod(0o666)
            self.assertEqual(run(["nodeprep"], env).returncode, 0)


@needs_child_signals
class ProcessTests(unittest.TestCase):
    def test_a_real_probe_process_receives_publishes_and_stops_on_sigterm(self):
        nats = FakeNats()
        tmp = tempfile.TemporaryDirectory()
        root = Path(tmp.name)
        with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as probe:
            probe.bind(("127.0.0.1", 0))
            port = probe.getsockname()[1]
        spec = {"sourceId": "cli", "displayName": "CLI", "url": f"udp://127.0.0.1:{port}", "interface": "", "enabled": True, "captureSeconds": 10}
        proc = subprocess.Popen([sys.executable, "-W", "ignore", "-m", "probe_worker", "run"], env=env_for(root, spec, PROBE_NATS_URL=nats.url),
                                stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        stop = threading.Event()

        def send() -> None:
            sequence = 0
            with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sender:
                while not stop.is_set():
                    sender.sendto(datagram(sequence, 256), ("127.0.0.1", port))
                    sequence += 1
                    stop.wait(0.002)
        threading.Thread(target=send, daemon=True).start()
        try:
            key = "$KV.SOURCE_STATE_SHADOW.ls-cli-0123456789"
            wait_until(lambda: key in nats.kv_last and json.loads(nats.kv_last[key][1])["status"] == "running", timeout=40, what="running state in KV")
            wait_until(lambda: len(nats.messages("si.v1.telemetry.sample.cli")) >= 2, timeout=15, what="samples")
            self.assertTrue((root / "run" / "heartbeat").exists())
            self.assertEqual((root / "run" / "boot").read_text(), "1")
            proc.send_signal(signal.SIGTERM)
            self.assertEqual(proc.wait(timeout=60), 0)
            self.assertEqual(json.loads(nats.kv_last[key][1])["status"], "stopped")
            self.assertEqual([d for d in nats.docs("si.v1.alarm.") if d["data"]["code"] == "RECEIVER_RESTART"], [])
            log = proc.stdout.read()
            self.assertIn('"event": "probe.stopped"', log)
            self.assertNotIn("Traceback", log)
        finally:
            stop.set()
            if proc.poll() is None:
                proc.kill()
            nats.close()
            tmp.cleanup()


if __name__ == "__main__":
    unittest.main()
