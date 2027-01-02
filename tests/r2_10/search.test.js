'use strict';
// 2.10.0: the search rules of the page give the same answers as tr101290.py. Run by test_search.py.
const test = require('node:test');
const assert = require('node:assert');
const STATIC = '../../src/streamscope/static/ui/';
const catalog = require(STATIC + 'alarm-catalog.json');
globalThis.siStatus = {catalog: () => catalog, alarmName: (code) => catalog.alarms[code]?.name || code};
require(STATIC + 'tr101290.js');
const F = require(STATIC + 'alarm-filter.js');
const L = require(STATIC + 'alarm-list.js');
const {cases} = require('./fixtures/search.json');

test('every case of the fixture', () => {
  for (const c of cases)
    for (const [list, want] of [[c.yes, true], [c.no, false]])
      for (const text of list) assert.strictEqual(siTr.matches(c.row, text, c.channel, c.messages), want, `${c.row.code}: ${text}`);
});

const row = (code, over) => ({stream_id: 'ch-a', code, pid: 101, priority: 1, class: 'technical', start: 100, end: 120,
  active: false, duration_s: 20, records: 1, alarms: 1, ...over});

test('sections are P1, P2, P3 and Other; joined alarms count as many', () => {
  const rows = [row('NO_SIGNAL'), row('CC_ERROR', {alarms: 3}), row('PTS_ERROR', {priority: 2}), row('SDT_ERROR', {priority: 3})];
  assert.deepStrictEqual(L.group(rows).map((s) => [s.cls, s.title]),
    [['P1', 'Priority 1'], ['P2', 'Priority 2'], ['P3', 'Priority 3'], ['other', 'Other alarms']]);
  const counts = F.counts(rows, F.empty());
  assert.deepStrictEqual([counts.total, counts.severity.get(1), counts.severity.get('other')], [6, 3, 1]);
  assert.deepStrictEqual([...F.toggleSeverity(F.empty(), 'other').severities], ['other']);
});

test('the filter is sent to the server and saved as 2.9 can read it', () => {
  F.names.channel = (id) => ({'ch-a': 'Test A', 'ch-b': 'Test BB'})[id] || id;
  const state = Object.assign(F.empty(), {severities: new Set([1, 'other']), hidden: new Set(['PAT_ERROR']), pid: 'none', text: 'cc bb'});
  assert.deepStrictEqual(F.serverParams(state, ['ch-a', 'ch-b']),
    {groups: 'P1,other', exclude_codes: 'PAT_ERROR', pid: 'none', q: 'cc bb', q_streams: '1:ch-b'});
  const saved = F.toSaved(state, new Set());
  assert.deepStrictEqual([saved.severities, saved.other], [[1], true]);
  assert.deepStrictEqual([...F.fromSaved(JSON.parse(JSON.stringify(saved))).state.severities], [1, 'other']);
});

test('a word found only in a stored message, as the server reports it', () => {
  F.names.messaged = (r, w) => r.code === 'CC_ERROR' && w === 'burst';
  const state = Object.assign(F.empty(), {text: 'burst'});
  assert.deepStrictEqual([row('CC_ERROR'), row('PAT_ERROR')].map((r) => F.match(r, state)), [true, false]);
});
