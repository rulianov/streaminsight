# share-service

## 2.10.0

- Release 2.10.0: P1/P2/P3 now mean only TR 101 290 indicators and everything else is "Other"; missing indicators are monitored; the alarm list, records, CSV and search cover every stored record in the range.

## 2.9.0

- No change in this service; released together with web-ui 2.9.0.

## 2.8.2

- Product release 2.8.2; no change in this service.

## 2.8.1

- Product release 2.8.1; no change in this service.

## 2.8.0

- Product release 2.8.0; no change in this service.

## 2.7.1

- Incident messages: a channel reported late as down now waits for its incident instead of being reported on its own, and a "down" that was sent is always followed by its "restored".
- A channel cannot be linked to itself; releasing an incident is said in the update; the webhook refusal names the mail ports.

## 2.7.0
- No changes of its own; released with the product version.

## 2.6.0
- No changes of its own; released with the product version.

## 2.5.0
- New: read-only page for chosen channels on its own port, with expiring links. Not installed by default.

## 2.4.0

- First version (release 2.5.0): the read-only page and `/api/shares`. Not installed by default.
- Security review fixes: bounded request headers, limits by client with a trusted-proxy setting, a deleted channel stays off
  old links (needs health-service of this release: `instance` in the status), `Origin` check on changes to shares.
