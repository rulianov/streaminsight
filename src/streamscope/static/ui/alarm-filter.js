// The one filter of the Alarms page (2.9.0, docs/design/release-2.9.0.md 2.3). The lanes, the history strip, the list, Records,
// CSV, the pointer card, earlier/later and the statistics all ask `match`, so they cannot disagree.
// Pure except load/save; runs in node for tests.
(function (root) {
  'use strict';
  const KEY = 'streamscope.alarmFilters';
  // 2.10.0: the filter buttons are the TR 101 290 priorities and "Other"; a row's group comes from its code (ui/tr101290.js).
  // state.severities holds 1, 2, 3 and 'other' (saved as `severities` 1 to 3 and `other`, so 2.9 still reads it).
  const GROUPS = [[1, 'P1'], [2, 'P2'], [3, 'P3'], ['other', 'Other']];
  const TIPS = {1: 'TR 101 290 priority 1: needed to decode the stream', 2: 'TR 101 290 priority 2: recommended for continuous monitoring',
    3: 'TR 101 290 priority 3: depends on the application', other: 'Alarms outside TR 101 290'};
  const groupOf = (code) => {
    const g = root.siTr?.group(code) || 'other';
    return g === 'other' ? g : Number(g[1]);
  };
  // How names are found; the page sets the channel names.
  const names = {
    alarm: (code) => root.siTr?.title(code) || root.siStatus?.alarmName(code) || code,
    channel: (id) => id,
    // Is there a stored message with `word` for this row's channel, type and PID within its time? The page asks the server.
    messaged: () => false,
  };
  const empty = () => ({severities: new Set(), types: new Set(), hidden: new Set(), pid: '', text: ''});
  const hex = (n) => '0x' + Number(n).toString(16).padStart(4, '0');

  // Every word must match: number, names, code, extra words, group, PID, channel or a stored message.
  function found(row, text) {
    return root.siTr.words(text).every((w) =>
      root.siTr.wordMatches(row, w, names.channel(row.stream_id), [row.last_message ?? row.message ?? '']) ||
      (root.siTr.searchesMessages(w) && names.messaged(row, w)));
  }
  // `except`: 'severity' | 'type' | 'pid' leaves that filter out (for its own counts).
  function match(row, state, {except} = {}) {
    if (except !== 'severity' && state.severities.size && !state.severities.has(groupOf(row.code))) return false;
    if (except !== 'type' && state.types.size && !state.types.has(row.code)) return false;
    if (state.hidden.has(row.code)) return false;
    if (except !== 'pid' && state.pid !== '' && (state.pid === 'none' ? row.pid != null : row.pid !== state.pid)) return false;
    return !state.text.trim() || found(row, state.text);
  }
  const add = (map, key, n) => map.set(key, (map.get(key) || 0) + n);
  function counts(rows, state) {
    const out = {severity: new Map(), type: new Map(), pid: new Map(), shown: 0, total: 0};
    for (const row of rows) {
      const n = row.alarms || 1;        // a row of the compact list can stand for several joined alarms
      out.total += n;
      if (match(row, state)) out.shown += n;
      if (match(row, state, {except: 'severity'})) add(out.severity, groupOf(row.code), n);
      if (match(row, state, {except: 'type'})) add(out.type, row.code, n);
      if (match(row, state, {except: 'pid'})) add(out.pid, row.pid == null ? 'none' : row.pid, n);
    }
    return out;
  }
  // The four group buttons: all on at the start; a click on one shows only that, further clicks add or remove.
  function toggleSeverity(state, p) {
    const set = state.severities;
    if (!set.size) set.add(p);
    else if (set.has(p)) set.delete(p);
    else set.add(p);
    if (set.size === GROUPS.length) set.clear();
    return state;
  }
  const pidLabel = (pid) => (pid === 'none' ? 'Whole stream (no PID)' : `PID ${pid}`);
  // One chip per active filter; `key` is what `remove` takes.
  function chips(state) {
    const out = [];
    if (state.text.trim()) out.push({key: 'text', label: `Search: “${state.text.trim()}”`});
    if (state.severities.size)
      out.push({key: 'severity', label: 'Only ' + GROUPS.filter(([p]) => state.severities.has(p)).map(([, w]) => w).join(' + ')});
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
  // The same filter as query parameters of /api/alarms/{records,export.csv}; there they all apply together.
  function serverParams(state, channelIds = []) {
    const out = {};
    if (state.severities.size) out.groups = GROUPS.filter(([p]) => state.severities.has(p)).map(([p]) => (p === 'other' ? p : 'P' + p)).join(',');
    if (state.types.size) out.codes = [...state.types].sort().join(',');
    if (state.hidden.size) out.exclude_codes = [...state.hidden].sort().join(',');
    if (state.pid !== '') out.pid = String(state.pid);
    const words = root.siTr.words(state.text).slice(0, 10);
    if (words.length) {
      out.q = words.join(' ').slice(0, 200);
      const named = words.map((w, i) => {
        const ids = channelIds.filter((id) => root.siTr.startsWord(names.channel(id), w));
        return ids.length ? `${i}:${ids.join(',')}` : '';
      }).filter(Boolean);
      if (named.length) out.q_streams = named.join(';');
    }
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
    const severities = [...state.severities].filter((p) => p !== 'other'), types = [...state.types];
    const other = state.severities.has('other');
    // priorities / codes are what a rolled-back 2.8 page reads (there they are alternatives, so never both)
    return {v: 2, inputs: [...inputs], severities, other, types, hidden: [...state.hidden], pid: state.pid,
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
      if (p.other) state.severities.add('other');
      state.types = new Set(list(p.types));
      state.hidden = new Set(list(p.hidden));
    } else {
      const groups = list(p.priorities).map(Number), codes = list(p.codes);
      if (codes.length) {state.types = new Set(codes); legacy = groups;}
      else state.severities = new Set(groups);
    }
    if (state.severities.size >= GROUPS.length) state.severities.clear();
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
  const api = {GROUPS, TIPS, groupOf, names, empty, match, counts, toggleSeverity, chips, remove, clear, serverParams, forSpans, forRecords,
    pidLabel, toSaved, fromSaved, expand, load, save};
  root.siAlarmFilter = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window === 'undefined' ? globalThis : window);
