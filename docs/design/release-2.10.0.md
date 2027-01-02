# Release 2.10.0: alarms as ETSI TR 101 290 defines them

Status: design, not implemented. Base: 2.9.0. Line numbers refer to it. The page layout of [release-2.9.0.md](release-2.9.0.md) stays.

**In one sentence:** P1, P2 and P3 mean the TR 101 290 tables and nothing else, every other alarm is "Other", and no alarm can drop out of
a list because there are too many of them.

Sources, read for this design:

- **[TR]** ETSI TR 101 290 V1.4.1 (2020-06), [PDF](https://www.etsi.org/deliver/etsi_tr/101200_101299/101290/01.04.01_60/tr_101290v010401p.pdf).
  Clauses 5.2.1 (table 5.0a), 5.2.2 (5.0b), 5.2.3 (5.0c). The newest edition the web search found.
- **[SI]** ETSI TS 101 211 V1.13.1 (2021-05), [PDF](https://www.etsi.org/deliver/etsi_ts/101200_101299/101211/01.13.01_60/ts_101211v011301p.pdf).
  Clause 4.4, repetition rates of the DVB tables.

The limits below rest on these two documents. ISO/IEC 13818-1 was not available; where it matters, the text says so.

## 1. What is wrong today

Measured with read-only requests on the cluster, 30 days, 703,000 records.

1. **P1/P2/P3 is an urgency, not the standard.** `notify.ALARMS` and the calls in `monitor.py` give `NO_SIGNAL`, `PACKET_LOSS`, `SILENT_AUDIO` and
   others priority 1. Every badge prints that number as "P1". The 13 TR codes already have the right number, so only the others are mislabelled.
2. **"CC" is not findable by eye.** `CC_ERROR` is detected (6350 records), but shown as "Packets missing or out of order". The code is only a tooltip.
   Searching "CC" works by accident and also finds "PCR a**cc**uracy", because the search looks for any substring.
3. **The list is cut, viewer alarms first.** `/api/alarms/episodes` has 21,144 alarms and returns 2000, all of class "viewer". At the server maximum
   of 5000 there is still not one technical alarm. So 8264 technical alarms, most of P2 and P3, are not listed.
4. **The search covers only what was loaded.** For a cut answer, the page asks again with types and PID, but the text is applied to the first 2000.
5. **Records and CSV are cut too.** They hold the newest 2000 records. For the last two days 1839 of these are one alarm, `PCR_REPETITION_ERROR`
   on channel `la`; older records are missing from the CSV without a word.
6. **14 of the 27 current indicators are not monitored live** and nothing says so (section 2).
7. **Found on the way:**
   - **False CRC errors on DVB streams.** `analyzer._section` checks a CRC on every section except SCTE-35. TDT, RST and ST have none. Fed with three valid
     TDT sections, the analyzer reports three `CRC_error`.
   - **The PCR limit is outdated.** We call 40 ms "TR 101 290 strict DVB". [TR] table 5.0b note 2 says the 40 ms limit was removed; it is 100 ms.
     All channels on the cluster use 40 ms: 42,000 "P2" records, most of which are likely no TR error.
   - **PAT, PMT and SDT checks need a PCR.** `_check_repetition` runs only when a main PCR arrives. (Channel status is not affected; it counts sections itself.)
   - **Reports show 0 exact errors for 1.6, 2.4 and 3.4** on Docker: these are raised outside the counters that `tr101290_minute` stores.
   - **The input test suggests the DVB profile for any stream with an SDT** (`input_test.py:220`). Most IP encoders send an SDT and no other DVB table.

Checked, not a cause: the lanes of the Alarms page. They use `/api/alarms/spans`, which merges and never cuts; all types are there. The "Show all N" limit
of 12 lanes exists only on Overview (`timeline.js:1209`).

## 2. The TR 101 290 table

The standard has 34 rows. Seven are old versions that it keeps for existing equipment and replaces (1.3, 1.5, 2.3, 3.1, 3.4, 3.5, 3.6). That leaves
**27 current indicators**. We show those, and a search for an old number finds its replacement. 1.3.a and 1.5.a are shown as "1.3" and "1.5".

"Now" = 2.9.0, "New" = this release. "File" = analysis of a recording.

### Priority 1, [TR] 5.2.1

| No. | Indicator | Condition in the standard | Code | Live now | File now | New, and how we differ |
|---|---|---|---|---|---|---|
| 1.1 | TS_sync_loss | Sync lost: two or more wrong sync bytes in a row; regained after five good ones (proposed values) | `TS_SYNC_LOSS` | Yes, but for every single wrong byte | Same | As in the standard. SRT and RIST: a loss of framing counts |
| 1.2 | Sync_byte_error | A sync byte is not 0x47 | `SYNC_BYTE_ERROR` | Only inside 1.1 | Same | **New**, own code. Not raised in a second with 1.1 |
| 1.3 | PAT_error_2 | No PAT section for 0.5 s; other table on PID 0; PID 0 scrambled | `PAT_ERROR` | Yes | Yes | Also works without a PCR |
| 1.4 | Continuity_count_error | Wrong order, lost packet, a packet more than twice | `CC_ERROR` | Yes | Yes | No change. Null packets and a signalled discontinuity are not checked |
| 1.5 | PMT_error_2 | No PMT section for 0.5 s on each PMT PID; scrambled | `PMT_ERROR` | Yes, per program | Yes | Also works without a PCR |
| 1.6 | PID_error | A referenced PID is absent for a period the user sets; at most 5 s for video and audio | `PID_ERROR` | Yes, 1 s, video and audio only | Only a PID that never appears | File: also gaps, same limit as live |

### Priority 2, [TR] 5.2.2

| No. | Indicator | Condition in the standard | Code | Live now | File now | New, and how we differ |
|---|---|---|---|---|---|---|
| 2.1 | Transport_error | transport_error_indicator is 1 | `TRANSPORT_ERROR` | Yes | Yes | No change |
| 2.2 | CRC_error | Wrong CRC in CAT, PAT, PMT, NIT, EIT, BAT, SDT, TOT | `CRC_ERROR` | Yes, and too much | Same | TDT, RST, ST no longer checked. SCTE-35 and ATSC tables become "Other": `TABLE_CRC_ERROR` |
| 2.3a | PCR_repetition_error | More than 100 ms between two PCRs | `PCR_REPETITION_ERROR` | At 40 or 100 ms | Same | Always 100 ms. 40 to 100 ms becomes "Other": `PCR_INTERVAL_40MS`, if the channel's limit is 40 |
| 2.3b | PCR_discontinuity_indicator_error | PCR step outside 0 to 100 ms, not signalled | `PCR_DISCONTINUITY_ERROR` | Yes | Yes | No change |
| 2.4 | PCR_accuracy_error | Worse than ±500 ns; constant-bitrate streams only | `PCR_ACCURACY` | Yes: UDP/RTP, with null packets, if switched on | In the timing table only | Added to the file table |
| 2.5 | PTS_error | No PTS for more than 700 ms; not for still pictures | `PTS_ERROR` | Yes, video and audio | Yes | No change. Still pictures are not recognised |
| 2.6 | CAT_error | Scrambled packets but no CAT; other table on PID 1 | `CAT_ERROR` | No | No | **New.** No CAT for 5 s while scrambled packets arrive (our value, the standard has none) |

### Priority 3, [TR] 5.2.3

| No. | Indicator | Condition in the standard | Code | Live now | File now | New, and how we differ |
|---|---|---|---|---|---|---|
| 3.1a | NIT_actual_error | No NIT for 10 s; other table on PID 16; two within 25 ms | `NIT_ACTUAL_ERROR` | No | No | **New**, DVB |
| 3.1b | NIT_other_error | Same section again after more than 10 s | `NIT_OTHER_ERROR` | No | No | **New**, DVB, only if present |
| 3.2 | SI_repetition_error | SI tables outside their repetition limits | `SI_REPETITION_ERROR` | No | No | **New**, DVB. Limits below. In addition to the table's own indicator, as the standard says |
| 3.3 | Buffer_error | Overflow or underflow of the buffers of the reference decoder | `BUFFER_ERROR` | No | Partly | **Partly**: only data that arrives after its decoding time. No overflow check |
| 3.4 | Unreferenced_PID | PID in no PMT or CAT for 0.5 s | `UNREFERENCED_PID` | Yes, after 2 s | Yes | PIDs listed in CAT, CA descriptors and the ATSC MGT count as referenced. Limit stays 2 s, against false alarms at a PMT change |
| 3.5a | SDT_actual_error | No SDT for 2 s; other table on PID 17; two within 25 ms | `SDT_ERROR` | Only absence | Same | All three conditions. The code keeps its name |
| 3.5b | SDT_other_error | Same section again after more than 10 s | `SDT_OTHER_ERROR` | No | No | **New**, DVB, only if present |
| 3.6a | EIT_actual_error | No present or no following section for 2 s; other table on PID 18; two within 25 ms | `EIT_ACTUAL_ERROR` | No | No | **New**, DVB |
| 3.6b | EIT_other_error | Present or following of other streams after more than 10 s | `EIT_OTHER_ERROR` | No | No | **New**, DVB, only if present |
| 3.6c | EIT_PF_error | Only one of present and following exists | `EIT_PF_ERROR` | No | No | **New**, DVB |
| 3.7 | RST_error | Other table on PID 19; two within 25 ms | `RST_ERROR` | No | No | **New**, DVB, only if present |
| 3.8 | TDT_error | No TDT for 30 s; other table on PID 20; two within 25 ms | `TDT_ERROR` | No | No | **New**, DVB |
| 3.9 | Empty_buffer_error | Transport buffer not empty once per second | none | No | No | **Not monitored** |
| 3.10 | Data_delay_error | Data stays in the decoder for more than 1 s (still pictures 60 s) | `DATA_DELAY_ERROR` | No | Partly | **Estimate**: decoding time minus arrival. 10 s instead of 1 s for H.264, HEVC and VVC, like our file analysis today (not re-checked against ISO/IEC 13818-1) |

**Result:** live today 13, after this release 24, two more in part (3.3, 3.10), one not at all (3.9).

**Why not the buffer model.** 3.9 and the rest of 3.3 need a simulation of every decoder buffer, for every packet of every PID, with leak rates that depend on
codec profile and level. In the Python receiver that is a large cost per packet. It could be added to file analysis later.

**Limits for 3.2,** from [SI] 4.4.1 (satellite and cable): NIT and BAT 10 s, SDT actual 2 s, SDT other 10 s, EIT present/following actual 2 s, other 10 s,
TDT and TOT 30 s. EIT schedule is not checked: the standard calls those times a recommendation that may be exceeded. Terrestrial allows 20 s for EIT
other (4.4.2); we use 20 s for it in 3.2 and 10 s ("or higher") in 3.6b.

### DVB tables and other streams

NIT, SDT, EIT, RST and TDT are DVB tables. ATSC streams do not carry them.

- Profile "atsc" (default, all channels on the cluster): absence of a DVB table is no error. An SDT that was there and stops is one, as today.
- Profile "dvb": a missing SDT is an error, as today. A missing NIT, EIT or TDT is one **once the receiver has seen any of these three tables**. Otherwise the
  stream is treated as coming from an encoder, not from a DVB multiplexer. Without this rule every channel added with the suggestion of the input test would
  have three permanent alarms. This is a deviation from the standard; see decision 3.
- The "within 25 ms" conditions are checked only in the "dvb" profile. They are measured on the stream's clock, so network jitter plays no part.
- The input test suggests "dvb" only if it sees a NIT, EIT or TDT.

### How the page shows what is not monitored

The Type menu lists all 27 numbers under P1, P2 and P3, then the other alarms. Each has a count, or a reason in grey:

| State | Text |
|---|---|
| Checked, no alarm | 0 |
| DVB table, channel does not use it | "Not in this stream" |
| 2.4 on a variable-bitrate or SRT/RIST channel | "Needs a constant-bitrate UDP/RTP stream" |
| 3.3, 3.10 | Count, and "Checked in part" |
| 3.9 | "Not monitored: needs a decoder buffer simulation" |
| Older receiver | "Needs receiver 2.10" |

## 3. P1, P2, P3 and Other

### One table, by code, when reading

`alarm-catalog.json` gets a new top-level part. The page, the Docker application and all services already read this file.

```json
"tr101290": {
  "edition": "ETSI TR 101 290 V1.4.1 (2020-06)",
  "indicators": [
    {"no": "1.4", "priority": 1, "indicator": "Continuity_count_error", "name": "Continuity count error",
     "code": "CC_ERROR", "live": "yes", "file": "yes", "dvb": false, "old": [], "note": ""}
  ]
}
```

New module `src/streamscope/tr101290.py`, pure: `indicator(code)`, `group(code)` -> `"P1"|"P2"|"P3"|"other"`, `codes(group)`, `title(code)`. In the page:
`ui/tr101290.js` with the same functions and `badge(code)`. An unknown code is "other". `reporting/compute.py TR101290_CODES` is derived from it, so there is one table.

- **Stored records do not change.** The group comes from the code, so 30 days of history are right at once and rollback works.
- **The stored number stays and is called urgency:** 1 critical, 2 warning, 3 information. These are the words messages already use (`PRIORITY_SEVERITY`).
- API: every alarm row keeps `priority` (urgency, as stored) and gets `group` and `tr` ("1.4" or null). Nothing is removed or redefined.

What history cannot show: before 2.10, `TS_SYNC_LOSS` contains single wrong bytes, `PCR_REPETITION_ERROR` contains gaps of 40 to 100 ms and `CRC_ERROR` contains
SCTE-35. These records stay as they are and leave with the retention time (30 days on the cluster).

### Where the label changes

Every place asks `badge(code)` or `group(code)`. None prints `P` and a number from a record.

| Place | File |
|---|---|
| Filter, list, Records, CSV, statistics, comparison | `app.js:1889, 2188, 2242, 2293`, `ui/alarm-list.js`, `ui/alarm-filter.js`, `index.html:1022` |
| Lanes, pointer card, alarm details | `timeline.js:278, 291, 1184, 1443, 1736` |
| Overview, channel details | `app.js:600` ("active P1 alarms" becomes "critical alarms"), `:624, 1084, 1144` |
| TS Analyzer: findings, TR table, timing, PES | `app.js:3748, 3850-3918, 4014, 4488-4706`. Timing codes: `PCR_REPETITION` 2.3a, `PCR_DISCONTINUITY` 2.3b, `PCR_ACCURACY` 2.4, `PTS_REPETITION` 2.5, `BUFFER_UNDERFLOW` 3.3, `BUFFER_OVERFLOW_RISK` 3.10, all others Other |
| Reports | `compute.py _alarms, _tr101290`, `output.py:83, 150-166`: P1 / P2 / P3 / Other. The TR section lists all 27, with "not monitored" |
| Messages: Teams, Slack, Telegram, email, webhook | `notify.py:791, 1733`, `engine.py:237` |
| Evidence page, alarm spreadsheet | `evidence.py:248`, `alarm_service/report.py` |
| Help and guides | `ui/help.js`, `notifications-guide.html`, `reports-guide.html`, `docs/user-guide.md` |

`rpt_codes_15m` and `alarm_counts_15m` store code and number, so old report periods are regrouped by code when a report is made. Finished reports stay as they are.
The columns `alarms_p1..p3` of the report rows keep the urgency; no output reads them.

### What keeps working, and what changes

| Logic | Depends on | Effect |
|---|---|---|
| Channel status, outages, availability, incidents | Per-second flags and codes, never the priority | None. `sync_errors` keeps its present meaning |
| Viewer-alarm metrics for Prometheus | Catalogue class | `SYNC_BYTE_ERROR` is class "viewer", so the total stays |
| **Notification rules** with "P1" | Stored number | **Same alarms as today.** Settings are not touched. The form says "Critical / Warning / Information" with the sentence "Critical includes No signal, Packets lost, Black picture and the TR 101 290 P1 alarms" |
| Automatic recording "up to P2" | Stored number | Same. The form says "urgency up to" |
| Rules or recordings that name one type | Code | Same, through aliases (below) |

**Aliases.** Three codes split off an old one. A rule or recording that names the old code also matches the new one:
`SYNC_BYTE_ERROR` -> `TS_SYNC_LOSS`, `PCR_INTERVAL_40MS` -> `PCR_REPETITION_ERROR`, `TABLE_CRC_ERROR` -> `CRC_ERROR`. They are stored with the urgency of the old code.
So nothing that sends a message today stops sending one.

**New checks are quiet.** The other new codes (2.6, 3.1 to 3.3, 3.5b to 3.8, 3.10) send a message or start a recording only if the rule names them. An upgrade must not
start a flood. Precedent: the content checks of 2.4.0. The rule form marks them "only if ticked".

Message meta line, before and after:

```
P1 · CC_ERROR · PID 101 (0x0065)   ->  TR 101 290 P1 · 1.4 Continuity count error · CC_ERROR · PID 101 (0x0065)
P1 · NO_SIGNAL                     ->  Other alarm · NO_SIGNAL
```

Colour and severity word of the message do not change.

### On the Alarms page

- Filter buttons: **P1, P2, P3, Other**, each with its count. Same behaviour as today. Tooltips: "TR 101 290 priority 1: needed to decode the stream" and so on.
- The list has four sections: **Priority 1, Priority 2, Priority 3, Other alarms**. In a section: still going, urgency, newest, as today. A row that viewers may notice has the
  tag "viewers may notice"; this replaces the old sections.
- Badge of Other: neutral, filled when the urgency is critical, outlined otherwise, always with the word. Lanes use the same order and colours.
- Saved filters: `severities` keeps 1 to 3, a new field `other` is added. Version 2.9 ignores it.
- Overview keeps its 12 lanes. The button says what is hidden: "Show all 18 (6 more: 2 P2, 4 Other)".

## 4. Names and search

A TR alarm is always shown with number and standard name first, the plain name second, in lanes as far as there is space:

```
[P1] 1.4 Continuity count error
     Packets missing or out of order
[Other] No signal
```

**What the search finds.** Every word must match. A word matches at the **start** of a word, not inside one, so "CC" finds 1.4 and not "accuracy".

| Word matches | Example for `CC_ERROR` |
|---|---|
| Number, also the old one; only whole numbers, so "3.1" is not "3.10" | `1.4` |
| Standard name, plain name, code | `continuity`, `packets missing`, `CC_ERROR` |
| Extra words in the catalogue (`search`) | `cc`, `counter`, `discontinuity` |
| Group | `p1`, `other` |
| PID (decimal, hex), channel name or id | `101`, `0x65`, `news` |
| Text of **any** stored message, from 3 characters | `AC-3` |

The same rules exist in Python and JavaScript. One file of test cases, `tests/r2_10/fixtures/search.json`, is run by both.

## 5. Nothing can vanish

### The list: all alarms, in a compact form

`GET /api/alarms/episodes?format=columns` (same filters, no limit):

```json
{"v": 2, "since": 0, "until": 0, "joined_s": 0,
 "totals": {"viewer": 0, "technical": 0, "monitor": 0, "records": 0, "by_code": [["CC_ERROR", 1243, 6350]]},
 "streams": ["la"], "codes": ["CC_ERROR"],
 "columns": ["stream", "code", "pid", "start", "end", "records", "alarms"],
 "rows": [[0, 0, 101, 120.5, 132.5, 3, 1]]}
```

- `start` and `end` are seconds after `since`; `start` can be negative; `end` null means still going.
- About 35 bytes per alarm. The 21,144 alarms of the cluster are below 1 MB, and much less with the gzip the server already uses.
- **Above 50,000 rows nothing is dropped.** Neighbouring alarms of the same channel, type and PID are joined across growing pauses, as `/api/alarms/spans` does, until the answer fits.
  `alarms` counts what was joined, so numbers stay right. Every channel, type and PID keeps at least one row. The page then says "Short pauses between alarms are joined".
- The last message is not in the answer. It is loaded when an alarm is opened, as its other messages are today.
- The present format stays as it is for other users. The page uses it if the server does not know `format`.

Filtering stays in the page and instant; `loadNarrow` and the "first 2000" texts are removed. The cost on the server is that of today's request (4.8 s for 30 days on
the cluster, almost all of it in reading the records).

### Messages, Records and CSV: filtered by the server

New module `src/streamscope/alarm_search.py` in `api_ext.MODULES`. alarm-service calls the same functions over its own store. The gateway already sends all of `/api/alarms/` there.

| Route | Answer |
|---|---|
| `GET /api/alarms/matches?q=` | For every word: the periods per channel, type and PID with a matching message (`SPAN_SQL` over the matching records). The page marks the alarms that overlap |
| `GET /api/alarms/records?q=&limit=500&before=<ts>,<id>` | Records, newest first, `next` and `total`. "Show more" loads the next page |
| `GET /api/alarms/export.csv?q=` | **All** matching records as a download |

Filters of all three: `since`, `until`, `stream_ids`, `groups` (P1, P2, P3, other), `codes`, `exclude_codes`, `pid` (number or `none`). Unlike in the older routes they all
apply together. The server knows names and numbers from the catalogue; for channel names the page sends which channel ids a word matches (`q_streams=0:ch-a,ch-b`).

- With a search in messages, Records shows the matching records only. In 2.9.0 it showed all records of a matching alarm.
- CSV is read in pages of 5000 with a short database query each, and streamed. The header `X-Total-Count` has the number of records, and the button shows it: "CSV (703,478 records)".
- CSV columns: the present ones in the same order. `priority` now contains P1, P2, P3 or Other. New at the end: `tr_number`, `tr_name`, `urgency`.
- Search text goes to SQL only as a parameter; `%`, `_` and regular-expression signs are escaped.

Database: no change in Docker and Kubernetes. No new index: every query has a time range, and the message search reads only that range.

## 6. Detection in the receiver

`src/streamscope/si_monitor.py`, new, used by `TsAnalyzer` live and for files. It gets every complete section of PIDs 1, 16 to 20, and once per second of stream time `tick(now)`.

- State per (PID, table_id, extension, section number): last time. At most 2000 entries; beyond that, new EIT schedule entries are ignored first.
- Section CRC only for tables that have one: not 0x70, 0x71, 0x72. TOT (0x73) has one.
- CAT: PIDs of its CA descriptors count as referenced, as do those in the PMT (`psi.py:135` already reads `ca_pid`) and in the ATSC MGT (new small parser).
- Clock: the analysis clock. Without a main PCR for 1 s, a live input uses arrival time. Nothing is judged across a reconnect, a receiver start or a gap in the whole stream.
- Sync: the good path of `feed_packet` does not change. Only a wrong byte starts the two-wrong / five-good counting.
- 3.3 and 3.10 use the values `_lead_check` computes today; `monitor.py` turns their growth in `timing_issue_counts` into alarms. Only programs with the main PCR PID are checked; the texts say so.
- `monitor.py`: 1.6, 2.4 and 3.4 also count into `minute_tr101290`, one per PID and second.
- Status gets an additive field `tr101290`: `{"v": 1, "states": {"3.1a": "not_in_stream", ...}}` for the texts in section 2.
- Not followed: "if 1.1 is active, all others are invalid". Other alarms still appear during a sync loss, because counters feed the status and must not change.

**Noise.** An alarm is stored at most every 10 s per type and PID, as today. New checks wait for two bad results in a row, except a wrong table on a PID. "Within 25 ms" is stored at most
once a minute per table, because some multiplexers always do it. None of the new checks affects channel status; they are class "technical", apart from `SYNC_BYTE_ERROR`.

**CPU.** Table packets are a very small part of a stream, and packets of video and audio take the same path as before. Gate: not more than 3 % extra receiver CPU on a 20 Mb/s stream with full DVB tables.

**Settings.** None are new. `pcr_repetition_limit_ms` keeps its two values: 100 = TR 101 290, 40 = also report 40 to 100 ms as "Other". Texts in the form, `profiles.py` and `timing.py` are corrected.

## 7. Implementation steps

Steps 1 to 4 in this order. 5 and 6 can run in parallel after 2.

| # | Step | Files |
|---|---|---|
| 1 | Catalogue part, new alarm texts, `search` words, group functions in both languages, test fixtures | `static/ui/alarm-catalog.json`, `tr101290.py` (new), `static/ui/tr101290.js` (new), `tests/r2_10/` |
| 2 | Compact episodes, matches, records, export, for both stores | `history.py`, `api_ext.py`, `alarm_search.py` (new), `store.py`, `services/alarm-service/src/alarm_service/{store,api,report}.py` |
| 3 | Detection, the CRC and PCR fixes, exact counts, status field, input test suggestion | `si_monitor.py` (new), `analyzer.py` (version 9), `psi.py`, `monitor.py`, `timing.py`, `input_test.py`, `profiles.py`, `channel_status.py` (`SYNC_BYTE_ERROR` in `ERRORED_CODES`) |
| 4 | Rules: aliases, quiet codes, meta line, one function `rule_wants(rule, code, urgency)`; also for recordings | `notify.py`, `monitor.py _maybe_trigger`, `services/notification-service` (`tools/vendor_notify.py`, `engine.py`) |
| 5 | Page: filter, list, lanes, names, search, Records, CSV, Overview, analyzer, rule form | `ui/alarm-filter.js`, `ui/alarm-list.js`, `timeline.js`, `app.js`, `index.html`, `styles.css`, `ui/help.js` |
| 6 | Reports, evidence, guides | `reporting/{compute,output}.py`, `evidence.py`, `*-guide.html`, `docs/user-guide.md` |
| 7 | Upgrade old tests that expect the old labels; digests of pinned methods in `services/*/tests/test_identity.py` if they fail; section 8 | `tests/`, `services/*/tests/` |

**Order on Kubernetes:** alarm-service, notification-service, health-service, report-service, ts-analysis, web-ui, then the receivers (probe-worker), which upgrade on their own. Receivers
last, because an old service shows an unknown code as a viewer alarm. Each step works with its neighbours in the old version: the page falls back to the old list format, and old receivers
send the old codes.

**Rollback:** the previous images. Records with new codes stay and appear under their code. Rules that name new codes stay valid. No database step in either direction.

## 8. Acceptance checks

Test data: the 2.9.0 seed (`tests/r2_9/seed.py`) extended to all codes, 25,000 alarms and 700,000 records in 30 days. Streams are generated in the tests.

| # | Do | Pass |
|---|---|---|
| A1 | For each of the 26 indicators with a code, feed a stream with exactly that fault, live and as a file | That code is raised, with its number. A clean DVB stream and a clean ATSC stream raise nothing for 10 minutes |
| A2 | Clean stream with TDT, TOT and RST | No CRC error. A TOT with a wrong CRC raises 2.2 |
| A3 | One wrong sync byte; then two in a row | 1.2 only; then 1.1. Down and availability figures as in 2.9.0 for both |
| A4 | PCR every 60 ms, limit 40; then limit 100; then PCR every 120 ms | "Other" 40 ms alarm; nothing; 2.3a |
| A5 | DVB profile, only an SDT; then also a TDT | No NIT or EIT alarm; then both |
| A6 | Stream without PCR and without PAT | 1.3 within 2 s |
| B1 | Every code in the catalogue, every place in section 3 | P1, P2, P3 only on TR codes, with the number of the table in section 2. Test fails for a new code without a group |
| B2 | Cluster, 30 days, no new records: compare with SQL | No signal, Packets lost, Silent sound, Black picture are Other. CC errors are P1 |
| B3 | Replay the notification tests with an old settings file that has a "P1" rule | The same messages are sent, in the same order; only the meta line differs |
| B4 | Rule "warning", stream with NIT errors; then tick NIT | No message; then one |
| B5 | Rule that names `TS_SYNC_LOSS`, one wrong sync byte | Message |
| C1 | Search `cc`, `CC_ERROR`, `1.4`, `continuity`, `packets missing` | Each shows the CC alarms in lanes, list, Records and CSV. `cc` shows no PCR accuracy |
| C2 | Search `3.1`, `3.5`, `p3`, `silent`, a word that is only in one old message | Right alarms; not 3.10 for `3.1`; the old message is found |
| D1 | 30 days, all channels | The number of alarms per type is equal in list, Type menu and SQL, for every type. No text "first 2000" |
| D2 | 200,000 alarms | Answer below 5 MB. Every channel, type and PID is in it, and the totals are equal to SQL |
| D3 | CSV of 30 days; count the lines | Equal to the number in the button and to SQL |
| D4 | Records: "Show more" to the end with a filter | Each record once, also while new ones arrive |
| D5 | Filter and search with 25,000 alarms | Page reacts within 200 ms; message search within 3 s |
| D6 | Cluster, 30 days: time of the list request | Not more than 20 % above 2.9.0 |
| E1 | CPU of the receiver, before and after, 20 Mb/s with full DVB tables | At most 3 % more |
| E2 | Real channels of the cluster, 24 h after the receiver upgrade | Each new alarm type is checked by hand. No constant alarm without a real fault in the stream |
| F1 | The 2.9.0 checks A1 to A3 and B2, B4, D1 | Still pass |
| F2 | Old page with new services, new page with old services, roll back and forward | No error; alarms visible |

Release blockers: A1, A2, B2, B3, C1, D1, D3.

## 9. Trade-offs

- **Two scales.** Besides P1 to P3 there is now an urgency. Needed, because "No signal" is outside the standard and still the most urgent alarm. The page shows urgency only as colour and order;
  the words appear in the notification and recording forms.
- **The whole list goes to the browser.** Less elegant than paging, but filter, lanes and list keep using one function and cannot disagree. This was the reason for the 2.9.0 design.
- **The 25 ms and CAT checks can be constant on some streams** that play well, for example scrambled without a CAT. They are quiet, technical and can be hidden. Leaving them out would not be "all alarms as in the document".

## 10. Decisions for the user

The design assumes the recommendation.

1. **PCR limit.** The standard now says 100 ms; all channels are set to 40 ms. Recommended: P2 2.3a only above 100 ms, and 40 to 100 ms stays visible as "Other". Alternative: keep P2 at 40 ms, stricter than the standard.
2. **Messages for the new checks.** Recommended: only if a rule names them. Alternative: rules for "Warning" and "Information" send them at once; expect many messages from some streams.
3. **Missing NIT, EIT and TDT.** Recommended: an alarm only if the channel is set to DVB and carries at least one of them. Alternative: an alarm on every DVB channel, exactly as in the standard; streams from IP encoders then have constant alarms.
4. **Order of the list.** Recommended: P1, P2, P3, Other. "No signal" is then in the last section, though the channel status at the top of Overview still shows it first. Alternative: Other first while it has a critical alarm.
5. **Buffer model (3.9 and most of 3.3).** Recommended: show as not monitored. Alternative: a later release for recordings only.
