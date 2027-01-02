"""TR 101 290 table checks beyond PAT and PMT: CAT (2.6) and the DVB service information tables (3.1, 3.2, 3.5 to 3.8).
2.10.0, docs/design/release-2.10.0.md sections 2 and 6. Used by analyzer.TsAnalyzer for live inputs and for files.

It sees every complete section of PIDs 1 and 16 to 20 and is ticked once per second of stream time, so it costs nothing on
the packets of video and audio. Errors are reported through ``analyzer._error``; times are seconds on the analyzer's table
clock (the stream's clock; arrival time when a live input has no PCR).

DVB rules: a missing NIT, EIT or TDT is an error only in the "dvb" PSI profile and only once any of the three was seen (a
stream with only an SDT comes from an encoder, not from a DVB multiplexer). Interval and wrong-table checks need the table to
be there, so they apply in both profiles; "two within 25 ms" only in the "dvb" profile. A missing SDT stays in the analyzer.
"""
from __future__ import annotations

from typing import Any

ST = 0x72                                   # stuffing table: may be on every SI PID
# PID -> table_ids that may occur on it; anything else is the indicator of that PID.
ALLOWED: dict[int, frozenset[int]] = {
    0x01: frozenset({0x01}),
    0x10: frozenset({0x40, 0x41, ST}),
    0x11: frozenset({0x42, 0x46, 0x4A, ST}),
    0x12: frozenset({*range(0x4E, 0x70), ST}),
    0x13: frozenset({0x71, ST}),
    0x14: frozenset({0x70, ST, 0x73}),
}
WRONG_TABLE = {0x01: "CAT_error", 0x10: "NIT_actual_error", 0x11: "SDT_error", 0x12: "EIT_actual_error",
               0x13: "RST_error", 0x14: "TDT_error"}
NO_CRC = frozenset({0x70, 0x71, ST})        # TDT, RST and ST have no CRC (TOT, 0x73, has one)
# ETSI TS 101 211 4.4: how late a table may come back (3.2); EIT schedule is a recommendation and not checked.
SI_LIMITS_S = {0x40: 10.0, 0x41: 10.0, 0x4A: 10.0, 0x42: 2.0, 0x46: 10.0, 0x4E: 2.0, 0x4F: 20.0, 0x70: 30.0, 0x73: 30.0}
OTHER_LIMITS_S = {0x41: (10.0, "NIT_other_error"), 0x46: (10.0, "SDT_other_error"), 0x4F: (10.0, "EIT_other_error")}
CLOSE_TABLES = {0x40: "NIT_actual_error", 0x42: "SDT_error", 0x4E: "EIT_actual_error", 0x70: "TDT_error", 0x71: "RST_error"}
CLOSE_S = 0.025
CLOSE_REPEAT_S = 60.0
CAT_LIMIT_S = 5.0
MAX_ENTRIES = 2000
FORGET_S = 300.0                            # a service that left the stream is forgotten


class SiMonitor:
    def __init__(self, analyzer: Any) -> None:
        self.analyzer = analyzer
        self.seen_tables: set[int] = set()      # table_ids ever received
        self.dvb = False                        # a NIT, EIT or TDT was received
        # state of the analyzer's checks, kept here and not on the analyzer (see TsAnalyzer.__init__); reset() keeps it
        # table clock (TsAnalyzer.si_time): the analysis clock, or arrival time while a live input has no main PCR
        self.last = 0.0
        self.offset = 0.0
        self.arrival: tuple[float, float] | None = None
        self.checked = 0.0
        # TR 101 290 sync: wrong bytes in a row, the good-packet count at the last one, and whether sync is lost
        self.bad_run = 0
        self.bad_at = -1
        self.sync_lost = False
        self.es_seen: dict[int, float] = {}          # files: video/audio PID -> clock of its last packet
        self.lead_bad: dict[tuple[str, int | None], float] = {}
        self.accuracy: tuple[Any] | None = None
        self.reset()

    def reset(self) -> None:
        """A reconnect, a receiver start or a gap of the whole stream: nothing is judged across it."""
        self.entries: dict[tuple, float] = {}           # (pid, table_id, extension, section) -> last time
        self.late: dict[tuple, int] = {}                # entry -> intervals in a row over the limit
        self.table_last: dict[int, float] = {}          # table_id -> last time
        self.group_last: dict[tuple, float] = {}        # (table_id, extension) -> last time
        self.close_reported: dict[int, float] = {}
        self.services: dict[int, float] = {}            # EIT actual: service_id -> first seen
        self.absent: dict[Any, list[float]] = {}        # condition -> [bad looks in a row, last report]
        self.since: float | None = None                 # the DVB tables are expected from here
        self.started: float | None = None
        self.ticked: float | None = None
        self.scrambled = 0

    # ------------------------------------------------------------ sections
    def section(self, pid: int, section: bytes, now: float, clocked: bool) -> None:
        table_id = section[0]
        if table_id == ST:
            return
        self.seen_tables.add(table_id)
        if table_id in (0x40, 0x41, 0x70, 0x73) or 0x4E <= table_id <= 0x6F:
            self.dvb = True
        self.table_last[table_id] = now
        # EN 300 468 5.1.4: the 25 ms apply to sections of one table_id and extension (another service may follow at once)
        group = (table_id, int.from_bytes(section[3:5], "big") if section[1] & 0x80 and len(section) >= 8 else None)
        previous = self.group_last.get(group)
        if group in self.group_last or len(self.group_last) < MAX_ENTRIES:
            self.group_last[group] = now
        if (clocked and previous is not None and table_id in CLOSE_TABLES and self.analyzer.psi_profile == "dvb"
                and 0 <= now - previous < CLOSE_S and now - self.close_reported.get(table_id, -CLOSE_REPEAT_S) >= CLOSE_REPEAT_S):
            self.close_reported[table_id] = now
            self.analyzer._error(CLOSE_TABLES[table_id], pid)
        if table_id not in SI_LIMITS_S:
            return
        long_form = bool(section[1] & 0x80) and len(section) >= 8
        extension = int.from_bytes(section[3:5], "big") if long_form else None
        key = (pid, table_id, extension, section[6] if long_form else None)
        if table_id == 0x4E and extension is not None:
            self.services.setdefault(extension, now)
        last = self.entries.get(key)
        if last is None and len(self.entries) >= MAX_ENTRIES:
            return
        self.entries[key] = now
        if last is None:
            return
        if now - last <= SI_LIMITS_S[table_id] and (table_id not in OTHER_LIMITS_S or now - last <= OTHER_LIMITS_S[table_id][0]):
            self.late.pop(key, None)
            return
        run = self.late[key] = self.late.get(key, 0) + 1
        if run < 2:
            return
        if now - last > SI_LIMITS_S[table_id]:
            self.analyzer._error("SI_repetition_error", pid)
        other = OTHER_LIMITS_S.get(table_id)
        if other and now - last > other[0]:
            self.analyzer._error(other[1], pid)

    # ------------------------------------------------------------ once a second
    def tick(self, now: float) -> None:
        if self.started is None:
            self.started = now
            self.ticked = now
            self.scrambled = sum(self.analyzer.pid_scrambled.values())
            return
        if now - self.ticked < 1.0:
            return
        self.ticked = now
        scrambled = sum(self.analyzer.pid_scrambled.values())
        arriving, self.scrambled = scrambled > self.scrambled, scrambled
        if arriving:
            self._absent("cat", self.table_last.get(0x01), self.started, now, CAT_LIMIT_S, "CAT_error", 0x01)
        else:
            self.absent.pop("cat", None)
        for key, last in list(self.entries.items()):
            if now - last > FORGET_S:
                del self.entries[key]
                self.late.pop(key, None)
        self._eit_pf(now)
        if self.analyzer.psi_profile != "dvb" or not self.dvb:
            return
        if self.since is None:
            self.since = now
        self._absent("nit", self.table_last.get(0x40), self.since, now, 10.0, "NIT_actual_error", 0x10)
        self._absent("tdt", self.table_last.get(0x70), self.since, now, 30.0, "TDT_error", 0x14)
        if not self.services:
            self._absent("eit", self.table_last.get(0x4E), self.since, now, 2.0, "EIT_actual_error", 0x12)
            return
        # present (section 0) and following (section 1) of every service, reported once per look
        due = False
        for service, first in list(self.services.items()):
            for number in (0, 1):
                last = self.entries.get((0x12, 0x4E, service, number))
                if last is None and now - first > FORGET_S and (0x12, 0x4E, service, 1 - number) not in self.entries:
                    self.services.pop(service, None)
                    break
                due |= self._overdue(("eit", service, number), last, max(first, self.since), now, 2.0)
        if due:
            self.analyzer._error("EIT_actual_error", 0x12)

    def _eit_pf(self, now: float) -> None:
        """3.6c: only one of present and following exists."""
        due = False
        for service, first in self.services.items():
            have = [(0x12, 0x4E, service, number) in self.entries for number in (0, 1)]
            if have[0] != have[1]:
                due |= self._overdue(("pf", service), None, first, now, 2.0)
            else:
                self.absent.pop(("pf", service), None)
        if due:
            self.analyzer._error("EIT_PF_error", 0x12)

    def _overdue(self, condition: Any, last: float | None, start: float, now: float, limit: float) -> bool:
        """Absent for `limit`, twice in a row; then once per `limit` while it stays absent."""
        seen = start if last is None else max(last, start)
        state = self.absent.get(condition)
        if state is not None and seen > state[1]:
            state = None                                    # it came back since the last report
        reference = seen if state is None or state[0] < 2 else state[1]
        if now - reference <= limit:
            if state is None or state[0] < 2:
                self.absent.pop(condition, None)
            return False
        if state is None:
            self.absent[condition] = [1, seen]
            return False
        state[0], state[1] = 2, now
        return True

    def _absent(self, condition: str, last: float | None, start: float, now: float, limit: float, code: str, pid: int) -> None:
        if self._overdue(condition, last, start, now, limit):
            self.analyzer._error(code, pid)

    # ------------------------------------------------------------ what is not checked
    def states(self) -> dict[str, str]:
        """TR 101 290 numbers that do not apply to this stream as it is."""
        seen = self.seen_tables
        expected = self.analyzer.psi_profile == "dvb" and self.dvb
        eit = expected or 0x4E in seen
        used = {"3.1a": expected or 0x40 in seen, "3.1b": 0x41 in seen, "3.2": self.dvb or 0x42 in seen,
                "3.5a": self.analyzer.psi_profile == "dvb" or 0x42 in seen, "3.5b": 0x46 in seen, "3.6a": eit,
                "3.6b": 0x4F in seen, "3.6c": 0x4E in seen, "3.7": 0x71 in seen, "3.8": expected or 0x70 in seen}
        return {number: "not_in_stream" for number, present in used.items() if not present}
