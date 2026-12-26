"""Pod configuration (design 2.2): environment from the pod template and the probe-worker-settings ConfigMap, the CR spec from the projected
downward-API file, the passphrase from the optional Secret file. No Kubernetes API access.

Errors name FIELDS only, never values (the spec holds URLs that may carry credentials in a query string).
"""
from __future__ import annotations

import json
import os
import socket
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Mapping

from streamscope import content_check

from . import __version__
from .crmap import cr_name, passphrase_ref, spec_to_legacy

DEFAULT_NATS_URL = "nats://nats.streaminsight-data.svc:4222"
DEFAULT_CAPTURE_DIR = "/var/lib/streamscope/captures"
KV_PRIMARY = "SOURCE_STATE"
KV_SHADOW = "SOURCE_STATE_SHADOW"
KV_DETAIL = "SOURCE_DETAIL"         # cycle 23 C3: pid_names / pid_packets / pes_timing of a state over 64 KiB (same key)
RING_BUFFERS = ("memory", "disk")


class ConfigError(Exception):
    """The pod cannot start; `fields` lists the offending field names (exit code 2)."""

    def __init__(self, message: str, fields: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.fields = fields


def _bool(env: Mapping[str, str], name: str, default: bool) -> bool:
    value = (env.get(name) or "").strip().lower()
    if not value:
        return default
    if value in ("1", "true", "yes", "on"):
        return True
    if value in ("0", "false", "no", "off"):
        return False
    raise ConfigError(f"{name} must be true or false", (name,))


def _number(env: Mapping[str, str], name: str, default: float, cast=float) -> Any:
    value = (env.get(name) or "").strip()
    if not value:
        return default
    try:
        return cast(value)
    except ValueError:
        raise ConfigError(f"{name} must be a number", (name,)) from None


@dataclass(frozen=True)
class Settings:
    spec_file: str = "/etc/si-probe/spec.json"
    source_name: str = ""
    pod_name: str = field(default_factory=socket.gethostname)
    pod_uid: str = ""
    node_name: str = ""
    shadow: bool = True
    active: bool = True
    nats_url: str = DEFAULT_NATS_URL
    state_interval_s: float = 2.0
    detail_bucket: str = KV_DETAIL     # PROBE_DETAIL_BUCKET; "" = off (the trimmed state only, as before)
    rcvbuf_bytes: int = 134217728
    max_capture_bytes: int | None = None
    srt_receiver: str = "auto"
    capture_dir: str = DEFAULT_CAPTURE_DIR
    thumbnail_slots: int = 4
    ts_analysis_url: str = "http://ts-analysis-api.streaminsight-ingest.svc"
    catalog_url: str = "http://media-catalog-api.streaminsight-ingest.svc"
    ring_dir: str = "/var/lib/si-ring"
    bind_group_address: bool | None = None
    supervisor: str = "process"
    run_dir: str = "/run/si-probe"
    watchdog_stall_s: float = 30.0
    cgroup_root: str = "/sys/fs/cgroup"
    test_inputs: bool = False          # 1.2.0: PROBE_TEST_INPUTS=1 accepts `file://` loopback inputs (bench image only)
    test_pacer: str = "/opt/si-loadgen/bin/si-pace"
    version: str = __version__

    @property
    def kv_bucket(self) -> str:
        return KV_SHADOW if self.shadow else KV_PRIMARY

    @property
    def passphrase_file(self) -> Path:
        return Path(self.spec_file).with_name("passphrase")

    @property
    def active_file(self) -> Path:
        """1.1.0: the downward-API projection of the pod annotation `streaminsight.io/active` (next to spec.json)."""
        return Path(self.spec_file).with_name("active")

    @property
    def content_file(self) -> Path:
        """2.4.0: the downward-API projection of the pod annotation `streaminsight.io/content` (the picture and sound checks)."""
        return Path(self.spec_file).with_name("content")

    def content_from_file(self) -> dict[str, Any] | None:
        """The receiver's check settings. None without the projection (a pod of an older source-controller): no checks, and no
        `content` in the state. Empty or unreadable: off."""
        try:
            text = self.content_file.read_text()
        except OSError:
            return None
        try:
            doc = json.loads(text) if text.strip() else {}
            zone, blocked = doc.pop("tz", "UTC"), doc.pop("blocked", None)
        except (ValueError, AttributeError, TypeError):
            doc, zone, blocked = {}, "UTC", None
        return content_check.worker_settings(doc, str(zone), str(blocked) if blocked else None)

    @property
    def expected_file(self) -> Path:
        """2.4.0: the downward-API projection of the pod annotation `streaminsight.io/expected` (the saved expected content)."""
        return Path(self.spec_file).with_name("expected")

    def expected_from_file(self) -> dict[str, Any] | None:
        """The expected content of the channel; None without the projection, without a saved state, or unreadable."""
        try:
            doc = json.loads(self.expected_file.read_text())
        except (OSError, ValueError):
            return None
        return doc if isinstance(doc, dict) else None

    def active_from_file(self) -> bool | None:
        """True/False when the annotation file says so, None when it is absent, empty or unreadable (then PROBE_ACTIVE decides)."""
        try:
            text = self.active_file.read_text().strip().strip('"').lower()
        except OSError:
            return None
        return True if text == "true" else False if text == "false" else None

    @staticmethod
    def from_env(env: Mapping[str, str] | None = None) -> "Settings":
        env = os.environ if env is None else env
        supervisor = (env.get("PROBE_SUPERVISOR") or "process").strip()
        if supervisor != "process":
            raise ConfigError("PROBE_SUPERVISOR: only 'process' is built in 1.0.0 (inline is the documented fallback)", ("PROBE_SUPERVISOR",))
        max_capture = env.get("PROBE_MAX_CAPTURE_BYTES")
        bind = env.get("PROBE_BIND_GROUP_ADDRESS")
        return Settings(
            spec_file=env.get("PROBE_SPEC_FILE") or "/etc/si-probe/spec.json",
            source_name=env.get("PROBE_SOURCE_NAME") or "",
            pod_name=env.get("POD_NAME") or socket.gethostname(),
            pod_uid=env.get("POD_UID") or "",
            node_name=env.get("NODE_NAME") or "",
            shadow=_bool(env, "PROBE_SHADOW", True),
            active=_bool(env, "PROBE_ACTIVE", True),
            nats_url=env.get("PROBE_NATS_URL") or DEFAULT_NATS_URL,
            state_interval_s=_number(env, "PROBE_STATE_INTERVAL_S", 2.0),
            detail_bucket=env.get("PROBE_DETAIL_BUCKET", KV_DETAIL).strip(),
            rcvbuf_bytes=_number(env, "PROBE_RCVBUF_BYTES", 134217728, int),
            max_capture_bytes=int(max_capture) if max_capture and max_capture.strip() else None,
            srt_receiver=env.get("PROBE_SRT_RECEIVER") or "auto",
            capture_dir=env.get("PROBE_CAPTURE_DIR") or DEFAULT_CAPTURE_DIR,
            thumbnail_slots=_number(env, "PROBE_THUMBNAIL_SLOTS", 4, int),
            ts_analysis_url=(env.get("PROBE_TS_ANALYSIS_URL") if "PROBE_TS_ANALYSIS_URL" in env else Settings.ts_analysis_url).rstrip("/"),
            catalog_url=(env.get("PROBE_CATALOG_URL") if "PROBE_CATALOG_URL" in env else Settings.catalog_url).rstrip("/"),
            ring_dir=env.get("PROBE_RING_DIR") or "/var/lib/si-ring",
            bind_group_address=_bool(env, "PROBE_BIND_GROUP_ADDRESS", False) if bind not in (None, "") else None,
            supervisor=supervisor,
            run_dir=env.get("PROBE_RUN_DIR") or "/run/si-probe",
            watchdog_stall_s=_number(env, "PROBE_WATCHDOG_STALL_S", 30.0),
            cgroup_root=env.get("PROBE_CGROUP_ROOT") or "/sys/fs/cgroup",
            test_inputs=_bool(env, "PROBE_TEST_INPUTS", False),
            test_pacer=env.get("PROBE_TEST_PACER") or "/opt/si-loadgen/bin/si-pace",
        )

    def child_settings(self) -> dict[str, Any]:
        """The keys the unmodified ProcessWorker passes to the receiver child (legacy `config.json` names)."""
        result: dict[str, Any] = {"rcvbuf_bytes": self.rcvbuf_bytes, "srt_receiver": self.srt_receiver}
        if self.max_capture_bytes is not None:
            result["max_capture_bytes"] = self.max_capture_bytes
        return result


@dataclass(frozen=True)
class ProbeConfig:
    settings: Settings
    spec: dict[str, Any]
    legacy: dict[str, Any]            # StreamConfig dict WITH the passphrase: handed to the receiver only, never logged, never published
    cr_name: str
    ring_buffer: str
    bind_group_address: bool
    test_input: Any = None            # 1.2.0: testinput.TestInput for a gated file:// source (legacy["url"] is then the loopback udp url)

    @property
    def source_id(self) -> str:
        return self.legacy["id"]

    def public(self) -> dict[str, Any]:
        return {k: v for k, v in self.legacy.items() if k != "passphrase"}


def valid_subject_token(value: str) -> bool:
    return bool(value) and not any(c in value for c in ".*> \t\r\n\0")


def load(settings: Settings) -> ProbeConfig:
    path = Path(settings.spec_file)
    try:
        spec = json.loads(path.read_text())
    except FileNotFoundError:
        raise ConfigError("spec file is missing", ("PROBE_SPEC_FILE",)) from None
    except (OSError, ValueError):
        raise ConfigError("spec file is not readable JSON", ("PROBE_SPEC_FILE",)) from None
    if not isinstance(spec, dict):
        raise ConfigError("spec must be a JSON object", ("spec",))
    source_id = spec.get("sourceId")
    if not isinstance(source_id, str) or not source_id:
        raise ConfigError("spec.sourceId is missing", ("sourceId",))
    if not valid_subject_token(source_id):
        raise ConfigError("spec.sourceId cannot be used as a NATS subject token", ("sourceId",))
    if spec.get("enabled", True) is False:
        raise ConfigError("spec.enabled is false: no pod must run for a disabled source", ("enabled",))
    ring = spec.get("ringBuffer") or "memory"
    if ring not in RING_BUFFERS:
        raise ConfigError("spec.ringBuffer must be memory or disk", ("ringBuffer",))
    bind = spec.get("bindGroupAddress", False)
    if not isinstance(bind, bool):
        raise ConfigError("spec.bindGroupAddress must be true or false", ("bindGroupAddress",))
    if settings.bind_group_address is not None:
        bind = settings.bind_group_address
    passphrase = ""
    if passphrase_ref(spec):
        try:
            passphrase = settings.passphrase_file.read_text()
        except OSError:
            raise ConfigError("passphrase file is missing", ("passphrase",)) from None
        if passphrase.endswith("\n"):
            passphrase = passphrase[:-1]
    test_input = None
    try:
        legacy = spec_to_legacy(spec, passphrase)
        from .testinput import TestInputError, is_file_url, parse as parse_test_input
        if is_file_url(legacy["url"]):
            try:
                test_input = parse_test_input(legacy["url"], settings.test_inputs, settings.test_pacer)
            except TestInputError as exc:
                raise ConfigError(str(exc), exc.fields) from None
            legacy["url"] = test_input.receiver_url
            legacy["interface"] = ""
        from dataclasses import asdict as _asdict
        from streamscope.monitor import StreamConfig
        legacy = _asdict(StreamConfig(**legacy))
    except KeyError as exc:
        raise ConfigError("spec does not map to an input", (str(exc.args[0]),)) from None
    except (TypeError, ValueError, AttributeError) as exc:
        raise ConfigError(f"spec does not map to an input ({type(exc).__name__})", ()) from None
    return ProbeConfig(settings=settings, spec=spec, legacy=legacy, cr_name=settings.source_name or cr_name(source_id),
                       ring_buffer=ring, bind_group_address=bind, test_input=test_input)
