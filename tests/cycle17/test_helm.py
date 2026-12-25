"""Helm tests for deploy/notification-service 0.2.0 (cycle 17, stream B): the mail egress rule, the email test-mode redirects and their guards, the new env, and the
unchanged parts (RBAC, Secret). No cluster. Needs `helm` and PyYAML; skipped otherwise.
    python -m unittest tests.cycle17.test_helm
"""
from __future__ import annotations

import shutil
import subprocess
import unittest
from pathlib import Path

try:
    import yaml
except ImportError:                      # pragma: no cover
    yaml = None

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy" / "notification-service"
VERSION = (ROOT / "VERSION").read_text().strip()
SCRATCH10 = ROOT / "tests" / "cycle10" / "scratch-values.yaml"
HELM = shutil.which("helm")
IMG = ["--set", "image.repository=123456789012.dkr.ecr.us-east-1.amazonaws.com/streaminsight/notification-service", "--set", "image.tag=1.1.0-abc1234"]
SCRATCH = ["--set", "scratch=true", "--set", "database.schema=c17scratch", "--set", "secrets.webhooksName=si-notify-webhooks-c17", "--set", "networkPolicy.allowInternet=false",
           "--set", "testMode.enabled=true"]
needs_helm = unittest.skipUnless(HELM and yaml, "helm and PyYAML are needed")


def template(*args: str, name: str = "notification-service", ns: str = "streaminsight-staging", values: Path | None = None) -> list[dict]:
    argv = [HELM, "template", name, str(CHART), "-n", ns, *IMG, *(["-f", str(values)] if values else []), *args]
    out = subprocess.run(argv, capture_output=True, text=True)
    if out.returncode:
        raise AssertionError(out.stderr)
    return [d for d in yaml.safe_load_all(out.stdout) if d]


def kinds(docs: list[dict]) -> dict[str, dict]:
    return {f"{d['kind']}/{d['metadata']['name']}": d for d in docs}


def fails(*args: str, **kw) -> str:
    try:
        template(*args, **kw)
    except AssertionError as exc:
        return str(exc)
    raise AssertionError("expected helm to fail")


def env_of(k: dict[str, dict], deployment: str = "Deployment/notification-service") -> dict[str, str]:
    return {e["name"]: e.get("value") for e in k[deployment]["spec"]["template"]["spec"]["containers"][0]["env"]}


def wide_rules(k: dict[str, dict], policy: str = "NetworkPolicy/notification-service") -> list[dict]:
    return [r for r in k[policy]["spec"]["egress"] if any("ipBlock" in t and t["ipBlock"]["cidr"] == "0.0.0.0/0" for t in r["to"])]


@needs_helm
class Chart(unittest.TestCase):
    def test_chart_version_and_lint(self):
        meta = yaml.safe_load((CHART / "Chart.yaml").read_text())
        self.assertEqual((meta["version"], meta["appVersion"]), (VERSION, VERSION))
        self.assertEqual((ROOT / "services" / "notification-service" / "VERSION").read_text().strip(), VERSION)
        out = subprocess.run([HELM, "lint", str(CHART), *IMG], capture_output=True, text=True)
        self.assertEqual(out.returncode, 0, out.stdout + out.stderr)

    def test_mail_egress_rule_by_default(self):
        k = kinds(template())
        wide = wide_rules(k)
        self.assertEqual(len(wide), 2)
        by_ports = {tuple(sorted(p["port"] for p in r["ports"])): r for r in wide}
        self.assertEqual(set(by_ports), {(80, 443), (25, 465, 587)})
        for rule in wide:                                                      # pod and service CIDRs stay blocked for mail as well
            self.assertEqual(rule["to"][0]["ipBlock"]["except"], ["10.42.0.0/16", "10.43.0.0/16"])
            self.assertTrue(all(p["protocol"] == "TCP" for p in rule["ports"]))

    def test_mail_egress_can_be_switched_off_and_ports_changed(self):
        k = kinds(template("--set", "networkPolicy.allowMail=false"))
        self.assertEqual([sorted(p["port"] for p in r["ports"]) for r in wide_rules(k)], [[80, 443]])
        k = kinds(template("--set-json", "networkPolicy.mailPorts=[25,2525]"))
        self.assertIn([25, 2525], [sorted(p["port"] for p in r["ports"]) for r in wide_rules(k)])
        none = kinds(template("--set", "networkPolicy.enabled=false"))
        self.assertNotIn("NetworkPolicy/notification-service", none)

    def test_env_for_email(self):
        env = env_of(kinds(template()))
        self.assertEqual((env["NT_SMTP_TIMEOUT_S"], env["NT_AGENT_VERSION"], env["NT_VERSION"]), ("10", "0.16.2", VERSION))
        for name in ("NT_TEST_MODE", "NT_TEST_REDIRECT", "NT_TEST_SMTP_REDIRECT", "NT_TEST_GRAPH_REDIRECT"):
            self.assertNotIn(name, env)
        env = env_of(kinds(template("--set", "config.smtpTimeoutSeconds=20")))
        self.assertEqual(env["NT_SMTP_TIMEOUT_S"], "20")

    def test_secret_and_rbac_are_unchanged(self):
        k = kinds(template())
        secret = k["Secret/si-notify-webhooks"]
        self.assertEqual(secret["data"], {})                                    # the chart writes no email credential either
        self.assertEqual(secret["metadata"]["annotations"], {"helm.sh/resource-policy": "keep"})
        rule = k["Role/notification-service"]["rules"][0]
        self.assertEqual(rule["resourceNames"], ["si-notify-webhooks"])
        self.assertEqual(sorted(rule["verbs"]), ["get", "patch", "update"])
        self.assertEqual(rule["resources"], ["secrets"])

    def test_the_route_still_covers_preview(self):
        docs = kinds(template("--set", "route.enabled=true", "--set-json", 'route.hostnames=["si.example.com"]'))
        route = next(v for key, v in docs.items() if key.startswith("HTTPRoute/"))
        prefixes = [m["path"]["value"] for rule in route["spec"]["rules"] for m in rule["matches"]]
        self.assertTrue(any("/api/notifications".startswith(p) or p == "/api/notifications" for p in prefixes), prefixes)

    def test_no_secret_value_in_values_or_templates(self):
        for path in [CHART / "values.yaml", *sorted((CHART / "templates").glob("*"))]:
            text = path.read_text().lower()
            for needle in ("password:", "client_secret:", "bot_token:"):
                self.assertNotIn(needle, text, str(path))


@needs_helm
class ScratchTestMode(unittest.TestCase):
    def test_main_release_refuses_every_redirect(self):
        for key, value in (("testMode.smtpRedirect", "mailpit:1025"), ("testMode.graphRedirect", "http://mock:8080")):
            with self.subTest(key):
                self.assertIn("needs testMode.enabled", fails("--set", f"{key}={value}"))
                self.assertIn("only allowed in a scratch release", fails("--set", "testMode.enabled=true", "--set", f"{key}={value}"))

    def test_test_mode_needs_a_redirect_of_some_kind(self):
        self.assertIn("needs testMode.redirect", fails(*SCRATCH))

    def test_scratch_release_with_smtp_and_graph_redirects(self):
        k = kinds(template(*SCRATCH, "--set", "testMode.smtpRedirect=mailpit.si-c17-scratch.svc:1025", "--set", "testMode.graphRedirect=http://mock-graph.si-c17-scratch.svc:8080",
                           name="notification-service-c17", ns="si-c17-scratch"))
        env = env_of(k, "Deployment/notification-service-c17")
        self.assertEqual((env["NT_TEST_MODE"], env["NT_TEST_SMTP_REDIRECT"], env["NT_TEST_GRAPH_REDIRECT"]),
                         ("true", "mailpit.si-c17-scratch.svc:1025", "http://mock-graph.si-c17-scratch.svc:8080"))
        self.assertNotIn("NT_TEST_REDIRECT", env)                              # only the redirects that were asked for
        self.assertEqual(wide_rules(k, "NetworkPolicy/notification-service-c17"), [])      # the scratch release has no wide egress, mail included

    def test_scratch_release_ignores_allow_mail_and_reaches_the_catcher_through_extra_egress(self):
        extra = ["--set-json", 'networkPolicy.extraEgress=[{"to":[{"podSelector":{"matchLabels":{"app":"mailpit"}}}],"ports":[{"protocol":"TCP","port":1025}]}]']
        k = kinds(template(*SCRATCH, "--set", "testMode.smtpRedirect=mailpit.si-c17-scratch.svc:1025", "--set", "networkPolicy.allowMail=true", *extra,
                           name="notification-service-c17", ns="si-c17-scratch"))
        np = k["NetworkPolicy/notification-service-c17"]["spec"]["egress"]
        self.assertEqual(wide_rules(k, "NetworkPolicy/notification-service-c17"), [])
        self.assertTrue(any(t.get("podSelector", {}).get("matchLabels") == {"app": "mailpit"} for r in np for t in r["to"]))

    def test_the_cycle_10_scratch_values_still_render(self):
        k = kinds(template(name="notification-service-c10", ns="si-c10-scratch", values=SCRATCH10))
        env = env_of(k, "Deployment/notification-service-c10")
        self.assertEqual(env["NT_TEST_REDIRECT"], "http://mock-webhook.si-c10-scratch.svc:8080")
        self.assertEqual(wide_rules(k, "NetworkPolicy/notification-service-c10"), [])


if __name__ == "__main__":
    unittest.main()
