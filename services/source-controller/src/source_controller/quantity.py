"""Kubernetes resource quantities as integers: CPU in millicores, memory in bytes. Only the forms the operator and the kubelet produce."""
from __future__ import annotations

import math
import re
from decimal import Decimal

MIB = 1024 * 1024
GIB = 1024 * MIB
_BINARY = {"Ki": 1024, "Mi": MIB, "Gi": GIB, "Ti": GIB * 1024}
_DECIMAL = {"k": 10**3, "M": 10**6, "G": 10**9, "T": 10**12, "m": Decimal("0.001"), "": 1}
_RE = re.compile(r"^([0-9]+(?:\.[0-9]+)?)(Ki|Mi|Gi|Ti|k|M|G|T|m|)$")


def parse(value: object) -> Decimal:
    text = str(value).strip()
    match = _RE.match(text)
    if not match:
        raise ValueError(f"not a resource quantity: {text!r}")
    number, suffix = Decimal(match.group(1)), match.group(2)
    return number * (_BINARY[suffix] if suffix in _BINARY else _DECIMAL[suffix])


def cpu_millis(value: object) -> int:
    """'346m' -> 346, '1' -> 1000, '0.5' -> 500 (rounded up, like the API server does for sub-milli values)."""
    return int(math.ceil(parse(value) * 1000))


def memory_bytes(value: object) -> int:
    return int(math.ceil(parse(value)))


def fmt_cpu(millis: int) -> str:
    return f"{int(millis)}m"


def fmt_mem(nbytes: int) -> str:
    """Whole MiB when exact (all operator-written values are), else bytes: the API server accepts both and compares by value."""
    return f"{nbytes // MIB}Mi" if nbytes % MIB == 0 else str(int(nbytes))
