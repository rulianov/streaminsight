// The one filter of the Alarms page (2.9.0, docs/design/release-2.9.0.md 2.3). The lanes, the history strip, the list, Records,
// CSV, the pointer card, earlier/later and the statistics all ask `match`, so they cannot disagree.
// Pure except load/save; runs in node for tests.
(function (root) {
  'use strict';
  const KEY = 'streamscope.alarmFilters';
  const SEVERITIES = [[1, 'Serious'], [2, 'Timing'], [3, 'Minor']];
  // How names are found; the page sets the channel names.
  const names = {
    alarm: (code) => root.siStatus?.alarmName(code) || code,
    channel: (id) => id,
  };
  const empty = () => ({severities: new Set(), types: new Set(), hidden: new Set(), pid: '', text: ''});
  const hex = (n) => '0x' + Number(n).toString(16).padStart(4, '0');

  // Name, code, PID (decimal or hex), channel, last message.
  function haystack(row) {
    const pid = row.pid == null ? '' : `pid ${row.pid}\n${hex(row.pid)}\n0x${Number(row.pid).toString(16)}`;
    return [names.alarm(row.code), row.code, pid, names.channel(row.stream_id), row.stream_id, row.last_message ?? row.message ?? '']
      .join('\n').toLowerCase();
  }
  // `except`: 'severity' | 'type' | 'pid' leaves that filter out (for its own counts).
  function match(row, state, {except} = {}) {
    if (except !== 'severity' && state.severities.size && !state.severities.has(row.priority)) return false;
    if (except !== 'type' && state.types.size && !state.types.has(row.code)) return false;
    if (state.hidden.has(row.code)) return false;
    if (except !== 'pid' && state.pid !== '' && (state.pid === 'none' ? row.pid != null : row.pid !== state.pid)) return false;
    const term = state.text.trim().toLowerCase();
    return !term || haystack(row).includes(term);
  }
  const add = (map, key) => map.set(key, (map.get(key) || 0) + 1);
  function counts(rows, state) {
    const out = {severity: new Map(), type: new Map(), pid: new Map(), shown: 0, total: rows.length};
    for (const row of rows) {
      if (match(row, state)) out.shown++;
      if (match(row, state, {except: 'severity'})) add(out.severity, row.priority);
      if (match(row, state, {except: 'type'})) add(out.type, row.code);
      if (match(row, state, {except: 'pid'})) add(out.pid, row.pid == null ? 'none' : row.pid);
    }
    return out;
  }
  // The three severity buttons: all on at the start; a click on one shows only that, further clicks add or remove.
  function toggleSeverity(state, p) {
    const set = state.severities;
    if (!set.size) set.add(p);
    else if (set.has(p)) set.delete(p);
    else set.add(p);
    if (set.size === SEVERITIES.length) set.clear();
    return state;
  }
  const pidLabel = (pid) => (pid === 'none' ? 'Whole stream (no PID)' : `PID ${pid}`);
  // One chip per active filter; `key` is what `remove` takes.
  function chips(state) {
    const out = [];
    if (state.text.trim()) out.push({key: 'text', label: `Search: “${state.text.trim()}”`});
    if (state.severities.size)
      out.push({key: 'severity', label: 'Only ' + SEVERITIES.filter(([p]) => state.severities.has(p)).map(([p, w]) => `P${p} ${w}`).join(' + ')});
    for (const code of [...state.types].sort()) out.push({key: 'type:' + code, label: `Type: ${names.alarm(code)}`});
    if (state.pid !== '') out.push({key: 'pid', label: pidLabel(state.pid)});
    for (const code of [...state.hidden].sort()) out.push({key: 'hidden:' + code, label: `Hidden: ${names.alarm(code)}`});
    return out;
  }
  function remove(state, key) {
    const [kind, value] = key.split(/:(.*)/);
    if (kind === 'text') state.text = '';
    else if (kind === 'severity') state.severities.clear();
    else if (kind === 'pid') state.pid = '';
    else if (kind === 'type') state.types.delete(value);
    else if (kind === 'hidden') state.hidden.delete(value);
    return state;
  }
  function clear(state) {
    state.severities.clear();
    state.types.clear();
    state.hidden.clear();
    state.pid = '';
    state.text = '';
    return state;
  }
  // What the server can filter, for an answer that was cut. It treats `priorities` and `codes` as alternatives, so only
  // `codes` is sent, already narrowed by severity. codes: [{code, priority}] known to the page. The text stays in the page.
  function serverParams(state, codes) {
    const out = {};
    if (state.severities.size || state.types.size || state.hidden.size) {
      const known = new Map(codes.map((c) => [c.code, c.priority]));
      for (const code of state.types) if (!known.has(code)) known.set(code, null);
      const wanted = [...known].filter(([code, p]) => (!state.severities.size || p == null || state.severities.has(p)) &&
        (!state.types.size || state.types.has(code)) && !state.hidden.has(code)).map(([code]) => code);
      out.codes = wanted.sort().join(',') || '-'; // none: '-' matches nothing, an empty list would match everything
    }
    if (typeof state.pid === 'number') out.pid = String(state.pid);
    return out;
  }
  /* Lanes, strip and records carry no "last message" (or another one) than the alarm in the list. So they follow the
     alarm they belong to: the ones of the same channel, type and PID that overlap them; without one, their own fields. */
  function follower(state, alarms, timesOf) {
    const byKey = new Map(), key = (r) => `${r.stream_id}|${r.code}|${r.pid ?? ''}`;
    for (const a of alarms || []) (byKey.get(key(a)) || byKey.set(key(a), []).get(key(a))).push(a);
    return (row) => {
      const [from, to] = timesOf(row);
      const mine = (byKey.get(key(row)) || []).filter((a) => a.start <= to && (a.end ?? Infinity) >= from);
      return mine.length ? mine.some((a) => match(a, state)) : match(row, state);
    };
  }
  const forSpans = (state, alarms) => follower(state, alarms, (s) => [s.start, s.end]);
  const forRecords = (state, alarms) => follower(state, alarms, (r) => [r.ts, r.ts]);

  /* ---- saved in the browser: channel, severity, type, PID, hidden types. Search and moment are not saved. */
  function toSaved(state, inputs) {
    const severities = [...state.severities], types = [...state.types];
    // priorities / codes are what a rolled-back 2.8 page reads (there they are alternatives, so never both)
    return {v: 2, inputs: [...inputs], severities, types, hidden: [...state.hidden], pid: state.pid,
      priorities: types.length ? [] : severities, codes: types};
  }
  // `legacy`: priority groups of a 2.8 filter that also named types; `expand` turns them into types once the codes are known.
  function fromSaved(saved) {
    const p = saved && typeof saved === 'object' ? saved : {};
    const list = (v) => (Array.isArray(v) ? v : []);
    const state = empty();
    const inputs = new Set(list(p.inputs).length ? p.inputs : p.stream ? [p.stream] : []);
    let legacy = [];
    if (p.v === 2) {
      state.severities = new Set(list(p.severities).map(Number));
      state.types = new Set(list(p.types));
      state.hidden = new Set(list(p.hidden));
    } else {
      const groups = list(p.priorities).map(Number), codes = list(p.codes);
      if (codes.length) {state.types = new Set(codes); legacy = groups;}
      else state.severities = new Set(groups);
    }
    if (state.severities.size >= SEVERITIES.length) state.severities.clear();
    const pid = p.pid;
    state.pid = pid === 'none' ? 'none' : pid === '' || pid == null || !Number.isFinite(+pid) ? '' : +pid;
    return {state, inputs, legacy};
  }
  function expand(state, legacy, codes) {
    for (const c of codes) if (legacy.includes(c.priority)) state.types.add(c.code);
    return state;
  }
  function load() {
    try {
      return fromSaved(JSON.parse(root.localStorage.getItem(KEY) || '{}'));
    } catch {
      return fromSaved({});
    }
  }
  function save(state, inputs) {
    try {
      root.localStorage.setItem(KEY, JSON.stringify(toSaved(state, inputs)));
    } catch {
      /* storage blocked: the filter lasts until the page is reloaded */
    }
  }
  const api = {SEVERITIES, names, empty, match, counts, toggleSeverity, chips, remove, clear, serverParams, forSpans, forRecords,
    pidLabel, toSaved, fromSaved, expand, load, save};
  root.siAlarmFilter = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window === 'undefined' ? globalThis : window);
