'use strict';
/* The Timeline: alarms, bitrate, network/clock and SCTE-35 tracks over one time axis, one crosshair and one readout
   (docs/design/timeline-graphs.md). Mounted on Overview and Alarms; both share the window, the chosen moment and the input.
   Rule (docs/design/release-2.9.0.md): the pointer (`cursor`) moves only the crosshair and the card beside it. Nothing that can be
   scrolled or clicked depends on it; only a click (or Enter) chooses a moment, through setPin.
   The first part is pure (no DOM, no globals) and runs in node for tests; the rest uses helpers of app.js at run time. */
const TL = (() => {
  /* ============================================================ pure functions */
  const STEPS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200];
  const TICKS = [1, 2, 5, 10, 15, 30, 60, 120, 300, 600, 900, 1800, 3600, 7200, 10800, 21600, 43200, 86400, 172800, 432000, 864000];
  const MIN_SPAN = 10, MAX_SPAN = 30 * 86400;
  const PRESETS = [[300, '5m', '5 min'], [900, '15m', '15 min'], [3600, '1h', '1 hour'], [21600, '6h', '6 hours'],
    [86400, '24h', '24 hours'], [604800, '7d', '7 days'], [2592000, '30d', '30 days']];

  // Finest listed step with at most one bucket per pixel and at most 1000 buckets.
  function chooseStep(span, px) {
    const target = span / Math.max(50, Math.min(1000, px || 1000));
    return STEPS.find((s) => s >= target) || STEPS[STEPS.length - 1];
  }
  // Limits: 10 s to 30 days, never in the future.
  function clampWindow(since, until, now) {
    let span = Math.min(MAX_SPAN, Math.max(MIN_SPAN, until - since));
    const middle = (since + until) / 2;
    until = Math.min(now, middle + span / 2);
    return {since: until - span, until};
  }
  // factor > 1 zooms out; the time `at` keeps its place on screen.
  function zoomAt(win, at, factor, now) {
    const span = Math.min(MAX_SPAN, Math.max(MIN_SPAN, (win.until - win.since) * factor));
    const share = Math.min(1, Math.max(0, (at - win.since) / (win.until - win.since)));
    const since = at - share * span;
    return clampWindow(since, since + span, now);
  }
  function panWindow(win, seconds, now) {
    const span = win.until - win.since, until = Math.min(now, win.until + seconds);
    return {since: until - span, until};
  }
  // Round times in the display zone (offset(t) = minutes east of UTC); daylight-saving changes keep the wall times round.
  function timeTicks(since, until, px, offset, minGap = 90) {
    const span = until - since;
    const interval = TICKS.find((s) => span / s <= Math.max(1, px / minGap)) || TICKS[TICKS.length - 1];
    const out = [];
    let local = Math.ceil((since + offset(since) * 60) / interval) * interval;
    for (let i = 0; i < 1000; i++, local += interval) {
      let t = local - offset(local - offset(since) * 60) * 60;
      t = local - offset(t) * 60;
      if (t > until) break;
      const midnight = ((local % 86400) + 86400) % 86400 === 0;
      if (t >= since && (!out.length || t > out[out.length - 1].t)) out.push({t, midnight, interval});
    }
    return out;
  }
  // Round values: steps of 1, 2 or 5.
  function niceTicks(min, max, count) {
    if (!(max > min)) max = min + 1;
    const raw = (max - min) / Math.max(1, count), power = 10 ** Math.floor(Math.log10(raw));
    const step = [1, 2, 5, 10].map((m) => m * power).find((s) => s >= raw * 0.999);
    const out = [];
    for (let v = Math.floor(min / step) * step; ; v += step) {
      out.push(+v.toFixed(10));
      if (v >= max - step * 1e-6 || out.length > 40) break;
    }
    return out;
  }
  // The ONE lookup used by drawing, hover, pin and table: the bucket that contains t, or -1. A gap is null, never a neighbour.
  function indexAt(column, t) {
    if (!column) return -1;
    const i = Math.floor((t - column.t0) / column.step);
    return i >= 0 && i < column.avg.length ? i : -1;
  }
  function sampleAt(column, t) {
    const i = indexAt(column, t);
    if (i < 0 || column.avg[i] == null) return null;
    return {t: column.t0 + i * column.step, step: column.step, avg: column.avg[i],
      min: column.min ? column.min[i] : null, max: column.max ? column.max[i] : null};
  }
  // Merge newer buckets into a column (live refresh): the incoming data replaces the buckets it covers. A finer step is rebinned
  // to the column's step (average of the averages, min of min, max of max). Buckets that end before `from` are dropped.
  function mergeColumn(base, add, from) {
    const step = base.step, first = Math.max(base.t0, Math.floor(from / step) * step);
    const end = Math.max(base.t0 + base.avg.length * step, add.t0 + add.avg.length * add.step);
    const n = Math.max(0, Math.ceil((end - first) / step));
    const out = {t0: first, step, avg: new Array(n).fill(null), min: null, max: null};
    const several = !!(base.min || add.min || add.step < step);
    if (several) {out.min = new Array(n).fill(null); out.max = new Array(n).fill(null);}
    for (let i = 0; i < base.avg.length; i++) {
      const j = Math.round((base.t0 + i * step - first) / step);
      if (j < 0 || j >= n) continue;
      out.avg[j] = base.avg[i];
      if (several) {out.min[j] = base.min ? base.min[i] : base.avg[i]; out.max[j] = base.max ? base.max[i] : base.avg[i];}
    }
    const bins = new Map();
    for (let i = 0; i < add.avg.length; i++) {
      if (add.avg[i] == null) continue;
      const j = Math.floor((add.t0 + i * add.step - first) / step);
      if (j < 0 || j >= n) continue;
      const bin = bins.get(j) || {sum: 0, count: 0, min: Infinity, max: -Infinity};
      bin.sum += add.avg[i]; bin.count++;
      bin.min = Math.min(bin.min, add.min && add.min[i] != null ? add.min[i] : add.avg[i]);
      bin.max = Math.max(bin.max, add.max && add.max[i] != null ? add.max[i] : add.avg[i]);
      bins.set(j, bin);
    }
    for (const [j, bin] of bins) {
      // a bucket the reply covers only from its middle keeps the older extremes
      const whole = add.t0 <= first + j * step;
      out.avg[j] = bin.sum / bin.count;
      if (several) {
        out.min[j] = whole || out.min[j] == null ? bin.min : Math.min(out.min[j], bin.min);
        out.max[j] = whole || out.max[j] == null ? bin.max : Math.max(out.max[j], bin.max);
      }
    }
    return out;
  }
  // Spans grouped into rows by key; a row is as urgent as its most urgent span.
  function spanRows(spans, keyOf) {
    const rows = new Map();
    for (const span of spans) {
      const key = keyOf(span);
      let row = rows.get(key);
      if (!row) rows.set(key, (row = {key, priority: span.priority, spans: [], count: 0}));
      row.priority = Math.min(row.priority, span.priority);
      row.count += span.count;
      row.spans.push(span);
    }
    // drawn in this order, so the most important bar is on top: P1 over P2, P3 and Other, then by urgency
    for (const row of rows.values()) row.spans.sort((a, b) => byGroup(b, a) || a.start - b.start);
    return [...rows.values()];
  }
  const spansAt = (spans, t, slack = 0) => spans.filter((s) => s.start - slack <= t && t <= s.end + slack);
  // Start of the previous / next alarm relative to t.
  function stepAlarm(spans, t, direction) {
    const starts = [...new Set(spans.map((s) => s.start))].sort((a, b) => a - b);
    if (direction > 0) return starts.find((s) => s > t + 0.05) ?? null;
    return [...starts].reverse().find((s) => s < t - 0.05) ?? null;
  }
  // What a drag does: 'pan' the window, 'select' a range to zoom into, 'scrub' the crosshair, 'pinch'.
  function dragMode({pointerType, shift, onAxis, pointers}) {
    if (pointers > 1) return 'pinch';
    if (onAxis || shift) return 'pan';
    return pointerType === 'touch' ? 'scrub' : 'select';
  }
  const CLICK_PX = 6;
  // Pinch: keep the two times under the two fingers.
  function pinchWindow(win, a0, b0, a1, b1, now) {
    const t = (share) => win.since + share * (win.until - win.since);
    const span = (win.until - win.since) * Math.abs(b0 - a0) / Math.max(0.02, Math.abs(b1 - a1));
    const middle = t((a0 + b0) / 2), since = middle - ((a1 + b1) / 2) * span;
    return clampWindow(since, since + span, now);
  }
  // A PID keeps its colour slot while the page is open. The first call of an input shows the largest `shown` PIDs.
  function assignSlots(slots, series, hidden, shown = 7) {
    const size = (s) => {
      let sum = 0, n = 0;
      for (const v of s.avg) if (v != null) {sum += v; n++;}
      return n ? sum / n : 0;
    };
    const first = !slots.size;
    const fresh = series.filter((s) => !slots.has(s.pid)).sort((a, b) => size(b) - size(a));
    for (const item of fresh) {
      const used = new Set(slots.values());
      let slot = 0;
      while (used.has(slot)) slot++;
      slots.set(item.pid, slot);
      if (first ? slot >= shown : slots.size > shown) hidden.add(String(item.pid));
    }
    return slots;
  }
  /* ---- adapters for servers that predate the column format or /api/alarms/spans (remove after two releases) */
  function adaptRates(old, since, until) {
    const step = Math.max(1, old.resolution_s || 1), t0 = Math.floor(since / step) * step;
    const n = Math.max(1, Math.ceil(until / step) - Math.floor(since / step));
    const empty = () => new Array(n).fill(null);
    const ts = {t0, step, avg: empty(), min: null, max: null};
    const banded = old.samples.some((s) => s.ts_min != null);
    if (banded) {ts.min = empty(); ts.max = empty();}
    const pids = new Map(), withDetail = new Array(n).fill(false);
    for (const s of old.samples) {
      const i = Math.floor((s.t - t0) / step);
      if (i < 0 || i >= n) continue;
      ts.avg[i] = s.ts;
      if (banded) {ts.min[i] = s.ts_min ?? s.ts; ts.max[i] = s.ts_max ?? s.ts;}
      if (s.stored && !Object.keys(s.pids).length) continue;
      withDetail[i] = true;
      for (const [pid, rate] of Object.entries(s.pids)) {
        if (!pids.has(+pid)) pids.set(+pid, empty());
        pids.get(+pid)[i] = rate;
      }
    }
    const series = [...pids].map(([pid, avg]) => ({pid, name: (old.names || {})[pid] || (pid < 0 ? 'Other PIDs' : 'not in PSI'),
      avg: avg.map((v, i) => (v == null && withDetail[i] ? 0 : v)), min: null, max: null}));
    series.sort((a, b) => (a.pid < 0) - (b.pid < 0) || a.pid - b.pid);
    return {v: 2, since, until, ts, pids: {t0, step, source: step > 1 ? 'minute' : 'live', series}};
  }
  function adaptSeries(old, since, until, field) {
    const step = Math.max(1, old.bucket_s || 1), t0 = Math.floor(since / step) * step;
    const n = Math.max(1, Math.ceil(until / step) - Math.floor(since / step));
    const column = {avg: new Array(n).fill(null), min: null, max: new Array(n).fill(null), sum: new Array(n).fill(null)};
    for (const row of old.rows) {
      const i = Math.floor((row.t - t0) / step);
      if (i >= 0 && i < n) column.avg[i] = column.max[i] = column.sum[i] = row[field];
    }
    return {v: 2, since, until, t0, step, fields: {[field]: column}};
  }
  // /api/alarms/timeline buckets become bars of whole buckets ("approximate").
  function adaptTimeline(old) {
    const rows = old.rows.map((r) => ({stream_id: r.stream_id, code: r.code, pid: null, priority: r.priority, start: r.t,
      end: r.t + old.bucket_s, count: r.count, active_s: old.bucket_s}));
    rows.sort((a, b) => a.stream_id.localeCompare(b.stream_id) || a.code.localeCompare(b.code) || a.start - b.start);
    const joined = [];
    for (const r of rows) {
      const last = joined[joined.length - 1];
      if (last && last.stream_id === r.stream_id && last.code === r.code && r.start <= last.end + 0.5) {
        last.end = r.end; last.count += r.count; last.active_s += r.active_s; last.priority = Math.min(last.priority, r.priority);
      } else joined.push(r);
    }
    return {v: 1, since: old.since, until: old.until, bucket_s: old.bucket_s, approximate: true, rows: joined};
  }

  /* ---- the chosen moment (2.9.0) and the selected alarm */
  // What a click chooses: the bar's start and end, else the clicked time with the tolerance of two pixels.
  const momentOf = (bar, t, slack) => (bar ? {since: bar.start, until: bar.end} : {since: t - slack, until: t + slack});
  // The previous (direction < 0) or next group of bars that overlap each other, by its start relative to the moment;
  // without a moment the newest or the oldest group. null when there is none.
  function momentStep(spans, around, direction, slack = 0) {
    const groups = [];
    for (const s of [...spans].sort((a, b) => a.start - b.start)) {
      const last = groups[groups.length - 1];
      if (last && s.start <= last.until + slack) last.until = Math.max(last.until, s.end);
      else groups.push({since: s.start, until: s.end});
    }
    if (!around) return groups[direction < 0 ? groups.length - 1 : 0] || null;
    if (direction > 0) return groups.find((g) => g.since > around.since + 0.05) || null;
    return [...groups].reverse().find((g) => g.since < around.since - 0.05) || null;
  }
  // The bar of this channel and type (null: any) nearest to t and at most `slack` seconds away.
  function alarmAt(spans, stream, code, t, slack = 0) {
    const away = (s) => Math.max(0, s.start - t, t - s.end);
    return spans.filter((s) => (stream == null || s.stream_id === stream) && (code == null || s.code === code) && away(s) <= slack)
      .sort((a, b) => away(a) - away(b) || a.priority - b.priority || a.start - b.start)[0] || null;
  }
  const sameAlarm = (a, b) => !!a && !!b && a.stream_id === b.stream_id && a.code === b.code && (a.pid ?? null) === (b.pid ?? null) &&
    a.start <= b.end && b.start <= a.end;
  // The panel ends 8 px above the bottom of the screen, wherever its top is (at least 240 px), and not below the chart
  // beside it (`end`): a sticky box taller than what is left of its column is pushed up.
  const panelHeight = (viewport, top, end = Infinity) =>
    Math.floor(Math.max(160, Math.min(Math.max(240, viewport - Math.max(8, top) - 8), end - Math.max(8, top))));
  // `text` as lines no wider than `width`; a single long word stays whole.
  function wrapText(text, width, measure) {
    const lines = [];
    for (const word of String(text).split(' ')) {
      const longer = lines.length ? `${lines[lines.length - 1]} ${word}` : word;
      if (lines.length && measure(longer) <= width) lines[lines.length - 1] = longer;
      else lines.push(word);
    }
    return lines;
  }
  // The window that shows one alarm: its span plus 25 % on each side, at least 60 s.
  function alarmWindow(start, end) {
    const span = Math.max(60, (end - start) * 1.5), middle = (start + end) / 2;
    return {since: middle - span / 2, until: middle + span / 2};
  }
  // The selection after new data: every loaded run of the same alarm that touches it; null when it has left the data.
  function keepSelection(selected, spans) {
    const hits = selected ? spans.filter((s) => sameAlarm(s, selected)) : [];
    if (!hits.length) return null;
    return {stream_id: selected.stream_id, code: selected.code, pid: selected.pid ?? null,
      priority: Math.min(...hits.map((s) => s.priority)), count: hits.reduce((n, s) => n + (s.count || 0), 0),
      start: Math.min(...hits.map((s) => s.start)), end: Math.max(...hits.map((s) => s.end))};
  }
  const keepOnInput = (selected, input) => (selected && selected.stream_id === input ? selected : null);
  const orderAlarms = (spans) => [...spans].sort((a, b) => a.start - b.start || a.priority - b.priority ||
    a.code.localeCompare(b.code) || (a.pid ?? -1) - (b.pid ?? -1));
  const h = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'})[c]);
  const reports = (n) => (n > 1 ? ` · ${n} reports` : '');
  // 2.10.0: P1, P2, P3 and Other come from the alarm code (ui/tr101290.js), the stored priority is only the urgency.
  const tr = () => (typeof siTr !== 'undefined' ? siTr : null);
  const byGroup = (a, b) => (tr()?.rank(a.code) ?? 0) - (tr()?.rank(b.code) ?? 0) || a.priority - b.priority;
  const badge = (a) => tr()?.badge(a.code, a.priority) || '';
  // "1.4 Continuity count error" and the plain name for a TR 101 290 alarm, else the plain name.
  const titled = (code, name) => (tr()?.number(code) ? {main: tr().title(code), plain: name === code ? '' : name} : {main: name, plain: ''});
  const titleHtml = (code, name) => {
    const t = titled(code, name);
    return `<b title="${h(code)}">${h(t.main)}${t.plain ? ` <span class="alarm-plain">${h(t.plain)}</span>` : ''}</b>`;
  };
  // Every alarm at the panel time, each a button. o: {name(code), channel(id) or null, time(t)}
  function alarmListHtml(spans, o) {
    if (!spans.length) return '<p class="muted-text">None reported around this time</p>';
    return spans.map((a, i) => `<button type="button" class="tl-alarm" data-i="${i}" data-key="${h(JSON.stringify([a.stream_id, a.code, a.pid, a.start]))}">` +
      badge(a) + titleHtml(a.code, o.name(a.code)) +
      `<span class="tl-pid">${a.pid != null ? 'PID ' + h(a.pid) : ''}</span>` +
      `<span class="tl-when">${o.channel ? h(o.channel(a.stream_id)) + ' · ' : ''}${h(o.time(a.start))} to ${h(o.time(a.end))}${reports(a.count)}</span></button>`).join('');
  }
  // The selected alarm alone. m: {alarm, name, channel, from, to, duration, total, viewers, cause, firstStep, tell, known,
  // messages: [{time, message}], or null while they load, or false when they could not be loaded}
  function detailHtml(m) {
    const a = m.alarm, rows = [['Viewers', m.viewers], ['Cause', m.cause], ['First step', m.firstStep], ['Tell', m.tell]];
    const messages = m.messages === false ? '<p class="muted-text">The messages could not be loaded.</p>'
      : !m.messages ? '<p class="muted-text">Loading…</p>'
        : !m.messages.length ? '<p class="muted-text">No stored message</p>'
          : m.messages.map((x) => `<div class="tl-message"><span class="mono">${h(x.time)}</span><span>${h(x.message)}</span></div>`).join('');
    return `<button type="button" class="tl-back" data-act="all">‹ All ${h(m.total)} alarm${m.total === 1 ? '' : 's'}</button>` +
      `<p class="tl-d-title">${badge(a)} ${titleHtml(a.code, m.name)}` +
      `${a.pid != null ? ` <span class="tl-pid">PID ${h(a.pid)}</span>` : ''}</p>` +
      `<p class="tl-d-channel">${h(m.channel)}</p><p class="tl-d-when">${h(m.from)} to ${h(m.to)}, ${h(m.duration)}${a.count > 1 ? `, ${h(a.count)} reports` : ''}</p>` +
      `<dl class="tl-d">${rows.filter(([, v]) => v).map(([k, v]) => `<dt>${k}</dt><dd>${h(v)}</dd>`).join('')}</dl>` +
      `<h5>Messages</h5>${messages}` +
      '<div class="tl-d-actions"><button type="button" data-act="zoom">Zoom to it</button><button type="button" data-act="prev">Previous</button>' +
      '<button type="button" data-act="next">Next</button></div>' +
      (m.known ? `<button type="button" class="link" data-explain="${h(a.code)}">What does this mean?</button>` : '');
  }

  const pure = {momentOf, momentStep, alarmAt, sameAlarm, panelHeight, wrapText, alarmWindow, keepSelection, keepOnInput, orderAlarms, alarmListHtml, detailHtml,
    STEPS, PRESETS, MIN_SPAN, MAX_SPAN, CLICK_PX, chooseStep, clampWindow, zoomAt, panWindow, pinchWindow, timeTicks,
    niceTicks, indexAt, sampleAt, mergeColumn, spanRows, spansAt, stepAlarm, dragMode, assignSlots, adaptRates, adaptSeries, adaptTimeline};
  if (typeof document === 'undefined') return pure;

  /* ============================================================ shared state (both mounts) */
  const METRICS = [['df_ms', 'max'], ['mlr_pps', 'max'], ['loss_ts_packets', 'sum'], ['iat_jitter_ms', 'max'], ['iat_max_ms', 'max'],
    ['rtp_jitter_ms', 'max'], ['pcr_oj_ms', 'max'], ['pcr_ac_ns', 'max'], ['pcr_drift_ppm', 'avg'], ['pcr_interval_max_ms', 'max']];
  const metricStat = (key) => (METRICS.find((m) => m[0] === key) || [key, 'max'])[1];
  const store = {
    get(key, fallback) {try {return JSON.parse(localStorage.getItem('streaminsight.timeline.' + key)) ?? fallback;} catch {return fallback;}},
    set(key, value) {try {localStorage.setItem('streaminsight.timeline.' + key, JSON.stringify(value));} catch {/* blocked */}},
  };
  let skew = 0; // server clock minus browser clock
  const now = () => Date.now() / 1000 + skew;
  const setServerTime = (t) => {if (typeof t === 'number') skew = Math.abs(t - Date.now() / 1000) > 2 ? t - Date.now() / 1000 : 0;};
  const preset = store.get('preset', 900);
  const S = {
    preset, live: true, since: now() - preset, until: now(), input: '', back: [],
    // the chosen moment: `pin` is its line, `around` {since, until} the span it stands for; `resume`: it paused a live window
    pin: null, around: null, resume: false,
    scale: store.get('scale', 'zero'), collapsed: store.get('collapsed', {}),
    collapsedAlarms: store.get('collapsedAlarms', {network: true, link: true, cause: true}), hidden: new Map(), slots: new Map(), expanded: new Set(),
    allRows: false, selected: null, linkMetric: store.get('linkMetric', 'packets'),
  };
  const views = [];
  const hiddenOf = (id) => S.hidden.get(id) || S.hidden.set(id, new Set()).get(id);
  const slotsOf = (id) => S.slots.get(id) || S.slots.set(id, new Map()).get(id);
  const windowNow = () => (S.live ? {since: now() - (S.until - S.since), until: now()} : {since: S.since, until: S.until});
  const changed = (what) => views.forEach((v) => v.onState(what));

  const snapshot = () => ({since: S.since, until: S.until, live: S.live, preset: S.preset, pin: S.pin, around: S.around, resume: S.resume});
  function remember() {
    S.back.push(snapshot());
    if (S.back.length > 20) S.back.shift();
  }
  const forget = () => {S.pin = S.around = null;};
  function setWindow(since, until, {remember: keep = true, keepLive = false} = {}) {
    if (keep) remember();
    const win = clampWindow(since, until, now());
    S.since = win.since; S.until = win.until; S.preset = null; S.live = keepLive; S.resume = false;
    // a moment that has left the window would leave the list empty
    if (S.around && (S.around.until < win.since || S.around.since > win.until)) forget();
    changed('window');
  }
  function setPreset(seconds) {
    remember();
    S.preset = seconds; S.live = true; S.resume = false; forget(); S.until = now(); S.since = S.until - seconds;
    store.set('preset', seconds);
    changed('window');
  }
  function goBack(moment) {
    const last = S.back.pop();
    if (!last) return false;
    Object.assign(S, last, moment);
    if (S.live) {const span = S.until - S.since; S.until = now(); S.since = S.until - span;}
    changed('window');
    return true;
  }
  function setLive(on) {
    const span = S.until - S.since;
    if (on) {forget(); S.live = true; S.until = now(); S.since = S.until - span;}
    else {const w = windowNow(); S.since = w.since; S.until = w.until; S.live = false;}
    S.resume = false;
    changed('window');
  }
  const freezeWindow = () => {
    if (S.live) {const w = windowNow(); S.since = w.since; S.until = w.until; S.live = false;}
  };
  // The ONLY way to choose a moment (t) with the span it stands for; null removes it and resumes Live if it was on.
  function setPin(t, around) {
    if (t != null) {
      if (S.live) S.resume = true;
      freezeWindow();
      S.pin = t;
      S.around = around || {since: t, until: t};
      changed('pin');
      return;
    }
    const resume = S.resume;
    S.resume = false;
    S.selected = null;
    forget();
    changed('pin');
    if (resume) setLive(true);
  }
  function setInput(id) {
    if (id === S.input) return;
    S.input = id;
    S.selected = keepOnInput(S.selected, id);
    changed('input');
  }
  // Mark one alarm in the graph (null: none). It does not choose a moment.
  function selectAlarm(span, {zoom = false} = {}) {
    if (!span) {
      if (S.selected) {S.selected = null; changed('selection');}
      return;
    }
    const alarm = {stream_id: span.stream_id, code: span.code, pid: span.pid ?? null, priority: span.priority, count: span.count,
      start: span.start, end: Math.max(span.start, span.end ?? now())};
    S.selected = null;
    setInput(alarm.stream_id);
    S.expanded.add(alarm.stream_id);
    if (zoom) {
      const w = alarmWindow(alarm.start, alarm.end);
      setWindow(w.since, w.until);
    }
    S.selected = alarm;
    changed('selection');
  }
  const alarmInfo = (code) => (typeof siStatus !== 'undefined' ? siStatus.entry(code) : null);
  const causes = () => typeof siLinkLoss !== 'undefined';

  /* ============================================================ drawing helpers */
  const css = (name) => cssVar(name);
  const seriesColor = (slot) => (slot == null || slot > 6 ? css('--tl-extra') : css('--tl-s' + (slot + 1)));
  // The colour of a bar follows its group; Other is neutral, dark when critical.
  const groupColor = (a) => {
    const g = tr()?.group(a.code);
    return css(g === 'P1' ? '--red' : g === 'P2' ? '--amber' : g === 'P3' ? '--blue' : a.priority === 1 ? '--muted' : '--chart-axis');
  };
  const forcedColors = () => window.matchMedia && window.matchMedia('(forced-colors: active)').matches;
  const DASHES = [[], [6, 3], [2, 3], [8, 3, 2, 3], [1, 2], [12, 4], [4, 4], [3, 6]];
  function canvasSize(canvas, width, height) {
    const dpr = window.devicePixelRatio || 1;
    const w = Math.round(width * dpr), h = Math.round(height * dpr);
    if (canvas.width !== w || canvas.height !== h) {canvas.width = w; canvas.height = h;}
    canvas.style.width = width + 'px';
    canvas.style.height = height + 'px';
    const x = canvas.getContext('2d');
    x.setTransform(dpr, 0, 0, dpr, 0, 0);
    x.clearRect(0, 0, width, height);
    return x;
  }
  const clockShort = (t, seconds) => fmtClock(new Date(t * 1000), false, seconds ? {} : {second: undefined});
  const dayLabel = (t) => new Intl.DateTimeFormat(undefined, {month: 'short', day: 'numeric', timeZone: displayZone()}).format(new Date(t * 1000));
  function tickLabel(tick) {
    if (tick.interval >= 86400 || tick.midnight) return dayLabel(tick.t);
    return clockShort(tick.t, tick.interval < 60);
  }
  function drawTimeAxis(x, left, width, y, since, until) {
    const ticks = timeTicks(since, until, width, (t) => zoneOffset(t));
    x.fillStyle = css('--chart-axis');
    x.textBaseline = 'top';
    x.textAlign = 'center';
    let lastRight = -Infinity;
    for (const tick of ticks) {
      const px = left + (width * (tick.t - since)) / (until - since);
      const label = tickLabel(tick), half = x.measureText(label).width / 2;
      const at = Math.min(left + width - half, Math.max(left + half, px));
      if (at - half < lastRight + 10) continue; // dropped rather than overlapped
      lastRight = at + half;
      x.fillText(label, at, y);
    }
    return ticks;
  }
  // Lines with min-max bands; `value(v)` maps to y. A missing bucket breaks the line.
  function drawColumn(x, column, px, py, color, width, {band = false, dash = []} = {}) {
    const n = column.avg.length, t = (i) => column.t0 + (i + 0.5) * column.step;
    if (band && column.min && column.max) {
      x.save();
      x.globalAlpha = 0.18;
      x.fillStyle = color;
      let start = -1;
      for (let i = 0; i <= n; i++) {
        const has = i < n && column.min[i] != null;
        if (has && start < 0) start = i;
        if (!has && start >= 0) {
          x.beginPath();
          for (let j = start; j < i; j++) x.lineTo(px(t(j)), py(column.max[j]));
          for (let j = i - 1; j >= start; j--) x.lineTo(px(t(j)), py(column.min[j]));
          if (i - start === 1) x.rect(px(t(start)) - 1, py(column.max[start]), 2, Math.max(1, py(column.min[start]) - py(column.max[start])));
          x.closePath();
          x.fill();
          start = -1;
        }
      }
      x.restore();
    }
    x.strokeStyle = color;
    x.lineWidth = width;
    x.lineJoin = 'round';
    x.setLineDash(dash);
    x.beginPath();
    let open = false;
    for (let i = 0; i < n; i++) {
      const v = column.avg[i];
      if (v == null) {open = false; continue;}
      if (open) x.lineTo(px(t(i)), py(v));
      else {
        x.moveTo(px(t(i)), py(v));
        if (i + 1 >= n || column.avg[i + 1] == null) x.lineTo(px(t(i)) + 1.5, py(v)); // a lone bucket is still visible
      }
      open = true;
    }
    x.stroke();
    x.setLineDash([]);
  }
  function hatch(x, left, top, width, height, label) {
    if (width < 2) return;
    x.save();
    x.beginPath();
    x.rect(left, top, width, height);
    x.clip();
    x.strokeStyle = css('--chart-hidden');
    x.lineWidth = 1;
    x.globalAlpha = 0.55;
    x.beginPath();
    for (let d = -height; d < width; d += 8) {x.moveTo(left + d, top + height); x.lineTo(left + d + height, top);}
    x.stroke();
    x.restore();
    if (label && x.measureText(label).width + 12 < width) {
      x.fillStyle = css('--chart-axis');
      x.textAlign = 'center';
      x.textBaseline = 'middle';
      x.fillText(label, left + width / 2, top + height / 2);
    }
  }
  const el = (tag, cls, text) => {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text != null) node.textContent = text;
    return node;
  };
  const button = (cls, text, title, onClick) => {
    const b = el('button', cls, text);
    b.type = 'button';
    if (title) {b.title = title; b.setAttribute('aria-label', title);}
    if (onClick) b.onclick = onClick;
    return b;
  };
  async function getJSON(url, signal) {
    const timer = new AbortController();
    const timeout = setTimeout(() => timer.abort(), 60000);
    const abort = () => timer.abort();
    signal?.addEventListener('abort', abort);
    try {
      const r = await fetch(url, {signal: timer.signal});
      const data = await r.json().catch(() => null);
      if (!r.ok) {
        const error = new Error(data?.error || `HTTP ${r.status}`);
        error.status = r.status;
        throw error;
      }
      return data;
    } catch (e) {
      if (e.name === 'AbortError' && !signal?.aborted) throw new Error('No answer from the server within 60 s');
      throw e;
    } finally {
      clearTimeout(timeout);
      signal?.removeEventListener('abort', abort);
    }
  }

  /* ============================================================ one mounted timeline */
  class View {
    /* options: page 'overview'|'alarms', root, filters() -> URLSearchParams without times (alarms page), inputs() -> [{id,name}],
       inputSelect / metricSelect (existing elements moved into the timeline), onWindow(live).
       2.9.0: panel 'values' (a panel beside the chart) | 'list' (the page has its own alarm list), match(row) applied to every
       alarm drawn or counted, onMoment() when the chosen moment changed, onChoose(pointerType) after a click chose one,
       onLane(code) / onHide(code) / only() for the lane names, toolbarHost (the time controls go there). */
    constructor(options) {
      this.o = options;
      this.data = {};
      this.errors = {};
      this.abort = {};
      this.cache = new Map();
      this.cursor = null;
      this.list = options.panel === 'list';
      this.pointers = new Map();
      this.spansApproximate = false;
      this.build();
      views.push(this);
      // the alarm names and advice; until they are there the codes are shown
      if (typeof siStatus !== 'undefined') siStatus.loadCatalog().then(() => {this.alarmKey = this.layerKey = ''; this.schedule();});
    }

    /* ---------------------------------------------------------- DOM */
    build() {
      const root = this.o.root;
      root.classList.add('tl');
      root.tabIndex = 0;
      root.setAttribute('role', 'group');
      root.setAttribute('aria-label', 'Timeline');
      const hintId = `tl-help-${this.o.page}`;
      root.setAttribute('aria-describedby', hintId);

      const bar = el('div', 'tl-toolbar');
      if (this.o.inputSelect) {
        const label = el('label', 'tl-field', 'Input');
        label.append(this.o.inputSelect);
        bar.append(label);
      }
      this.presets = el('div', 'segmented tl-presets');
      this.presets.setAttribute('role', 'group');
      this.presets.setAttribute('aria-label', 'Time range');
      this.presetSelect = el('select', 'tl-preset-select');
      this.presetSelect.setAttribute('aria-label', 'Time range');
      for (const [seconds, short, long] of PRESETS) {
        const b = button('', short, `Last ${long}, live`, () => setPreset(seconds));
        b.dataset.preset = seconds;
        this.presets.append(b);
        this.presetSelect.add(new Option(long, seconds));
      }
      this.presetSelect.add(new Option('Custom window', ''));
      this.presetSelect.onchange = () => (this.presetSelect.value ? setPreset(+this.presetSelect.value) : this.toggleCustom(true));
      this.customButton = button('', 'Custom…', 'Choose From and To', () => this.toggleCustom());
      this.customButton.classList.add('tl-custom-button');
      const moves = el('div', 'tl-moves');
      moves.append(
        button('icon', '−', 'Zoom out', () => this.zoom(2)), button('icon', '+', 'Zoom in', () => this.zoom(0.5)),
        button('icon', '‹', 'Earlier', () => this.pan(-0.5)), button('icon', '›', 'Later', () => this.pan(0.5)));
      this.liveButton = button('tl-live', 'Live', '', () => setLive(!S.live));
      bar.append(this.presets, this.presetSelect, this.customButton, moves);

      const sub = el('div', 'tl-sub');
      this.windowLabel = el('span', 'tl-window mono');
      this.backButton = button('', 'Back', 'Back to the previous window (Backspace)', () => goBack());
      this.tableButton = button('', 'Table', 'Show the window as a table', () => this.toggleTable());
      this.tableButton.setAttribute('aria-pressed', 'false');
      if (this.o.toolbarHost) {
        bar.append(this.backButton, this.liveButton);
        sub.append(this.windowLabel, this.tableButton);
      } else {
        bar.append(this.liveButton);
        sub.append(this.windowLabel, this.backButton, this.tableButton);
      }

      this.custom = el('div', 'tl-custom hidden');
      this.from = el('input');
      this.to = el('input');
      for (const [input, name, id] of [[this.from, 'From', 'from'], [this.to, 'To', 'to']]) {
        input.type = 'datetime-local';
        input.step = 1;
        input.id = `tl-${this.o.page}-${id}`;
        const label = el('label', '', name + ' ');
        const tz = el('span', 'tz');
        tz.dataset.tzLabel = '';
        label.append(tz, input);
        this.custom.append(label);
      }
      this.custom.append(button('primary', 'Apply', '', () => this.applyCustom()));

      this.linkSelect = el('select', 'tl-link-metric');
      this.linkSelect.setAttribute('aria-label', 'Link values shown');
      for (const [value, text] of [['packets', 'Packets'], ['rtt', 'RTT'], ['buffer', 'Buffer and latency']])
        this.linkSelect.add(new Option(text, value));
      this.linkSelect.value = S.linkMetric;
      this.linkSelect.onchange = () => {
        S.linkMetric = this.linkSelect.value;
        store.set('linkMetric', S.linkMetric);
        this.data.link = null;
        this.draw();
        this.load();
      };

      const body = el('div', 'tl-body'), main = el('div', 'tl-main');
      // The chart. On a narrow Alarms page it is split after the alarm lanes, so that the list can stand between them (`slot`).
      const part = (cls) => {
        const stage = el('div', 'tl-stage ' + cls), base = el('canvas', 'tl-data'), over = el('canvas', 'tl-over'), layer = el('div', 'tl-layer');
        base.setAttribute('aria-hidden', 'true');
        over.setAttribute('aria-hidden', 'true');
        stage.append(base, over, layer);
        return {stage, base, over, layer, offset: 0, height: 0};
      };
      this.parts = [part('tl-upper')];
      if (this.list) this.parts.push(part('tl-lower hidden'));
      this.stage = this.parts[0].stage;
      this.slot = el('div', 'tl-slot');
      this.strip = el('canvas', 'tl-strip');
      this.strip.title = 'Recorded history. Drag the frame or click to move the window.';
      this.hint = el('p', 'tl-hint');
      this.hint.id = hintId;
      this.hint.textContent = `Point at the graph to see a moment; click to ${this.list ? 'list its alarms' : 'show its values in the panel'}. ` +
        'Drag to zoom, Shift+drag or drag the time axis to move, ' +
        `${/Mac/.test(navigator.platform) ? '⌘' : 'Ctrl'}+wheel or pinch to zoom. Keys: ← → Enter Esc + − N P L Backspace.`;
      this.toast = el('div', 'tl-wheel-hint hidden', `Use ${/Mac/.test(navigator.platform) ? '⌘' : 'Ctrl'} + wheel to zoom the timeline`);
      this.stage.append(this.toast);
      this.table = el('div', 'table-wrap tl-table hidden');
      // the card beside the pointer: never takes the pointer, never changes anything
      this.card = el('div', 'tl-card hidden');
      this.card.setAttribute('aria-hidden', 'true');
      document.body.append(this.card);

      this.readout = el('aside', 'tl-readout');
      this.readout.setAttribute('aria-label', 'Values at the chosen time');
      this.buildReadout();
      if (this.list) {
        const legend = el('div', 'tl-series');
        legend.append(this.rows, this.more);
        main.append(this.stage, this.slot, this.parts[1].stage, legend, this.strip, this.hint, this.table);
        body.append(main);
      } else {
        main.append(this.stage, this.strip, this.hint, this.table);
        body.append(main, this.readout);
      }
      this.announcer = el('div', 'sr-only');
      this.announcer.setAttribute('aria-live', 'polite');
      if (this.o.toolbarHost) {
        this.o.toolbarHost.replaceChildren(bar, this.custom);
        root.replaceChildren(sub, body, this.announcer);
      } else root.replaceChildren(bar, sub, this.custom, body, this.announcer);
      this.bind();
    }

    buildReadout() {
      const head = el('div', 'tl-head');
      this.timeText = el('strong', 'mono');
      this.agoText = el('span', 'tl-ago');
      this.unpin = button('tl-unpin', 'Back to latest', 'Show the newest values (Esc)', () => setPin(null));
      const top = el('div', 'tl-head-row');
      top.append(this.timeText, this.unpin);
      const nav = el('div', 'tl-head-row tl-alarm-nav');
      nav.append(button('', '‹ alarm', 'Go to the previous alarm (P)', () => this.alarmStep(-1)),
        button('', 'alarm ›', 'Go to the next alarm (N)', () => this.alarmStep(1)));
      this.timeInput = el('input');
      this.timeInput.type = 'datetime-local';
      this.timeInput.step = 1;
      this.timeInput.id = `tl-${this.o.page}-at`;
      this.timeInput.setAttribute('aria-label', 'Choose a time');
      this.timeInput.onchange = () => {
        const t = parseZonedInput(this.timeInput.value);
        if (Number.isFinite(t)) this.pinTime(t);
      };
      head.append(top, this.agoText, nav, this.timeInput);

      // the head stays, everything below it scrolls inside the panel
      this.scroll = el('div', 'tl-scroll');
      this.scroll.tabIndex = 0;
      this.scroll.setAttribute('role', 'region');
      this.scroll.setAttribute('aria-label', 'Alarms and values');
      this.moreBelow = button('tl-more-below hidden', 'more below ▾', 'Scroll the panel down',
        () => this.scroll.scrollBy({top: this.scroll.clientHeight * 0.8}));
      this.scroll.onscroll = () => this.showMoreBelow();

      const section = (title) => {
        const box = el('section'), h = el('h4', '', title), note = el('small', 'tl-res');
        h.append(note);
        box.append(h);
        this.scroll.append(box);
        return {box, note, title: h.firstChild};
      };
      this.readout.append(head, this.scroll, this.moreBelow);
      this.alarmBox = section('Alarms');
      this.alarmList = el('div', 'tl-alarms');
      this.alarmBox.box.append(this.alarmList);
      this.alarmList.onclick = (e) => this.alarmClick(e);
      this.rateBox = section('Bitrate');
      this.search = el('input', 'tl-search hidden');
      this.search.type = 'search';
      this.search.placeholder = 'Find a PID…';
      this.search.setAttribute('aria-label', 'Find a PID');
      this.search.oninput = () => this.filterRows();
      this.rows = el('div', 'tl-rows');
      this.more = el('details', 'tl-more hidden');
      this.moreSummary = el('summary');
      this.moreRows = el('div', 'tl-rows');
      this.more.append(this.moreSummary, this.search, this.moreRows);
      this.rateBox.box.append(this.rows, this.more);
      this.netBox = section('Network & clock');
      this.netRow = el('div', 'tl-row');
      this.netName = el('span', 'tl-name');
      this.netValue = el('span', 'tl-value mono');
      this.netRow.append(this.netName, this.netValue);
      this.netBox.box.append(this.netRow);
      this.linkBox = section('SRT link');
      this.linkRows = el('div', 'tl-link');
      this.linkBox.box.append(this.linkRows);
      this.scteBox = section('SCTE-35 nearby');
      this.scteList = el('div', 'tl-alarms');
      this.scteBox.box.append(this.scteList);
    }

    /* ---------------------------------------------------------- state and loading */
    visible() {return !!this.o.root.offsetParent || this.o.root.getClientRects().length > 0;}

    // The input whose bitrate and network tracks are shown.
    focus() {
      if (this.o.page === 'overview') return this.o.inputSelect.value || '';
      const chosen = this.o.selected();
      if (chosen.length === 1) return chosen[0];
      const known = chosen.length ? chosen : this.o.inputs().map((i) => i.id);
      if (known.includes(S.input)) return S.input;
      const alarming = this.data.spans?.rows?.find((r) => known.includes(r.stream_id));
      return alarming?.stream_id || known[0] || '';
    }

    nameOf(id) {return this.o.inputs().find((i) => i.id === id)?.name || id;}

    onState(what) {
      if (this.o.page === 'overview' && what === 'input' && S.input && this.o.inputSelect.value !== S.input &&
          [...this.o.inputSelect.options].some((o) => o.value === S.input)) this.o.inputSelect.value = S.input;
      if (!this.visible()) {this.hideCard(); return;}
      if (this.o.onMoment && this.moment !== S.around) {this.moment = S.around; this.o.onMoment();}
      if (what === 'pin' || what === 'selection') {
        this.renderChrome();
        this.draw();
        this.loadDetail();
        this.loadMessages();
        this.loadAlarmCause();
        return;
      }
      this.renderChrome();
      this.draw(); // what is in memory, stretched to the new window at once
      clearTimeout(this.debounce);
      this.debounce = setTimeout(() => this.load(), what === 'input' ? 0 : 150);
      if (what === 'window') this.o.onWindow?.(S.live);
    }

    // Called when the page is shown, the filters change or the input is chosen.
    show() {
      if (this.o.page === 'overview') {
        if (S.input && [...this.o.inputSelect.options].some((o) => o.value === S.input)) this.o.inputSelect.value = S.input;
        else S.input = this.o.inputSelect.value;
      }
      this.renderChrome();
      this.draw();
      return this.load();
    }

    // The 5 s tick of app.js: only a live window moves, and only as often as a bucket changes.
    tick() {
      if (!S.live || !this.visible() || this.pointers.size) return Promise.resolve();
      const span = S.until - S.since;
      S.until = now();
      S.since = S.until - span;
      const step = this.data.rates?.ts.step || this.data.series?.step || chooseStep(span, this.plotWidth());
      if (Date.now() - (this.loadedAt || 0) < Math.min(60, Math.max(5, step)) * 1000 - 500) return Promise.resolve();
      return this.load({tail: true});
    }

    plotWidth() {return Math.max(100, (this.stage.clientWidth || 1000) - this.gutter() - 10);}
    gutter() {return this.stage.clientWidth < 560 ? 52 : this.list && this.stage.clientWidth >= 640 ? 210 : 148;}
    collapsed() {return this.list ? S.collapsedAlarms : S.collapsed;}

    url(path, params) {return `${path}?${new URLSearchParams(params)}`;}

    async fetchCached(url, signal, fixed) {
      if (fixed && this.cache.has(url)) return this.cache.get(url);
      const data = await getJSON(url, signal);
      if (fixed) {
        this.cache.set(url, data);
        if (this.cache.size > 20) this.cache.delete(this.cache.keys().next().value);
      }
      return data;
    }

    // Each track loads and draws on its own; a failed one shows its own message.
    track(name, work, apply) {
      this.abort[name]?.abort();
      const controller = (this.abort[name] = new AbortController());
      return work(controller.signal).then((data) => {
        if (controller.signal.aborted) return;
        apply(data);
        delete this.errors[name];
        this.schedule();
      }).catch((e) => {
        if (controller.signal.aborted) return;
        this.errors[name] = e.message;
        this.schedule();
      });
    }

    schedule() {
      if (this.pending) return;
      this.pending = requestAnimationFrame(() => {
        this.pending = 0;
        this.renderChrome();
        this.draw();
      });
    }

    async load({tail = false} = {}) {
      if (!this.visible()) return;
      const id = this.focus(), win = windowNow(), span = win.until - win.since;
      const step = chooseStep(span, this.plotWidth()), fixed = !S.live;
      const metric = this.o.metric();
      this.loadedAt = Date.now();
      if (id !== this.loadedInput) {
        this.data.rates = this.data.series = this.data.scte = this.data.stripSeries = this.data.link = null;
        this.loadedInput = id;
        this.shape = '';
      }
      const windowKey = [id, step, Math.round(span)].join('|');
      const fresh = !tail || windowKey !== this.windowKey;
      this.windowKey = windowKey;
      const waiting = fresh ? setTimeout(() => this.o.root.classList.add('tl-loading'), 150) : 0;
      const range = {since: win.since.toFixed(3), until: win.until.toFixed(3)};
      const jobs = [];
      jobs.push(this.loadSpans(win, step, fixed));
      if (id) {
        const base = `/api/streams/${encodeURIComponent(id)}`;
        const rates = this.data.rates;
        const rateTail = !fresh && rates?.v === 2 && rates.ts.avg.length;
        jobs.push(this.track('rates', async (signal) => {
          if (rateTail) {
            const from = Math.floor((win.until - 2 * Math.max(rates.ts.step, rates.pids.step) - 5) / rates.pids.step) * rates.pids.step;
            const add = await getJSON(this.url(base + '/bitrates', {since: from, until: range.until, step: rates.ts.step, format: 'columns'}), signal);
            return this.mergeRates(rates, add, win.since);
          }
          const data = await this.fetchCached(this.url(base + '/bitrates', {...range, step, format: 'columns'}), signal, fixed);
          return data.v ? data : adaptRates(data, win.since, win.until);
        }, (data) => {
          this.data.rates = data;
          assignSlots(slotsOf(id), data.pids.series, hiddenOf(id));
        }));
        const series = this.data.series;
        const seriesTail = !fresh && series?.fields[metric];
        jobs.push(this.track('series', async (signal) => {
          if (seriesTail) {
            const from = Math.floor((win.until - 2 * series.step - 5) / series.step) * series.step;
            const add = await getJSON(this.url(base + '/series', {since: from, until: range.until, step: series.step, fields: metric, format: 'columns'}), signal);
            const next = {...series, fields: {[metric]: {}}};
            for (const stat of ['avg', 'max', 'sum']) {
              const old = series.fields[metric][stat], update = add.fields?.[metric]?.[stat];
              if (!old || !update) continue;
              const merged = mergeColumn({t0: series.t0, step: series.step, avg: old}, {t0: add.t0, step: add.step, avg: update}, win.since);
              next.fields[metric][stat] = merged.avg;
              next.t0 = merged.t0;
            }
            return next;
          }
          const data = await this.fetchCached(this.url(base + '/series', {...range, step, fields: metric, format: 'columns'}), signal, fixed);
          return data.v ? data : adaptSeries(data, win.since, win.until, metric);
        }, (data) => {this.data.series = data;}));
        jobs.push(this.track('scte', (signal) => this.fetchCached(
          this.url('/api/scte35', {...range, stream_id: id, fields: 'summary', limit: 500}), signal, fixed),
        (data) => {this.data.scte = data;}));
        jobs.push(this.loadStrip(id, win));
        if (causes()) jobs.push(this.loadLink(id, win, step));
      }
      await Promise.all(jobs);
      clearTimeout(waiting);
      this.o.root.classList.remove('tl-loading');
      if (S.pin != null && fresh) this.loadDetail();
      this.loadMessages();
      this.loadAlarmCause();
    }

    // Link statistics and the cause of errors; nothing from a server that does not have the address.
    loadLink(id, win, step) {
      const params = {channel: id, since: win.since.toFixed(3), until: win.until.toFixed(3),
        step: S.linkMetric === 'buffer' && isSrt(this.o.input(id)) ? Math.max(60, step) : step};
      return this.track('link', (signal) => siLinkLoss.load(this.url('/api/link-loss', params), (url) => getJSON(url, signal)),
        (data) => {this.data.link = data;});
    }

    // The cause of the selected alarm, asked for its own span: the events and counts of the window would be wrong here.
    loadAlarmCause() {
      const sel = this.list ? null : S.selected; // the Alarms list asks for its own
      if (!sel || !causes() || !siLinkLoss.CAUSE_CODES.has(sel.code)) {this.data.alarmCause = null; this.causeKey = ''; return;}
      const of = `${sel.stream_id}|${sel.code}|${sel.pid}`, params = {channel: sel.stream_id, ...siLinkLoss.spanWindow(sel)};
      const key = `${of}|${params.since}|${params.until}`;
      const waiting = this.data.alarmCause?.doc?.causes?.events?.some((e) => e.reason === 'waiting');
      if (key === this.causeKey && !waiting) return;
      this.causeKey = key;
      this.track('alarmCause', (signal) => siLinkLoss.load(this.url('/api/link-loss', params), (url) => getJSON(url, signal)),
        (doc) => {this.data.alarmCause = {of, doc};});
    }

    // The stored messages of the selected alarm.
    loadMessages() {
      const sel = this.list ? null : S.selected;
      if (!sel) {this.data.messages = null; this.messageKey = ''; return;}
      const key = JSON.stringify([sel.stream_id, sel.code, sel.pid, Math.floor(sel.start), Math.ceil(sel.end)]);
      if (key === this.messageKey) return;
      this.messageKey = key;
      const params = {stream_ids: sel.stream_id, codes: sel.code, since: (sel.start - 1).toFixed(3), until: (sel.end + 1).toFixed(3), limit: 50};
      if (sel.pid != null) params.pid = sel.pid;
      this.track('messages', (signal) => getJSON(this.url('/api/alarms/list', params), signal).catch((e) => {
        if (signal.aborted) throw e;
        return false;
      }), (rows) => {
        const of = `${sel.stream_id}|${sel.code}|${sel.pid}`;
        this.data.messages = {of, rows: rows && rows.filter((m) => m.code === sel.code && (m.pid ?? null) === sel.pid).sort((a, b) => a.ts - b.ts)};
        this.alarmKey = '';
      });
    }

    mergeRates(rates, add, from) {
      if (!add.v) return rates;
      const ts = mergeColumn(rates.ts, add.ts, from);
      const t0 = Math.max(rates.pids.t0, Math.floor(from / rates.pids.step) * rates.pids.step);
      const byPid = new Map(rates.pids.series.map((s) => [s.pid, s]));
      const incoming = new Map(add.pids.series.map((s) => [s.pid, s]));
      const series = [...new Set([...byPid.keys(), ...incoming.keys()])].map((pid) => {
        const old = byPid.get(pid), update = incoming.get(pid);
        const length = Math.max(1, rates.pids.series[0]?.avg.length || 0);
        const base = {t0: rates.pids.t0, step: rates.pids.step, ...(old || {avg: new Array(length).fill(null)})};
        const zero = {avg: (add.pids.series[0]?.avg || []).map((v) => (v == null ? null : 0))};
        const merged = mergeColumn(base, {t0: add.pids.t0, step: add.pids.step, ...(update || zero)}, from);
        return {...(update || old), avg: merged.avg, min: merged.min, max: merged.max};
      });
      series.sort((a, b) => (a.pid < 0) - (b.pid < 0) || a.pid - b.pid);
      return {...rates, since: from, until: add.until, ts, pids: {...rates.pids, t0, series}};
    }

    spanParams(win, step) {
      const params = this.o.page === 'overview' ? new URLSearchParams() : new URLSearchParams(this.o.filters());
      if (this.o.page === 'overview') params.set('stream_ids', this.focus() || '-');
      params.set('since', (+win.since).toFixed(3));
      params.set('until', (+win.until).toFixed(3));
      if (step) params.set('step', step);
      return params;
    }

    async fetchSpans(win, step, signal, fixed) {
      if (!this.spansApproximate) {
        try {
          return await this.fetchCached('/api/alarms/spans?' + this.spanParams(win, step), signal, fixed);
        } catch (e) {
          if (e.status !== 404) throw e;
          this.spansApproximate = true; // an older alarm service
        }
      }
      const params = this.spanParams(win);
      params.set('buckets', 200);
      return adaptTimeline(await this.fetchCached('/api/alarms/timeline?' + params, signal, fixed));
    }

    loadSpans(win, step, fixed) {
      return this.track('spans', (signal) => this.fetchSpans(win, step, signal, fixed), (data) => {
        const before = this.focus();
        this.data.spans = data;
        this.checkSelection(win, data);
        if (this.o.page === 'alarms' && before !== this.focus()) setTimeout(() => this.load());
      });
    }

    // A live refresh may lengthen the selected alarm; once it is gone from the data the selection ends.
    checkSelection(win, data) {
      const sel = S.selected;
      if (!sel || !this.visible()) return;
      const rows = data.approximate ? (data.rows || []).map((s) => ({...s, pid: sel.pid})) : data.rows || [];
      const kept = keepSelection(sel, rows), touches = (w) => w.since <= sel.end && w.until >= sel.start;
      if (kept) {
        S.selected = kept;
        if (kept.end !== sel.end || kept.start !== sel.start) {this.loadMessages(); this.loadAlarmCause();}
      } else if (touches(win) || !touches(windowNow())) S.selected = null; // else: an answer for an older window
    }

    // The overview strip: a longer stretch of history with the window as a frame.
    loadStrip(id, win) {
      const end = now(), span = win.until - win.since;
      const length = Math.min(MAX_SPAN, Math.max(6 * 3600, span * 6, end - win.since + span));
      const key = [id, Math.round(Math.log2(length) * 4), Math.floor(end / 60), this.o.page === 'alarms' ? this.o.filters() : ''].join('|');
      if (key === this.stripKey) return Promise.resolve();
      this.stripKey = key;
      const from = end - length, step = chooseStep(length, Math.min(600, this.plotWidth()));
      return this.track('strip', async (signal) => {
        const series = await getJSON(this.url(`/api/streams/${encodeURIComponent(id)}/series`,
          {since: from.toFixed(0), until: end.toFixed(0), step, fields: 'bitrate_bps', format: 'columns'}), signal);
        const spans = (await this.fetchSpans({since: from, until: end}, step, signal, false).catch(() => null)) || {rows: []};
        return {since: from, until: end, series: series.v ? series : adaptSeries(series, from, end, 'bitrate_bps'), spans};
      }, (data) => {this.data.strip = data;});
    }

    // Exact 1 s values, messages and markers around the pinned time.
    loadDetail() {
      const t = S.pin, id = this.focus();
      this.data.detail = null;
      if (t == null) {this.schedule(); return Promise.resolve();}
      const range = (pad) => ({since: (t - pad).toFixed(3), until: (t + pad).toFixed(3)});
      const base = `/api/streams/${encodeURIComponent(id)}`, metric = this.o.metric();
      return this.track('detail', async (signal) => {
        const filters = this.o.page === 'overview' ? new URLSearchParams({stream_ids: id || '-'}) : new URLSearchParams(this.o.filters());
        for (const [k, v] of Object.entries(range(15))) filters.set(k, v);
        filters.set('limit', 50);
        const quiet = (p) => p.catch(() => null);
        const [rates, series, alarms, scte] = await Promise.all([
          id ? quiet(getJSON(this.url(base + '/bitrates', {...range(30), step: 1, format: 'columns'}), signal)) : null,
          id ? quiet(getJSON(this.url(base + '/series', {...range(30), step: 1, fields: metric, format: 'columns'}), signal)) : null,
          this.list ? null : quiet(getJSON('/api/alarms/list?' + filters, signal)),
          id && !this.list ? quiet(getJSON(this.url('/api/scte35', {...range(30), stream_id: id, fields: 'summary', limit: 20}), signal)) : null,
        ]);
        return {t, id, metric, rates: rates?.v ? rates : null, series: series?.v ? series : null, alarms, scte};
      }, (data) => {this.data.detail = data;});
    }

    /* ---------------------------------------------------------- values */
    // The columns that answer for time t: the pin's exact data when t is the pin, else the window's.
    ratesAt(t) {
      const d = this.data.detail;
      return d && d.t === t && d.id === this.focus() && d.rates && sampleAt(d.rates.ts, t) ? d.rates : this.data.rates;
    }
    metricColumn(source) {
      const metric = this.o.metric(), field = source?.fields?.[metric];
      if (!field) return null;
      const stat = metricStat(metric);
      const values = field[stat] || field.max || field.avg;
      return values ? {t0: source.t0, step: source.step, avg: values} : null;
    }
    metricAt(t) {
      const d = this.data.detail;
      if (d && d.t === t && d.id === this.focus() && d.metric === this.o.metric()) {
        const exact = sampleAt(this.metricColumn(d.series), t);
        if (exact) return exact;
      }
      return sampleAt(this.metricColumn(this.data.series), t);
    }
    pidColumn(rates, series) {return {t0: rates.pids.t0, step: rates.pids.step, avg: series.avg, min: series.min, max: series.max};}
    // The spans that are drawn and counted: those that pass the page's filter.
    matching(rows) {return this.o.match ? rows.filter(this.o.match) : rows;}
    spans() {return this.matching(this.data.spans?.rows || []);}
    // Called by the page when its filter changed.
    refilter() {
      this.layerKey = this.tableKey = this.alarmKey = '';
      this.hideCard();
      this.draw();
    }

    latestTime() {
      const ts = this.data.rates?.ts;
      if (ts) for (let i = ts.avg.length - 1; i >= 0; i--) if (ts.avg[i] != null) return ts.t0 + i * ts.step + ts.step / 2;
      return windowNow().until;
    }

    /* ---------------------------------------------------------- chrome: toolbar, headers, row labels */
    renderChrome() {
      const win = windowNow(), span = win.until - win.since;
      for (const b of this.presets.children) b.classList.toggle('active', +b.dataset.preset === S.preset);
      this.presetSelect.value = S.preset || '';
      this.customButton.classList.toggle('active', !S.preset);
      const behind = now() - win.until;
      this.liveButton.classList.toggle('on', S.live);
      this.liveButton.textContent = S.live ? 'Live' : behind > 3 ? `Paused · ${ago(behind)} behind` : 'Paused';
      this.liveButton.title = S.live ? 'Following now; click to pause' : 'Click to resume live';
      this.liveButton.setAttribute('aria-pressed', String(S.live));
      const step = this.data.rates?.ts.step || this.data.series?.step;
      this.windowLabel.textContent = `${fmtTime(win.since)} → ${fmtTime(win.until)} ${zoneAbbr(win.until)} · ${ago(span)}` +
        (step ? ` · ${step < 60 ? step + ' s' : step / 60 + ' min'} steps` : '');
      this.backButton.disabled = !S.back.length;
      if (!this.custom.contains(document.activeElement)) {
        this.from.value = zonedInput(win.since);
        this.to.value = zonedInput(win.until);
      }
    }
    toggleCustom(show) {
      this.custom.classList.toggle('hidden', show === undefined ? !this.custom.classList.contains('hidden') : !show);
      renderZoneLabels();
      if (!this.custom.classList.contains('hidden')) this.from.focus();
    }
    applyCustom() {
      const since = parseZonedInput(this.from.value), until = parseZonedInput(this.to.value);
      if (!Number.isFinite(since) || !Number.isFinite(until) || until <= since || until - since > MAX_SPAN) {
        window.toast('Choose a valid time window of up to 30 days');
        return;
      }
      this.custom.classList.add('hidden');
      setWindow(since, until);
    }
    zoom(factor) {
      const win = windowNow(), at = S.pin ?? (S.live && factor !== 1 ? win.until : (win.since + win.until) / 2);
      const next = zoomAt(win, at, factor, now());
      setWindow(next.since, next.until, {keepLive: S.live && S.pin == null && next.until >= now() - 1});
    }
    pan(share) {
      const win = windowNow(), next = panWindow(win, (win.until - win.since) * share, now());
      setWindow(next.since, next.until, {keepLive: share > 0 && next.until >= now() - 1});
    }
    // Choose the moment `around`; its line is at t (or its middle), inside the window.
    choose(around, t) {
      const win = windowNow();
      setPin(Math.min(win.until, Math.max(win.since, t ?? (around.since + around.until) / 2)), around);
    }
    chooseTime(t) {this.choose(momentOf(null, t, this.slack()), t);}
    pinTime(t) {
      const win = windowNow(), span = win.until - win.since;
      t = Math.min(now(), t);
      if (t < win.since || t > win.until) setWindow(t - span / 2, t + span / 2);
      S.selected = null;
      this.chooseTime(t);
    }
    // Earlier / later: the previous or next group of bars that pass the filter.
    alarmStep(direction) {
      const next = momentStep(this.spans(), S.around, direction, this.slack());
      if (!next) window.toast(`No ${direction < 0 ? 'earlier' : 'later'} alarm in this window`);
      else {S.selected = null; this.choose(next, next.since);}
    }

    /* ---------------------------------------------------------- layout */
    // The lane of one alarm type: its plain name.
    laneName(code) {
      const name = alarmInfo(code)?.name || code;
      return tr()?.number(code) ? tr().title(code) : name;
    }
    alarmRows() {
      const spans = this.spans(), chosen = this.o.page === 'alarms' ? this.o.selected() : [this.focus()];
      const order = this.o.inputs().map((i) => i.id);
      const codes = (list, indent) => spanRows(list, (s) => s.code)
        .sort((a, b) => (tr()?.rank(a.key) ?? 0) - (tr()?.rank(b.key) ?? 0)     // P1, P2, P3, Other; inside P1 to P3 by number
          || String(tr()?.number(a.key) || '').localeCompare(String(tr()?.number(b.key) || ''), undefined, {numeric: true})
          || a.priority - b.priority || a.key.localeCompare(b.key))
        .map((r) => ({...r, label: `${tr()?.label(r.key) || ''} ${this.laneName(r.key)}`.trim(), kind: 'code', indent}));
      if (this.o.page === 'overview' || chosen.length === 1) return codes(spans, false);
      const rows = [];
      const inputs = spanRows(spans, (s) => s.stream_id);
      for (const id of chosen) if (!inputs.some((r) => r.key === id)) inputs.push({key: id, priority: 4, spans: [], count: 0});
      inputs.sort((a, b) => order.indexOf(a.key) - order.indexOf(b.key));
      for (const row of inputs) {
        rows.push({...row, label: this.nameOf(row.key), kind: 'input', open: S.expanded.has(row.key)});
        if (S.expanded.has(row.key)) rows.push(...codes(row.spans, true));
      }
      return rows;
    }

    layout() {
      const narrow = this.stage.clientWidth < 560;
      const tracks = [];
      let y = 0;
      const add = (name, title, body) => {
        const collapsed = !!this.collapsed()[name];
        const track = {name, title, top: y, head: 28, y: y + 28, h: collapsed ? 0 : body, collapsed};
        y = track.y + track.h + 8;
        tracks.push(track);
        return track;
      };
      const all = this.alarmRows(), rowH = narrow ? 34 : 22;
      const rows = S.allRows || this.list ? all : all.slice(0, 12);
      // the row of the selected alarm is shown even when the list of rows is cut
      const chosen = S.selected && all.find((r, i) => i >= rows.length && r.spans.some((s) => sameAlarm(s, S.selected)));
      if (chosen && rows.length) rows[rows.length - 1] = chosen;
      const input = this.focus(), who = this.o.page === 'alarms' && input ? ` · ${this.nameOf(input)}` : '';
      const alarms = add('alarms', 'Alarms' + (this.data.spans?.approximate ? ' · approximate' : ''),
        Math.max(1, rows.length) * rowH + (all.length > 12 && !this.list ? 24 : 0));
      const hidden = new Map();
      for (const row of all) if (!rows.includes(row) && row.kind === 'code') {
        const group = tr()?.label(row.key) || 'more';
        hidden.set(group, (hidden.get(group) || 0) + 1);
      }
      Object.assign(alarms, {rows, rowH, total: all.length, hidden: [...hidden].map(([group, n]) => `${n} ${group}`).join(', '), cut: all.length - rows.length});
      if (input) {
        add('bitrate', 'Bitrate' + who, narrow ? 180 : 220);
        add('network', 'Network & clock' + who, 130);
        const source = this.o.input(input), link = causes() && siLinkLoss.available();
        if (link && isSrt(source)) add('link', `${linkName(source)} link${who}`, narrow ? 100 : 110);
        const found = link && this.data.link?.causes;
        if (found && (found.events?.length || (isSrt(source) && found.available === false))) add('cause', 'Cause of errors' + who, 22);
        if (this.data.scte?.length) add('scte', 'SCTE-35' + who, 26);
      }
      const split = this.list && window.matchMedia?.('(max-width: 999px)').matches && tracks.length > 1 ? tracks[1].top : null;
      return {tracks, axis: y, height: y + 24, left: this.gutter(), width: this.plotWidth(), narrow, split};
    }

    // Headers and row labels are real HTML over the canvas; rebuilt only when they change.
    renderLayer(g) {
      const key = JSON.stringify([g.narrow, g.width > 0, g.split, this.o.only?.(), this.o.page, S.scale, this.o.metric(), Object.keys(this.errors), this.errors,
        g.tracks.map((t) => [t.name, t.title, t.y, t.h, t.collapsed, t.total, t.rows?.map((r) => [r.key, r.label, r.open])]),
        S.linkMetric,
        this.o.page === 'alarms' ? this.focus() : '']);
      if (key === this.layerKey) return;
      this.layerKey = key;
      const focused = document.activeElement, focusKey = this.parts.some((p) => p.layer.contains(focused)) ? focused.dataset.key : null;
      const nodes = [];
      for (const track of g.tracks) {
        const head = el('div', 'tl-track-head');
        head.style.top = track.top + 'px';
        const title = button('tl-track-title', `${track.collapsed ? '▸' : '▾'} ${track.title}`, '', () => {
          this.collapsed()[track.name] = !this.collapsed()[track.name];
          store.set(this.list ? 'collapsedAlarms' : 'collapsed', this.collapsed());
          this.draw();
        });
        title.dataset.key = 'track:' + track.name;
        title.setAttribute('aria-expanded', String(!track.collapsed));
        head.append(title);
        if (track.name === 'bitrate' && !track.collapsed) {
          const scales = el('div', 'segmented tl-scale');
          scales.setAttribute('role', 'group');
          scales.setAttribute('aria-label', 'Bitrate scale');
          for (const [value, text, hint] of [['zero', '0-based', 'Axis starts at 0'], ['fit', 'Fit', 'Fit the axis to the values'],
            ['log', 'Log', 'Logarithmic axis']]) {
            const b = button(S.scale === value ? 'active' : '', text, hint, () => {
              S.scale = value;
              store.set('scale', value);
              this.draw();
            });
            b.dataset.key = 'scale:' + value;
            b.setAttribute('aria-pressed', String(S.scale === value));
            scales.append(b);
          }
          head.append(scales);
        }
        if (track.name === 'network' && this.o.metricSelect) head.append(this.o.metricSelect);
        if (track.name === 'link') {
          if (S.linkMetric === 'packets') head.append(el('span', 'tl-legend', 'red: not recovered · amber line: missing at first'));
          if (S.linkMetric === 'buffer') head.append(el('span', 'tl-legend', 'solid: buffer · dashed: latency'));
          this.linkSelect.value = S.linkMetric;
          head.append(this.linkSelect);
        }
        if (track.name === 'cause') head.append(el('span', 'tl-legend', 'L link · S source · M mixed · I interrupted · N network · R monitor · ? unknown'));
        nodes.push(head);
        const failed = this.errors[{alarms: 'spans', bitrate: 'rates', network: 'series', scte: 'scte', link: 'link'}[track.name]];
        if (failed && !track.collapsed) {
          const box = el('div', 'tl-error');
          box.style.top = track.y + 'px';
          box.append(el('span', '', failed), button('', 'Retry', '', () => {this.stripKey = ''; this.load();}));
          nodes.push(box);
        }
        if (track.name !== 'alarms' || track.collapsed) continue;
        track.rows.forEach((row, i) => {
          const input = row.kind === 'input';
          const label = el(input || this.o.onLane ? 'div' : 'button', 'tl-row-label' + (row.indent ? ' indent' : ''));
          label.style.top = track.y + i * track.rowH + 'px';
          label.style.width = (g.narrow ? g.width + g.left : g.left - 8) + 'px';
          if (input) {
            const toggle = button('tl-expand', row.open ? '▾' : '▸', `${row.open ? 'Hide' : 'Show'} the alarm types of ${row.label}`, () => {
              S.expanded[row.open ? 'delete' : 'add'](row.key);
              this.draw();
            });
            toggle.dataset.key = 'expand:' + row.key;
            const name = button('tl-input' + (this.focus() === row.key ? ' active' : ''), row.label, `Show bitrate and network of ${row.label}`,
              () => setInput(row.key));
            name.dataset.key = 'input:' + row.key;
            name.setAttribute('aria-pressed', String(this.focus() === row.key));
            label.append(toggle, name);
          } else if (this.o.onLane) {
            // the lane name filters: a click shows only this type, a second click all again
            const code = row.key, name = this.laneName(code), only = this.o.only?.() === code;
            label.classList.add('tl-lane');
            const pick = button('tl-lane-name', row.label, '', () => this.o.onLane(code));
            pick.title = `${name} (${code}): ${only ? 'show all types again' : 'show only this type'}`;
            pick.setAttribute('aria-pressed', String(only));
            pick.dataset.key = 'row:' + row.spans[0]?.stream_id + ':' + code;
            const hide = button('tl-lane-hide', '×', `Hide this type: ${name}`, () => this.o.onHide(code));
            hide.dataset.key = 'hide:' + row.spans[0]?.stream_id + ':' + code;
            label.append(pick, hide);
          } else {
            // chooses the bar of this row nearest to the time the panel shows
            label.type = 'button';
            label.dataset.key = 'row:' + row.spans[0]?.stream_id + ':' + row.key;
            label.textContent = row.label;
            label.title = `${this.laneName(row.key)} (${row.key})`;
            label.onclick = () => {
              const alarm = alarmAt(row.spans, null, null, this.panelNow(), Infinity);
              if (!alarm) return;
              this.choose(momentOf(alarm), S.pin != null ? Math.min(alarm.end, Math.max(alarm.start, S.pin)) : alarm.start);
              selectAlarm(alarm);
            };
          }
          nodes.push(label);
        });
        if (track.total > 12 && !this.list) {
          const more = button('tl-show-all', S.allRows ? 'Show fewer rows' : `Show all ${track.total}${track.hidden ? ` (${track.cut} more: ${track.hidden})` : ''}`, '', () => {
            S.allRows = !S.allRows;
            this.draw();
          });
          more.style.top = track.y + Math.max(1, track.rows.length) * track.rowH + 'px';
          more.dataset.key = 'all';
          nodes.push(more);
        }
      }
      const below = g.split == null ? [] : nodes.filter((n) => parseFloat(n.style.top) >= g.split);
      for (const node of below) node.style.top = parseFloat(node.style.top) - g.split + 'px';
      this.parts[0].layer.replaceChildren(...nodes.filter((n) => !below.includes(n)));
      this.parts[1]?.layer.replaceChildren(...below);
      if (focusKey) [...this.o.root.querySelectorAll('[data-key]')].find((n) => n.dataset.key === focusKey)?.focus();
    }

    /* ---------------------------------------------------------- drawing */
    // Where each part of the chart starts and how tall it is; one part unless the chart is split.
    sizeParts(g) {
      const [top, lower] = this.parts, split = g.split;
      Object.assign(top, {offset: 0, height: split == null ? g.height : split + 24, axis: split == null ? g.axis : split});
      if (lower) {
        lower.stage.classList.toggle('hidden', split == null);
        Object.assign(lower, {offset: split ?? 0, height: split == null ? 0 : g.height - split, axis: split == null ? 0 : g.axis - split});
      }
      for (const part of this.parts) part.stage.style.height = part.height + 'px';
      return this.parts.filter((p) => p.height);
    }

    draw() {
      if (!this.visible() || !this.stage.clientWidth) return;
      const g = (this.g = this.layout()), win = windowNow();
      const parts = this.sizeParts(g);
      this.renderLayer(g);
      const px = (t) => g.left + (g.width * (t - win.since)) / (win.until - win.since);
      for (const part of parts) {
        const x = canvasSize(part.base, this.stage.clientWidth, part.height);
        if (part.over.width !== part.base.width || part.over.height !== part.base.height) canvasSize(part.over, this.stage.clientWidth, part.height);
        x.font = `11px ${css('--mono')}`;
        x.save();
        x.beginPath();
        x.rect(0, 0, this.stage.clientWidth, part.axis);
        x.clip();
        x.translate(0, -part.offset);
        this.paint(x, g, px, win);
        x.restore();
        drawTimeAxis(x, g.left, g.width, part.axis + 4, win.since, win.until);
        x.fillStyle = css('--chart-axis');
        x.textAlign = 'right';
        x.fillText(zoneAbbr(win.until), g.left - 8, part.axis + 4);
      }
      this.drawStrip();
      this.drawCursor();
      this.renderReadoutShape();
      this.updateReadout();
      this.scheduleFit();
      if (!this.table.classList.contains('hidden')) this.renderTable();
    }

    paint(x, g, px, win) {
      // vertical guides at the axis ticks, behind every track
      x.strokeStyle = css('--chart-grid');
      x.lineWidth = 1;
      x.beginPath();
      for (const tick of timeTicks(win.since, win.until, g.width, (t) => zoneOffset(t))) {
        const at = Math.round(px(tick.t)) + 0.5;
        for (const track of g.tracks) if (track.h) {x.moveTo(at, track.y); x.lineTo(at, track.y + track.h);}
      }
      x.stroke();
      for (const track of g.tracks) {
        x.strokeStyle = css('--line');
        x.beginPath();
        x.moveTo(0, track.top + 0.5);
        x.lineTo(g.left + g.width, track.top + 0.5);
        if (track.top) x.stroke();
        if (!track.h) continue;
        x.save();
        x.beginPath();
        x.rect(g.left, track.y - 4, g.width, track.h + 8);
        if (track.name === 'alarms') this.drawAlarms(x, g, track, px, win);
        x.restore();
        if (track.name === 'bitrate') this.drawBitrate(x, g, track, px, win);
        if (track.name === 'network') this.drawNetwork(x, g, track, px, win);
        if (track.name === 'scte') this.drawScte(x, g, track, px);
        if (track.name === 'link') this.drawLink(x, g, track, px, win);
        if (track.name === 'cause') this.drawCause(x, g, track, px);
      }
      this.drawSelection(x, g, px, win);
    }

    message(x, g, track, text) {
      x.fillStyle = css('--chart-axis');
      x.textAlign = 'center';
      x.textBaseline = 'middle';
      const lines = wrapText(text, g.width - 16, (s) => x.measureText(s).width);
      lines.forEach((line, i) => x.fillText(line, g.left + g.width / 2, track.y + track.h / 2 + (i - (lines.length - 1) / 2) * 14));
    }

    drawAlarms(x, g, track, px, win) {
      if (!track.rows.length) {
        this.message(x, g, track, !this.data.spans ? 'Loading alarms…' : this.data.spans.rows?.length ? 'No alarm matches the filters'
          : 'No alarms in this window');
        return;
      }
      x.clip();
      track.rows.forEach((row, i) => {
        const top = track.y + i * track.rowH + (g.narrow ? 17 : 4), height = g.narrow ? 13 : 14;
        x.fillStyle = css('--chart-grid');
        x.fillRect(g.left, top + height / 2, g.width, 1);
        for (const span of row.spans) {
          if (span.end < win.since || span.start > win.until) continue;
          const a = Math.max(g.left, px(span.start)), b = Math.min(g.left + g.width, px(span.end));
          const share = Math.min(1, span.active_s / Math.max(1, span.end - span.start));
          const chosen = sameAlarm(span, S.selected);
          x.globalAlpha = chosen ? 1 : (0.4 + 0.6 * share) * (S.selected ? 0.35 : 1);
          x.fillStyle = groupColor(span);
          x.beginPath();
          x.roundRect(a, top, Math.max(3, b - a), height, 3);
          x.fill();
          x.globalAlpha = 1;
          if (forcedColors() || chosen) {x.strokeStyle = css('--ink'); x.lineWidth = chosen ? 2 : 1; x.stroke();}
        }
      });
    }

    visibleSeries(rates) {
      const hidden = hiddenOf(this.focus()), chosen = this.chosenPid();
      return rates.pids.series.filter((s) => !hidden.has(String(s.pid)) || String(s.pid) === chosen);
    }
    // The PID of the selected alarm, when its bitrate is in this chart.
    chosenPid() {
      const sel = S.selected;
      if (!sel || sel.pid == null || sel.stream_id !== this.focus()) return null;
      return this.data.rates?.pids.series.some((s) => s.pid === sel.pid) ? String(sel.pid) : null;
    }

    drawGaps(x, g, track, px, win, column) {
      if (!column) return;
      const limit = Math.min(win.until, now() - column.step - 3);
      let i = column.avg.findIndex((v) => v != null);
      if (i < 0) return;
      const first = column.t0 + i * column.step;
      if (first > win.since + 2 * column.step)
        hatch(x, g.left, track.y, Math.min(g.width, px(first) - g.left), track.h, `no data before ${win.until - win.since > 86400 ? dayLabel(first) : clockShort(first, true)}`);
      for (let start = -1; i <= column.avg.length; i++) {
        const t = column.t0 + i * column.step;
        const missing = t < limit && (i >= column.avg.length || column.avg[i] == null);
        if (missing && start < 0) start = t;
        if (start >= 0 && (!missing || i >= column.avg.length)) {
          const end = Math.min(missing ? limit : t, limit);
          const a = Math.max(g.left, px(start)), b = Math.min(g.left + g.width, px(end));
          if (b > a) hatch(x, a, track.y, b - a, track.h, 'no data');
          start = -1;
        }
      }
    }

    yGrid(x, g, track, values, py, format) {
      x.textAlign = 'right';
      x.textBaseline = 'middle';
      for (const v of values) {
        const y = Math.round(py(v)) + 0.5;
        x.strokeStyle = css('--chart-grid');
        x.lineWidth = 1;
        x.beginPath();
        x.moveTo(g.left, y);
        x.lineTo(g.left + g.width, y);
        x.stroke();
        x.fillStyle = css('--chart-axis');
        x.fillText(format(v), g.left - 8, y);
      }
    }

    drawBitrate(x, g, track, px, win) {
      const rates = this.data.rates;
      track.py = null;
      if (!rates) {
        this.message(x, g, track, this.errors.rates ? '' : 'Loading bitrate…');
        return;
      }
      const series = this.visibleSeries(rates), ts = !hiddenOf(this.focus()).has('ts');
      const columns = [...(ts ? [rates.ts] : []), ...series.map((s) => this.pidColumn(rates, s))];
      let max = 0, min = Infinity, positive = Infinity;
      for (const c of columns) {
        const from = Math.max(0, Math.floor((win.since - c.t0) / c.step));
        const to = Math.min(c.avg.length, Math.ceil((win.until - c.t0) / c.step));
        for (let i = from; i < to; i++) {
          if (c.avg[i] == null) continue;
          const hi = c.max && c.max[i] != null ? c.max[i] : c.avg[i], lo = c.min && c.min[i] != null ? c.min[i] : c.avg[i];
          if (hi > max) max = hi;
          if (lo < min) min = lo;
          if (c.avg[i] > 0 && c.avg[i] < positive) positive = c.avg[i];
        }
      }
      let py, ticks;
      const bottom = track.y + track.h - 6, height = track.h - 12;
      if (S.scale === 'log') {
        const lo = Math.floor(Math.log10(Math.max(100, Number.isFinite(positive) ? positive / 1.5 : 1000)));
        const hi = Math.max(lo + 1, Math.ceil(Math.log10(Math.max(1000, max))));
        py = (v) => bottom - height * ((Math.log10(Math.max(v, 10 ** lo)) - lo) / (hi - lo));
        ticks = Array.from({length: hi - lo + 1}, (_, i) => 10 ** (lo + i));
      } else {
        let low = 0, high = max || 1e6;
        if (S.scale === 'fit' && Number.isFinite(min)) {
          const pad = Math.max((max - min) * 0.1, max * 0.005, 1);
          low = Math.max(0, min - pad);
          high = max + pad;
        }
        const unit = high >= 1e6 ? 1e6 : high >= 1e3 ? 1e3 : 1;
        ticks = niceTicks(low / unit, high / unit, 4).map((v) => v * unit);
        low = ticks[0];
        high = ticks[ticks.length - 1];
        py = (v) => bottom - height * ((v - low) / (high - low));
      }
      this.yGrid(x, g, track, ticks, py, shortRate);
      if (S.scale === 'fit') {
        x.fillStyle = css('--chart-axis');
        x.textAlign = 'left';
        x.fillText('axis not from 0', g.left + 4, track.y + 2);
      }
      this.drawGaps(x, g, track, px, win, rates.ts);
      x.save();
      x.beginPath();
      x.rect(g.left, track.y - 2, g.width, track.h + 2);
      x.clip();
      const slots = slotsOf(this.focus());
      const highlight = this.highlight ?? this.chosenPid();
      series.forEach((s) => {
        const dim = highlight != null && highlight !== String(s.pid);
        x.globalAlpha = dim ? 0.2 : 1;
        const slot = slots.get(s.pid);
        drawColumn(x, this.pidColumn(rates, s), px, py, highlight === String(s.pid) && slot > 6 ? css('--ink') : seriesColor(slot),
          highlight === String(s.pid) ? 2.5 : 1.5, {dash: forcedColors() ? DASHES[(slot % 7) + 1] : []});
      });
      if (ts) {
        x.globalAlpha = highlight != null && highlight !== 'ts' ? 0.25 : 1;
        drawColumn(x, rates.ts, px, py, css('--ink'), 2, {band: true});
      }
      x.restore();
      x.globalAlpha = 1;
      track.py = py;
    }

    drawNetwork(x, g, track, px, win) {
      const column = this.metricColumn(this.data.series), metric = this.o.metric();
      track.py = null;
      if (!column) {
        this.message(x, g, track, this.errors.series ? '' : 'Loading…');
        return;
      }
      const input = this.o.input(this.focus()), meta = NET_LIMITS[metric], limit = netLimit(metric, input);
      const values = column.avg.filter((v) => v != null);
      if (!values.length) {
        this.message(x, g, track, isSrt(input) && LINK_NA.has(metric) ? LINK_NA_TEXT : 'No recorded values in this window');
        return;
      }
      const signed = metric === 'pcr_drift_ppm';
      let max = Math.max(...values), min = Math.min(0, ...values);
      if (meta && limit) {max = Math.max(max, limit * 1.1); if (signed) min = Math.min(min, -limit * 1.1);}
      const ticks = niceTicks(min, max || 1, 3), low = ticks[0], high = ticks[ticks.length - 1];
      const py = (v) => track.y + track.h - 6 - (track.h - 12) * ((v - low) / (high - low));
      this.yGrid(x, g, track, ticks, py, (v) => String(+v.toPrecision(4)));
      this.drawGaps(x, g, track, px, win, this.data.rates?.ts);
      x.save();
      x.beginPath();
      x.rect(g.left, track.y - 2, g.width, track.h + 2);
      x.clip();
      if (meta && limit) {
        x.strokeStyle = css('--red');
        x.lineWidth = 1;
        x.setLineDash([6, 4]);
        for (const value of signed ? [limit, -limit] : [limit]) {
          x.beginPath();
          x.moveTo(g.left, py(value));
          x.lineTo(g.left + g.width, py(value));
          x.stroke();
        }
        x.setLineDash([]);
        x.fillStyle = css('--red');
        x.textAlign = 'right';
        x.textBaseline = 'bottom';
        x.fillText(`limit ${signed ? '±' : ''}${limit} ${meta[2]}`, g.left + g.width - 4, py(limit) - 2);
      }
      drawColumn(x, column, px, py, css('--tl-s1'), 1.5);
      x.restore();
      track.py = py;
    }

    drawScte(x, g, track, px) {
      x.fillStyle = css('--ink');
      for (const event of this.data.scte || []) {
        const at = px(event.ts);
        if (at < g.left || at > g.left + g.width) continue;
        x.fillStyle = css(event.out ? '--amber' : '--cyan');
        x.beginPath();
        x.moveTo(at - 5, track.y + 6);
        x.lineTo(at + 5, track.y + 6);
        x.lineTo(at, track.y + 16);
        x.closePath();
        x.fill();
      }
    }

    linkColumn(name) {
      const d = this.data.link;
      return d?.columns?.[name] ? {t0: d.t0, step: d.step, avg: d.columns[name]} : null;
    }

    drawLink(x, g, track, px, win) {
      track.py = null;
      if (!track.h) return;
      if (!this.data.link) {
        this.message(x, g, track, this.errors.link ? '' : 'Loading link statistics…');
        return;
      }
      const names = {packets: ['dropped', 'lost'], rtt: ['rtt_ms'], buffer: ['buffer_ms', 'latency_ms']}[S.linkMetric];
      const columns = names.map((n) => this.linkColumn(n));
      const values = columns.flatMap((c) => (c ? c.avg.filter((v) => v != null) : []));
      if (!values.length) {
        this.message(x, g, track, S.linkMetric === 'buffer' ? 'No recorded buffer and latency in this window' : 'No link statistics in this window');
        return;
      }
      const ticks = niceTicks(0, Math.max(1, ...values), 3), high = ticks[ticks.length - 1];
      const py = (v) => track.y + track.h - 6 - (track.h - 12) * (v / high);
      this.yGrid(x, g, track, ticks, py, (v) => String(+v.toPrecision(4)));
      x.save();
      x.beginPath();
      x.rect(g.left, track.y - 2, g.width, track.h + 2);
      x.clip();
      const [first, second] = columns;
      if (S.linkMetric === 'packets') {
        if (second) drawColumn(x, second, px, py, css('--amber'), 1.5);
        x.fillStyle = css('--red');
        first?.avg.forEach((v, i) => {
          if (!v) return;
          const at = first.t0 + i * first.step, a = px(at), width = Math.max(2, px(at + first.step) - a - 1);
          x.fillRect(a, py(v), width, py(0) - py(v));
        });
      } else {
        if (first) drawColumn(x, first, px, py, css('--tl-s1'), 1.5);
        if (second) drawColumn(x, second, px, py, css('--tl-s3'), 1.5, {dash: [6, 4]});
      }
      x.restore();
      track.py = py;
    }

    // One mark per event: a letter as well as a colour.
    drawCause(x, g, track, px) {
      if (!track.h) return;
      const found = this.data.link?.causes;
      if (!found) return;
      if (found.available === false) {
        this.message(x, g, track, found.reason === 'range' ? siLinkLoss.OVER_RANGE : 'Causes are not available');
        return;
      }
      const colors = {link: '--red', source: '--blue', mixed: '--amber', interrupted: '--muted', network: '--amber', monitor: '--ink', unknown: '--muted'};
      let free = g.left;
      x.save();
      x.textAlign = 'center';
      x.textBaseline = 'middle';
      for (const event of found.events) {
        const a = px(event.start), b = px(event.end);
        if (b < g.left || a > g.left + g.width) continue;
        x.fillStyle = css(colors[event.cause] || '--muted');
        x.fillRect(Math.max(g.left, a), track.y + track.h - 4, Math.max(2, Math.min(g.left + g.width, b) - Math.max(g.left, a)), 3);
        const left = Math.min(g.left + g.width - 15, Math.max(g.left, (a + b) / 2 - 7));
        if (left < free) continue; // the bar below still shows it
        free = left + 16;
        x.beginPath();
        x.roundRect(left, track.y + 1, 15, 15, 3);
        x.fill();
        x.fillStyle = css('--panel');
        x.fillText(siLinkLoss.LETTERS[event.cause] || '?', left + 7.5, track.y + 9);
      }
      x.restore();
    }

    causeAt(t, slack = 0) {
      const events = this.data.link?.causes?.events || [];
      return events.find((e) => e.start - slack <= t && t <= e.end + slack) || null;
    }

    // A solid band over every track marks the chosen moment; a light one the selected alarm.
    drawSelection(x, g, px, win) {
      x.save();
      x.fillStyle = css('--brand');
      for (const [span, alpha] of [[S.around && {start: S.around.since, end: S.around.until}, 0.24], [S.selected, 0.14]]) {
        if (!span || span.end < win.since || span.start > win.until) continue;
        const a = Math.max(g.left, px(span.start)), b = Math.min(g.left + g.width, px(span.end));
        x.globalAlpha = alpha;
        for (const track of g.tracks) if (track.h) x.fillRect(a, track.y - 2, Math.max(3, b - a), track.h + 4);
      }
      x.restore();
    }

    drawStrip() {
      const data = this.data.strip;
      this.strip.classList.toggle('hidden', !data || !this.focus() || !!this.g?.narrow);
      if (!data || !this.g || this.g.narrow) return;
      const g = this.g, x = canvasSize(this.strip, this.stage.clientWidth, 40);
      const px = (t) => g.left + (g.width * (t - data.since)) / (data.until - data.since);
      this.stripScale = {since: data.since, until: data.until};
      const column = data.series.fields.bitrate_bps, values = column.avg;
      const max = Math.max(1, ...values.filter((v) => v != null));
      x.strokeStyle = css('--chart-axis');
      x.lineWidth = 1;
      drawColumn(x, {t0: data.series.t0, step: data.series.step, avg: values}, px, (v) => 34 - 24 * (v / max), css('--chart-axis'), 1);
      for (const span of this.matching(data.spans?.rows || [])) {
        x.fillStyle = groupColor(span);
        x.fillRect(Math.max(g.left, px(span.start)), 2, Math.max(2, px(span.end) - px(span.start)), 4);
      }
      const win = windowNow(), a = Math.max(g.left, px(win.since)), b = Math.min(g.left + g.width, px(win.until));
      x.fillStyle = css('--brand');
      x.globalAlpha = 0.25;
      x.fillRect(a, 1, Math.max(4, b - a), 38);
      x.globalAlpha = 1;
      x.strokeStyle = css('--brand-border');
      x.lineWidth = 1.5;
      x.strokeRect(a, 1, Math.max(4, b - a), 38);
      x.fillStyle = css('--chart-axis');
      x.font = `11px ${css('--mono')}`;
      x.textAlign = 'right';
      x.textBaseline = 'middle';
      x.fillText(ago(data.until - data.since), g.left - 8, 20);
    }

    // The upper canvases only: crosshair, dots, time flag, selection. Cheap enough for every pointer move.
    drawCursor() {
      const g = this.g;
      if (!g) return;
      for (const part of this.parts) {
        if (!part.height) continue;
        const x = canvasSize(part.over, this.stage.clientWidth, part.height);
        x.font = `11px ${css('--mono')}`;
        x.save();
        x.translate(0, -part.offset);
        this.paintCursor(x, g, part);
        x.restore();
      }
    }

    paintCursor(x, g, part) {
      const win = windowNow(), axis = part.axis + part.offset;
      const px = (t) => g.left + (g.width * (t - win.since)) / (win.until - win.since);
      if (this.selection) {
        const [a, b] = this.selection;
        x.fillStyle = css('--brand');
        x.globalAlpha = 0.22;
        x.fillRect(Math.min(a, b), 0, Math.abs(b - a), g.axis);
        x.globalAlpha = 1;
      }
      const line = (t, pinned) => {
        if (t == null || t < win.since || t > win.until) return;
        const at = Math.round(px(t)) + 0.5;
        x.strokeStyle = css('--ink');
        x.lineWidth = 1;
        x.setLineDash(pinned ? [] : [4, 3]);
        x.beginPath();
        for (const track of g.tracks) if (track.h && track.y < axis) {x.moveTo(at, track.y - 2); x.lineTo(at, track.y + track.h + 2);}
        x.stroke();
        x.setLineDash([]);
        const label = clockShort(t, true), w = x.measureText(label).width + 12;
        const left = Math.min(g.left + g.width - w, Math.max(g.left, at - w / 2));
        x.fillStyle = css(pinned ? '--brand' : '--ink');
        x.beginPath();
        x.roundRect(left, axis + 1, w, 18, 4);
        x.fill();
        x.fillStyle = css(pinned ? '--on-brand' : '--panel');
        x.textAlign = 'center';
        x.textBaseline = 'middle';
        x.fillText(label, left + w / 2, axis + 10);
      };
      const dot = (t, value, track, color) => {
        if (value == null || !track?.py) return;
        x.beginPath();
        x.arc(px(t), track.py(value), 3.5, 0, 2 * Math.PI);
        x.fillStyle = color;
        x.fill();
        x.lineWidth = 1.5;
        x.strokeStyle = css('--panel');
        x.stroke();
      };
      const t = this.cursor ?? S.pin;
      line(S.pin, true);
      if (this.cursor != null && this.cursor !== S.pin) line(this.cursor, false);
      if (t == null || t < win.since || t > win.until) return;
      const rates = this.ratesAt(t), bitrate = g.tracks.find((k) => k.name === 'bitrate');
      if (rates && bitrate?.h) {
        const slots = slotsOf(this.focus()), hidden = hiddenOf(this.focus());
        for (const s of this.visibleSeries(rates)) dot(t, sampleAt(this.pidColumn(rates, s), t)?.avg, bitrate, seriesColor(slots.get(s.pid)));
        if (!hidden.has('ts')) dot(t, sampleAt(rates.ts, t)?.avg, bitrate, css('--ink'));
      }
      const network = g.tracks.find((k) => k.name === 'network');
      if (network?.h) dot(t, this.metricAt(t)?.avg, network, css('--tl-s1'));
    }

    /* ---------------------------------------------------------- readout */
    // Rows are created once per set of series; pointer moves only change their text.
    renderReadoutShape() {
      const rates = this.data.rates, id = this.focus();
      this.rateBox.box.classList.toggle('hidden', !id);
      this.netBox.box.classList.toggle('hidden', !id);
      if (!rates) {
        this.rows.replaceChildren();
        this.moreRows.replaceChildren();
        this.more.classList.add('hidden');
        this.cells = [];
        this.shape = '';
        return;
      }
      const hidden = hiddenOf(id), slots = slotsOf(id);
      const shape = [id, document.documentElement.dataset.theme, isDarkTheme(), ...rates.pids.series.map((s) => `${s.pid}:${s.name}:${hidden.has(String(s.pid))}`), hidden.has('ts')].join('|');
      if (shape === this.shape) return;
      this.shape = shape;
      const box = this.list ? this.rows.parentNode : this.readout;
      const focused = box.contains(document.activeElement) ? document.activeElement.dataset.key : null;
      const make = (key, name, color) => {
        const row = el('label', 'tl-row');
        const box = el('input');
        box.type = 'checkbox';
        box.checked = !hidden.has(key);
        box.dataset.key = key;
        box.onchange = () => {
          hidden[box.checked ? 'delete' : 'add'](key);
          this.draw();
        };
        const swatchNode = el('i', 'tl-swatch');
        swatchNode.style.background = color;
        const text = el('span', 'tl-name', name);
        text.title = name;
        const value = el('span', 'tl-value mono');
        row.append(box, swatchNode, text, value);
        const highlight = (on) => {
          this.highlight = on ? key : null;
          this.draw();
        };
        row.onpointerenter = (e) => e.pointerType === 'mouse' && box.checked && highlight(true);
        row.onpointerleave = () => this.highlight === key && highlight(false);
        return {key, row, value, search: name.toLowerCase()};
      };
      const cells = [make('ts', 'TS total', css('--ink'))];
      const main = [cells[0].row], rest = [];
      for (const s of rates.pids.series) {
        const name = s.pid < 0 ? s.name : `${s.pid} ${s.name}`;
        const cell = make(String(s.pid), name, seriesColor(slots.get(s.pid)));
        cell.search += ' ' + hex(s.pid).toLowerCase();
        cells.push(cell);
        (hidden.has(String(s.pid)) ? rest : main).push(cell.row);
      }
      this.cells = cells;
      this.rows.replaceChildren(...main);
      this.moreRows.replaceChildren(...rest);
      this.more.classList.toggle('hidden', !rest.length);
      this.moreSummary.textContent = `${rest.length} more PID${rest.length === 1 ? '' : 's'}`;
      this.search.classList.toggle('hidden', rates.pids.series.length <= 20);
      this.filterRows();
      if (focused) [...box.querySelectorAll('input[data-key]')].find((n) => n.dataset.key === focused)?.focus();
    }
    filterRows() {
      const term = this.search.value.trim().toLowerCase();
      for (const cell of this.cells || [])
        if (cell.key !== 'ts') cell.row.classList.toggle('hidden', !!term && !cell.search.includes(term));
    }

    // The time of the values shown: the chosen moment, else the newest.
    panelNow() {return S.pin ?? this.latestTime();}

    updateReadout() {
      const t = this.panelNow(), pinned = S.pin != null;
      this.timeText.textContent = `${clockShort(t, true)} ${zoneAbbr(t)}`;
      const behind = now() - t;
      this.agoText.textContent = `${pinned ? '' : 'Latest values · '}${dayLabel(t)} · ${behind < 2 ? 'now' : ago(behind) + ' ago'}`;
      this.unpin.classList.toggle('hidden', !pinned);
      this.readout.classList.toggle('pinned', pinned);
      if (document.activeElement !== this.timeInput) this.timeInput.value = zonedInput(t);

      const rates = this.ratesAt(t);
      let total = null;
      if (rates) {
        total = sampleAt(rates.ts, t);
        const series = new Map(rates.pids.series.map((s) => [String(s.pid), s]));
        for (const cell of this.cells || []) {
          const s = series.get(cell.key);
          const sample = cell.key === 'ts' ? total : s && sampleAt(this.pidColumn(rates, s), t);
          cell.value.textContent = sample ? fmtRate(sample.avg) : 'no data';
          cell.value.classList.toggle('tl-none', !sample);
        }
        let note = total ? resolution(total) : '';
        if (rates.pids.source === 'minute') note += ' · PIDs: 1-minute averages';
        this.rateBox.note.textContent = note;
      }
      if (this.list) return total; // the page has its own list; the chart and the card show the rest
      const sample = this.metricAt(t), metric = this.o.metric(), meta = NET_LIMITS[metric];
      this.netName.textContent = meta ? meta[1] : metric === 'loss_ts_packets' ? 'Lost TS packets' : 'Max PCR interval';
      const unit = meta ? meta[2] : metric === 'loss_ts_packets' ? 'packets' : 'ms';
      this.netValue.textContent = sample ? `${+sample.avg.toFixed(3)} ${unit}` : 'no data';
      this.netValue.classList.toggle('tl-none', !sample);
      const limit = meta && netLimit(metric, this.o.input(this.focus()));
      this.netValue.classList.toggle('tl-over', !!sample && !!meta && Math.abs(sample.avg) > limit);
      this.netBox.note.textContent = sample ? (sample.step === 1 ? '1 s' : `${{max: 'highest', sum: 'sum', avg: 'average'}[metricStat(metric)]} of ${ago(sample.step)}`) : '';

      this.updateLink(t);
      this.updateAlarms(t, pinned);
      this.scheduleFit();
      return total;
    }

    updateLink(t) {
      const input = this.o.input(this.focus()), data = this.data.link;
      const event = data?.causes?.events && this.causeAt(t, this.g ? (4 * (windowNow().until - windowNow().since)) / this.g.width : 0);
      const link = !!data && isSrt(input);
      this.linkBox.box.classList.toggle('hidden', !this.focus() || !(link || event));
      if (!data) return;
      this.linkBox.title.textContent = link ? `${linkName(input)} link` : 'Cause';
      const rows = [];
      if (link)
        for (const [name, label, unit] of [['dropped', 'Unrecovered', 'packets'], ['lost', 'Missing at first', 'packets'],
          ['rtt_ms', 'Round trip', 'ms'], ['buffer_ms', 'Receive buffer', 'ms'], ['latency_ms', 'Latency', 'ms']]) {
          const column = this.linkColumn(name);
          if (!column) continue;
          const sample = sampleAt(column, t), row = el('div', 'tl-row');
          row.append(el('span', 'tl-name', label),
            el('span', 'tl-value mono' + (sample ? '' : ' tl-none'), sample ? `${+sample.avg.toFixed(1)} ${unit}` : 'no data'));
          rows.push(row);
        }
      if (event) rows.push(el('p', 'tl-cause', siLinkLoss.text(event, data.protocol)));
      else if (data.causes?.available === false && data.causes.reason === 'range') rows.push(el('p', 'muted-text', siLinkLoss.OVER_RANGE));
      if (!rows.length) rows.push(el('p', 'muted-text', 'No link statistics'));
      this.linkRows.replaceChildren(...rows);
      this.linkBox.note.textContent = link && data.resolution === 'minute' ? '1 min' : '';
    }

    // At long ranges a pixel is many seconds: allow one bucket of slack so a thin bar can be pointed at.
    slack() {return this.g ? (2 * (windowNow().until - windowNow().since)) / this.g.width : 0;}

    scheduleFit() {
      if (this.fitting) return;
      this.fitting = requestAnimationFrame(() => {this.fitting = 0; this.fit();});
    }
    // The panel always ends inside the screen; narrow screens show it below the chart at full height.
    fit() {
      if (!this.visible() || this.list) return;
      const nav = document.querySelector('nav');
      const stuck = nav && getComputedStyle(nav).position === 'sticky' ? nav.offsetHeight : 0;
      this.o.root.style.setProperty('--tl-stick', stuck + 'px');
      const narrow = window.matchMedia && window.matchMedia('(max-width: 1099px)').matches;
      // where it sticks: below the menu (ui/timeline.css); above that it is being pushed up
      const top = Math.max(stuck + 8, this.readout.getBoundingClientRect().top);
      const height = narrow ? '' : panelHeight(window.innerHeight, top, this.readout.previousElementSibling.getBoundingClientRect().bottom) + 'px';
      if (this.readout.style.maxHeight !== height) this.readout.style.maxHeight = height;
      this.showMoreBelow();
    }
    showMoreBelow() {
      const box = this.scroll;
      this.moreBelow.classList.toggle('hidden', box.scrollHeight - box.scrollTop - box.clientHeight <= 4);
    }

    updateAlarms(t, pinned) {
      const slack = this.slack();
      const within = S.around || momentOf(null, t, slack);
      const active = this.spans().filter((s) => s.start <= within.until && s.end >= within.since).sort((a, b) => byGroup(a, b) || a.start - b.start);
      const detail = pinned && this.data.detail?.t === t ? this.data.detail : null;
      const many = this.o.page === 'alarms' && this.o.selected().length !== 1;
      const near = (this.data.scte || []).filter((e) => Math.abs(e.ts - t) <= Math.max(30, slack)).slice(0, 20);
      const sel = S.selected, messages = this.data.messages;
      const cause = sel && this.causeOf(sel);
      const key = JSON.stringify([active.map((a) => [a.stream_id, a.code, a.pid, a.start, a.end]), sel, cause,
        sel && messages?.of, sel && messages?.rows?.length, detail?.alarms?.length, near.map((e) => e.id)]);
      this.alarmBox.title.textContent = sel ? 'Selected alarm' : `Alarms at this time (${active.length})`;
      this.scteBox.box.classList.toggle('hidden', !near.length);
      if (key === this.alarmKey) return;
      this.alarmKey = key;
      // keyboard users stay where they were when the list and the single alarm replace each other
      const held = this.alarmList.contains(document.activeElement) ? document.activeElement.dataset : null;
      const focus = held ? {key: held.key, act: held.act} : null;
      this.listed = active;
      if (sel) {
        const info = alarmInfo(sel.code);
        const mine = messages?.of === `${sel.stream_id}|${sel.code}|${sel.pid}` ? messages.rows : null;
        this.alarmList.innerHTML = detailHtml({
          alarm: sel, known: !!info, name: info?.name || sel.code, channel: this.nameOf(sel.stream_id),
          from: clockShort(sel.start, true), to: clockShort(sel.end, true), duration: ago(sel.end - sel.start), total: active.length,
          viewers: info?.viewers, firstStep: info?.first_step, tell: info && siStatus.role(info.tell), cause,
          messages: mine && mine.map((m) => ({time: clockShort(m.ts, true), message: m.message})),
        });
      } else {
        this.alarmList.innerHTML = alarmListHtml(active, {name: (code) => alarmInfo(code)?.name || code,
          channel: many ? (id) => this.nameOf(id) : null, time: (at) => clockShort(at, true)});
        for (const m of detail?.alarms || []) {
          const item = el('div', 'tl-message');
          item.append(el('span', 'mono', clockShort(m.ts, true)), el('span', '', m.message));
          this.alarmList.append(item);
        }
      }
      if (focus) {
        const nodes = [...this.alarmList.querySelectorAll('button')];
        const next = sel ? nodes.find((n) => n.dataset.act === focus.act) || nodes[0]
          : nodes.find((n) => n.dataset.key === this.lastKey) || nodes[0];
        (next || this.scroll).focus({preventScroll: true});
      }
      this.scteList.replaceChildren(...near.map((e) => {
        const item = el('div', 'tl-message');
        item.append(el('span', 'mono', clockShort(e.ts, true)),
          el('span', '', `${e.command || 'event'}${e.out == null ? '' : e.out ? ' · out' : ' · in'}${e.segmentation ? ' · ' + e.segmentation : ''}${e.duration_s ? ` · ${e.duration_s} s` : ''}`));
        return item;
      }));
    }

    causeOf(sel) {
      const answer = this.data.alarmCause;
      if (!causes() || !answer?.doc || answer.of !== `${sel.stream_id}|${sel.code}|${sel.pid}`) return '';
      const found = answer.doc.causes;
      if (found?.available === false) return found.reason === 'range' ? siLinkLoss.OVER_RANGE : '';
      return siLinkLoss.forAlarm(found?.events, sel, answer.doc.protocol, siLinkLoss.spanDropped(answer.doc))?.text || '';
    }

    alarmClick(event) {
      const node = event.target.closest('button');
      if (!node) return;
      const act = node.dataset.act;
      if (node.dataset.i != null) {
        const alarm = this.listed?.[+node.dataset.i];
        if (!alarm) return;
        this.lastKey = node.dataset.key;
        this.scroll.scrollTop = 0;
        if (S.pin == null) this.choose(momentOf(alarm), alarm.end);
        selectAlarm(alarm);
      } else if (act === 'all') selectAlarm(null);
      else if (act === 'zoom') selectAlarm(S.selected, {zoom: true});
      else if (act === 'prev' || act === 'next') {
        const list = orderAlarms(this.spans()), at = list.findIndex((a) => sameAlarm(a, S.selected));
        const alarm = at >= 0 ? list[at + (act === 'next' ? 1 : -1)] : null;
        if (alarm) {this.choose(momentOf(alarm), alarm.start); selectAlarm(alarm);}
        else window.toast(`No ${act === 'next' ? 'later' : 'earlier'} alarm in this window`);
      }
    }

    announce(total) {
      const t = this.cursor;
      if (t == null || Date.now() - (this.announced || 0) < 500) return;
      this.announced = Date.now();
      const count = spansAt(this.spans(), t).length;
      this.announcer.textContent = `${clockShort(t, true)}, TS total ${total ? fmtRate(total.avg) : 'no data'}, ${count} alarm${count === 1 ? '' : 's'}`;
    }

    /* ---------------------------------------------------------- the card beside the pointer */
    hideCard() {this.card.classList.add('hidden');}
    // `at`: pointer position {x, y} on the screen; `p`: the same in the chart.
    showCard(t, p, at) {
      const g = this.g, bar = p ? this.barAt(p) : null, around = momentOf(bar, t, this.slack());
      const found = this.spans().filter((s) => s.start <= around.until && s.end >= around.since)
        .sort((a, b) => byGroup(a, b) || a.start - b.start);
      const byCode = new Map();
      for (const s of found) byCode.set(s.code, (byCode.get(s.code) || 0) + 1);
      const shown = [...byCode].slice(0, 4), rest = found.length - shown.reduce((n, [, c]) => n + c, 0);
      const nodes = [el('strong', '', `${dayLabel(t)}, ${clockShort(t, true)}`)];
      for (const [code, count] of shown) nodes.push(el('div', 'tl-card-alarm', this.laneName(code) + (count > 1 ? ` ×${count}` : '')));
      if (rest) nodes.push(el('div', '', `and ${rest} more`));
      if (!found.length) nodes.push(el('div', 'tl-card-none', 'No alarm here'));
      const rates = this.focus() ? this.ratesAt(t) : null, total = rates ? sampleAt(rates.ts, t) : null;
      if (this.focus()) nodes.push(el('div', 'tl-card-value', `Total ${total ? fmtRate(total.avg) : 'no data'}`));
      const under = p && this.valueUnder(t, p, rates);
      if (under) nodes.push(el('div', 'tl-card-value', under));
      nodes.push(el('em', '', this.list ? 'Click to list these' : 'Click to show these values'));
      const card = this.card;
      card.replaceChildren(...nodes);
      card.classList.remove('hidden');
      const w = card.offsetWidth, h = card.offsetHeight, width = document.documentElement.clientWidth, height = window.innerHeight;
      let left = at.x + 14, top = at.y + 14;
      if (left + w > width - 4) left = at.x - 14 - w;
      if (top + h > height - 4) top = at.y - 14 - h;
      card.style.left = Math.max(4, Math.min(width - w - 4, left)) + 'px';
      card.style.top = Math.max(4, Math.min(height - h - 4, top)) + 'px';
      return g;
    }
    // The value of the track under the pointer.
    valueUnder(t, p, rates) {
      const track = this.g.tracks.find((k) => k.h && p.y >= k.y && p.y < k.y + k.h);
      if (track?.name === 'network') {
        const sample = this.metricAt(t), metric = this.o.metric(), meta = NET_LIMITS[metric];
        const name = meta ? meta[1] : metric === 'loss_ts_packets' ? 'Lost TS packets' : 'Max PCR interval';
        return `${name} ${sample ? +sample.avg.toFixed(3) + (meta ? ' ' + meta[2] : '') : 'no data'}`;
      }
      if (track?.name === 'bitrate' && track.py && rates) {
        let best = null;
        for (const s of this.visibleSeries(rates)) {
          const sample = sampleAt(this.pidColumn(rates, s), t);
          const away = sample ? Math.abs(track.py(sample.avg) - p.y) : Infinity;
          if (away < 24 && (!best || away < best.away)) best = {away, s, sample};
        }
        return best && `${best.s.pid < 0 ? best.s.name : 'PID ' + best.s.pid} ${fmtRate(best.sample.avg)}`;
      }
      if (track?.name === 'link') {
        const column = this.linkColumn('dropped'), sample = column && sampleAt(column, t);
        return sample ? `Not recovered: ${sample.avg}` : '';
      }
      return '';
    }

    /* ---------------------------------------------------------- table */
    toggleTable() {
      const hidden = this.table.classList.toggle('hidden');
      this.tableButton.setAttribute('aria-pressed', String(!hidden));
      this.tableButton.classList.toggle('active', !hidden);
      if (!hidden) this.renderTable();
    }
    renderTable() {
      const rates = this.data.rates, win = windowNow();
      const key = [this.windowKey, this.loadedAt, this.shape, this.o.metric(), this.spans().length].join('|');
      if (key === this.tableKey) return;
      this.tableKey = key;
      const table = el('table'), head = el('tr');
      const series = rates ? this.visibleSeries(rates) : [];
      const metric = this.o.metric();
      for (const name of ['Time', 'TS total', ...series.map((s) => (s.pid < 0 ? s.name : `PID ${s.pid}`)), NET_LIMITS[metric]?.[1] || metric, 'Alarms'])
        head.append(el('th', '', name));
      const thead = el('thead'), tbody = el('tbody');
      thead.append(head);
      const column = rates?.ts || this.metricColumn(this.data.series);
      if (column) {
        for (let i = column.avg.length - 1; i >= 0; i--) {
          const start = column.t0 + i * column.step, t = start + column.step / 2;
          if (start > win.until || start + column.step < win.since) continue;
          const row = el('tr');
          const cell = (sample, format) => row.append(el('td', 'num', sample ? format(sample.avg) : '—'));
          row.append(el('td', 'mono', fmtTime(start)));
          if (rates) {
            cell(sampleAt(rates.ts, t), fmtRate);
            for (const s of series) cell(sampleAt(this.pidColumn(rates, s), t), fmtRate);
          } else row.append(el('td', 'num', '—'));
          cell(sampleAt(this.metricColumn(this.data.series), t), (v) => String(+v.toFixed(3)));
          row.append(el('td', 'num', String(this.spans().filter((s) => s.start < start + column.step && s.end > start).length)));
          tbody.append(row);
        }
      }
      table.append(thead, tbody);
      this.table.replaceChildren(table);
    }

    /* ---------------------------------------------------------- pointer, wheel, keyboard */
    point(event, part) {
      const r = part.over.getBoundingClientRect();
      return {x: event.clientX - r.left, y: event.clientY - r.top + part.offset};
    }
    timeAt(x) {
      const win = windowNow(), share = Math.min(1, Math.max(0, (x - this.g.left) / this.g.width));
      return win.since + share * (win.until - win.since);
    }
    // The pointer (or an arrow key) is at t: crosshair and card only.
    hover(t, p, at) {
      this.cursor = t;
      this.pointed = t == null || !at ? null : {p, at};
      if (this.frame) return;
      this.frame = requestAnimationFrame(() => {
        this.frame = 0;
        this.drawCursor();
        if (this.cursor == null || !this.pointed) {this.hideCard(); return;}
        this.showCard(this.cursor, this.pointed.p, this.pointed.at);
        const rates = this.ratesAt(this.cursor);
        this.announce(rates && sampleAt(rates.ts, this.cursor));
      });
    }

    bind() {
      for (const part of this.parts) this.bindPart(part);
      // the panel is measured again whenever the page moves under it; the card would be left behind
      window.addEventListener('scroll', () => {this.hideCard(); this.scheduleFit();}, {passive: true, capture: true});
      window.addEventListener('resize', () => {this.hideCard(); this.scheduleFit(); if (this.list) this.schedule();});
      this.strip.addEventListener('pointerdown', (e) => {
        if (!this.stripScale || !this.g) return;
        const at = (event) => this.stripScale.since + ((event.clientX - this.strip.getBoundingClientRect().left - this.g.left) / this.g.width) *
          (this.stripScale.until - this.stripScale.since);
        const win = windowNow(), span = win.until - win.since, first = at(e);
        const offset = first >= win.since && first <= win.until ? first - win.since : span / 2;
        let moved = false;
        const move = (event) => {
          const since = at(event) - offset, next = clampWindow(since, since + span, now());
          setWindow(next.since, next.until, {remember: !moved});
          moved = true;
        };
        this.strip.setPointerCapture(e.pointerId);
        this.strip.onpointermove = move;
        this.strip.onpointerup = this.strip.onpointercancel = () => {this.strip.onpointermove = null;};
        move(e);
      });
      this.o.root.addEventListener('keydown', (e) => this.key(e));
      new ResizeObserver(() => {
        const width = this.stage.clientWidth;
        if (!width || width === this.width) return;
        const grew = this.width && Math.abs(width - this.width) > 120;
        this.width = width;
        this.schedule();
        if (grew) this.load();
      }).observe(this.stage);
    }

    bindPart(part) {
      const over = part.over;
      over.addEventListener('pointerdown', (e) => {
        if (!this.g || (e.pointerType === 'mouse' && e.button !== 0)) return;
        const p = this.point(e, part);
        if (p.x < this.g.left && e.pointerType !== 'touch') return;
        this.hideCard();
        this.pointers.set(e.pointerId, p);
        over.setPointerCapture(e.pointerId);
        const mode = dragMode({pointerType: e.pointerType, shift: e.shiftKey, onAxis: p.y - part.offset >= part.axis,
          pointers: this.pointers.size});
        this.drag = {mode, x: p.x, y: p.y, moved: false, win: windowNow(), live: S.live, start: [...this.pointers.values()].map((q) => ({...q}))};
        this.selection = null;
        this.o.root.focus({preventScroll: true});
      });
      over.addEventListener('pointermove', (e) => {
        if (!this.g) return;
        const p = this.point(e, part), at = {x: e.clientX, y: e.clientY};
        if (!this.pointers.has(e.pointerId)) {
          if (e.pointerType !== 'touch') {
            this.hover(p.x >= this.g.left ? this.timeAt(p.x) : null, p, at);
            const mark = this.markAt(p);
            over.title = mark ? siLinkLoss.text(mark, this.data.link.protocol) : '';
          }
          return;
        }
        this.pointers.set(e.pointerId, p);
        const d = this.drag;
        if (!d) return;
        if (Math.abs(p.x - d.x) >= CLICK_PX) d.moved = true;
        if (d.mode === 'pinch') {
          const [a, b] = [...this.pointers.values()];
          if (!b || d.start.length < 2) return;
          const share = (q) => (q.x - this.g.left) / this.g.width;
          this.apply(pinchWindow(d.win, share(d.start[0]), share(d.start[1]), share(a), share(b), now()), d);
        } else if (d.mode === 'pan' && d.moved) {
          this.apply(panWindow(d.win, -((p.x - d.x) / this.g.width) * (d.win.until - d.win.since), now()), d);
        } else if (d.mode === 'select' && d.moved) {
          this.selection = [Math.max(this.g.left, d.x), Math.min(this.g.left + this.g.width, Math.max(this.g.left, p.x))];
          this.hover(this.timeAt(p.x));
        } else if (d.mode === 'scrub' && d.moved) this.hover(this.timeAt(p.x));
      });
      const end = (e, cancelled) => {
        if (!this.pointers.has(e.pointerId)) return;
        const p = this.point(e, part), d = this.drag;
        this.pointers.delete(e.pointerId);
        if (!d || this.pointers.size) return;
        this.drag = null;
        const selection = this.selection;
        this.selection = null;
        if (cancelled) {this.draw(); return;}
        if (d.mode === 'select' && d.moved && selection) {
          const [a, b] = selection.map((x) => this.timeAt(x)).sort((m, n) => m - n);
          this.hover(null);
          setWindow(a, b);
        } else if (!d.moved && d.mode !== 'pinch' && p.x >= this.g.left) {
          if (Date.now() - (this.lastClick || 0) > 500) this.before = {pin: S.pin, around: S.around, selected: S.selected}; // a double-click restores them
          this.lastClick = Date.now();
          this.click(p, e.pointerType);
        } else if (d.mode === 'scrub') this.hover(null);
        else this.drawCursor();
      };
      over.addEventListener('pointerup', (e) => end(e, false));
      over.addEventListener('pointercancel', (e) => end(e, true));
      over.addEventListener('pointerleave', (e) => {
        if (e.pointerType !== 'touch' && !this.pointers.size) this.hover(null);
      });
      over.addEventListener('dblclick', () => {
        const before = this.before || {pin: null, around: null, selected: null};
        S.selected = before.selected;
        if (!goBack({pin: before.pin, around: before.around})) setPin(before.pin, before.around);
      });
      part.stage.addEventListener('wheel', (e) => {
        if (!this.g) return;
        this.hideCard();
        const horizontal = Math.abs(e.deltaX) > Math.abs(e.deltaY);
        if (e.ctrlKey || e.metaKey) {
          e.preventDefault();
          const factor = Math.exp(Math.max(-120, Math.min(120, e.deltaY)) * 0.004);
          const next = zoomAt(windowNow(), this.timeAt(this.point(e, part).x), factor, now());
          this.wheelWindow(next);
        } else if (horizontal || e.shiftKey) {
          e.preventDefault();
          const win = windowNow(), delta = horizontal ? e.deltaX : e.deltaY;
          this.wheelWindow(panWindow(win, (delta / this.g.width) * (win.until - win.since), now()));
        } else if (!store.get('wheelHint', false)) {
          store.set('wheelHint', true);
          this.toast.classList.remove('hidden');
          setTimeout(() => this.toast.classList.add('hidden'), 3000);
        }
      }, {passive: false});
    }

    // A click chooses the moment: a bar's own time, else the clicked time.
    click(p, pointerType) {
      const at = this.timeAt(p.x); // read before choosing stops the live window
      const bar = this.barAt(p), mark = this.markAt(p);
      const t = bar ? Math.min(bar.end, Math.max(bar.start, at)) : mark ? (mark.start + mark.end) / 2 : at;
      const around = momentOf(bar, t, this.slack());
      this.hover(null); // the card covers nothing that was just chosen
      S.selected = null;
      this.choose(around, t);
      if (bar && !this.list) selectAlarm(bar);
      this.o.onChoose?.(pointerType);
    }

    // The alarm bar and the cause mark under a point of the chart.
    barAt(p) {
      const track = this.g.tracks.find((k) => k.name === 'alarms');
      if (!track?.h || p.y < track.y || p.y >= track.y + track.h) return null;
      const row = track.rows[Math.floor((p.y - track.y) / track.rowH)];
      const win = windowNow();
      return row ? alarmAt(row.spans, null, null, this.timeAt(p.x), (4 * (win.until - win.since)) / this.g.width) : null;
    }
    markAt(p) {
      const track = this.g.tracks.find((k) => k.name === 'cause');
      if (!track?.h || p.x < this.g.left || p.y < track.y || p.y >= track.y + track.h) return null;
      const win = windowNow();
      return this.causeAt(this.timeAt(p.x), (8 * (win.until - win.since)) / this.g.width);
    }

    apply(next, drag) {
      setWindow(next.since, next.until, {remember: !drag.remembered});
      drag.remembered = true;
    }
    wheelWindow(next) {
      // one Back entry for a whole wheel gesture
      const remember = Date.now() - (this.lastWheel || 0) > 600;
      this.lastWheel = Date.now();
      setWindow(next.since, next.until, {remember});
    }

    key(e) {
      if (e.target.closest('input, select, textarea, summary') && e.key !== 'Escape') return;
      if (e.ctrlKey || e.metaKey || e.altKey) return;
      if (e.target.closest('.al-pane')) return; // the list, where it stands inside the chart
      // inside the panel the scrolling keys scroll the panel
      if (e.target.closest('.tl-readout') && /^(Arrow|Page|Home$|End$| $)/.test(e.key)) return;
      const win = windowNow(), span = win.until - win.since;
      const step = this.data.rates?.ts.step || Math.max(1, Math.round(span / 900));
      const move = (t) => {
        const to = Math.min(win.until, Math.max(win.since, t));
        const r = this.parts[0].over.getBoundingClientRect();
        const x = this.g.left + (this.g.width * (to - win.since)) / span;
        this.hover(to, null, {x: r.left + x, y: r.top + 30});
      };
      const from = this.cursor ?? S.pin ?? this.latestTime();
      const actions = {
        ArrowLeft: () => move(from - step * (e.shiftKey ? 10 : 1)),
        ArrowRight: () => move(from + step * (e.shiftKey ? 10 : 1)),
        Home: () => move(win.since), End: () => move(win.until),
        PageUp: () => this.pan(-0.5), PageDown: () => this.pan(0.5),
        '+': () => this.zoom(0.5), '=': () => this.zoom(0.5), '-': () => this.zoom(2),
        n: () => this.alarmStep(1), p: () => this.alarmStep(-1), l: () => setLive(!S.live),
        Backspace: () => goBack(),
        Escape: () => {
          this.hover(null);
          if (S.selected && !this.list) selectAlarm(null);
          else if (S.pin != null) setPin(null);
          else selectAlarm(null);
        },
        Enter: () => {
          const t = this.cursor;
          if (t == null) return;
          this.hover(null);
          S.selected = null;
          this.chooseTime(t);
        },
      };
      if (e.key === 'Enter' && e.target !== this.o.root) return; // buttons keep their own Enter
      const action = actions[e.key] || actions[e.key.toLowerCase?.()];
      if (!action) return;
      e.preventDefault();
      action();
    }
  }

  function ago(seconds) {
    const s = Math.round(seconds);
    if (s < 90) return `${s} s`;
    if (s < 3600) return s % 60 && s < 600 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${Math.round(s / 60)} min`;
    if (s < 172800) return s % 3600 && s < 86400 ? `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min` : `${Math.round(s / 3600)} h`;
    return `${Math.round(s / 86400)} days`;
  }
  const shortRate = (v) => (v >= 1e6 ? `${+(v / 1e6).toFixed(2)} Mb/s` : v >= 1e3 ? `${+(v / 1e3).toFixed(1)} kb/s` : `${+v.toFixed(0)} b/s`);
  function resolution(sample) {
    if (sample.step === 1) return '1 s';
    const range = sample.min != null ? `, min ${fmtRate(sample.min)}, max ${fmtRate(sample.max)}` : '';
    return `average of ${clockShort(sample.t, sample.step < 60)}–${clockShort(sample.t + sample.step, sample.step < 60)}${range}`;
  }

  /* ============================================================ small line plot (SRT / RIST dialog), same drawing code */
  function linePlot(canvas, lines, {since, until, gap, format, cursor, onCursor, onRange}) {
    const width = canvas.clientWidth, height = +(canvas.dataset.h ||= canvas.getAttribute('height'));
    if (!width) return;
    const x = canvasSize(canvas, width, height);
    x.font = `11px ${css('--mono')}`;
    const left = 64, plot = width - left - 8, bottom = height - 22;
    let max = 0, min = Infinity;
    for (const line of lines) for (const [t, v] of line.points) if (t >= since && t <= until) {max = Math.max(max, v); min = Math.min(min, v);}
    const px = (t) => left + (plot * (t - since)) / (until - since);
    const ticks = niceTicks(0, max || 1, 3), high = ticks[ticks.length - 1];
    const py = (v) => bottom - (bottom - 8) * (v / high);
    x.textAlign = 'right';
    x.textBaseline = 'middle';
    for (const v of ticks) {
      x.strokeStyle = css('--chart-grid');
      x.beginPath();
      x.moveTo(left, py(v));
      x.lineTo(left + plot, py(v));
      x.stroke();
      x.fillStyle = css('--chart-axis');
      x.fillText(format(v), left - 6, py(v));
    }
    drawTimeAxis(x, left, plot, bottom + 6, since, until);
    for (const line of lines) {
      x.strokeStyle = line.color;
      x.lineWidth = line.width;
      x.beginPath();
      let last = null;
      for (const [t, v] of line.points) {
        if (t < since || t > until) continue;
        last != null && (!gap || t - last <= gap) ? x.lineTo(px(t), py(v)) : x.moveTo(px(t), py(v));
        last = t;
      }
      x.stroke();
    }
    if (!Number.isFinite(min)) {
      x.fillStyle = css('--chart-axis');
      x.textAlign = 'center';
      x.fillText('No recorded samples in this window', left + plot / 2, height / 2);
    }
    if (cursor != null && cursor >= since && cursor <= until) {
      x.strokeStyle = css('--ink');
      x.setLineDash([4, 3]);
      x.beginPath();
      x.moveTo(px(cursor), 4);
      x.lineTo(px(cursor), bottom);
      x.stroke();
      x.setLineDash([]);
    }
    const at = (event) => since + (Math.min(plot, Math.max(0, event.clientX - canvas.getBoundingClientRect().left - left)) / plot) * (until - since);
    canvas.onpointerdown = (e) => {
      canvas.dataset.drag = String(at(e));
      canvas.setPointerCapture(e.pointerId);
    };
    canvas.onpointermove = (e) => onCursor?.(at(e));
    canvas.onpointerleave = () => onCursor?.(null);
    canvas.onpointercancel = () => {delete canvas.dataset.drag; onCursor?.(null);};
    canvas.onpointerup = (e) => {
      const start = +canvas.dataset.drag, stop = at(e);
      delete canvas.dataset.drag;
      onCursor?.(stop); // lets the caller see that the drag ended
      if (start && Math.abs(px(stop) - px(start)) >= CLICK_PX) onRange?.(Math.min(start, stop), Math.max(start, stop));
    };
  }

  return {...pure, state: S, views, View, linePlot, setWindow, setPreset, setPin, setInput, selectAlarm, windowNow, setServerTime, now,
    redraw: () => views.forEach((v) => {v.layerKey = v.shape = v.tableKey = v.alarmKey = ''; v.hideCard(); v.draw(); v.renderChrome();}),
    seriesColor};
})();
if (typeof module !== 'undefined' && module.exports) module.exports = TL;
