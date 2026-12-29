"""Upload servers in Kubernetes (design 6A.7): the monolith's validation (streamscope.upload_servers.UploadServers,
unmodified from the baseline) with the desired state in PostgreSQL, account hashes in the Secret `si-upload-accounts`
and enable/disable = scale the optional Deployments media-ingest-{sftp,ftp,smb} between 0 and 1. No NFS server pod: NFS
is the storage backend's own export of `<si-media>/pq/inbox` (shown read-only from `uploadServers.nfs.externalPath`)."""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from streamscope.upload_servers import ServerError, UploadServers

from .config import Config
from .kube import Kube, KubeError, SecretMap
from .log import log
from .manager import nt_hash, sha512_crypt


class ClusterUploadServers(UploadServers):
    def __init__(self, cfg: Config, store: Any, kube: Kube, accounts: SecretMap) -> None:
        self.cfg, self.db, self.kube, self.accounts_secret = cfg, store, kube, accounts
        super().__init__({"public_host": cfg.public_host}, Path(cfg.pq_dir) / "inbox", Path(cfg.cache_dir),
                         Path(cfg.cache_dir), hostname=cfg.public_host or None, start_ftp=False)
        self.closed_flag = self.inbox / ".closed"    # on si-media: the FTP pod sees it in its inbox mount

    # ---- persistence: PostgreSQL + Secret instead of files
    def _load(self) -> dict[str, Any]:
        state = self._default()
        saved = self.db.load_upload_state() or {}
        for key in ("generation", "accounts"):
            if key in saved:
                state[key] = saved[key]
        for proto, item in saved.get("servers", {}).items():
            if proto in state["servers"]:
                state["servers"][proto].update(item)
        state["inbox_settings"].update(saved.get("inbox_settings", {}))
        state["servers"]["ftp"]["options"].update(self.ftp_fixed())
        return state

    # ---- FTP ports and public address: the chart sets them on the FTP pod and its Service, Admin cannot
    def ftp_fixed(self) -> dict[str, Any]:
        spec = self.cfg.upload_servers.get("ftp", {})
        return {"port": int(spec.get("port") or 21),
                "passive_ports": [int(p) for p in spec.get("passive_ports") or (30000, 30019)],
                "masquerade_address": str(spec.get("masquerade_address") or "")}

    def _clean_options(self, proto: str, options: dict[str, Any]) -> dict[str, Any]:
        if proto != "ftp" or not isinstance(options, dict):
            return super()._clean_options(proto, options)
        fixed = self.ftp_fixed()
        changed = [k for k, v in fixed.items() if options.get(k) not in (None, "", [], v)]
        if changed:
            raise ServerError(f"{', '.join(changed)}: set by the Helm chart on Kubernetes and cannot be changed here "
                              f"(control port {fixed['port']}, passive ports "
                              f"{'-'.join(map(str, fixed['passive_ports']))}, public address "
                              f"{fixed['masquerade_address'] or 'none'}; change uploadServers.ftp.* with helm upgrade)")
        clean = super()._clean_options(proto, {"plain_allowed": options.get("plain_allowed", False)})
        return {**clean, **fixed}

    def public(self) -> dict[str, Any]:
        view = super().public()
        view["servers"]["ftp"]["fixed_options"] = list(self.ftp_fixed())
        return view

    def _save(self, secrets: dict[str, str] | None = None) -> None:
        self.desired["generation"] = int(self.desired.get("generation", 0)) + 1
        self.db.save_upload_state(self.desired)
        changes: dict[str, str | None] = {}
        stored = self.accounts_secret.read()
        names = {a["name"] for a in self.desired["accounts"]}
        for account in self.desired["accounts"]:
            name = account["name"]
            changes[f"{name}.scrypt"] = account["ftp_scrypt"] or None
            changes[f"{name}.keys"] = "".join(k + "\n" for k in account["keys"]) or None
            changes[f"{name}.meta"] = f"{','.join(account['protocols'])};{int(account['locked'])};" \
                                      f"{account['subfolder']}"
        for user, password in (secrets or {}).items():
            name = user[5:] if user.startswith("siup-") else user
            account = next((a for a in self.desired["accounts"] if a["name"] == name), None)
            if account and password:
                changes[f"{name}.passwd"] = sha512_crypt(password) if "sftp" in account["protocols"] else None
                changes[f"{name}.ntlm"] = nt_hash(password) if "smb" in account["protocols"] else None
        for key in stored:
            if not key.startswith("_") and key.rsplit(".", 1)[0] not in names:
                changes[key] = None
        ftp = self.desired["servers"]["ftp"]
        changes["_ftp.json"] = json.dumps({"plain_allowed": ftp["options"].get("plain_allowed", False),
                                           "allowed_networks": ftp["allowed_networks"]}, sort_keys=True)
        self.accounts_secret.update({k: v for k, v in changes.items() if stored.get(k) != v})
        self._apply_scale()

    # ---- policy: the chart decides which protocols exist
    def policy(self) -> dict[str, Any] | None:
        protocols = [p for p in ("sftp", "ftp", "smb") if p in self.cfg.upload_servers]
        if self.cfg.nfs_external_path:
            protocols.append("nfs")
        return {"helper_version": "1.0", "protocols": protocols, "max_accounts": 8, "account_prefix": "siup-",
                "allowed_networks_max": self.cfg.upload_networks_max, "inbox": str(self.inbox)}

    def helper_status(self) -> dict[str, Any]:
        servers = {}
        for proto, spec in self.cfg.upload_servers.items():
            try:
                wanted, ready = self.kube.get_replicas(self.cfg.namespace, spec["deployment"])
                servers[proto] = {"state": "running" if wanted and ready else "applying" if wanted else "off"}
            except KubeError as exc:
                servers[proto] = {"state": "error", "error": f"Deployment {spec['deployment']}: {exc}"}
        if self.cfg.nfs_external_path:
            servers["nfs"] = {"state": "running" if self.desired["servers"]["nfs"]["enabled"] else "off"}
        return {"helper_version": "1.0", "generation": self.desired.get("generation", 0), "servers": servers,
                "firewall": {"state": "kubernetes", "message": "exposed by a LoadBalancer Service limited to the "
                                                               "allowed networks (loadBalancerSourceRanges)"}}

    def helper_info(self) -> dict[str, Any]:
        info = super().helper_info()
        info.update(installed=True, version="1.0", compatible=True,
                    install_command="helm upgrade media-ingest deploy/media-ingest --set uploadServers.<p>.enabled=true")
        return info

    def ftp_state(self) -> dict[str, Any]:
        return self.helper_status()["servers"].get("ftp", {"state": "off"})

    def apply_ftp(self) -> None:
        self._apply_scale()

    def _apply_scale(self) -> None:
        for proto, spec in self.cfg.upload_servers.items():
            want = 1 if self.desired["servers"].get(proto, {}).get("enabled") else 0
            try:
                if self.kube.get_replicas(self.cfg.namespace, spec["deployment"])[0] != want:
                    self.kube.set_replicas(self.cfg.namespace, spec["deployment"], want)
                    log("upload_server.scaled", protocol=proto, replicas=want)
            except KubeError as exc:
                log("upload_server.scale_failed", level="error", protocol=proto, status=exc.status)

    def endpoint(self, proto: str, status: dict[str, Any]) -> dict[str, Any]:
        spec = self.cfg.upload_servers.get(proto, {})
        host = self.hostname
        if proto == "nfs":
            return {"host": "", "port": 2049, "export": self.cfg.nfs_external_path,
                    "url": self.cfg.nfs_external_path or "set uploadServers.nfs.externalPath"}
        port = spec.get("port") or {"sftp": 2222, "ftp": 21, "smb": 445}[proto]
        if proto == "sftp":
            return {"host": host, "port": port, "path": "/inbox", "url": f"sftp://{host}:{port}/inbox",
                    "host_key_fingerprints": spec.get("host_key_fingerprints", [])}
        if proto == "ftp":
            scheme = "ftp" if self.desired["servers"]["ftp"]["options"].get("plain_allowed") else "ftps"
            return {"host": host, "port": port, "path": "/", "url": f"{scheme}://{host}:{port}/",
                    "tls_fingerprint": spec.get("tls_fingerprint", "")}
        return {"host": host, "port": port, "share": "pq-inbox", "url": f"\\\\{host}\\pq-inbox"}
