"""SMTP and Microsoft Graph delivery against in-test fakes: TLS modes, certificates, auth, retry classification, partial refusal, SSRF, tokens."""
import base64
import email
import socket
import tempfile
import time
import unittest
from email import policy
from pathlib import Path
from unittest import mock

from streamscope import notify
from streamscope.notify import DeliveryError, normalise_channel, render_email, send_email

from .fakes import Certs, FakeGraph, FakeSMTP
from .test_email_settings import CLIENT, GRAPH_SECRET, PASSWORD, TENANT, graph, smtp

CFG = {"public_url": "", "instance_name": "lab-ny-01"}
ITEM = {"severity": "critical", "subject": "Sports 1 HD", "title": "Input down", "text": "No packets for 15 s", "meta": [], "ts": 1_700_000_000.0,
        "link": "", "code": "INPUT_DOWN", "since": 1_699_999_990.0}


def payload_for(channel, items=None):
    return render_email(channel, items or [ITEM], CFG)


class SmtpBase(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dir = tempfile.TemporaryDirectory()
        cls.certs = Certs(Path(cls.dir.name))

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def setUp(self):
        if not self.certs.ok:
            self.skipTest("openssl command line tool not available")
        self.servers = []

    def tearDown(self):
        for server in self.servers:
            server.close()

    def server(self, **kw):
        server = FakeSMTP(certs=self.certs, **kw)
        self.servers.append(server)
        return server

    def channel(self, **extra):
        return normalise_channel(smtp(host="mail.test", ca_pem=self.certs.ca_text, **extra), {})

    def send(self, server, channel=None, payload=None, **kw):
        channel = channel or self.channel()
        return send_email(channel, payload or payload_for(channel), timeout=5, smtp_override=server.target, **kw)

    def parsed(self, server, n=-1):
        return email.message_from_bytes(server.messages[n]["data"], policy=policy.default)


class SmtpDelivery(SmtpBase):
    def test_starttls_login_and_a_multipart_message(self):
        server = self.server()
        channel = self.channel(to="ops@corp.com, noc@corp.com", cc="boss@corp.com", bcc="audit@corp.com", from_name="StreamInsight lab")
        detail = self.send(server, channel)
        self.assertEqual(detail, "Accepted by mail.test:587 for 4 recipients")
        sent = server.messages[0]
        self.assertTrue(sent["tls"])
        self.assertEqual((sent["user"], sent["from"]), ("alerts@corp.com", "alerts@corp.com"))
        self.assertEqual(sorted(sent["rcpts"]), ["audit@corp.com", "boss@corp.com", "noc@corp.com", "ops@corp.com"])
        msg = self.parsed(server)
        self.assertEqual(msg["To"].addresses[0].addr_spec, "ops@corp.com")
        self.assertEqual(msg["Cc"].addresses[0].addr_spec, "boss@corp.com")
        self.assertIsNone(msg["Bcc"])
        self.assertNotIn("audit@corp.com", server.messages[0]["data"].decode())
        self.assertEqual(msg["Auto-Submitted"], "auto-generated")
        self.assertEqual(msg["X-Auto-Response-Suppress"], "All")
        self.assertEqual((msg["X-StreamInsight-Severity"], msg["X-StreamInsight-Count"], msg["X-StreamInsight-Instance"]), ("critical", "1", "lab-ny-01"))
        self.assertEqual(msg["From"].addresses[0].display_name, "StreamInsight lab")
        self.assertEqual(msg.get_content_type(), "multipart/alternative")
        self.assertEqual([p.get_content_type() for p in msg.iter_parts()], ["text/plain", "text/html"])
        self.assertIn("Input down", msg.get_body(("plain",)).get_content())
        self.assertTrue(msg["Message-ID"].endswith("@corp.com>"))
        self.assertIn("[StreamInsight] CRITICAL · Sports 1 HD — Input down (lab-ny-01)", msg["Subject"])

    def test_text_format_is_a_single_plain_part(self):
        server = self.server()
        self.send(server, self.channel(format="text"))
        msg = self.parsed(server)
        self.assertEqual(msg.get_content_type(), "text/plain")

    def test_the_password_never_goes_over_the_wire_before_tls(self):
        server = self.server()
        self.send(server)
        joined = "\n".join(server.transcript)
        self.assertNotIn(PASSWORD, joined)
        self.assertNotIn(base64.b64encode(f"\0alerts@corp.com\0{PASSWORD}".encode()).decode(), joined)
        self.assertNotIn("AUTH", joined)
        self.assertIn("STARTTLS", joined)

    def test_implicit_tls_on_465(self):
        server = self.server(implicit_tls=True)
        channel = self.channel(security="tls")
        self.assertEqual(channel["port"], 465)
        self.assertEqual(self.send(server, channel), "Accepted by mail.test:465 for 1 recipient")
        self.assertTrue(server.messages[0]["tls"])

    def test_non_ascii_credentials_use_auth_plain_utf8(self):
        server = self.server(auth="PLAIN")
        channel = self.channel(username="ünï@corp.com", password="pässwörd", from_addr="alerts@corp.com")
        self.send(server, channel)
        self.assertEqual(server.messages[0]["user"], "ünï@corp.com")

    def test_relay_by_address_without_tls_or_login(self):
        server = FakeSMTP(certs=None, offer_starttls=False, auth="")
        self.servers.append(server)
        channel = normalise_channel(smtp(host="relay.corp.local", security="none", auth="none", username="", password="", from_addr="si@corp.com", port=25), {})
        self.assertEqual(send_email(channel, payload_for(channel), timeout=5, smtp_override=server.target), "Accepted by relay.corp.local:25 for 1 recipient")
        self.assertFalse(server.messages[0]["tls"])
        self.assertEqual(server.messages[0]["user"], "")

    def test_a_server_without_starttls_is_an_error_not_a_downgrade(self):
        server = self.server(offer_starttls=False)
        with self.assertRaises(DeliveryError) as caught:
            self.send(server)
        self.assertFalse(caught.exception.retry)
        self.assertIn("STARTTLS", str(caught.exception))
        self.assertEqual(server.messages, [])
        self.assertNotIn("AUTH", "\n".join(server.transcript))

    def test_unknown_certificate_and_wrong_host_name_are_refused_without_retry(self):
        server = self.server()
        untrusted = normalise_channel(smtp(host="mail.test"), {})  # no custom CA
        with self.assertRaises(DeliveryError) as caught:
            self.send(server, untrusted)
        self.assertFalse(caught.exception.retry)
        self.assertIn("certificate not trusted", str(caught.exception))
        wrong_name = self.server(tls_cert=self.certs.other)
        with self.assertRaises(DeliveryError) as caught:
            self.send(wrong_name)
        self.assertIn("certificate not trusted", str(caught.exception))
        self.assertFalse(caught.exception.retry)
        self.assertEqual(server.messages + wrong_name.messages, [])

    def test_insecure_option_accepts_an_untrusted_certificate(self):
        server = self.server()
        channel = normalise_channel(smtp(host="anything.example", tls_verify=False), {})
        self.assertEqual(self.send(server, channel), "Accepted by anything.example:587 for 1 recipient")

    def test_authentication_failure_is_a_clear_final_error(self):
        server = self.server(users={"alerts@corp.com": "different"})
        with self.assertRaises(DeliveryError) as caught:
            self.send(server)
        self.assertFalse(caught.exception.retry)
        self.assertIn("535: the server rejected the user name or password", str(caught.exception))
        self.assertNotIn(PASSWORD, str(caught.exception))

    def test_retry_classification(self):
        cases = (("MAIL", "421 4.3.2 service shutting down", True), ("MAIL", "450 4.2.1 mailbox busy", True), ("MAIL", "451 4.3.0 try later", True),
                 ("MAIL", "452 4.3.1 insufficient storage", True), ("MAIL", "550 5.7.1 relay access denied", False), ("MAIL", "553 5.1.8 bad sender", False),
                 ("MAIL", "554 5.7.1 rejected", False), ("END", "451 4.7.1 greylisted", True), ("END", "554 5.6.0 content rejected", False),
                 ("AUTH", "530 5.7.57 not authenticated", False))
        for key, reply, retry in cases:
            server = self.server()
            server.fail[key] = [reply, reply, reply]  # smtplib tries every AUTH mechanism the server offers
            with self.assertRaises(DeliveryError, msg=reply) as caught:
                self.send(server)
            self.assertEqual(caught.exception.retry, retry, reply)
            self.assertIn(reply.split()[0], str(caught.exception))
        # hints
        server = self.server()
        server.fail["MAIL"] = ["550 5.7.60 SendAsDenied"]
        with self.assertRaises(DeliveryError) as caught:
            self.send(server)
        self.assertIn("may not send as that From address", str(caught.exception))

    def test_disconnect_after_data_and_a_dead_port_are_retried(self):
        server = self.server()
        server.drop_after_data = True
        with self.assertRaises(DeliveryError) as caught:
            self.send(server)
        self.assertTrue(caught.exception.retry)
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        with self.assertRaises(DeliveryError) as caught:
            send_email(self.channel(), payload_for(self.channel()), timeout=2, smtp_override=("127.0.0.1", port))
        self.assertTrue(caught.exception.retry)
        self.assertIn("connection failed", str(caught.exception))

    def test_a_slow_server_times_out_and_is_retried(self):
        server = self.server()
        server.delay["END"] = 3
        started = time.monotonic()
        with self.assertRaises(DeliveryError) as caught:
            send_email(self.channel(), payload_for(self.channel()), timeout=0.6, smtp_override=server.target)
        self.assertLess(time.monotonic() - started, 2.9)
        self.assertTrue(caught.exception.retry)

    def test_partial_refusal_counts_as_sent_and_all_refused_fails(self):
        server = self.server()
        server.rcpt_refuse = {"bad@corp.com": "550 5.1.1 no such user"}
        channel = self.channel(to="ops@corp.com, bad@corp.com, noc@corp.com")
        detail = self.send(server, channel)
        self.assertTrue(detail.startswith("partial: 1 of 3 recipients refused: bad@corp.com (550 5.1.1 no such user)"), detail)
        self.assertEqual(sorted(server.messages[0]["rcpts"]), ["noc@corp.com", "ops@corp.com"])
        server.rcpt_refuse = {"ops@corp.com": "550 5.1.1 nope"}
        with self.assertRaises(DeliveryError) as caught:
            self.send(server, self.channel())
        self.assertFalse(caught.exception.retry)
        self.assertIn("all 1 recipients refused", str(caught.exception))

    def test_server_replies_are_trimmed(self):
        server = self.server()
        server.fail["MAIL"] = ["550 " + "x" * 2000]
        with self.assertRaises(DeliveryError) as caught:
            self.send(server)
        self.assertLess(len(str(caught.exception)), 300)

    def test_one_connection_per_message(self):
        server = self.server()
        self.send(server)
        self.send(server)
        self.assertEqual((server.connections, len(server.messages)), (2, 2))


class SsrfGuard(unittest.TestCase):
    def test_resolved_metadata_and_link_local_addresses_are_refused(self):
        def fake(addresses):
            return lambda host, port, **kw: [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (a, port)) for a in addresses]

        with mock.patch("streamscope.notify.socket.getaddrinfo", fake(["169.254.169.254"])):
            with self.assertRaises(DeliveryError) as caught:
                notify._check_addr("metadata.attacker.example", 587)
        self.assertFalse(caught.exception.retry)
        with mock.patch("streamscope.notify.socket.getaddrinfo", fake(["169.254.169.254", "10.1.2.3"])):
            self.assertEqual(notify._check_addr("mixed.example", 587), "10.1.2.3")
        for ok in ("127.0.0.1", "192.168.1.1", "10.0.0.5", "172.16.3.4", "93.184.216.34"):
            with mock.patch("streamscope.notify.socket.getaddrinfo", fake([ok])):
                self.assertEqual(notify._check_addr("h.example", 25), ok)
        with mock.patch("streamscope.notify.socket.getaddrinfo", side_effect=socket.gaierror(8, "Name or service not known")):
            with self.assertRaises(DeliveryError) as caught:
                notify._check_addr("nope.invalid", 25)
        self.assertTrue(caught.exception.retry)

    def test_send_never_connects_to_a_forbidden_address(self):
        channel = normalise_channel(smtp(host="sneaky.example"), {})
        with mock.patch("streamscope.notify.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("169.254.169.254", 587))]):
            with mock.patch("streamscope.notify.smtplib.SMTP") as smtp_class:
                with self.assertRaises(DeliveryError):
                    send_email(channel, payload_for(channel), timeout=1)
        smtp_class.return_value.connect.assert_not_called()

    def test_the_socket_goes_to_the_checked_address_while_the_certificate_is_checked_against_the_host_name(self):
        channel = normalise_channel(smtp(host="mail.corp.example"), {})
        with mock.patch("streamscope.notify.socket.getaddrinfo", return_value=[(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("10.9.8.7", 587))]):
            with mock.patch("streamscope.notify.smtplib.SMTP") as smtp_class:
                smtp_class.return_value.sendmail.return_value = {}
                send_email(channel, payload_for(channel), timeout=1)
        instance = smtp_class.return_value
        self.assertEqual(instance._host, "mail.corp.example")
        instance.connect.assert_called_once_with("10.9.8.7", 587)
        instance.starttls.assert_called_once()
        context = instance.starttls.call_args.kwargs["context"]
        self.assertTrue(context.check_hostname)
        self.assertEqual(context.minimum_version.name, "TLSv1_2")


class GraphDelivery(unittest.TestCase):
    def setUp(self):
        notify._GRAPH_TOKENS.clear()
        self.graph = FakeGraph()
        self.channel = normalise_channel(graph(bcc="audit@corp.com"), {})
        self.addCleanup(self.graph.close)

    def send(self, **kw):
        return send_email(self.channel, payload_for(self.channel), timeout=5, endpoints=self.graph.endpoints, **kw)

    def test_token_request_and_a_mime_send_that_parses_to_our_message(self):
        self.assertEqual(self.send(), "Accepted by Microsoft 365 (202)")
        call = self.graph.token_calls[0]
        self.assertEqual(call["path"], f"/{TENANT}/oauth2/v2.0/token")
        self.assertEqual(call["content_type"], "application/x-www-form-urlencoded")
        self.assertEqual(call["form"], {"grant_type": "client_credentials", "client_id": CLIENT, "client_secret": GRAPH_SECRET, "scope": "https://graph.microsoft.com/.default"})
        sent = self.graph.sends[0]
        self.assertEqual(sent["path"], "/v1.0/users/alerts@corp.com/sendMail")
        self.assertEqual((sent["auth"], sent["content_type"]), ("Bearer token-1", "text/plain"))
        msg = email.message_from_bytes(base64.b64decode(sent["body"]), policy=policy.default)
        self.assertEqual(msg["Bcc"].addresses[0].addr_spec, "audit@corp.com")  # Graph has no envelope: Bcc travels in the headers
        self.assertEqual(msg["To"].addresses[0].addr_spec, "ops@corp.com")
        self.assertIn("Input down", msg["Subject"])
        self.assertEqual([p.get_content_type() for p in msg.iter_parts()], ["text/plain", "text/html"])

    def test_the_token_is_cached_until_five_minutes_before_expiry(self):
        self.send()
        self.send()
        self.assertEqual(len(self.graph.token_calls), 1)
        self.assertEqual(len(self.graph.sends), 2)
        key = next(iter(notify._GRAPH_TOKENS))
        token, expires = notify._GRAPH_TOKENS[key]
        notify._GRAPH_TOKENS[key] = (token, time.time() + 299)  # inside the 5 minute margin
        self.send()
        self.assertEqual(len(self.graph.token_calls), 2)

    def test_the_cache_key_includes_the_secret(self):
        self.send()
        other = normalise_channel(graph(client_secret="a-different-secret"), {})
        with self.assertRaises(DeliveryError) as caught:
            send_email(other, payload_for(other), timeout=5, endpoints=self.graph.endpoints)
        self.assertIn("client secret rejected or expired", str(caught.exception))
        self.assertFalse(caught.exception.retry)
        self.assertNotIn("a-different-secret", str(caught.exception))

    def test_invalid_client_is_final_and_names_the_fix(self):
        self.graph.token_script = [(401, {"error": "invalid_client", "error_description": "AADSTS7000222: The provided client secret keys are expired."})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertFalse(caught.exception.retry)
        self.assertIn("client secret rejected or expired", str(caught.exception))
        self.assertEqual(self.graph.sends, [])

    def test_token_endpoint_trouble_is_retried(self):
        self.graph.token_script = [(503, {"error": "temporarily_unavailable"})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertTrue(caught.exception.retry)

    def test_unknown_tenant_hint(self):
        self.graph.token_script = [(400, {"error": "invalid_request", "error_description": "AADSTS90002: Tenant 'x' not found."})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertIn("tenant", str(caught.exception))

    def test_send_status_classification(self):
        cases = ((429, {"Retry-After": "7"}, True), (503, {}, True), (504, {}, True), (400, {}, False), (403, {}, False), (404, {}, False), (500, {}, False))
        for status, headers, retry in cases:
            self.graph.send_script = [(status, {"error": {"code": "Boom", "message": "text"}}, headers)]
            with self.assertRaises(DeliveryError, msg=status) as caught:
                self.send()
            self.assertEqual(caught.exception.retry, retry, status)
            self.assertIn(f"HTTP {status}", str(caught.exception))
        self.graph.send_script = [(429, {"error": {"code": "Throttled", "message": "slow down"}}, {"Retry-After": "7"})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertEqual(caught.exception.retry_after, 7.0)
        self.graph.send_script = [(403, {"error": {"code": "ErrorAccessDenied", "message": "Access is denied."}}, {})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertIn("Mail.Send", str(caught.exception))
        self.graph.send_script = [(404, {"error": {"code": "ErrorInvalidUser", "message": "no mailbox"}}, {})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertIn("sender mailbox", str(caught.exception))

    def test_a_401_drops_the_cached_token_and_the_retry_gets_a_new_one(self):
        self.send()
        self.graph.send_script = [(401, {"error": {"code": "InvalidAuthenticationToken", "message": "expired"}}, {})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertTrue(caught.exception.retry)
        self.assertEqual(notify._GRAPH_TOKENS, {})
        self.send()
        self.assertEqual(len(self.graph.token_calls), 2)
        self.assertEqual(self.graph.sends[-1]["auth"], "Bearer token-2")

    def test_connection_failure_is_retried_and_redirects_are_not_followed(self):
        dead = self.graph.endpoints
        self.graph.close()
        with self.assertRaises(DeliveryError) as caught:
            send_email(self.channel, payload_for(self.channel), timeout=2, endpoints=dead)
        self.assertTrue(caught.exception.retry)
        self.graph = FakeGraph()
        self.addCleanup(self.graph.close)
        self.graph.send_script = [(302, "", {"Location": "http://127.0.0.1:1/evil"})]
        with self.assertRaises(DeliveryError) as caught:
            self.send()
        self.assertIn("HTTP 302", str(caught.exception))

    def test_default_hosts_are_the_fixed_microsoft_endpoints(self):
        seen = []
        with mock.patch("streamscope.notify._http_post", side_effect=lambda url, *a, **k: (seen.append(url), (500, "", None))[1]):
            with self.assertRaises(DeliveryError):
                send_email(self.channel, payload_for(self.channel), timeout=1)
        self.assertEqual(seen, [f"https://login.microsoftonline.com/{TENANT}/oauth2/v2.0/token"])


if __name__ == "__main__":
    unittest.main()
