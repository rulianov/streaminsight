"""Email destination validation, D-9 secret re-entry, redaction and the guard that no hard-coded secret tuple is left (design 2.1, 2.3, 7, 8.1)."""
import json
import re
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from streamscope import notify
from streamscope.notify import Notifier, normalise_channel, normalise_email, public_channel

PASSWORD = "s3cret-pw"
GRAPH_SECRET = "graph-secret-value"
TENANT = "contoso.onmicrosoft.com"
CLIENT = "11111111-2222-3333-4444-555555555555"


def smtp(**extra):
    return {"type": "email", "name": "NOC email", "host": "smtp.corp.local", "username": "alerts@corp.com", "password": PASSWORD,
            "to": "ops@corp.com", **extra}


def graph(**extra):
    return {"type": "email", "name": "M365", "transport": "graph", "tenant_id": TENANT, "client_id": CLIENT, "client_secret": GRAPH_SECRET,
            "sender": "alerts@corp.com", "to": ["ops@corp.com"], **extra}


RELAY = {"security": "none", "auth": "none", "username": "", "password": "", "from_addr": "alerts@corp.com"}


def refused(case, data, text, previous=None):
    with case.assertRaises(ValueError) as caught:
        normalise_channel(data, previous or {})
    case.assertIn(text, str(caught.exception))


class SmtpFields(unittest.TestCase):
    def test_defaults_for_a_minimal_destination(self):
        ch = normalise_channel(smtp(), {})
        self.assertEqual((ch["transport"], ch["security"], ch["port"], ch["auth"], ch["tls_verify"]), ("smtp", "starttls", 587, "login", True))
        self.assertEqual((ch["from_addr"], ch["from_name"], ch["subject_prefix"], ch["min_interval_s"], ch["format"]),
                         ("alerts@corp.com", "StreamInsight", "[StreamInsight]", 60, "html"))
        self.assertEqual((ch["to"], ch["cc"], ch["bcc"], ch["reply_to"], ch["ca_pem"]), (["ops@corp.com"], [], [], "", ""))
        self.assertEqual(ch["type"], "email")

    def test_security_sets_the_default_port_and_ports_are_allow_listed(self):
        self.assertEqual(normalise_channel(smtp(security="tls"), {})["port"], 465)
        self.assertEqual(normalise_channel(smtp(**RELAY), {})["port"], 25)
        for port in (25, 465, 587, 2525, 1025):
            self.assertEqual(normalise_channel(smtp(port=str(port)), {})["port"], port)
        refused(self, smtp(port=8080), "port 8080 is not a mail port (25, 465, 587, 2525, 1025)")
        refused(self, smtp(port="x"), "port must be a number")

    def test_signing_in_over_plain_text_is_refused(self):
        refused(self, smtp(security="none"), "use STARTTLS or TLS when signing in")
        ch = normalise_channel(smtp(**RELAY), {})
        self.assertEqual((ch["auth"], ch["username"], ch["password"]), ("none", "", ""))
        refused(self, smtp(security="bogus"), "security must be")
        refused(self, smtp(auth="kerberos"), "sign-in must be")

    def test_host_rules(self):
        for good in ("smtp.corp.local", "mailhost", "10.1.2.3", "127.0.0.1", "::1", "[2001:db8::25]", "relay-1.example.com"):
            normalise_channel(smtp(host=good), {})
        for bad in ("", "smtp://x.com", "x.com/path", "x.com:25", "a b.com", "0.0.0.0", "::", "224.0.0.1", "169.254.169.254", "fe80::1", "::ffff:169.254.169.254",
                    "fd00:ec2::254", "-bad.com", "a" * 64 + ".com"):
            with self.assertRaises(ValueError, msg=bad):
                normalise_channel(smtp(host=bad), {})

    def test_loopback_and_private_hosts_are_allowed(self):
        self.assertEqual(normalise_channel(smtp(host="192.168.1.5"), {})["host"], "192.168.1.5")
        self.assertEqual(normalise_channel(smtp(host="192.0.2.105"), {})["host"], "192.0.2.105")

    def test_account_fields(self):
        refused(self, smtp(username=""), "enter the account user name")
        refused(self, smtp(username="a\r\nb"), "control characters")
        refused(self, smtp(password=""), "enter the password")
        refused(self, smtp(password="x" * 513), "at most 512")
        refused(self, smtp(username="u" * 257), "too long")
        self.assertEqual(normalise_channel(smtp(username="svc-account", from_addr="alerts@corp.com"), {})["username"], "svc-account")
        refused(self, smtp(username="svc-account"), "enter the From address")

    def test_from_name_prefix_interval_and_format(self):
        refused(self, smtp(from_name="Bob\r\nBcc: x@y.com"), "line breaks")
        refused(self, smtp(from_name="n" * 81), "too long")
        refused(self, smtp(subject_prefix="[x]\nBcc: a@b.com"), "line breaks")
        refused(self, smtp(subject_prefix="p" * 41), "too long")
        self.assertEqual(normalise_channel(smtp(subject_prefix=""), {})["subject_prefix"], "")
        refused(self, smtp(min_interval_s=3601), "between 0 and 3600")
        refused(self, smtp(min_interval_s="x"), "whole number")
        self.assertEqual(normalise_channel(smtp(min_interval_s=0), {})["min_interval_s"], 0)
        refused(self, smtp(format="pdf"), "HTML or text")
        self.assertEqual(normalise_channel(smtp(format="text"), {})["format"], "text")

    def test_unknown_transport_and_type_text(self):
        refused(self, smtp(transport="ews"), "choose SMTP server or Microsoft 365")
        refused(self, {"type": "sms", "name": "x"}, "Microsoft Teams, Slack, Telegram or email")


class Addresses(unittest.TestCase):
    def test_lists_are_split_deduplicated_and_capped(self):
        ch = normalise_channel(smtp(to="a@x.com, B@x.com;a@X.com\nc@x.com", cc=["d@x.com", "b@x.com"], bcc="e@x.com e@x.com"), {})
        self.assertEqual(ch["to"], ["a@x.com", "B@x.com", "c@x.com"])
        self.assertEqual(ch["cc"], ["d@x.com"])  # b@x.com is already in To
        self.assertEqual(ch["bcc"], ["e@x.com"])
        many = ",".join(f"u{i}@x.com" for i in range(50))
        self.assertEqual(len(normalise_channel(smtp(to=many), {})["to"]), 50)
        refused(self, smtp(to=many, cc="extra@x.com"), "at most 50 recipients")
        refused(self, smtp(to="", cc="", bcc=""), "add at least one recipient")

    def test_address_syntax(self):
        for good in ("a@x.com", "first.last+tag@sub.example.co.uk", "a@localhost", "o'brien@x.org", "A_B-c@x1.io"):
            normalise_channel(smtp(to=good), {})
        for bad in ("bob@", "@x.com", "bob", "bob@x", "a b@x.com", "a@x..com", "a..b@x.com", ".a@x.com", "a.@x.com", "bob@-x.com", "a@x.com>", "<a@x.com>",
                    "a\"b@x.com", "ünï@x.com", "a@exämple.com", ("a" * 65) + "@x.com", "a@" + ("b" * 64) + ".com", "a(b)@x.com", "a\\b@x.com"):
            with self.assertRaises(ValueError, msg=bad):
                normalise_channel(smtp(to=bad), {})
        refused(self, smtp(to="bob@"), "NOC email: “bob@” is not a valid email address")
        refused(self, smtp(reply_to="nope"), "not a valid email address")
        refused(self, smtp(from_addr="nope"), "not a valid email address")

    def test_error_text_never_carries_control_characters(self):
        with self.assertRaises(ValueError) as caught:
            normalise_channel(smtp(to="x\r\nBcc: evil@example.com"), {})
        self.assertNotRegex(str(caught.exception), r"[\r\n]")


class CaCertificate(unittest.TestCase):
    PEM = None

    @classmethod
    def setUpClass(cls):
        from .fakes import Certs
        cls.dir = tempfile.TemporaryDirectory()
        cls.certs = Certs(Path(cls.dir.name))

    @classmethod
    def tearDownClass(cls):
        cls.dir.cleanup()

    def setUp(self):
        if not self.certs.ok:
            self.skipTest("openssl command line tool not available")

    def test_valid_pem_is_kept_and_junk_or_keys_are_refused(self):
        ch = normalise_channel(smtp(ca_pem=self.certs.ca_text), {})
        self.assertIn("BEGIN CERTIFICATE", ch["ca_pem"])
        refused(self, smtp(ca_pem="not a certificate"), "PEM")
        key = (Path(self.dir.name) / "good.key").read_text()
        refused(self, smtp(ca_pem=self.certs.ca_text + key), "BEGIN CERTIFICATE")
        refused(self, smtp(ca_pem="-----BEGIN CERTIFICATE-----\nAAAA\n-----END CERTIFICATE-----"), "not valid PEM")
        refused(self, smtp(ca_pem=self.certs.ca_text * 40), "too long")


class GraphFields(unittest.TestCase):
    def test_minimal_destination(self):
        ch = normalise_channel(graph(), {})
        self.assertEqual((ch["transport"], ch["from_addr"], ch["sender"], ch["tenant_id"]), ("graph", "alerts@corp.com", "alerts@corp.com", TENANT))
        self.assertNotIn("host", ch)
        self.assertNotIn("password", ch)
        self.assertEqual(normalise_channel(graph(tenant_id=CLIENT), {})["tenant_id"], CLIENT)
        self.assertEqual(normalise_channel(graph(from_addr="noc@corp.com"), {})["from_addr"], "noc@corp.com")

    def test_ids_and_sender(self):
        refused(self, graph(tenant_id="nope"), "tenant")
        refused(self, graph(client_id="nope"), "GUID")
        refused(self, graph(sender="nope"), "valid email address")
        refused(self, graph(client_secret=""), "enter the client secret")
        refused(self, graph(client_secret="x" * 513), "too long")


class SecretReentry(unittest.TestCase):
    """D-9: a saved password / client secret is reused only while the endpoint and account are unchanged."""

    def saved(self, data=None):
        ch = normalise_channel(data or smtp(), {})
        return {ch["id"]: ch}, ch

    def blank(self, ch, **changes):
        return {**{k: v for k, v in ch.items() if k not in ("password", "client_secret")}, **changes}

    def test_blank_password_is_kept_when_nothing_relevant_changed(self):
        prev, ch = self.saved()
        again = normalise_channel(self.blank(ch, name="Renamed", to=["x@corp.com"], from_name="Ops"), prev)
        self.assertEqual(again["password"], PASSWORD)
        self.assertEqual(again["id"], ch["id"])

    def test_changing_host_port_user_security_or_tls_verify_requires_the_password_again(self):
        prev, ch = self.saved()
        for change in ({"host": "evil.example.com"}, {"port": 2525}, {"username": "other@corp.com"}, {"security": "tls", "port": 465}, {"tls_verify": False}):
            refused(self, self.blank(ch, **change), "enter the password again", prev)
            # typing it makes the change acceptable
            normalise_channel({**self.blank(ch, **change), "password": "new-pw"}, prev)

    def test_auth_none_to_login_and_type_change_need_a_password(self):
        prev, ch = self.saved(smtp(**RELAY))
        refused(self, self.blank(ch, auth="login", security="starttls", port=587, username="u@corp.com"), "enter the password", prev)
        prev, ch = self.saved()
        refused(self, {**self.blank(ch), "type": "email", "transport": "graph", "tenant_id": TENANT, "client_id": CLIENT, "sender": "a@corp.com"},
                "enter the client secret", prev)

    def test_graph_secret_is_kept_only_for_the_same_tenant_and_client(self):
        prev, ch = self.saved(graph())
        self.assertEqual(normalise_channel(self.blank(ch, sender="other@corp.com"), prev)["client_secret"], GRAPH_SECRET)
        refused(self, self.blank(ch, tenant_id="evil.onmicrosoft.com"), "enter the client secret again", prev)
        refused(self, self.blank(ch, client_id="99999999-2222-3333-4444-555555555555"), "enter the client secret again", prev)

    def test_a_secret_of_a_different_channel_type_is_never_reused(self):
        prev, ch = self.saved()
        other = {ch["id"]: {**ch, "type": "slack"}}
        refused(self, self.blank(ch), "enter the password", other)

    def test_through_the_notifier_save_path_like_the_ui_does(self):
        with tempfile.TemporaryDirectory() as d:
            notifier = Notifier(Path(d) / "n.json", list, threaded=False)
            saved = notifier.save({"channels": [smtp()]})
            channels = saved["settings"]["channels"]
            self.assertEqual(notifier.settings["channels"][0]["password"], PASSWORD)
            # the UI re-posts the public view (no secret) on every unrelated change
            notifier.save({"channels": [{**channels[0], "name": "Renamed"}]}, saved["revision"])
            self.assertEqual(notifier.settings["channels"][0]["password"], PASSWORD)
            with self.assertRaises(ValueError):
                notifier.save({"channels": [{**channels[0], "host": "evil.example.com"}]}, notifier.revision)
            self.assertEqual(notifier.settings["channels"][0]["host"], "smtp.corp.local")
            reloaded = Notifier(Path(d) / "n.json", list, threaded=False)
            self.assertEqual(reloaded.load_error, "")
            self.assertEqual(reloaded.settings["channels"][0]["password"], PASSWORD)
            self.assertEqual(oct(Path(d, "n.json").stat().st_mode & 0o777), "0o600")

    def test_insecure_tls_is_logged_as_a_warning_on_save(self):
        with tempfile.TemporaryDirectory() as d:
            notifier = Notifier(Path(d) / "n.json", list, threaded=False)
            with self.assertLogs("streamscope.notify", "WARNING") as logs:
                notifier.save({"channels": [smtp(tls_verify=False)]})
            self.assertIn("does not verify", logs.output[0])
            self.assertNotIn(PASSWORD, logs.output[0])


class Redaction(unittest.TestCase):
    def test_public_channel_drops_every_secret_and_never_hints_at_one(self):
        for data, secret in ((smtp(), PASSWORD), (graph(), GRAPH_SECRET)):
            ch = normalise_channel(data, {})
            view = public_channel(ch)
            self.assertNotIn(secret, json.dumps(view))
            self.assertEqual((view["hint"], view["configured"]), ("", True))
            for field in notify.SECRET_FIELDS:
                self.assertNotIn(field, view)
        relay = public_channel(normalise_channel(smtp(**RELAY), {}))
        self.assertTrue(relay["configured"])
        stripped = {k: v for k, v in normalise_channel(smtp(), {}).items() if k != "password"}
        self.assertFalse(public_channel(stripped)["configured"])

    def test_webhook_public_view_is_unchanged(self):
        url = "https://hooks.slack.com/services/T000/B000/XXXXXXXXXXXXXXXXXXXXXXXX"
        view = public_channel({"id": "aaaaaaaa", "type": "slack", "name": "S", "enabled": True, "url": url})
        self.assertEqual(view, {"id": "aaaaaaaa", "type": "slack", "name": "S", "enabled": True, "hint": "hooks.slack.com/…XXXX", "configured": True})

    def test_no_hard_coded_secret_tuple_is_left_in_notify(self):
        source = (Path(notify.__file__)).read_text()
        self.assertNotRegex(source, r'\(\s*"url"\s*,\s*"bot_token"\s*\)')
        self.assertEqual(notify.SECRET_FIELDS, ("url", "bot_token", "password", "client_secret"))

    def test_secret_values_never_reach_the_settings_response_log_or_warning(self):
        with tempfile.TemporaryDirectory() as d:
            notifier = Notifier(Path(d) / "n.json", list, threaded=False)
            notifier.save({"channels": [smtp(), graph()]})
            text = json.dumps(notifier.public())
            for secret in (PASSWORD, GRAPH_SECRET):
                self.assertNotIn(secret, text)


class Constants(unittest.TestCase):
    def test_the_contract_with_the_service_vendoring_list(self):
        for name in ("SECRET_FIELDS", "EMAIL_TRANSPORTS", "SMTP_SECURITY", "SMTP_PORTS", "SMTP_DEFAULT_PORT", "EMAIL_ADDR", "MAIL_HOST", "GUID", "EMAIL_CTRL",
                     "MAX_RECIPIENTS", "EMAIL_ROWS", "MAX_CA_PEM", "SMTP_TIMEOUT_S", "GRAPH_LOGIN", "GRAPH_API", "GRAPH_SCOPE", "EMAIL_TINT", "EMAIL_WORD",
                     "DEFAULT_SUBJECT_PREFIX", "_GRAPH_TOKENS", "_GRAPH_LOCK"):
            self.assertTrue(hasattr(notify, name), name)
        self.assertEqual(notify.TYPES["email"], "Email")
        self.assertEqual((notify.MAX_RECIPIENTS, notify.EMAIL_ROWS, notify.SMTP_TIMEOUT_S, notify.MAX_CA_PEM), (50, 50, 10, 16384))
        self.assertEqual(notify.GRAPH_LOGIN, "https://login.microsoftonline.com")
        self.assertEqual(notify.GRAPH_API, "https://graph.microsoft.com/v1.0")
        self.assertEqual(set(notify.EMAIL_TINT), set(notify.ORDER))
        self.assertEqual(set(notify.EMAIL_WORD), set(notify.ORDER))


if __name__ == "__main__":
    unittest.main()
