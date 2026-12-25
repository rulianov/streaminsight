'use strict';
// Pure logic of static/timeline.js (no DOM). Run by tests/timeline/test_timeline_js.py, or: node tests/timeline/timeline_logic.test.js
const test = require('node:test');
const assert = require('node:assert');
const TL = require('../../src/streamscope/static/timeline.js');

test('step: listed values, at most one bucket per pixel and 1000 buckets', () => {
  assert.strictEqual(TL.chooseStep(900, 900), 1);
  assert.strictEqual(TL.chooseStep(86400, 1100), 120);
  assert.strictEqual(TL.chooseStep(30 * 86400, 1400), 3600);
});

test('zoom keeps the anchor, stays within 10 s and 30 days, never in the future', () => {
  const win = {since: 1000, until: 2000};
  assert.deepStrictEqual(TL.zoomAt(win, 1500, 0.5, 1e6), {since: 1250, until: 1750});
  assert.strictEqual(TL.zoomAt(win, 1500, 1e-6, 1e6).until - TL.zoomAt(win, 1500, 1e-6, 1e6).since, 10);
  const wide = TL.zoomAt(win, 1500, 1e9, 4e6);
  assert.strictEqual(wide.until - wide.since, 30 * 86400);
  assert.strictEqual(TL.zoomAt(win, 1000, 4, 2100).until, 2100);
  assert.deepStrictEqual(TL.panWindow(win, 500, 2100), {since: 1100, until: 2100});
});

test('pinch: spreading the fingers zooms in around them', () => {
  const next = TL.pinchWindow({since: 0, until: 100}, 0.4, 0.6, 0.3, 0.7, 1000);
  assert.ok(Math.abs(next.until - next.since - 50) < 1e-9);
  assert.ok(Math.abs((next.since + next.until) / 2 - 50) < 1e-9);
});

test('one lookup: the bucket containing t; a gap is null, never a neighbour', () => {
  const column = {t0: 100, step: 10, avg: [1, null, 3], min: [0, null, 2], max: [2, null, 4]};
  assert.strictEqual(TL.indexAt(column, 99.9), -1);
  assert.strictEqual(TL.indexAt(column, 100), 0);
  assert.strictEqual(TL.indexAt(column, 130), -1);
  assert.strictEqual(TL.sampleAt(column, 115), null);
  assert.deepStrictEqual(TL.sampleAt(column, 129), {t: 120, step: 10, avg: 3, min: 2, max: 4});
});

test('ticks fall on round wall times, also across a daylight-saving change', () => {
  const change = 1000000 * 3600; // +60 min before, 0 after
  const offset = (t) => (t < change ? 60 : 0);
  const ticks = TL.timeTicks(change - 4 * 3600, change + 4 * 3600, 900, offset);
  assert.ok(ticks.length > 3);
  for (const tick of ticks) assert.strictEqual((tick.t + offset(tick.t) * 60) % 3600, 0);
  for (let i = 1; i < ticks.length; i++) assert.ok(ticks[i].t > ticks[i - 1].t);
});

test('value ticks cover the range with 1, 2 or 5 steps', () => {
  assert.deepStrictEqual(TL.niceTicks(0, 5.3, 4), [0, 2, 4, 6]);
});

test('click, drag, pan and pinch are told apart', () => {
  const mode = (o) => TL.dragMode({pointerType: 'mouse', shift: false, onAxis: false, pointers: 1, ...o});
  assert.strictEqual(mode({}), 'select');
  assert.strictEqual(mode({shift: true}), 'pan');
  assert.strictEqual(mode({onAxis: true}), 'pan');
  assert.strictEqual(mode({pointerType: 'touch'}), 'scrub');
  assert.strictEqual(mode({pointerType: 'touch', pointers: 2}), 'pinch');
});

test('live merge: replaces the covered buckets and rebins a finer tail', () => {
  const base = {t0: 0, step: 10, avg: [1, 2, 3], min: [1, 2, 3], max: [1, 2, 3]};
  const merged = TL.mergeColumn(base, {t0: 20, step: 5, avg: [4, 6, 8]}, 10);
  assert.deepStrictEqual(merged, {t0: 10, step: 10, avg: [2, 5, 8], min: [2, 4, 8], max: [2, 6, 8]});
});

test('alarm rows, alarms at a time and previous/next', () => {
  const spans = [{code: 'B', priority: 2, start: 50, end: 70, count: 3}, {code: 'A', priority: 1, start: 10, end: 20, count: 1},
    {code: 'B', priority: 1, start: 90, end: 100, count: 1}];
  const rows = TL.spanRows(spans, (s) => s.code);
  assert.deepStrictEqual(rows.map((r) => [r.key, r.priority, r.count]), [['B', 1, 4], ['A', 1, 1]]);
  assert.strictEqual(TL.spansAt(spans, 60).length, 1);
  assert.strictEqual(TL.spansAt(spans, 30).length, 0);
  assert.strictEqual(TL.stepAlarm(spans, 50, -1), 10);
  assert.strictEqual(TL.stepAlarm(spans, 50, 1), 90);
  assert.strictEqual(TL.stepAlarm(spans, 90, 1), null);
});

test('PID colours are stable and only the largest seven show at first', () => {
  const series = [...Array(10)].map((_, pid) => ({pid, avg: [pid]}));
  const slots = new Map(), hidden = new Set();
  TL.assignSlots(slots, series, hidden);
  assert.strictEqual(slots.get(9), 0);
  assert.deepStrictEqual([...hidden].sort(), ['0', '1', '2']);
  TL.assignSlots(slots, [{pid: 50, avg: [1e9]}, ...series], hidden);
  assert.strictEqual(slots.get(9), 0);
  assert.ok(hidden.has('50'));
});

test('an older server: sample list, series rows and timeline buckets are converted', () => {
  const rates = TL.adaptRates({resolution_s: 60, names: {256: 'video'}, samples: [
    {t: 60, ts: 100, pids: {256: 90}}, {t: 180, ts: 120, pids: {}, stored: true}]}, 60, 240);
  assert.deepStrictEqual(rates.ts.avg, [100, null, 120]);
  assert.deepStrictEqual(rates.pids.series[0].avg, [90, null, null]);
  assert.strictEqual(rates.pids.series[0].name, 'video');
  const series = TL.adaptSeries({bucket_s: 10, rows: [{t: 100, df_ms: 4}]}, 90, 120, 'df_ms');
  assert.deepStrictEqual(series.fields.df_ms.max, [null, 4, null]);
  const spans = TL.adaptTimeline({since: 0, until: 100, bucket_s: 10, rows: [
    {t: 0, stream_id: 'a', code: 'X', priority: 2, count: 2}, {t: 10, stream_id: 'a', code: 'X', priority: 1, count: 1}]});
  assert.strictEqual(spans.approximate, true);
  assert.deepStrictEqual(spans.rows.map((r) => [r.start, r.end, r.count, r.priority]), [[0, 20, 3, 1]]);
});
