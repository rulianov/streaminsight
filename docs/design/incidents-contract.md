# 2.7.0 contract: incidents, ad marker supervision, linked inputs

Package 70 of [product-implementation-plan.md](product-implementation-plan.md) 4.5. The examples in `tests/r2_7/fixtures/` are the API and
data contract; `incidents.json` and `incident_messages.json` are generated from the code (`python -m tests.r2_7.contract.scenario`).

| Fixture | Content |
|---|---|
| `incidents.json` | list, detail, "I am on it", release, note, closed, errors |
| `incident_messages.json` | payload "opened", "updated", "cleared"; which destinations get them |
| `channel_links_markers.json` | settings `links` and `markers`, `/api/channel-links`, `/api/channel-markers` |
| `scte35_watch.json` | `/api/scte35/watch` |

## Done in package 70

- `incidents.py`: grouping, lifecycle, actions, views, link verdicts, messages. Pure; the other packages call it and do not repeat its rules.
- `channel_settings.py` and source-registry: `links`, `markers`, `GET /api/channel-links`, `GET /api/channel-markers`, both forms.
- Empty route modules, already in `api_ext.MODULES`: `incident_api.py` (7A), `scte35_watch.py` (7B), `incident_messages.py` (7C). Nobody has
  to edit that list. A route module answers `True` or returns `False` without reading the body.

Choices that go beyond the plan text:

- Linked channels failing within 60 s also join one incident.
- UDP/RTP inputs without an interface count as sharing the default interface. SRT/RIST inputs without one do not.
- "Sender" is the host an SRT/RIST caller connects to, or the source of a source-specific multicast. Else unknown.
- Planned maintenance opens no incident and adds no channel to one. A mute affects messages only.
- A deleted or switched-off channel does not hold an incident open. A channel without current data does.
- "All OK for 5 min": a short good stretch of a flapping channel does not count.

## Package 7A: store, writer, API (`services/alarm-service/`, `store.py`, `api_ext.py`, `app.py`, `incident_api.py`)

Tables `incidents`, `incident_channels`, `incident_notes` (new tables only). One incident document has the fields of `detail` in the fixture
without `title`, `note_count` and `links`.

Store, the same in SQLite (`store.py`) and PostgreSQL:

```python
open_incidents() -> list[dict]                 # full documents
save_step(incident) -> dict                    # insert when id is None (store numbers it); else write all but owner and notes
get_incident(id: int) -> dict | None
list_incidents(state: str, limit: int) -> list[dict]     # open first, newest first; "note_count" or "notes"
open_incident_count() -> int
change_incident(id: int, change: Callable[[dict], dict]) -> dict | None    # read, change, write under a row lock
```

The store sets `revision` to the stored value plus 1 on every write: the writer and a user may change one incident at the same time.
Closed incidents are removed after 90 days.

Writer, every 5 s:

```python
changed, pending = incidents.step(store.open_incidents(), incidents.channels_from_status(status["streams"]), links, time.time(), pending)
for incident in changed:
    store.save_step(incident)
```

- Docker: a thread started by `app.py`; `status` is `MonitorManager.status(lite=True)`; `links = {sid: cs.links_of(doc) for sid, doc in
  cs.SqliteSettings(manager).all().items()}`. In the same `main()`, call `scte35_watch.start(manager)` once (7B).
- Kubernetes: `status` from health-service `/api/status`, links from source-registry `/api/channel-links`
  (`{"links":[{stream_id, other, relation}]}` becomes `{stream_id: [{"stream_id": other, "relation"}]}`). **Skip the look when either call fails**:
  a missing channel counts as deleted.
- One writer: alarm-service has no lease today. A PostgreSQL advisory lock held in the transaction of the step is enough.
- The health-service NetworkPolicy admits only labelled clients (`networkPolicy.clientLabel`): the writer pod needs that label.

API: `incident_api.serve(handler, store, context, method, path, query) -> bool`, called by `incident_api.handle` and by the alarm-service
handler; `context() -> (links, states)` with `states = {c["id"]: c for c in incidents.channels_from_status(...)}`.

| Route | Calls | Answers |
|---|---|---|
| `GET /api/incidents?state=&limit=` | `incidents.list_query(query)`, `incidents.list_body(rows, open_count)` | 200, 400 |
| `GET /api/incidents/{id}` | `incidents.detail(incident, links, states)` | 200, 404 |
| `POST /api/incidents/{id}/own` `{"name"}` | `incidents.own(incident, body, now)` | 200 detail, 400, 404, 409 (`incidents.Closed`) |
| `POST /api/incidents/{id}/notes` `{"text","name"?}` | `incidents.add_note(incident, body, now)` | 201 detail, 400, 404 |

POST needs `Content-Type: application/json` and a small body, as in `mutes.serve`. `api_ext` turns `ValueError` into 400 but does not know
`Closed`. `deploy/alarm-service/` adds `/api/incidents` and `/v1/incidents` to its HTTPRoute.

## Package 7B: ad marker supervision (`scte35_watch.py`, `services/scte35-service/`)

- Settings: `channel_settings.markers_of(doc)` -> `{"v":1,"no_marker_h","no_return_s","overrun_s"}` or None. Docker:
  `channel_settings.SqliteSettings(manager).all()`. Kubernetes: source-registry `/api/channel-markers`. Off unless set.
- Codes, all priority 2 and class `technical` (they never change the channel status): `SCTE35_MISSING` (no marker for `no_marker_h`,
  counted from the later of the last marker and the start of watching; not while the channel is down), `SCTE35_NO_RETURN` (a break still
  open after `no_return_s`), `SCTE35_BREAK_LONG` (longer than announced by `overrun_s`).
- A break is opened and closed only by `splice_insert` (`out_of_network` true / false) or by an advertisement or placement segmentation
  type (0x22, 0x30-0x3B, 0x44, 0x46 and the matching ends), never by a program, chapter or network one. Every `splice_insert` and
  `time_signal` with a good CRC counts as "a marker arrived". The announced length is `duration_s` of `psi.scte35_brief` (of that
  segmentation for `time_signal`). With `auto_return` it ends by itself after that length.
- Docker: `scte35_watch.start(manager)` (7A calls it) reads `manager.store.scte35_list` and raises `manager.store.alarm(sid, 2, code, text)`.
  Kubernetes: scte35-service publishes the alarm events of `services/alarm-service/api/events/`. One alarm per occurrence.
- `GET /api/scte35/watch` (`scte35_watch.handle`, scte35-service): `scte35_watch.json`. The existing route prefix `/api/scte35` covers it.
- State must survive a restart without raising an alarm twice.

## Package 7C: messages (`notify.py`, `webhooks.py`, `services/notification-service/`, `deploy/notification-service/`, `incident_messages.py`)

```python
payload, sent = incidents.message(incident, sent, now, silent=muted_or_planned_ids, only=channel_ids_of_the_rule_or_None)
```

- Call it for every open incident and every recently closed one, per destination; keep `sent` (JSON) until `sent["done"]`. It applies the
  5 s hold before "opened" and the 30 s between updates. `payload["id"]` stays the same on retries.
- Incidents: Docker `manager.store.list_incidents("all", 200)`; Kubernetes `GET /api/incidents?state=all&limit=200` of alarm-service
  (needs a NetworkPolicy egress rule). A failed read sends nothing and changes no memory.
- Off by default: `GET/PUT /api/incident-messages` `{"v":1,"rules":[rule id],"webhooks":[webhook id]}`, served by `incident_messages.py`
  (`serve`, as the other modules) from **its own** file or table: never in the notification settings (2.1.0 must still start). Add the
  path to the notification-service HTTPRoute.
- A destination with incident messages on gets no separate Down/restored message for a channel of an incident. A webhook sends the payload
  as it is, signed as today (`type: "incident"` tells it from a status message).
- Add the three `SCTE35_*` codes to `notify.ALARMS` **and** their entries to `static/ui/alarm-catalog.json` (a test requires both; this one
  file in `static/` is 7C's).

## Package 7D: page (`static/*` except `alarm-catalog.json`)

- Incidents page: `GET /api/incidents` (badge: `open`), detail, own, notes. Show `owner.name` as "entered name", `related` as
  "possibly related". Keep the existing buttons: mute (`/api/mutes`) and evidence (`/api/evidence`) per channel.
- Linked inputs: edit `links` in `GET/PUT /api/channel-settings/{id}` (send `revision`; one side only holds a link). Show the verdicts of
  `detail.links`; on cards, `/api/channel-links` with the states of `/api/status` and the same table as `incidents.compare_links`.
- Ad markers: edit `markers` (null per check = off), show `/api/scte35/watch`.
- Incident messages: the switch per rule and webhook (`/api/incident-messages`).

## Upgrade order and rollback

source-registry, alarm-service, health-service (unchanged), scte35-service, notification-service, web-ui. 2.6.0 ignores the new tables, the
new settings keys and the new files. A 2.6.0 source-registry keeps stored `links` and `markers` but refuses a request that sends `markers`.
