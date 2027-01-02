'use strict';
// 2.9.0: the one filter, the one list and the moment. Run by test_filter.py, or: node --test tests/r2_9/filter.test.js
const test = require('node:test');
const assert = require('node:assert');
const fs = require('fs');
const path = require('path');
const STATIC = '../../src/streamscope/static/';
// 2.10.0: groups, numbers and the search rules come from ui/tr101290.js and the catalogue.
const catalog = require(STATIC + 'ui/alarm-catalog.json');
globalThis.siStatus = {catalog: () => catalog, alarmName: (code) => catalog.alarms[code]?.name || code};
require(STATIC + 'ui/tr101290.js');
require(STATIC + 'ui/episodes.js');
const F = require(STATIC + 'ui/alarm-filter.js');
const L = require(STATIC + 'ui/alarm-list.js');
const TL = require(STATIC + 'timeline.js');

F.names.channel = (id) => ({'ch-a': 'Test A', 'ch-b': 'Test BB'})[id] || id;

const row = (over) => ({stream_id: 'ch-a', code: 'CC_ERROR', pid: 101, priority: 1, class: 'viewer', start: 100, end: 120, active: false,
  duration_s: 20, records: 1, last_message: 'discontinuity', ...over});
const rows = [row(), row({code: 'PCR_REPETITION_ERROR', priority: 2, class: 'technical', pid: 103}), row({code: 'PAT_ERROR', pid: 0}),
  row({code: 'PCR_REPETITION_ERROR', priority: 2, class: 'technical', pid: null, stream_id: 'ch-b'})];
const state = (over) => Object.assign(F.empty(), over);
const shown = (s) => rows.map((r, i) => (F.match(r, s) ? i : null)).filter((i) => i !== null);

test('each filter alone', () => {
  assert.deepStrictEqual(shown(state()), [0, 1, 2, 3]);
  assert.deepStrictEqual(shown(state({severities: new Set([1])})), [0, 2]);
  assert.deepStrictEqual(shown(state({types: new Set(['PCR_REPETITION_ERROR'])})), [1, 3]);
  assert.deepStrictEqual(shown(state({hidden: new Set(['PCR_REPETITION_ERROR'])})), [0, 2]);
  assert.deepStrictEqual(shown(state({pid: 101})), [0]);
  assert.deepStrictEqual(shown(state({pid: 0})), [2]);
  assert.deepStrictEqual(shown(state({pid: 'none'})), [3]);
  for (const [text, want] of [['clock', [1, 3]], ['cc_error', [0]], ['test bb', [3]], ['0x0067', [1]], ['pid 101', [0]], ['nothing', []]])
    assert.deepStrictEqual(shown(state({text})), want, text);
});

test('filters combine, and each is a chip that can be removed', () => {
  const s = state({severities: new Set([2]), pid: 103, text: 'clock', types: new Set(['PCR_REPETITION_ERROR']), hidden: new Set(['PAT_ERROR'])});
  assert.deepStrictEqual(shown(s), [1]);
  assert.deepStrictEqual(F.chips(s).map((c) => c.key), ['text', 'severity', 'type:PCR_REPETITION_ERROR', 'pid', 'hidden:PAT_ERROR']);
  for (const c of F.chips(s)) F.remove(s, c.key);
  assert.deepStrictEqual(shown(s), [0, 1, 2, 3]);
  assert.deepStrictEqual(shown(F.clear(state({pid: 101, text: 'x', hidden: new Set(['CC_ERROR'])}))), [0, 1, 2, 3]);
});

test('counts are taken under the other filters', () => {
  const c = F.counts(rows, state({severities: new Set([2]), pid: 103}));
  assert.deepStrictEqual([c.shown, c.total], [1, 4]);
  assert.deepStrictEqual([...c.severity], [[2, 1]]);
  assert.deepStrictEqual([...c.type], [['PCR_REPETITION_ERROR', 1]]);
  assert.deepStrictEqual([...c.pid].sort(), [[103, 1], ['none', 1]].sort());
});

test('the priority buttons: one click shows only that, all four are the same as none', () => {
  const s = state();
  assert.deepStrictEqual([...F.toggleSeverity(s, 1).severities], [1]);
  F.toggleSeverity(s, 2);
  assert.deepStrictEqual([...s.severities], [1, 2]);
  F.toggleSeverity(s, 3);
  assert.strictEqual(F.toggleSeverity(s, 'other').severities.size, 0);
});

test('old saved filters are read; search is not saved', () => {
  const old = F.fromSaved({stream: 'ch-a', priorities: ['1'], codes: [], pid: '101'});
  assert.deepStrictEqual([[...old.inputs], [...old.state.severities], old.state.pid], [['ch-a'], [1], 101]);
  const mixed = F.fromSaved({inputs: ['ch-b'], priorities: [1], codes: ['PCR_REPETITION_ERROR']});
  F.expand(mixed.state, mixed.legacy, [{code: 'CC_ERROR', priority: 1}, {code: 'PCR_REPETITION_ERROR', priority: 2}]);
  assert.deepStrictEqual([...mixed.state.types].sort(), ['CC_ERROR', 'PCR_REPETITION_ERROR']);
  const saved = F.toSaved(state({severities: new Set([2]), hidden: new Set(['PAT_ERROR']), text: 'x'}), new Set(['ch-a']));
  assert.ok(!('text' in saved));
  const back = F.fromSaved(JSON.parse(JSON.stringify(saved)));
  assert.deepStrictEqual([[...back.state.severities], [...back.state.hidden], back.state.text], [[2], ['PAT_ERROR'], '']);
});

test('one group per type, and per channel when several are shown; P1 first', () => {
  const one = L.group(rows);
  assert.deepStrictEqual(one.map((s) => [s.cls, s.groups.map((g) => g.code)]),
    [['P1', ['CC_ERROR', 'PAT_ERROR']], ['P2', ['PCR_REPETITION_ERROR']]]);
  assert.strictEqual(one[1].groups[0].rows.length, 2);
  assert.strictEqual(L.group(rows, {many: true})[1].groups.length, 2);
});

test('a moment takes what overlaps it, both edges included; one still going lasts until now', () => {
  const list = [row({start: 10, end: 20}), row({start: 30, end: 40}), row({start: 5, end: null, active: true})];
  assert.deepStrictEqual(L.inMoment(list, {since: 20, until: 30}, 1000).map((r) => r.start), [10, 30, 5]);
  assert.deepStrictEqual(L.inMoment(list, {since: 21, until: 29}, 1000).map((r) => r.start), [5]);
  assert.strictEqual(L.inMoment(list, null).length, 3);
});

test('the moment of a bar and of an empty place', () => {
  assert.deepStrictEqual(TL.momentOf({start: 100, end: 150}, 120, 5), {since: 100, until: 150});
  assert.deepStrictEqual(TL.momentOf(null, 120, 5), {since: 115, until: 125});
});

test('earlier and later step between the groups of bars', () => {
  const spans = [{start: 100, end: 110}, {start: 105, end: 120}, {start: 500, end: 510}];
  const first = TL.momentStep(spans, null, 1);
  assert.ok(first && first.since === 100, JSON.stringify(first));
  const next = TL.momentStep(spans, first, 1);
  assert.strictEqual(next.since, 500);
  assert.strictEqual(TL.momentStep(spans, next, -1).since, 100);
  assert.strictEqual(TL.momentStep(spans, next, 1), null);
  assert.strictEqual(TL.momentStep([], null, 1), null);
});

// The page code of the chart needs a browser; this only guards the rule that pointing chooses nothing.
test('pointing neither chooses a moment nor draws the list', () => {
  const source = fs.readFileSync(path.join(__dirname, STATIC, 'timeline.js'), 'utf8');
  const between = (from, to) => source.slice(source.indexOf(from), source.indexOf(to, source.indexOf(from)));
  const bodies = [between('    hover(t, p, at) {', '    bind() {'), between("over.addEventListener('pointermove'", 'const end = (e, cancelled)'),
    between('    showCard(t, p, at) {', '\n    }\n')];
  for (const body of bodies) {
    assert.ok(body.length > 100, 'the code was found');
    assert.doesNotMatch(body, /setPin|\.choose\(|onMoment|selectAlarm|siAlarmList/);
  }
});
