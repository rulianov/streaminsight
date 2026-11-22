"""Remote file sources: browse, import (resumable, SHA-256) and reference in place (cycle 20 W5).

Design: docs/cycle20-pq-library-ingest-reports.md section 6 (6.2 model, 6.3 transfers, 6.4 security, 6.5 credentials,
6.6 API, 6.8 monolith). The app is only a CLIENT here: SFTP (paramiko), FTP/FTPS (stdlib ftplib), SMB 2/3 (smbprotocol)
and folders the administrator mounted read-only (NFS/SMB kernel mounts, `folder` sources). The app never mounts.

Security rules kept in this module:
* SSRF: a host is resolved once and the connection goes to that IP (no DNS rebinding between check and connect);
  loopback, link-local (incl. 169.254.169.254), unspecified, multicast and broadcast are always refused, IPv4-mapped IPv6
  is unwrapped first, and the address must be inside `ingest_allowed_networks` (config file only, default RFC 1918 + ULA).
* Remote paths are relative to the source's base_path; `..`, NUL and backslash tricks are refused (`remote_join`).
* Local folder sources must resolve below `ingest_folder_prefixes`; reads never follow a link out of the folder.
* Secrets (`password`, `private_key`) are write-only: never returned, never logged, scrubbed from error texts; they are
  dropped when the host, port, type or share changes (a changed destination must not receive the old password).

Persistence is behind small hook methods (`_load_sources/_save_sources/_load_transfers/_save_transfer/_delete_transfer`)
so media-ingest can keep the same logic on PostgreSQL + a Kubernetes Secret.
"""
from __future__ import annotations

import base64
import fnmatch
import hashlib
import io
import ipaddress
import json
import os
import posixpath
import re
import socket
import stat as statmod
import threading
import time
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Iterable

from .monitor import MEDIA_ROLES, MonitorManager, clean_media_meta, clean_media_tags
from .pq_jobs import VIDEO_EXTENSIONS
from .uploads import NameClash, NoSpace, check_space, finalize_file, fmt_bytes, safe_name

SOURCE_TYPES = ("sftp", "ftp", "ftps", "smb", "folder")
NETWORK_TYPES = ("sftp", "ftp", "ftps", "smb")
DEFAULT_PORTS = {"sftp": 22, "ftp": 21, "ftps": 21, "smb": 445}
SECRET_FIELDS = ("password", "private_key")
DESTINATION_FIELDS = ("type", "host", "port", "share")   # a change here drops stored secrets and the pinned host key
ID_RE = re.compile(r"[a-z0-9-]{1,40}")
HOST_RE = re.compile(r"(?=.{1,253}$)[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?(?:\.[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}"
                     r"[A-Za-z0-9])?)*\.?")
SHARE_RE = re.compile(r"[^\\/:*?\"<>|\x00-\x1f]{1,80}")
FINGERPRINT_RE = re.compile(r"SHA256:[A-Za-z0-9+/]{43}")
GLOB_RE = re.compile(r"[A-Za-z0-9 _.*?\[\]-]{1,64}")
DEFAULT_ALLOWED = ("10.0.0.0/8", "172.16.0.0/12", "192.168.0.0/16", "fc00::/7")
ALWAYS_DENIED = tuple(ipaddress.ip_network(n) for n in (
    "0.0.0.0/8", "127.0.0.0/8", "169.254.0.0/16", "224.0.0.0/4", "240.0.0.0/4", "255.255.255.255/32",
    "::/128", "::1/128", "fe80::/10", "ff00::/8"))
DEFAULT_PREFIXES = ("/mnt", "/media", "/srv")
DEFAULT_INCLUDE = tuple(f"*{ext}" for ext in (*VIDEO_EXTENSIONS, ".yuv"))
IMPORT_EXTENSIONS = tuple(dict.fromkeys((*VIDEO_EXTENSIONS, ".yuv", *MonitorManager.MEDIA_EXTENSIONS)))
MAX_SOURCES = 64
MAX_QUEUED = 200
MAX_ITEMS = 200
PAGE = 500
CHUNK = 1 << 20
SPACE_EVERY = 1 << 30
MAX_ATTEMPTS = 5
BACKOFF = (10, 600)
SIDECAR_LIMIT = 4096
TIMEOUT_S = 30.0
ACTIVE = ("queued", "running", "waiting")
FINAL = ("complete", "cancelled")


class SourceError(ValueError):
    """A refusal with a text the UI shows verbatim."""


class Conflict(SourceError):
    """409: a name clash or a state that does not allow the action."""


# ---------------------------------------------------------------------------------------------- SSRF guard
class NetGuard:
    """Resolve once, check every address, connect to the checked IP."""

    def __init__(self, allowed: Iterable[str] = DEFAULT_ALLOWED, denied: Iterable[str] = (),
                 resolver: Callable[..., list] = socket.getaddrinfo) -> None:
        self.allowed = [ipaddress.ip_network(n, strict=False) for n in allowed]
        self.denied = [*ALWAYS_DENIED, *(ipaddress.ip_network(n, strict=False) for n in denied)]
        self.resolver = resolver

    @staticmethod
    def _plain(ip: ipaddress._BaseAddress) -> ipaddress._BaseAddress:
        if isinstance(ip, ipaddress.IPv6Address):
            if ip.ipv4_mapped:
                return ip.ipv4_mapped
            if ip.sixtofour or ip.teredo:   # tunnelled IPv4 must not be a way around the IPv4 rules
                raise SourceError(f"address {ip} is not allowed")
        return ip

    def check_ip(self, value: str) -> str:
        try:
            ip = self._plain(ipaddress.ip_address(value.split("%", 1)[0]))
        except ValueError:
            raise SourceError(f"{value} is not an IP address") from None
        if any(ip in net for net in self.denied if net.version == ip.version) or ip.is_loopback \
                or ip.is_link_local or ip.is_multicast or ip.is_unspecified:
            raise SourceError(f"address {ip} is not allowed")
        if not any(ip in net for net in self.allowed if net.version == ip.version):
            raise SourceError(f"address {ip} is outside the networks allowed for file sources")
        return str(ip)

    def resolve(self, host: str, port: int) -> str:
        try:
            infos = self.resolver(host, port, 0, socket.SOCK_STREAM)
        except (socket.gaierror, UnicodeError, OSError) as exc:
            raise SourceError(f"cannot resolve {host}: {exc}") from None
        addresses = list(dict.fromkeys(info[4][0] for info in infos))
        if not addresses:
            raise SourceError(f"cannot resolve {host}")
        # Every answer must be acceptable: a mixed answer is how rebinding attacks smuggle an internal address in.
        return [self.check_ip(a) for a in addresses][0]


# ---------------------------------------------------------------------------------------------- remote paths
def clean_relative(value: Any) -> str:
    """A path relative to the source's base folder: '/'-separated, no '..', no NUL; '' is the base itself."""
    if value is None:
        value = ""
    if not isinstance(value, str) or "\0" in value or len(value) > 4096:
        raise SourceError("invalid path")
    parts = [p for p in value.replace("\\", "/").split("/") if p not in ("", ".")]
    if any(p == ".." for p in parts):
        raise SourceError("the path leaves the source folder")
    if any(not p.isprintable() for p in parts):
        raise SourceError("invalid path")
    return "/".join(parts)


def remote_join(base: str, relative: str) -> str:
    rel = clean_relative(relative)
    base = (base or "").replace("\\", "/")
    if base in ("", "."):
        return rel or "."
    root = posixpath.normpath(base)
    if root == "/":
        return "/" + rel
    return f"{root}/{rel}" if rel else root


def matches(name: str, include: list[str]) -> bool:
    low = name.lower()
    return any(fnmatch.fnmatchcase(low, pattern.lower()) for pattern in include)


def host_key_fingerprint(blob: bytes) -> str:
    return "SHA256:" + base64.b64encode(hashlib.sha256(blob).digest()).decode().rstrip("=")


# ---------------------------------------------------------------------------------------------- clients
@dataclass
class Entry:
    name: str
    type: str          # file | dir | link | other
    size: int
    mtime: float


class RemoteClient:
    """One connection to one source. Paths are already joined with the base (remote_join)."""
    banner = ""
    fingerprint = ""

    def list(self, path: str) -> list[Entry]:
        raise NotImplementedError

    def stat(self, path: str) -> Entry:
        raise NotImplementedError

    def open(self, path: str, offset: int = 0) -> Any:
        """A reader with read(n) and close(), positioned at offset."""
        raise NotImplementedError

    def read_small(self, path: str, limit: int = SIDECAR_LIMIT) -> bytes | None:
        try:
            entry = self.stat(path)
        except (OSError, SourceError, EOFError):
            return None
        if entry.type != "file" or entry.size > limit:
            return None
        reader = self.open(path, 0)
        try:
            return reader.read(limit + 1)[:limit]
        finally:
            reader.close()

    def space(self) -> tuple[int | None, int | None]:
        return None, None

    def close(self) -> None:
        pass


class FolderClient(RemoteClient):
    """A local folder (an admin-made read-only mount). Every resolved path must stay below the folder."""

    def __init__(self, folder: str | Path) -> None:
        self.base = Path(folder).resolve()
        if not self.base.is_dir():
            raise SourceError(f"folder {folder} does not exist")
        self.banner = "local folder"

    def _path(self, path: str) -> Path:
        candidate = (self.base / clean_relative(path if path != "." else "")).resolve()
        if not candidate.is_relative_to(self.base):
            raise SourceError("the path leaves the source folder")
        return candidate

    def _entry(self, name: str, path: Path) -> Entry:
        st = path.lstat()
        if statmod.S_ISLNK(st.st_mode):
            try:
                real = path.resolve(strict=True)
            except OSError:
                return Entry(name, "other", 0, st.st_mtime)
            if not real.is_relative_to(self.base):
                return Entry(name, "other", 0, st.st_mtime)   # listed, never followed out of the folder
            st = real.stat()
        kind = "dir" if statmod.S_ISDIR(st.st_mode) else "file" if statmod.S_ISREG(st.st_mode) else "other"
        return Entry(name, kind, st.st_size if kind == "file" else 0, st.st_mtime)

    def list(self, path: str) -> list[Entry]:
        folder = self._path(path)
        return [self._entry(child.name, folder / child.name) for child in os.scandir(folder)]

    def stat(self, path: str) -> Entry:
        target = self._path(path)
        return self._entry(target.name, target)

    def open(self, path: str, offset: int = 0) -> Any:
        handle = open(self._path(path), "rb")
        handle.seek(offset)
        return handle

    def space(self) -> tuple[int | None, int | None]:
        st = os.statvfs(self.base)
        return st.f_bavail * st.f_frsize, st.f_blocks * st.f_frsize


class SftpClient(RemoteClient):
    def __init__(self, source: dict[str, Any], secrets: dict[str, str], guard: NetGuard,
                 accept_any_key: bool = False, timeout: float = TIMEOUT_S) -> None:
        import paramiko  # optional dependency (extra "ingest")
        self.paramiko = paramiko
        ip = guard.resolve(source["host"], source["port"])
        self.sock = socket.create_connection((ip, source["port"]), timeout=timeout)
        self.transport = paramiko.Transport(self.sock)
        try:
            self.transport.banner_timeout = timeout
            self.transport.start_client(timeout=timeout)
            key = self.transport.get_remote_server_key()
            self.fingerprint = host_key_fingerprint(key.asbytes())
            self.banner = self.transport.remote_version or ""
            pinned = source.get("host_key") or ""
            if not accept_any_key:
                if not pinned:
                    raise SourceError(f"the server's host key {self.fingerprint} is not accepted yet; test the "
                                      "connection and accept it")
                if pinned != self.fingerprint:
                    raise SourceError(f"host key changed: the server sent {self.fingerprint}, the source expects "
                                      f"{pinned}")
            if secrets.get("private_key"):
                self.transport.auth_publickey(source.get("username") or "", self._key(secrets["private_key"],
                                                                                     secrets.get("password")))
            else:
                self.transport.auth_password(source.get("username") or "", secrets.get("password") or "")
            self.sftp = paramiko.SFTPClient.from_transport(self.transport)
            self.sftp.get_channel().settimeout(timeout)
        except BaseException:
            self.transport.close()
            raise

    def _key(self, text: str, passphrase: str | None) -> Any:
        last: Exception | None = None
        for cls in (self.paramiko.Ed25519Key, self.paramiko.ECDSAKey, self.paramiko.RSAKey):
            try:
                return cls.from_private_key(io.StringIO(text), password=passphrase or None)
            except Exception as exc:   # wrong key type: try the next one
                last = exc
        raise SourceError(f"the private key cannot be read ({type(last).__name__})")

    def _entry(self, name: str, attr: Any, path: str) -> Entry:
        mode = attr.st_mode or 0
        if statmod.S_ISLNK(mode):
            try:   # a link is followed only when its target stays below the folder that was listed
                real = self.sftp.normalize(path)
                parent = self.sftp.normalize(posixpath.dirname(path) or ".")
                if not real.startswith(parent.rstrip("/") + "/"):
                    return Entry(name, "other", 0, attr.st_mtime or 0)
                attr = self.sftp.stat(path)
                mode = attr.st_mode or 0
            except OSError:
                return Entry(name, "other", 0, attr.st_mtime or 0)
        kind = "dir" if statmod.S_ISDIR(mode) else "file" if statmod.S_ISREG(mode) else "other"
        return Entry(name, kind, int(attr.st_size or 0) if kind == "file" else 0, float(attr.st_mtime or 0))

    def list(self, path: str) -> list[Entry]:
        return [self._entry(a.filename, a, posixpath.join(path, a.filename)) for a in self.sftp.listdir_attr(path)]

    def stat(self, path: str) -> Entry:
        return self._entry(posixpath.basename(path), self.sftp.lstat(path), path)

    def open(self, path: str, offset: int = 0) -> Any:
        size = self.sftp.stat(path).st_size
        handle = self.sftp.open(path, "rb")
        handle.seek(offset)
        if size > offset:
            handle.prefetch(size, max_concurrent_requests=64)
        return handle

    def close(self) -> None:
        try:
            self.transport.close()
        finally:
            self.sock.close()


class _FtpReader:
    def __init__(self, ftp: Any, conn: socket.socket) -> None:
        self.ftp, self.conn, self.closed = ftp, conn, False

    def read(self, n: int) -> bytes:
        return self.conn.recv(n)

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        try:
            if hasattr(self.conn, "unwrap"):
                try:
                    self.conn.unwrap()
                except OSError:
                    pass
            self.conn.close()
            self.ftp.voidresp()
        except Exception:   # an aborted transfer answers 426/451: the connection is closed by the caller anyway
            pass


class FtpClient(RemoteClient):
    """ftplib; connects to the checked IP but keeps the host name for TLS verification. Passive mode always, and the
    data connection always goes to the control connection's peer (ftplib default), so PASV cannot redirect it."""

    def __init__(self, source: dict[str, Any], secrets: dict[str, str], guard: NetGuard,
                 timeout: float = TIMEOUT_S) -> None:
        import ftplib
        import ssl
        ip = guard.resolve(source["host"], source["port"])
        tls = source["type"] == "ftps"
        if tls:
            if source.get("tls_verify", True):
                context = ssl.create_default_context(cadata=source.get("ca_pem") or None)
            else:
                context = ssl.create_default_context()
                context.check_hostname = False
                context.verify_mode = ssl.CERT_NONE
            ftp = ftplib.FTP_TLS(context=context, timeout=timeout)
        else:
            ftp = ftplib.FTP(timeout=timeout)
        ftp.trust_server_pasv_ipv4_address = False
        ftp.sock = socket.create_connection((ip, source["port"]), timeout=timeout)
        ftp.af = ftp.sock.family
        ftp.host, ftp.port = source["host"], source["port"]   # server_hostname for the TLS handshake
        ftp.file = ftp.sock.makefile("r", encoding=ftp.encoding)
        try:
            self.banner = ftp.getresp()
            if tls:
                ftp.auth()
            ftp.login(source.get("username") or "anonymous", secrets.get("password") or "")
            if tls:
                ftp.prot_p()
            ftp.set_pasv(True)
            ftp.voidcmd("TYPE I")
            if tls:
                der = ftp.sock.getpeercert(binary_form=True) or b""
                self.fingerprint = "SHA256:" + hashlib.sha256(der).hexdigest() if der else ""
        except BaseException:
            ftp.close()
            raise
        self.ftp = ftp

    def list(self, path: str) -> list[Entry]:
        import ftplib
        try:
            rows = list(self.ftp.mlsd(path, facts=["type", "size", "modify"]))
        except ftplib.error_perm:
            rows = None
        if rows is not None:
            out = []
            for name, facts in rows:
                kind = {"file": "file", "dir": "dir"}.get(facts.get("type", ""), "other")
                if facts.get("type") in ("cdir", "pdir"):
                    continue
                out.append(Entry(name, kind, int(facts.get("size") or 0), _mdtm(facts.get("modify"))))
            return out
        out = []
        for name in self.ftp.nlst(path):
            base = posixpath.basename(name.rstrip("/"))
            if base in (".", ".."):
                continue
            out.append(self.stat(posixpath.join(path, base)))
        return out

    def stat(self, path: str) -> Entry:
        import ftplib
        try:
            size = self.ftp.size(path)
        except ftplib.error_perm:
            current = self.ftp.pwd()
            try:
                self.ftp.cwd(path)
                return Entry(posixpath.basename(path), "dir", 0, 0.0)
            except ftplib.error_perm:
                raise SourceError(f"{posixpath.basename(path)} does not exist") from None
            finally:
                self.ftp.cwd(current)
        try:
            modified = _mdtm(self.ftp.voidcmd(f"MDTM {path}").split()[-1])
        except ftplib.error_perm:
            modified = 0.0
        return Entry(posixpath.basename(path), "file", int(size or 0), modified)

    def open(self, path: str, offset: int = 0) -> Any:
        conn = self.ftp.transfercmd(f"RETR {path}", rest=offset or None)
        return _FtpReader(self.ftp, conn)

    def close(self) -> None:
        try:
            self.ftp.quit()
        except Exception:
            self.ftp.close()


def _mdtm(value: str | None) -> float:
    if not value:
        return 0.0
    try:
        return time.mktime(time.strptime(value[:14], "%Y%m%d%H%M%S")) - time.timezone
    except ValueError:
        return 0.0


class SmbClient(RemoteClient):
    def __init__(self, source: dict[str, Any], secrets: dict[str, str], guard: NetGuard,
                 timeout: float = TIMEOUT_S) -> None:
        import smbclient  # optional dependency (smbprotocol)
        self.smb = smbclient
        self.ip = guard.resolve(source["host"], source["port"])
        self.port = source["port"]
        user = source.get("username") or ""
        if source.get("domain"):
            user = f"{source['domain']}\\{user}"
        smbclient.register_session(self.ip, username=user or None, password=secrets.get("password") or None,
                                   port=self.port, encrypt=bool(source.get("smb_encrypt", True)),
                                   connection_timeout=int(timeout))
        self.share = source["share"]
        self.banner = "SMB 2/3"

    def _unc(self, path: str) -> str:
        rel = path.strip("/").replace("/", "\\") if path != "." else ""
        return f"\\\\{self.ip}\\{self.share}" + (f"\\{rel}" if rel else "")

    def list(self, path: str) -> list[Entry]:
        out = []
        for item in self.smb.scandir(self._unc(path), port=self.port):
            st = item.stat()
            kind = "dir" if item.is_dir() else "file" if item.is_file() else "other"
            out.append(Entry(item.name, kind, st.st_size if kind == "file" else 0, st.st_mtime))
        return out

    def stat(self, path: str) -> Entry:
        st = self.smb.stat(self._unc(path), port=self.port)
        kind = "dir" if statmod.S_ISDIR(st.st_mode) else "file"
        return Entry(posixpath.basename(path), kind, st.st_size if kind == "file" else 0, st.st_mtime)

    def open(self, path: str, offset: int = 0) -> Any:
        handle = self.smb.open_file(self._unc(path), mode="rb", share_access="r", port=self.port)
        handle.seek(offset)
        return handle

    def close(self) -> None:
        try:
            self.smb.delete_session(self.ip, port=self.port)
        except Exception:
            pass


def library_available(kind: str) -> tuple[bool, str]:
    module = {"sftp": "paramiko", "smb": "smbclient"}.get(kind)
    if module is None:
        return True, ""
    try:
        __import__(module)
        return True, ""
    except ImportError:
        package = {"sftp": "paramiko", "smb": "smbprotocol"}[kind]
        return False, f"the Python package {package} is not installed on the server"


def default_client_factory(source: dict[str, Any], secrets: dict[str, str], guard: NetGuard,
                           accept_any_key: bool = False) -> RemoteClient:
    kind = source["type"]
    if kind == "folder":
        return FolderClient(source["path"])
    available, reason = library_available(kind)
    if not available:
        raise SourceError(reason)
    if kind == "sftp":
        return SftpClient(source, secrets, guard, accept_any_key)
    if kind in ("ftp", "ftps"):
        return FtpClient(source, secrets, guard)
    return SmbClient(source, secrets, guard)


# ---------------------------------------------------------------------------------------------- validation
def _text(value: Any, name: str, limit: int, required: bool = False) -> str:
    if value is None:
        value = ""
    if not isinstance(value, str):
        raise SourceError(f"{name} must be text")
    value = "".join(c for c in value if c.isprintable()).strip()
    if required and not value:
        raise SourceError(f"{name} is required")
    if len(value) > limit:
        raise SourceError(f"{name} is longer than {limit} characters")
    return value


def _bool(value: Any, name: str) -> bool:
    if not isinstance(value, bool):
        raise SourceError(f"{name} must be true or false")
    return value


def _int(value: Any, name: str, low: int, high: int) -> int:
    if isinstance(value, bool) or not isinstance(value, int) or not low <= value <= high:
        raise SourceError(f"{name} must be a whole number from {low} to {high}")
    return value


SOURCE_FIELDS = ("id", "name", "type", "enabled", "host", "port", "share", "base_path", "username", "domain",
                 "password", "private_key", "clear_secrets", "host_key", "tls_verify", "ca_pem", "smb_encrypt", "mode",
                 "path", "default_target", "default_role", "default_tags", "include", "max_parallel",
                 "bandwidth_mbps", "watch")


def slug(value: str) -> str:
    return re.sub(r"-+", "-", re.sub(r"[^a-z0-9]+", "-", value.lower())).strip("-")[:40] or "source"


# ---------------------------------------------------------------------------------------------- manager
class IngestManager:
    """Sources, browse, transfers and in-place roots of one runtime (monolith: JSON files and threads)."""

    def __init__(self, settings: dict[str, Any], store: Any, targets: dict[str, Any], staging: Path,
                 data_dir: Path, cache_dir: Path, checksums: Any = None,
                 on_roots: Callable[[list[dict[str, Any]]], None] | None = None,
                 client_factory: Callable[..., RemoteClient] = default_client_factory,
                 clock: Callable[[], float] = time.time, start_threads: bool = True) -> None:
        self.settings = settings
        self.enabled = bool(settings.get("ingest_enabled", True))
        self.guard = NetGuard(settings.get("ingest_allowed_networks") or DEFAULT_ALLOWED,
                              settings.get("ingest_deny_networks") or ())
        self.prefixes = [Path(p).resolve() for p in settings.get("ingest_folder_prefixes") or DEFAULT_PREFIXES]
        self.max_parallel = max(1, min(int(settings.get("ingest_max_parallel", 2)), 8))
        self.store = store
        self.targets = targets
        self.staging = Path(staging)
        self.file = Path(settings.get("ingest_file") or Path(data_dir) / "ingest.json")
        self.transfer_dir = Path(cache_dir) / "ingest"
        self.checksums = checksums
        self.on_roots = on_roots
        self.client_factory = client_factory
        self.clock = clock
        self.lock = threading.RLock()
        self.wake = threading.Condition(self.lock)
        self.stopping = threading.Event()
        self.threads: list[threading.Thread] = []
        self.cancel: dict[str, str] = {}          # transfer id -> "pause" | "cancel" (read by the copy loop)
        self.running: dict[str, int] = {}         # source id -> running transfers
        self.watch_seen: dict[str, dict[str, tuple[int, float]]] = {}
        self.watch_next: dict[str, float] = {}
        self.sources: dict[str, dict[str, Any]] = self._load_sources()
        self.transfers: dict[str, dict[str, Any]] = self._load_transfers()
        for transfer in self.transfers.values():
            if transfer["status"] == "running":       # the process stopped mid-copy: resume from the part size
                transfer["status"] = "queued"
                self._save_transfer(transfer)
        self._publish_roots()
        if start_threads and self.enabled:
            self.start()

    # ------------------------------------------------------------------ persistence hooks
    def _load_sources(self) -> dict[str, dict[str, Any]]:
        try:
            data = json.loads(self.file.read_text())
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as exc:
            print(f"ingest: cannot read {self.file}: {exc}")
            return {}
        return {s["id"]: s for s in data.get("sources", []) if isinstance(s, dict) and s.get("id")}

    def _save_sources(self) -> None:
        self.file.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.file.with_name(f".{self.file.name}.{uuid.uuid4().hex[:8]}")
        fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "w") as handle:
            json.dump({"version": 1, "sources": list(self.sources.values())}, handle, indent=1)
        os.replace(temporary, self.file)

    def _load_transfers(self) -> dict[str, dict[str, Any]]:
        out = {}
        if self.transfer_dir.is_dir():
            for path in self.transfer_dir.glob("*.json"):
                try:
                    item = json.loads(path.read_text())
                    out[item["id"]] = item
                except (OSError, ValueError, KeyError):
                    continue
        return out

    def _save_transfer(self, transfer: dict[str, Any]) -> None:
        self.transfer_dir.mkdir(parents=True, exist_ok=True)
        path = self.transfer_dir / f"{transfer['id']}.json"
        temporary = path.with_suffix(".tmp")
        temporary.write_text(json.dumps(transfer))
        os.replace(temporary, path)

    def _delete_transfer(self, transfer_id: str) -> None:
        (self.transfer_dir / f"{transfer_id}.json").unlink(missing_ok=True)

    # ------------------------------------------------------------------ helpers
    def _require_enabled(self) -> None:
        if not self.enabled:
            raise SourceError("file sources are turned off on this server (ingest_enabled)")

    def get_source(self, source_id: str) -> dict[str, Any]:
        source = self.sources.get(source_id)
        if source is None:
            raise KeyError(f"source {source_id} not found")
        return source

    def secrets_of(self, source: dict[str, Any]) -> dict[str, str]:
        return {field: source.get(field) or "" for field in SECRET_FIELDS}

    def scrub(self, text: Any, source: dict[str, Any] | None) -> str:
        text = str(text)
        for field in SECRET_FIELDS:
            value = (source or {}).get(field) or ""
            if value:
                for form in {value, *value.splitlines()}:
                    if len(form) >= 4:
                        text = text.replace(form, "<secret>")
        return text[:500]

    def public_source(self, source: dict[str, Any]) -> dict[str, Any]:
        view = {k: v for k, v in source.items() if k not in SECRET_FIELDS}
        view["password_set"] = bool(source.get("password"))
        view["private_key_set"] = bool(source.get("private_key"))
        warnings = []
        if source["type"] == "ftp":
            warnings.append("credentials sent in clear text")
        if source["type"] == "ftps" and not source.get("tls_verify", True):
            warnings.append("server certificate not verified")
        if source["type"] == "sftp" and not source.get("host_key"):
            warnings.append("host key not accepted yet")
        view["warnings"] = warnings
        available, reason = library_available(source["type"])
        view["available"], view["unavailable_reason"] = available, reason
        return view

    def clean_source(self, data: Any, existing: dict[str, Any] | None = None) -> dict[str, Any]:
        if not isinstance(data, dict):
            raise SourceError("send a JSON object")
        unknown = [key for key in data if key not in SOURCE_FIELDS]
        if unknown:
            raise SourceError(f"unknown field {unknown[0]}")
        old = existing or {}
        merged = {**old, **{k: v for k, v in data.items() if k not in SECRET_FIELDS + ("clear_secrets",)}}
        kind = merged.get("type")
        if kind not in SOURCE_TYPES:
            raise SourceError(f"type must be one of: {', '.join(SOURCE_TYPES)}")
        out: dict[str, Any] = {"type": kind}
        out["name"] = _text(merged.get("name"), "name", 80, required=True)
        source_id = merged.get("id") or slug(out["name"])
        if not isinstance(source_id, str) or not ID_RE.fullmatch(source_id):
            raise SourceError("id must be 1-40 characters of a-z, 0-9 and -")
        if existing and source_id != existing["id"]:
            raise SourceError("the id of a source cannot change")
        out["id"] = source_id
        out["enabled"] = _bool(merged.get("enabled", True), "enabled")
        network = kind in NETWORK_TYPES
        if network:
            host = _text(merged.get("host"), "host", 253, required=True)
            try:
                ipaddress.ip_address(host)
            except ValueError:
                if not HOST_RE.fullmatch(host):
                    raise SourceError("host must be a host name or an IP address") from None
            out["host"] = host
            out["port"] = _int(merged.get("port", DEFAULT_PORTS[kind]), "port", 1, 65535)
            out["username"] = _text(merged.get("username"), "username", 128)
            out["domain"] = _text(merged.get("domain"), "domain", 64) if kind == "smb" else ""
            out["mode"] = "import"
            if merged.get("mode", "import") != "import":
                raise SourceError("network sources can only import (mount the share for in-place use)")
            out["max_parallel"] = _int(merged.get("max_parallel", 1), "max_parallel", 1, 4)
            out["bandwidth_mbps"] = _int(merged.get("bandwidth_mbps", 0), "bandwidth_mbps", 0, 100000)
        if kind == "smb":
            share = _text(merged.get("share"), "share", 80, required=True)
            if not SHARE_RE.fullmatch(share):
                raise SourceError("share must be a share name without slashes")
            out["share"] = share
            out["smb_encrypt"] = _bool(merged.get("smb_encrypt", True), "smb_encrypt")
        if kind == "sftp":
            key = merged.get("host_key") or ""
            if key and not (isinstance(key, str) and FINGERPRINT_RE.fullmatch(key)):
                raise SourceError("host_key must be a SHA256: fingerprint as shown by Test connection")
            out["host_key"] = key
        if kind == "ftps":
            out["tls_verify"] = _bool(merged.get("tls_verify", True), "tls_verify")
            ca = merged.get("ca_pem") or ""
            if ca and (not isinstance(ca, str) or len(ca) > 65536 or "-----BEGIN CERTIFICATE-----" not in ca):
                raise SourceError("ca_pem must be one or more PEM certificates")
            out["ca_pem"] = ca
        if network:
            base = merged.get("base_path") or ""
            if not isinstance(base, str) or "\0" in base or len(base) > 1024:
                raise SourceError("invalid base_path")
            if any(part == ".." for part in base.replace("\\", "/").split("/")):
                raise SourceError("base_path must not contain ..")
            out["base_path"] = base.replace("\\", "/")
        else:
            out["path"] = str(self.check_folder(merged.get("path")))
            out["base_path"] = ""
            mode = merged.get("mode", "in_place")
            if mode not in ("in_place", "import"):
                raise SourceError("mode must be in_place or import")
            out["mode"] = mode
        target = merged.get("default_target") or "pq-references"
        if target not in self.targets:
            raise SourceError(f"default_target must be one of: {', '.join(self.targets)}")
        out["default_target"] = target
        role = merged.get("default_role") or ""
        if role not in ("", *MEDIA_ROLES):
            raise SourceError(f"role must be one of: {', '.join(MEDIA_ROLES)}")
        out["default_role"] = role
        out["default_tags"] = clean_media_tags(merged.get("default_tags") or [])
        include = merged.get("include") or list(DEFAULT_INCLUDE)
        if not isinstance(include, list) or not 1 <= len(include) <= 32 or not all(
                isinstance(g, str) and GLOB_RE.fullmatch(g) for g in include):
            raise SourceError("include must be 1 to 32 file patterns such as *.mov")
        out["include"] = include
        watch = merged.get("watch") or {}
        if not isinstance(watch, dict) or any(k not in ("enabled", "interval_s", "auto_import") for k in watch):
            raise SourceError("watch must be {enabled, interval_s, auto_import}")
        out["watch"] = {"enabled": _bool(watch.get("enabled", False), "watch.enabled"),
                        "interval_s": _int(watch.get("interval_s", 300), "watch.interval_s", 60, 86400),
                        "auto_import": _bool(watch.get("auto_import", False), "watch.auto_import")}
        # Secrets: blank keeps the stored value, unless the destination changed (then it must be entered again).
        moved = bool(existing) and any(old.get(f) != out.get(f) for f in DESTINATION_FIELDS)
        clear = data.get("clear_secrets") or []
        if not isinstance(clear, list) or any(c not in SECRET_FIELDS for c in clear):
            raise SourceError("clear_secrets lists password and/or private_key")
        for field in SECRET_FIELDS:
            value = data.get(field)
            if value not in (None, ""):
                if not network:
                    raise SourceError(f"{field} is not used by folder sources")
                if not isinstance(value, str) or len(value) > 16384:
                    raise SourceError(f"{field} is too long")
                if field == "private_key" and (kind != "sftp" or "-----BEGIN" not in value):
                    raise SourceError("private_key must be an OpenSSH or PEM private key (SFTP only)")
                if field == "password" and any(c in value for c in "\r\n\0"):
                    raise SourceError("password must be one line")
                out[field] = value
            elif network and not moved and field not in clear and old.get(field):
                out[field] = old[field]
        if moved and kind == "sftp" and existing and "host_key" not in data:
            out["host_key"] = ""      # a different server: its key must be accepted again
        return out

    def check_folder(self, value: Any) -> Path:
        if not isinstance(value, str) or not value or "\0" in value:
            raise SourceError("path is required for folder sources")
        path = Path(value).expanduser().resolve()
        if not any(path.is_relative_to(prefix) and path != prefix for prefix in self.prefixes):
            raise SourceError(f"the folder must be below {', '.join(str(p) for p in self.prefixes)} "
                              "(ingest_folder_prefixes)")
        if not path.is_dir():
            raise SourceError(f"folder {path} does not exist")
        return path

    # ------------------------------------------------------------------ sources API
    def capabilities(self) -> dict[str, Any]:
        types = {}
        for kind in SOURCE_TYPES:
            available, reason = library_available(kind)
            types[kind] = {"available": available and self.enabled,
                           "reason": reason if self.enabled else "file sources are turned off on this server"}
        return {"enabled": self.enabled, "types": types, "folder_prefixes": [str(p) for p in self.prefixes],
                "allowed_networks": [str(n) for n in self.guard.allowed],
                "targets": [{"id": t.id, "label": t.label} for t in self.targets.values()],
                "max_parallel": self.max_parallel, "default_include": list(DEFAULT_INCLUDE)}

    def list_sources(self) -> dict[str, Any]:
        with self.lock:
            return {"sources": [self.public_source(s) for s in self.sources.values()], "enabled": self.enabled}

    def create_source(self, data: Any) -> dict[str, Any]:
        self._require_enabled()
        source = self.clean_source(data)
        with self.lock:
            if source["id"] in self.sources:
                raise Conflict(f"a source with id {source['id']} already exists")
            if len(self.sources) >= MAX_SOURCES:
                raise SourceError(f"at most {MAX_SOURCES} sources")
            self.sources[source["id"]] = source
            self._save_sources()
        self._publish_roots()
        return self.public_source(source)

    def update_source(self, source_id: str, data: Any) -> dict[str, Any]:
        self._require_enabled()
        with self.lock:
            existing = self.get_source(source_id)
            source = self.clean_source({**data, "id": source_id}, existing)
            self.sources[source_id] = source
            self._save_sources()
            if not source["enabled"]:
                self._pause_source(source_id)
            self.wake.notify_all()
        self._publish_roots()
        return self.public_source(source)

    def set_enabled(self, source_id: str, enabled: bool) -> dict[str, Any]:
        with self.lock:
            source = self.get_source(source_id)
            source["enabled"] = enabled
            self._save_sources()
            if not enabled:
                self._pause_source(source_id)
            else:
                for transfer in self.transfers.values():
                    if transfer["source_id"] == source_id and transfer["status"] == "paused" \
                            and transfer.get("paused_by") == "source":
                        self._set(transfer, status="queued", error="", paused_by="")
                self.wake.notify_all()
        self._publish_roots()
        return self.public_source(source)

    def delete_source(self, source_id: str) -> dict[str, Any]:
        with self.lock:
            self.get_source(source_id)
            if any(t["source_id"] == source_id and t["status"] in ("running",) for t in self.transfers.values()):
                raise Conflict("pause or cancel the running transfers of this source first")
            del self.sources[source_id]
            self._save_sources()
            for transfer in list(self.transfers.values()):
                if transfer["source_id"] == source_id and transfer["status"] not in FINAL:
                    self._set(transfer, status="cancelled", error="source deleted")
                    self._remove_part(transfer)
        self._publish_roots()
        return {"deleted": True, "id": source_id}

    def _pause_source(self, source_id: str) -> None:
        for transfer in self.transfers.values():
            if transfer["source_id"] == source_id and transfer["status"] in ACTIVE:
                if transfer["status"] == "running":
                    self.cancel[transfer["id"]] = "pause"
                self._set(transfer, status="paused", error=f"source {self.sources[source_id]['name']} is disabled",
                          paused_by="source")

    def _connect(self, source: dict[str, Any], accept_any_key: bool = False) -> RemoteClient:
        if source["type"] == "folder":
            self.check_folder(source["path"])
        try:
            if accept_any_key:
                return self.client_factory(source, self.secrets_of(source), self.guard, accept_any_key=True)
            return self.client_factory(source, self.secrets_of(source), self.guard)
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError(self.scrub(f"cannot connect to {source['name']}: {exc}", source)) from None

    def test_source(self, source_id: str) -> dict[str, Any]:
        self._require_enabled()
        source = self.get_source(source_id)
        started = time.monotonic()
        result: dict[str, Any] = {"ok": False, "latency_ms": None, "banner": "", "fingerprint": "",
                                  "host_key_matches": None, "free": None, "total": None, "error": ""}
        client = None
        try:
            client = self._connect(source, accept_any_key=True)
            result["latency_ms"] = round((time.monotonic() - started) * 1000, 1)
            result["banner"] = self.scrub(getattr(client, "banner", "") or "", source)[:200]
            result["fingerprint"] = getattr(client, "fingerprint", "") or ""
            if source["type"] == "sftp":
                result["host_key_matches"] = bool(source.get("host_key")) and \
                    source.get("host_key") == result["fingerprint"]
            client.list(remote_join(source.get("base_path", ""), ""))
            result["free"], result["total"] = client.space()
            if source["type"] == "sftp" and not result["host_key_matches"]:
                result["error"] = ("accept the server's host key to use this source" if not source.get("host_key")
                                   else "the server's host key differs from the accepted one")
            else:
                result["ok"] = True
        except (SourceError, OSError, EOFError) as exc:
            result["error"] = self.scrub(exc, source)
        except Exception as exc:   # library-specific errors (paramiko, smbprotocol): text only, scrubbed
            result["error"] = self.scrub(f"{type(exc).__name__}: {exc}", source)
        finally:
            if client is not None:
                client.close()
        return result

    def browse(self, source_id: str, path: str = "", cursor: Any = 0) -> dict[str, Any]:
        self._require_enabled()
        source = self.get_source(source_id)
        if not source["enabled"]:
            raise SourceError(f"source {source['name']} is disabled")
        relative = clean_relative(path)
        try:
            start = max(0, int(cursor or 0))
        except (TypeError, ValueError):
            raise SourceError("invalid cursor") from None
        client = self._connect(source)
        try:
            entries = client.list(remote_join(source.get("base_path", ""), relative))
        except (OSError, EOFError) as exc:
            raise SourceError(self.scrub(f"cannot list {relative or 'the base folder'}: {exc}", source)) from None
        except SourceError:
            raise
        except Exception as exc:
            raise SourceError(self.scrub(f"cannot list: {type(exc).__name__}: {exc}", source)) from None
        finally:
            client.close()
        entries = [e for e in entries if e.name not in (".", "..") and "/" not in e.name and "\0" not in e.name]
        entries.sort(key=lambda e: (e.type != "dir", e.name.lower()))
        page = entries[start:start + PAGE]
        items = []
        for e in page:
            item_path = f"{relative}/{e.name}" if relative else e.name
            importable = e.type == "file" and matches(e.name, source["include"]) \
                and e.name.lower().endswith(IMPORT_EXTENSIONS)
            items.append({"name": e.name, "path": item_path, "type": e.type, "size": e.size, "mtime": e.mtime,
                          "importable": importable})
        return {"source": source_id, "path": relative, "parent": posixpath.dirname(relative) if relative else None,
                "entries": items, "cursor": start + PAGE if start + PAGE < len(entries) else None,
                "total": len(entries), "in_place": source["type"] == "folder" and source["mode"] == "in_place"}

    # ------------------------------------------------------------------ in-place roots
    def inplace_roots(self) -> list[dict[str, Any]]:
        return [{"id": f"src-{s['id']}", "label": s["name"], "path": s["path"], "default_role": s["default_role"]}
                for s in self.sources.values()
                if s["type"] == "folder" and s["mode"] == "in_place" and s["enabled"] and Path(s["path"]).is_dir()]

    def _publish_roots(self) -> None:
        if self.on_roots is not None:
            try:
                self.on_roots(self.inplace_roots() if self.enabled else [])
            except Exception as exc:   # a broken mount must not stop the app
                print(f"ingest: cannot publish in-place roots: {exc}")

    # ------------------------------------------------------------------ transfers API
    def public_transfer(self, transfer: dict[str, Any]) -> dict[str, Any]:
        view = dict(transfer)
        view.pop("paused_by", None)
        return view

    def list_transfers(self, status: str = "") -> dict[str, Any]:
        with self.lock:
            items = [self.public_transfer(t) for t in self.transfers.values() if not status or t["status"] == status]
        items.sort(key=lambda t: t["created"], reverse=True)
        return {"transfers": items[:1000]}

    def get_transfer(self, transfer_id: str) -> dict[str, Any]:
        transfer = self.transfers.get(transfer_id)
        if transfer is None:
            raise KeyError(f"transfer {transfer_id} not found")
        return transfer

    def create_transfers(self, data: Any) -> dict[str, Any]:
        self._require_enabled()
        if not isinstance(data, dict):
            raise SourceError("send a JSON object")
        unknown = [k for k in data if k not in ("source_id", "items", "target", "verify")]
        if unknown:
            raise SourceError(f"unknown field {unknown[0]}")
        source = self.get_source(str(data.get("source_id") or ""))
        if not source["enabled"]:
            raise SourceError(f"source {source['name']} is disabled")
        if source["type"] == "folder" and source["mode"] == "in_place":
            raise SourceError("files of an in-place source are used where they are; nothing to import")
        target_id = data.get("target") or source["default_target"]
        if target_id not in self.targets:
            raise SourceError(f"target must be one of: {', '.join(self.targets)}")
        target = self.targets[target_id]
        verify = data.get("verify", "sha256")
        if verify not in ("sha256", "size"):
            raise SourceError("verify must be sha256 or size")
        items = data.get("items")
        if not isinstance(items, list) or not 1 <= len(items) <= MAX_ITEMS:
            raise SourceError(f"choose 1 to {MAX_ITEMS} files")
        prepared = []
        for item in items:
            if isinstance(item, str):
                item = {"path": item}
            if not isinstance(item, dict) or any(k not in ("path", "meta", "name") for k in item):
                raise SourceError("each item is {path, meta?, name?}")
            relative = clean_relative(item.get("path"))
            if not relative:
                raise SourceError("choose a file, not the base folder")
            name = safe_name(item.get("name") or posixpath.basename(relative), target.extensions)
            meta = {"role": source["default_role"], "tags": source["default_tags"]}
            meta = {k: v for k, v in meta.items() if v}
            if item.get("meta") is not None:
                meta.update(clean_media_meta(item["meta"]))
            prepared.append((relative, name, meta))
        created = []
        with self.lock:
            queued = sum(1 for t in self.transfers.values() if t["status"] in ACTIVE + ("paused",))
            if queued + len(prepared) > MAX_QUEUED:
                raise SourceError(f"at most {MAX_QUEUED} transfers can wait at once")
            now = self.clock()
            for relative, name, meta in prepared:
                transfer = {"id": uuid.uuid4().hex, "source_id": source["id"], "source_name": source["name"],
                            "remote_path": relative, "name": name, "target": target_id, "verify": verify,
                            "meta": meta, "status": "queued", "size": None, "remote_mtime": None,
                            "bytes_done": 0, "rate_bps": 0.0, "sha256": "", "error": "", "attempts": 0,
                            "next_try": 0.0, "created": now, "updated": now, "started": None, "finished": None,
                            "path": "", "checksum": ""}
                self.transfers[transfer["id"]] = transfer
                self._save_transfer(transfer)
                created.append(self.public_transfer(transfer))
            self.wake.notify_all()
        return {"transfers": created}

    def _set(self, transfer: dict[str, Any], **values: Any) -> None:
        transfer.update(values)
        transfer["updated"] = self.clock()
        self._save_transfer(transfer)

    def action(self, transfer_id: str, action: str, data: dict[str, Any] | None = None) -> dict[str, Any]:
        with self.lock:
            transfer = self.get_transfer(transfer_id)
            status = transfer["status"]
            if action == "pause":
                if status not in ACTIVE:
                    raise Conflict(f"a {status} transfer cannot be paused")
                if status == "running":
                    self.cancel[transfer_id] = "pause"
                self._set(transfer, status="paused", paused_by="user", error="")
            elif action == "resume":
                if status != "paused":
                    raise Conflict(f"a {status} transfer cannot be resumed")
                if not self.get_source(transfer["source_id"])["enabled"]:
                    raise SourceError(f"source {transfer['source_name']} is disabled")
                self._set(transfer, status="queued", paused_by="", error="", next_try=0.0)
            elif action == "retry":
                if status not in ("failed", "conflict", "waiting"):
                    raise Conflict(f"a {status} transfer cannot be retried")
                self._set(transfer, status="queued", error="", attempts=0, next_try=0.0)
            elif action == "rename":
                if status not in ("conflict", "failed", "queued", "paused"):
                    raise Conflict(f"a {status} transfer cannot be renamed")
                name = safe_name((data or {}).get("name"), self.targets[transfer["target"]].extensions)
                self._set(transfer, name=name, status="queued" if status == "conflict" else status, error="",
                          next_try=0.0)
            else:
                raise SourceError("unknown action")
            self.wake.notify_all()
            return self.public_transfer(transfer)

    def delete_transfer(self, transfer_id: str) -> dict[str, Any]:
        with self.lock:
            transfer = self.get_transfer(transfer_id)
            if transfer["status"] == "running":
                self.cancel[transfer_id] = "cancel"
                self._set(transfer, status="cancelled", error="cancelled")
            else:
                self._remove_part(transfer)
                del self.transfers[transfer_id]
                self._delete_transfer(transfer_id)
        return {"deleted": True, "id": transfer_id}

    def part_path(self, transfer: dict[str, Any]) -> Path:
        return self.staging / f"ingest-{transfer['id']}.part"

    def _remove_part(self, transfer: dict[str, Any]) -> None:
        self.part_path(transfer).unlink(missing_ok=True)

    def checksum(self, path: Path) -> dict[str, Any]:
        if self.checksums is None:
            raise SourceError("checksums are not available")
        self.checksums.submit(path)
        return {"queued": True, "path": str(path)}

    # ------------------------------------------------------------------ workers
    def start(self) -> None:
        for n in range(self.max_parallel):
            thread = threading.Thread(target=self._worker, name=f"ingest-{n}", daemon=True)
            thread.start()
            self.threads.append(thread)
        thread = threading.Thread(target=self._watch_loop, name="ingest-watch", daemon=True)
        thread.start()
        self.threads.append(thread)

    def stop(self) -> None:
        self.stopping.set()
        with self.lock:
            for transfer in self.transfers.values():
                if transfer["status"] == "running":
                    self.cancel[transfer["id"]] = "stop"
            self.wake.notify_all()

    def claim(self) -> dict[str, Any] | None:
        """The next runnable transfer (oldest first) within the global and per-source limits; marks it running."""
        now = self.clock()
        for transfer in sorted(self.transfers.values(), key=lambda t: t["created"]):
            if transfer["status"] not in ("queued", "waiting") or transfer["next_try"] > now:
                continue
            source = self.sources.get(transfer["source_id"])
            if source is None or not source["enabled"]:
                continue
            if self.running.get(source["id"], 0) >= source.get("max_parallel", 1):
                continue
            self.running[source["id"]] = self.running.get(source["id"], 0) + 1
            self._set(transfer, status="running", started=transfer["started"] or now, error="")
            return transfer
        return None

    def _worker(self) -> None:
        while not self.stopping.is_set():
            with self.lock:
                transfer = self.claim()
                if transfer is None:
                    self.wake.wait(5.0)
                    continue
            try:
                self.run(transfer)
            finally:
                with self.lock:
                    sid = transfer["source_id"]
                    self.running[sid] = max(0, self.running.get(sid, 1) - 1)
                    self.cancel.pop(transfer["id"], None)
                    self.wake.notify_all()

    def run(self, transfer: dict[str, Any]) -> None:
        """Copy one file (resuming from the part file), verify it and finalize it. Status ends in complete, conflict,
        failed, waiting (no space; retried), paused, cancelled or queued (retry later)."""
        source = self.sources.get(transfer["source_id"])
        if source is None:
            with self.lock:
                self._set(transfer, status="failed", error="source deleted")
            return
        try:
            self._copy(transfer, source)
        except NameClash as exc:
            with self.lock:
                self._set(transfer, status="conflict", error=str(exc))
        except NoSpace as exc:
            with self.lock:
                self._set(transfer, status="waiting", error=f"waiting for space: {exc}",
                          next_try=self.clock() + 60)
        except _Interrupted as exc:
            with self.lock:
                if exc.reason == "cancel":
                    self._remove_part(transfer)
                elif exc.reason == "stop":
                    self._set(transfer, status="queued")
        except Exception as exc:   # network and server errors: retry with backoff, then failed
            message = self.scrub(exc if isinstance(exc, (SourceError, OSError)) else
                                 f"{type(exc).__name__}: {exc}", source)
            with self.lock:
                if transfer["status"] != "running":
                    return
                attempts = transfer["attempts"] + 1
                if attempts >= MAX_ATTEMPTS or isinstance(exc, _Fatal):
                    self._set(transfer, status="failed", error=message, attempts=attempts)
                else:
                    delay = min(BACKOFF[1], BACKOFF[0] * 2 ** (attempts - 1))
                    self._set(transfer, status="queued", error=f"{message} (retry in {delay} s)",
                              attempts=attempts, next_try=self.clock() + delay)

    def _check_cancel(self, transfer: dict[str, Any]) -> None:
        reason = self.cancel.get(transfer["id"])
        if reason:
            raise _Interrupted(reason)

    def _copy(self, transfer: dict[str, Any], source: dict[str, Any]) -> None:
        target = self.targets[transfer["target"]]
        directory = target.directory
        if (directory / transfer["name"]).exists():
            raise NameClash(f"a file named {transfer['name']} already exists in {target.label}")
        remote = remote_join(source.get("base_path", ""), transfer["remote_path"])
        part = self.part_path(transfer)
        client = self._connect(source)
        try:
            entry = client.stat(remote)
            if entry.type != "file":
                raise _Fatal(f"{transfer['remote_path']} is not a file")
            size, mtime = entry.size, entry.mtime
            previous = (transfer.get("size"), transfer.get("remote_mtime"))
            if part.exists() and previous != (None, None) and previous != (size, mtime):
                part.unlink()           # the remote file changed since the last attempt: start again
            offset = part.stat().st_size if part.exists() else 0
            if offset > size:
                part.unlink()
                offset = 0
            with self.lock:
                self._set(transfer, size=size, remote_mtime=mtime, bytes_done=offset)
            check_space(self.staging, size - offset, target.label)
            want_hash = transfer["verify"] == "sha256"
            sha = hashlib.sha256()
            md5 = hashlib.md5(usedforsecurity=False)
            self.staging.mkdir(parents=True, exist_ok=True)
            if want_hash and offset:
                with open(part, "rb") as handle:     # resume: the part is re-hashed first
                    while chunk := handle.read(4 << 20):
                        self._check_cancel(transfer)
                        sha.update(chunk)
                        md5.update(chunk)
            limit = source.get("bandwidth_mbps", 0) * 125000
            started, copied, next_space = time.monotonic(), 0, SPACE_EVERY
            reader = client.open(remote, offset)
            try:
                with open(part, "ab") as out:
                    while True:
                        self._check_cancel(transfer)
                        chunk = reader.read(CHUNK)
                        if not chunk:
                            break
                        out.write(chunk)
                        if want_hash:
                            sha.update(chunk)
                            md5.update(chunk)
                        copied += len(chunk)
                        done = offset + copied
                        if copied >= next_space:
                            next_space += SPACE_EVERY
                            out.flush()
                            check_space(self.staging, size - done, target.label)
                        elapsed = time.monotonic() - started
                        if limit and copied / limit > elapsed:
                            time.sleep(copied / limit - elapsed)
                        if copied % (16 * CHUNK) < CHUNK or done == size:
                            transfer["bytes_done"] = done
                            transfer["rate_bps"] = copied / max(time.monotonic() - started, 1e-3)
                    out.flush()
                    os.fsync(out.fileno())
            finally:
                reader.close()
            done = part.stat().st_size
            with self.lock:
                self._set(transfer, bytes_done=done)
            if done != size:
                raise SourceError(f"copied {fmt_bytes(done)} of {fmt_bytes(size)}; the connection ended early")
            after = client.stat(remote)
            if (after.size, after.mtime) != (size, mtime):
                part.unlink(missing_ok=True)
                raise SourceError("the remote file changed during the copy")
            digest = sha.hexdigest() if want_hash else ""
            checked = ""
            if want_hash:
                for suffix, expected_len, actual in ((".sha256", 64, digest), (".md5", 32, md5.hexdigest())):
                    raw = client.read_small(remote + suffix)
                    if raw is None:
                        continue
                    found = re.search(rb"\b[0-9a-fA-F]{%d}\b" % expected_len, raw)
                    if not found:
                        continue
                    if found.group().decode().lower() != actual:
                        part.unlink(missing_ok=True)
                        raise _Fatal(f"checksum mismatch with {posixpath.basename(remote)}{suffix}")
                    checked = suffix[1:]
                    break
        finally:
            client.close()
        final = finalize_file(part, directory, transfer["name"], overwrite=False, label=target.label)
        fields = {k: v for k, v in transfer["meta"].items() if k in ("title", "reference", "description", "role",
                                                                     "tags", "settings")}
        fields["source"] = f"Imported from {source['name']} ({transfer['remote_path']})"[:8192]
        fields["origin"] = {"kind": "ingest", "source_id": source["id"], "remote_path": transfer["remote_path"],
                            "imported_at": self.clock()}
        if digest:
            st = final.stat()
            fields.update({"sha256": digest, "sha256_size": st.st_size, "sha256_mtime": st.st_mtime})
        self.store.update_media_meta(str(final), fields)
        with self.lock:
            self._set(transfer, status="complete", path=str(final), sha256=digest, checksum=checked or (
                "sha256" if digest else "size"), error="", finished=self.clock(), bytes_done=size)
        try:
            self.store.event("info", "ingest", "INGEST_COMPLETE",
                             f"Imported {transfer['name']} from {source['name']} into {target.label}")
        except Exception:
            pass

    # ------------------------------------------------------------------ watch folders
    def watch_once(self, source: dict[str, Any]) -> list[str]:
        """One poll: files whose size and mtime did not change since the previous poll are stable; with auto_import
        they are queued once (remembered by path, size and mtime). Returns the stable paths."""
        client = self._connect(source)
        try:
            entries = client.list(remote_join(source.get("base_path", ""), ""))
        finally:
            client.close()
        previous = self.watch_seen.get(source["id"], {})
        current = {e.name: (e.size, e.mtime) for e in entries if e.type == "file" and matches(e.name, source["include"])
                   and not e.name.startswith(".")}
        self.watch_seen[source["id"]] = current
        stable = [name for name, sig in current.items() if previous.get(name) == sig]
        if source["watch"]["auto_import"] and not (source["type"] == "folder" and source["mode"] == "in_place"):
            done = {(t["remote_path"], t.get("size"), t.get("remote_mtime")) for t in self.transfers.values()
                    if t["source_id"] == source["id"]}
            pending = {t["remote_path"] for t in self.transfers.values()
                       if t["source_id"] == source["id"] and t["status"] not in ("complete", "cancelled", "failed")}
            todo = [n for n in stable if (n, *current[n]) not in done and n not in pending]
            target = self.targets[source["default_target"]]
            todo = [n for n in todo if n.lower().endswith(target.extensions)
                    and not (target.directory / n).exists()]
            if todo:
                created = self.create_transfers({"source_id": source["id"], "items": todo[:MAX_ITEMS]})
                with self.lock:
                    for item in created["transfers"]:
                        real = self.transfers[item["id"]]
                        real["size"], real["remote_mtime"] = current[real["remote_path"]]
                        self._save_transfer(real)
        return stable

    def _watch_loop(self) -> None:
        while not self.stopping.wait(30.0):
            now = self.clock()
            for source in list(self.sources.values()):
                if not (source["enabled"] and source["watch"]["enabled"]):
                    continue
                if self.watch_next.get(source["id"], 0) > now:
                    continue
                self.watch_next[source["id"]] = now + source["watch"]["interval_s"]
                try:
                    self.watch_once(source)
                except Exception as exc:
                    print(f"ingest watch {source['id']}: {self.scrub(exc, source)}")


class _Interrupted(Exception):
    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class _Fatal(SourceError):
    """An error a retry cannot fix (not a file, checksum mismatch)."""


def apply_inplace_roots(library_roots: Any, pq: Any, manager: Any, roots: list[dict[str, Any]]) -> None:
    """Make enabled in-place folder sources visible to the library, PQ and TS Analyzer (design 6.8, LibraryRoots)."""
    from .library import Root
    wanted = {}
    for item in roots:
        path = Path(item["path"]).resolve()
        wanted[item["id"]] = Root(item["id"], item["label"], path, kind="inplace", writable=False,
                                  default_role=item.get("default_role", ""))
    library_roots.roots = [r for r in library_roots.roots if r.kind != "inplace"] + list(wanted.values())
    if pq is not None:
        labels = {r.label for r in wanted.values()}
        for label in [label for label, path in pq.roots.items() if label.startswith("Source: ")]:
            if label[8:] not in labels:
                del pq.roots[label]
        for root in wanted.values():
            pq.roots[f"Source: {root.label}"] = root.path
    if manager is not None:
        if not hasattr(manager, "_base_media_roots"):
            manager._base_media_roots = list(manager.media_roots)
        manager.media_roots = manager._base_media_roots + [r.path for r in wanted.values()]

__all__ = ["IngestManager", "NetGuard", "SourceError", "Conflict", "FolderClient", "RemoteClient", "Entry",
           "remote_join", "clean_relative", "apply_inplace_roots", "default_client_factory", "SOURCE_TYPES"]
