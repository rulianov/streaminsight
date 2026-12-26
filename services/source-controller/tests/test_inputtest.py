"""Input tests (2.3.0): the test pod, the limit of two, the Secret, cleanup and the HTTP endpoint."""
from __future__ import annotations

import json
import unittest
import urllib.error
import urllib.request
from typing import Any

from source_controller import consts as C
from source_controller import inputtest as it
from source_controller import podview as pv
from source_controller.config import Config
from source_controller.httpd import serve
from source_controller.kube import KubeError
from source_controller.metrics import Metrics
from source_controller.model import Model
from source_controller.podspec import PodBuilder, Templates

from .fakes import IMAGE, NS, TEMPLATE_DIR, Caches, Clock, FakeKube

SECRET = "very-secret-passphrase"


class Kube(FakeKube):
    def __init__(self, caches: Caches, clock: Clock) -> None:
        super().__init__(caches, clock)
        self.secrets: list[dict[str, Any]] = []
        self.rollout: dict[str, Any] | None = None
        self.fail_secret = False

    def get_rollout(self, ns: str, name: str) -> dict[str, Any] | None:
        return self.rollout

    def list_pods(self, ns: str, selector: str) -> list[dict[str, Any]]:
        key, _, value = selector.partition("=")
        return [p for p in self.pods.values() if key in pv.labels(p) and (not value or pv.labels(p)[key] == value)]

    def create_secret(self, ns: str, body: dict[str, Any]) -> None:
        if self.fail_secret:
            raise KubeError(403, "Forbidden")
        self.secrets.append(body)

    def finish(self, name: str, message: str = "", phase: str = "Succeeded") -> None:
        pod = self.pods[name]
        pod["status"] = {"phase": phase, "containerStatuses": [{"name": "probe", "state": {"terminated": {"message": message}}}]}


def request(url: str = "udp://192.0.2.5:5000", **more: Any) -> dict[str, Any]:
    return {"url": url, "interface": "", "link_mode": "caller", "srt_latency_ms": 0, "passphrase": "", "encryption_bits": 0,
            "rist_buffer_ms": 0, **more}


class Rig(unittest.TestCase):
    def setUp(self) -> None:
        self.clock = Clock()
        self.kube = Kube(Caches(), self.clock)
        self.builder = PodBuilder(Templates(TEMPLATE_DIR), Model())
        self.tests = it.InputTests(self.kube, Config(default_image=IMAGE), self.builder, clock=self.clock)

    def start(self, *args: Any, **kwargs: Any) -> str:
        status, body = self.tests.start(request(*args, **kwargs))
        self.assertEqual(status, 202, body)
        return body["id"]

    def pod(self, test_id: str) -> dict[str, Any]:
        return self.kube.list_pods(NS, f"{it.L_TEST}={test_id}")[0]


class PodTest(Rig):
    def test_short_lived_pod_outside_the_operator(self) -> None:
        pod = self.pod(self.start())
        spec, main = pod["spec"], pod["spec"]["containers"][0]
        self.assertEqual((spec["restartPolicy"], spec["activeDeadlineSeconds"]), ("Never", 45))
        self.assertNotIn("priorityClassName", spec)
        self.assertNotIn("ownerReferences", pod["metadata"])
        self.assertEqual(pv.labels(pod)[C.L_MANAGED_BY], "source-controller-test")
        self.assertNotIn(C.L_CR, pv.labels(pod))
        self.assertEqual(main["args"], ["python", "-m", "probe_worker", "test"])
        self.assertNotIn("livenessProbe", main)
        self.assertEqual({v["name"] for v in spec["volumes"]}, {"config", "run", "tmp"})
        self.assertEqual({m["name"] for m in main["volumeMounts"]}, {"config", "run", "tmp"})
        self.assertEqual((spec["serviceAccountName"], spec["automountServiceAccountToken"]), ("probe-worker", False))
        self.assertEqual(main["image"], IMAGE)

    def test_image_of_the_rollout(self) -> None:
        self.kube.rollout = {"spec": {"image": "registry.example/probe-worker:9"}}
        self.assertEqual(self.pod(self.start())["spec"]["containers"][0]["image"], "registry.example/probe-worker:9")

    def test_multicast_uses_the_interface_like_a_real_input(self) -> None:
        pod = self.pod(self.start("udp://239.1.1.1:5000", interface="bond0"))
        self.assertTrue(pod["spec"]["hostNetwork"])
        self.assertEqual(pod["spec"]["nodeSelector"]["streaminsight.io/if-media"], "bond0")
        status, body = self.tests.start(request("udp://239.1.1.1:5000"))
        self.assertEqual((status, body["error"]), (400, "choose the network interface for a multicast address"))

    def test_listener_takes_the_port_of_the_address_on_any_listener_node(self) -> None:
        pod = self.pod(self.start("srt://:9000", link_mode="listener"))
        self.assertEqual(pod["spec"]["nodeSelector"], {"streaminsight.io/listener": "true"})
        self.assertEqual(pod["spec"]["containers"][0]["ports"], [{"containerPort": 9000, "protocol": "UDP"}])

    def test_passphrase_goes_through_a_secret_owned_by_the_pod(self) -> None:
        test_id = self.start("srt://192.0.2.5:9000", passphrase=SECRET, encryption_bits=128)
        pod, secret = self.pod(test_id), self.kube.secrets[0]
        self.assertNotIn(SECRET, json.dumps(pod))
        self.assertEqual(secret["stringData"], {"passphrase": SECRET})
        self.assertEqual(secret["metadata"]["ownerReferences"],
                         [{"apiVersion": "v1", "kind": "Pod", "name": pv.name(pod), "uid": pv.uid(pod)}])
        projected = pod["spec"]["volumes"][0]["projected"]["sources"]
        self.assertEqual(projected[-1]["secret"]["name"], secret["metadata"]["name"])
        self.assertTrue(secret["metadata"]["name"].startswith("ls-"))       # the admission policy

    def test_secret_failure_removes_the_pod(self) -> None:
        self.kube.fail_secret = True
        self.assertEqual(self.tests.start(request("srt://192.0.2.5:9000", passphrase=SECRET))[0], 503)
        self.assertEqual(self.kube.pods, {})

    def test_refused_without_a_pod(self) -> None:
        for bad in (request("file:///etc/passwd"), request("http://192.0.2.1:80"), request("udp://192.0.2.1"),
                    request("srt://192.0.2.1:9?passphrase=abc"), request(interface="a/b"), request("udp://host.example:5000"),
                    request(srt_latency_ms="1"), request(link_mode="x"), []):
            status, body = self.tests.start(bad)
            self.assertEqual(status, 400, (bad, body))
        self.assertEqual(self.kube.pods, {})


class LifeTest(Rig):
    def test_result_from_the_termination_message(self) -> None:
        test_id = self.start()
        name = pv.name(self.pod(test_id))
        self.assertEqual(self.tests.get(test_id)[1]["state"], "running")
        answer = {**it.result("done"), "receiving": True}
        self.kube.finish(name, json.dumps(answer))
        self.assertEqual(self.tests.get(test_id), (200, answer))
        self.assertEqual(self.tests.get(test_id), (200, answer))        # readable until the sweep

    def test_two_at_a_time_and_a_finished_name_is_used_again(self) -> None:
        first, _ = self.start(), self.start()
        self.assertEqual(self.tests.start(request()), (429, {"error": it.BUSY_ERROR}))
        self.kube.finish(pv.name(self.pod(first)), json.dumps(it.result("done")))
        self.assertEqual(self.tests.start(request())[0], 429)             # its result has not had time to be read
        self.clock.advance(it.READ_S + 1)
        self.start()
        self.assertEqual(len(self.kube.pods), 2)

    def test_timeout(self) -> None:
        test_id = self.start()
        self.kube.kubelet_run(pv.name(self.pod(test_id)))
        self.clock.advance(it.LIMIT_S + 6)
        self.assertEqual(self.tests.get(test_id)[1]["error"], it.TOO_LONG)
        self.assertEqual(self.kube.pods, {})

    def test_no_node(self) -> None:
        test_id = self.start()
        self.clock.advance(it.PENDING_S + 1)
        self.assertEqual(self.tests.get(test_id)[1]["error"], it.NO_NODE)
        self.assertEqual(self.kube.pods, {})

    def test_old_probe_image(self) -> None:
        test_id = self.start()
        self.kube.finish(pv.name(self.pod(test_id)), phase="Failed")
        self.assertEqual(self.tests.get(test_id)[1]["error"], it.NOT_RUN)

    def test_sweep_of_another_operator_leaves_no_pod(self) -> None:
        self.start()
        self.start()
        later = it.InputTests(self.kube, Config(default_image=IMAGE), self.builder, clock=self.clock)    # restarted
        self.assertEqual(later.sweep(), 0)
        self.clock.advance(it.KEEP_S + 1)
        self.assertEqual(later.sweep(), 2)
        self.assertEqual(self.kube.pods, {})

    def test_unknown(self) -> None:
        for test_id in ("0" * 8, "nope", "a,b=c"):
            self.assertEqual(self.tests.get(test_id), (404, {"error": "unknown test"}))


class HttpTest(Rig):
    def test_endpoint(self) -> None:
        server = serve(0, Metrics(), lambda: [], self.tests)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = f"http://127.0.0.1:{server.server_address[1]}/v1/input-tests"

        def call(asked: Any) -> tuple[int, dict[str, Any]]:
            try:
                with urllib.request.urlopen(asked, timeout=5) as response:
                    return response.status, json.load(response)
            except urllib.error.HTTPError as exc:
                with exc:
                    return exc.code, json.load(exc)

        def post(data: bytes, ctype: str = "application/json") -> tuple[int, dict[str, Any]]:
            return call(urllib.request.Request(url, data=data, headers={"Content-Type": ctype}))

        status, body = post(json.dumps(request()).encode())
        self.assertEqual(status, 202, body)
        self.assertEqual(call(f"{url}/{body['id']}")[1]["state"], "running")
        self.assertEqual(post(b"{")[0], 400)
        self.assertEqual(post(b"{}", "text/plain")[0], 400)
        self.assertEqual(post(b" " * 9000)[0], 404)


if __name__ == "__main__":
    unittest.main()
