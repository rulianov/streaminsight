"""Names shared by every module: API coordinates, labels, annotations, condition types (design 2, 3)."""
from __future__ import annotations

GROUP = "streaminsight.io"
VERSION = "v1alpha1"
PLURAL = "livesources"
ROLLOUT_PLURAL = "proberollouts"
ROLLOUT_NAME = "default"
KIND = "LiveSource"
API_VERSION = f"{GROUP}/{VERSION}"
CONTAINER = "probe"
FIELD_MANAGER = "source-controller"

# labels on the pod
L_MANAGED_BY = "app.kubernetes.io/managed-by"
MANAGED_BY = "source-controller"
L_CR = "streaminsight.io/cr"                       # CR name (informer index; <= 54 characters)
L_CLASS = "streaminsight.io/probe-class"
L_SOURCE_KEY = "streaminsight.io/source-key"

# annotations on the CR (read only; the operator never writes them)
A_ENGINE = "streaminsight.io/engine"
A_RECORD = "streaminsight.io/record"
A_SHADOW = "streaminsight.io/shadow"
A_SETTINGS = "streaminsight.io/settings"           # 2.4.0: channel settings (written by source-registry); only `content` is used here
A_RESTART_AT = "streaminsight.io/restart-at"       # cycle 16a: a new value makes the operator replace the pod (written by source-registry)

# annotations on the pod (hysteresis memory lives here, so a restarted operator keeps it)
A_SPEC = "streaminsight.io/spec"
A_SPEC_GENERATION = "streaminsight.io/spec-generation"
A_SOURCE_NAME = "streaminsight.io/source-name"
A_TEMPLATE_HASH = "streaminsight.io/template-hash"
A_SIZED_BPS = "streaminsight.io/sized-bitrate-bps"
A_SIZED_BASIS = "streaminsight.io/sized-basis"
A_LIMIT_FLOOR = "streaminsight.io/limit-floor-bytes"
A_LAST_RESIZE = "streaminsight.io/last-resize"      # "<unix>:<reason>"
A_LAST_GROW = "streaminsight.io/last-grow"          # unix seconds, any grow reason
A_LAST_SHRINK = "streaminsight.io/last-shrink"
A_ACTIVE = "streaminsight.io/active"
A_CONTENT = "streaminsight.io/content"             # 2.4.0: the picture and sound checks of this pod's probe (absent: off)
A_EXPECTED = "streaminsight.io/expected"           # 2.4.0: the saved expected content, for the probe's CONTENT_CHANGED record
A_PIN = "streaminsight.io/pinned-until"             # "<unix>:<mbps>"  (flapping source)
A_RESTARTS_HANDLED = "streaminsight.io/restarts-handled"
A_RESTART_HANDLED_AT = "streaminsight.io/restart-handled-at"   # the CR's restart-at value this pod was created for
A_LISTEN_PORT = "streaminsight.io/listen-port"
A_MODEL_VERSION = "streaminsight.io/model-version"
A_TEMPLATE_REV = "streaminsight.io/template-rev"

CLASS_CNI = "cni"
CLASS_MULTICAST = "multicast-host"
CLASS_LISTENER = "listener-host"

# condition types written to LiveSource.status.conditions
C_SCHEDULED = "Scheduled"
C_RESIZED = "Resized"
C_MEMORY = "MemoryHeadroom"
C_CONFIG = "ConfigValid"

PHASES = ("Pending", "Running", "Restarting", "Unschedulable", "Disabled")

# start of status.reason when the running probe was built from other settings; source-registry shows it (profiles)
NOT_IN_EFFECT = "the saved settings are not in effect yet"
