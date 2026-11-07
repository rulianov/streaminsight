"""F-10 round 2: kopf REPLACES the loop's signal handlers; a REAL SIGTERM must still release the Lease within about a second."""
from __future__ import annotations

import asyncio
import os
import signal
import threading
import time
import unittest

from source_controller.caches import Caches
from source_controller.leader import LeaderElector
from source_controller.shutdown import Shutdown

from .fakes import Clock, FakeKube


def kopf_style_override(loop, flag):
    """Exactly what kopf/_core/reactor/running.py does when it spawns its tasks."""
    loop.add_signal_handler(signal.SIGINT, flag.set_result, signal.SIGINT)
    loop.add_signal_handler(signal.SIGTERM, flag.set_result, signal.SIGTERM)


class RealSignalTests(unittest.TestCase):
    def run_case(self, reinstall: bool) -> tuple[bool, float | None, dict]:
        kube = FakeKube(Caches(), Clock())
        elector = LeaderElector(kube, "ns", "source-controller", "me", 15, 10, 2, Clock())
        elector.try_acquire_or_renew()

        async def main():
            loop = asyncio.get_running_loop()
            stop = asyncio.Event()
            shutdown = Shutdown(stop, elector.release)
            shutdown.install(loop)                                     # 1.0.3: installed here only
            flag = loop.create_future()
            kopf_style_override(loop, flag)                            # kopf starts and takes the signals over
            if reinstall:
                shutdown.install(loop)                                 # 1.0.4: installed again after kopf is ready
            os.kill(os.getpid(), signal.SIGTERM)
            try:
                await asyncio.wait_for(stop.wait(), 1.0)
            except asyncio.TimeoutError:
                loop.remove_signal_handler(signal.SIGTERM), loop.remove_signal_handler(signal.SIGINT)
                return False, None
            for _ in range(20):
                if shutdown.released_at is not None:
                    break
                await asyncio.sleep(0.05)
            loop.remove_signal_handler(signal.SIGTERM), loop.remove_signal_handler(signal.SIGINT)
            return True, (shutdown.released_at - shutdown.triggered_at) if shutdown.released_at else None
        got, seconds = asyncio.run(main())
        return got, seconds, kube.leases["source-controller"]["spec"]

    def test_without_the_reinstall_kopf_swallows_the_signal(self):
        got, seconds, spec = self.run_case(reinstall=False)
        self.assertFalse(got)                                          # the 1.0.3 behaviour found in the cluster
        self.assertEqual(spec["holderIdentity"], "me")

    def test_with_the_reinstall_a_real_sigterm_releases_the_lease_at_once(self):
        got, seconds, spec = self.run_case(reinstall=True)
        self.assertTrue(got)
        self.assertLess(seconds, 1.0)
        self.assertEqual((spec["holderIdentity"], spec["leaseDurationSeconds"]), (None, 1))

    def test_trigger_is_idempotent_and_also_serves_the_kopf_ended_path(self):
        released = []

        class Flag:
            def set(self):
                released.append("stop")
        s = Shutdown(Flag(), lambda: released.append("release"))       # type: ignore[arg-type]
        s.trigger("kopf ended"), s.trigger("SIGTERM")
        deadline = time.time() + 2
        while s.released_at is None and time.time() < deadline:
            time.sleep(0.01)
        self.assertEqual(released.count("stop"), 1)
        self.assertEqual(released.count("release"), 1)


class EntrypointTests(unittest.TestCase):
    def test_the_container_runs_python_as_pid_1_in_exec_form(self):
        from pathlib import Path
        text = (Path(__file__).resolve().parents[1] / "Dockerfile").read_text()
        self.assertIn('ENTRYPOINT ["python", "-m", "source_controller"]', text)       # exec form: no shell between kubelet and the process
        self.assertIn("STOPSIGNAL SIGTERM", text)


if __name__ == "__main__":
    unittest.main()
