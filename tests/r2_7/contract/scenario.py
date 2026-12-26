"""The scenario behind tests/r2_7/fixtures/{incidents,incident_messages}.json: the examples are what incidents.py really returns.

`python -m tests.r2_7.contract.scenario` (PYTHONPATH=src) writes the two files again after a deliberate change of the contract.
"""
from __future__ import annotations

import json
from pathlib import Path

from streamscope import incidents

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures"
T = 1800000000.0
LINKS = {"ch-1": [{"stream_id": "ch-2", "relation": "backup"}]}


def item(cid: str, state: str, since: float | None, causes: list[str] | None = None, **extra: object) -> dict:
    return {"id": cid, "name": f"Channel {cid[-1]}", "status": "running", "url": f"udp://239.0.0.{cid[-1]}:5000",
            "interface": "eth1", "channel": {"state": state, "since": since, "causes": causes or []}, **extra}


def build() -> dict[str, dict]:
    down = [item("ch-1", "down", T, ["NO_SIGNAL"]), item("ch-3", "down", T + 2, ["NO_SIGNAL"])]
    other = item("ch-2", "ok", None)
    (first,), _ = incidents.step([], incidents.channels_from_status([*down, other]), LINKS, T + 12)
    first["id"] = 142                                   # the store gives the number
    opened, sent = incidents.message(first, None, T + 20)

    owned = incidents.own(first, {"name": "Alex"}, T + 60)
    noted = incidents.add_note(owned, {"name": "Alex", "text": "Switch port is down.\nNetwork team informed."}, T + 90)
    released = incidents.own(noted, {"name": ""}, T + 95)
    updated, sent = incidents.message(noted, sent, T + 100)

    back = [item(c, "ok", None) for c in ("ch-1", "ch-2", "ch-3")]
    (recovering,), _ = incidents.step([noted], incidents.channels_from_status(back), LINKS, T + 200)
    (closed,), _ = incidents.step([recovering], incidents.channels_from_status(back), LINKS, T + 500)
    cleared, sent = incidents.message(closed, sent, T + 505)

    states = {c["id"]: c for c in incidents.channels_from_status([*down, other])}
    path = "/api/incidents"
    api = {
        "note": "API contract of /api/incidents (2.7.0). Names are invented. GET also answers under /v1/incidents on Kubernetes.",
        "list": {"request": {"method": "GET", "path": path + "?state=open&limit=50"}, "status": 200,
                 "response": incidents.list_body([noted], 1)},
        "detail": {"request": {"method": "GET", "path": path + "/142"}, "status": 200,
                   "response": incidents.detail(noted, LINKS, states)},
        "own": {"request": {"method": "POST", "path": path + "/142/own", "content_type": "application/json", "body": {"name": "Alex"}},
                "status": 200, "response": incidents.detail(owned, LINKS, states)},
        "release": {"request": {"method": "POST", "path": path + "/142/own", "content_type": "application/json", "body": {"name": ""}},
                    "status": 200, "response": incidents.detail(released, LINKS, states)},
        "note_add": {"request": {"method": "POST", "path": path + "/142/notes", "content_type": "application/json",
                                 "body": {"name": "Alex", "text": "Switch port is down.\nNetwork team informed."}},
                     "status": 201, "response": incidents.detail(noted, LINKS, states)},
        "closed": {"request": {"method": "GET", "path": path + "?state=closed"}, "status": 200,
                   "response": incidents.list_body([closed], 0)},
        "errors": {"unknown_id": {"status": 404, "response": {"error": "unknown incident"}},
                   "own_closed": {"status": 409, "response": {"error": "the incident is closed"}},
                   "bad_body": {"status": 400, "response": {"error": "send an object with: name"}}},
    }
    messages = {
        "note": "What a destination gets for one incident; `id` is the same on every retry. `sent` is the memory of incidents.message.",
        "settings": {
            "note": "Which notification rules and webhooks get incident messages (package 7C). Its own document; empty by default.",
            "get": {"request": {"method": "GET", "path": "/api/incident-messages"}, "status": 200,
                    "response": {"v": 1, "rules": [], "webhooks": []}},
            "put": {"request": {"method": "PUT", "path": "/api/incident-messages", "content_type": "application/json",
                                "body": {"rules": ["rule-1"], "webhooks": ["wh1a2b3c4d"]}},
                    "status": 200, "response": {"v": 1, "rules": ["rule-1"], "webhooks": ["wh1a2b3c4d"]}}},
        "opened": opened, "updated": updated, "cleared": cleared, "sent_after_cleared": sent,
    }
    return {"incidents": api, "incident_messages": messages}


if __name__ == "__main__":
    for name, body in build().items():
        (FIXTURES / f"{name}.json").write_text(json.dumps(body, indent=2) + "\n")
