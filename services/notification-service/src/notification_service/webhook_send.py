"""The sender of webhooks in Kubernetes: `streamscope.webhooks.post` with the cluster's own addresses refused, and an error
text that says what the network policy of this service allows."""
from __future__ import annotations

import ipaddress
from typing import Any, Callable
from urllib.parse import urlsplit

from streamscope import webhooks

DATA_PORTS = (4222, 5432)          # NATS and PostgreSQL: the network policy opens them for this service, never for a webhook
POLICY_HINT = ("in Kubernetes the network policy allows ports 80 and 443 to addresses outside the cluster, "
               "(and the mail ports 25, 465 and 587) and the ports in networkPolicy.webhookPorts")


def inside(address: str, cidrs: tuple[str, ...]) -> bool:
    ip = ipaddress.ip_address(address.split("%")[0])
    ip = getattr(ip, "ipv4_mapped", None) or ip
    return any(ip in ipaddress.ip_network(cidr, strict=False) for cidr in cidrs)


def transport(cluster_cidrs: tuple[str, ...], in_cluster_allowed: bool, post: Callable[..., str] = webhooks.post) -> Callable[..., str]:
    """`cluster_cidrs`: pod and Service ranges. `in_cluster_allowed`: the operator opened a way to a receiver inside the
    cluster (networkPolicy.extraEgress); NATS and PostgreSQL stay refused."""

    def send(url: str, body: bytes, headers: dict[str, str], **options: Any) -> str:
        parts = urlsplit(url)
        port = parts.port or (443 if parts.scheme == "https" else 80)
        cluster = []

        def refused(address: str) -> bool:
            if webhooks.blocked(address):
                return True
            if inside(address, cluster_cidrs) and (port in DATA_PORTS or not in_cluster_allowed):
                cluster.append(address)
                return True
            return False

        try:
            return post(url, body, headers, refused=refused, **options)
        except webhooks.SendError as exc:
            if cluster and "cannot be used" in str(exc):
                raise webhooks.SendError("the address is inside the Kubernetes cluster; a webhook cannot be sent there") from None
            if str(exc).startswith("connection failed"):
                raise webhooks.SendError(f"{exc} ({POLICY_HINT})") from None
            raise

    return send


def from_config(cfg: Any) -> Callable[..., str]:
    return transport(getattr(cfg, "cluster_cidrs", ()), getattr(cfg, "webhooks_in_cluster", True))
