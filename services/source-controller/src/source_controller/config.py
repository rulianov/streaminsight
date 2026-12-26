"""Operator configuration: one JSON document (ConfigMap `source-controller-config`, path SC_CONFIG_FILE) plus a few env overrides.

The JSON is nested by topic (`model`, `sizing`, `resize`, `rates`, ...) with camelCase keys; every field has the design default, so an empty
document is a valid configuration. Unknown keys are an error (a typo in a safety threshold must not be silently ignored).
"""
from __future__ import annotations

import json
import os
import re
import socket
from dataclasses import dataclass, field, fields, replace
from typing import Any, Mapping

from .model import Model
from .quantity import GIB


def _snake(name: str) -> str:
    return re.sub(r"([A-Z])", lambda m: "_" + m.group(1).lower(), name)


@dataclass(frozen=True)
class Config:
    # identity / placement
    namespace: str = "streaminsight-ingest"            # LiveSources, pods, ProbeRollout
    self_namespace: str = "streaminsight-staging"      # the operator and its Lease
    lease_name: str = "source-controller"
    lease_duration_s: float = 15.0
    lease_renew_s: float = 10.0
    lease_retry_s: float = 2.0
    pod_identity: str = field(default_factory=socket.gethostname)
    default_image: str = ""                            # used when no ProbeRollout object exists
    test_image: str = ""                               # image of input-test pods; "" = the image new probes get
    template_dir: str = "/opt/source-controller/templates"
    test_inputs: bool = False                          # cycle 14: `file://` loopback test inputs (class cni); production keeps false
    apparmor_unconfined: bool = True                   # k3s value (plan 10.5)
    shadow_default: bool = True                        # annotation streaminsight.io/shadow absent
    nats_url: str = "nats://nats.streaminsight-data.svc:4222"
    http_port: int = 8080
    workers: int = 8
    resync_s: float = 600.0
    resync_jitter: float = 0.2
    # 2.4.0: black, frozen and silent checks (trial): channels checked at once, and the zone of their quiet times
    content_check_limit: int = 4
    content_check_timezone: str = "UTC"
    # model
    model: Model = field(default_factory=Model)
    max_memory_limit: int = 8 * GIB                    # user decision 7
    max_node_fraction: float = 0.5
    # growth / shrink triggers (design 4.3 - 4.6, user decision 5)
    sizing_ewma_tau_s: float = 60.0                    # slow EWMA: shrink side, status.measured.bitrateBps
    sizing_grow_tau_s: float = 5.0                     # fast EWMA (5 s): grow trigger and target (a 60 s tau would size 20 -> 40 Mb/s to 35 after the 60 s hold)
    sizing_peak_window_s: float = 600.0
    sizing_grow_band: float = 1.10
    sizing_grow_hold_s: float = 60.0
    sizing_safety_ratio: float = 0.80
    sizing_safety_samples: int = 2
    sizing_safety_headroom: float = 0.60               # new limit >= working set / 0.6
    sizing_safety_cooldown_s: float = 60.0
    sizing_oom_limit_factor: float = 1.5
    sizing_oom_condition_s: float = 3600.0
    sizing_min_pod_age_s: float = 600.0
    sizing_kv_stale_s: float = 10.0
    sizing_model_min_interval_s: float = 600.0
    sizing_model_per_hour: int = 3
    sizing_flap_changes: int = 3
    sizing_flap_pin_s: float = 86400.0
    sizing_shrink_enabled: bool = True
    sizing_shrink_ratio: float = 0.75
    sizing_shrink_after_s: float = 1800.0              # the cool-down: the lower level must hold for the WHOLE window
    sizing_shrink_quiet_after_grow_s: float = 21600.0  # and no grow of any kind in this long (>= shrink_after_s)
    sizing_shrink_min_interval_s: float = 21600.0
    sizing_shrink_limits: bool = False                 # user decision 5: requests only until G5 shows RSS falls
    sizing_shrink_request_floor: float = 1.10          # requests never below 1.1 x working set
    sizing_shrink_limit_ws_ratio: float = 0.70
    # resize actuation (design 4.4, 4.6, 4.7)
    resize_enabled: bool = True
    resize_container: str = "probe"
    resize_error_retry_s: float = 300.0
    resize_error_max: int = 3
    resize_infeasible_hold_s: float = 1800.0
    resize_shrink_inprogress_s: float = 300.0
    resize_shrink_error_hold_s: float = 21600.0
    resize_settle_s: float = 5.0                       # recheck interval while the kubelet applies a resize
    relocate_enabled: bool = False
    relocate_deferred_s: float = 900.0
    # make-before-break / flip
    replace_ready_timeout_s: float = 60.0              # new pod Running but KV not `running`
    replace_pending_timeout_s: float = 600.0           # new pod not Running at all (pull, schedule)
    replace_backoff_s: float = 300.0                   # after a failed replacement
    flip_back_grace_s: float = 600.0
    flip_back_max_wait_s: float = 3600.0
    # rate limits (design 6)
    rate_create: float = 10.0
    rate_create_burst: float = 20.0
    rate_delete: float = 10.0
    rate_delete_burst: float = 20.0
    rate_resize: float = 5.0
    rate_resize_burst: float = 10.0
    rate_resize_urgent: float = 2.0
    rate_status: float = 20.0
    rate_status_burst: float = 40.0
    rate_events: float = 5.0
    events_per_cr_s: float = 600.0
    rollout_max_unavailable_percent: float = 5.0
    # listener-host
    listener_port_lo: int = 20000
    listener_port_hi: int = 29999
    listener_label: str = "streaminsight.io/listener"

    def with_(self, **kw: Any) -> "Config":
        return replace(self, **kw)

    @staticmethod
    def from_mapping(doc: Mapping[str, Any] | None) -> "Config":
        known = {f.name: f for f in fields(Config)}
        out: dict[str, Any] = {}

        def put(name: str, value: Any, path: str) -> None:
            if name not in known:
                raise ValueError(f"unknown configuration key: {path}")
            kind = known[name].type
            if name == "max_memory_limit" and isinstance(value, str):
                from .quantity import memory_bytes
                out[name] = memory_bytes(value)
            elif name == "model":
                out[name] = Model.from_mapping(value)
            elif "bool" in str(kind):
                out[name] = bool(value)
            elif "int" in str(kind) and "float" not in str(kind):
                out[name] = int(value)
            elif "float" in str(kind):
                out[name] = float(value)
            else:
                out[name] = value

        for key, value in (doc or {}).items():
            if key == "model":
                put("model", value, key)
            elif isinstance(value, Mapping):
                for sub, inner in value.items():
                    put(f"{key}_{_snake(sub)}", inner, f"{key}.{sub}")
            else:
                put(_snake(key), value, key)
        return Config(**out)

    @staticmethod
    def load(env: Mapping[str, str] | None = None) -> "Config":
        env = os.environ if env is None else env
        path = env.get("SC_CONFIG_FILE", "")
        doc: dict[str, Any] = {}
        if path:
            with open(path, "rb") as handle:
                doc = json.load(handle)
        cfg = Config.from_mapping(doc)
        overrides: dict[str, Any] = {}
        if env.get("SC_NAMESPACE"):
            overrides["namespace"] = env["SC_NAMESPACE"]
        if env.get("SC_SELF_NAMESPACE"):
            overrides["self_namespace"] = env["SC_SELF_NAMESPACE"]
        if env.get("SC_TEST_IMAGE"):
            overrides["test_image"] = env["SC_TEST_IMAGE"]
        if env.get("SC_DEFAULT_IMAGE"):
            overrides["default_image"] = env["SC_DEFAULT_IMAGE"]
        if env.get("SC_TEMPLATE_DIR"):
            overrides["template_dir"] = env["SC_TEMPLATE_DIR"]
        if env.get("SC_NATS_URL"):
            overrides["nats_url"] = env["SC_NATS_URL"]
        if env.get("SC_CONTENT_CHECK_LIMIT"):
            overrides["content_check_limit"] = int(env["SC_CONTENT_CHECK_LIMIT"])
        if env.get("SC_CONTENT_CHECK_TIMEZONE"):
            overrides["content_check_timezone"] = env["SC_CONTENT_CHECK_TIMEZONE"]
        if env.get("POD_NAME"):
            overrides["pod_identity"] = env["POD_NAME"]
        return cfg.with_(**overrides)
