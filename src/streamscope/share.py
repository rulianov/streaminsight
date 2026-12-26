"""Read-only sharing (2.5.0, product suggestion D3; security rules in docs/design/product-implementation-plan.md 4.3).

A *share* is a name, chosen channels, an expiry date and a random 256-bit token; only the hash of the token is stored.
Two sides, never on the same port:

* management, ``/api/shares`` on the main application (``handle``; share-service serves the same through ``serve``)::

      GET    /api/shares                          {"v":1,"enabled","public_url","port","shares":[...],"limits":{...}}
      POST   /api/shares                          {"name","channels":[id],"days"?,"pictures"?} -> 201, share + "token", "link"
      PUT    /api/shares/{id}                     any of name, channels, days, pictures -> the share (the token stays)
      DELETE /api/shares/{id}                     -> {"deleted": true}            (revokes the link at once)
      POST   /api/shares/{id}/reports             {"run_id"} -> 201, the share    (publishes the one page of a report run)
      DELETE /api/shares/{id}/reports/{run_id}    -> the share

* the read-only page, on its own server object and port (``public_server``). GET only, the routes below and nothing else;
  the token comes in ``Authorization: Bearer`` (the link carries it after ``#``, which browsers do not send, so it is in
  no address, referrer or log)::

      /  /share.js  /share.css                    the page
      /api/share                                  share name, expiry, channels (name, status, sentence), published reports
      /api/share/history?hours=24|168             the history bars of the shared channels
      /api/share/channels/{key}/picture           a picture, when the share allows pictures
      /api/share/reports/{run_id}                 a published one-page report

Both forms read their data through a *source*: ``channels() -> status items``, ``history(hours, ids)``,
``picture(id) -> bytes | None``, ``report(run_id) -> report document`` (LookupError when there is none).

A published report is copied into the share when it is published, only if every channel in it is in the share, and is shown
only while that stays true. The public side writes no request log at all.

A channel that is deleted leaves every share. In the single application its id is removed (``forget_removed``); in the cluster
the status items carry ``instance`` (the identity of this configured source) and a share keeps the one it was given, so a new
channel with an old id is not shown on an old link.

Limits of the public side: the request line and headers together are at most ``MAX_HEAD`` bytes and must arrive within
``HEADER_DEADLINE_S``; requests are counted per client (IPv6 by /64), pictures apart; connections per address are capped. Behind
a reverse proxy name it in ``trusted_proxy``, else all viewers count as one address. A page that faces the internet needs a proxy
with limits of its own: these only keep one careless or hostile client from using up the server.

Off by default: nothing listens unless ``STREAMSCOPE_SHARE_PORT`` (or ``config.json`` ``share.port``) is set.
"""
from __future__ import annotations

import hashlib
import hmac
import ipaddress
import json
import logging
import os
import re
import secrets
import socket
import ssl
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable
from urllib.parse import parse_qs, urlsplit

from . import service_state
from .reporting import onepage

LOG = logging.getLogger("streamscope.share")

PATH = "/api/shares"
VERSION = 1
MAX_SHARES = 100
MAX_CHANNELS = 500
MAX_REPORTS = 20                    # published per share
DEFAULT_DAYS = 30
MAX_DAYS = 366
MAX_BODY = 32 << 10
TOKEN_BYTES = 32                    # 256 bits

HISTORY_HOURS = (24, 168)
STATUS_CACHE_S = 3.0
HISTORY_CACHE_S = 30.0
PICTURE_CACHE_S = 5.0
RATE_PER_MINUTE = 600               # per client address
RATE_BURST = 200
PICTURE_RATE_FACTOR = 4             # pictures have their own bucket: one request per channel and round
PICTURE_BURST = MAX_CHANNELS + 100  # a first round of the largest share
BAD_TOKEN_COST = 10
MAX_CONNECTIONS = 256
MAX_PER_ADDRESS = 16                # not applied to a trusted proxy
MAX_HEAD = 16 << 10                 # request line and headers together
HEADER_DEADLINE_S = 5.0             # for the TLS handshake, the request line and the headers together
SOCKET_TIMEOUT_S = 10.0
CONNECTION_DEADLINE_S = 30.0

STATES = ("ok", "degraded", "down", "not_monitored")
HISTORY_STATES = ("ok", "degraded", "down", "unknown")
NOT_FOUND = b'{"error":"not found"}'
CSP = ("default-src 'none'; script-src 'self'; style-src 'self'; img-src 'self' blob:; connect-src 'self'; "
       "base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
PAGE_FILES = {"/": ("index.html", "text/html; charset=utf-8"),
              "/share.js": ("share.js", "text/javascript; charset=utf-8"),
              "/share.css": ("share.css", "text/css; charset=utf-8")}
PICTURE_ROUTE = re.compile(r"/api/share/channels/([0-9a-f]{16})/picture")
REPORT_ROUTE = re.compile(r"/api/share/reports/([0-9a-f]{16})")
RUN_ID = re.compile(r"[0-9a-f]{16}")
BEARER = re.compile(r"Bearer ([A-Za-z0-9_-]{20,100})")
ROW_FIELDS = ("name", "availability_pct", "target_met", "interruptions", "down_s", "longest_s", "longest_start",
              "longest_cause", "low_confidence")


class NotFound(LookupError):
    pass


class _HeadTooLarge(Exception):
    pass


def networks(text: str) -> tuple[Any, ...]:
    """``trusted_proxy``: addresses or networks separated by commas or spaces. ValueError for anything else."""
    return tuple(ipaddress.ip_network(item, strict=False) for item in re.split(r"[,\s]+", text or "") if item)


def _address(text: str) -> Any:
    try:
        address = ipaddress.ip_address(text.strip().split("%")[0])
    except ValueError:
        return None
    return getattr(address, "ipv4_mapped", None) or address


def bucket_of(text: str) -> str:
    """What limits are counted by: the IPv4 address, or the /64 of an IPv6 address."""
    address = _address(text)
    if address is None:
        return text
    return str(ipaddress.ip_network(f"{address}/64", strict=False)) if address.version == 6 else str(address)


def token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def channel_key(share: dict[str, Any], channel_id: str) -> str:
    """The name of a channel on the public side: input ids are never shown, and two shares get different keys."""
    return hmac.new(share["hash"].encode(), channel_id.encode(), hashlib.sha256).hexdigest()[:16]


# ------------------------------------------------------------------------------------------------ configuration
def config(settings: dict[str, Any] | None = None, env: Any = None) -> dict[str, Any]:
    """Environment over ``config.json`` ``share`` ({port, bind, public_url, tls_cert, tls_key, rate_per_minute,
    trusted_proxy, admin_hosts}). ``port`` 0 means switched off. ValueError for values that make no sense."""
    env = os.environ if env is None else env
    stored = (settings or {}).get("share")
    stored = stored if isinstance(stored, dict) else {}

    def value(name: str) -> str:
        return str(env.get(f"STREAMSCOPE_SHARE_{name.upper()}") or stored.get(name) or "").strip()

    out = {"port": int(value("port") or 0), "bind": value("bind") or str((settings or {}).get("http_bind") or "0.0.0.0"),
           "public_url": (value("public_url") or value("url")).rstrip("/"), "tls_cert": value("tls_cert"),
           "tls_key": value("tls_key"), "rate_per_minute": int(value("rate_per_minute") or RATE_PER_MINUTE),
           "trusted_proxy": value("trusted_proxy"), "admin_hosts": value("admin_hosts")}
    networks(out["trusted_proxy"])
    if not 0 <= out["port"] <= 65535:
        raise ValueError("the share port must be from 0 (off) to 65535")
    if out["public_url"] and urlsplit(out["public_url"]).scheme not in ("http", "https"):
        raise ValueError("the public address of shares must start with http:// or https://")
    if bool(out["tls_cert"]) != bool(out["tls_key"]):
        raise ValueError("give both the TLS certificate and the key, or neither")
    if out["rate_per_minute"] < 1:
        raise ValueError("the rate limit must be at least 1 request a minute")
    return out


# ------------------------------------------------------------------------------------------------ store
class ShareStore:
    """Shares in one JSON file (mode 0600). A file that cannot be read means no shares: every link is refused."""

    def __init__(self, path: Path) -> None:
        self.path = Path(path)
        self.lock = threading.Lock()
        self.shares: dict[str, dict[str, Any]] = {}
        self.broken = False
        try:
            for item in json.loads(self.path.read_text())["shares"]:
                share = {"id": str(item["id"]), "name": str(item["name"]), "hash": str(item["hash"]),
                         "channels": [str(c) for c in item["channels"]], "created": float(item["created"]),
                         "expires": float(item["expires"]), "pictures": item.get("pictures") is True,
                         "reports": list(item.get("reports") or []), "marks": dict(item.get("marks") or {})}
                self.shares[share["id"]] = share
        except FileNotFoundError:
            pass
        except (OSError, ValueError, KeyError, TypeError) as exc:
            LOG.warning("cannot read %s (%s): no share works and the file is left as it is", self.path, type(exc).__name__)
            self.shares, self.broken = {}, True

    def _write(self, shares: dict[str, dict[str, Any]]) -> None:
        if self.broken:                  # never replace a file that may hold shares someone wants back
            raise OSError("the file of shares cannot be read: repair or remove shares.json, then restart")
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(f".{os.getpid()}.tmp")
        tmp.unlink(missing_ok=True)
        with os.fdopen(os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as fh:
            json.dump({"v": VERSION, "shares": list(shares.values())}, fh, separators=(",", ":"))
        os.replace(tmp, self.path)
        self.shares = shares

    def all(self) -> list[dict[str, Any]]:
        with self.lock:
            return sorted((dict(s) for s in self.shares.values()), key=lambda s: (s["created"], s["id"]))

    def get(self, share_id: str) -> dict[str, Any]:
        with self.lock:
            if share_id not in self.shares:
                raise NotFound("share not found")
            return dict(self.shares[share_id])

    def add(self, share: dict[str, Any]) -> None:
        with self.lock:
            if len(self.shares) >= MAX_SHARES:
                raise ValueError(f"at most {MAX_SHARES} shares; delete old ones first")
            self._write({**self.shares, share["id"]: share})

    def change(self, share_id: str, edit: Callable[[dict[str, Any]], dict[str, Any]]) -> dict[str, Any]:
        with self.lock:
            if share_id not in self.shares:
                raise NotFound("share not found")
            share = edit(dict(self.shares[share_id]))
            self._write({**self.shares, share_id: share})
            return dict(share)

    def delete(self, share_id: str) -> None:
        with self.lock:
            if share_id not in self.shares:
                raise NotFound("share not found")
            self._write({k: v for k, v in self.shares.items() if k != share_id})

    def forget_removed(self, existing: set[str]) -> None:
        """Take the channels that no longer exist, and the reports that name them, out of every share."""
        with self.lock:
            changed = {}
            for share_id, share in self.shares.items():
                gone = set(share["channels"]) - existing
                reports = [r for r in share["reports"] if set(r.get("inputs") or ()) <= existing]
                if gone or len(reports) != len(share["reports"]):
                    changed[share_id] = {**share, "channels": [c for c in share["channels"] if c not in gone],
                                         "marks": {k: v for k, v in share["marks"].items() if k not in gone},
                                         "reports": reports}
            if changed:
                self._write({**self.shares, **changed})

    def by_token(self, token: str, now: float) -> dict[str, Any] | None:
        digest = token_hash(token)
        found = None
        with self.lock:
            for share in self.shares.values():
                if hmac.compare_digest(share["hash"], digest) and share["expires"] > now:
                    found = dict(share)
        return found


# ------------------------------------------------------------------------------------------------ management
def _replaced(share: dict[str, Any], sid: str, item: dict[str, Any]) -> bool:
    """`item` has the id of a shared channel but is not the channel that was shared."""
    return str(item.get("instance") or "") != share.get("marks", {}).get(sid, "")


def _visible(share: dict[str, Any], report: dict[str, Any]) -> bool:
    inputs = report.get("inputs")
    return bool(inputs) and set(inputs) <= set(share["channels"])


def describe(share: dict[str, Any], now: float) -> dict[str, Any]:
    """A share for Admin: never the token or its hash."""
    return {"id": share["id"], "name": share["name"], "channels": share["channels"], "created": share["created"],
            "expires": share["expires"], "expired": share["expires"] <= now, "pictures": share["pictures"],
            "reports": [{"run_id": r["run_id"], "name": r["name"], "period": r["period"], "published": r["published"],
                         "visible": _visible(share, r)} for r in share["reports"]]}


def _fields(body: Any, source: Any, now: float, creating: bool) -> dict[str, Any]:
    if not isinstance(body, dict) or set(body) - {"name", "channels", "days", "pictures"}:
        raise ValueError("send name, channels and optionally days and pictures")
    if creating and not {"name", "channels"} <= set(body):
        raise ValueError("name and channels are required")
    out: dict[str, Any] = {}
    if "name" in body:
        name = body["name"].strip() if isinstance(body["name"], str) else ""
        if not name or len(name) > 80 or not name.isprintable():
            raise ValueError("the name is one line of 1 to 80 characters")
        out["name"] = name
    if "channels" in body:
        ids = body["channels"]
        if not isinstance(ids, list) or not 1 <= len(ids) <= MAX_CHANNELS or not all(isinstance(i, str) for i in ids):
            raise ValueError(f"channels: a list of 1 to {MAX_CHANNELS} input ids")
        ids = list(dict.fromkeys(ids))
        items = {item.get("id"): item for item in source.channels()}
        unknown = set(ids) - set(items)
        if unknown:
            raise ValueError(f"unknown input: {sorted(unknown)[0][:64]}")
        out["channels"] = ids
        out["marks"] = {sid: str(items[sid]["instance"]) for sid in ids if items[sid].get("instance")}
    if "days" in body or creating:
        days = body.get("days", DEFAULT_DAYS)
        if isinstance(days, bool) or not isinstance(days, int) or not 1 <= days <= MAX_DAYS:
            raise ValueError(f"days must be a whole number from 1 to {MAX_DAYS}")
        out["expires"] = now + 86400.0 * days
    if "pictures" in body or creating:
        pictures = body.get("pictures", False)
        if not isinstance(pictures, bool):
            raise ValueError("pictures must be true or false")
        out["pictures"] = pictures
    return out


def snapshot(run_id: str, report: dict[str, Any], now: float) -> dict[str, Any]:
    """What of a report document a share keeps: the one page, field by field. ``inputs`` stays on the server."""
    meta = report["meta"]
    page = report.get("onepage") or onepage.build(report)
    inputs = [str(item["id"]) for item in report["inputs"]]
    if not inputs:
        raise ValueError("this report has no channels")
    return {"run_id": run_id, "published": now, "inputs": inputs, "name": str(meta["name"]),
            "period": str(meta["period"]["label"]), "zone": str(meta["period"]["zone"]),
            "headline": str(page["headline"]), "target_pct": page["target_pct"],
            "rows": [{k: row.get(k) for k in ROW_FIELDS} for row in page["rows"]], "more": page["more"],
            "notes": [str(n) for n in page["notes"]]}


def _publish(store: ShareStore, source: Any, share_id: str, body: Any, now: float) -> dict[str, Any]:
    run_id = body.get("run_id") if isinstance(body, dict) else None
    if not isinstance(run_id, str) or not RUN_ID.fullmatch(run_id):
        raise ValueError("send the run_id of a finished report")
    store.get(share_id)
    page = snapshot(run_id, source.report(run_id), now)

    def edit(share: dict[str, Any]) -> dict[str, Any]:
        if not _visible(share, page):
            raise ValueError("this report has channels that are not in the share; make a report of the shared channels only")
        reports = [r for r in share["reports"] if r["run_id"] != run_id]
        if len(reports) >= MAX_REPORTS:
            raise ValueError(f"at most {MAX_REPORTS} published reports per share")
        share["reports"] = reports + [page]
        return share

    return store.change(share_id, edit)


def is_path(path: str) -> bool:
    return path == PATH or path.startswith(PATH + "/")


def _host(netloc: str) -> str:
    netloc = netloc.strip().lower()
    for port in (":80", ":443"):
        if netloc.endswith(port):
            return netloc[: -len(port)]
    return netloc


def origin_allowed(origin: str | None, host: str | None, admin_hosts: str) -> bool:
    """May a page of `origin` change shares? A request without Origin (not a browser) passes. With ``admin_hosts`` set the
    origin must be one of them, which also stops DNS rebinding; without it the origin must be the address that was asked."""
    if origin is None:
        return True
    name = _host(urlsplit(origin).netloc)
    allowed = {_host(item) for item in re.split(r"[,\s]+", admin_hosts or "") if item}
    return bool(name) and (name in allowed if allowed else name == _host(host or ""))


def _listing(store: ShareStore, source: Any, now: float) -> list[dict[str, Any]]:
    """The shares for Admin, without the channels that were replaced: saving a share again must not add the new one."""
    try:
        items = {item["id"]: item for item in source.channels()}
    except (OSError, ValueError, KeyError, TypeError):
        items = {}
    out = []
    for share in store.all():
        channels = [sid for sid in share["channels"] if sid not in items or not _replaced(share, sid, items[sid])]
        out.append(describe({**share, "channels": channels}, now))
    return out


def _body(handler: Any) -> Any:
    if int(handler.headers.get("Content-Length", "0")) > MAX_BODY:
        handler.close_connection = True
        raise ValueError("request body too large")
    body = handler._request_json()                      # read first: the connection stays usable after a refusal
    if handler.headers.get_content_type() != "application/json":
        raise ValueError("send the share as application/json")          # forces a CORS preflight
    return body


def serve(handler: Any, store: ShareStore, source: Any, cfg: dict[str, Any], method: str, path: str,
          clock: Callable[[], float] = time.time) -> bool:
    """Answer a management request through `handler` (an ApiHandler); False, with nothing read, when `path` is not ours.
    ValueError and errors of the source go to the caller."""
    if not is_path(path):
        return False
    now = clock()
    parts = path[len(PATH) + 1:].split("/") if path != PATH else []
    if method in ("POST", "PUT", "DELETE") and not origin_allowed(handler.headers.get("Origin"), handler.headers.get("Host"),
                                                                  cfg.get("admin_hosts", "")):
        handler.close_connection = True
        handler._json({"error": "shares cannot be changed from a page of another address"}, 403)
        return True
    try:
        if method == "GET" and not parts:
            handler._json({"v": VERSION, "enabled": bool(cfg["port"]), "port": cfg["port"] or None,
                           "public_url": cfg["public_url"], "shares": _listing(store, source, now),
                           "limits": {"shares": MAX_SHARES, "channels": MAX_CHANNELS, "reports": MAX_REPORTS,
                                      "default_days": DEFAULT_DAYS, "max_days": MAX_DAYS}})
        elif method == "POST" and not parts:
            body = _body(handler)
            if not cfg["port"]:
                raise ValueError("read-only sharing is switched off: set the share port first")
            token = secrets.token_urlsafe(TOKEN_BYTES)
            share = {"id": secrets.token_hex(8), "hash": token_hash(token), "created": now, "reports": [],
                     **_fields(body, source, now, creating=True)}
            store.add(share)
            link = f"{cfg['public_url']}/#{token}" if cfg["public_url"] else ""
            handler._json({**describe(share, now), "token": token, "link": link}, 201)
        elif method == "PUT" and len(parts) == 1:
            body = _body(handler)
            old = store.get(parts[0])
            fields = _fields(body, source, now, creating=False)
            if "expires" in fields and old["expires"] <= now:
                raise ValueError("this share has expired and its link stays dead: make a new share")
            handler._json(describe(store.change(parts[0], lambda share: {**share, **fields}), now))
        elif method == "DELETE" and len(parts) == 1:
            store.delete(parts[0])
            handler._json({"deleted": True})
        elif method == "POST" and len(parts) == 2 and parts[1] == "reports":
            handler._json(describe(_publish(store, source, parts[0], _body(handler), now), now), 201)
        elif method == "DELETE" and len(parts) == 3 and parts[1] == "reports":
            def edit(share: dict[str, Any]) -> dict[str, Any]:
                left = [r for r in share["reports"] if r["run_id"] != parts[2]]
                if len(left) == len(share["reports"]):
                    raise NotFound("report not published in this share")
                share["reports"] = left
                return share
            handler._json(describe(store.change(parts[0], edit), now))
        else:
            raise NotFound("not found")
    except LookupError as exc:
        handler.close_connection = True
        handler._json({"error": str(exc.args[0]) if exc.args else "not found"}, 404)
    return True


# ------------------------------------------------------------------------------------------------ the public answers
class _Cache:
    """One loader at a time, so that many viewers cost the monitor no more than one."""

    def __init__(self, ttl: float, size: int = 512) -> None:
        self.ttl, self.size = ttl, size
        self.lock = threading.Lock()
        self.items: dict[Any, tuple[float, Any]] = {}

    def get(self, key: Any, load: Callable[[], Any]) -> Any:
        with self.lock:
            hit = self.items.get(key)
            if hit and time.monotonic() - hit[0] < self.ttl:
                return hit[1]
            value = load()
            if len(self.items) >= self.size:
                self.items.clear()
            self.items[key] = (time.monotonic(), value)
            return value


class Viewer:
    """The answers of the public side. Every field is copied by name: nothing new in a source reaches a viewer."""

    def __init__(self, source: Any) -> None:
        self.source = source
        self.status = _Cache(STATUS_CACHE_S, 1)
        self.histories = _Cache(HISTORY_CACHE_S)
        self.pictures = _Cache(PICTURE_CACHE_S)

    def _items(self) -> dict[str, dict[str, Any]]:
        return self.status.get("all", lambda: {item["id"]: item for item in self.source.channels()})

    def _live(self, share: dict[str, Any]) -> dict[str, dict[str, Any]]:
        """The shared channels that exist and are still the ones that were shared."""
        items = self._items()
        return {sid: items[sid] for sid in share["channels"] if sid in items and not _replaced(share, sid, items[sid])}

    def _shown(self, share: dict[str, Any]) -> list[dict[str, Any]]:
        live = {**share, "channels": list(self._live(share))}
        return [r for r in share["reports"] if _visible(live, r)]

    def overview(self, share: dict[str, Any], now: float) -> dict[str, Any]:
        items = self._live(share)
        channels = []
        for sid in share["channels"]:
            item = items.get(sid)
            if item is None:
                continue
            status = item.get("channel") or {}
            state = status.get("state") if status.get("state") in STATES else "not_monitored"
            since = status.get("since")
            # "Content not checked: <why>" is the monitor's own trouble, in its own words: not for viewers
            sentence = str(status.get("sentence") or "").split(". Content not checked")[0]
            channels.append({"key": channel_key(share, sid), "name": str(item.get("name") or "Channel"), "state": state,
                             "since": since if isinstance(since, (int, float)) else None,
                             "recovering": status.get("recovering") is True,
                             "sentence": sentence or "No current data from the monitor"})
        return {"v": VERSION, "name": share["name"], "expires": share["expires"], "pictures": share["pictures"],
                "server_time": now, "channels": channels,
                "reports": [{"id": r["run_id"], "name": r["name"], "period": r["period"]} for r in self._shown(share)]}

    def history(self, share: dict[str, Any], hours: int) -> dict[str, Any]:
        ids = tuple(self._live(share))
        doc = self.histories.get((ids, hours), lambda: self.source.history(hours, list(ids))) if ids else None
        channels = {}
        for sid in ids:
            pieces = (doc or {}).get("channels", {}).get(sid)
            if pieces:
                channels[channel_key(share, sid)] = [
                    [a, b, state if state in HISTORY_STATES else "unknown",
                     cause if cause in service_state.CAUSE_ORDER else ""] for a, b, state, cause in pieces]
        until = (doc or {}).get("until", time.time())
        return {"v": VERSION, "hours": hours, "since": (doc or {}).get("since", until - 3600 * hours), "until": until,
                "channels": channels}

    def picture(self, share: dict[str, Any], key: str) -> bytes | None:
        """NotFound for a channel that is not in the share and when the share has no pictures."""
        sid = next((s for s in self._live(share) if share["pictures"] and channel_key(share, s) == key), None)
        if sid is None:
            raise NotFound("not found")
        image = self.pictures.get(sid, lambda: self.source.picture(sid))
        return image if image and image.startswith(b"\xff\xd8") else None

    def report(self, share: dict[str, Any], run_id: str) -> dict[str, Any]:
        for r in self._shown(share):
            if r["run_id"] == run_id:
                return {k: r[k] for k in ("name", "period", "zone", "headline", "target_pct", "rows", "more", "notes")}
        raise NotFound("not found")


class RateLimit:
    """A token bucket per client address."""

    def __init__(self, per_minute: int, burst: int = RATE_BURST, size: int = 4096) -> None:
        self.rate, self.burst, self.size = per_minute / 60.0, float(min(burst, max(1, per_minute))), size
        self.lock = threading.Lock()
        self.buckets: dict[str, tuple[float, float]] = {}

    def allow(self, who: str, cost: float = 1.0, now: float | None = None) -> bool:
        now = time.monotonic() if now is None else now
        with self.lock:
            level, at = self.buckets.pop(who, (self.burst, now))
            level = min(self.burst, level + (now - at) * self.rate)
            ok = level >= min(cost, 1.0)
            if len(self.buckets) >= self.size:
                del self.buckets[next(iter(self.buckets))]          # the one unused longest
            self.buckets[who] = (level - cost if ok else level, now)
            return ok


class _Head:
    """`rfile` with a budget for the request line and the headers together."""

    def __init__(self, raw: Any, budget: int) -> None:
        self.raw, self.left = raw, budget

    def readline(self, limit: int = -1) -> bytes:
        allowed = self.left + 1
        line = self.raw.readline(allowed if limit < 0 else min(limit, allowed))
        if len(line) > self.left:
            raise _HeadTooLarge
        self.left -= len(line)
        return line

    def __getattr__(self, name: str) -> Any:
        return getattr(self.raw, name)


PICTURE_LINE = re.compile(rb"GET /api/share/channels/[0-9a-f]{16}/picture HTTP/")


class PublicHandler(BaseHTTPRequestHandler):
    """Not an ApiHandler: no route of the application exists here. One request per connection (HTTP/1.0)."""
    server: "PublicServer"
    timeout = SOCKET_TIMEOUT_S

    def version_string(self) -> str:
        return "share"

    def setup(self) -> None:
        super().setup()
        self.rfile = _Head(self.rfile, MAX_HEAD)
        self.command, self.requestline, self.request_version = "", "", "HTTP/1.0"
        self.limited, self.bucket, self.viewer_address = False, None, self.client_address[0]

    def handle(self) -> None:
        try:
            super().handle()
        except _HeadTooLarge:
            self.request_version = "HTTP/1.0"
            self.close_connection = True
            self._reply(431, b'{"error":"request headers too large"}')
            self._drain()

    def _drain(self) -> None:
        """Closing with unread input resets the connection and can lose the answer: read a little of the rest."""
        try:
            self.connection.settimeout(0.5)
            for _ in range(32):
                if not self.connection.recv(8192):
                    break
        except OSError:
            pass

    def parse_request(self) -> bool:
        """Every request is counted before anything of it is parsed, whatever its method and however broken it is. Behind a
        trusted proxy the client is only known from the headers, so there it is counted after them."""
        server = self.server
        self.bucket = server.picture_limit if PICTURE_LINE.match(self.raw_requestline) else server.limit
        proxied = server.is_proxy(self.client_address[0])
        if not proxied:
            self.limited = not self.bucket.allow(bucket_of(self.viewer_address))
        parsed = super().parse_request()
        server.head_read()
        if not parsed:
            return False
        if proxied:
            self.viewer_address = server.client_of(self.client_address[0], self.headers.get_all("X-Forwarded-For") or [])
            self.limited = not self.bucket.allow(bucket_of(self.viewer_address))
        if self.limited or self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"
            self.send_error(404)
            return False
        return True

    def log_message(self, fmt: str, *args: object) -> None:
        pass                                                # no request log: nothing to leak a token or a viewer into

    def _reply(self, status: int, body: bytes = b"", content_type: str = "application/json") -> None:
        self.send_response(status)
        if body:
            self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in (("Cache-Control", "no-store"), ("Content-Security-Policy", CSP),
                            ("Referrer-Policy", "no-referrer"), ("X-Content-Type-Options", "nosniff"),
                            ("X-Frame-Options", "DENY"), ("Cross-Origin-Resource-Policy", "same-origin")):
            self.send_header(name, value)
        if self.server.tls:
            self.send_header("Strict-Transport-Security", "max-age=31536000")
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(body)

    def send_error(self, code: int, message: str | None = None, explain: str | None = None) -> None:
        """Bad request lines and unknown methods: the same empty-handed answer, nothing echoed."""
        self.close_connection = True
        if self.request_version == "HTTP/0.9":
            self.request_version = "HTTP/1.0"                       # answer with a status line
        if self.limited:
            return self._reply(429, b'{"error":"too many requests"}')
        self._reply(431 if code == 431 else 404, NOT_FOUND)

    def _not_found(self) -> None:
        self._reply(404, NOT_FOUND)

    def do_POST(self) -> None:
        self._not_found()

    do_HEAD = do_PUT = do_DELETE = do_PATCH = do_OPTIONS = do_POST

    def do_GET(self) -> None:
        try:
            self._get()
        except NotFound:
            self._not_found()
        except (ConnectionError, TimeoutError):
            pass
        except Exception as exc:  # noqa: BLE001 - the text of an error may name internal addresses
            LOG.warning("a shared request failed: %s", type(exc).__name__)
            self._reply(503, b'{"error":"temporarily unavailable"}')

    def _get(self) -> None:
        try:
            url = urlsplit(self.path)
        except ValueError:
            return self._not_found()
        path = url.path
        page = self.server.page.get(path)
        if page:
            return self._reply(200, page[0], page[1])
        picture, report = PICTURE_ROUTE.fullmatch(path), REPORT_ROUTE.fullmatch(path)
        if path not in ("/api/share", "/api/share/history") and not picture and not report:
            return self._not_found()
        token = BEARER.fullmatch(self.headers.get("Authorization") or "")
        share = self.server.store.by_token(token.group(1), time.time()) if token else None
        if share is None:
            self.bucket.allow(bucket_of(self.viewer_address), BAD_TOKEN_COST)
            return self._not_found()
        viewer = self.server.viewer
        if picture:
            image = viewer.picture(share, picture.group(1))
            return self._reply(200, image, "image/jpeg") if image else self._reply(204)
        if report:
            answer = viewer.report(share, report.group(1))
        elif path == "/api/share":
            answer = viewer.overview(share, time.time())
        else:
            hours = (parse_qs(url.query).get("hours") or ["24"])[0]
            if hours not in {str(h) for h in HISTORY_HOURS}:
                return self._not_found()
            answer = viewer.history(share, int(hours))
        self._reply(200, json.dumps(answer, separators=(",", ":"), allow_nan=False).encode())


def page_dir() -> Path | None:
    """The files of the page (services/web-ui/share): ``STREAMSCOPE_SHARE_STATIC`` in images, else the source tree."""
    for item in (os.environ.get("STREAMSCOPE_SHARE_STATIC"),
                 Path(__file__).resolve().parents[2] / "services" / "web-ui" / "share"):
        if item and (Path(item) / "index.html").is_file():
            return Path(item)
    return None


class PublicServer(ThreadingHTTPServer):
    daemon_threads = True
    request_queue_size = 64

    def __init__(self, address: tuple[str, int], store: ShareStore, source: Any, rate_per_minute: int = RATE_PER_MINUTE,
                 tls_cert: str = "", tls_key: str = "", static: Path | None = None, trusted_proxy: str = "") -> None:
        static = static or page_dir()
        if static is None:
            raise OSError("the files of the read-only page are missing (STREAMSCOPE_SHARE_STATIC)")
        self.page = {path: ((static / name).read_bytes(), mime) for path, (name, mime) in PAGE_FILES.items()}
        self.tls = None
        if tls_cert:
            self.tls = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
            self.tls.minimum_version = ssl.TLSVersion.TLSv1_2
            self.tls.load_cert_chain(tls_cert, tls_key)
        self.store, self.viewer, self.limit = store, Viewer(source), RateLimit(rate_per_minute)
        self.picture_limit = RateLimit(rate_per_minute * PICTURE_RATE_FACTOR, PICTURE_BURST)
        self.proxies = networks(trusted_proxy)
        self.local = threading.local()
        self.slots_lock = threading.Lock()
        self.slots: dict[str, int] = {}
        if ":" in address[0]:
            self.address_family = socket.AF_INET6
        super().__init__(address, PublicHandler)

    def is_proxy(self, text: str) -> bool:
        address = _address(text)
        return address is not None and any(address in network for network in self.proxies)

    def client_of(self, peer: str, forwarded: list[str]) -> str:
        """The client a trusted proxy speaks for: the last address of X-Forwarded-For that is not such a proxy itself (what
        stands before it was written by the client and counts for nothing)."""
        client = peer
        for item in reversed(",".join(forwarded).split(",")):
            address = _address(item)
            if address is None:
                break
            client = str(address)
            if not self.is_proxy(client):
                break
        return client

    def head_read(self) -> None:
        timer = getattr(self.local, "head", None)
        if timer is not None:
            timer.cancel()

    def verify_request(self, request: Any, client_address: Any) -> bool:
        address = bucket_of(client_address[0])
        capped = not self.is_proxy(client_address[0])
        with self.slots_lock:
            if sum(self.slots.values()) >= MAX_CONNECTIONS or capped and self.slots.get(address, 0) >= MAX_PER_ADDRESS:
                return False
            self.slots[address] = self.slots.get(address, 0) + 1
        return True

    def process_request_thread(self, request: Any, client_address: Any) -> None:
        def cut() -> None:                  # a client that trickles bytes does not keep a slot
            try:
                socket.socket.shutdown(request, socket.SHUT_RDWR)
            except OSError:
                pass

        deadline, head = (threading.Timer(limit, cut) for limit in (CONNECTION_DEADLINE_S, HEADER_DEADLINE_S))
        for timer in (deadline, head):
            timer.daemon = True
            timer.start()
        self.local.head = head
        try:
            if self.tls:                    # the handshake happens here, not in the accept loop
                request.settimeout(SOCKET_TIMEOUT_S)
                # in two steps: `cut` must see the socket that owns the connection while the handshake runs
                request = self.tls.wrap_socket(request, server_side=True, do_handshake_on_connect=False)
                request.do_handshake()
            self.finish_request(request, client_address)
        except Exception as exc:  # noqa: BLE001
            self.handle_error(request, client_address, exc)
        finally:
            deadline.cancel()
            head.cancel()
            self.shutdown_request(request)
            address = bucket_of(client_address[0])
            with self.slots_lock:
                left = self.slots.get(address, 1) - 1
                if left > 0:
                    self.slots[address] = left
                else:
                    self.slots.pop(address, None)

    def handle_error(self, request: Any, client_address: Any, exc: BaseException | None = None) -> None:
        LOG.debug("shared connection ended: %s", type(exc).__name__)


# ------------------------------------------------------------------------------------------------ the single application
class MonitorSource:
    """The data of the single application."""

    def __init__(self, manager: Any) -> None:
        self.manager = manager

    def channels(self) -> list[dict[str, Any]]:
        return self.manager.status(lite=True)["streams"]

    def history(self, hours: int, ids: list[str]) -> dict[str, Any]:
        return self.manager.reports.channel_history(hours, ids)

    def picture(self, channel_id: str) -> bytes | None:
        try:
            return self.manager.thumbnail(channel_id)[1]
        except KeyError:
            return None

    def report(self, run_id: str) -> dict[str, Any]:
        run = self.manager.reports.run_detail(run_id, True)
        if "report" not in run:
            raise NotFound("this report run has no report (yet)")
        return run["report"]


_STORES: dict[str, ShareStore] = {}
_STORES_LOCK = threading.Lock()


def store_of(manager: Any) -> ShareStore:
    """The one store of the application, beside its database (never in config.json)."""
    path = Path(manager.settings["database"]).parent / "shares.json"
    with _STORES_LOCK:
        if str(path) not in _STORES:
            _STORES[str(path)] = ShareStore(path)
        return _STORES[str(path)]


def forget_removed(manager: Any) -> None:
    """After a channel was deleted: take it out of the shares, so a new channel with its id is not on an old link."""
    try:
        store_of(manager).forget_removed({str(item.get("id")) for item in manager.settings.get("streams", [])})
    except OSError as exc:
        LOG.warning("a deleted channel could not be taken out of the shares (%s)", type(exc).__name__)


def warn_insecure(public_url: str) -> None:
    if public_url.startswith("http://"):
        LOG.warning("the public address of shares is http://: links and their secret tokens cross the network unencrypted")


def handle(handler: Any, method: str, path: str, query: dict[str, str]) -> bool:
    """The route module of the single application (api_ext.MODULES): management only, on the main port."""
    if not is_path(path):
        return False
    manager = handler.manager
    return serve(handler, store_of(manager), MonitorSource(manager), config(manager.settings), method, path)


def start(manager: Any) -> PublicServer | None:
    """The second server of the single application, when a share port is configured. A mistake in the settings leaves
    sharing off and the application running."""
    try:
        cfg = config(manager.settings)
        if not cfg["port"]:
            return None
        if cfg["port"] == int(manager.settings.get("http_port", 8098)):
            raise ValueError("the share port must differ from the port of the application")
        server = PublicServer((cfg["bind"], cfg["port"]), store_of(manager), MonitorSource(manager),
                              cfg["rate_per_minute"], cfg["tls_cert"], cfg["tls_key"], trusted_proxy=cfg["trusted_proxy"])
    except (OSError, ValueError) as exc:
        print(f"Read-only sharing is off: {exc}")
        return None
    forget_removed(manager)                             # channels removed from config.json while it was stopped
    warn_insecure(cfg["public_url"])
    threading.Thread(target=server.serve_forever, name="share-server", daemon=True).start()
    print(f"Read-only page listening on {'https' if server.tls else 'http'} port {cfg['port']}")
    return server


def stop(server: PublicServer | None) -> None:
    if server is not None:
        server.shutdown()
        server.server_close()
