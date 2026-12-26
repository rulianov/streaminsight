"""Test an input before it is saved (2.3.0): one short probe pod per test, `python -m probe_worker test`.

No state is kept here, so both replicas serve it and a restarted operator continues: the two pod names `input-test-0` and
`input-test-1` are the limit of two tests at a time (a create of a taken name fails), the id is a label of the pod, and the
result is the termination message of its container. The pod is gone in every case: Kubernetes stops it after LIMIT_S
(activeDeadlineSeconds) and `sweep`, run by every replica, deletes it after KEEP_S. A passphrase goes through a Secret that is
owned by the pod, so it is deleted with it. The pod is not labelled as a probe of this operator: the reconciler ignores it.

The request holds values of an input. Nothing of it is logged.
"""
from __future__ import annotations

import json
import re
import secrets
import threading
import time
from typing import Any, Callable
from urllib.parse import parse_qsl, urlsplit

from . import consts as C
from . import podview as pv
from .config import Config
from .kube import Conflict, Kube, KubeError
from .log import log
from .model import basis_mbps, desired_resources
from .podspec import PodBuilder, Refused, classify

L_TEST = "streaminsight.io/input-test"                  # label: the id of the test
MANAGED_BY = "source-controller-test"                   # not C.MANAGED_BY: the informers and the reconciler do not see the pod
NAMES = ("input-test-0", "input-test-1")                # the limit of tests at a time
LIMIT_S = 45
PENDING_S = 30                                          # no node by then: there will be none in time
KEEP_S = 90                                             # a finished pod (and its result) is deleted after this
READ_S = 5                                              # a finished pod younger than this is not taken over by a new test
CAPTURE_S = 10
MAX_PASSPHRASE = 128

BUSY_ERROR = "two tests are already running; try again in a moment"
UNKNOWN_ERROR = "unknown test"
UNAVAILABLE = "input tests are unavailable; try again"
NO_NODE = ("No node can run this test: the network interface is not available on any node, the port is in use, or "
           "(for addresses that listen) no node is labelled streaminsight.io/listener=true.")
TOO_LONG = f"The test did not finish within {LIMIT_S} seconds."
NOT_RUN = "The test could not be run (is the probe image older than this version?)."


def result(state: str, error: str = "") -> dict[str, Any]:
    return {"state": state, "receiving": False, "bitrate_bps": 0, "video": [], "audio": [], "psi_profile": None,
            "suggested": None, "error": error}


def check(doc: Any) -> dict[str, Any]:
    """probe-gateway has validated the input already; this is what the operator itself insists on. ValueError: refused."""
    if not isinstance(doc, dict):
        raise ValueError("send the input as a JSON object")
    url, mode = doc.get("url"), doc.get("link_mode") or "caller"
    interface, passphrase = doc.get("interface") or "", doc.get("passphrase") or ""
    if not isinstance(url, str) or len(url) > 2048 or not url.isprintable():
        raise ValueError("url must be udp, rtp, srt or rist")
    parts = urlsplit(url)
    if parts.scheme.lower() not in ("udp", "rtp", "srt", "rist") or not parts.port:     # never file:// and never http
        raise ValueError("url must be udp, rtp, srt or rist")
    if any(key.lower() in ("passphrase", "secret") for key, _ in parse_qsl(parts.query, keep_blank_values=True)):
        raise ValueError("send the passphrase in its own field")
    if mode not in ("caller", "listener"):
        raise ValueError("connection mode must be caller or listener")
    if not isinstance(interface, str) or not re.fullmatch(r"(?:[A-Za-z0-9](?:[A-Za-z0-9_.-]{0,61}[A-Za-z0-9])?)?", interface):
        raise ValueError("interface is not a name")
    if not isinstance(passphrase, str) or len(passphrase) > MAX_PASSPHRASE:
        raise ValueError("passphrase is too long")
    numbers = {}
    for key in ("srt_latency_ms", "encryption_bits", "rist_buffer_ms"):
        value = doc.get(key) or 0
        if type(value) is not int or not 0 <= value <= 60000:
            raise ValueError(f"{key} must be a whole number")
        numbers[key] = value
    return {"url": url, "interface": interface, "link_mode": mode, "passphrase": passphrase, **numbers}


class InputTests:
    def __init__(self, kube: Kube, cfg: Config, builder: PodBuilder, clock: Callable[[], float] = time.time) -> None:
        self.kube, self.ns, self.cfg, self.builder, self.clock = kube, cfg.namespace, cfg, builder, clock

    # ------------------------------------------------------------------ the pod
    def _image(self) -> str:
        rollout = self.kube.get_rollout(self.ns, C.ROLLOUT_NAME)
        return self.cfg.test_image or ((rollout or {}).get("spec") or {}).get("image") or self.cfg.default_image

    def build_pod(self, test_id: str, name: str, request: dict[str, Any], image: str) -> dict[str, Any]:
        link: dict[str, Any] = {"mode": request["link_mode"], "latencyMs": request["srt_latency_ms"],
                                "encryptionBits": request["encryption_bits"], "ristBufferMs": request["rist_buffer_ms"]}
        if request["passphrase"]:
            link["passphraseSecretRef"] = {"name": secret_name(test_id)}
        spec = {"sourceId": "input-test", "url": request["url"], "interface": request["interface"], "enabled": True,
                "captureSeconds": CAPTURE_S, "link": link}
        cr = {"metadata": {"name": "input-test"}, "spec": spec}
        mbps, basis = basis_mbps(spec, None, None, self.cfg.model)
        resources, _ = desired_resources(spec, mbps, 0, self.cfg.model)
        listen = None
        if classify(spec) == C.CLASS_LISTENER:                  # the port of the address: the sender is pointed at it
            listen = ("", urlsplit(request["url"]).port)
        version = re.sub(r"[^A-Za-z0-9_.-]", "", image.rsplit(":", 1)[-1])[:63].strip("_.-") if ":" in image else "0"
        pod = self.builder.render(cr, image=image, version=version or "0", resources=resources, sized_mbps=mbps, basis=basis,
                                  active=True, record=False, listen=listen)
        meta, pspec = pod["metadata"], pod["spec"]
        meta["name"] = name
        meta.pop("ownerReferences", None)
        meta["labels"].pop(C.L_CR, None)
        meta["labels"].pop(C.L_SOURCE_KEY, None)
        meta["labels"].update({C.L_MANAGED_BY: MANAGED_BY, L_TEST: test_id})
        pspec.pop("priorityClassName", None)                    # a test never pushes another pod off the node
        pspec.update(restartPolicy="Never", activeDeadlineSeconds=LIMIT_S, terminationGracePeriodSeconds=2)
        if listen:
            pspec["nodeSelector"].pop("kubernetes.io/hostname", None)
        main = pspec["containers"][0]
        main.pop("livenessProbe", None)
        main.pop("resizePolicy", None)
        main["args"] = ["python", "-m", "probe_worker", "test"]
        unused = ("captures", "slots")                          # a test writes nothing to the media volume
        pspec["volumes"] = [v for v in pspec["volumes"] if v["name"] not in unused]
        main["volumeMounts"] = [m for m in main["volumeMounts"] if m["name"] not in unused]
        return pod

    def _pods(self, selector: str = L_TEST) -> list[dict[str, Any]]:
        return self.kube.list_pods(self.ns, selector)

    def _delete(self, pod: dict[str, Any]) -> None:
        try:
            self.kube.delete_pod(self.ns, pv.name(pod), uid=pv.uid(pod), grace_s=0)
        except Conflict:
            pass                                                # another pod of this name by now

    def _old(self, pod: dict[str, Any]) -> bool:
        age = self.clock() - pv.created_at(pod)
        return age > LIMIT_S + 5 or (pv.is_terminal(pod) and age > READ_S)

    # ------------------------------------------------------------------ requests
    def start(self, doc: Any) -> tuple[int, dict[str, Any]]:
        try:
            request = check(doc)
            test_id = secrets.token_hex(4)
            image = self._image()
            pod = self._create(test_id, request, image)
        except Refused as exc:
            text = str(exc)
            if "without an interface" in text:
                text = "choose the network interface for a multicast address"
            return 400, {"error": text}
        except ValueError as exc:
            return 400, {"error": str(exc)}
        except KubeError as exc:
            log("inputtest.create_failed", level="error", status=exc.status)
            return 503, {"error": UNAVAILABLE}
        if pod is None:
            return 429, {"error": BUSY_ERROR}
        if request["passphrase"]:
            try:
                self.kube.create_secret(self.ns, {
                    "apiVersion": "v1", "kind": "Secret", "type": "Opaque",
                    "metadata": {"name": secret_name(test_id), "labels": {L_TEST: test_id},
                                 "ownerReferences": [{"apiVersion": "v1", "kind": "Pod", "name": pv.name(pod),
                                                      "uid": pv.uid(pod)}]},
                    "stringData": {"passphrase": request["passphrase"]}})
            except KubeError as exc:
                log("inputtest.secret_failed", level="error", status=exc.status)
                try:
                    self._delete(pod)
                except KubeError:
                    pass                                        # the sweep deletes it
                return 503, {"error": UNAVAILABLE}
        log("inputtest.started", id=test_id, pod=pv.name(pod))
        return 202, {"id": test_id}

    def _create(self, test_id: str, request: dict[str, Any], image: str) -> dict[str, Any] | None:
        """The created pod, or None when both names are taken by tests that still run."""
        for name in NAMES:
            try:
                return self.kube.create_pod(self.ns, self.build_pod(test_id, name, request, image))
            except Conflict:
                continue
        old = [pod for pod in self._pods() if pv.name(pod) in NAMES and self._old(pod)]
        for pod in sorted(old, key=pv.created_at):              # take over the name of a finished test
            self._delete(pod)
            try:
                return self.kube.create_pod(self.ns, self.build_pod(test_id, pv.name(pod), request, image))
            except Conflict:
                continue
        return None

    def get(self, test_id: str) -> tuple[int, dict[str, Any]]:
        if not re.fullmatch(r"[0-9a-f]{8}", test_id):
            return 404, {"error": UNKNOWN_ERROR}
        try:
            pods = self._pods(f"{L_TEST}={test_id}")
            if not pods:
                return 404, {"error": UNKNOWN_ERROR}
            return 200, self._answer(pods[0])
        except KubeError as exc:
            log("inputtest.read_failed", level="error", status=exc.status)
            return 503, {"error": UNAVAILABLE}

    def _answer(self, pod: dict[str, Any]) -> dict[str, Any]:
        message = ((pv.container_status(pod).get("state") or {}).get("terminated") or {}).get("message") or ""
        try:
            answer = json.loads(message)
            if isinstance(answer, dict) and answer.get("state") in ("done", "failed"):
                return answer
        except ValueError:
            pass
        age = self.clock() - pv.created_at(pod)
        if (pod.get("status") or {}).get("reason") == "DeadlineExceeded" or age > LIMIT_S + 5:
            answer = result("failed", NO_NODE if pv.unschedulable_message(pod) else TOO_LONG)
        elif pv.is_terminal(pod):
            answer = result("failed", NOT_RUN)
        elif pv.phase(pod) == "Pending" and age > PENDING_S:
            answer = result("failed", NO_NODE)
        else:
            return result("running")
        self._delete(pod)
        return answer

    # ------------------------------------------------------------------ cleanup
    def sweep(self) -> int:
        """Delete test pods (and with them their Secrets) older than KEEP_S. Returns how many."""
        old = [pod for pod in self._pods() if self.clock() - pv.created_at(pod) > KEEP_S]
        for pod in old:
            self._delete(pod)
        return len(old)

    def sweep_forever(self, interval_s: float = 10.0, stop: Any = None) -> None:
        stop = stop or threading.Event()
        while True:
            try:
                self.sweep()
            except Exception as exc:                            # noqa: BLE001
                log("inputtest.sweep_failed", level="warning", error=type(exc).__name__)
            if stop.wait(interval_s):
                return


def secret_name(test_id: str) -> str:
    return f"ls-inputtest-{test_id}"                            # "ls-": the only Secrets the admission policy lets a probe mount
