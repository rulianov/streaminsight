'use strict';
/* The Timeline: alarms, bitrate, network/clock and SCTE-35 tracks over one time axis, one crosshair and one readout
   (docs/design/timeline-graphs.md). Mounted on Overview and Alarms; both share the window, the pinned time and the input.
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
    for (const row of rows.values()) row.spans.sort((a, b) => b.priority - a.priority || a.start - b.start);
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

  const pure = {STEPS, PRESETS, MIN_SPAN, MAX_SPAN, CLICK_PX, chooseStep, clampWindow, zoomAt, panWindow, pinchWindow, timeTicks,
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
    preset, live: true, since: now() - preset, until: now(), pin: null, input: '', back: [],
    scale: store.get('scale', 'zero'), collapsed: store.get('collapsed', {}), hidden: new Map(), slots: new Map(), expanded: new Set(),
    allRows: false,
  };
  const views = [];
  const hiddenOf = (id) => S.hidden.get(id) || S.hidden.set(id, new Set()).get(id);
  const slotsOf = (id) => S.slots.get(id) || S.slots.set(id, new Map()).get(id);
  const windowNow = () => (S.live ? {since: now() - (S.until - S.since), until: now()} : {since: S.since, until: S.until});
  const changed = (what) => views.forEach((v) => v.onState(what));

  function setWindow(since, until, {remember = true, keepLive = false} = {}) {
    if (remember) {
      S.back.push({since: S.since, until: S.until, live: S.live, preset: S.preset, pin: S.pin});
      if (S.back.length > 20) S.back.shift();
    }
    const win = clampWindow(since, until, now());
    S.since = win.since; S.until = win.until; S.preset = null; S.live = keepLive;
    changed('window');
  }
  function setPreset(seconds) {
    S.back.push({since: S.since, until: S.until, live: S.live, preset: S.preset, pin: S.pin});
    if (S.back.length > 20) S.back.shift();
    S.preset = seconds; S.live = true; S.pin = null; S.until = now(); S.since = S.until - seconds;
    store.set('preset', seconds);
    changed('window');
  }
  function goBack(pin) {
    const last = S.back.pop();
    if (!last) return;
    Object.assign(S, last);
    if (pin !== undefined) S.pin = pin;
    if (S.live) {const span = S.until - S.since; S.until = now(); S.since = S.until - span;}
    changed('window');
  }
  function setLive(on) {
    const span = S.until - S.since;
    if (on) {S.pin = null; S.live = true; S.until = now(); S.since = S.until - span;}
    else {const w = windowNow(); S.since = w.since; S.until = w.until; S.live = false;}
    changed('window');
  }
  function setPin(t) {
    if (t != null && S.live) {const w = windowNow(); S.since = w.since; S.until = w.until; S.live = false;}
    S.pin = t;
    changed('pin');
  }
  function setInput(id) {
    if (id === S.input) return;
    S.input = id;
    changed('input');
  }

  /* ============================================================ drawing helpers */
  const css = (name) => cssVar(name);
  const seriesColor = (slot) => (slot == null || slot > 6 ? css('--tl-extra') : css('--tl-s' + (slot + 1)));
  const priorityColor = (p) => css(p === 1 ? '--red' : p === 2 ? '--amber' : '--blue');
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
       inputSelect / metricSelect (existing elements moved into the timeline), onWindow(since, until). */
    constructor(options) {
      this.o = options;
      this.data = {};
      this.errors = {};
      this.abort = {};
      this.cache = new Map();
      this.cursor = null;
      this.pointers = new Map();
      this.spansApproximate = false;
      this.build();
      views.push(this);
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
      bar.append(this.presets, this.presetSelect, this.customButton, moves, this.liveButton);

      const sub = el('div', 'tl-sub');
      this.windowLabel = el('span', 'tl-window mono');
      this.backButton = button('', 'Back', 'Back to the previous window (Backspace)', () => goBack());
      this.tableButton = button('', 'Table', 'Show the window as a table', () => this.toggleTable());
      this.tableButton.setAttribute('aria-pressed', 'false');
      sub.append(this.windowLabel, this.backButton, this.tableButton);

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

      this.sticky = el('div', 'tl-sticky mono');
      const body = el('div', 'tl-body'), main = el('div', 'tl-main');
      this.stage = el('div', 'tl-stage');
      this.base = el('canvas', 'tl-data');
      this.over = el('canvas', 'tl-over');
      this.base.setAttribute('aria-hidden', 'true');
      this.over.setAttribute('aria-hidden', 'true');
      this.layer = el('div', 'tl-layer');
      this.stage.append(this.base, this.over, this.layer);
      this.strip = el('canvas', 'tl-strip');
      this.strip.title = 'Recorded history. Drag the frame or click to move the window.';
      this.hint = el('p', 'tl-hint');
      this.hint.id = hintId;
      this.hint.textContent = 'Point at any time to read every value; click to pin it. Drag to zoom, Shift+drag or drag the time axis to move, ' +
        `${/Mac/.test(navigator.platform) ? '⌘' : 'Ctrl'}+wheel or pinch to zoom. Keys: ← → Enter Esc + − N P L Backspace.`;
      this.toast = el('div', 'tl-wheel-hint hidden', `Use ${/Mac/.test(navigator.platform) ? '⌘' : 'Ctrl'} + wheel to zoom the timeline`);
      this.stage.append(this.toast);
      this.table = el('div', 'table-wrap tl-table hidden');
      main.append(this.stage, this.strip, this.hint, this.table);

      this.readout = el('aside', 'tl-readout');
      this.readout.setAttribute('aria-label', 'Values at the selected time');
      this.buildReadout();
      body.append(main, this.readout);
      this.announcer = el('div', 'sr-only');
      this.announcer.setAttribute('aria-live', 'polite');
      root.replaceChildren(bar, sub, this.custom, this.sticky, body, this.announcer);
      this.bind();
    }

    buildReadout() {
      const head = el('div', 'tl-head');
      this.timeText = el('strong', 'mono');
      this.agoText = el('span', 'tl-ago');
      this.unpin = button('tl-unpin', 'Pinned ✕', 'Remove the pin (Esc)', () => setPin(null));
      const top = el('div', 'tl-head-row');
      top.append(this.timeText, this.unpin);
      const nav = el('div', 'tl-head-row tl-alarm-nav');
      nav.append(button('', '‹ alarm', 'Pin the previous alarm (P)', () => this.alarmStep(-1)),
        button('', 'alarm ›', 'Pin the next alarm (N)', () => this.alarmStep(1)));
      this.timeInput = el('input');
      this.timeInput.type = 'datetime-local';
      this.timeInput.step = 1;
      this.timeInput.id = `tl-${this.o.page}-at`;
      this.timeInput.setAttribute('aria-label', 'Pin a time');
      this.timeInput.onchange = () => {
        const t = parseZonedInput(this.timeInput.value);
        if (Number.isFinite(t)) this.pinTime(t);
      };
      head.append(top, this.agoText, nav, this.timeInput);

      const section = (title) => {
        const box = el('section'), h = el('h4', '', title), note = el('small', 'tl-res');
        h.append(note);
        box.append(h);
        this.readout.append(box);
        return {box, note, title: h.firstChild};
      };
      this.readout.append(head);
      this.alarmBox = section('Alarms');
      this.alarmList = el('div', 'tl-alarms');
      this.alarmBox.box.append(this.alarmList);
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
      if (!this.visible()) return;
      if (what === 'pin') {
        this.renderChrome();
        this.draw();
        this.loadDetail();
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
    gutter() {return this.stage.clientWidth < 560 ? 52 : 148;}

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
        this.data.rates = this.data.series = this.data.scte = this.data.stripSeries = null;
        this.loadedInput = id;
        this.shape = '';
      }
      const windowKey = [id, step, Math.round(span)].join('|');
      const fresh = !tail || windowKey !== this.windowKey;
      this.windowKey = windowKey;
      const waiting = fresh ? setTimeout(() => this.stage.classList.add('tl-loading'), 150) : 0;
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
      }
      await Promise.all(jobs);
      clearTimeout(waiting);
      this.stage.classList.remove('tl-loading');
      if (S.pin != null && fresh) this.loadDetail();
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
        if (this.o.page === 'alarms' && before !== this.focus()) setTimeout(() => this.load());
      });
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
        const spans = await this.fetchSpans({since: from, until: end}, step, signal, false).catch(() => ({rows: []}));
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
          quiet(getJSON('/api/alarms/list?' + filters, signal)),
          id ? quiet(getJSON(this.url('/api/scte35', {...range(30), stream_id: id, fields: 'summary', limit: 20}), signal)) : null,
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
    // The spans the readout, the arrows and the table count: the visible rows.
    spans() {return this.data.spans?.rows || [];}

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
    pinTime(t) {
      const win = windowNow(), span = win.until - win.since;
      t = Math.min(now(), t);
      if (t < win.since || t > win.until) setWindow(t - span / 2, t + span / 2);
      setPin(t);
    }
    alarmStep(direction) {
      const win = windowNow(), from = S.pin ?? this.cursor ?? (direction < 0 ? win.until : win.since);
      const t = stepAlarm(this.spans(), from, direction);
      if (t == null) window.toast(`No ${direction < 0 ? 'earlier' : 'later'} alarm in this window`);
      else setPin(Math.max(win.since, t));
    }

    /* ---------------------------------------------------------- layout */
    alarmRows() {
      const spans = this.spans(), chosen = this.o.page === 'alarms' ? this.o.selected() : [this.focus()];
      const order = this.o.inputs().map((i) => i.id);
      const codes = (list, indent) => spanRows(list, (s) => s.code).sort((a, b) => a.priority - b.priority || a.key.localeCompare(b.key))
        .map((r) => ({...r, label: `P${r.priority} ${r.key}`, kind: 'code', indent}));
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
        const collapsed = !!S.collapsed[name];
        const track = {name, title, top: y, head: 28, y: y + 28, h: collapsed ? 0 : body, collapsed};
        y = track.y + track.h + 8;
        tracks.push(track);
        return track;
      };
      const all = this.alarmRows(), rowH = narrow ? 34 : 22;
      const rows = S.allRows ? all : all.slice(0, 12);
      const input = this.focus(), who = this.o.page === 'alarms' && input ? ` · ${this.nameOf(input)}` : '';
      const alarms = add('alarms', 'Alarms' + (this.data.spans?.approximate ? ' · approximate' : ''),
        Math.max(1, rows.length) * rowH + (all.length > 12 ? 24 : 0));
      Object.assign(alarms, {rows, rowH, total: all.length});
      if (input) {
        add('bitrate', 'Bitrate' + who, narrow ? 180 : 220);
        add('network', 'Network & clock' + who, 130);
        if (this.data.scte?.length) add('scte', 'SCTE-35' + who, 26);
      }
      return {tracks, axis: y, height: y + 24, left: this.gutter(), width: this.plotWidth(), narrow};
    }

    // Headers and row labels are real HTML over the canvas; rebuilt only when they change.
    renderLayer(g) {
      const key = JSON.stringify([g.narrow, g.width > 0, this.o.page, S.scale, this.o.metric(), Object.keys(this.errors), this.errors,
        g.tracks.map((t) => [t.name, t.title, t.y, t.h, t.collapsed, t.total, t.rows?.map((r) => [r.key, r.label, r.open])]),
        this.o.page === 'alarms' ? this.focus() : '']);
      if (key === this.layerKey) return;
      this.layerKey = key;
      const focused = document.activeElement, focusKey = this.layer.contains(focused) ? focused.dataset.key : null;
      const nodes = [];
      for (const track of g.tracks) {
        const head = el('div', 'tl-track-head');
        head.style.top = track.top + 'px';
        const title = button('tl-track-title', `${track.collapsed ? '▸' : '▾'} ${track.title}`, '', () => {
          S.collapsed[track.name] = !S.collapsed[track.name];
          store.set('collapsed', S.collapsed);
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
        nodes.push(head);
        const failed = this.errors[{alarms: 'spans', bitrate: 'rates', network: 'series', scte: 'scte'}[track.name]];
        if (failed && !track.collapsed) {
          const box = el('div', 'tl-error');
          box.style.top = track.y + 'px';
          box.append(el('span', '', failed), button('', 'Retry', '', () => {this.stripKey = ''; this.load();}));
          nodes.push(box);
        }
        if (track.name !== 'alarms' || track.collapsed) continue;
        track.rows.forEach((row, i) => {
          const input = row.kind === 'input';
          const label = el(input ? 'div' : 'span', 'tl-row-label' + (row.indent ? ' indent' : ''));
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
          } else {
            label.textContent = row.label;
            label.title = row.label;
          }
          nodes.push(label);
        });
        if (track.total > 12) {
          const more = button('tl-show-all', S.allRows ? 'Show fewer rows' : `Show all ${track.total}`, '', () => {
            S.allRows = !S.allRows;
            this.draw();
          });
          more.style.top = track.y + Math.max(1, track.rows.length) * track.rowH + 'px';
          more.dataset.key = 'all';
          nodes.push(more);
        }
      }
      this.layer.replaceChildren(...nodes);
      if (focusKey) [...this.layer.querySelectorAll('[data-key]')].find((n) => n.dataset.key === focusKey)?.focus();
    }

    /* ---------------------------------------------------------- drawing */
    draw() {
      if (!this.visible() || !this.stage.clientWidth) return;
      const g = (this.g = this.layout()), win = windowNow();
      this.stage.style.height = g.height + 'px';
      this.renderLayer(g);
      const x = canvasSize(this.base, this.stage.clientWidth, g.height);
      this.over.width !== this.base.width || this.over.height !== this.base.height ? canvasSize(this.over, this.stage.clientWidth, g.height) : 0;
      const px = (t) => g.left + (g.width * (t - win.since)) / (win.until - win.since);
      x.font = `11px ${css('--mono')}`;
      const ticks = timeTicks(win.since, win.until, g.width, (t) => zoneOffset(t));
      // vertical guides at the axis ticks, behind every track
      x.strokeStyle = css('--chart-grid');
      x.lineWidth = 1;
      x.beginPath();
      for (const tick of ticks) {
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
      }
      drawTimeAxis(x, g.left, g.width, g.axis + 4, win.since, win.until);
      x.fillStyle = css('--chart-axis');
      x.textAlign = 'right';
      x.fillText(zoneAbbr(win.until), g.left - 8, g.axis + 4);
      this.drawStrip();
      this.drawCursor();
      this.renderReadoutShape();
      this.updateReadout();
      if (!this.table.classList.contains('hidden')) this.renderTable();
    }

    message(x, g, track, text) {
      x.fillStyle = css('--chart-axis');
      x.textAlign = 'center';
      x.textBaseline = 'middle';
      x.fillText(text, g.left + g.width / 2, track.y + track.h / 2);
    }

    drawAlarms(x, g, track, px, win) {
      if (!track.rows.length) {
        this.message(x, g, track, this.data.spans ? 'No alarms in this window' : 'Loading alarms…');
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
          x.globalAlpha = 0.4 + 0.6 * share;
          x.fillStyle = priorityColor(span.priority);
          x.beginPath();
          x.roundRect(a, top, Math.max(3, b - a), height, 3);
          x.fill();
          x.globalAlpha = 1;
          if (forcedColors()) {x.strokeStyle = css('--ink'); x.stroke();}
        }
      });
    }

    visibleSeries(rates) {
      const hidden = hiddenOf(this.focus());
      return rates.pids.series.filter((s) => !hidden.has(String(s.pid)));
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
      series.forEach((s) => {
        const dim = this.highlight != null && this.highlight !== String(s.pid);
        x.globalAlpha = dim ? 0.2 : 1;
        const slot = slots.get(s.pid);
        drawColumn(x, this.pidColumn(rates, s), px, py, this.highlight === String(s.pid) && slot > 6 ? css('--ink') : seriesColor(slot),
          this.highlight === String(s.pid) ? 2.5 : 1.5, {dash: forcedColors() ? DASHES[(slot % 7) + 1] : []});
      });
      if (ts) {
        x.globalAlpha = this.highlight != null && this.highlight !== 'ts' ? 0.25 : 1;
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
      for (const span of data.spans.rows || []) {
        x.fillStyle = priorityColor(span.priority);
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

    // The upper canvas only: crosshair, dots, time flag, selection. Cheap enough for every pointer move.
    drawCursor() {
      const g = this.g;
      if (!g) return;
      const x = canvasSize(this.over, this.stage.clientWidth, g.height), win = windowNow();
      const px = (t) => g.left + (g.width * (t - win.since)) / (win.until - win.since);
      x.font = `11px ${css('--mono')}`;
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
        for (const track of g.tracks) if (track.h) {x.moveTo(at, track.y - 2); x.lineTo(at, track.y + track.h + 2);}
        x.stroke();
        x.setLineDash([]);
        const label = clockShort(t, true), w = x.measureText(label).width + 12;
        const left = Math.min(g.left + g.width - w, Math.max(g.left, at - w / 2));
        x.fillStyle = css(pinned ? '--brand' : '--ink');
        x.beginPath();
        x.roundRect(left, g.axis + 1, w, 18, 4);
        x.fill();
        x.fillStyle = css(pinned ? '--on-brand' : '--panel');
        x.textAlign = 'center';
        x.textBaseline = 'middle';
        x.fillText(label, left + w / 2, g.axis + 10);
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
      const focused = this.readout.contains(document.activeElement) ? document.activeElement.dataset.key : null;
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
      if (focused) [...this.readout.querySelectorAll('input[data-key]')].find((n) => n.dataset.key === focused)?.focus();
    }
    filterRows() {
      const term = this.search.value.trim().toLowerCase();
      for (const cell of this.cells || [])
        if (cell.key !== 'ts') cell.row.classList.toggle('hidden', !!term && !cell.search.includes(term));
    }

    updateReadout() {
      const pointing = this.cursor ?? S.pin, t = pointing ?? this.latestTime();
      const pinned = S.pin != null && t === S.pin;
      this.timeText.textContent = `${clockShort(t, true)} ${zoneAbbr(t)}`;
      const behind = now() - t;
      this.agoText.textContent = `${pointing == null ? 'Latest values · ' : ''}${dayLabel(t)} · ${behind < 2 ? 'now' : ago(behind) + ' ago'}`;
      this.unpin.classList.toggle('hidden', S.pin == null);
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
      const sample = this.metricAt(t), metric = this.o.metric(), meta = NET_LIMITS[metric];
      this.netName.textContent = meta ? meta[1] : metric === 'loss_ts_packets' ? 'Lost TS packets' : 'Max PCR interval';
      const unit = meta ? meta[2] : metric === 'loss_ts_packets' ? 'packets' : 'ms';
      this.netValue.textContent = sample ? `${+sample.avg.toFixed(3)} ${unit}` : 'no data';
      this.netValue.classList.toggle('tl-none', !sample);
      const limit = meta && netLimit(metric, this.o.input(this.focus()));
      this.netValue.classList.toggle('tl-over', !!sample && !!meta && Math.abs(sample.avg) > limit);
      this.netBox.note.textContent = sample ? (sample.step === 1 ? '1 s' : `${{max: 'highest', sum: 'sum', avg: 'average'}[metricStat(metric)]} of ${ago(sample.step)}`) : '';

      this.updateAlarms(t, pinned);
      this.sticky.textContent = `${clockShort(t, true)} · TS ${total ? fmtRate(total.avg) : 'no data'}`;
      return total;
    }

    updateAlarms(t, pinned) {
      // At long ranges a pixel is many seconds: allow one bucket of slack so a thin bar can be pointed at.
      const slack = this.g ? (2 * (windowNow().until - windowNow().since)) / this.g.width : 0;
      const active = spansAt(this.spans(), t, slack).sort((a, b) => a.priority - b.priority || a.start - b.start);
      const detail = pinned && this.data.detail?.t === t ? this.data.detail : null;
      const many = this.o.page === 'alarms' && this.o.selected().length !== 1;
      const near = (this.data.scte || []).filter((e) => Math.abs(e.ts - t) <= Math.max(30, slack)).slice(0, 5);
      const key = JSON.stringify([t && active.map((a) => [a.stream_id, a.code, a.pid, a.start, a.end]), detail?.alarms?.length, near.map((e) => e.id)]);
      this.alarmBox.title.textContent = `Alarms at this time (${active.length})`;
      this.scteBox.box.classList.toggle('hidden', !near.length);
      if (key === this.alarmKey) return;
      this.alarmKey = key;
      const items = active.slice(0, 8).map((a) => {
        const item = el('div', 'tl-alarm');
        item.append(el('span', `priority p${a.priority}`, 'P' + a.priority), el('b', '', `${a.code}${a.pid != null ? ` · PID ${a.pid}` : ''}`));
        item.append(el('span', 'muted-text', `${many ? this.nameOf(a.stream_id) + ' · ' : ''}${clockShort(a.start, true)} to ${clockShort(a.end, true)}${a.count > 1 ? ` · ${a.count} reports` : ''}`));
        return item;
      });
      if (active.length > 8) items.push(el('div', 'muted-text', `and ${active.length - 8} more`));
      if (!active.length) items.push(el('div', 'muted-text', 'None reported around this time'));
      for (const m of (detail?.alarms || []).slice(0, 6)) {
        const item = el('div', 'tl-message');
        item.append(el('span', 'mono', clockShort(m.ts, true)), el('span', '', m.message));
        items.push(item);
      }
      this.alarmList.replaceChildren(...items);
      this.scteList.replaceChildren(...near.map((e) => {
        const item = el('div', 'tl-message');
        item.append(el('span', 'mono', clockShort(e.ts, true)),
          el('span', '', `${e.command || 'event'}${e.out == null ? '' : e.out ? ' · out' : ' · in'}${e.segmentation ? ' · ' + e.segmentation : ''}${e.duration_s ? ` · ${e.duration_s} s` : ''}`));
        return item;
      }));
    }

    announce(total) {
      const t = this.cursor ?? S.pin;
      if (t == null || Date.now() - (this.announced || 0) < 500) return;
      this.announced = Date.now();
      const count = spansAt(this.spans(), t).length;
      this.announcer.textContent = `${clockShort(t, true)}, TS total ${total ? fmtRate(total.avg) : 'no data'}, ${count} alarm${count === 1 ? '' : 's'}`;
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
    point(event) {
      const r = this.over.getBoundingClientRect();
      return {x: event.clientX - r.left, y: event.clientY - r.top};
    }
    timeAt(x) {
      const win = windowNow(), share = Math.min(1, Math.max(0, (x - this.g.left) / this.g.width));
      return win.since + share * (win.until - win.since);
    }
    hover(t) {
      this.cursor = t;
      if (this.frame) return;
      this.frame = requestAnimationFrame(() => {
        this.frame = 0;
        this.drawCursor();
        this.announce(this.updateReadout());
      });
    }

    bind() {
      const over = this.over;
      over.addEventListener('pointerdown', (e) => {
        if (!this.g || (e.pointerType === 'mouse' && e.button !== 0)) return;
        const p = this.point(e);
        if (p.x < this.g.left && e.pointerType !== 'touch') return;
        this.pointers.set(e.pointerId, p);
        over.setPointerCapture(e.pointerId);
        const mode = dragMode({pointerType: e.pointerType, shift: e.shiftKey, onAxis: p.y >= this.g.axis, pointers: this.pointers.size});
        this.drag = {mode, x: p.x, y: p.y, moved: false, win: windowNow(), live: S.live, start: [...this.pointers.values()].map((q) => ({...q}))};
        this.selection = null;
        this.o.root.focus({preventScroll: true});
      });
      over.addEventListener('pointermove', (e) => {
        if (!this.g) return;
        const p = this.point(e);
        if (!this.pointers.has(e.pointerId)) {
          if (e.pointerType !== 'touch') this.hover(p.x >= this.g.left ? this.timeAt(p.x) : null);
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
        const p = this.point(e), d = this.drag;
        this.pointers.delete(e.pointerId);
        if (!d || this.pointers.size) return;
        this.drag = null;
        const selection = this.selection;
        this.selection = null;
        if (cancelled) {this.draw(); return;}
        if (d.mode === 'select' && d.moved && selection) {
          const [a, b] = selection.map((x) => this.timeAt(x)).sort((m, n) => m - n);
          this.cursor = null;
          setWindow(a, b);
        } else if (!d.moved && d.mode !== 'pinch' && p.x >= this.g.left) {
          if (Date.now() - (this.lastClick || 0) > 500) this.pinBefore = S.pin; // a double-click restores it
          this.lastClick = Date.now();
          const at = this.timeAt(p.x); // read before pinning stops the live window
          this.cursor = null; // the readout shows the pinned time until the pointer moves again
          setPin(at);
        } else if (d.mode === 'scrub') this.hover(this.timeAt(p.x));
        else this.drawCursor();
      };
      over.addEventListener('pointerup', (e) => end(e, false));
      over.addEventListener('pointercancel', (e) => end(e, true));
      over.addEventListener('pointerleave', (e) => {
        if (e.pointerType !== 'touch' && !this.pointers.size) this.hover(null);
      });
      over.addEventListener('dblclick', () => goBack(this.pinBefore ?? null));
      this.stage.addEventListener('wheel', (e) => {
        if (!this.g) return;
        const horizontal = Math.abs(e.deltaX) > Math.abs(e.deltaY);
        if (e.ctrlKey || e.metaKey) {
          e.preventDefault();
          const factor = Math.exp(Math.max(-120, Math.min(120, e.deltaY)) * 0.004);
          const next = zoomAt(windowNow(), this.timeAt(this.point(e).x), factor, now());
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
      const win = windowNow(), span = win.until - win.since;
      const step = this.data.rates?.ts.step || Math.max(1, Math.round(span / 900));
      const move = (t) => {
        const at = Math.min(win.until, Math.max(win.since, t));
        this.hover(at);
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
        Escape: () => {this.cursor = null; if (S.pin != null) setPin(null); else this.hover(null);},
        Enter: () => {if (this.cursor != null) setPin(this.cursor);},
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

  return {...pure, state: S, views, View, linePlot, setWindow, setPreset, setPin, setInput, windowNow, setServerTime, now,
    redraw: () => views.forEach((v) => {v.layerKey = v.shape = v.tableKey = v.alarmKey = ''; v.draw(); v.renderChrome();}),
    seriesColor};
})();
if (typeof module !== 'undefined' && module.exports) module.exports = TL;
