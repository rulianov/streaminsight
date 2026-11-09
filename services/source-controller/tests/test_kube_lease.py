"""Same test as health-service 1.0.1 (cycle 15 D-4), run against source-controller's KubeApi. Original note:

D-4 of the cycle 15 cluster run: the Lease hand-over through the REAL `kubernetes` client against a tiny API server that validates like the real one.

The unit tests with FakeKube passed while the cluster did not release the Lease: the client re-serialises a datetime and drops a zero fraction
("1970-01-01T00:00:00+00:00"), the API server answers 422 to a MicroTime without six fraction digits, and `release()` swallowed the error."""
from __future__ import annotations

import io
import json
import re
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from typing import Any

from source_controller import log as logmod
from source_controller.kube import KubeApi
from source_controller.leader import LeaderElector, _stamp
from source_controller.limiter import TokenBucket

MICRO = re.compile(r"^\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d\.\d{6}(Z|[+-]\d\d:\d\d)$")


class FakeApiServer:
    """GET / PUT of one Lease with resourceVersion compare-and-swap and MicroTime validation (422)."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.lease = {"apiVersion": "coordination.k8s.io/v1", "kind": "Lease", "metadata": {"name": "source-controller", "namespace": "ns", "resourceVersion": "5"}, "spec": spec}
        self.puts: list[dict[str, Any]] = []
        self.fail_next_put_with: int | None = None
        self.fail_always = False
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def _send(self, code: int, obj: Any) -> None:
                data = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:                      # noqa: N802
                self._send(200, outer.lease)

            def do_PUT(self) -> None:                      # noqa: N802
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.puts.append(body)
                if outer.fail_next_put_with:
                    code = outer.fail_next_put_with
                    outer.fail_next_put_with = code if outer.fail_always else None
                    return self._send(code, {"kind": "Status", "status": "Failure", "code": code, "reason": "Conflict" if code == 409 else "Invalid"})
                if body["metadata"].get("resourceVersion") != outer.lease["metadata"]["resourceVersion"]:
                    return self._send(409, {"kind": "Status", "status": "Failure", "code": 409, "reason": "Conflict"})
                for key in ("acquireTime", "renewTime"):
                    value = body["spec"].get(key)
                    if value is not None and not MICRO.match(value):
                        return self._send(422, {"kind": "Status", "status": "Failure", "code": 422, "reason": "Invalid", "message": f"spec.{key}: {value!r} is not a MicroTime"})
                body["metadata"]["resourceVersion"] = str(int(outer.lease["metadata"]["resourceVersion"]) + 1)
                outer.lease = body
                self._send(200, body)

        self.httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def kube(self) -> KubeApi:
        from kubernetes import client
        cfg = client.Configuration()
        cfg.host = f"http://127.0.0.1:{self.httpd.server_port}"
        k = KubeApi.__new__(KubeApi)
        k.api = client.ApiClient(cfg)
        k.coord = client.CoordinationV1Api(k.api)
        k._bucket = TokenBucket(1000, 1000)
        return k

    def close(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()


def spec(holder: str = "pod-a", acquire: str = "2026-11-09T10:00:00.123456Z") -> dict[str, Any]:
    return {"holderIdentity": holder, "leaseDurationSeconds": 15, "acquireTime": acquire, "renewTime": "2026-11-09T10:00:05.000000Z", "leaseTransitions": 1}


class RealClientLease(unittest.TestCase):
    def setUp(self) -> None:
        logmod.QUIET = False

    def run_release(self, srv: FakeApiServer, identity: str = "pod-a") -> tuple[bool, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            ok = LeaderElector(srv.kube(), "ns", "source-controller", identity).release()
        return ok, out.getvalue()

    def test_stamp_never_has_a_zero_fraction(self):
        for epoch in (0, 1, 1_700_000_000, 1_700_000_000.0000004):
            self.assertRegex(_stamp(epoch), MICRO)

    def test_release_clears_the_holder_through_the_real_client(self):
        srv = FakeApiServer(spec())
        try:
            ok, log = self.run_release(srv)
            self.assertTrue(ok, log)
            self.assertIsNone(srv.lease["spec"].get("holderIdentity"))
            self.assertEqual(srv.lease["spec"]["leaseDurationSeconds"], 1)
            self.assertIn("lease.released", log)
            standby = LeaderElector(srv.kube(), "ns", "source-controller", "pod-b")
            self.assertTrue(standby.try_acquire_or_renew())          # at once, no expiry wait
        finally:
            srv.close()

    def test_release_with_an_acquire_time_without_fraction(self):
        srv = FakeApiServer(spec(acquire="2026-11-09T10:00:00Z"))
        srv.lease["spec"]["acquireTime"] = "2026-11-09T10:00:00.000000Z"       # microsecond 0: the client would send "...:00+00:00"
        try:
            ok, log = self.run_release(srv)
            self.assertTrue(ok, log)
            self.assertIsNone(srv.lease["spec"].get("holderIdentity"))
        finally:
            srv.close()

    def test_renewal_with_a_zero_fraction_acquire_time(self):
        srv = FakeApiServer(spec(acquire="2026-11-09T10:00:00.000000Z"))
        try:
            self.assertTrue(LeaderElector(srv.kube(), "ns", "source-controller", "pod-a").try_acquire_or_renew())
        finally:
            srv.close()

    def test_a_conflict_is_retried_with_a_fresh_read(self):
        srv = FakeApiServer(spec())
        srv.fail_next_put_with = 409
        try:
            ok, log = self.run_release(srv)
            self.assertTrue(ok, log)
            self.assertEqual(len(srv.puts), 2)
            self.assertIsNone(srv.lease["spec"].get("holderIdentity"))
        finally:
            srv.close()

    def test_a_failure_is_reported_not_swallowed(self):
        srv = FakeApiServer(spec())
        srv.fail_next_put_with, srv.fail_always = 422, True
        try:
            ok, log = self.run_release(srv)
            self.assertFalse(ok)
            self.assertIn("lease.release_failed", log)
            self.assertIn('"status": 422', log)
        finally:
            srv.close()

    def test_not_the_holder_is_a_no_op(self):
        srv = FakeApiServer(spec(holder="pod-b"))
        try:
            ok, _ = self.run_release(srv)
            self.assertTrue(ok)
            self.assertEqual(srv.puts, [])
        finally:
            srv.close()


if __name__ == "__main__":
    unittest.main()
