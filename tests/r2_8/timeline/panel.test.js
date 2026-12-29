'use strict';
// 2.8.0 package B. Run by test_panel.py, or: node --test tests/r2_8/timeline/panel.test.js
const test = require('node:test');
const assert = require('node:assert');
const TL = require('../../../src/streamscope/static/timeline.js');
require('../../../src/streamscope/static/ui/link-loss.js');
const L = globalThis.siLinkLoss;

const alarm = (over) => ({stream_id: 'ch-a', code: 'CC_ERROR', pid: 101, priority: 1, start: 100, end: 120, count: 1, ...over});

test('panel time: frozen, then pointer, then held, then latest', () => {
  for (let mask = 0; mask < 8; mask++) {
    const pin = mask & 1 ? 1 : null, cursor = mask & 2 ? 2 : null, held = mask & 4 ? 3 : null;
    assert.strictEqual(TL.panelTime(pin, cursor, held, 4), mask & 1 ? 1 : mask & 2 ? 2 : mask & 4 ? 3 : 4, String(mask));
  }
  assert.strictEqual(TL.panelTime(0, 2, 3, 4), 0);
});

test('the bar of a channel and type nearest to a time, within the slack', () => {
  const spans = [alarm(), alarm({start: 200, end: 210}), alarm({code: 'PAT_ERROR', pid: 0, start: 150, end: 151}),
    alarm({stream_id: 'ch-b', start: 160, end: 170})];
  assert.strictEqual(TL.alarmAt(spans, 'ch-a', 'CC_ERROR', 110).start, 100);
  assert.strictEqual(TL.alarmAt(spans, 'ch-a', 'CC_ERROR', 170), null);
  assert.strictEqual(TL.alarmAt(spans, 'ch-a', 'CC_ERROR', 170, Infinity).start, 200);
  assert.strictEqual(TL.alarmAt(spans, 'ch-a', 'CC_ERROR', 122, 3).start, 100);
  assert.strictEqual(TL.alarmAt(spans, null, null, 165).stream_id, 'ch-b');
});

test('the same alarm: channel, type, PID and overlapping time', () => {
  assert.ok(TL.sameAlarm(alarm(), alarm({start: 115, end: 300})));
  assert.ok(!TL.sameAlarm(alarm(), alarm({start: 121, end: 130})));
  assert.ok(!TL.sameAlarm(alarm(), alarm({pid: 102})));
  assert.ok(!TL.sameAlarm(alarm(), alarm({code: 'PAT_ERROR'})));
  assert.ok(!TL.sameAlarm(alarm(), null));
});

test('the panel ends 8 px above the screen edge and is never under 240 px', () => {
  assert.strictEqual(TL.panelHeight(800, 442), 350);
  assert.strictEqual(TL.panelHeight(800, -100), 784);
  assert.strictEqual(TL.panelHeight(800, 700), 240);
});

test('the window of an alarm: 25 % on each side, at least 60 s', () => {
  assert.deepStrictEqual(TL.alarmWindow(100, 110), {since: 75, until: 135});
  assert.deepStrictEqual(TL.alarmWindow(1000, 1200), {since: 950, until: 1250});
});

test('a selection follows a live refresh, joins the runs of a problem, and ends with its data or its input', () => {
  const selected = alarm({count: undefined});
  const grown = TL.keepSelection(selected, [alarm({end: 140, count: 4}), alarm({pid: 102, end: 500})]);
  assert.deepStrictEqual([grown.start, grown.end, grown.count], [100, 140, 4]);
  const problem = alarm({start: 100, end: 400});
  const joined = TL.keepSelection(problem, [alarm({count: 2}), alarm({start: 300, end: 420, count: 3, priority: 2})]);
  assert.deepStrictEqual([joined.start, joined.end, joined.count, joined.priority], [100, 420, 5, 1]);
  assert.strictEqual(TL.keepSelection(selected, [alarm({start: 500, end: 510})]), null);
  assert.strictEqual(TL.keepSelection(null, [alarm()]), null);
  assert.strictEqual(TL.keepOnInput(selected, 'ch-a'), selected);
  assert.strictEqual(TL.keepOnInput(selected, 'ch-b'), null);
});

const options = {name: (c) => 'Name of ' + c, channel: () => '<img src=x>', time: (t) => 'T' + t};

test('all 12 of 12 alarms are listed, each a button, the plain name first and the code as tooltip', () => {
  const spans = [...Array(12)].map((_, i) => alarm({pid: 100 + i}));
  const html = TL.alarmListHtml(spans, options);
  assert.strictEqual(html.match(/<button type="button" class="tl-alarm"/g).length, 12);
  for (let i = 0; i < 12; i++) assert.ok(html.includes(`PID ${100 + i}<`) && html.includes(`data-i="${i}"`));
  assert.ok(html.includes('title="CC_ERROR">Name of CC_ERROR'));
  assert.ok(!html.includes(' more'));
  assert.ok(TL.alarmListHtml([], options).includes('None reported'));
});

const detail = (over) => TL.detailHtml({alarm: alarm({count: 3}), name: 'Packets lost', known: true, channel: 'Channel <b>A</b>', from: 'T1',
  to: 'T2', duration: '21 s', total: 8, viewers: 'Blocks.', cause: 'Already in the stream.', firstStep: 'Ask.', tell: 'Network team',
  messages: [{time: 'T1', message: '6 lost <script>alert(1)</script>'}], ...over});

test('one alarm: times, PID, viewers, cause, first step, messages and the actions', () => {
  const html = detail();
  for (const part of ['‹ All 8 alarms', 'PID 101', 'T1 to T2, 21 s, 3 reports', 'Blocks.', 'Already in the stream.', 'Ask.', 'Network team',
    'data-act="zoom"', 'data-act="prev"', 'data-act="next"', 'data-explain="CC_ERROR"']) assert.ok(html.includes(part), part);
  assert.ok(detail({messages: null}).includes('Loading'));
  assert.ok(detail({messages: false}).includes('could not be loaded'));
  assert.ok(!detail({known: false, cause: ''}).includes('data-explain'));
});

test('markup escapes channel names and messages', () => {
  for (const html of [detail(), TL.alarmListHtml([alarm()], options)]) assert.ok(!/<script|<img|<b>A/.test(html), html);
  assert.ok(detail().includes('Channel &lt;b&gt;A&lt;/b&gt;'));
});

test('cause text for each cause and protocol', () => {
  const text = (cause, protocol, more) => L.text({cause, ...more}, protocol);
  assert.strictEqual(text('monitor', 'udp'), 'This monitor dropped packets. The stream may be fine.');
  assert.strictEqual(text('interrupted', 'srt'), 'The stream had just come back after an interruption.');
  assert.strictEqual(text('link', 'srt', {link_dropped: 2}), 'Lost on the SRT link: 2 packets were not recovered in time.');
  assert.strictEqual(text('link', 'rist', {link_dropped: 1}), 'Lost on the RIST link: 1 packet was not recovered in time.');
  assert.strictEqual(text('mixed', 'srt'), 'Loss on the SRT link, and more loss than it explains.');
  assert.strictEqual(text('source', 'rist'), 'Already in the stream before the RIST link. The link delivered every packet.');
  assert.ok(text('source', 'srt', {rtp_gap: true}).endsWith('Lost before the SRT sender: the RTP numbers inside have gaps.'));
  assert.strictEqual(text('source', 'rtp'), 'Already in the stream when it was sent: RTP numbers have no gap.');
  assert.strictEqual(text('network', 'rtp'), 'Lost between the RTP sender and this monitor.');
  for (const reason of ['waiting', 'minute_only', 'no_statistics', 'plain_udp', 'no_channel_info'])
    assert.notStrictEqual(text('unknown', 'srt', {reason}), 'The cause could not be determined.', reason);
  assert.ok(text('unknown', 'udp', {reason: 'plain_udp'}).startsWith('Plain UDP cannot show'));
  assert.strictEqual(text('unknown', '', {reason: ''}), 'The cause could not be determined.');
});

const event = (start, cause, seconds, more) => ({start, end: start + seconds, cause, seconds, reason: '', link_dropped: 0, rtp_gap: false, ...more});

test('the cause of one alarm: events within 3 s, the largest share first; link alarms are always the link', () => {
  const span = {code: 'CC_ERROR', start: 100, end: 120};
  assert.strictEqual(L.forAlarm([event(130, 'link', 1)], span, 'srt'), null);
  assert.strictEqual(L.forAlarm([event(122, 'link', 1, {link_dropped: 4})], span, 'srt', 4).text,
    'Lost on the SRT link: 4 packets were not recovered in time.');
  const mixed = L.forAlarm([event(100, 'source', 12), event(115, 'link', 2, {link_dropped: 2})], span, 'srt');
  assert.deepStrictEqual([mixed.cause, mixed.text], ['source', 'Mostly before the link (12 of 14 s)']);
  for (const code of ['SRT_DROPPED', 'RIST_LOST'])
    assert.strictEqual(L.forAlarm([event(100, 'source', 3)], {...span, code}).cause, 'link');
  assert.ok(L.forAlarm([], {...span, code: 'RIST_LOST'}).text.includes('RIST link'));
});

test('an alarm is counted over its own span, not over the merged events of the window', () => {
  const span = {code: 'CC_ERROR', start: 1000, end: 1031};
  assert.deepStrictEqual(L.spanWindow(span), {since: '999.100', until: '1031.500', step: 1});
  const doc = {resolution: 'second', columns: {dropped: [null, 18, 18, 0]}};
  assert.strictEqual(L.spanDropped(doc), 36);
  // without 1 s values there is no count: the per-minute ones cover more than the alarm
  assert.strictEqual(L.spanDropped({resolution: 'minute', columns: {dropped: [1080]}}), null);
  assert.strictEqual(L.spanDropped(null), null);
  // the count of an event reaches past the span, so it is never shown
  const events = [event(1001, 'link', 31, {link_dropped: 1353})];
  for (const code of ['CC_ERROR', 'SRT_DROPPED']) {
    assert.strictEqual(L.forAlarm(events, {...span, code}, 'srt', 576).text, 'Lost on the SRT link: 576 packets were not recovered in time.');
    assert.strictEqual(L.forAlarm(events, {...span, code}, 'srt').text, 'Lost on the SRT link: packets were not recovered in time.');
  }
});

test('the panel does not reach below the chart, or it would slide under the value bar', () => {
  assert.strictEqual(TL.panelHeight(800, 102, 1500), 690);
  assert.strictEqual(TL.panelHeight(800, 102, 500), 398);
  assert.strictEqual(TL.panelHeight(800, 102, 200), 160);
});

test('a message wider than the chart is wrapped', () => {
  const measure = (t) => t.length;
  assert.deepStrictEqual(TL.wrapText('one two three four', 9, measure), ['one two', 'three', 'four']);
  assert.deepStrictEqual(TL.wrapText('short', 9, measure), ['short']);
  assert.deepStrictEqual(TL.wrapText('averyverylongword x', 9, measure), ['averyverylongword', 'x']);
});

test('the one-line summary of a window', () => {
  const causes = (totals) => ({available: true, totals});
  assert.strictEqual(L.summary(causes({link: 0, source: 14}), 'srt'), 'Errors in this window: 0 s from the SRT link, 14 s already in the stream');
  assert.strictEqual(L.summary(causes({link: 0, source: 0}), 'srt'), 'Errors in this window: none');
  assert.ok(L.summary(causes({network: 3}), 'rtp').endsWith('3 s between the RTP sender and this monitor'));
  assert.strictEqual(L.summary({available: false, reason: 'range'}, 'srt'), L.OVER_RANGE);
  assert.strictEqual(L.summary(undefined, 'srt'), '');
});

test('a server without the address: no error, and it is not asked again', async () => {
  let asked = 0;
  const fail = (status) => async () => {asked++; const e = new Error('x'); e.status = status; throw e;};
  await assert.rejects(L.load('/api/link-loss', fail(503)));
  assert.ok(L.available());
  assert.strictEqual(await L.load('/api/link-loss', fail(404)), null);
  assert.ok(!L.available());
  assert.strictEqual(await L.load('/api/link-loss', fail(404)), null);
  assert.strictEqual(asked, 2);
});

test('the problem list offers "Show on timeline" only where there is a timeline', () => {
  require('../../../src/streamscope/static/ui/status.js');
  require('../../../src/streamscope/static/ui/episodes.js');
  const row = {stream_id: 'ch-a', code: 'CC_ERROR', pid: 101, class: 'viewer', start: 100, end: 120, duration_s: 20, records: 1};
  const ctx = {inputName: (id) => id, fmtTime: String};
  assert.ok(!globalThis.siEpisodes.rowHtml(row, ctx, new Set()).includes('Show on timeline'));
  globalThis.TL = TL;
  const html = globalThis.siEpisodes.rowHtml(row, ctx, new Set());
  delete globalThis.TL;
  assert.ok(html.includes('data-ep="timeline" data-key="ch-a|CC_ERROR|101" data-start="100">Show on timeline'));
});
