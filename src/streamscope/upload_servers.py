"""Built-in upload servers: desired state, write-only secrets, helper status and the FTP child (cycle 20 W9).

Design: docs/cycle20-pq-library-ingest-reports.md section 6A. The app runs unprivileged (`NoNewPrivileges=true`), so it
never configures system daemons itself. It writes:

* `/etc/streamscope/upload-servers.json` (desired state, 0640) and
* `/etc/streamscope/upload-servers.secrets.json` (pending SFTP/SMB passwords only, 0600; consumed by the helper),

and a systemd path unit runs the root-owned, stdlib-only helper (`packaging/upload-servers/streamscope-upload-servers`)
which validates everything again against the root-owned policy `/etc/streamscope-helper/policy.json` and writes
`/run/streamscope-upload-servers/status.json`. FTP/FTPS is different: `pyftpdlib` runs as a child process of the app
(`python -m streamscope.ftpserver`), user `streamscope`, so it needs no helper.

FTP passwords are kept only as scrypt hashes. Nothing here returns or logs a password.
"""
from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import ipaddress
import json
import os
import re
import secrets as pysecrets
import signal
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any, Callable

from .monitor import MEDIA_ROLES, clean_media_tags

PROTOCOLS = ("sftp", "ftp", "smb", "nfs")
HELPER_PROTOCOLS = ("sftp", "smb", "nfs")
ACCOUNT_PROTOCOLS = ("sftp", "ftp", "smb")
HELPER_MAJOR = 1
ACCOUNT_RE = re.compile(r"[a-z][a-z0-9-]{1,23}")
SUBFOLDER_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,63}")
KEY_TYPES = ("ssh-ed25519", "ecdsa-sha2-nistp256", "ecdsa-sha2-nistp384", "ecdsa-sha2-nistp521", "ssh-rsa",
             "sk-ssh-ed25519@openssh.com", "sk-ecdsa-sha2-nistp256@openssh.com")
KEY_RE = re.compile(r"(?P<type>[a-z0-9@.-]{7,40}) (?P<blob>[A-Za-z0-9+/]{40,8192}={0,3})(?: (?P<comment>[ -~]{0,200}))?")
DEFAULT_PASSIVE = (50000, 50049)
DEFAULT_QUOTA = 200 << 30
DEFAULT_QUIET_S = 60
MAX_KEYS = 8
SCRYPT = {"n": 1 << 14, "r": 8, "p": 1}
FALLBACK_POLICY = {"protocols": [], "max_accounts": 8, "account_prefix": "siup-",
                   "allowed_networks_max": ["10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16"]}


class ServerError(ValueError):
    """400 with a text shown verbatim."""


# ---------------------------------------------------------------------------------------------- password hashing
def scrypt_hash(password: str, salt: bytes | None = None) -> str:
    salt = salt or pysecrets.token_bytes(16)
    digest = hashlib.scrypt(password.encode(), salt=salt, dklen=32, **SCRYPT)
    return "scrypt${n}${r}${p}${salt}${hash}".format(**SCRYPT, salt=base64.b64encode(salt).decode(),
                                                     hash=base64.b64encode(digest).decode())


def scrypt_verify(password: str, stored: str) -> bool:
    try:
        kind, n, r, p, salt, digest = stored.split("$")
        if kind != "scrypt":
            return False
        expected = base64.b64decode(digest)
        actual = hashlib.scrypt(password.encode(), salt=base64.b64decode(salt), n=int(n), r=int(r), p=int(p),
                                dklen=len(expected))
    except (ValueError, binascii.Error):
        return False
    return hmac.compare_digest(actual, expected)


# ---------------------------------------------------------------------------------------------- validation
def ssh_key_fingerprint(line: str) -> str:
    """Validate one OpenSSH public key line (type and base64 only) and return its SHA256 fingerprint."""
    if not isinstance(line, str):
        raise ServerError("SSH keys must be text")
    m = KEY_RE.fullmatch(line.strip())
    if not m or m.group("type") not in KEY_TYPES:
        raise ServerError("an SSH key must be one line: <type> <base64> [comment], type ssh-ed25519, ecdsa or ssh-rsa")
    try:
        blob = base64.b64decode(m.group("blob"), validate=True)
    except binascii.Error:
        raise ServerError("the SSH key is not valid base64") from None
    length = int.from_bytes(blob[:4], "big") if len(blob) >= 4 else 0
    if blob[4:4 + length].decode("ascii", "replace") != m.group("type"):
        raise ServerError("the SSH key type does not match its data")
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


def clean_networks(value: Any, policy_max: list[str]) -> list[str]:
    if value is None:
        value = []
    if not isinstance(value, list) or len(value) > 32:
        raise ServerError("allowed_networks must be a list of up to 32 CIDRs")
    allowed = [ipaddress.ip_network(n, strict=False) for n in policy_max]
    out: list[str] = []
    for item in value:
        try:
            net = ipaddress.ip_network(str(item).strip(), strict=False)
        except ValueError:
            raise ServerError(f"{item} is not a network (use CIDR, e.g. 192.0.2.0/24)") from None
        if not any(net.version == top.version and net.subnet_of(top) for top in allowed):
            raise ServerError(f"{net} is outside the networks the administrator allows")
        if str(net) not in out:
            out.append(str(net))
    return out


def ip_allowed(ip: str, networks: list[str]) -> bool:
    try:
        address = ipaddress.ip_address(ip.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped:
        address = address.ipv4_mapped
    return any(address in ipaddress.ip_network(n, strict=False) for n in networks)


def _atomic_write(path: Path, text: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{pysecrets.token_hex(4)}")
    fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, mode)
    try:
        with os.fdopen(fd, "w") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary, mode)
        os.replace(temporary, path)
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


# ---------------------------------------------------------------------------------------------- manager
class UploadServers:
    def __init__(self, settings: dict[str, Any], inbox: Path, data_dir: Path, config_dir: Path,
                 on_received: Callable[[str, str, str], None] | None = None,
                 hostname: str | None = None, start_ftp: bool = True) -> None:
        self.settings = settings
        self.inbox = Path(inbox)
        self.desired_file = Path(settings.get("upload_servers_file") or Path(config_dir) / "upload-servers.json")
        self.secrets_file = self.desired_file.with_name(self.desired_file.stem + ".secrets.json")
        self.policy_file = Path(settings.get("upload_servers_policy") or "/etc/streamscope-helper/policy.json")
        self.status_file = Path(settings.get("upload_servers_status")
                                or "/run/streamscope-upload-servers/status.json")
        self.helper_file = Path(settings.get("upload_servers_helper")
                                or "/usr/local/libexec/streamscope-upload-servers")
        self.state_dir = Path(data_dir) / "upload-servers"
        self.ftp_config = self.state_dir / "ftp.json"
        self.closed_flag = self.state_dir / "inbox.closed"
        self.cert_file = self.state_dir / "ftp-cert.pem"
        self.key_file = self.state_dir / "ftp-key.pem"
        self.hostname = hostname or settings.get("public_host") or socket.gethostname()
        self.on_received = on_received
        self.lock = threading.RLock()
        self.ftp_proc: subprocess.Popen | None = None
        self.ftp_error = ""
        self.ftp_log: list[str] = []
        self.stopping = False
        self.desired = self._load()
        if start_ftp:
            self.apply_ftp()

    # ------------------------------------------------------------------ files
    def _default(self) -> dict[str, Any]:
        return {"version": 1, "generation": 0, "inbox": str(self.inbox),
                "servers": {"sftp": {"enabled": False, "allowed_networks": [], "options": {"password_auth": True}},
                            "ftp": {"enabled": False, "allowed_networks": [],
                                    "options": {"plain_allowed": False, "port": 21,
                                                "passive_ports": list(DEFAULT_PASSIVE), "masquerade_address": ""}},
                            "smb": {"enabled": False, "allowed_networks": [], "options": {"encrypt": "desired"}},
                            "nfs": {"enabled": False, "allowed_networks": [], "options": {}}},
                "accounts": [],
                "inbox_settings": {"quota_bytes": DEFAULT_QUOTA, "quiet_s": DEFAULT_QUIET_S, "auto_move": True}}

    def _load(self) -> dict[str, Any]:
        state = self._default()
        try:
            data = json.loads(self.desired_file.read_text())
        except FileNotFoundError:
            return state
        except (OSError, ValueError) as exc:
            print(f"upload servers: cannot read {self.desired_file}: {exc}")
            return state
        for key in ("generation", "accounts"):
            if key in data:
                state[key] = data[key]
        for proto in PROTOCOLS:
            state["servers"][proto].update(data.get("servers", {}).get(proto, {}))
        state["inbox_settings"].update(data.get("inbox_settings", {}))
        state["inbox"] = str(self.inbox)
        return state

    def _save(self, secrets: dict[str, str] | None = None) -> None:
        self.desired["generation"] = int(self.desired.get("generation", 0)) + 1
        if secrets:
            pending = {}
            try:
                pending = json.loads(self.secrets_file.read_text()).get("passwords", {})
            except (OSError, ValueError):
                pass
            pending.update(secrets)
            _atomic_write(self.secrets_file, json.dumps({"generation": self.desired["generation"],
                                                         "passwords": pending}), 0o600)
        _atomic_write(self.desired_file, json.dumps(self.desired, indent=1, sort_keys=True), 0o640)

    def policy(self) -> dict[str, Any] | None:
        try:
            data = json.loads(self.policy_file.read_text())
            return data if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None

    def helper_status(self) -> dict[str, Any]:
        try:
            data = json.loads(self.status_file.read_text())
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def helper_info(self) -> dict[str, Any]:
        policy = self.policy()
        status = self.helper_status()
        version = str(status.get("helper_version") or (policy or {}).get("helper_version") or "")
        installed = policy is not None and (self.helper_file.exists() or bool(status))
        compatible = not version or version.split(".")[0] == str(HELPER_MAJOR)
        return {"installed": installed, "version": version, "compatible": compatible,
                "policy": {"protocols": (policy or {}).get("protocols", []),
                           "max_accounts": (policy or FALLBACK_POLICY).get("max_accounts", 8),
                           "allowed_networks_max": (policy or FALLBACK_POLICY).get("allowed_networks_max", []),
                           "inbox": (policy or {}).get("inbox", "")},
                "install_command": os.environ.get("STREAMSCOPE_UPLOAD_HELPER_INSTALL")  # cycle 31 C4
                or ("sudo packaging/upload-servers/install.sh --protocols sftp,ftp,smb,nfs " f"--inbox {self.inbox}")}

    def _effective_policy(self) -> dict[str, Any]:
        policy = self.policy()
        if policy is None:
            # FTP needs no helper: without a policy it may still be enabled inside the default private ranges.
            return {**FALLBACK_POLICY, "protocols": ["ftp"]}
        return {**FALLBACK_POLICY, **policy}

    # ------------------------------------------------------------------ read model
    def public(self) -> dict[str, Any]:
        with self.lock:
            helper = self.helper_info()
            policy = self._effective_policy()
            status = self.helper_status()
            applied = int(status.get("generation") or 0)
            servers = {}
            for proto in PROTOCOLS:
                desired = self.desired["servers"][proto]
                item = {"enabled": desired["enabled"], "allowed_networks": desired["allowed_networks"],
                        "options": desired["options"], "endpoint": self.endpoint(proto, status),
                        "warnings": self.warnings(proto)}
                if proto not in policy.get("protocols", []):
                    item["state"] = "not permitted"
                    item["error"] = ("the system helper is not installed; see the install steps"
                                     if not helper["installed"] and proto != "ftp" else
                                     "not permitted by the administrator's policy")
                elif proto == "ftp":
                    item.update(self.ftp_state())
                elif not helper["installed"]:
                    item["state"] = "error" if desired["enabled"] else "off"
                    if desired["enabled"]:
                        item["error"] = "the system helper is not installed; see the install steps"
                elif not helper["compatible"]:
                    item["state"] = "error"
                    item["error"] = f"helper version {helper['version']} is not supported (needs {HELPER_MAJOR}.x)"
                else:
                    reported = status.get("servers", {}).get(proto, {})
                    lagging = applied < int(self.desired.get("generation", 0))
                    if lagging and (desired["enabled"] or reported.get("state") not in (None, "off")):
                        item["state"] = "applying"
                    else:
                        item["state"] = reported.get("state") or ("running" if desired["enabled"] else "off")
                        if reported.get("error"):
                            item["error"] = reported["error"]
                item["firewall"] = status.get("firewall", {}).get("message", "") if proto != "ftp" or status else ""
                servers[proto] = item
            accounts = [self.public_account(a, status) for a in self.desired["accounts"]]
            return {"helper": helper, "servers": servers, "accounts": accounts,
                    "inbox": {"path": str(self.inbox), **self.desired["inbox_settings"],
                              "closed": self.closed_flag.exists(), "reason": self._closed_reason()},
                    "firewall": status.get("firewall", {}), "generation": self.desired.get("generation", 0),
                    "applied_generation": applied}

    def _closed_reason(self) -> str:
        try:
            return self.closed_flag.read_text().strip()
        except OSError:
            return ""

    def public_account(self, account: dict[str, Any], status: dict[str, Any] | None = None) -> dict[str, Any]:
        view = {k: v for k, v in account.items() if k not in ("ftp_scrypt", "keys")}
        view["keys"] = [ssh_key_fingerprint(k) for k in account.get("keys", [])]
        view["system_user"] = f"siup-{account['name']}"
        reported = (status or {}).get("accounts", {}).get(f"siup-{account['name']}")
        if reported is not None:
            view["system"] = reported
        return view

    def endpoint(self, proto: str, status: dict[str, Any]) -> dict[str, Any]:
        host = self.hostname
        options = self.desired["servers"][proto]["options"]
        if proto == "sftp":
            return {"host": host, "port": 22, "path": "/inbox", "url": f"sftp://{host}:22/inbox",
                    "host_key_fingerprints": status.get("host_key_fingerprints", [])}
        if proto == "ftp":
            port = options.get("port", 21)
            scheme = "ftp" if options.get("plain_allowed") else "ftps"
            return {"host": host, "port": port, "path": "/", "url": f"{scheme}://{host}:{port}/",
                    "tls_fingerprint": self.tls_fingerprint()}
        if proto == "smb":
            return {"host": host, "port": 445, "share": "pq-inbox", "url": f"\\\\{host}\\pq-inbox"}
        return {"host": host, "port": 2049, "export": str(self.inbox), "url": f"{host}:{self.inbox}"}

    def warnings(self, proto: str) -> list[str]:
        options = self.desired["servers"][proto]["options"]
        if proto == "ftp" and options.get("plain_allowed"):
            return ["clear text: plain FTP sends passwords and files unencrypted"]
        if proto == "nfs":
            return ["no authentication: NFS trusts the client address only"]
        return []

    # ------------------------------------------------------------------ updates
    def put_server(self, proto: str, data: Any) -> tuple[dict[str, Any], int]:
        if proto not in PROTOCOLS:
            raise KeyError(f"unknown protocol {proto}")
        if not isinstance(data, dict) or any(k not in ("enabled", "allowed_networks", "options") for k in data):
            raise ServerError("send {enabled, allowed_networks, options}")
        policy = self._effective_policy()
        helper = self.helper_info()
        with self.lock:
            current = self.desired["servers"][proto]
            enabled = data.get("enabled", current["enabled"])
            if not isinstance(enabled, bool):
                raise ServerError("enabled must be true or false")
            networks = clean_networks(data.get("allowed_networks", current["allowed_networks"]),
                                      policy["allowed_networks_max"])
            options = self._clean_options(proto, {**current["options"], **(data.get("options") or {})})
            if enabled:
                if proto in HELPER_PROTOCOLS and not helper["installed"]:
                    raise ServerError("the system helper is not installed; see the install steps")
                if proto not in policy.get("protocols", []):
                    raise ServerError(f"{proto.upper()} is not permitted by the administrator's policy")
                if proto == "nfs" and not networks:
                    raise ServerError("NFS needs at least one allowed network")
            self.desired["servers"][proto] = {"enabled": enabled, "allowed_networks": networks, "options": options}
            self._save()
            if proto == "ftp":
                self.apply_ftp()
                return self.public()["servers"][proto], 200
        return self.public()["servers"][proto], 202

    def _clean_options(self, proto: str, options: dict[str, Any]) -> dict[str, Any]:
        if not isinstance(options, dict):
            raise ServerError("options must be an object")
        if proto == "sftp":
            if not isinstance(options.get("password_auth", True), bool):
                raise ServerError("password_auth must be true or false")
            return {"password_auth": options.get("password_auth", True)}
        if proto == "smb":
            if options.get("encrypt", "desired") not in ("desired", "required"):
                raise ServerError("encrypt must be desired or required")
            return {"encrypt": options.get("encrypt", "desired")}
        if proto == "nfs":
            return {}
        plain = options.get("plain_allowed", False)
        if not isinstance(plain, bool):
            raise ServerError("plain_allowed must be true or false")
        ports = options.get("passive_ports") or list(DEFAULT_PASSIVE)
        if (not isinstance(ports, list) or len(ports) != 2 or not all(isinstance(p, int) and not isinstance(p, bool)
                                                                      for p in ports)
                or not 1024 <= ports[0] <= ports[1] <= 65535 or ports[1] - ports[0] > 999):
            raise ServerError("passive_ports must be [start, end] within 1024-65535, at most 1000 ports")
        port = options.get("port", 21)
        if isinstance(port, bool) or not isinstance(port, int) or not 1 <= port <= 65535:
            raise ServerError("port must be 1-65535")
        masquerade = options.get("masquerade_address") or ""
        if masquerade:
            try:
                ipaddress.IPv4Address(masquerade)
            except ValueError:
                raise ServerError("masquerade_address must be an IPv4 address") from None
        return {"plain_allowed": plain, "passive_ports": ports, "port": port, "masquerade_address": masquerade}

    def _clean_account(self, data: dict[str, Any], existing: dict[str, Any] | None) -> tuple[dict, str | None]:
        allowed = ("name", "protocols", "password", "ssh_keys", "default_role", "default_tags", "subfolder", "locked")
        if not isinstance(data, dict) or any(k not in allowed for k in data):
            raise ServerError(f"account fields are: {', '.join(allowed)}")
        old = existing or {}
        name = data.get("name", old.get("name"))
        if not isinstance(name, str) or not ACCOUNT_RE.fullmatch(name):
            raise ServerError("account name: 2-24 characters, a-z, 0-9 and -, starting with a letter")
        if existing and name != existing["name"]:
            raise ServerError("an account cannot be renamed; create a new one")
        protocols = data.get("protocols", old.get("protocols", []))
        if not isinstance(protocols, list) or not protocols or any(p not in ACCOUNT_PROTOCOLS for p in protocols):
            raise ServerError("protocols: choose one or more of sftp, ftp, smb")
        protocols = [p for p in ACCOUNT_PROTOCOLS if p in protocols]
        keys = data.get("ssh_keys", old.get("keys", []))
        if not isinstance(keys, list) or len(keys) > MAX_KEYS:
            raise ServerError(f"at most {MAX_KEYS} SSH keys")
        keys = [k.strip() for k in keys if isinstance(k, str) and k.strip()]
        for key in keys:
            ssh_key_fingerprint(key)
        role = data.get("default_role", old.get("default_role", ""))
        if role not in ("", *MEDIA_ROLES):
            raise ServerError(f"role must be one of: {', '.join(MEDIA_ROLES)}")
        tags = clean_media_tags(data.get("default_tags", old.get("default_tags", [])))
        sub = data.get("subfolder", old.get("subfolder", "")) or ""
        if sub and not (isinstance(sub, str) and SUBFOLDER_RE.fullmatch(sub)):
            raise ServerError("subfolder must be one folder name (letters, digits, . _ -)")
        locked = data.get("locked", old.get("locked", False))
        if not isinstance(locked, bool):
            raise ServerError("locked must be true or false")
        password = data.get("password")
        if password in (None, ""):
            password = None
        elif not isinstance(password, str) or not 8 <= len(password) <= 128 or not password.isprintable():
            raise ServerError("password: 8-128 printable characters on one line")
        account = {"name": name, "protocols": protocols, "keys": keys, "default_role": role, "default_tags": tags,
                   "subfolder": sub, "locked": locked,
                   "password_set": bool(old.get("password_set")) or password is not None,
                   "ftp_scrypt": old.get("ftp_scrypt", "")}
        if password is not None:
            account["ftp_scrypt"] = scrypt_hash(password) if "ftp" in protocols else ""
        if "ftp" not in protocols:
            account["ftp_scrypt"] = ""
        if existing and password is None and any(p in protocols and p not in old.get("protocols", [])
                                                 for p in ("smb", "ftp")) and old.get("password_set"):
            raise ServerError("enter the password again to add SMB or FTP to this account")
        if "ftp" in protocols and not account["ftp_scrypt"]:
            if not existing or password is None:
                raise ServerError("FTP accounts need a password")
        if not account["password_set"] and not keys:
            raise ServerError("set a password or at least one SSH key")
        if "smb" in protocols and not account["password_set"]:
            raise ServerError("SMB accounts need a password")
        return account, password

    def create_account(self, data: Any) -> dict[str, Any]:
        with self.lock:
            limit = int(self._effective_policy().get("max_accounts", 8))
            if len(self.desired["accounts"]) >= limit:
                raise ServerError(f"at most {limit} upload accounts")
            account, password = self._clean_account(data, None)
            if any(a["name"] == account["name"] for a in self.desired["accounts"]):
                raise ServerError(f"account {account['name']} already exists")
            self.desired["accounts"].append(account)
            self._commit_account(account, password)
            return self.public_account(account)

    def update_account(self, name: str, data: Any) -> dict[str, Any]:
        with self.lock:
            index = self._account_index(name)
            account, password = self._clean_account({**data, "name": name}, self.desired["accounts"][index])
            self.desired["accounts"][index] = account
            self._commit_account(account, password)
            return self.public_account(account)

    def delete_account(self, name: str) -> dict[str, Any]:
        with self.lock:
            index = self._account_index(name)
            del self.desired["accounts"][index]
            self._save()
            self.apply_ftp()
            return {"deleted": True, "name": name}

    def _account_index(self, name: str) -> int:
        for index, account in enumerate(self.desired["accounts"]):
            if account["name"] == name:
                return index
        raise KeyError(f"account {name} not found")

    def _commit_account(self, account: dict[str, Any], password: str | None) -> None:
        system = [p for p in account["protocols"] if p in ("sftp", "smb")]
        self._save({f"siup-{account['name']}": password} if password is not None and system else None)
        if account["subfolder"]:
            try:
                folder = self.inbox / account["subfolder"]
                folder.mkdir(mode=0o2775, exist_ok=True)
            except OSError:
                pass
        self.apply_ftp()

    def put_inbox(self, data: Any) -> dict[str, Any]:
        if not isinstance(data, dict) or any(k not in ("quota_bytes", "quiet_s", "auto_move") for k in data):
            raise ServerError("send {quota_bytes, quiet_s, auto_move}")
        with self.lock:
            current = dict(self.desired["inbox_settings"])
            if "quota_bytes" in data:
                quota = data["quota_bytes"]
                if isinstance(quota, bool) or not isinstance(quota, int) or not 1 << 30 <= quota <= 1 << 50:
                    raise ServerError("quota_bytes must be at least 1 GiB")
                current["quota_bytes"] = quota
            if "quiet_s" in data:
                quiet = data["quiet_s"]
                if isinstance(quiet, bool) or not isinstance(quiet, int) or not 10 <= quiet <= 3600:
                    raise ServerError("quiet_s must be 10-3600 seconds")
                current["quiet_s"] = quiet
            if "auto_move" in data:
                if not isinstance(data["auto_move"], bool):
                    raise ServerError("auto_move must be true or false")
                current["auto_move"] = data["auto_move"]
            self.desired["inbox_settings"] = current
            self._save()
            return self.public()["inbox"]

    def account_for(self, name: str) -> dict[str, Any] | None:
        """FTP account name or system user `siup-<name>`."""
        name = name[5:] if name.startswith("siup-") else name
        return next((a for a in self.desired["accounts"] if a["name"] == name), None)

    # ------------------------------------------------------------------ FTP child
    def tls_fingerprint(self) -> str:
        try:
            pem = self.cert_file.read_text()
            der = base64.b64decode("".join(l for l in pem.splitlines() if l and not l.startswith("-----")))
            return "SHA256:" + ":".join(f"{b:02X}" for b in hashlib.sha256(der).digest())
        except (OSError, binascii.Error):
            return ""

    def ensure_certificate(self) -> None:
        if self.cert_file.exists() and self.key_file.exists():
            return
        from cryptography import x509
        from cryptography.hazmat.primitives import hashes, serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        from cryptography.x509.oid import NameOID
        import datetime
        key = ec.generate_private_key(ec.SECP256R1())
        name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, self.hostname[:64] or "streaminsight")])
        now = datetime.datetime.now(datetime.timezone.utc)
        cert = (x509.CertificateBuilder().subject_name(name).issuer_name(name).public_key(key.public_key())
                .serial_number(x509.random_serial_number()).not_valid_before(now - datetime.timedelta(minutes=5))
                .not_valid_after(now + datetime.timedelta(days=3650))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(self.hostname[:253] or "streaminsight")]),
                               critical=False)
                .sign(key, hashes.SHA256()))
        _atomic_write(self.key_file, key.private_bytes(serialization.Encoding.PEM,
                                                       serialization.PrivateFormat.PKCS8,
                                                       serialization.NoEncryption()).decode(), 0o600)
        _atomic_write(self.cert_file, cert.public_bytes(serialization.Encoding.PEM).decode(), 0o644)

    def ftp_runtime(self) -> dict[str, Any]:
        server = self.desired["servers"]["ftp"]
        policy = self._effective_policy()
        networks = server["allowed_networks"] or policy["allowed_networks_max"]
        return {"inbox": str(self.inbox), "port": server["options"]["port"],
                "bind": self.settings.get("upload_ftp_bind", "0.0.0.0"),
                "passive_ports": server["options"]["passive_ports"],
                "masquerade_address": server["options"]["masquerade_address"],
                "plain_allowed": server["options"]["plain_allowed"],
                "certfile": str(self.cert_file), "keyfile": str(self.key_file),
                "allowed_networks": networks, "closed_flag": str(self.closed_flag),
                "accounts": [{"name": a["name"], "scrypt": a["ftp_scrypt"], "subfolder": a["subfolder"]}
                             for a in self.desired["accounts"]
                             if "ftp" in a["protocols"] and a["ftp_scrypt"] and not a["locked"]]}

    def ftp_state(self) -> dict[str, Any]:
        enabled = self.desired["servers"]["ftp"]["enabled"]
        proc = self.ftp_proc
        if not enabled:
            return {"state": "off"}
        if proc is not None and proc.poll() is None:
            return {"state": "running"}
        return {"state": "error", "error": self.ftp_error or "the FTP server is not running"}

    def apply_ftp(self) -> None:
        """Start, restart (config changed) or stop the FTP child to match the desired state."""
        with self.lock:
            self._stop_ftp()
            server = self.desired["servers"]["ftp"]
            policy = self._effective_policy()
            if not server["enabled"] or "ftp" not in policy.get("protocols", []) or self.stopping:
                return
            try:
                import pyftpdlib  # noqa: F401
            except ImportError:
                self.ftp_error = "the Python package pyftpdlib is not installed on the server"
                return
            try:
                self.ensure_certificate()
            except ImportError:
                if not server["options"]["plain_allowed"]:
                    self.ftp_error = "FTPS needs the Python package pyOpenSSL (cryptography) on the server"
                    return
            except OSError as exc:
                self.ftp_error = f"cannot create the TLS certificate: {exc}"
                return
            _atomic_write(self.ftp_config, json.dumps(self.ftp_runtime()), 0o600)
            self.ftp_error = ""
            self.ftp_proc = subprocess.Popen(
                [sys.executable, "-m", "streamscope.ftpserver", "--config", str(self.ftp_config)],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, bufsize=1,
                env={**os.environ, "PYTHONUNBUFFERED": "1"})
            proc = self.ftp_proc
            threading.Thread(target=self._read_events, args=(proc,), name="ftp-events", daemon=True).start()
            threading.Thread(target=self._read_errors, args=(proc,), name="ftp-log", daemon=True).start()

    def _read_events(self, proc: subprocess.Popen) -> None:
        for line in proc.stdout:   # one JSON object per finished upload (on_file_received)
            try:
                event = json.loads(line)
            except ValueError:
                continue
            if event.get("event") == "received" and self.on_received is not None:
                try:
                    self.on_received(event.get("path", ""), event.get("account", ""), event.get("client", ""))
                except Exception as exc:
                    print(f"upload servers: received event: {exc}")
            elif event.get("event") == "error":
                self.ftp_error = str(event.get("message", ""))[:300]
        proc.stdout.close()

    def _read_errors(self, proc: subprocess.Popen) -> None:
        for line in proc.stderr:
            line = line.rstrip()
            if line:
                self.ftp_log = (self.ftp_log + [line])[-50:]
        proc.stderr.close()
        code = proc.wait()
        if proc is self.ftp_proc and not self.stopping and code:
            self.ftp_error = (self.ftp_error or f"the FTP server stopped (exit {code})"
                              + (f": {self.ftp_log[-1]}" if self.ftp_log else ""))

    def _stop_ftp(self) -> None:
        proc, self.ftp_proc = self.ftp_proc, None
        if proc is not None and proc.poll() is None:
            proc.send_signal(signal.SIGTERM)
            try:
                proc.wait(5)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(5)

    def stop(self) -> None:
        self.stopping = True
        with self.lock:
            self._stop_ftp()

    def set_closed(self, reason: str | None) -> None:
        """The inbox watcher's quota switch: the flag makes the FTP child answer 552."""
        if reason:
            if self._closed_reason() != reason:
                _atomic_write(self.closed_flag, reason, 0o644)
        else:
            self.closed_flag.unlink(missing_ok=True)


__all__ = ["UploadServers", "ServerError", "scrypt_hash", "scrypt_verify", "ssh_key_fingerprint", "clean_networks",
           "ip_allowed", "PROTOCOLS"]
