"""Rendered email: golden files (subject, text, HTML), structure, escaping, header injection, size and contrast (design 3 and 8.1).

Regenerate the goldens after an intended change with:  UPDATE_GOLDEN=1 PYTHONPATH=src:tests python -m unittest cycle17.test_email_render"""
import email
import os
from html.parser import HTMLParser
import re
import time
import unittest
from email import policy
from pathlib import Path

from streamscope import notify
from streamscope.notify import build_message, normalise_channel, render, render_email

from .test_email_settings import smtp

GOLDEN = Path(__file__).resolve().parent / "golden"
NOW = 1_700_000_000.0  # 2023-11-14 17:13:20 America/New_York
CFG = {"public_url": "http://streaminsight.example", "instance_name": "lab-ny-01"}
CFG_NO_LINKS = {"public_url": "", "instance_name": "lab-ny-01"}
_old_tz = os.environ.get("TZ")


def setUpModule():
    os.environ["TZ"] = "America/New_York"
    time.tzset()


def tearDownModule():
    if _old_tz is None:
        os.environ.pop("TZ", None)
    else:
        os.environ["TZ"] = _old_tz
    time.tzset()


def channel(**extra):
    return normalise_channel(smtp(name="NOC email", **extra), {})


def item(severity, ago, subject, title, text="", code="", priority=None, since=None, view="alarms/x", cfg=CFG):
    found = {"severity": severity, "subject": subject, "title": title, "text": text, "meta": [], "ts": NOW - ago, "code": code,
             "link": f"{cfg['public_url']}/#{view}" if cfg["public_url"] else ""}
    if priority:
        found["priority"] = priority
    if since is not None:
        found["since"] = since
    return found


SINGLE = [item("critical", 0, "Sports 1 HD", "Input down", "No packets for 15 s", "INPUT_DOWN", since=NOW - 15, view="alarms/sports1")]
RECOVERED = [item("ok", 0, "Sports 1 HD", "Input restored", "Receiving again after 4 min", "INPUT_RESTORED", since=NOW - 240, view="alarms/sports1")]
DIGEST = [item("repeat", 0, "Movies East", "Input unstable — 6 more outages in 15 min", "Currently receiving", "INPUT_DOWN", since=NOW - 900, view="alarms/movies")]
BURST = notify._sample_items(CFG, "burst", NOW)
MANY = [item("warning" if n % 3 else "critical", 600 - n * 5, f"Input {n:02d}", "Packet loss", f"{n} packets lost", "PACKET_LOSS", 1 if n % 3 == 0 else 2, view=f"alarms/in{n}") for n in range(60)]
CASES = {
    "single": (channel(), SINGLE, CFG, None),
    "burst": (channel(), BURST, CFG, None),
    "recovered": (channel(), RECOVERED, CFG, None),
    "digest": (channel(), DIGEST, CFG, None),
    "no-links": (channel(), notify._sample_items(CFG_NO_LINKS, "burst", NOW), CFG_NO_LINKS, None),
    "60-items": (channel(), MANY, CFG, None),
}


def render_case(name):
    ch, items, cfg, test = CASES[name] if name != "test" else (channel(), [item("info", 0, "Example input", "Example — not a real alarm", "This row shows where an alarm would appear. Nothing is wrong.", "EXAMPLE", 3)], CFG, None)
    if name == "test":
        test = notify._email_test_rows(ch)
    return render_email(ch, items, cfg, test=test)


def check_golden(case, name, parts):
    for ext, value in parts.items():
        path = GOLDEN / f"{name}.{ext}"
        if os.environ.get("UPDATE_GOLDEN"):
            path.write_text(value)
        case.assertTrue(path.exists(), f"missing golden {path.name}; run with UPDATE_GOLDEN=1")
        case.assertEqual(value, path.read_text(), f"golden {path.name} differs")


class TagCollector(HTMLParser):
    """Collects what a browser would treat as markup: no scripts, images, forms, event-handler attributes or odd link targets may appear."""

    def __init__(self):
        super().__init__()
        self.bad = []

    def handle_starttag(self, tag, attrs):
        if tag in ("script", "img", "form", "input", "iframe", "object", "embed", "link", "svg"):
            self.bad.append(tag)
        for name, value in attrs:
            if name.startswith("on") or name in ("src", "srcset", "action", "formaction"):
                self.bad.append(f"{tag}[{name}]")
            if name == "href" and not str(value).startswith("http://streaminsight.example/#"):
                self.bad.append(f"a[href={value}]")


def luminance(hex_colour):
    r, g, b = (int(hex_colour[i:i + 2], 16) / 255 for i in (1, 3, 5))
    lin = lambda c: c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4  # noqa: E731
    return 0.2126 * lin(r) + 0.7152 * lin(g) + 0.0722 * lin(b)


def contrast(a, b):
    la, lb = sorted((luminance(a), luminance(b)), reverse=True)
    return (la + 0.05) / (lb + 0.05)


class Goldens(unittest.TestCase):
    def test_every_case_matches_its_golden_files(self):
        for name in [*CASES, "test"]:
            rendered = render_case(name)
            check_golden(self, name, {"subject": rendered["subject"] + "\n", "txt": rendered["text"], "html": rendered["html"]})

    def test_text_only_message_golden(self):
        ch = channel(format="text")
        rendered = render_email(ch, BURST, CFG)
        message = build_message(ch, rendered)
        for volatile in ("Date", "Message-ID"):
            del message[volatile]
        self.assertEqual(message.get_content_type(), "text/plain")
        headers = "".join(f"{k}: {v}\n" for k, v in message.items() if k != "Content-Type")
        check_golden(self, "text-only", {"subject": rendered["subject"] + "\n", "txt": rendered["text"], "headers": headers})


class Subjects(unittest.TestCase):
    def test_single_grouped_recovered_and_prefix(self):
        self.assertEqual(render_email(channel(), SINGLE, CFG)["subject"], "[StreamInsight] CRITICAL · Sports 1 HD — Input down (lab-ny-01)")
        self.assertEqual(render_email(channel(), RECOVERED, CFG)["subject"], "[StreamInsight] RESOLVED · Sports 1 HD — Input restored (lab-ny-01)")
        self.assertEqual(render_email(channel(), BURST, CFG)["subject"], "[StreamInsight] 3 critical, 2 warning, 1 repeated, 2 recovered · 5 inputs · lab-ny-01")
        self.assertEqual(render_email(channel(subject_prefix="[NOC]"), SINGLE, CFG)["subject"], "[NOC] CRITICAL · Sports 1 HD — Input down (lab-ny-01)")
        self.assertTrue(render_email(channel(subject_prefix=""), SINGLE, CFG)["subject"].startswith("CRITICAL ·"))
        self.assertTrue(render_email(channel(), DIGEST, CFG)["subject"].startswith("[StreamInsight] REPEATED ·"))
        server_only = [item("warning", 0, "lab-ny-01", "High CPU", "CPU 93%", "HIGH_CPU")]
        two = server_only + [item("ok", 5, "lab-ny-01", "Disk space low — recovered", "", "DISK_LOW_OK")]
        self.assertEqual(render_email(channel(), two, CFG)["subject"], "[StreamInsight] 1 warning, 1 recovered · lab-ny-01")

    def test_no_emoji_and_the_length_is_capped(self):
        long_name = [item("critical", 0, "N" * 500, "T" * 500, "", "INPUT_DOWN")]
        subject = render_email(channel(), long_name, CFG)["subject"]
        self.assertLessEqual(len(subject), 200)
        for rendered in (render_email(channel(), BURST, CFG), render_email(channel(), SINGLE, CFG)):
            self.assertFalse(re.search("[\U0001F300-\U0001FAFF☀-➿]", rendered["subject"]))

    def test_a_test_email_says_so(self):
        rendered = render_case("test")
        self.assertEqual(rendered["subject"], "[StreamInsight] Test email · lab-ny-01")
        self.assertIn("Example — not a real alarm", rendered["html"])
        self.assertIn("Example — not a real alarm", rendered["text"])
        self.assertIn(">TEST<", rendered["html"])
        for secret in ("s3cret-pw",):
            self.assertNotIn(secret, rendered["html"] + rendered["text"])


class Structure(unittest.TestCase):
    def all_html(self):
        return {name: render_case(name)["html"] for name in [*CASES, "test"]}

    def test_nothing_remote_nothing_active(self):
        for name, html in self.all_html().items():
            self.assertNotRegex(html, r"(?i)<script", name)
            self.assertNotRegex(html, r"(?i)\bsrc\s*=", name)
            self.assertNotRegex(html, r"(?i)<form|<input|<iframe|<object|<embed|<img|<link\b|@import|url\(", name)
            self.assertNotRegex(html, r"(?i)\bon\w+\s*=", name)
            for link in re.findall(r'href="([^"]*)"', html):
                self.assertRegex(link, r"^http://streaminsight\.example/#", name)

    def test_head_declares_light_and_dark(self):
        html = render_case("burst")["html"]
        for needle in ('<meta name="color-scheme" content="light dark">', '<meta name="supported-color-schemes" content="light dark">', "@media (prefers-color-scheme: dark)",
                       "<!--[if mso]>", 'max-width:720px'):
            self.assertIn(needle, html)

    def test_no_link_or_button_without_a_configured_address(self):
        rendered = render_case("no-links")
        self.assertNotIn("href=", rendered["html"])
        self.assertNotIn("Open ", rendered["html"])
        self.assertNotRegex(rendered["text"], r"http|Open:")
        self.assertIn("Open alarms in StreamInsight", render_case("burst")["html"])
        self.assertIn("Open: http://streaminsight.example/#alarms", render_case("burst")["text"])

    def test_no_custom_footer_and_the_standard_footer_names_the_zone(self):
        html = render_case("burst")["html"]
        self.assertIn("Times are EST (UTC-05:00).", html)
        self.assertIn("replies are not read", html)
        self.assertIn("destination “NOC email”", html)

    def test_line_lengths_size_and_rows(self):
        for name in [*CASES, "test"]:
            rendered = render_case(name)
            for part in (rendered["text"], rendered["html"]):
                self.assertLess(max(len(line.encode()) for line in part.splitlines()), 998, name)
            for line in build_message(channel(), rendered).as_bytes().split(b"\r\n"):
                self.assertLess(len(line), 998, name)
        many = render_case("60-items")
        self.assertLess(len(many["html"].encode()), 100_000)
        self.assertEqual(many["html"].count("<b>Packet loss</b>"), 50)
        self.assertIn("+10 more events not shown", many["html"])
        self.assertIn("+10 more events not shown", many["text"])
        self.assertIn("60 notifications from 60 inputs", many["html"])
        self.assertEqual(many["count"], 60)
        # the group headers count every event, not only the shown rows
        self.assertIn("Critical (20)", many["html"])
        self.assertIn("Warning (40)", many["html"])

    def test_sorted_by_group_then_time(self):
        text = render_case("burst")["text"]
        order = [text.index(x) for x in ("CRITICAL (3)", "WARNING (2)", "REPEATED (1)", "RECOVERED (2)")]
        self.assertEqual(order, sorted(order))
        self.assertLess(text.index("Sports 1 HD — Input down"), text.index("News 24 — Input down"))

    def test_durations(self):
        text = render_case("burst")["text"]
        self.assertIn("INPUT_DOWN · ongoing", text)
        self.assertIn("INPUT_RESTORED · 4 min", text)
        self.assertIn("TR 101 290 P1 · 1.4 Continuity count error · CC_error · 15 min", text)  # the repeat digest shows its window
        self.assertIn("HIGH_CPU · ongoing", text)
        self.assertNotIn("DISK_LOW_OK ·", text)
        self.assertIn("TR 101 290 P1 · 1.4 Continuity count error · CC_error\n", text)  # an ordinary alarm has no duration

    def test_summary_lines(self):
        text = render_case("burst")["text"]
        self.assertIn("Inputs down now: Sports 1 HD, News 24", text)
        self.assertIn("Server: High CPU (warning)", text)
        restored_same_batch = [item("critical", 20, "A", "Input down", "", "INPUT_DOWN"), item("ok", 5, "A", "Input restored", "", "INPUT_RESTORED", since=NOW - 20)]
        self.assertNotIn("Inputs down now", render_email(channel(), restored_same_batch, CFG)["text"])

    def test_recovery_only_mail_has_a_green_banner(self):
        html = render_case("recovered")["html"]
        self.assertIn(notify.EMAIL_TINT["ok"][4], html)
        self.assertIn(">RESOLVED<", html)

    def test_message_structure_and_envelope(self):
        ch = channel(to="a@corp.com", cc="b@corp.com", bcc="hidden-bcc@corp.com", reply_to="noc@corp.com")
        message = build_message(ch, render_email(ch, BURST, CFG))
        raw = message.as_bytes()
        parsed = email.message_from_bytes(raw, policy=policy.default)
        self.assertEqual([p.get_content_type() for p in parsed.iter_parts()], ["text/plain", "text/html"])
        self.assertEqual(parsed["Reply-To"].addresses[0].addr_spec, "noc@corp.com")
        self.assertIsNone(parsed["Bcc"])
        self.assertNotIn(b"hidden-bcc", raw)
        self.assertEqual(parsed["Auto-Submitted"], "auto-generated")
        self.assertEqual(parsed["X-Auto-Response-Suppress"], "All")
        self.assertEqual(parsed["X-StreamInsight-Count"], "8")
        self.assertRegex(parsed["Message-ID"], r"^<.+@corp\.com>$")
        self.assertIn("Date", parsed)
        for line in raw.split(b"\r\n"):
            self.assertLess(len(line), 998)
        self.assertTrue(all(b"\r\n" in raw for _ in [0]))
        with_bcc = build_message(ch, render_email(ch, BURST, CFG), include_bcc=True)
        self.assertEqual(with_bcc["Bcc"].addresses[0].addr_spec, "hidden-bcc@corp.com")

    def test_html_survives_the_mime_round_trip(self):
        ch = channel()
        rendered = render_email(ch, BURST, CFG)
        parsed = email.message_from_bytes(build_message(ch, rendered).as_bytes(), policy=policy.default)
        self.assertEqual(parsed.get_body(("html",)).get_content().replace("\r\n", "\n").strip(), rendered["html"].strip())
        self.assertEqual(parsed.get_body(("plain",)).get_content().replace("\r\n", "\n"), rendered["text"])


class Contrast(unittest.TestCase):
    def test_banner_fills_carry_white_text_at_4_5_to_1(self):
        for severity, colours in notify.EMAIL_TINT.items():
            self.assertGreaterEqual(contrast("#ffffff", colours[4]), 4.5, severity)

    def test_tints_light_and_dark(self):
        for severity, (bg, fg, dark_bg, dark_fg, _) in notify.EMAIL_TINT.items():
            self.assertGreaterEqual(contrast(fg, bg), 4.5, f"{severity} light")
            self.assertGreaterEqual(contrast(dark_fg, dark_bg), 4.5, f"{severity} dark")

    def test_muted_text_on_the_panels(self):
        self.assertGreaterEqual(contrast("#60636a", "#ffffff"), 4.5)
        self.assertGreaterEqual(contrast("#a3a7ae", "#1e1f22"), 4.5)
        self.assertGreaterEqual(contrast("#8ab4f8", "#1e1f22"), 4.5)
        self.assertGreaterEqual(contrast("#285ea8", "#ffffff"), 4.5)


HOSTILE = [
    '<img src=x onerror=alert(1)>', '"onmouseover="alert(1)', "a & b < c > d", "‮evil‬", "x\r\nBcc: evil@example.com", "<script>alert(1)</script>",
    "x\nSubject: injected", "back\\slash 'quote' `tick`", "\x00nul\x85nel ls",
]


class Escaping(unittest.TestCase):
    def render_hostile(self, value, fmt="html"):
        ch = normalise_channel(smtp(name="NOC email", format=fmt), {})
        items = [item("critical", 0, value, value, value, "INPUT_DOWN", view="alarms/x"), item("warning", 5, "other", value, value, "CC_error", 1)]
        items[0]["link"] = "http://streaminsight.example/#alarms/" + "x"
        cfg = {**CFG, "instance_name": value}
        return ch, render_email(ch, items, cfg)

    def test_html_is_escaped_everywhere(self):
        for value in HOSTILE:
            _, rendered = self.render_hostile(value)
            html = rendered["html"]
            tags = TagCollector()
            tags.feed(html)
            self.assertEqual(tags.bad, [], repr(value))
            self.assertNotRegex(html, "[‪-‮⁦-⁩]")
        _, rendered = self.render_hostile("a & b < c > d")
        self.assertIn("a &amp; b &lt; c &gt; d", rendered["html"])

    def test_a_hostile_link_cannot_break_out_or_use_another_scheme(self):
        ch = channel()
        for link in ('javascript:alert(1)', 'http://x.example/"><script>alert(1)</script>', "data:text/html,x", "http://x.example/ a", "ftp://x.example/", ""):
            it = item("critical", 0, "A", "Input down", "t", "INPUT_DOWN")
            it["link"] = link
            html = render_email(ch, [it], CFG)["html"]
            self.assertNotIn("javascript:", html)
            self.assertNotIn("<script", html)
        good = item("critical", 0, "A", "Input down", "t", "INPUT_DOWN")
        good["link"] = 'http://x.example/?a=1&b="2"'
        self.assertIn('href="http://x.example/?a=1&amp;b=&quot;2&quot;"', render_email(ch, [good], CFG)["html"])

    def test_header_injection_through_every_field_and_input_name(self):
        for value in ("x\r\nBcc: evil@example.com", "x\nSubject: injected", "\x00\x85nasty Bcc: e@e.com"):
            for fmt in ("html", "text"):
                ch = channel()
                ch.update(from_name=value, subject_prefix=value, name=value)  # as if settings.json were edited by hand
                _, rendered = self.render_hostile(value, fmt)
                rendered = render_email(ch, [item("critical", 0, value, value, value, "INPUT_DOWN")], {**CFG, "instance_name": value})
                raw = build_message(ch, rendered).as_bytes()
                head = raw.split(b"\r\n\r\n", 1)[0]
                parsed = email.message_from_bytes(raw, policy=policy.default)
                self.assertIsNone(parsed["Bcc"])
                self.assertEqual(len(parsed.get_all("Subject")), 1)
                self.assertNotIn(b"evil@example.com", head.replace(b"\r\n ", b" ").split(b"Subject:")[0])
                self.assertEqual(sum(1 for line in head.split(b"\r\n") if line.lower().startswith(b"bcc:")), 0)
                self.assertNotRegex(parsed["Subject"], r"[\r\n]")
                self.assertNotRegex(str(parsed["From"]), r"[\r\n]")
                self.assertNotRegex(parsed["X-StreamInsight-Instance"], r"[\r\n]")

    def test_the_text_part_has_no_control_characters_from_names(self):
        for value in HOSTILE:
            _, rendered = self.render_hostile(value, "text")
            self.assertNotRegex(rendered["text"].replace("\n", ""), "[\x00-\x1f\x7f-\x9f‪-‮⁦-⁩]")

    def test_non_ascii_names_and_display_names_round_trip(self):
        ch = channel(from_name="Überwachung — Köln")
        it = item("critical", 0, "Das Erste HD · 日本語", "Eingang ausgefallen", "Kein Signal für 15 s", "INPUT_DOWN")
        rendered = render_email(ch, [it], CFG)
        parsed = email.message_from_bytes(build_message(ch, rendered).as_bytes(), policy=policy.default)
        self.assertEqual(parsed["From"].addresses[0].display_name, "Überwachung — Köln")
        self.assertIn("Das Erste HD · 日本語", parsed["Subject"])
        self.assertIn("Kein Signal für 15 s", parsed.get_body(("plain",)).get_content())


class WebhooksUnchanged(unittest.TestCase):
    def test_render_still_returns_the_webhook_payloads_and_email_returns_a_dict(self):
        url, body = render({"type": "slack", "url": "https://hooks.slack.com/services/T/B/X"}, SINGLE, CFG)
        self.assertEqual(url, "https://hooks.slack.com/services/T/B/X")
        self.assertIn("attachments", body)
        target, payload = render(channel(), SINGLE, CFG)
        self.assertEqual(target, "")
        self.assertEqual(set(payload), {"subject", "text", "html", "preheader", "count", "severity", "instance"})


if __name__ == "__main__":
    unittest.main()
