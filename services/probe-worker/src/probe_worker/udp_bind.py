"""`bindGroupAddress` (design 6.3): bind the multicast socket to `(group, port)` instead of `("", port)`.

`BindGroupMixin._run_udp` is a copy of `streamscope.monitor.StreamWorker._run_udp` (baseline 1eab3b9, lines 454-508) in which exactly one
expression differs: the argument of `sock.bind`. `tests/test_udp_bind.py` compares the AST of this copy with the installed baseline and
allows only that node to differ, so a different baseline fails the build instead of silently diverging. Used only through
`child.worker_class()` when `spec.bindGroupAddress` (or PROBE_BIND_GROUP_ADDRESS=true) is set; the default is the unmodified method.
"""
from __future__ import annotations

import socket
import struct
import time
from urllib.parse import urlparse

from streamscope.monitor import (IP_MULTICAST_ALL, SO_RXQ_OVFL, SO_TIMESTAMPNS, interface_address, join_multicast_group)

__all__ = ["BindGroupMixin"]


class BindGroupMixin:
    def _run_udp(self) -> None:
        parsed = urlparse(self.config.url)
        if not parsed.hostname or not parsed.port:
            raise ValueError("input URL requires host and port")
        address = interface_address(self.config.interface)
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        is_multicast = bool(socket.inet_aton(parsed.hostname)[0] & 0xF0 == 0xE0)
        if is_multicast and IP_MULTICAST_ALL is not None:
            # Linux otherwise delivers every host-joined multicast group on this reused port to every socket.
            sock.setsockopt(socket.IPPROTO_IP, IP_MULTICAST_ALL, 0)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF, self.rcvbuf_requested)
        # The kernel silently caps this at net.core.rmem_max, so report what was really granted.
        self.rcvbuf_bytes = sock.getsockopt(socket.SOL_SOCKET, socket.SO_RCVBUF)
        kernel_ts = False
        if SO_TIMESTAMPNS:
            try:
                sock.setsockopt(socket.SOL_SOCKET, SO_TIMESTAMPNS, 1)
                kernel_ts = True
            except OSError:
                pass
        count_drops = False
        if SO_RXQ_OVFL:
            try:
                sock.setsockopt(socket.SOL_SOCKET, SO_RXQ_OVFL, 1)
                count_drops = True
            except OSError:
                pass
        sock.bind((parsed.hostname if is_multicast else "", parsed.port))      # <- the ONLY change (design 6.3)

        def read() -> tuple[bytes, float]:
            if not (kernel_ts or count_drops):
                data = sock.recv(65535)
                return data, time.time()
            data, ancillary, _, _ = sock.recvmsg(65535, 128)
            arrival = None
            for level, kind, payload in ancillary:
                if level != socket.SOL_SOCKET:
                    continue
                if kind == SO_TIMESTAMPNS and len(payload) >= 16:
                    seconds, nanos = struct.unpack("qq", payload[:16])
                    arrival = seconds + nanos / 1e9
                elif kind == SO_RXQ_OVFL and len(payload) >= 4:
                    self.socket_drops = struct.unpack("I", payload[:4])[0]
            return data, arrival if arrival is not None else time.time()

        try:
            if is_multicast:
                join_multicast_group(sock, parsed.hostname, address)
            sock.setblocking(False)
            self.status = "running"
            self.timestamp_source = "kernel" if kernel_ts else "application"
            self._receive(read, sock.fileno())
        finally:
            sock.close()
