# Release 2.9.0: the Alarms page, redesigned

Status: design, not implemented. Base: 2.8.2; line numbers refer to it. Page files are under `src/streamscope/static/`.
This replaces "2 and 3. Alarm timeline" of [release-2.8.0.md](release-2.8.0.md) for the Alarms page.

**In one sentence:** one filter bar that is always on screen, one alarm list that only changes when you click, and a graph that filters with them.

No API change, no database change, no new dependency. Only static files change.

## 1. What is wrong today

### How it was tested

The deployed page could not be used in the design session: the built-in browser refused its scripts and styles (`ERR_BLOCKED_BY_CLIENT`). The
deployed `timeline.js` is identical to the one in this repository. So the 2.8.2 server and page were run locally with seeded data like the
user's (30 days, one constant alarm, a burst of 21 alarms) and driven with pointer moves, clicks and wheel scrolling.

| Step, 1440 x 800, 30 days, one channel | Result |
|---|---|
| Point at the burst | "Alarms at this time (21)" |
| Move 90 px to the right, towards the panel | (1): the 21 alarms are gone |
| Reach the panel and scroll | It scrolls, but shows the time at the chart's right edge, 17 days later |
| Filter on one technical alarm type | The graph shows it. The problem list says "Nothing to show with these settings" |
| Press Reset | The channel choice is lost and the range jumps from 30 days to 15 minutes |
| Scroll down to the charts | The filter leaves the screen. The value bar stays and covers the lanes that scroll under it |

| Window | Panel list height | Problem list starts at |
|---|---|---|
| 1440 x 600 | 99 px (about 2 alarms) | 1372 px |
| 1440 x 800 | 138 to 160 px (about 3 alarms) | 1372 px |
| 1024 x 768 | panel is below the charts, at 1330 px | 1893 px |
| 1990 x 1480, 2560 x 1300 | 386 px with one alarm listed | 1359 px |

### Root causes

1. **The panel follows the pointer.** `panelTime = pin ?? cursor ?? held ?? latest` (`timeline.js:218`), fed by every `pointermove`
   (`timeline.js:2042`, `hover` at `:2018`). The panel is to the right of the chart, so every way to it crosses other times. 2.8.0 only added "keep
   the last time when the pointer *leaves*" (`held`): that keeps the chart's right edge, not the event.
2. **The way out was a hidden gesture**, "click to freeze" in small grey text (`timeline.js:1854`).
3. **The 2.8.0 tests encode the defect.** `tests/r2_8/timeline/panel.test.js:11` asserts that the pointer wins over the held time. Acceptance check 3b
   asked only that the last time stays after leaving the chart, not that it is the time of the event.
4. **The filter scrolls away.** `.alarm-filters` is an ordinary block at the top (`index.html:983`, `styles.css:2115`), while the value bar is sticky
   (`ui/timeline.css:5`). Where the user works, at the lanes and the list, no filter is visible.
5. **The filter is hard to recognise.** Severity exists only inside the "Alarm types" menu, and there is no text search. Lanes say `CC_ERROR`, lists
   say "Packets missing or out of order". The counts in the menu cover all channels (`store.py:1138` takes only a start time).
6. **A second, separate filter contradicts the first.** The problem list hides technical alarms unless a checkbox inside that list is ticked
   (`ui/episodes.js:64`). The lanes and the panel ignore it. This is the "log list" that cannot be filtered.
7. **Two lists of the same thing**, the panel and the problem list 850 px below it, with different contents, order and wording.
8. **"At this time" is not true at long ranges.** A tolerance of two pixels (`slack`, `timeline.js:1859`) is about 90 minutes at 30 days. In the user's
   screenshot the panel says 4:52:20 AM and lists alarms that ended at 4:41.

## 2. The design

```
 nav: Overview  Incidents  Reports | ALARMS | TS Analyzer ...                                    (unchanged)
+------------------------------------------------------------------------------------------------------------+
| Alarms                                                                        > How to read this page      |
+------------------------------------------------------------------------------------------------------------+
| Channel [LA           v]  [5m 15m 1h 6h 24h 7d 30d Custom]  [- + < >]                     [Back] [o Live]  |
| [ Search: name, PID, text   ]  Severity [P1 Serious 57] [P2 Timing 1139] [P3 Minor 4]  Type [All v] PID [All v] |
| Showing 21 of 1200 alarms:  (Dec 14, 2:39-4:41 AM x) (Hidden: Stream clock sent too rarely x)  [Clear filters] |
+-------------------------------------------------------------------+----------------------------------------+
| ALARMS                                                            | DEC 14, 2:39 - 4:41 AM                 |
| P1 Packets missing or out o..   |             |                   | 21 alarms           [< earlier][later >]|
| P1 Packets lost                 |             |                   | [Show the whole range]   [Alarms|Records]|
| P1 Channel list missing         |                                 |----------------------------------------|
| P2 Uneven packet arrival        |   +---------------------------+ | VIEWERS MAY NOTICE                     |
| P2 Stream clock jumps           |   | Dec 14, 4:41 AM           | | v P1 Packets missing or out of order   |
| P2 Picture or sound timing gap  |   | Packets lost              | |     9 PIDs, 9 alarms                   |
| P3 Service name table missing   |   | Channel list missing      | |     Viewers: possibly blocks in the    |
|                                 |   | and 19 more               | |     picture. First: check the network. |
| BITRATE - LA                    |   | Total 9.999 Mb/s          | |       PID 101  2:39:41  12 s           |
| 10M ____________________________|___| Click to list these       |_|       PID 102  2:39:41  12 s           |
|  0M                             |   +---------------------------+ | > P1 Packets lost            2 alarms  |
| [x] Total [x] 101 video [x] 102 audio ...                         | > P1 Channel list missing    1 alarm   |
| > NETWORK & CLOCK   > SRT LINK                                    | TECHNICAL                              |
|            Dec 3    Dec 8    Dec 13    Dec 18    Dec 23           | > P2 Stream clock jumps      1 alarm   |
| [history strip ===================[  ]====]                       | ...                     scrolls inside |
+-------------------------------------------------------------------+----------------------------------------+
 > Statistics for this range      (collapsed; below the workspace)
```

### 2.1 One list, which only a click changes

- **Default:** the list shows every alarm in the chosen time range. Nothing has to be clicked to get a useful, scrollable list.
- **Pointing at the graph** moves the crosshair and shows a small card beside the pointer: time, up to four alarm names, "and N more", total bitrate and
  the value under the pointer, and "Click to list these". The card ignores the pointer, is never needed for reading the list, and **never changes the list**.
- **Clicking the graph** narrows the same list to that moment. It stays until the user clicks another moment, presses "Show the whole range", removes the
  chip, or clears the filters. There is no freezing and no word for it. The chosen time is a solid band in the graph.
- **The title is true.** A click on a bar uses the bar's start and end. A click elsewhere uses the clicked time and the two-pixel tolerance. The title
  shows that span, for example "Dec 14, 2:39 - 4:41 AM".
- **Earlier / later** go to the previous or next group of bars that pass the filter, starting before or after the moment (without a moment: the newest or
  oldest one). Hiding a constant alarm makes them useful.
- **New data never moves what is being read.** If the pointer or focus is in the list, or it is scrolled, or a group is open, a live refresh is held and
  "3 new - show" appears in the list head. Otherwise the list updates. A chosen moment pauses Live, as today; removing it resumes Live if it was on.

**Rejected:** changing the list after the pointer rests for a moment, or protecting a triangular path to the list. Both still race the pointer, only with
another timing. Click-only with a card for pointing has no timing at all.

### 2.2 What is in the list

Alarms are **grouped by type** (and by channel, if several are shown). The 21 alarms of the screenshot become about 12 rows.

- Row: severity, plain name, number of PIDs and alarms, last time; "still going" where it applies. The code is the tooltip and is shown inside the group.
- Order: "Viewers may notice", "Technical", "Monitoring system" (existing classes), then still going, severity, newest. Technical alarms are listed, not hidden.
- **Opening a group** shows once: what viewers notice, the first step, whom to tell, "What does this mean?". Then its alarms (20, then "Show more"): PID, start, duration, reports.
- **Opening one alarm** shows its cause and messages in place, marks it in the graph and highlights its PID. It does not change the list or the
  time range. "Show on graph" zooms to it.
- **Filter from a row:** "Only this type", "Only PID 101", "Hide this type".

**Records** is the second view of the same list: each stored record with time, name, PID and message, and the CSV button. It replaces the "Alarm log" table.
The per-type report and the channel comparison move to "Statistics for this range", collapsed below the workspace. The sample table stays behind its
button, inside the graph pane.

### 2.3 One filter for everything

| Filter | Behaviour |
|---|---|
| Channel | As today, one or several. It is the scope, so "Clear filters" keeps it. |
| Search | Name, code, PID (decimal or hex), channel, last message. Filters while typing (150 ms). |
| Severity | Three buttons with plain words and counts, always visible. All on at the start. A click on one shows only that; further clicks add or remove. With none left, all are on again. |
| Type | The existing menu with plain names and its search. |
| PID | "101 video" where known, and "Whole stream (no PID)". |
| Hidden types | Set by "Hide this type" in the list or the lane. Always shown as a chip. |
| Moment | Set by a click in the graph. Also a chip. |

- **The same filter applies to** the lanes, the history strip, the list, Records, CSV, the numbers in the pointer card, earlier/later and the statistics.
- **Lane names filter too:** plain names instead of codes. A click shows only that type, a second click shows all again.
- **The status line is always there:** "Showing 21 of 1200 alarms", one chip per filter, "Clear filters". Without a filter: "Showing all 1200 alarms".
- **Clear filters**, one click, removes search, severity, type, PID, hidden types and the moment. It keeps channel and time range.
- **Nothing found:** "No alarm matches these filters. 1200 are hidden. [Clear filters]". Never an empty list without a reason.
- Counts on severity, type and PID count alarms under the other active filters, for the chosen channels and range.
- Saved in the browser as today: channel, severity, type, PID, hidden types. Search and moment are not saved.

### 2.4 Nothing hidden

- From 1000 px width the page is a **workspace** that fills the window below the menu. Graph and list are two panes, each with its own scrolling.
  Filters are above both and are not sticky: there is nothing to scroll under them. The sticky value bar is removed.
- Workspace height is `max(480px, 100dvh - its top)`. Expected list space: about 8 rows at 1440 x 800, 5 at 1440 x 600, 20 or more at 1480 px height.
- List pane width: 380 px, 420 px from 1400 px, 480 px from 1900 px. The page may use up to 2200 px instead of 1700 px.
- On this page the lane limit of 12 is removed. Network, link and cause tracks start collapsed; the choice is saved for this page only.
- **Below 1000 px:** one column and normal page scrolling, in the order filters, alarm lanes, list, other graphs. The full filter bar scrolls; the status line
  with "Clear filters" stays (36 px, with matching `scroll-margin-top`). After a tap in the graph the list head scrolls into view.

### 2.5 Keyboard, touch, screen reader

- Arrow keys move the crosshair, Enter chooses the moment, Esc removes it, N and P are later and earlier. `/` goes to the search.
- A tap chooses the moment. There is no pointer card with a finger.
- Groups are buttons with `aria-expanded`, severity buttons have `aria-pressed`, and the status line is a polite live region.

## 3. How it works

### Data

| Shown | Source | Filtered |
|---|---|---|
| Lanes, strip | `/api/alarms/spans` (bars, joined at long ranges) | In the page |
| List, counts | `/api/alarms/episodes?limit=2000` (exact start, end, last message) | In the page |
| Messages, Records | `/api/alarms/list` | Server parameters, then in the page |
| Statistics | `/api/alarms/summary`, `/api/alarms/timeline` | Server parameters, then in the page |

- **Why in the page:** the episodes request took 2.6 s for 30 days and 131,000 records locally. Filtering loaded rows is instant, and lanes and list
  use the same function, so they cannot disagree. Channel and time range still go to the server.
- **Why not one source:** bars are joined at 30 days (separate bursts become one bar of two hours), so they are wrong for durations. Episodes are exact.
- **If the answer is `truncated`** (over 2000 alarms), the page asks again with the filter as `codes` and `pid`, and for a moment with its own `since` and
  `until`. The status line then says "the first 2000 of N".
- The server treats `priorities` and `codes` as alternatives (`store.py:1078`). The page therefore sends only `codes`, already narrowed by severity.

### Contracts

```
siAlarmFilter (new, ui/alarm-filter.js, pure except load/save)
  state   {severities:Set, types:Set, hidden:Set, pid:''|'none'|number, text:''}
  match(row, state, {except})   -> bool     row: stream_id, code, pid, priority, last_message?
  counts(rows, state)           -> {severity:Map, type:Map, pid:Map, shown, total}
  chips(state) / clear(state) / serverParams(state, codes)

TL.state.pin                    the moment (unchanged name)
TL.state.around                 {since, until} | null   the span shown in the title
TL.setPin(t, around)            the ONLY way to choose a moment
View option match(row)          applied in spans() and the strip
View option panel               'list' (Alarms) | 'values' (Overview)
View option onMoment(around)    the Alarms page re-renders the list

siAlarmList (new, ui/alarm-list.js)
  group(rows, {many}) -> sections, pure
  inMoment(rows, around) -> rows, pure
  render(), hold()/release() for a live refresh
```

**Rule for the code:** `cursor` is read only by `drawCursor` and the pointer card. Nothing that can be scrolled or clicked may depend on it.
`held`, `panelTime`, `heldBox` and the "Frozen" texts are deleted, not adapted.

### Overview page

It uses the same `View` and has the same defect. It keeps its values panel, but under the same rule: latest values, or the moment that was clicked, with
"Back to latest". Pointing shows the card. Its layout does not change.

## 4. Implementation steps

One coder, in this order: the steps share `timeline.js` and `app.js`. Each ends with passing tests.

| # | Step | Files |
|---|---|---|
| 1 | Test data: a script that fills a local database (21 alarm burst, one constant alarm, three channels, over 1000 technical alarms) | `tests/r2_9/seed.py` |
| 2 | Filter module with tests | `ui/alarm-filter.js` (new), `tests/r2_9/filter.test.js` |
| 3 | Separate pointer and moment: delete `held` and `panelTime`, add `around`, pointer card, `match`, `panel`, `onMoment`; lane names filter; no value bar | `timeline.js`, `ui/timeline.css` |
| 4 | List: groups, details in place, moment, held refresh, Records. Move the class, duration and advice helpers from `episodes.js`; keep `siEpisodes.span`, which `incidents.js:15` uses | `ui/alarm-list.js` (new), `ui/episodes.js` |
| 5 | Page: workspace, filter bar, status line, statistics. Replace the `AF` severity, type and PID code; keep the channel menu, `#alarms/<channel>` links and the saved-filter key. Read old saved filters | `index.html`, `app.js:1657-2200`, `app.js:7707`, `app.js:11586` |
| 6 | Workspace and narrow layout | `ui/alarms.css` (new), `styles.css` (remove dead `.alarm-filters`, `.tl-sticky`) |
| 7 | Texts | `ui/help.js:23`, `docs/user-guide.md` |
| 8 | Old tests that assert the removed behaviour: rewrite, do not keep | `tests/r2_8/timeline/panel.test.js`, `test_panel.py`, `tests/r2_2/page/test_page.py`, `tests/r2_7/page/test_page.py` |
| 9 | Run section 5 in a real browser before the version change | |

`/ui/` is already served in both installs, so nginx and chart values need no new path. Release: web-ui on Kubernetes, the normal image on Docker.
Rollback: the previous web-ui. Old versions ignore the new fields in the saved filters.

Logic tests (node): `match` for every filter alone and combined; counts under the other filters; old saved filters; `group` with one and several channels;
`inMoment` at both edges; the moment of a bar and of an empty place; **a pointer move calls neither `setPin` nor the list render**.

## 5. Acceptance checks

Use the seeded local server (step 1), then the cluster. **Real pointer moves in at least 10 steps, real wheel events.** Calling page functions does
not count. Run A to D at 1440 x 800, 1440 x 600, 1024 x 768, 1990 x 1480 and 2560 x 1300; E at 390 x 844.

| # | Do | Pass |
|---|---|---|
| A1 | Open the page, one channel, 30 days. Do not click. Move the pointer from the burst across all charts to the list, scroll to its end | The list text is the same before, on the way and after. The last row can be read |
| A2 | Click the burst. Move slowly to the list through the lanes and then through the bitrate chart. Scroll, open the last group, open one alarm | "21 alarms" the whole time; the title's span contains the start of every alarm listed |
| A3 | After A2 move over the charts for 10 s, leave the window and return | The list and its scroll position have not changed |
| A4 | Press "Show the whole range" | All alarms are back; the time range is the same |
| A5 | Live, 15 minutes, list scrolled half way, a new alarm arrives | No row moves; "1 new - show" appears |
| A6 | Point at the burst | The card names alarms and says "Click to list these"; it stays inside the window at all four edges |
| B1 | Without scrolling, find severity, type, PID, search and the status line | All visible, also after scrolling either pane to its end |
| B2 | For each: P1 only; one technical type; PID 101; search "clock"; "Hide this type" on the constant alarm | Lanes, list, Records and CSV contain exactly the matching alarms, and the status line has the right number and a chip |
| B3 | Combine P2 + PID 103 + search "timing", then click the burst | All parts obey all four; the count is right |
| B4 | One click on "Clear filters" | Everything is shown; channel and time range are unchanged |
| B5 | Filter to nothing | The message with the number of hidden alarms and the button |
| B6 | Click a lane name twice | Only that type, then all |
| B7 | Filter, go to another page and back; reload | Filters are kept and visible as chips |
| C1 | Someone who does not know the product: "What happened on December 14, would viewers have noticed, and whom do you call?" | Answered within one minute without help |
| C2 | Read the lanes and closed groups | Plain names only, for every alarm type in the catalogue |
| D1 | Page not scrolled | Filters, all seeded lanes (scrolling the pane where needed) and at least 8 list rows at 800 px, 5 at 600 px, 20 at 1480 px |
| D2 | Scroll each pane to both ends | No row, lane or axis is covered by another element at either end |
| E1 | 390 x 844, touch: tap the burst | The list head comes into view with "21 alarms"; the status line covers no row |
| F1 | Keyboard only: filter, choose a moment, open an alarm, clear | Possible; focus is always visible |
| F2 | Over 2000 alarms in the range; filter on one PID | The filtered result is complete |
| F3 | Overview: point at a time, move to the values panel | The panel does not change until a click |
| F4 | Overview, Incidents, `#alarms/<channel>` links, zoom, pan, pinch, Back, Live | Work as in 2.8.2 |

A1, A2, A3 and B2 are release blockers.

## 6. Trade-offs and open decisions

- **Pointing no longer fills the list.** One click is needed for a moment. In return nothing races the pointer. The card covers quick looks.
- **Two panes that scroll separately** can surprise on a small laptop. The alternative is one long page with sticky parts, which caused the present problem.
- **Less space for charts** than in 2.8.2, as the list is wider. Network and link tracks are one click away.

Decisions for the user; the design assumes the recommendation:

1. **Technical alarms are shown from the start,** sorted below those viewers may notice. Today they are hidden in one list and shown in the graph. Recommended,
   because a hidden default is one reason the filter seemed broken. Alternative: start with only P1 switched on, visibly, in the filter bar.
2. **"Accept (hide on this browser)" is replaced by "Hide this type".** Accept works per channel and PID and only for alarms older than a day, and it leaves the alarm in
   the graph. "Hide this type" works everywhere and is always visible as a chip, but hides the type for all channels and PIDs shown. Alarms accepted earlier
   appear again. Recommended.
3. **The Overview graph gets the same rule** (the values panel changes on a click, not on pointing). Recommended, so that both pages behave alike.
