"""Webhooks in Kubernetes: cluster addresses are refused and a failed connection says what the network policy allows."""
from __future__ import annotations

import unittest

from streamscope import webhooks

from notification_service import webhook_send

CIDRS = ("10.42.0.0/16", "10.43.0.0/16")


class Send(unittest.TestCase):
    def error(self, url: str, allowed: bool = False, post=webhooks.post) -> str:
        with self.assertRaises(webhooks.SendError) as caught:
            webhook_send.transport(CIDRS, allowed, post)(url, b"{}", {})
        return str(caught.exception)

    def test_cluster_addresses_are_refused(self):
        for url in ("http://10.43.0.20:4222/", "http://10.42.1.5:8080/x", "http://10.43.0.1/"):
            self.assertIn("inside the Kubernetes cluster", self.error(url), url)
        self.assertIn("inside the Kubernetes cluster", self.error("http://10.42.1.5:5432/", allowed=True))

    def test_other_addresses_reach_the_sender(self):
        seen = []

        def post(url, body, headers, refused):
            seen.append((refused("192.0.2.10"), refused("10.42.1.5"), refused("127.0.0.1")))
            return "HTTP 200"

        self.assertEqual(webhook_send.transport(CIDRS, True, post)("http://example.org:9000/", b"{}", {}), "HTTP 200")
        self.assertEqual(seen, [(False, False, True)])

    def test_a_failed_connection_says_what_the_policy_allows(self):
        def post(url, body, headers, refused):
            raise webhooks.SendError("connection failed: Connection refused")

        self.assertIn("ports 80 and 443", self.error("http://192.0.2.1:9000/", post=post))


if __name__ == "__main__":
    unittest.main()
