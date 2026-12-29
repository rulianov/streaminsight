"""Cycle 20 W5/W9: offline render checks of deploy/media-ingest (helm template, no cluster). Skipped without helm.

Run: python3 -m unittest discover -s tests/cycle20/ingest-chart -v"""
import json
import shutil
import subprocess
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
CHART = ROOT / "deploy/media-ingest"
BASE = ["--set", "image.repository=r/media-ingest", "--set", "image.tag=1.0.0-abc1234"]


def render(*args):
    out = subprocess.run(["helm", "template", "mi", str(CHART), "-n", "streaminsight-ingest", *BASE, *args],
                         capture_output=True, text=True)
    return out.returncode, out.stdout, out.stderr


def docs(text):
    import yaml  # PyYAML ships with most Python installs that have helm tooling; skip otherwise
    return [d for d in yaml.safe_load_all(text) if d]


@unittest.skipIf(shutil.which("helm") is None, "helm not installed")
class ChartTests(unittest.TestCase):
    def setUp(self):
        try:
            import yaml  # noqa: F401
        except ImportError:
            self.skipTest("PyYAML not installed")

    def test_default_has_no_upload_servers_and_route_off(self):
        code, out, err = render()
        self.assertEqual(code, 0, err)
        kinds = sorted((d["kind"], d["metadata"]["name"]) for d in docs(out))
        self.assertNotIn(("Deployment", "media-ingest-sftp"), kinds)
        self.assertNotIn(("HTTPRoute", "media-ingest"), kinds)
        dep = next(d for d in docs(out) if d["kind"] == "Deployment")
        sc = dep["spec"]["template"]["spec"]["containers"][0]["securityContext"]
        self.assertTrue(sc["readOnlyRootFilesystem"] and sc["runAsNonRoot"])
        env = {e["name"]: e.get("value") for e in dep["spec"]["template"]["spec"]["containers"][0]["env"]}
        self.assertEqual(json.loads(env["MEDIA_INGEST_DENY_CIDRS"]), ["10.42.0.0/16", "10.43.0.0/16"])
        self.assertEqual(json.loads(env["MI_UPLOAD_SERVERS"]), {})

    def test_lab_values_render_everything_safely(self):
        code, out, err = render("-f", str(CHART / "examples/values-lab.yaml"), "--set", "route.enabled=true")
        self.assertEqual(code, 0, err)
        items = docs(out)
        by = {(d["kind"], d["metadata"]["name"]): d for d in items}
        for proto in ("sftp", "ftp", "smb"):
            dep = by[("Deployment", f"media-ingest-{proto}")]
            self.assertEqual(dep["spec"]["replicas"], 0)                 # off until enabled in Admin
            mounts = dep["spec"]["template"]["spec"]["containers"][0]["volumeMounts"]
            inbox = next(m for m in mounts if m["name"] == "inbox")
            self.assertEqual(inbox["subPath"], "pq/inbox")               # only the inbox is reachable
            svc = by[("Service", f"media-ingest-{proto}")]
            self.assertEqual(svc["spec"]["loadBalancerSourceRanges"], ["192.0.2.0/24", "203.0.113.0/24"])
            self.assertEqual(svc["spec"]["externalTrafficPolicy"], "Local")
            policy = by[("NetworkPolicy", f"media-ingest-{proto}")]
            cidrs = [p["ipBlock"]["cidr"] for p in policy["spec"]["ingress"][0]["from"]]
            self.assertEqual(cidrs, ["192.0.2.0/24", "203.0.113.0/24"])
        ftp = by[("Deployment", "media-ingest-ftp")]["spec"]["template"]["spec"]["containers"][0]
        self.assertTrue(ftp["securityContext"]["runAsNonRoot"])
        self.assertEqual(ftp["securityContext"]["capabilities"], {"drop": ["ALL"]})
        ports = [p["port"] for p in by[("Service", "media-ingest-ftp")]["spec"]["ports"]]
        self.assertEqual(ports[0], 21)
        self.assertEqual(ports[1:], list(range(30000, 30020)))
        sftp = by[("Deployment", "media-ingest-sftp")]["spec"]["template"]["spec"]["containers"][0]
        self.assertEqual(sftp["securityContext"]["capabilities"]["drop"], ["ALL"])
        self.assertNotIn("SYS_ADMIN", sftp["securityContext"]["capabilities"]["add"])
        self.assertEqual(by[("NetworkPolicy", "media-ingest-sftp")]["spec"]["egress"], [])
        role = by[("Role", "media-ingest")]
        secret_rule = next(r for r in role["rules"] if r["resources"] == ["secrets"])
        self.assertEqual(sorted(secret_rule["resourceNames"]), ["si-ingest-sources", "si-upload-accounts"])
        self.assertNotIn("list", secret_rule["verbs"])
        route = by[("HTTPRoute", "media-ingest")]
        paths = [m["path"]["value"] for m in route["spec"]["rules"][0]["matches"]]
        self.assertEqual(paths, ["/api/ingest", "/api/upload-servers", "/api/inbox"])
        api_policy = by[("NetworkPolicy", "media-ingest")]
        internet = next(e for e in api_policy["spec"]["egress"] if "ipBlock" in e["to"][0]
                        and e["to"][0]["ipBlock"]["cidr"] == "0.0.0.0/0")
        self.assertEqual(internet["to"][0]["ipBlock"]["except"], ["10.42.0.0/16", "10.43.0.0/16"])

    def test_ftp_egress_for_active_mode_and_fixed_ports(self):
        code, out, err = render("-f", str(CHART / "examples/values-lab.yaml"), "--set",
                                "uploadServers.allowedNetworksMax={192.0.2.0/24,10.0.0.0/8,10.42.7.0/24}")
        self.assertEqual(code, 0, err)
        by = {(d["kind"], d["metadata"]["name"]): d for d in docs(out)}
        egress = by[("NetworkPolicy", "media-ingest-ftp")]["spec"]["egress"]
        self.assertEqual(len(egress), 3)                              # DNS, the API, the clients
        self.assertEqual(egress[2]["ports"], [{"protocol": "TCP", "port": 1024, "endPort": 65535}])
        # pod / Service CIDRs inside a client network are cut out; a network inside them is left out
        self.assertEqual([p["ipBlock"] for p in egress[2]["to"]],
                         [{"cidr": "192.0.2.0/24"}, {"cidr": "10.0.0.0/8", "except": ["10.42.0.0/16", "10.43.0.0/16"]}])
        api = by[("Deployment", "media-ingest")]["spec"]["template"]["spec"]["containers"][0]
        env = {e["name"]: e.get("value") for e in api["env"]}
        ftp = json.loads(env["MI_UPLOAD_SERVERS"])["ftp"]
        self.assertEqual((ftp["port"], ftp["passive_ports"], ftp["masquerade_address"]),
                         (21, [30000, 30019], "192.0.2.105"))

    def test_guards(self):
        cases = [(["--set", "replicaCount=3"], "at most 2"),
                 (["--set", "uploadServers.sftp.enabled=true"], "allowRootPods"),
                 (["--set", "uploadServers.ftp.enabled=true"], "masqueradeAddress is required")]
        for args, message in cases:
            with self.subTest(args=args):
                code, _, err = render(*args)
                self.assertNotEqual(code, 0)
                self.assertIn(message, err)


if __name__ == "__main__":
    unittest.main()
