"""Settings, public view and test sends: the monolith's `Notifier.save`, `public` and `test`, on PostgreSQL (settings without secrets) and the Secret
(the secrets). Used by every replica's API; none of it needs the leader.

Save ordering (design 5): normalise against the previous settings WITH their secrets -> compare-and-swap check on `revision` -> **Secret first**
(resourceVersion CAS), then the PostgreSQL row (CAS on `revision`, with the new `secret_rv`). A failure between the two leaves a Secret key that no
channel refers to or an unchanged row; the next save repairs it (stale keys are removed then)."""
from __future__ import annotations

import hashlib
import json
import time
import uuid
from typing import Any, Callable

from streamscope import alarm_catalog, tr101290

from .config import Config
from .engine import Delivery
from .kube import KubeError
from .log import log, redact
from .notify_vendored import (ALARMS, HEALTH, SECRET_FIELDS, TYPES, DeliveryError, _addresses, _email_test_rows, _sample_items, _scrub, _when, build_message,
                              http_request, instance, normalise, normalise_channel, public_channel, render, render_email, send_email)
from .secrets import WebhookSecrets, fingerprint, secret_key, secret_value
from . import delivery as dv
from . import timezone as tz
from .store import PgStore, SettingsConflict

CONFLICT = "notification settings were changed elsewhere; reload the page"
REPORT_ATTACHMENTS_MAX = 4 << 20                      # cycle 22: decoded attachment bytes per report mail (report-service fits them into 3 MB)
REPORT_MAX_WAIT_S = 60.0                              # cycle 22: longest wait for a destination's minimum interval inside one request
EMAIL_TESTS_PER_MINUTE = 10                               # design 7: a cheap per-pod brake on "send test" (the monolith has none)


class DependencyError(Exception):
    """PostgreSQL or the Secret is not reachable: HTTP 503, no detail in the body."""


def revision_of(cfg_with_secrets: dict[str, Any]) -> str:
    """As the monolith computes it from the file it wrote (`json.dumps(cfg, indent=2) + "\\n"`), so an imported legacy file keeps its revision."""
    return hashlib.sha1((json.dumps(cfg_with_secrets, indent=2) + "\n").encode()).hexdigest()[:12]


class SettingsService:
    def __init__(self, cfg: Config, store: PgStore, secrets: WebhookSecrets, send: Callable[..., str] = http_request,
                 clock: Callable[[], float] = time.time, send_email: Callable[..., str] = send_email) -> None:
        self.cfg, self.store, self.secrets, self.send, self.clock = cfg, store, secrets, send, clock
        self.send_email = send_email
        self._email_tests: list[float] = []

    # ------------------------------------------------------------------ timezone (runtime setting, no restart)
    def timezone_mode(self) -> str:
        return self.store.get_runtime(tz.KEY, tz.DEFAULT_MODE)

    def apply_timezone(self) -> str:
        """Read the persisted mode and make `_when` follow it (every replica, before it renders anything)."""
        mode = self.timezone_mode()
        try:
            tz.apply(mode, self.cfg.server_timezone)
        except Exception:                                      # a bad stored value must not stop notifications: fall back to the server zone
            mode = tz.DEFAULT_MODE
            tz.apply(mode, self.cfg.server_timezone)
        return mode

    def timezone_info(self) -> dict[str, Any]:
        return tz.describe(self.timezone_mode(), self.cfg.server_timezone, self.clock())

    def set_timezone(self, value: Any, by: str = "") -> dict[str, Any]:
        mode = tz.parse(value)
        self.store.set_runtime(tz.KEY, mode, by)
        self.apply_timezone()
        return self.timezone_info()

    # ------------------------------------------------------------------ failure visibility (1.0.2)
    def delivery_status(self) -> dict[str, Any]:
        return dv.summarize(self.store, self.store.get_settings()["cfg"], self.clock())

    def dead_letter(self, channel: str | None, after: int | None, limit: int) -> dict[str, Any]:
        items = self.store.dead_letter(channel, after, limit)
        for i in items:
            i["alarm_ids"] = dv.alarm_ids(i["item_keys"])
            i["error"] = dv.safe_error(i["error"] or "")
        return {"items": items, "next_after": items[-1]["id"] if len(items) == limit else None, **{k: v for k, v in self.delivery_status().items() if k == "dead_letter"}}

    # ------------------------------------------------------------------ public view
    def public(self) -> dict[str, Any]:
        row = self.store.get_settings()
        return {
            "settings": row["cfg"],
            "revision": row["revision"],
            "load_error": "",
            "path": f"postgresql:{self.cfg.db_schema}.settings",
            "default_instance": self.cfg.default_instance,
            "catalog": {
                "alarms": [{"code": c, "priority": p, "label": alarm_catalog.name(c), "group": tr101290.group(c), "tr": tr101290.number(c),
                            "quiet": c in tr101290.QUIET_CODES} for c, (p, _label) in ALARMS.items()],
                "health": [{"code": c, "label": label} for c, label in HEALTH.items()],
            },
            "log": self.store.log_entries(200),
            "stats": self.store.stats(),
            "heartbeat": self.store.heartbeat(),
            "inputs_down": self.store.inputs_down(),
            "dropped": self.store.counter("dropped"),
        }

    # ------------------------------------------------------------------ secrets joined to the stored channels
    def _read_secrets(self) -> tuple[dict[str, str], str]:
        try:
            return self.secrets.read()
        except KubeError as exc:
            log("secret.read_failed", level="error", status=exc.status)
            raise DependencyError("webhook secret unavailable") from None

    @staticmethod
    def _with_secrets(cfg: dict[str, Any], data: dict[str, str]) -> dict[str, Any]:
        channels = []
        for c in cfg.get("channels", []):
            full = {k: v for k, v in c.items() if k not in ("hint", "configured")}
            key = secret_key(c)
            if key in data:
                full[key.rsplit(".", 1)[-1]] = data[key]            # url | bot_token | password | client_secret
            channels.append(full)
        return {**cfg, "channels": channels}

    # ------------------------------------------------------------------ save
    def save(self, data: dict[str, Any], revision: str | None, by: str = "") -> dict[str, Any]:
        row = self.store.get_settings()
        if revision is not None and revision != row["revision"]:
            raise ValueError(CONFLICT)
        secret_data, _rv = self._read_secrets()
        previous = self._with_secrets(row["cfg"], secret_data)
        cfg = normalise(data, previous)
        return self._store(cfg, secret_data, row, revision_of(cfg), row["revision"], by)

    def _store(self, cfg: dict[str, Any], secret_data: dict[str, str], row: dict[str, Any] | None, new_revision: str, expected: str | None, by: str) -> dict[str, Any]:
        changes: dict[str, str | None] = {}
        fingerprints: dict[str, str] = {}
        wanted: set[str] = set()
        for channel in cfg["channels"]:
            key, value = secret_key(channel), secret_value(channel)
            if not value:                                          # email without authentication: no key at all (a stale one is removed below)
                continue
            wanted.add(key)
            fingerprints[key] = fingerprint(value)
            if secret_data.get(key) != value:
                changes[key] = value
        for key in secret_data:
            if key not in wanted and key.rsplit(".", 1)[-1] in SECRET_FIELDS:
                changes[key] = None                                # a removed channel, or one whose type or email transport changed
        try:
            secret_rv = self.secrets.update(changes) if changes else (row["secret_rv"] if row else None)
        except KubeError as exc:
            log("secret.update_failed", level="error", status=exc.status)
            raise DependencyError("webhook secret unavailable") from None
        public_cfg = {**cfg, "channels": [public_channel(c) for c in cfg["channels"]]}
        try:
            self.store.save_settings(public_cfg, new_revision, expected, secret_rv, fingerprints, by)
        except SettingsConflict:
            raise ValueError(CONFLICT) from None
        return self.public()

    def import_file(self, raw: str, by: str = "import") -> dict[str, Any]:
        """Cycle 16 / rollout step 6: a legacy `notifications.json` (read from a file the user places). The revision is the file's sha1, as in the monolith."""
        cfg = normalise(json.loads(raw), {})
        secret_data, _rv = self._read_secrets()
        return self._store(cfg, secret_data, None, hashlib.sha1(raw.encode()).hexdigest()[:12], None, by)

    # ------------------------------------------------------------------ test
    def _redirect(self, url: str) -> str:
        if self.cfg.test_redirect:
            from .sender import redirect_url
            return redirect_url(url, self.cfg.test_redirect)
        return url

    def _email_brake(self) -> None:
        now = self.clock()
        self._email_tests = [t for t in self._email_tests if now - t < 60]
        if len(self._email_tests) >= EMAIL_TESTS_PER_MINUTE:
            raise ValueError("too many test emails in the last minute; wait a moment")
        self._email_tests.append(now)

    def test(self, data: dict[str, Any]) -> dict[str, Any]:
        data = dict(data)
        test_to = data.pop("test_to", "")                         # email only: send to this one address instead of the destination's lists
        self.apply_timezone()
        row = self.store.get_settings()
        secret_data, _rv = self._read_secrets()
        previous = self._with_secrets(row["cfg"], secret_data)
        channel = normalise_channel(data, {c["id"]: c for c in previous["channels"]})       # D-9 (credential re-entry) is inside
        cfg = {**row["cfg"], "instance_name": row["cfg"].get("instance_name") or self.cfg.default_instance}
        now = self.clock()
        redact(secret_value(channel))
        if channel["type"] == "email":
            return self._test_email(channel, cfg, test_to, now)
        item = {
            "severity": "ok",
            "subject": instance(cfg),
            "title": "Test notification",
            "text": f"“{channel['name']}” is set up correctly. Alarms that match your rules will look like this.",
            "meta": [TYPES[channel["type"]], _when(now)],
            "ts": now,
            "link": f"{cfg['public_url']}/#notifications" if cfg["public_url"] else "",
        }
        url, payload = render(channel, [item], cfg)
        error = ""
        try:
            self.send(self._redirect(url), payload)
        except DeliveryError as exc:
            error = str(exc).replace(channel.get("bot_token") or "\0", "<token>")
        view = {k: v for k, v in channel.items() if k not in SECRET_FIELDS}
        delivery = Delivery(channel_id=channel["id"], channel_name=channel["name"], body=json.dumps(payload), title="Test notification", subject="", count=1,
                            item_keys=[], snapshot={"channel": view, "cfg": {"public_url": cfg["public_url"], "instance_name": cfg["instance_name"]},
                                                    "items": [item]}, created_at=now, idem_key=f"test:{uuid.uuid4().hex}")
        self.store.insert_direct(delivery, "test", "failed" if error else "sent", self.clock(), error or None)
        if error:
            raise ValueError(f"{TYPES[channel['type']]} rejected the test: {error}")
        return {"ok": True}

    def _test_email(self, channel: dict[str, Any], cfg: dict[str, Any], test_to: Any, now: float) -> dict[str, Any]:
        """The monolith's `Notifier.test` for email: one attempt, to the destination's lists or to the single `test_to` address."""
        from .sender import email_kwargs
        if str(test_to or "").strip():
            one = _addresses(test_to, channel["name"])
            if len(one) != 1:
                raise ValueError(f"{channel['name']}: “Send test to” takes one email address")
            channel = {**channel, "to": one, "cc": [], "bcc": []}
        self._email_brake()
        item = {
            "severity": "info",
            "subject": "Example input",
            "title": "Example — not a real alarm",
            "text": "This row shows where an alarm would appear. Nothing is wrong.",
            "meta": ["EXAMPLE", _when(now)],
            "ts": now,
            "link": f"{cfg['public_url']}/#notifications" if cfg["public_url"] else "",
            "code": "EXAMPLE",
            "priority": 3,
        }
        payload = render_email(channel, [item], cfg, test=_email_test_rows(channel))
        error, detail = "", ""
        try:
            detail = str(self.send_email(channel, payload, **email_kwargs(self.cfg)))
        except DeliveryError as exc:
            error = dv.safe_error(_scrub(str(exc), channel))
        detail = _scrub(detail, channel)
        view = {k: v for k, v in channel.items() if k not in SECRET_FIELDS}
        delivery = Delivery(channel_id=channel["id"], channel_name=channel["name"], body=json.dumps(payload), title="Test email", subject="", count=1,
                            item_keys=[], snapshot={"channel": view, "cfg": {"public_url": cfg["public_url"], "instance_name": cfg["instance_name"]},
                                                    "items": [item]}, created_at=now, idem_key=f"test:{uuid.uuid4().hex}")
        note = detail if detail.startswith("partial:") else None
        self.store.insert_direct(delivery, "test", "failed" if error else "sent", self.clock(), error or note)
        if error:
            raise ValueError(f"{TYPES[channel['type']]} rejected the test: {error}")
        return {"ok": True, "detail": detail}

    # ------------------------------------------------------------------ report mails (cycle 22, report-service only)
    def email_destinations(self) -> list[dict[str, Any]]:
        """Email destinations for report schedules: id, name, enabled (never a secret or an address): the monolith's
        `Notifier.email_destinations`."""
        return [{"id": c["id"], "name": c["name"], "enabled": c["enabled"]} for c in self.store.get_settings()["cfg"].get("channels", [])
                if c.get("type") == "email"]

    def report_context(self) -> dict[str, Any]:
        cfg = self.store.get_settings()["cfg"]
        return {"instance_name": cfg.get("instance_name") or self.cfg.default_instance, "public_url": cfg.get("public_url") or "",
                "email_destinations": self.email_destinations()}

    def deliver(self, data: dict[str, Any], sleep: Callable[[float], None] = time.sleep) -> dict[str, Any]:
        """`POST /v1/notifications/deliver` (design 5.3): send one report mail (summary body + attachments rendered by report-service) to
        each destination, the monolith's `Notifier.send_report`: email destinations only, a disabled one is an error, `to` replaces the
        recipients with one test address, the destination's minimum interval is kept (measured from its last sent delivery), and every
        send is logged as a finished delivery of kind `report`. Nothing is rendered here. -> {"results": [{destination, ok, detail|error}]}"""
        import base64
        import binascii
        destinations = data.get("destinations")
        if not isinstance(destinations, list) or not 1 <= len(destinations) <= 20 or not all(isinstance(d, str) for d in destinations):
            raise ValueError("destinations must be a list of 1 to 20 email destination ids")
        subject, text, html = data.get("subject"), data.get("text"), data.get("html")
        if not isinstance(subject, str) or not subject.strip() or not isinstance(text, str) or not isinstance(html, str):
            raise ValueError("subject, text and html are required strings")
        attachments = []
        total = 0
        for a in data.get("attachments") or []:
            if not isinstance(a, dict) or not isinstance(a.get("filename"), str) or not isinstance(a.get("data"), str):
                raise ValueError("attachments: give {filename, mime, data (base64)} objects")
            try:
                raw = base64.b64decode(a["data"], validate=True)
            except (binascii.Error, ValueError):
                raise ValueError(f"attachment {a['filename'][:60]!r} is not valid base64") from None
            total += len(raw)
            attachments.append((a["filename"][:200], str(a.get("mime") or "application/octet-stream")[:100], raw))
        if total > REPORT_ATTACHMENTS_MAX:
            raise ValueError(f"attachments exceed {REPORT_ATTACHMENTS_MAX // (1 << 20)} MB")
        to = str(data.get("to") or "").strip()
        row = self.store.get_settings()
        secret_data, _rv = self._read_secrets()
        full = self._with_secrets(row["cfg"], secret_data)
        by_id = {c["id"]: c for c in full["channels"]}
        payload = {"severity": "info", "count": 1, "subject": subject, "text": text, "html": html, "attachments": attachments,
                   "instance": data.get("instance") or ""}
        from .sender import email_kwargs
        results = []
        for cid in destinations[: 1 if to else None]:
            channel = by_id.get(cid)
            result: dict[str, Any] = {"destination": cid}
            if channel is None or channel.get("type") != "email":
                results.append({**result, "ok": False, "error": "email destination not found"})
                continue
            if not channel.get("enabled"):
                results.append({**result, "ok": False, "error": f"destination \u201c{channel['name']}\u201d is disabled"})
                continue
            if to:
                try:
                    one = _addresses(to, channel["name"])
                except ValueError as exc:
                    results.append({**result, "ok": False, "error": str(exc)})
                    continue
                if len(one) != 1:
                    results.append({**result, "ok": False, "error": "a test send takes one email address"})
                    continue
                channel = {**channel, "to": one, "cc": [], "bcc": []}
            interval = float(channel.get("min_interval_s") or 0)
            last = self.store.last_sent(cid) if interval else None
            wait = interval - (self.clock() - last) if last else 0.0
            if wait > 0:
                sleep(min(wait, REPORT_MAX_WAIT_S))
            error, detail = "", ""
            try:
                detail = _scrub(str(self.send_email(channel, payload, **email_kwargs(self.cfg))), channel)
            except DeliveryError as exc:
                error = dv.safe_error(_scrub(str(exc), channel))
            now = self.clock()
            view = {k: v for k, v in channel.items() if k not in SECRET_FIELDS}
            body = json.dumps({"subject": subject, "attachments": [[f, m, len(b)] for f, m, b in attachments], "to": "test address" if to else ""})
            delivery = Delivery(channel_id=cid, channel_name=channel["name"], body=body, title="Report", subject=subject[:200], count=1, item_keys=[],
                                snapshot={"channel": view, "cfg": {"public_url": row["cfg"].get("public_url", ""),
                                                                   "instance_name": row["cfg"].get("instance_name", "")}, "items": []},
                                created_at=now, idem_key=f"report:{uuid.uuid4().hex}")
            self.store.insert_direct(delivery, "report", "failed" if error else "sent", now, error or (detail if detail.startswith("partial:") else None))
            results.append({**result, "ok": not error, **({"error": error} if error else {"detail": detail})})
        log("report.delivered", destinations=len(results), ok=sum(1 for r in results if r["ok"]), attachments=len(attachments), bytes=total)
        return {"results": results}

    def preview(self, data: dict[str, Any]) -> dict[str, Any]:
        """Render a sample email for the draft destination without sending anything; no secret is needed or returned (monolith `Notifier.preview`)."""
        draft = dict(data.get("channel") or {})
        sample = data.get("sample", "burst")
        if draft.get("type") != "email":
            raise ValueError("preview is available for email destinations")
        if sample not in ("single", "burst"):
            raise ValueError("sample must be single or burst")
        if not draft.get("name"):
            draft["name"] = "Email"
        self.apply_timezone()
        row = self.store.get_settings()
        cfg = {**row["cfg"], "instance_name": row["cfg"].get("instance_name") or self.cfg.default_instance}
        for field in ("password", "client_secret"):                 # nothing is sent, so a missing secret is not an error here
            if not str(draft.get(field) or "").strip():
                draft[field] = "preview-only"
        channel = normalise_channel(draft, {})
        payload = render_email(channel, _sample_items(cfg, sample, self.clock()), cfg)
        message = build_message(channel, payload)
        return {"subject": payload["subject"], "text": payload["text"], "html": payload["html"], "bytes": len(message.as_bytes())}
