// ETSI TR 101 290 grouping, badges and the search rules (2.10.0, docs/design/release-2.10.0.md sections 2 to 4).
// The same functions as tr101290.py; tests/r2_10/fixtures/search.json is run by both. The table is the `tr101290` part of
// alarm-catalog.json, loaded by ui/status.js. P1, P2 and P3 come from the alarm code only, never from a stored priority.
(function (root) {
  'use strict';
  const NUMBER_WORD = /^\d\.\d{1,2}[abc]?$/;
  const ALIASES = {SYNC_BYTE_ERROR: 'TS_SYNC_LOSS', PCR_INTERVAL_40MS: 'PCR_REPETITION_ERROR', TABLE_CRC_ERROR: 'CRC_ERROR'};
  const TIMING_INDICATORS = {PCR_REPETITION: '2.3a', PCR_DISCONTINUITY: '2.3b', PCR_ACCURACY: '2.4', PTS_REPETITION: '2.5',
    BUFFER_UNDERFLOW: '3.3', BUFFER_OVERFLOW_RISK: '3.10'};
  const GROUP_WORDS = {1: 'needed to decode the stream', 2: 'recommended for continuous monitoring', 3: 'depends on the application'};
  const ORDER = {P1: 0, P2: 1, P3: 2, other: 3};
  let seen = null, map = new Map();
  const catalog = () => root.siStatus?.catalog?.() || null;
  const indicators = () => catalog()?.tr101290?.indicators || [];
  function byCode() {
    const c = catalog();
    if (c !== seen) {
      seen = c;
      map = new Map(indicators().filter((r) => r.code).map((r) => [r.code, r]));
    }
    return map;
  }
  const indicator = (code) => byCode().get(code) || null;
  const number = (code) => indicator(code)?.no || null;
  const group = (code) => (indicator(code) ? 'P' + indicator(code).priority : 'other');
  const label = (code) => (group(code) === 'other' ? 'Other' : group(code));
  const rank = (code) => ORDER[group(code)];
  const title = (code, variant) => {
    const row = indicator(code);
    return row ? `${row.no} ${row.name}` : root.siStatus?.alarmName(code, variant) || code;
  };
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'})[c]);
  // P1/P2/P3 for a TR code; "Other" is neutral, filled when the urgency is critical.
  function badge(code, urgency) {
    const g = group(code);
    if (g !== 'other') return `<span class="priority ${g.toLowerCase()}" title="TR 101 290 priority ${g[1]}: ${GROUP_WORDS[g[1]]}">${g}</span>`;
    return `<span class="priority other${Number(urgency) === 1 ? ' critical' : ''}" title="Outside TR 101 290${Number(urgency) === 1 ? ', critical' : ''}">Other</span>`;
  }
  // A timing check of the TS Analyzer (PCR_REPETITION, BUFFER_UNDERFLOW ...): its indicator, if it is one.
  const timingIndicator = (code) => indicators().find((r) => r.no === TIMING_INDICATORS[code]) || null;
  function timingBadge(code, urgency) {
    const row = timingIndicator(code);
    return row ? `<span class="priority p${row.priority}" title="TR 101 290 ${row.no} ${esc(row.name)}">P${row.priority}</span>`
      : badge('', urgency);
  }
  // Number and standard name first, the plain name second; the code in small print.
  function nameHtml(code, variant) {
    const row = indicator(code);
    if (!row) return root.siStatus?.nameHtml(code, variant) || esc(code);
    const plain = root.siStatus?.alarmName(code, variant) || '';
    return `<span class="alarm-name">${esc(row.no)} ${esc(row.name)}</span> <span class="alarm-plain">${esc(plain)}</span> <small class="code">${esc(code)}</small>`;
  }

  // ------------------------------------------------------------------ search
  const words = (text) => String(text || '').toLowerCase().split(/\s+/).filter(Boolean);
  const cache = new Map();
  function wordRe(word) {
    let re = cache.get(word);
    if (!re) {
      const start = /^[\p{L}\p{N}]/u.test(word) ? '(?<![\\p{L}\\p{N}])' : '';
      cache.set(word, (re = new RegExp(start + word.replace(/[.*+?^${}()|[\]\\]/g, '\\$&'), 'iu')));
      if (cache.size > 500) cache.delete(cache.keys().next().value);
    }
    return re;
  }
  const startsWord = (text, word) => !!text && wordRe(word).test(text);
  const searchesMessages = (word) => word.length >= 3 && !NUMBER_WORD.test(word);
  function codeTexts(code) {
    const entry = catalog()?.alarms?.[code] || {}, row = indicator(code);
    return [code, entry.name, entry.search, ...Object.values(entry.variants || {}).map((v) => v.name), row?.indicator, row?.name].filter(Boolean);
  }
  const matched = new Map();    // `code word` -> answer, for the catalogue loaded now
  let matchedFor = null;
  function codeMatches(code, word) {
    if (matchedFor !== catalog()) {matched.clear(); matchedFor = catalog();}
    const key = code + ' ' + word;
    let hit = matched.get(key);
    if (hit === undefined) {
      if (matched.size > 5000) matched.clear();
      matched.set(key, (hit = codeMatchesNow(code, word)));
    }
    return hit;
  }
  function codeMatchesNow(code, word) {
    if (NUMBER_WORD.test(word)) {
      const row = indicator(code);
      return !!row && (word === row.no || row.old.includes(word));
    }
    if (['p1', 'p2', 'p3', 'other'].includes(word) && group(code).toLowerCase() === word) return true;
    return codeTexts(code).some((t) => startsWord(t, word));
  }
  function pidOfWord(word) {
    const value = /^\d+$/.test(word) ? Number(word) : /^0x[0-9a-f]+$/.test(word) ? parseInt(word.slice(2), 16) : null;
    return value === null || value > 0x1fff ? null : value;
  }
  function wordMatches(row, word, channelName = '', messages = []) {
    if (codeMatches(row.code, word)) return true;
    if (row.pid != null && (word === 'pid' || pidOfWord(word) === row.pid)) return true;
    if (startsWord(channelName, word) || startsWord(String(row.stream_id ?? ''), word)) return true;
    return searchesMessages(word) && messages.some((m) => startsWord(m, word));
  }
  const matches = (row, text, channelName, messages) => words(text).every((w) => wordMatches(row, w, channelName, messages));

  root.siTr = {ALIASES, TIMING_INDICATORS, ORDER, indicators, indicator, number, group, label, rank, title, badge, nameHtml,
    timingIndicator, timingBadge, words, startsWord, searchesMessages, codeMatches, pidOfWord, wordMatches, matches};
})(typeof window === 'undefined' ? globalThis : window);
