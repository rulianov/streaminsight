# Product suggestions: easier to use, and useful without video knowledge

Status: suggestions for discussion, 2026-12-25, version 2.1.0. Nothing is implemented.

## 1. Summary

StreamInsight measures a lot and measures it well. What is missing is the answer. A screen says `P1 PID_ERROR · PID 257`; the person
looking at it needs "Sound is missing, for 52 seconds, tell the encoder team". There is also one real monitoring gap: the
application checks that the *delivery* is correct, not that there is a *picture and sound* to see and hear.

I tested with six synthetic channels. Two of them were unusable for a viewer and nothing said so:

| Test channel | What a viewer gets | What StreamInsight said |
|---|---|---|
| Black picture and silent sound | Nothing | Green, RUNNING. File analysis: "No issues detected." |
| Frozen picture | A still image | Green, RUNNING |
| Sound removed | No sound | Red edge, but the status word is RUNNING. Report: availability 100 %, target met |
| Nothing sent | Nothing | SIGNAL LOSS (correct) |

**Top five recommendations**

1. **One plain status per channel** (OK / Degraded / Down / Not monitored) with one sentence saying what is wrong and since when (A1).
2. **Explain every alarm in plain words**: what it is, what viewers notice, likely cause, what to do, whom to tell (D1).
3. **Detect black picture, frozen picture and silent sound on live channels** (C1).
4. **Reduce alarm noise and turn alarms into incidents** with a start, an end and an owner (B1, B2). On the running installation,
   one alarm type made up 96 % of a week's alarm records; the most serious ones were 0.2 %.
5. **A read-only page to share** with operators, managers and customers (D3). Today everyone who can open the page can delete inputs.

Recommendations 1 and 2 need little new measurement and help the most people, so I would start there.

**Effort**: S = mostly the web page. M = the page plus one or two services or new stored data. L = new processing or several services.
These are sizes from reading the code, not estimates of days.

**Audience**: *Engineer* = broadcast engineer. *Operator* = watches the screens (NOC). *Manager* = account manager or customer.

### Words used here

| Word | Meaning |
|---|---|
| Transport stream (TS) | The container that carries a channel's picture, sound and data over a network, in small packets |
| PID | The number that marks which packets are picture, sound or data |
| Packet loss | Packets that never arrived. Viewers see blocks or hear clicks |
| PCR | The clock inside the stream. If it is wrong, players drift or stutter |
| PTS | The time stamp that says when to show a picture or play a sound |
| P1, P2, P3 | Alarm priorities. P1 is the most serious |
| TR 101 290 | The ETSI guideline that defines the usual transport stream checks |
| SCTE-35 | Hidden markers that say where an advertisement break starts and ends |
| VMAF | A score from 0 to 100 for how close a compressed picture is to the original |

## 2. Easy to use

### A1. One plain status per channel

- **Today (Overview):** each card shows a status word, alarm codes and six technical numbers (TS bitrate, lost packets, CC errors, MDI DF, PCR
  jitter, IAT jitter). The word describes the *receiver*, not the channel: "RUNNING" is shown in red on the channel with no sound.
  "Inputs running 5 / 6" next to "Degraded 2" needs interpreting too.
- **Proposal:** one status, calculated on the server so that the page, messages and reports agree. The numbers move under "Technical details".

```text
+--------------------------------------------------------------+
| [picture]  Music HD                              ● DOWN      |
|            No sound for 52 s (since 17:18:29)                |
|            Viewers: picture without sound                    |
|            Do: check the audio encoder. Tell: encoder team   |
|            [What does this mean?] [Save evidence] [Details]  |
+--------------------------------------------------------------+
```

- **Who:** everyone. **Effort:** M.
- **Risk:** the rules must match the availability rules, or the wall and the report will disagree. The separate review of the availability
  calculation (`availability-review.md`, awaiting your decision, not yet in this repository) proposes such rules. Decide both together (decision 1).

### A2. Add an input in three fields, then test it

- **Today (Add input):** the form asks for 12 or more settings at once, including "MDI delay factor limit", "PCR repetition limit" and "PSI profile".
  There is no test before saving. A wrong address simply becomes a card without a signal.
- **Proposal:** ask for name and address; create the ID from the name; put the rest under "Advanced". A **Test** button listens for a few
  seconds and shows what it found.

```text
Name     [ News HD                  ]
Address  [ udp://233.252.0.1:5000   ]   [Test]
  ✓ Receiving 8.2 Mb/s   ✓ Picture 1080i, H.264   ✓ Sound: 2 tracks
  Suggested: expected bitrate 8.2 Mb/s, European (DVB) rules      [Save]
```

- **Who:** everyone; engineers save time too. **Effort:** M (S without the test).
- **Risk:** on Kubernetes the test must run where the stream can be received. Some sources limit the number of receivers, so a test uses one connection.

### A3. Fewer choices in the menu

- **Today:** ten tabs of equal weight. A first-time user cannot tell which four matter daily.
- **Proposal:** group them; keep every page and link.

```text
Watch:  Overview   Incidents   Reports
Investigate:  Alarms   File analysis   Compare video   Picture quality   Ad markers (SCTE-35)
Set up:  Inputs   Notifications   System health   Admin
```

- **Who:** operators, managers. **Effort:** S. **Risk:** regular users must relearn positions; keep old links working.

### A4. Ready-made settings instead of thresholds

- **Today:** limits are set per input, one at a time. On the running installation all 13 inputs use the default 40 ms clock limit and none has an expected
  bitrate, so the bitrate alarm is off everywhere.
- **Proposal:** profiles such as "European broadcast (DVB)", "US broadcast (ATSC)", "Contribution over internet (SRT/RIST)", "Low-bandwidth web". A
  **Learn normal** button watches a channel for a day and proposes limits, which a person accepts.
- **Who:** engineers, operators. **Effort:** M. **Risk:** learning during a fault stores the fault as normal; always show the values first.

### A5. Guided first start

- **Today:** an empty Overview says "No inputs configured. Use + Add input". Notifications are off, with separate destination and rule forms. Nothing
  reminds you that nobody will be told about a fault.
- **Proposal:** a checklist until done: add a channel, test it, choose who is told, send a test message, schedule a weekly report. Offer a one-click
  "recommended rule" (the page already describes it in text), and a built-in demo channel with faults to practise on.
- **Who:** new users. **Effort:** S for the checklist and rule, M for the demo channel.

## 3. User-friendly

### B1. Cut the alarm noise

- **Today (Alarms, notifications):** a continuing fault is stored again every 10 seconds. In the last 7 days the running installation stored about 233,000 alarm
  records. 222,888 (96 %) were one type, "PTS error". Only 372 (0.2 %) were P1. When I looked, every enabled input was running with no active alarm. In such a list a real P1 is easy to miss.
  As a comparison, process-industry guidance is often quoted as about one alarm per 10 minutes per operator in normal operation
  ([Emerson summary](https://d1-live.emerson.com/documents/automation/article-alarm-management-by-numbers-deltav-en-38292.pdf); I read only a search extract).
- **Proposal:**
  - Count a continuing fault once, with a duration. The Timeline already draws it this way; the tables and counters do not.
  - Show "viewer impact" and "technical" alarms separately. Hide technical ones by default in the simple view.
  - Mark a permanent alarm "constant for 6 days: accept, change limit, or fix?".
  - Find out why PTS error dominates. It may be a real fault, or a check that does not suit those streams. I did not investigate.
- **Who:** everyone. **Effort:** M. **Risk:** hiding too much. Keep all records and make every hidden item countable ("+3 technical").

### B2. Incidents: who is dealing with it?

- **Today:** nobody can acknowledge an alarm, add a note, mute a channel for an hour, or see that a colleague is on it. Maintenance windows exist,
  but only inside Reports; planned work still sends messages. When a channel goes down you get "restored" later, but other alarms never send "cleared".
- **Proposal:** group alarms of one channel, or of several channels failing together, into an incident.

```text
#142  Sports HD   Packets lost, picture breaking up    12 min   OPEN
      Also affected: News HD, Kids HD (same network interface)
      [I am on it]  [Mute 1 h]  [Add note]  [Save evidence]
```

- One maintenance calendar that applies to messages, status and reports.
- **Who:** operators, engineers. **Effort:** L (mute and shared maintenance alone: M).
- **Risk:** "who" needs names. Without a login, a typed name is only a label (decision 4).

### B3. Small defects a new user meets

Found while testing. Each is S and worth fixing whatever else is decided.

| Where | Problem |
|---|---|
| Menu, "Alarms" counter | Shows 0 until the Alarms page is opened. With two P1 alarms active, Overview showed "Alarms 0"; opening Alarms changed it to 108. The count is only loaded there (`app.js`, `loadFacets`) |
| TS Analyzer, "Measure audio levels" | Fails on completely silent sound, exactly when it is needed. It shows a raw mathematics error ("expected a positive input, got 0.0"). The value "0.000" passes a check meant to catch zero (`audio.py`, overall true peak) |
| Overview card | The word RUNNING on a channel with a serious fault |
| Alarms counter | Means "P1 records in the last hour", explained only in a tooltip. It should be channels with a problem now |

### B4. Phone and wall-screen views

- **Today:** the page fits a phone, but the first channel starts below the summary and filters, and the tabs scroll sideways out of view. For a control-room
  screen, buttons such as Edit, Disable and delete (×) sit on every card.
- **Proposal:** a phone view that lists problems first, and a full-screen wall: large pictures, name, status colour with a word, no buttons, optional sound on a
  new incident.
- **Who:** operators, managers on call. **Effort:** M. **Risk:** many live pictures cost CPU; refresh healthy channels less often.

### B5. Say the same thing everywhere

- **Today:** "input", "feed", "stream" and "source" are used for the same thing. Codes look like `MDI_DELAY_FACTOR` on the card and "MDI delay factor high" in
  messages.
- **Proposal:** use "channel" (or one word you choose), show the readable name first and the code in small print.
- **Who:** everyone. **Effort:** S. **Risk:** tests and user guide text need updating; stored codes and API names stay.

## 4. Monitoring features that are missing

I checked the code before listing these.

### What is there and what is not

| Area | Today | Missing |
|---|---|---|
| Delivery: loss, jitter, reconnects, SRT/RIST link | Good, with a readable verdict for SRT/RIST | Comparison of two redundant paths |
| TR 101 290 priority 1 | All, except that 1.2 (damaged sync byte) has no indicator of its own | – |
| TR 101 290 priority 2 | Transport, CRC, PCR repetition, jump and accuracy, PTS | 2.6 CAT (needed for encrypted channels) |
| TR 101 290 priority 3 | SDT, unreferenced PID; buffer checks in file analysis | NIT, SI repetition, EIT (programme guide), RST, TDT (clock) |
| Picture and sound content | Live preview picture for single-channel streams; sound levels for *files*, on request | Black, frozen, silent, loudness on live channels |
| Expected content | Expected bitrate only | Resolution, codec, number of sound tracks, captions |
| Web streaming (HLS, DASH) | None | All |
| Messages | Teams, Slack, Telegram, email, heartbeat | General webhook, SNMP, on-call tools |
| Data for other tools | Technical metrics of the services | Per-channel status |

Comparable products include content checks. For example, the [R&S PRISMON brochure](https://scdn.rohde-schwarz.com/ur/pws/dl_downloads/dl_common_library/dl_brochures_and_datasheets/pdf_1/PRISMON_bro_en_5214-8454-12_v1800.pdf)
lists freeze, black, audio silence, loudness, comparison of codec parameters with a template, HLS/DASH, and SNMP and email alerts. This is one vendor's
brochure; I did not survey the market. Check numbers are from [ETSI TR 101 290 V1.4.1](https://www.etsi.org/deliver/etsi_tr/101200_101299/101290/01.04.01_60/tr_101290v010401p.pdf).

### C1. Black, frozen and silent detection (most important gap)

- **Today:** see the table in section 1. A channel can be black for hours and stay green.
- **Proposal:** three new alarms, "Black picture", "Frozen picture" and "No sound heard", each with a duration per channel (for example 10 s) and a schedule, because
  some channels are legitimately still or silent. [FFmpeg](https://ffmpeg.org/ffmpeg-filters.html), already used by the product, has filters for all of this
  (`blackdetect`, `freezedetect`, `silencedetect`, `ebur128`).
- **Who:** everyone. **Effort:** L.
- **Risks:** this needs constant decoding; today a preview is decoded only while someone looks. To limit the cost, check about one picture per second and decode sound
  fully. Measure CPU per channel before promising a scale. Encrypted channels cannot be checked, and multi-channel streams have no preview today. Tune against false alarms.

### C2. "Is it what we ordered?" check

- **Today:** if a channel changes from HD to SD or loses its second language, there is no alarm as long as the stream itself is valid.
- **Proposal:** save the current state as expected (resolution, codec, sound tracks and languages, captions, SCTE-35 present) and report differences:
  "Second sound track (Spanish) disappeared at 14:02".
- **Who:** engineers, managers. **Effort:** M. The stream tables are already decoded. **Risk:** planned changes; one click accepts the new state.

### C3. Advertisement marker supervision

- **Today:** the SCTE-35 page lists and filters every marker well, but nothing warns when markers stop, or when a break starts and never ends.
- **Proposal:** alarms for "no marker for N hours", "break without return", "break much longer than announced".
- **Who:** engineers, managers (advertising income). **Effort:** M. **Risk:** normal patterns differ per channel; off by default.

### C4. Connect to other systems

- **Today:** four message types only. A company with an existing alarm system cannot connect without reading the internal API.
- **Proposal, in this order:** a general webhook (sends each incident to any address); a page with per-channel status for Prometheus/Grafana; SNMP only if asked for.
- **Who:** engineers, operators in larger companies. **Effort:** S to M each. **Risk:** webhook addresses must be protected like the existing ones.

### C5. Redundancy and the same channel at several points

- **Proposal:** link inputs that carry the same channel (main and backup, or before and after an encoder). Show "main bad, backup good" and where the fault starts.
- **Who:** engineers, operators. **Effort:** M for linking and comparing status, L for comparing the content. Depends on A1.

### C6. Lower priority

- Loudness on live channels (often a legal requirement): M after C1.
- Remaining TR 101 290 checks (CAT, NIT, EIT and so on): M; useful for DVB customers.
- HLS/DASH: L, almost a second product. Only with a customer who needs it.

## 5. Useful for people with little video knowledge

### D1. Explain every alarm

- **Today:** the detail window says "No packets for 52.1 s on PID 257 (0x0101) AAC (ADTS), which the PMT references (TR 101 290 1.6; limit 1 s for video and audio)".
  Correct, and unusable for a non-specialist. The Overview table "What it means" shows that good explanations are possible, but it is written for engineers.
- **Proposal:** one text per alarm type, about 25 in total, used by the page, messages and reports:

| Alarm | In plain words | Viewers notice | First step | Tell |
|---|---|---|---|---|
| `NO_SIGNAL` | Nothing is arriving | Black screen or error | Do other channels from this sender work? If not: network | Sender, then network team |
| `PACKET_LOSS` | Parts are lost on the way | Blocks, clicks, short freezes | Are other channels on this network affected? | Network team |
| `RECEIVER_DROPS` | *This monitor* cannot keep up | Probably nothing | Check System health | StreamInsight administrator |
| `PID_ERROR` | Picture or sound is missing | No picture or no sound | Check the encoder's source | Encoder team |
| `PCR_ACCURACY` | The stream's clock is imprecise | Usually nothing | Note it; no urgent action | Encoder team, office hours |

- "Tell" is a contact that you enter per channel or group.
- **Who:** operators, managers. **Effort:** S for texts and page, M including messages, reports and contacts.
- **Risk:** wrong advice is worse than none. An engineer should approve each text. Say "likely", never "certain".

### D2. Simple view and Expert view

- **Proposal:** one switch, remembered in the browser. *Simple* shows status, sentence, picture, history as coloured bars, and actions. *Expert* is today's page.
  Same data, no second application.

```text
Last 24 hours   Music HD   ██████████████▒▒██████████████░██████
                           ok             degraded       down 4 min
```

- **Who:** all. **Effort:** M, after A1 and D1. **Risk:** two views to test; build Simple from the same components.

### D3. Read-only page to share

- **Today:** there is no login. Admin says so itself: "Anyone who can open StreamInsight can change these settings". You cannot safely give a link to a customer.
- **Proposal:** first a separate read-only address with chosen channels only: status, history, incidents, reports; no stream addresses, no edit buttons. The server must enforce
  it, not just hide the buttons. Later, sign-in with roles (viewer, operator, administrator) through the company's existing identity system.
- **Who:** managers, customers, operators. **Effort:** M for read-only, L for sign-in and roles.
- **Risk:** this is security work and needs its own review. Until then, keep the application on a protected network.

### D4. A report a customer can read

- **Today:** a report starts with availability, SLA, incidents, health and coverage, followed by technical notes. The test channel without sound showed 100 % and "met".
- **Proposal:** a one-page version first: "Sports HD worked 99.95 % of the week. Two interruptions, 5 minutes in total. The longest: Tuesday 14:02, network." The technical
  report follows as an appendix.
- **Who:** managers, customers. **Effort:** M. **Dependency:** the availability decision; do not send simple figures that are known to be too high.

### D5. "Save evidence" and "Ask for help"

- **Today:** Capture offers four recording modes, triggers and a rolling buffer. It is powerful, but an operator must know in advance which one to choose.
- **Proposal:** one button that saves the last minute, analyses it, and produces a package: summary in plain words, picture, timeline, technical report, stream file.
  Also save it automatically when a serious incident starts (triggers exist, but are armed by hand per input).
- **Who:** operators, engineers who receive the ticket. **Effort:** M. **Risk:** disk space and content rights; limit the number kept.

### D6. Picture quality in words

- **Today:** Picture quality shows VMAF, PSNR, SSIM, MS-SSIM and asks for a "viewing model". A non-specialist cannot tell whether 87 is good.
- **Proposal:** a verdict above the numbers, "Very close to the original", "Visible differences in fast scenes", with the worst moments as pictures. Explain that it compares two
  files and is not a live measurement.
- **Who:** managers, engineers presenting results. **Effort:** S. **Risk:** wording and score ranges depend on the model; agree them with an engineer.

### D7. Help inside the page

- **Proposal:** a "?" beside each technical word using the word list in section 1, and a short "How to read this page" on each tab. The guides for Reports and Notifications
  are already good; the others have none in the application.
- **Who:** all new users. **Effort:** S.

An AI assistant that explains faults is possible later. I would not start there: fixed, approved texts (D1) are predictable, work offline and send no data out.

## 6. Proposed order

| Phase | Content | Result |
|---|---|---|
| 0. Fix | B3 defects; decide the availability rules | Counters and measurements can be trusted |
| 1. Understand | A1 status, D1 explanations, B5 wording, D7 help, noise cause (B1) | A non-specialist can answer "is it OK, what is wrong, whom do I tell" |
| 2. Set up and act | A2 add and test, A5 first start, B1 noise, mute and shared maintenance (B2), D5 evidence | Fewer mistakes, fewer useless messages |
| 3. See the content | C1 black, frozen, silent (trial on a few channels first), C2 expected content | Green really means a working channel |
| 4. Share | D3 read-only page, D2 simple view, D4 customer report, B4 wall and phone | Useful for managers and customers |
| 5. Extend | A3 menu, A4 profiles, full incidents (B2), C3, C4, C5, D6, then C6 | Larger teams and other systems |

C1 can start alongside phase 1 as a CPU measurement, because it has the largest technical uncertainty.

## 7. Decisions needed

**1. What do "Down" and "Degraded" mean?** The wall, messages and reports should use one rule.
- a) Down only when nothing arrives (today). Simple, but a channel without sound counts as working.
- b) Down also when picture or sound is missing, or loss is heavy; Degraded for smaller faults. Past and new reports will differ.
- *Recommendation: b*, together with the availability review. If undecided: A1 and D4 wait.

**2. Who is the first screen for?**
- a) Engineers: today's page stays the default, Simple is optional.
- b) Operators and managers: Simple is the default, Expert is one click away and remembered.
- *Recommendation: b.* If undecided: phase 1 still improves today's page.

**3. Do we monitor picture and sound content?** It costs CPU for every channel, all the time.
- a) No. State clearly that only delivery is monitored.
- b) A trial on a few channels, switched on per channel, then decide from measured cost.
- c) All channels at once.
- *Recommendation: b.* If undecided: black and frozen channels stay green.

**4. How do we let other people in?**
- a) Keep network protection only; share PDF reports.
- b) Add a read-only page, sign-in later.
- c) Build sign-in and roles first.
- *Recommendation: b*, or c if several people will change settings soon. If undecided: do not share the address outside the team.

**5. Which other systems must receive alarms?**
- a) None beyond Teams, Slack, Telegram and email. b) A general webhook. c) SNMP or a named on-call product.
- *Recommendation: b.* Choose c only if a customer names the system. If undecided: nothing breaks.

## 8. How this was reviewed

- Ran 2.1.0 locally on a Mac with six FFmpeg test channels and opened every tab, the input details, Add input, Capture, Add destination, a report and two file
  analyses, and the Overview at phone size.
- The test channels also showed timing alarms (`MDI_DELAY_FACTOR`, `PCR_JITTER`) on every channel, including the healthy one. This is probably caused by the test setup, so I
  drew no conclusion from it. My run lasted a few minutes, too short to judge long-term report figures.
- Read alarm counts, input settings and health from the running installation (read requests only).
- **Not tested:** real SRT/RIST links, SCTE-35 with real markers, sending messages, a completed picture quality comparison, video playback in the Inspector, Admin
  sub-pages beyond the first, screen readers, multi-channel streams, and real users. A 30-minute session with two operators would be a good check before phase 1.
