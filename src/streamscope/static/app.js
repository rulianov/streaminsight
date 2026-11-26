'use strict';
const $ = (s) => document.querySelector(s),
  $$ = (s) => [...document.querySelectorAll(s)];

/* ------------------------------------------------------------ theme (colours for canvas charts)
   Canvas drawing cannot use CSS variables, so charts read them through cssVar(). Series colours are
   chosen for the light theme; tc() maps them to lighter equivalents when the dark theme is active.
   Swatches next to charts carry data-c so they follow a theme change (see applyThemeToSwatches). */
const THEME_PREF_KEY = 'si-theme';
const darkQuery = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
function isDarkTheme() {
  const t = document.documentElement.dataset.theme;
  return t === 'dark' || (t !== 'light' && !!darkQuery && darkQuery.matches);
}
const cssVarCache = {key: null, values: {}};
function cssVar(name) {
  const key = (document.documentElement.dataset.theme || '') + (isDarkTheme() ? 'd' : 'l');
  if (cssVarCache.key !== key) {cssVarCache.key = key; cssVarCache.values = {};}
  if (!(name in cssVarCache.values))
    cssVarCache.values[name] = getComputedStyle(document.documentElement).getPropertyValue(name).trim();
  return cssVarCache.values[name];
}
const chartAxis = () => cssVar('--chart-axis'),
  chartGrid = () => cssVar('--chart-grid'),
  chartText = () => cssVar('--chart-text'),
  chartHidden = () => cssVar('--chart-hidden');
const DARK_SERIES = {
  '#167b5b': '#3fcf9e', '#285ea8': '#6eabf2', '#c17a16': '#e8a53c', '#b5542a': '#f08a5d', '#7b4fb0': '#b48cf0',
  '#157b91': '#4ec3da', '#c33d32': '#f0746a', '#5f7d2a': '#9fc752', '#a0447a': '#e27cb8', '#3d6b8a': '#6fa7cc',
  '#8a6d3b': '#cfa862', '#4f9a8c': '#62cdb9', '#009e73': '#2fd1a0', '#cc79a7': '#e79ac3', '#56b4e9': '#7cc7f2',
  '#e69f00': '#f2b533', '#6b6b6b': '#a9afb6', '#7a8691': '#a3adb8', '#c06a1b': '#ee9650', '#8a4fb0': '#b98ae0',
  '#9db7dc': '#6a86b0', '#17202a': '#e6e8eb', '#20a98a': '#34d1ad', '#9aa6ad': '#7d8890',
};
// '#rrggbb' or '#rrggbbaa' in, same shape out; unchanged in the light theme or for unknown colours.
function tc(color) {
  if (typeof color !== 'string' || !isDarkTheme()) return color;
  const mapped = DARK_SERIES[color.slice(0, 7).toLowerCase()];
  return mapped ? mapped + color.slice(7) : color;
}
const swatch = (color, extra = '') => ` data-c="${color}" style="background:${tc(color)}${extra}"`;
function applyThemeToSwatches() {
  $$('[data-c]').forEach((el) => {el.style.background = tc(el.dataset.c);});
}
function redrawForTheme() {
  cssVarCache.key = null;
  applyThemeToSwatches();
  if (typeof Chart !== 'undefined') Chart.specs.forEach((_, id) => Chart.render(id));
  drawCharts(); drawAlarmChart(); drawPqChart();
}
/* The preference is applied by /theme-init.js (before first paint), which also fires si-themechange on OS changes. */
window.addEventListener('si-themechange', redrawForTheme);
const state = {
  streams: [],
  metrics: [],
  alarms: [],
  scte35: [],
  analyses: [],
  priority: 0,
  files: [],
  report: null,
  reportTab: 'summary',
  streamFilter: 'all',
  streamSort: 'attention',
};
const thumbnailUrls = new Map(),
  thumbnailBusy = new Set(),
  thumbnailTried = new Map();
let refreshPending = false;
const THUMBNAIL_SLOTS = 4,
  THUMBNAIL_REFRESH_MS = 4000;
const SCTE_PAGE_SIZE = 200;
let sctePage = 0;

/* Every request has a deadline (cycle 23 U2): a fetch that never settles used to freeze the 5 s refresh for good. GET requests get 15 s,
   or 60 s for the endpoints that read long histories or run analyses; other methods none unless `timeout` (ms) is passed. */
const API_SLOW = /^\/api\/(analys[ei]s|analyze|media|cache|pq|capture|files|library|health|alarms|scte35|inputs|database|streams\/[^/]+\/(series|bitrates|srt|pidstats))/;
function apiTimeout(path, method, timeout) {
  if (timeout != null) return timeout;
  if (method !== 'GET') return 0;
  return API_SLOW.test(path) ? 60000 : 15000;
}
async function apiResponse(path, opts = {}) {
  const { timeout, ...init } = opts;
  const limit = apiTimeout(path, (init.method || 'GET').toUpperCase(), timeout);
  let ctrl = null,
    timer = null;
  if (limit > 0 && !init.signal) {
    ctrl = new AbortController();
    init.signal = ctrl.signal;
    timer = setTimeout(() => ctrl.abort(), limit);
  }
  try {
    const r = await fetch(path, init);
    const j = await r.json().catch(() => ({ error: r.statusText }));
    if (!r.ok) throw new Error(j.error || r.statusText);
    return { data: j, headers: r.headers };
  } catch (e) {
    if (ctrl?.signal.aborted)
      throw new Error(`No answer from the server within ${limit / 1000} s (${path.split('?')[0]})`);
    throw e;
  } finally {
    clearTimeout(timer);
  }
}
async function api(path, opts = {}) {
  return (await apiResponse(path, opts)).data;
}
async function mediaJob(task, data, update, active = () => true) {
  let job = await api('/api/media/' + task, {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(data)});
  while (active()) {
    update(job);
    if (job.status === 'complete') return job;
    if (job.status === 'failed') throw new Error(job.error || 'Media analysis failed');
    await new Promise(resolve => setTimeout(resolve, 1000));
    job = await api('/api/media/jobs/' + job.key);
  }
  return null;
}
function esc(v) {
  const d = document.createElement('div');
  d.textContent = String(v ?? '');
  return d.innerHTML;
}
const fmtRate = (n) =>
  n == null
    ? '—'
    : n >= 1e6
      ? (n / 1e6).toFixed(3) + ' Mb/s'
      : n >= 1e3
        ? (n / 1e3).toFixed(1) + ' kb/s'
        : Math.round(n) + ' b/s';
const fmtBytes = (n) =>
  n == null
    ? '—'
    : n >= 1 << 30
      ? (n / (1 << 30)).toFixed(2) + ' GiB'
      : n >= 1 << 20
        ? (n / (1 << 20)).toFixed(1) + ' MiB'
        : n >= 1024
          ? (n / 1024).toFixed(1) + ' KiB'
          : n + ' B';
let clockFormat = localStorage.getItem('streaminsight.clockFormat') || 'auto';
/* Display time zone (cycle 18 work stream B, docs/cycle18-admin-page.md section 4). Per browser, localStorage
   `streaminsight.timeZone`: '' = the browser zone, 'server' = the server zone from /api/health `server_time_zone` (cycle 23 U4a),
   else an IANA name. APIs stay UTC epoch seconds; only formatting and the datetime-local inputs follow the zone. */
const TZ_KEY = 'streaminsight.timeZone';
const browserZone = () => Intl.DateTimeFormat().resolvedOptions().timeZone || 'UTC';
function validZone(z) {
  if (!z) return '';
  try {
    return new Intl.DateTimeFormat('en-US', {timeZone: z}).resolvedOptions().timeZone;
  } catch {
    return null;
  }
}
const TZ = {
  pref: (() => {
    try {
      const v = localStorage.getItem(TZ_KEY) || '';
      return v === 'server' ? v : validZone(v) || '';
    } catch {
      return '';
    }
  })(),
  server: '', // IANA name from /api/health, '' until known (an older server or the cluster may not send it)
};
// undefined = format in the browser zone (Intl default), else the IANA name.
const displayZone = () => (TZ.pref === 'server' ? TZ.server || undefined : TZ.pref || undefined);
const clockOptions = () => ({
  ...(clockFormat === 'auto' ? {} : {hourCycle: clockFormat === '24' ? 'h23' : 'h12'}),
  ...(typeof displayZone === 'function' && displayZone() ? {timeZone: displayZone()} : {}),
});
const fmtClock = (date, full = false, options = {}) => new Intl.DateTimeFormat(undefined, {
  ...(full ? {year: 'numeric', month: 'numeric', day: 'numeric'} : {}),
  hour: 'numeric', minute: '2-digit', second: '2-digit', ...options, ...clockOptions(),
}).format(date);
const fmtTime = (t) => (t ? fmtClock(new Date(t * 1000), true) : '—');
// Minutes east of UTC of the display zone (or `zone`) at epoch second t.
function zoneOffset(t, zone = displayZone()) {
  const s = Math.floor(t);
  if (!zone) return -new Date(s * 1000).getTimezoneOffset();
  const p = {};
  for (const part of new Intl.DateTimeFormat('en-US', {timeZone: zone, hourCycle: 'h23', year: 'numeric', month: '2-digit', day: '2-digit',
    hour: '2-digit', minute: '2-digit', second: '2-digit'}).formatToParts(new Date(s * 1000))) p[part.type] = +part.value;
  return Math.round((Date.UTC(p.year, p.month - 1, p.day, p.hour % 24, p.minute, p.second) / 1000 - s) / 60);
}
// Value for an <input type="datetime-local">: the wall time of t in the display zone.
const zonedInput = (t) => new Date((Math.floor(t) + zoneOffset(t) * 60) * 1000).toISOString().slice(0, 19);
/* Epoch seconds of a datetime-local value read as a wall time in the display zone (NaN when invalid). A repeated wall time
   (fall back) is its first occurrence; a skipped one (spring forward) moves forward by the gap, as reporting/periods.py. */
function parseZonedInput(v) {
  const m = /^(\d{4})-(\d{2})-(\d{2})T(\d{2}):(\d{2})(?::(\d{2})(?:\.\d+)?)?$/.exec(String(v || '').trim());
  if (!m) return NaN;
  const wall = Date.UTC(+m[1], +m[2] - 1, +m[3], +m[4], +m[5], +(m[6] || 0)) / 1000;
  const offsets = [...new Set([-86400, 0, 86400].map((d) => zoneOffset(wall + d)))];
  const hits = offsets.map((o) => wall - o * 60).filter((t) => wall - t === zoneOffset(t) * 60);
  return hits.length ? Math.min(...hits) : wall - zoneOffset(wall - 86400) * 60;
}
// Short zone name of the display zone at t: "EST", "UTC", "GMT+5:30".
function zoneAbbr(t = Date.now() / 1000) {
  try {
    return new Intl.DateTimeFormat('en-US', {timeZone: displayZone(), timeZoneName: 'short'}).formatToParts(new Date(t * 1000))
      .find((p) => p.type === 'timeZoneName').value;
  } catch {
    return 'UTC';
  }
}
const zoneName = () => displayZone() || browserZone();
function zoneTitle(t = Date.now() / 1000) {
  const o = zoneOffset(t),
    a = Math.abs(o);
  return `Times in ${zoneName()} (UTC${o < 0 ? '−' : '+'}${String(Math.floor(a / 60)).padStart(2, '0')}:${String(a % 60).padStart(2, '0')}); change it in Admin > This browser`;
}
// Header clock; the zone is named when it is not the browser's own zone.
const zoneDiffers = () => !!displayZone() && validZone(displayZone()) !== browserZone();
const clockText = () => fmtClock(new Date(), true) + (zoneDiffers() ? ' ' + zoneAbbr() : '');
// Every [data-tz-label] (table headers, datetime inputs, chart titles) shows the display zone.
function renderZoneLabels() {
  const abbr = zoneAbbr(),
    title = zoneTitle();
  $$('[data-tz-label]').forEach((e) => {
    e.textContent = e.dataset.tzLabel === 'bare' ? abbr : `(${abbr})`;
    e.title = title;
  });
  const clock = $('#clock');
  clock.textContent = clockText();
  clock.title = zoneTitle();
}
(() => {
  const select = $('#theme-select');
  if (!select) return;
  select.value = window.siTheme ? window.siTheme.get() : 'system';
  select.onchange = () => window.siTheme && window.siTheme.set(select.value);
})();
$('#clock-format').value = clockFormat;
$('#clock-format').onchange = () => {
  clockFormat = $('#clock-format').value;
  localStorage.setItem('streaminsight.clockFormat', clockFormat);
  retime();
};
window.addEventListener('storage', (event) => {
  if (event.key !== 'streaminsight.clockFormat') return;
  clockFormat = ['24', '12'].includes(event.newValue) ? event.newValue : 'auto';
  $('#clock-format').value = clockFormat;
  retime();
});
// Admin > This browser > Time zone (cycle 18 B).
const ZONED_INPUTS = ['af-from', 'af-to', 'graph-from', 'graph-to', 'sf-from', 'sf-to', 'srt-from', 'srt-to'];
function retime() {
  renderZoneLabels();
  drawCharts();
  drawAlarmChart();
  refresh();
  if ($('#srt-dialog').open) renderSrt();
  if ($('#alarms').classList.contains('active') && state.alarmTimeline) loadAlarms();
  if (Array.isArray(state.scte35)) renderScte();
  window.siViews?.reports?.retime?.();
}
function syncZoneControl() {
  const select = $('#time-zone');
  $('#time-zone-browser').textContent = `Browser (${browserZone()})`;
  const server = $('#time-zone-server');
  server.hidden = !TZ.server && TZ.pref !== 'server';
  server.textContent = TZ.server ? `Server (${TZ.server})` : 'Server (not known yet)';
  const known = ['', 'UTC', 'server'].includes(TZ.pref);
  select.value = known ? TZ.pref : 'other';
  if (!known) $('#time-zone-other').value = TZ.pref;
  $('#time-zone-other-row').classList.toggle('hidden', select.value !== 'other');
  $('#time-zone-other').removeAttribute('aria-invalid');
}
// Keeps the instants typed in the custom From / To inputs while the zone changes; store = false for another tab's change.
function setZone(pref, store = true) {
  const typed = ZONED_INPUTS.map((id) => [id, parseZonedInput($('#' + id)?.value)]);
  TZ.pref = pref;
  if (store)
    try {
      if (pref) localStorage.setItem(TZ_KEY, pref);
      else localStorage.removeItem(TZ_KEY);
    } catch {
      /* storage blocked: the zone applies to this page only */
    }
  for (const [id, t] of typed) if (Number.isFinite(t)) $('#' + id).value = zonedInput(t);
  syncZoneControl();
  retime();
}
function useOtherZone() {
  const input = $('#time-zone-other'),
    zone = validZone(input.value.trim());
  if (!zone) {
    input.setAttribute('aria-invalid', 'true');
    toast(`Unknown time zone “${input.value.trim()}”: use an IANA name such as America/New_York`);
    return;
  }
  setZone(zone);
}
$('#time-zone').onchange = () => {
  const v = $('#time-zone').value;
  if (v === 'other') {
    $('#time-zone-other-row').classList.remove('hidden');
    $('#time-zone-other').focus();
    return;
  }
  setZone(v);
};
$('#time-zone-use').onclick = useOtherZone;
$('#time-zone-other').onkeydown = (e) => {
  if (e.key === 'Enter') useOtherZone();
};
if (typeof Intl.supportedValuesOf === 'function')
  $('#time-zone-list').innerHTML = Intl.supportedValuesOf('timeZone').map((z) => `<option value="${esc(z)}"></option>`).join('');
window.addEventListener('storage', (event) => {
  if (event.key !== TZ_KEY) return;
  const v = event.newValue || '';
  setZone(v === 'server' ? v : validZone(v) || '', false);
});
// The server zone (cycle 23 U4a): /api/health `server_time_zone`; absent on an older server or in the cluster (option stays hidden).
function noteServerZone(name) {
  const zone = validZone(name || '');
  if (!zone || zone === TZ.server) return;
  TZ.server = zone;
  syncZoneControl();
  if (TZ.pref === 'server') retime();
}
async function loadServerZone() {
  try {
    noteServerZone((await api('/api/health?range=300')).server_time_zone);
  } catch {
    /* health unavailable: 'server' formats in the browser zone until it is known */
  }
}
syncZoneControl();
const fmtSec = (s) =>
  s == null
    ? '—'
    : `${Math.floor(s / 3600)
        .toString()
        .padStart(2, '0')}:${Math.floor((s % 3600) / 60)
        .toString()
        .padStart(2, '0')}:${(s % 60).toFixed(3).padStart(6, '0')}`;
const fmtNum = (n, d = 3) => (n == null ? '—' : Number(n).toFixed(d));
const hex = (n, w = 4) =>
  n == null
    ? '—'
    : '0x' + Number(n).toString(16).toUpperCase().padStart(w, '0');
const pill = (text, cls) => `<span class="pill ${cls}">${esc(text)}</span>`;
const yesno = (v) =>
  v == null ? '—' : v ? pill('yes', 'ok') : pill('no', 'muted-pill');
function toast(m) {
  const e = $('#toast');
  e.textContent = m;
  e.style.display = 'block';
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (e.style.display = 'none'), 4500);
}

/* Admin (cycle 18). Each sub-section is its own .view; ADMIN_VIEWS maps the section key (hash #admin/<key>,
   sub-nav data-admin) to the view id. To add a sub-section: one entry here, one sub-nav button, one <section class="view">
   (docs/cycle18-implementation.md, "Adding an Admin sub-section"). */
const ADMIN_VIEWS = {
  display: 'admin-display',
  inputs: 'admin-inputs',
  maintenance: 'admin-maintenance',
  server: 'admin-server',
  uploads: 'admin-uploads',
  sources: 'admin-sources',
};
const ADMIN_LOADERS = {
  'admin-inputs': () => loadAdminInputs(),
  'admin-server': () => loadAdminServer(),
  'admin-uploads': () => loadAdminUploads(),
  'admin-sources': () => loadAdminSources(),
};
const adminSectionOf = (view) =>
  Object.keys(ADMIN_VIEWS).find((key) => ADMIN_VIEWS[key] === view);
function adminStoredSection() {
  try {
    const key = localStorage.getItem('streaminsight.adminSection');
    return ADMIN_VIEWS[key] ? key : 'display';
  } catch {
    return 'display';
  }
}
function showAdmin(section) {
  show(section ? ADMIN_VIEWS[section] || ADMIN_VIEWS.display : 'admin');
}
function show(view) {
  if (view === 'admin') view = ADMIN_VIEWS[adminStoredSection()];
  const section = adminSectionOf(view);
  const tab = section ? 'admin' : view;
  $$('.view,.tab').forEach((e) => e.classList.remove('active'));
  $('#' + view).classList.add('active');
  $(`.tab[data-view="${tab}"]`).classList.add('active');
  $('#admin-head').classList.toggle('hidden', !section);
  $$('#admin-nav button').forEach((b) => {
    b.classList.toggle('active', b.dataset.admin === section);
    if (b.dataset.admin === section) b.setAttribute('aria-current', 'page');
    else b.removeAttribute('aria-current');
  });
  if (section) {
    history.replaceState(null, '', '#admin/' + section);
    try {
      localStorage.setItem('streaminsight.adminSection', section);
    } catch {
      /* storage blocked: Admin opens on This browser */
    }
    ADMIN_LOADERS[view]?.();
  } else if (/^#admin(\/|$)/.test(location.hash))
    history.replaceState(null, '', location.pathname + location.search);
  if (view === 'inspector') requestAnimationFrame(() => Insp.render());
  if (view === 'analysis') loadFiles();
  if (view === 'alarms') loadAlarms();
  if (view === 'scte35') loadScte();
  if (view === 'analysis') loadAnalyses();
  if (view === 'overview') refreshThumbnails();
  if (view === 'health') loadHealth();
  if (view === 'notifications') loadNotifications();
  if (view === 'quality') loadPq();
  window.siViews?.[view]?.show?.();
  syncTabAria();
}
/* Cycle 23 X1: ARIA tab pattern on the main nav. Roles and ids are set here (the nav markup stays as the cycle 18 tests read it);
   arrow keys, Home and End move the focus between tabs, Enter or Space opens one (manual activation: views load data). */
function syncTabAria() {
  const active = $$('.view.active')[0]?.id || '';
  $$('.tablist .tab').forEach((b) => {
    const on = b.classList.contains('active');
    b.setAttribute('aria-selected', String(on));
    b.tabIndex = on ? 0 : -1;
    b.setAttribute('aria-controls', b.dataset.view === 'admin' ? (on ? active : ADMIN_VIEWS[adminStoredSection()]) : b.dataset.view);
  });
}
$$('.tablist .tab').forEach((b) => {
  b.id = 'tab-' + b.dataset.view;
  b.setAttribute('role', 'tab');
});
$$('.view').forEach((v) => {
  const tab = $('#tab-' + (adminSectionOf(v.id) ? 'admin' : v.id));
  if (!tab) return;
  v.setAttribute('role', 'tabpanel');
  v.setAttribute('aria-labelledby', tab.id);
});
$('.tablist').addEventListener('keydown', (e) => {
  const tabs = $$('.tablist .tab'),
    i = tabs.indexOf(document.activeElement);
  if (i < 0) return;
  const next = {ArrowRight: i + 1, ArrowLeft: i - 1, Home: 0, End: tabs.length - 1}[e.key];
  if (next == null) return;
  e.preventDefault();
  const target = tabs[(next + tabs.length) % tabs.length];
  tabs.forEach((b) => (b.tabIndex = b === target ? 0 : -1));
  target.focus();
});
syncTabAria();
$$('.tab').forEach((b) => (b.onclick = () => show(b.dataset.view)));
$$('#admin-nav button').forEach((b) => (b.onclick = () => showAdmin(b.dataset.admin)));
$('#stream-search').oninput = renderStatus;
$('#stream-sort').onchange = () => {
  state.streamSort = $('#stream-sort').value;
  renderStatus();
};
$$('#stream-filter button').forEach(
  (button) =>
    (button.onclick = () => {
      state.streamFilter = button.dataset.filter;
      $$('#stream-filter button').forEach((item) =>
        item.classList.toggle('active', item === button),
      );
      renderStatus();
    }),
);

/* ------------------------------------------------------------ overview */
const COLORS = [
  '#167b5b',
  '#285ea8',
  '#c17a16',
  '#b5542a',
  '#7b4fb0',
  '#157b91',
  '#c33d32',
  '#5f7d2a',
  '#a0447a',
  '#3d6b8a',
  '#8a6d3b',
  '#4f9a8c',
];
const NET_LIMITS = {
  df_ms: [
    50,
    'MDI delay factor',
    'ms',
    'Extra de-jitter buffer a receiver needs because packets arrive in bursts (RFC 4445). High DF = bursty network or encoder output; receivers with small buffers underflow or overflow.',
  ],
  mlr_pps: [
    0,
    'Media loss rate',
    'pkt/s',
    'TS packets lost per second (from RTP sequence gaps or continuity-counter gaps). Any loss causes visible macroblocking or audio clicks unless FEC/retransmission recovers it.',
  ],
  iat_jitter_ms: [
    5,
    'Inter-arrival jitter',
    'ms',
    'Standard deviation of the time between received datagrams. Measures delivery smoothness of the network and sender.',
  ],
  iat_max_ms: [
    50,
    'Max inter-arrival gap',
    'ms',
    'Longest pause between datagrams in the last second. Long gaps indicate network congestion, sender stalls or switch micro-bursts.',
  ],
  rtp_jitter_ms: [
    10,
    'RTP jitter (RFC 3550)',
    'ms',
    'Smoothed variation of RTP transit time computed from the RTP timestamps. Only available for RTP inputs.',
  ],
  pcr_oj_ms: [
    25,
    'PCR overall jitter',
    'ms',
    'Peak-to-peak difference between PCR value and PCR arrival time after removing clock drift (PCR_OJ). Includes network jitter plus PCR accuracy; decoders must absorb it in their clock-recovery loop.',
  ],
  pcr_ac_ns: [
    500,
    'PCR accuracy',
    'ns',
    'Deviation of PCR values from a constant-rate model (TR 101 290 2.4 PCR_AC). Above ±500 ns the mux or a re-multiplexer did not restamp PCR correctly. Only valid for constant-bitrate TS.',
  ],
  pcr_drift_ppm: [
    30,
    'PCR clock drift',
    'ppm',
    'Frequency offset between the stream clock (PCR) and this server clock. MPEG requires 27 MHz ±30 ppm; larger values mean a bad encoder clock (or unsynchronised server clock). Sign: positive = the stream clock runs slow against this server\'s clock, negative = fast.',
  ],
};
/* ---- live status: what is wrong now (cycle 23 W4). Every rule is judged at the time of the /api/status snapshot (`statusNow()`: the
   server's clock when it sends `server_time`), so data that stops arriving turns into a visible "stale" state instead of a false
   "signal loss". Input problems make an input Degraded; monitoring problems (our own receiver/telemetry) only ask for Attention. */
const STATUS = {
  okAt: 0, // client ms of the last good /api/status
  serverTime: null, // its server_time (s), when sent
  telemetryWindow: 600,
  errorWindow: 900,
  error: '',
  failures: 0,
  startedAt: Date.now(),
};
const STALE_AFTER_MS = 15000;
function statusNow() {
  return STATUS.serverTime ?? (STATUS.okAt || Date.now()) / 1000;
}
// Seconds without TS packets before "signal loss"; widened by the age of the receiver snapshot the packet time comes from (C2).
const SIGNAL_LOSS_S = 3;
function hasSignalLoss(s, now = statusNow()) {
  if (s.status !== 'running') return false;
  const grace = SIGNAL_LOSS_S + Math.min(Math.max(Number(s.snapshot_age_s) || 0, 0), 5);
  return !s.last_packet_at || now - s.last_packet_at > grace;
}
const fmtAgo = (seconds) =>
  seconds >= 3600
    ? `${Math.floor(seconds / 3600)} h ${Math.floor((seconds % 3600) / 60)} min`
    : seconds >= 120
      ? `${Math.round(seconds / 60)} min`
      : `${Math.max(0, Math.round(seconds))} s`;
function inputProblems(s, now = statusNow()) {
  if (s.status === 'disabled') return [];
  const m = s.metrics || {},
    out = [];
  if (s.status === 'failed') out.push('receiver failed');
  else if (s.status === 'reconnecting') out.push(`reconnecting (${s.reconnects || 0})`);
  else if (s.status === 'restarting') out.push('restarting');
  if (hasSignalLoss(s, now))
    out.push(s.last_packet_at ? `signal loss: no TS packets for ${fmtAgo(now - s.last_packet_at)}` : 'signal loss: no TS packets received yet');
  if ((m.mlr_pps || 0) > 0) out.push(`${fmtNum(m.mlr_pps, 1)} TS packets lost/s`);
  if ((m.socket_drops || 0) > 0) out.push(`${m.socket_drops} datagram(s) dropped by the kernel in the last second`);
  const p1 = (s.active_alarms || []).filter((a) => a.priority === 1).length;
  if (p1) out.push(`${p1} active P1 alarm${p1 > 1 ? 's' : ''}`);
  return out;
}
function monitoringProblems(s, windowS = STATUS.telemetryWindow) {
  if (s.status === 'disabled') return [];
  const m = s.metrics || {},
    out = [];
  if (s.status === 'unresponsive')
    out.push(`receiver status is stale${s.snapshot_age_s != null ? ` (${fmtAgo(s.snapshot_age_s)} old)` : ''}`);
  // telemetry_drops is a lifetime counter; only the recent count (cycle 19) says something about now. An older server without it: no rule.
  if ((s.telemetry_drops_recent || 0) > 0)
    out.push(`${s.telemetry_drops_recent} receiver update(s) lost in the last ${Math.round(windowS / 60)} min`);
  if (s.telemetry_error) out.push(`telemetry error: ${s.telemetry_error}`);
  if ((m.receiver_lag_ms || 0) > 500) out.push(`receiver ${fmtNum(m.receiver_lag_ms, 0)} ms behind`);
  return out;
}
const isDegraded = (s) => inputProblems(s).length > 0;
const isAttention = (s) => isDegraded(s) || monitoringProblems(s).length > 0;
const attentionRank = (s) => (isDegraded(s) ? 2 : isAttention(s) ? 1 : 0);
function activeAlarmChips(s, max = 3) {
  const list = s.active_alarms || [];
  if (!list.length) return '';
  const chip = (a) =>
    `<span class="active-alarm" title="${esc(a.message || '')}${a.since ? ` · since ${esc(fmtTime(a.since))}` : ''}"><span class="priority p${a.priority}">P${a.priority}</span>${esc(a.code)}${a.pid != null ? ` · PID ${a.pid}` : ''}</span>`;
  return `<div class="active-alarms" aria-label="Active alarms"><span class="active-alarms-label">Active now</span>${list.slice(0, max).map(chip).join('')}${list.length > max ? `<span class="active-alarm more">+${list.length - max} more</span>` : ''}</div>`;
}
function problemLines(s) {
  const input = inputProblems(s),
    monitoring = monitoringProblems(s);
  return (
    (input.length ? `<p class="reason reason-input"><b>Input:</b> ${esc(input.join(' · '))}</p>` : '') +
    (monitoring.length ? `<p class="reason reason-monitoring"><b>Monitoring:</b> ${esc(monitoring.join(' · '))}</p>` : '')
  );
}
// "CC errors" of the last 15 minutes from the stored totals (decision 23.4); an older server or the cluster without the field: since start.
function ccErrors(s) {
  const m = s.metrics || {},
    total = m.cc_errors || 0;
  if (s.cc_errors_15m == null)
    return { label: 'CC errors', value: total, warn: total > 0, title: 'Continuity errors since the receiver started' };
  const minutes = Math.round(STATUS.errorWindow / 60);
  return {
    label: `CC errors · ${minutes} min`,
    value: s.cc_errors_15m,
    warn: s.cc_errors_15m > 0,
    title: `${s.cc_errors_15m} in the last ${minutes} min · ${total} since the receiver started`,
  };
}
const LINK_NA = new Set(['df_ms', 'iat_jitter_ms', 'iat_max_ms', 'rtp_jitter_ms', 'pcr_oj_ms', 'pcr_drift_ppm']);
const LINK_NA_TEXT =
  'IP arrival metrics are not available for SRT/RIST: the receiver re-buffers the stream, so arrival timing says nothing about the network. See the link statistics.';
// The limit of a network metric for this input: its own MDI DF and PCR jitter limits (A13), else the defaults.
function netLimit(key, s) {
  if (key === 'df_ms') return s?.df_limit_ms ?? NET_LIMITS.df_ms[0];
  if (key === 'pcr_oj_ms') return s?.pcr_jitter_limit_ms ?? NET_LIMITS.pcr_oj_ms[0];
  return NET_LIMITS[key]?.[0];
}
const isSrt = (s) => /^(srt|rist):\/\//i.test(s?.url || '');
const linkName = (s) => (/^rist:/i.test(s?.url || '') ? 'RIST' : 'SRT');
function srtVerdict(srt) {
  if (!srt?.connected) return 'bad';
  return srt.dropped_60s > 0
    ? 'bad'
    : srt.loss_percent_60s > 1
      ? 'warn'
      : 'good';
}
function srtChip(s) {
  if (!isSrt(s) || s.status === 'disabled') return '';
  const srt = s.srt,
    name = linkName(s);
  const text = srt
    ? `${name} · RTT ${srt.rtt_ms != null ? fmtNum(srt.rtt_ms, 1) + ' ms' : '—'} · loss ${fmtNum(srt.loss_percent_60s, 2)}% · unrecovered ${srt.dropped_60s}/min`
    : s.srt_tool === 'FFmpeg'
      ? 'SRT · link statistics unavailable (FFmpeg receiver)'
      : `${name} · ${s.link_mode === 'listener' && s.status === 'connecting' ? 'listening, waiting for the sender' : 'waiting for link statistics'}`;
  // cycle 23 X4: the state is in the accessible name and the dot carries a mark, not only a colour
  const verdict = srt ? srtVerdict(srt) : 'off',
    state = {good: 'link good', warn: 'link warning', bad: 'link problem', off: 'no link statistics'}[verdict];
  return `<button class="srt-chip ${verdict}" data-act="srt" title="Open ${name} link statistics (${state})" aria-label="${esc(`${state}: ${text}. Open ${name} link statistics`)}"><i aria-hidden="true">${verdict === 'bad' || verdict === 'warn' ? '!' : ''}</i>${esc(text)}</button>`;
}
function streamCard(s) {
  const disabled = s.status === 'disabled';
  const m = s.metrics || {},
    n = m.network || {},
    signalLoss = !disabled && hasSignalLoss(s);
  const bad = !disabled && isDegraded(s);
  const attention = !disabled && isAttention(s);
  const link = isSrt(s),
    cc = ccErrors(s);
  const statusText = disabled
    ? 'disabled'
    : s.status === 'reconnecting'
      ? `reconnecting (${s.reconnects || 0})`
      : signalLoss
        ? 'signal loss'
        : s.status;
  const cell = (label, value, warn, title = '') =>
    `<div class="metric${warn ? ' metric-warn' : ''}"${title ? ` title="${esc(title)}"` : ''}><span>${label}</span><strong style="${warn ? 'color:var(--red)' : ''}">${value}${warn ? '<b class="warn-mark" aria-hidden="true">!</b><span class="sr-only"> (above the limit)</span>' : ''}</strong></div>`;
  const ipCell = (label, value, limit) =>
    link && value == null ? cell(label, 'n/a', false, LINK_NA_TEXT) : cell(label, value != null ? value : '—', limit);
  const rec = s.recording,
    last = s.last_recording,
    trg = s.trigger;
  const service = s.thumbnail || {
    eligible: false,
    reason: 'Waiting for stream tables',
  };
  const previewUrl = thumbnailUrls.get(s.id);
  const thumb = disabled
    ? `<div class="stream-thumb no-thumb"><span class="thumb-glyph">Ⅱ</span><span>Monitoring disabled</span></div>`
    : service.eligible
      ? `<div class="stream-thumb live-thumb"><img data-thumb="${esc(s.id)}" alt="Live frame from ${esc(s.name)}"${previewUrl ? ` src="${esc(previewUrl)}" class="ready"` : ''}></div>`
      : `<div class="stream-thumb no-thumb"><span class="thumb-glyph">TS</span><span>${esc(service.reason || 'Preview available for single-program feeds')}</span></div>`;
  const recLine = rec
    ? `<div class="rec-line"><span class="rec-dot"></span>REC ${fmtSec(rec.elapsed_s).slice(0, 8)}${rec.duration_s ? ' / ' + fmtSec(rec.duration_s).slice(0, 8) : ' (until stopped)'} · ${fmtBytes(rec.bytes)}${rec.kind === 'trigger' ? ` · triggered by ${esc(rec.trigger_reason)}` : ''}${trg?.rearm ? ` · trigger stays armed (fired ${trg.fired}×, waits ${fmtNum(trg.cooldown_s, 0)} s after each capture)` : ''}${groupNote(rec.group)}
${rec.duration_s ? `<progress max="${rec.duration_s}" value="${rec.elapsed_s}"></progress>` : ''}</div>`
    : trg
      ? `<div class="rec-line armed"><span class="arm-dot"></span>ARMED: ${esc(triggerText(trg))}${trg.fired ? ` · fired ${trg.fired}×` : ''}${trg.last_error ? `<span class="err"> · ${esc(trg.last_error)}</span>` : ''}${groupNote(trg.group)}</div>`
      : last
        ? `<div class="rec-line muted">Last recording: ${esc(last.name)} · ${fmtBytes(last.bytes)} · ${esc(last.reason)}${last.trigger_reason ? ` · triggered by ${esc(last.trigger_reason)}` : ''}${last.analysis_id ? ` · <a href="#" data-analysis="${last.analysis_id}">analysis #${last.analysis_id}</a>` : ''}</div>`
        : '';
  if (disabled)
    return `<article class="stream-card disabled" data-id="${esc(s.id)}">
${thumb}<div class="stream-card-main"><div class="stream-title"><div><button class="stream-open" data-act="details"><strong>${esc(s.name)}</strong><span class="url">${esc(s.url)} · ${esc(s.interface || 'default NIC')}</span></button></div><span class="status">disabled</span></div>
<p class="muted-text">Monitoring is off: no alarms, metrics or captures for this input. History is kept.</p>
<div class="card-actions"><button data-act="enable" class="primary">Enable</button><button data-act="edit">Edit</button><button data-act="delete" title="Delete input">×</button></div></div></article>`;
  return `<article class="stream-card ${bad ? 'failed' : ''} ${attention ? 'attention' : ''}" data-id="${esc(s.id)}">
${thumb}<div class="stream-card-main"><div class="stream-title"><div><button class="stream-open" data-act="details"><strong>${esc(s.name)}</strong><span class="url">${esc(s.url)} · ${esc(s.interface || 'default NIC')}</span></button></div><span class="status" title="${esc(s.error || '')}">${esc(statusText)}</span></div>
${s.error && s.status !== 'running' ? `<div class="rec-line"><span class="err">${esc(s.error)}</span></div>` : ''}${problemLines(s)}${activeAlarmChips(s)}
<div class="metrics">${cell('TS bitrate', fmtRate(m.bitrate_bps || 0))}${cell('Lost pkts/s', fmtNum(m.mlr_pps ?? 0, 1), m.mlr_pps > 0)}${cell(cc.label, cc.value, cc.warn, cc.title)}</div>
<div class="metrics" style="margin-top:-14px">${ipCell('MDI DF', n.df_ms != null ? fmtNum(n.df_ms, 1) + ' ms' : null, n.df_ms > netLimit('df_ms', s))}${ipCell('PCR jitter', n.pcr_oj_ms != null ? fmtNum(n.pcr_oj_ms, 2) + ' ms' : null, n.pcr_oj_ms > netLimit('pcr_oj_ms', s))}${ipCell('IAT jitter', n.iat_jitter_ms != null ? fmtNum(n.iat_jitter_ms, 2) + ' ms' : null, false)}</div>
${srtChip(s)}${recLine}<div class="card-actions"><button data-act="details">Details</button><button data-act="graph">Graph</button>${rec ? (rec.group ? `<button data-act="stop-group" class="danger" title="Stop every stream of the group &quot;${esc(rec.group.name || rec.group.id)}&quot;">■ Stop group (${rec.group.size})</button>` : '<button data-act="stop" class="danger">■ Stop recording</button>') : '<button data-act="capture">Capture…</button>'}${trg ? (rec ? `<button data-act="${trg.group ? 'stop-disarm-group' : 'stop-disarm'}" class="danger" title="Stop this recording and disarm the trigger: no further captures">■ Stop &amp; disarm${trg.group ? ' group' : ''}</button>` : trg.group ? `<button data-act="disarm-group" title="Disarm the trigger on every stream of the group">Disarm group (${trg.group.size})</button>` : '<button data-act="disarm">Disarm</button>') : ''}<button data-act="edit">Edit</button><button data-act="disable" title="Stop monitoring this input but keep its settings">Disable</button><button data-act="delete" title="Delete input">×</button></div></div></article>`;
}
const fmtDur = (s) =>
  s >= 120 ? `${+(s / 60).toFixed(1)} min` : `${+(+s).toFixed(1)} s`;
function triggerText(t) {
  const parts = [];
  if (t.scte35)
    parts.push(
      t.scte35_commands?.length
        ? `SCTE-35 ${t.scte35_commands.join('/')}`
        : 'any SCTE-35',
    );
  if (t.packet_loss) parts.push('packet loss');
  if (t.alarm)
    parts.push(
      `alarm up to P${t.alarm_priority}${t.alarm_codes?.length ? ' ' + t.alarm_codes.join('/') : ''}`,
    );
  return `${parts.join(' or ')} → ${fmtDur(t.pre_s)} before + ${fmtDur(t.post_s)} after${t.rearm ? ', re-arms' : ''}`;
}
function renderStatus() {
  const running = state.streams.filter(
    (s) => s.status === 'running' && !hasSignalLoss(s),
  ).length;
  const degraded = state.streams.filter(isDegraded).length;
  const attentionCount = state.streams.filter(isAttention).length;
  const monitoringOnly = attentionCount - degraded;
  const recording = state.streams.filter((s) => s.recording).length;
  const armed = state.streams.filter((s) => s.trigger).length;
  const bitrate = state.streams.reduce(
    (sum, s) => sum + (s.metrics?.bitrate_bps || 0),
    0,
  );
  // /api/status?lite=1 sends the count (metrics.pid_active) instead of the per-PID packet map.
  const activePids = state.streams.reduce(
    (sum, s) =>
      sum +
      (s.metrics?.pid_active ??
        Object.values(s.metrics?.pid_packets || {}).filter((packets) => packets > 0).length),
    0,
  );
  const disabled = state.streams.filter((s) => s.status === 'disabled').length;
  $('#summary').textContent =
    `${running} live · ${state.streams.filter((s) => s.thumbnail?.eligible).length} single-program previews`;
  $('#fleet-running').textContent = `${running} / ${state.streams.length}`;
  $('#fleet-total').textContent = `${disabled} disabled`;
  $('#fleet-degraded').textContent = degraded;
  $('#fleet-degraded-note').textContent = monitoringOnly
    ? `signal, loss or P1 alarms · ${monitoringOnly} more with monitoring problems`
    : 'signal, loss or P1 alarms';
  $('#fleet-recording').textContent = recording;
  $('#fleet-armed').textContent = `${armed} triggers armed`;
  $('#fleet-bitrate').textContent = fmtRate(bitrate);
  $('#fleet-pids').textContent = `${activePids} active PID/input pairs`;
  $('#filter-all-count').textContent = state.streams.length;
  $('#filter-attention-count').textContent = attentionCount;
  $('#filter-disabled-count').textContent = disabled;
  $('#overview-updated').textContent = STATUS.okAt
    ? `Updated ${fmtClock(new Date(STATUS.okAt))}`
    : '';
  const query = $('#stream-search').value.trim().toLowerCase();
  const visible = state.streams
    .filter((s) => {
      const matches = `${s.name} ${s.id} ${s.url}`
        .toLowerCase()
        .includes(query);
      return (
        matches &&
        (state.streamFilter === 'all' ||
          (state.streamFilter === 'attention' && isAttention(s)) ||
          (state.streamFilter === 'disabled' && s.status === 'disabled'))
      );
    })
    .sort((a, b) =>
      state.streamSort === 'name'
        ? a.name.localeCompare(b.name)
        : state.streamSort === 'bitrate'
          ? (b.metrics?.bitrate_bps || 0) - (a.metrics?.bitrate_bps || 0)
          : attentionRank(b) - attentionRank(a) ||
            a.name.localeCompare(b.name),
    );
  $('#streams').innerHTML =
    visible.map(streamCard).join('') ||
    `<div class="fleet-empty"><span>∅</span><strong>${state.streams.length ? 'No feeds match these filters' : 'No inputs configured'}</strong><p>${state.streams.length ? 'Change the search or status filter.' : 'Use + Add input to start monitoring.'}</p></div>`;
  renderGroupStrip();
  $$('#streams .stream-card').forEach(
    (card) =>
      (card.onclick = (event) => {
        if (!event.target.closest('button, a, input, select'))
          openStreamDetails(card.dataset.id);
      }),
  );
  const sel = $('#graph-stream'),
    current = sel.value;
  sel.innerHTML = state.streams
    .map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`)
    .join('');
  if (current) sel.value = current;
  $$('.stream-card button').forEach(
    (b) =>
      (b.onclick = () =>
        cardAction(b.closest('.stream-card').dataset.id, b.dataset.act)),
  );
  $$('.stream-card [data-analysis]').forEach(
    (a) =>
      (a.onclick = async (e) => {
        e.preventDefault();
        show('analysis');
        await loadAnalyses();
      }),
  );
  renderNetTable();
}
async function refreshThumbnails() {
  if (document.hidden || !$('#overview').classList.contains('active')) return;
  // Least recently tried first, so every card gets its turn (a fixed list order starved all but the first THUMBNAIL_SLOTS inputs).
  const now = Date.now(),
    due = state.streams
      .filter(
        (s) =>
          s.thumbnail?.eligible &&
          s.status !== 'disabled' &&
          !thumbnailBusy.has(s.id) &&
          now - (thumbnailTried.get(s.id) || 0) >= THUMBNAIL_REFRESH_MS,
      )
      .sort(
        (a, b) =>
          (thumbnailTried.get(a.id) || 0) - (thumbnailTried.get(b.id) || 0),
      );
  for (const s of due) {
    // At most THUMBNAIL_SLOTS previews in flight, each with a deadline, so they never take every browser connection to the server and
    // starve /api/status (cycle 23 U2).
    if (thumbnailBusy.size >= THUMBNAIL_SLOTS) break;
    thumbnailBusy.add(s.id);
    thumbnailTried.set(s.id, now);
    const ctrl = new AbortController(),
      timer = setTimeout(() => ctrl.abort(), 15000);
    fetch(`/api/streams/${encodeURIComponent(s.id)}/thumbnail`, {
      cache: 'no-store',
      signal: ctrl.signal,
    })
      .then(async (response) => {
        if (response.status === 202) return;
        if (
          !response.ok ||
          !response.headers.get('content-type')?.startsWith('image/')
        )
          return;
        const url = URL.createObjectURL(await response.blob()),
          decoded = new Image();
        decoded.src = url;
        try {
          await decoded.decode();
        } catch {
          URL.revokeObjectURL(url);
          return;
        }
        const previous = thumbnailUrls.get(s.id);
        thumbnailUrls.set(s.id, url);
        $$(`[data-thumb="${CSS.escape(s.id)}"]`).forEach((img) => {
          img.src = url;
          img.classList.add('ready');
        });
        if (previous) URL.revokeObjectURL(previous);
      })
      .catch(() => {})
      .finally(() => {
        clearTimeout(timer);
        thumbnailBusy.delete(s.id);
      });
  }
}
async function openStreamDetails(id) {
  // The Overview refresh is lite (no per-PID maps): Details reads the full /api/status first, and says so when it could not (U2, P5).
  let fresh = true;
  try {
    applyStatus(await api('/api/status'));
  } catch (e) {
    fresh = false;
  }
  const s = state.streams.find((item) => item.id === id);
  if (!s) return;
  const m = s.metrics || {},
    names = s.pid_names || {},
    scte = new Set(s.scte35_pids || []);
  const [alarmRows, stats] = await Promise.all([
    api(
      `/api/alarms/list?stream_id=${encodeURIComponent(id)}&minutes=15&limit=50`,
    ).catch(() => []),
    s.status === 'disabled'
      ? null
      : api(
          `/api/streams/${encodeURIComponent(id)}/pidstats?seconds=900`,
        ).catch(() => null),
  ]);
  const span = stats?.samples
    ? `last ${stats.span_s >= 120 ? Math.round(stats.span_s / 60) + ' min' : Math.round(stats.span_s) + ' s'} · ${stats.samples} one-second samples`
    : '';
  const rateRow = (label, sub, r, extra = '') =>
    `<tr><td class="mono">${label}</td><td>${sub}</td><td class="num">${fmtRate(r.now)}</td><td class="num">${fmtRate(r.min)}</td><td class="num"><b>${fmtRate(r.avg)}</b></td><td class="num">${fmtRate(r.max)}</td><td class="num">${extra}</td></tr>`;
  const pidTable = !stats?.samples
    ? '<p class="muted-text">Waiting for transport packets.</p>'
    : `<div class="table-wrap detail-rates"><table><thead><tr><th>PID</th><th>Content</th><th class="num">Now</th><th class="num">Min</th><th class="num">Avg</th><th class="num">Max</th><th class="num">SCTE-35 packets</th></tr></thead><tbody>
${rateRow('TS', '<b>Transport stream total</b>', stats.ts)}
${stats.pids.map((r) => rateRow(`${r.pid} · ${hex(r.pid)}`, esc(names[r.pid] || 'not in PSI'), r, scte.has(r.pid) ? Number(m.pid_packets?.[r.pid] || 0).toLocaleString() : '')).join('')}
${[...scte]
  .filter((pid) => !stats.pids.some((r) => r.pid === pid))
  .map((pid) =>
    rateRow(
      `${pid} · ${hex(pid)}`,
      esc(names[pid] || 'SCTE-35'),
      { now: 0, min: 0, avg: 0, max: 0 },
      Number(m.pid_packets?.[pid] || 0).toLocaleString(),
    ),
  )
  .join('')}</tbody></table></div>`;
  const t = s.thumbnail || {
    eligible: false,
    reason: 'Waiting for stream tables',
  };
  const previewUrl = thumbnailUrls.get(id);
  const image = t.eligible
    ? `<div class="detail-image"><img data-thumb="${esc(id)}" alt="Live preview from ${esc(s.name)}"${previewUrl ? ` src="${esc(previewUrl)}" class="ready"` : ''}></div>`
    : `<div class="detail-no-image">${esc(t.reason || 'Live preview available for single-program, single-video feeds.')}</div>`;
  $('#stream-detail-body').innerHTML =
    `<div class="detail-head"><div><p class="eyebrow">INPUT DETAIL · ${esc(id)}</p><h2>${esc(s.name)}</h2><p class="url">${esc(s.url)} · ${esc(s.interface || 'default NIC')}</p></div><button id="detail-close" class="icon" aria-label="Close">×</button></div>
<div class="detail-content">${image}<div class="detail-health"><span class="detail-status ${isDegraded(s) ? 'bad' : isAttention(s) ? 'warn' : s.status === 'disabled' ? 'off' : 'good'}">${esc(hasSignalLoss(s) ? 'signal loss' : s.status)}</span>${s.error ? `<p class="detail-error">${esc(s.error)}</p>` : ''}${fresh ? '' : `<p class="detail-error">Could not refresh this input: showing the state from ${esc(fmtClock(new Date(STATUS.okAt || Date.now())))}.</p>`}
<div class="detail-reasons">${problemLines(s)}</div>
<div class="kpis">${detailKpis(s)
      .map(
        ([k, v, title]) =>
          `<div class="kpi"${title ? ` title="${esc(title)}"` : ''}><span>${k}</span><strong>${esc(v)}</strong></div>`,
      )
      .join('')}</div>
<h3>Active alarms now</h3>${activeAlarmTable(s)}
<h3>Bitrate per PID${span ? ` · ${span}` : ''}</h3>${pidTable}
<h3>Recent alarms · 15 min</h3><div class="detail-alarms">${
      alarmRows
        .slice(0, 8)
        .map(
          (a) =>
            `<div><span class="priority p${a.priority}">P${a.priority}</span><span class="mono">${fmtTime(a.ts)}</span><b>${esc(a.code)}${a.pid != null ? ` · PID ${a.pid} (${hex(a.pid)})` : ''}</b><span>${esc(a.message)}</span></div>`,
        )
        .join('') ||
      '<p class="muted-text">No alarms in the last 15 minutes.</p>'
    }</div>
<div class="detail-actions"><button data-detail-action="graph">Open bitrate graph</button>${isSrt(s) && s.status !== 'disabled' ? `<button data-detail-action="srt">${linkName(s)} link statistics</button>` : ''}<button data-detail-action="edit">Edit input</button>${s.status === 'disabled' ? '<button data-detail-action="enable" class="primary">Enable</button>' : `${s.recording?.group ? `<button data-detail-action="stop-group">■ Stop group (${s.recording.group.size})</button><button data-detail-action="stop">Stop only this stream</button>` : `<button data-detail-action="${s.recording ? 'stop' : 'capture'}">${s.recording ? '■ Stop recording' : 'Capture…'}</button>`}<button data-detail-action="disable">Disable</button>`}<button data-detail-action="history" class="danger-text">Delete history…</button></div></div></div>`;
  $('#stream-detail').showModal();
  $('#detail-close').onclick = () => $('#stream-detail').close();
  $$('#stream-detail [data-detail-action]').forEach(
    (button) =>
      (button.onclick = async () => {
        $('#stream-detail').close();
        if (button.dataset.detailAction === 'graph') {
          show('overview');
          $('#graph-stream').value = id;
          await loadGraph();
          $('#graph-band').scrollIntoView({ behavior: 'smooth' });
        } else await cardAction(id, button.dataset.detailAction);
      }),
  );
  if (t.eligible) refreshThumbnails();
}
function detailKpis(s) {
  const m = s.metrics || {},
    minutes = Math.round(STATUS.errorWindow / 60),
    windowed = (label, recent, total) =>
      recent == null
        ? [`${label} (since start)`, total || 0, `${label} since the receiver started`]
        : [`${label} · ${minutes} min`, recent, `${recent} in the last ${minutes} min · ${total || 0} since the receiver started`];
  return [
    ['TS bitrate', fmtRate(m.bitrate_bps || 0)],
    ['Lost TS/s', fmtNum(m.mlr_pps ?? 0, 1)],
    windowed('Continuity errors', s.cc_errors_15m, m.cc_errors),
    windowed('Sync errors', s.sync_errors_15m, m.sync_errors),
    ['PCR PID', m.pcr_pid ?? '—'],
    ['Reconnects', s.reconnects || 0],
  ];
}
function activeAlarmTable(s) {
  const list = s.active_alarms || [];
  if (!list.length)
    return `<p class="muted-text">${s.active_alarms ? 'No alarm condition is active (raised after 2 s, cleared after 10 s clean).' : 'Not reported by this server.'}</p>`;
  // the same compact rows as "Recent alarms" below (the detail column is narrow)
  return `<div class="detail-alarms">${list
    .map(
      (a) =>
        `<div><span class="priority p${a.priority}">P${a.priority}</span><span class="mono">since ${esc(fmtTime(a.since))}</span><b>${esc(a.code)}${a.pid != null ? ` · PID ${a.pid} (${hex(a.pid)})` : ''}</b><span>${esc(a.message || '')}${a.reports ? ` · ${a.reports} report(s)` : ''}</span></div>`,
    )
    .join('')}</div>`;
}
/* ------------------------------------------------------------ SRT link statistics */
const SRT = { id: null, timer: null, selected: new Map(), request: 0 };
const fmtDuration = (s) =>
  s == null
    ? '—'
    : s >= 3600
      ? `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`
      : s >= 60
        ? `${Math.floor(s / 60)} min ${Math.floor(s % 60)} s`
        : `${Math.round(s)} s`;
const fmtMs = (v) => (v == null ? '—' : `${fmtNum(v, v < 10 ? 2 : 1)} ms`);
async function openSrtStats(id) {
  SRT.id = id;
  $('#srt-title').innerHTML = '';
  $('#srt-body').innerHTML =
    '<p class="muted-text">Loading link statistics…</p>';
  if (!$('#srt-dialog').open) $('#srt-dialog').showModal();
  await renderSrt();
  clearInterval(SRT.timer);
  SRT.timer = setInterval(() => {
    if (!$('#srt-dialog').open) {
      clearInterval(SRT.timer);
      SRT.timer = null;
      return;
    }
    if (!document.hidden) renderSrt();
  }, 2000);
}
$('#srt-dialog').addEventListener('close', () => {
  clearInterval(SRT.timer);
  SRT.timer = null;
});
$('#srt-dialog').addEventListener('click', (event) => {
  if (event.target.closest('.srt-close')) $('#srt-dialog').close();
});
async function renderSrt() {
  if (historyDragging) return;
  const id = SRT.id,
    s = state.streams.find((x) => x.id === id),
    m = s?.metrics || {};
  let r;
  const window = selectedWindow('srt');
  if (!id || !window) return;
  const request = ++SRT.request;
  try {
    r = await api(`/api/streams/${encodeURIComponent(id)}/srt?${windowQuery(window)}`);
  } catch (e) {
    r = { available: false, reason: e.message };
  }
  if (!$('#srt-dialog').open || SRT.id !== id || request !== SRT.request) return;
  const kpi = (label, value, cls = '', title = '') =>
    `<div class="kpi ${cls}" title="${esc(title)}"><span>${label}</span><strong>${value}</strong></div>`;
  const proto = linkName(s);
  const own = `<div class="kpis">${kpi(`RTP loss after ${proto} (total)`, m.rtp_loss ?? 0, m.rtp_loss ? 'kpi-warn' : '', `Measured by StreamInsight from RTP sequence numbers inside the ${proto} payload: what ${proto} could not recover.`)}${kpi('Continuity errors', m.cc_errors ?? 0, m.cc_errors ? 'kpi-warn' : '')}${kpi('Reconnects (total)', s?.reconnects ?? 0)}${kpi('TS bitrate', fmtRate(m.bitrate_bps || 0))}</div>`;
  const mode = s?.link_mode === 'listener' ? 'listener' : 'caller';
  const crypto = s?.passphrase_set ? `AES${s.encryption_bits ? '-' + s.encryption_bits : ' (key length from sender)'}` : 'no encryption';
  const head = `<p class="eyebrow">${proto} LINK · ${esc(id)}</p><h2>${esc(s?.name || id)}</h2><p class="url">${esc(s?.url || '')} · ${mode} · ${crypto}${s?.srt_latency_ms && proto === 'SRT' ? ` · latency ${s.srt_latency_ms} ms configured` : ''}${proto === 'RIST' ? ` · main profile · buffer ${s?.rist_buffer_ms || 1000} ms${s?.rist_buffer_ms ? '' : ' (default)'}` : ''}</p>`;
  $('#srt-title').innerHTML = head;
  const scroll = $('#srt-dialog').scrollTop;
  if (!r.available) {
    $('#srt-body').innerHTML =
      `<div class="srt-verdict off"><b>LINK STATISTICS UNAVAILABLE</b><span>${esc(r.reason || '')}</span></div><h3>Measured by StreamInsight</h3>${own}`;
    $('#srt-dialog').scrollTop = scroll;
    return;
  }
  if (r.protocol === 'RIST') return renderRist(r, window, kpi, own, scroll);
  const a = r.last_60s,
    b = r.last_15m,
    c = r.connection,
    t = r.since_start,
    lat = r.latency,
    rtt = r.rtt_ms,
    link = r.link;
  const label = { good: 'HEALTHY', warn: 'CHECK', bad: 'PROBLEM' }[r.verdict];
  const headroom =
    link.bandwidth_mbps && link.rate_mbps
      ? link.bandwidth_mbps / link.rate_mbps
      : null;
  const totals = [
    ['Received (unique)', 'packetsUnique', 'Packets delivered to StreamInsight.'],
    [
      'Lost on the network',
      'packetsLost',
      'Gaps detected on arrival. Recovered by retransmission when it arrives within the latency window.',
    ],
    [
      'Retransmitted (received)',
      'packetsRetransmitted',
      'Retransmissions received: ARQ working.',
    ],
    [
      'Unrecovered (dropped)',
      'packetsDropped',
      'Dropped by the receiver because the retransmission did not arrive in time: visible errors downstream.',
    ],
    [
      'Belated',
      'packetsBelated',
      'Retransmissions that arrived after the packet was already released or dropped.',
    ],
  ];
  $('#srt-body').innerHTML =
    `<p class="history-coverage">${esc(coverageLabel(r.history, window))} · ${r.resolution_s} s buckets</p>
  <h3>Selected window</h3><div class="kpis">${kpi('Network loss', r.history.length ? fmtNum(r.window?.loss_percent ?? 0, 2) + ' %' : '—')}${kpi('Lost before ARQ', r.history.length ? r.window?.packetsLost ?? 0 : '—')}${kpi('Retransmitted', r.history.length ? r.window?.packetsRetransmitted ?? 0 : '—')}${kpi('Unrecovered', r.history.length ? r.window?.packetsDropped ?? 0 : '—')}${kpi('Belated', r.history.length ? r.window?.packetsBelated ?? 0 : '—')}${kpi('RTT min / avg / max', `${fmtMs(r.window?.rtt_ms?.min)} / ${fmtMs(r.window?.rtt_ms?.avg)} / ${fmtMs(r.window?.rtt_ms?.max)}`)}</div>
  <h3>Live link health · last 60 s / 15 min</h3><div class="srt-verdict ${r.verdict}"><b>${label}</b><span>${r.connected ? `Connected for ${fmtDuration(r.connected_s)}` : 'Not connected'} · receiver ${esc(r.tool)} · reconnects in 15 min: ${r.reconnects_15m}</span></div>
<ul class="srt-reasons">${r.reasons.map((x) => `<li class="${x.level}">${esc(x.text)}</li>`).join('') || '<li class="good">No unrecovered packets, network loss below 1% and latency above the recommendation.</li>'}</ul>
<h3>Delivery · what reaches the decoder</h3><div class="kpis">
${kpi('Unrecovered · 60 s', a.packetsDropped, a.packetsDropped ? 'kpi-bad' : '', 'Packets SRT could not recover in time.')}${kpi('Unrecovered · 15 min', b.packetsDropped, b.packetsDropped ? 'kpi-warn' : '')}${kpi('Unrecovered · connection', c.packetsDropped, c.packetsDropped ? 'kpi-warn' : '')}${kpi('Belated · 15 min', b.packetsBelated, b.packetsBelated ? 'kpi-warn' : '')}</div>
<h3>Network · before retransmission</h3><div class="kpis">
${kpi('Loss · 60 s', `${fmtNum(a.loss_percent, 2)} %`, a.loss_percent > 1 ? 'kpi-warn' : '', 'Share of packets missing on arrival. SRT recovers them if the latency allows.')}${kpi('Loss · 15 min', `${fmtNum(b.loss_percent, 2)} %`, b.loss_percent > 1 ? 'kpi-warn' : '')}${kpi('Retransmitted · 60 s', `${fmtNum(a.retransmit_percent, 2)} %`)}${kpi('RTT now', fmtMs(rtt.now))}${kpi('RTT min / avg / max · 15 min', `${fmtMs(rtt.min)} / ${fmtMs(rtt.avg)} / ${fmtMs(rtt.max)}`)}${kpi('Link capacity estimate', link.bandwidth_mbps != null ? `${fmtNum(link.bandwidth_mbps, 1)} Mb/s${headroom ? ` · ${fmtNum(headroom, 1)}× stream` : ''}` : '—', '', 'libsrt packet-pair estimate; noisy, use as a hint only.')}</div>
<h3>Latency · buffer</h3><div class="kpis">
${kpi('Configured here', lat.configured_ms ? `${lat.configured_ms} ms` : 'default (120 ms)')}${kpi('Effective (negotiated)', lat.negotiated_ms != null ? `${lat.negotiated_ms} ms` : '—', '', 'The higher of the sender and receiver settings.')}${kpi('Recommended', `${lat.recommended_ms} ms`, lat.negotiated_ms != null && lat.negotiated_ms < lat.recommended_ms ? 'kpi-warn' : '', `${lat.rtt_multiplier}× average RTT for ${fmtNum(lat.worst_minute_loss_percent, 2)}% worst-minute loss (Haivision guidance), never below the 120 ms SRT default.`)}${kpi('Receive buffer', fmtMs(link.buffer_ms))}${kpi('Received rate', link.rate_mbps != null ? `${fmtNum(link.rate_mbps, 2)} Mb/s` : '—')}</div>
<div class="graph-head"><h3>RTT and receive buffer · selected window</h3></div><canvas id="srt-rtt-chart" height="170"></canvas><div class="legend" id="srt-rtt-legend"></div>
<div class="graph-head"><h3>Average packets per second · selected window</h3></div><canvas id="srt-pkt-chart" height="170"></canvas><div class="legend" id="srt-pkt-legend"></div>
<h3>Counters</h3><div class="table-wrap"><table><thead><tr><th>Packets</th><th class="num">Last 60 s</th><th class="num">Last 15 min</th><th class="num">This connection</th><th class="num">Since service start</th><th>Meaning</th></tr></thead><tbody>
${totals.map(([name, key, text]) => `<tr><td><b>${name}</b></td>${[a, b, c, t].map((w) => `<td class="num">${Number(w[key] || 0).toLocaleString()}</td>`).join('')}<td class="wrap">${text}</td></tr>`).join('')}</tbody></table></div>
<h3>Measured by StreamInsight</h3>${own}
<p class="muted-text">How to read this: network loss is normal on the internet as long as SRT recovers it. Unrecovered packets mean retransmissions arrive too late: raise the latency towards the recommendation. High loss with no unrecovered packets means the link is degrading but still covered. Rising RTT or a receive buffer far below the latency points to congestion.</p>`;
  $('#srt-dialog').scrollTop = scroll;
  linkCharts(
    r,
    window,
    [
      ['rtt_ms', 'RTT', '#285ea8', 2],
      ['rtt_max_ms', 'RTT peak', '#7b4fb0'],
      ['buffer_ms', 'Receive buffer', '#167b5b'],
      ['latency_ms', 'Effective latency', '#c33d32', 1],
    ],
    [
      ['packetsLost', 'Lost (before ARQ)', '#c17a16', 2],
      ['packetsRetransmitted', 'Retransmitted', '#285ea8'],
      ['packetsDropped', 'Unrecovered', '#c33d32', 2],
      ['packetsBelated', 'Belated', '#7b4fb0'],
    ],
  );
}
function linkCharts(r, window, timing, packets) {
  const rows = r.history.filter((row) => row.connected !== false);
  const series = ([key, name, color, width = 1.5]) => ({
    name,
    color,
    width,
    points: rows
      .filter((row) => row[key] != null)
      .map((row) => [row.t, key.startsWith('packets') ? row[key] / Math.max(1, row.seconds || 1) : row[key]]),
  });
  const draw = (canvas, legend, lines, fmt) => {
    const render = () => {
      const selected = SRT.selected.get(canvas);
      $('#' + legend).innerHTML = `<button type="button" data-metric="all" class="${selected ? '' : 'active'}">All</button>` + lines.map(line => `<button type="button" data-metric="${esc(line.name)}" class="${selected === line.name ? 'active' : ''}" aria-pressed="${selected === line.name}"><i${swatch(line.color)}></i>${esc(line.name)}</button>`).join('');
      const visible = selected ? lines.filter(line => line.name === selected) : lines;
      drawLines($('#' + canvas), visible, fmt, false, {...window, fitY: true, gap: r.resolution_s * 3}, (since, until) => applyWindow('srt', since, until));
      $$('#' + legend + ' button').forEach(button => button.onclick = () => {
        SRT.selected.set(canvas, button.dataset.metric === 'all' ? null : button.dataset.metric);
        render();
      });
    };
    render();
  };
  draw('srt-rtt-chart', 'srt-rtt-legend', timing.map(series), (v) => fmtNum(v, 1) + ' ms');
  draw('srt-pkt-chart', 'srt-pkt-legend', packets.map(series), (v) => fmtNum(v, 0));
}
function renderRist(r, window, kpi, own, scroll) {
  const a = r.last_60s,
    b = r.last_15m,
    c = r.connection,
    t = r.since_start,
    buf = r.buffer,
    rtt = r.rtt_ms,
    link = r.link;
  const label = { good: 'HEALTHY', warn: 'CHECK', bad: 'PROBLEM' }[r.verdict];
  const totals = [
    ['Received', 'packetsUnique', 'Data packets received from the sender, including retransmissions.'],
    ['Missing on arrival', 'packetsLost', 'Gaps detected in the RTP sequence; the receiver asks for them again (NACK).'],
    ['Recovered by retransmission', 'packetsRetransmitted', 'Gaps filled in time by a retransmission: ARQ working.'],
    ['Unrecovered (lost)', 'packetsDropped', 'Holes released to the output because the retransmission did not arrive within the buffer: visible errors downstream.'],
    ['Arrived too late', 'packetsBelated', 'Packets that arrived after their output time and were discarded.'],
    ['Buffer full', 'packetsFull', 'Packets discarded because the receive buffer was full.'],
    ['Duplicates', 'duplicates', 'Packets received more than once (normal with retransmissions or duplicate paths).'],
    ['Reordered', 'reordered', 'Packets that arrived out of order on the network.'],
    ['Retransmission requests', 'retries', 'NACK requests sent to the sender.'],
  ];
  const nacks = ['1', '2', '3', '4', '5+'].map((n, i) => kpi(`Recovered after ${n} NACK${n === '1' ? '' : 's'} \u00b7 15 min`, b[`nack${i + 1}`] ?? 0, i >= 3 && b[`nack${i + 1}`] ? 'kpi-warn' : '')).join('');
  $('#srt-body').innerHTML =
    `<p class="history-coverage">${esc(coverageLabel(r.history, window))} \u00b7 ${r.resolution_s} s buckets</p>
  <h3>Selected window</h3><div class="kpis">${kpi('Network loss', r.history.length ? fmtNum(r.window?.loss_percent ?? 0, 2) + ' %' : '\u2014')}${kpi('Missing on arrival', r.history.length ? r.window?.packetsLost ?? 0 : '\u2014')}${kpi('Recovered', r.history.length ? r.window?.packetsRetransmitted ?? 0 : '\u2014')}${kpi('Unrecovered', r.history.length ? r.window?.packetsDropped ?? 0 : '\u2014')}${kpi('Too late', r.history.length ? r.window?.packetsBelated ?? 0 : '\u2014')}${kpi('RTT min / avg / max', `${fmtMs(r.window?.rtt_ms?.min)} / ${fmtMs(r.window?.rtt_ms?.avg)} / ${fmtMs(r.window?.rtt_ms?.max)}`)}</div>
  <h3>Live link health \u00b7 last 60 s / 15 min</h3><div class="srt-verdict ${r.verdict}"><b>${label}</b><span>${r.connected ? `Connected for ${fmtDuration(r.connected_s)}` : 'Not connected'} \u00b7 receiver ${esc(r.tool)} (main profile) \u00b7 reconnects in 15 min: ${r.reconnects_15m}</span></div>
<ul class="srt-reasons">${r.reasons.map((x) => `<li class="${x.level}">${esc(x.text)}</li>`).join('') || '<li class="good">No unrecovered packets, network loss below 1% and enough buffer for the observed recovery rounds.</li>'}</ul>
<h3>Delivery \u00b7 what reaches the decoder</h3><div class="kpis">
${kpi('Unrecovered \u00b7 60 s', a.packetsDropped, a.packetsDropped ? 'kpi-bad' : '', 'Packets RIST could not recover in time.')}${kpi('Unrecovered \u00b7 15 min', b.packetsDropped, b.packetsDropped ? 'kpi-warn' : '')}${kpi('Unrecovered \u00b7 connection', c.packetsDropped, c.packetsDropped ? 'kpi-warn' : '')}${kpi('Too late \u00b7 15 min', b.packetsBelated, b.packetsBelated ? 'kpi-warn' : '')}${kpi('Link quality now', link.quality != null ? `${fmtNum(link.quality, 2)} %` : '\u2014', link.quality != null && link.quality < 100 ? 'kpi-warn' : '', 'librist quality: received \u00f7 (received + missing) in the last interval.')}</div>
<h3>Network \u00b7 before retransmission</h3><div class="kpis">
${kpi('Loss \u00b7 60 s', `${fmtNum(a.loss_percent, 2)} %`, a.loss_percent > 1 ? 'kpi-warn' : '', 'Share of packets missing on arrival. RIST recovers them if the buffer allows.')}${kpi('Loss \u00b7 15 min', `${fmtNum(b.loss_percent, 2)} %`, b.loss_percent > 1 ? 'kpi-warn' : '')}${kpi('Recovered \u00b7 60 s', `${fmtNum(a.retransmit_percent, 2)} %`)}${kpi('RTT now', fmtMs(rtt.now))}${kpi('RTT min / avg / max \u00b7 15 min', `${fmtMs(rtt.min)} / ${fmtMs(rtt.avg)} / ${fmtMs(rtt.max)}`)}${kpi('Active paths', link.peers ?? '\u2014', '', 'Live RIST peers for this flow (more than one with bonding or redundant paths).')}</div>
<h3>Buffer \u00b7 recovery headroom</h3><div class="kpis">
${kpi('Buffer', `${buf.effective_ms} ms${buf.configured_ms ? '' : ' (default)'}`)}${kpi('Time in buffer (avg)', fmtMs(link.buffer_ms), '', 'Average time packets spent in the receive buffer during the last interval.')}${kpi('Recovery rounds that fit', buf.recovery_rounds, buf.deepest_nacks_15m && buf.deepest_nacks_15m >= buf.recovery_rounds - 1 ? 'kpi-warn' : '', `Buffer \u00f7 max(peak RTT, librist rtt-min 50 ms) = ${buf.effective_ms} \u00f7 ${fmtNum(buf.round_ms, 0)} ms.`)}${kpi('Deepest recovery \u00b7 15 min', buf.deepest_nacks_15m ? `${buf.deepest_nacks_15m}${buf.deepest_nacks_15m === 5 ? '+' : ''} NACK round(s)` : 'none needed')}${kpi('Received rate', link.rate_mbps != null ? `${fmtNum(link.rate_mbps, 2)} Mb/s` : '\u2014')}</div>
<div class="kpis">${nacks}</div>
<div class="graph-head"><h3>RTT and time in buffer \u00b7 selected window</h3></div><canvas id="srt-rtt-chart" height="170"></canvas><div class="legend" id="srt-rtt-legend"></div>
<div class="graph-head"><h3>Average packets per second \u00b7 selected window</h3></div><canvas id="srt-pkt-chart" height="170"></canvas><div class="legend" id="srt-pkt-legend"></div>
<h3>Counters</h3><div class="table-wrap"><table><thead><tr><th>Packets</th><th class="num">Last 60 s</th><th class="num">Last 15 min</th><th class="num">This connection</th><th class="num">Since service start</th><th>Meaning</th></tr></thead><tbody>
${totals.map(([name, key, text]) => `<tr><td><b>${name}</b></td>${[a, b, c, t].map((w) => `<td class="num">${Number(w[key] || 0).toLocaleString()}</td>`).join('')}<td class="wrap">${text}</td></tr>`).join('')}</tbody></table></div>
<h3>Measured by StreamInsight</h3>${own}
<p class="muted-text">How to read this: network loss is normal as long as RIST recovers it. Unrecovered packets mean retransmissions did not arrive within the buffer: increase the RIST buffer (both ends) or fix the path. Recoveries needing many NACK rounds, or rising RTT, mean the headroom is shrinking before errors become visible.</p>`;
  $('#srt-dialog').scrollTop = scroll;
  linkCharts(
    r,
    window,
    [
      ['rtt_ms', 'RTT', '#285ea8', 2],
      ['rtt_max_ms', 'RTT peak', '#7b4fb0'],
      ['buffer_ms', 'Time in buffer', '#167b5b'],
      ['latency_ms', 'Buffer setting', '#c33d32', 1],
    ],
    [
      ['packetsLost', 'Missing (before ARQ)', '#c17a16', 2],
      ['packetsRetransmitted', 'Recovered', '#285ea8'],
      ['packetsDropped', 'Unrecovered', '#c33d32', 2],
      ['packetsBelated', 'Too late', '#7b4fb0'],
    ],
  );
}
function renderNetTable() {
  const s = state.streams.find((x) => x.id === $('#graph-stream').value),
    m = s?.metrics || {},
    n = m.network || {},
    link = isSrt(s);
  const limits = Object.fromEntries(
    Object.entries(NET_LIMITS).map(([k, meta]) => [k, [netLimit(k, s), ...meta.slice(1)]]),
  );
  const value = (k) => (k in m ? m[k] : n[k]);
  $('#net-table').innerHTML = !s
    ? '<tr><td colspan="5">Select an input.</td></tr>'
    : (link
        ? `<tr class="net-na"><td colspan="5" class="wrap"><b>${linkName(s)} input.</b> ${esc(LINK_NA_TEXT)}</td></tr>`
        : '') +
      Object.entries(limits)
        .map(([k, [limit, name, unit, text]]) => {
          const v = value(k),
            over =
              v != null &&
              (k === 'pcr_drift_ppm' ? Math.abs(v) > limit : v > limit);
          return `<tr><td><b>${name}</b></td><td class="num">${v != null ? fmtNum(v, unit === 'ns' || unit === 'pkt/s' ? 1 : 3) + ' ' + unit : '—'}</td><td class="num">${k === 'mlr_pps' ? '0' : (k === 'pcr_drift_ppm' ? '±' : '') + limit + ' ' + unit}</td>
<td>${v == null ? pill('n/a', 'muted-pill') : over ? pill('BAD', 'bad') : pill('OK', 'ok')}</td><td class="wrap">${esc(text)}</td></tr>`;
        })
        .join('') +
      `<tr><td><b>RTP</b> <span class="muted-text">since receiver start</span></td><td class="num" colspan="2">lost ${m.rtp_loss ?? 0} · reordered ${m.rtp_reordered ?? 0} · duplicate ${m.rtp_duplicates ?? 0}</td><td>${m.rtp_loss || m.rtp_reordered ? pill('CHECK', 'warn') : pill('OK', 'ok')}</td><td class="wrap">Cumulative RTP sequence analysis. Reordering means multiple network paths or load-balanced links; duplicates mean redundant paths (e.g. SMPTE 2022-7) or a loop.</td></tr>
<tr><td><b>Arrival timestamps</b></td><td colspan="3">${esc(m.timestamp_source || '—')}</td><td class="wrap">Kernel (SO_TIMESTAMPNS) timestamps are taken when the NIC driver delivers the packet; application timestamps also include host scheduling delay.</td></tr>
<tr><td><b>Receive buffer</b></td><td class="num" colspan="2">${s.rcvbuf_bytes ? fmtBytes(s.rcvbuf_bytes) : '—'} · kernel drops ${s.socket_drops_total ?? 0}</td><td>${!s.rcvbuf_bytes ? pill('n/a', 'muted-pill') : s.socket_drops_total ? pill('DROPPING', 'bad') : s.rcvbuf_bytes < 4 << 20 ? pill('SMALL', 'warn') : pill('OK', 'ok')}</td><td class="wrap">Size of the UDP socket buffer this input actually received (the kernel caps it at <code>net.core.rmem_max</code>) and the datagrams the kernel dropped because it was full. Drops here are lost inside this server, not on the network: raise <code>net.core.rmem_max</code> or reduce host load.</td></tr>`;
}
async function cardAction(id, act) {
  try {
    if (act === 'details') {
      await openStreamDetails(id);
    }
    if (act === 'srt') {
      await openSrtStats(id);
    }
    if (act === 'history') {
      await openDatabaseDialog('stream', id);
    }
    if (act === 'graph') {
      $('#graph-stream').value = id;
      await loadGraph();
      $('#graph-band').scrollIntoView({ behavior: 'smooth' });
    }
    if (act === 'capture') {
      const s = state.streams.find((x) => x.id === id),
        form = $('#capture-form');
      form.dataset.id = id;
      for (const name of ['m_title', 'm_reference', 'm_description'])
        form.elements[name].value = '';
      captureGroupOpen(id);
      $('#capture-input').textContent = `${s?.name || id} · ${s?.url || ''}`;
      $('#capture-buffer').textContent = s?.capture_seconds ?? 60;
      const rolling = s?.capture_seconds ?? 60,
        pre = form.elements.t_pre;
      pre.max = rolling;
      pre.value = Math.min(30, rolling);
      const mib = (((s?.metrics?.bitrate_bps || 0) / 8) * rolling) / (1 << 20);
      $('#trigger-note').textContent =
        `This input keeps a rolling buffer of ${rolling} s (input setting "Rolling capture"), so "before" cannot be longer. It is held in server memory${mib ? `: about ${mib.toFixed(0)} MiB at the current bitrate` : ''}. The trigger arms immediately; the SCTE-35 check runs once per second.`;
      const known = [
        'PACKET_LOSS',
        'CC_ERROR',
        'NO_SIGNAL',
        'PCR_ACCURACY',
        'PCR_JITTER',
        'PCR_REPETITION_ERROR',
        'PTS_ERROR',
        'PAT_ERROR',
        'PMT_ERROR',
        'MDI_DELAY_FACTOR',
        'BITRATE',
        'TRANSPORT_ERROR',
      ];
      const codes = await api('/api/alarms/facets')
        .then((f) => f.codes.map((c) => c.code))
        .catch(() => []);
      $('#alarm-code-list').innerHTML = [...new Set([...known, ...codes])]
        .map((c) => `<option value="${esc(c)}">`)
        .join('');
      updateCaptureMode();
      $('#capture-dialog').showModal();
    }
    if (act === 'stop-group' || act === 'disarm-group' || act === 'stop-disarm-group') {
      const gid = streamGroupId(state.streams.find((x) => x.id === id));
      if (!gid) throw new Error('This stream is no longer part of a running group');
      await groupAction(act, gid);
    }
    if (act === 'disarm') {
      await api('/api/capture/trigger', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stream_id: id }),
      });
      toast('Trigger disarmed');
      await refresh();
      setTimeout(refresh, 1000); // a status request already in flight during the click returned the armed state
    }
    if (act === 'edit')
      await openStreamDialog(state.streams.find((x) => x.id === id));
    if (act === 'enable' || act === 'disable') {
      const s = state.streams.find((x) => x.id === id);
      if (
        act === 'disable' &&
        (s?.recording || s?.trigger) &&
        !confirm(
          `${s.name} has ${s.recording ? 'a recording running' : 'an armed trigger'}. Disabling stops it. Continue?`,
        )
      )
        return;
      await api(`/api/streams/${encodeURIComponent(id)}/enabled`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ enabled: act === 'enable' }),
      });
      toast(`${s?.name || id} ${act === 'enable' ? 'enabled' : 'disabled'}`);
      await refresh();
    }
    if (act === 'stop-disarm') {
      // disarm first: an armed re-arming trigger would otherwise start the next capture on the next alarm
      await api('/api/capture/trigger', {
        method: 'DELETE',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stream_id: id }),
      });
    }
    if (act === 'stop' || act === 'stop-disarm') {
      const r = await api('/api/capture/stop', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ stream_id: id }),
      });
      toast(
        `Recording saved: ${r.name} (${fmtBytes(r.bytes)})${r.analysis_id ? `; analysis #${r.analysis_id} started` : ''}${act === 'stop-disarm' ? '; trigger disarmed' : ''}`,
      );
      await refresh();
      await loadFiles();
      await loadAnalyses();
    }
    if (act === 'delete' && confirm('Delete this input?')) {
      await api('/api/streams/' + encodeURIComponent(id), { method: 'DELETE' });
      await refresh();
    }
  } catch (e) {
    toast(e.message);
  }
}
state.pidHidden = new Set();
const historyViews = {graph: {bounds: null, preset: 900}, srt: {bounds: null, preset: 900}};
let historyDragging = false;
function selectedWindow(prefix) {
  const view = historyViews[prefix], range = $('#' + prefix + '-range').value;
  if (range === 'custom') return view.bounds || view.last;
  const until = Date.now() / 1000, since = until - Number(range);
  view.last = {since, until};
  $('#' + prefix + '-from').value = zonedInput(since);
  $('#' + prefix + '-to').value = zonedInput(until);
  return view.last;
}
function applyWindow(prefix, since, until) {
  if (!Number.isFinite(since) || !Number.isFinite(until) || until <= since || until - since > 30 * 86400) {
    toast('Choose a valid time window of up to 30 days'); return;
  }
  historyViews[prefix].bounds = {since, until};
  $('#' + prefix + '-range').value = 'custom';
  $('#' + prefix + '-from').value = zonedInput(since);
  $('#' + prefix + '-to').value = zonedInput(until);
  prefix === 'graph' ? loadGraph() : renderSrt();
}
function windowQuery(window) { return new URLSearchParams({since: window.since, until: window.until}).toString(); }
function coverageLabel(rows, window) {
  const range = `${fmtTime(window.since)} → ${fmtTime(window.until)}`;
  return rows.length ? `${range} · recorded ${fmtTime(rows[0].t)} → ${fmtTime(rows[rows.length - 1].t)}` : `${range} · no recorded samples`;
}
for (const prefix of ['graph', 'srt']) {
  $('#' + prefix + '-apply').onclick = () => applyWindow(prefix, parseZonedInput($('#' + prefix + '-from').value), parseZonedInput($('#' + prefix + '-to').value));
  $('#' + prefix + '-range').onchange = () => {
    const range = $('#' + prefix + '-range').value;
    if (range === 'custom') historyViews[prefix].bounds = historyViews[prefix].last;
    else {historyViews[prefix].bounds = null; historyViews[prefix].preset = +range;}
    prefix === 'graph' ? loadGraph() : renderSrt();
  };
  $('#' + prefix + '-reset').onclick = () => {
    $('#' + prefix + '-range').value = historyViews[prefix].preset;
    historyViews[prefix].bounds = null;
    prefix === 'graph' ? loadGraph() : renderSrt();
  };
}
async function loadGraph() {
  if (historyDragging) return;
  const id = $('#graph-stream').value;
  if (!id) return;
  const window = selectedWindow('graph');
  if (!window) return;
  const query = windowQuery(window);
  const request = state.graphRequest = (state.graphRequest || 0) + 1;
  renderNetTable();
  try {
    const [rates, series] = await Promise.all([
      api(
        `/api/streams/${encodeURIComponent(id)}/bitrates?${query}`,
      ).catch((e) => ({ error: e.message, samples: [], names: {} })),
      api(`/api/streams/${encodeURIComponent(id)}/series?${query}`),
    ]);
    if (request !== state.graphRequest) return;
    state.rates = rates;
    state.graphWindow = window;
    state.series = series;
    $('#graph-label').textContent = rates.error
      ? rates.error
      : `${coverageLabel(rates.samples, window)} · ${rates.samples.length} samples · ${rates.resolution_s} s buckets` +
        (rates.stored_samples
          ? ` · ${rates.stored_samples} s before ${fmtClock(new Date(rates.samples[rates.stored_samples]?.t * 1000 || window.until * 1000))} from stored totals (input restarted; per-PID detail not kept at 1 s)`
          : '') +
        (rates.resolution_s > 1 ? ' · band = per-bucket min–max' : '');
    drawCharts();
  } catch (e) {
    toast(e.message);
  }
}
function drawCharts() {
  const r = state.rates;
  if (r) {
    const pids = [...new Set(r.samples.flatMap((s) => Object.keys(s.pids)))]
      .map(Number)
      .sort((a, b) => a - b);
    const smooth = (points) =>
      r.resolution_s > 1
        ? points
        : points.map((point, i) => [
            point[0],
            points
              .slice(Math.max(0, i - 4), i + 1)
              .reduce((sum, p) => sum + p[1], 0) / Math.min(i + 1, 5),
          ]);
    const withPids = r.samples.filter((s) => !s.stored || Object.keys(s.pids).length);
    const lines = [
      {
        key: 'ts',
        name: 'TS total',
        color: '#17202a',
        width: 2.5,
        // Unsmoothed so a short outage is not averaged away.
        points: r.samples.map((s) => [s.t, s.ts]),
        band: r.samples.some((s) => s.ts_min != null)
          ? r.samples.filter((s) => s.ts_min != null).map((s) => [s.t, s.ts_min, s.ts_max])
          : null,
      },
    ];
    pids.forEach((pid, i) =>
      lines.push({
        key: String(pid),
        name:
          pid < 0
            ? r.names[pid] || 'Other PIDs'
            : `PID ${pid} (${hex(pid)}) ${r.names[pid] || 'not in PSI'}`,
        color: pid < 0 ? '#9aa6ad' : COLORS[i % COLORS.length],
        width: 1.5,
        points: smooth(withPids.map((s) => [s.t, s.pids[pid] || 0])),
      }),
    );
    $('#pid-legend').innerHTML = lines
      .map((l) => {
        const last = l.points.length ? l.points[l.points.length - 1][1] : null;
        return `<label><input type="checkbox" data-line="${esc(l.key)}" ${state.pidHidden.has(l.key) ? '' : 'checked'}><i${swatch(l.color)}></i>${esc(l.name)} <span class="mono">${fmtRate(last)}</span></label>`;
      })
      .join('');
    $$('[data-line]').forEach(
      (cb) =>
        (cb.onchange = () => {
          cb.checked
            ? state.pidHidden.delete(cb.dataset.line)
            : state.pidHidden.add(cb.dataset.line);
          drawCharts();
        }),
    );
    drawLines(
      $('#bitrate-chart'),
      lines.filter((l) => !state.pidHidden.has(l.key)),
      fmtRate,
      $('#graph-log').checked,
      {...state.graphWindow, gap: r.resolution_s * 3},
      (since, until) => applyWindow('graph', since, until),
    );
  }
  const s = state.series,
    key = $('#net-metric').value;
  if (s) {
    const input = state.streams.find((x) => x.id === $('#graph-stream').value),
      meta = NET_LIMITS[key],
      limit = netLimit(key, input),
      points = s.rows
        .filter((row) => row[key] != null)
        .map((row) => [row.t, row[key]]);
    $('#net-label').textContent =
      !points.length && isSrt(input) && LINK_NA.has(key)
        ? LINK_NA_TEXT
        : `${points.length} points · ${s.bucket_s} s buckets${meta ? ` · limit ${key === 'pcr_drift_ppm' ? '±' : ''}${limit} ${meta[2]}${input && (key === 'df_ms' || key === 'pcr_oj_ms') ? ' (this input)' : ''}` : ''}${key === 'pcr_drift_ppm' ? ' · positive = stream clock slow' : ''}`;
    const lines = [{ name: key, color: '#285ea8', width: 2, points }];
    const limitLine = (value, name) => ({
      name,
      color: '#c33d32',
      width: 1,
      dash: [6, 4],
      points: points.length
        ? [
            [points[0][0], value],
            [points[points.length - 1][0], value],
          ]
        : [],
    });
    if (meta && limit) {
      lines.push(limitLine(limit, 'limit'));
      if (key === 'pcr_drift_ppm') lines.push(limitLine(-limit, '-limit'));
    }
    drawLines($('#net-chart'), lines, (v) => fmtNum(v, 2), false,
      {...state.graphWindow, gap: s.bucket_s * 3}, (since, until) => applyWindow('graph', since, until));
  }
}
function sizeCanvas(c) {
  // The height attribute is the CSS height; the backing store is scaled separately so redraws never compound it.
  const dpr = devicePixelRatio || 1,
    w = c.clientWidth,
    h = +(c.dataset.h ||= c.getAttribute('height'));
  c.style.height = h + 'px';
  if (w) {
    c.width = Math.round(w * dpr);
    c.height = Math.round(h * dpr);
  }
  return { w, h, dpr };
}
function bindHistoryPlot(c, onRange) {
  c.onpointerdown = event => {
    if (event.button !== 0 || !c._plot) return;
    const point = Math.max(c._plot.left, Math.min(event.clientX - c.getBoundingClientRect().left, c._plot.left + c._plot.width));
    c._drag = {start: point, image: c.getContext('2d').getImageData(0, 0, c.width, c.height)};
    historyDragging = true; c.setPointerCapture(event.pointerId);
  };
  c.onpointermove = event => {
    const plot = c._plot; if (!plot) return;
    const point = Math.max(plot.left, Math.min(event.clientX - c.getBoundingClientRect().left, plot.left + plot.width));
    const stamp = plot.since + (point - plot.left) / plot.width * (plot.until - plot.since);
    c.title = fmtTime(stamp);
    if (c._drag) {
      const context = c.getContext('2d'); context.putImageData(c._drag.image, 0, 0);
      context.fillStyle = tc('#285ea8') + '33';
      context.fillRect(Math.min(point, c._drag.start), 10, Math.abs(point - c._drag.start), +c.dataset.h - 32);
    }
  };
  c.onpointerup = event => {
    const drag = c._drag, plot = c._plot; c._drag = null; historyDragging = false;
    if (!drag || !plot) return;
    c.getContext('2d').putImageData(drag.image, 0, 0);
    const point = Math.max(plot.left, Math.min(event.clientX - c.getBoundingClientRect().left, plot.left + plot.width));
    if (Math.abs(point - drag.start) < 8) return;
    const stamp = x => plot.since + (x - plot.left) / plot.width * (plot.until - plot.since);
    onRange(stamp(Math.min(point, drag.start)), stamp(Math.max(point, drag.start)));
  };
  c.onpointercancel = () => {if (c._drag) c.getContext('2d').putImageData(c._drag.image, 0, 0); c._drag = null; historyDragging = false;};
}
function drawLines(c, lines, fmtY, log = false, bounds = null, onRange = null) {
  if (bounds) lines = lines.map(line => ({...line, points: line.points.filter(point => point[0] >= bounds.since && point[0] <= bounds.until),
    band: line.band?.filter(point => point[0] >= bounds.since && point[0] <= bounds.until)}));
  if (log) {
    const lg = (v) => Math.log10(Math.max(v, 1));
    lines = lines.map((l) => ({
      ...l,
      points: l.points.map(([t, v]) => [t, lg(v)]),
      band: l.band?.map(([t, lo, hi]) => [t, lg(lo), lg(hi)]),
    }));
    const raw = fmtY;
    fmtY = (v) => raw(10 ** v);
  }
  const { w, h, dpr } = sizeCanvas(c);
  if (!w) return;
  const x = c.getContext('2d');
  x.scale(dpr, dpr);
  x.clearRect(0, 0, w, h);
  x.font = '11px monospace';
  const all = lines.flatMap((l) => [...l.points, ...(l.band || []).map(([t, , hi]) => [t, hi])]);
  if (!all.length && !bounds) {
    x.fillStyle = chartAxis();
    x.fillText('No samples for this range yet', 12, 30);
    return;
  }
  // Loops, not Math.min(...all): spreading hundreds of thousands of points overflows the call stack.
  let t0 = Infinity,
    t1 = -Infinity,
    max = 1e-9,
    min = bounds?.fitY ? Infinity : 0;
  for (const [t, v] of all) {
    if (t < t0) t0 = t;
    if (t > t1) t1 = t;
    if (v > max) max = v;
    if (v < min) min = v;
  }
  if (bounds) {t0 = bounds.since; t1 = bounds.until;}
  if (!Number.isFinite(min)) min = 0;
  t1 = Math.max(t1, t0 + 1);
  if (bounds?.fitY) {
    const padding = Math.max((max - min) * .08, Math.abs(max) * .01, .01);
    min = Math.max(0, min - padding); max += padding;
  } else max *= 1.08;
  const L = 82,
    B = 22,
    px = (t) => L + ((w - L - 8) * (t - t0)) / (t1 - t0),
    py = (v) => 10 + (h - 10 - B) * (1 - (v - min) / (max - min));
  x.strokeStyle = chartGrid();
  x.fillStyle = chartAxis();
  for (let i = 0; i <= 4; i++) {
    const v = min + ((max - min) * i) / 4,
      y = py(v);
    x.beginPath();
    x.moveTo(L, y);
    x.lineTo(w, y);
    x.stroke();
    x.fillText(fmtY(v), 2, y + 4);
  }
  for (let i = 0; i <= 4; i++) {
    const t = t0 + ((t1 - t0) * i) / 4;
    x.fillText(
      fmtClock(new Date(t * 1000), false, t1 - t0 >= 86400 ? {month: 'short', day: 'numeric', second: undefined} : {}) + (i ? '' : ' ' + zoneAbbr(t)),
      Math.min(px(t) - 25, w - 70),
      h - 5,
    );
  }
  lines.forEach((l) => {
    if (!l.band?.length) return;
    x.fillStyle = tc(l.color) + '2e';
    let run = [];
    const flush = () => {
      if (run.length > 1) {
        x.beginPath();
        run.forEach(([t, , hi], i) => (i ? x.lineTo(px(t), py(hi)) : x.moveTo(px(t), py(hi))));
        [...run].reverse().forEach(([t, lo]) => x.lineTo(px(t), py(lo)));
        x.closePath();
        x.fill();
      } else if (run.length === 1) x.fillRect(px(run[0][0]) - 1, py(run[0][2]), 2, py(run[0][1]) - py(run[0][2]));
      run = [];
    };
    l.band.forEach((p, i) => {
      if (i && bounds?.gap && p[0] - l.band[i - 1][0] > bounds.gap) flush();
      run.push(p);
    });
    flush();
  });
  lines.forEach((l) => {
    x.strokeStyle = tc(l.color);
    x.lineWidth = l.width;
    x.setLineDash(l.dash || []);
    x.beginPath();
    l.points.forEach((p, i) =>
      i && (!bounds?.gap || p[0] - l.points[i - 1][0] <= bounds.gap) ? x.lineTo(px(p[0]), py(p[1])) : x.moveTo(px(p[0]), py(p[1])),
    );
    x.stroke();
  });
  x.setLineDash([]);
  if (!all.length) {x.fillStyle = chartAxis(); x.fillText('No recorded samples in this window', L + 10, 30);}
  c._plot = {left: L, width: w - L - 8, since: t0, until: t1};
  c.dataset.since = t0; c.dataset.until = t1; c.dataset.yMin = min; c.dataset.yMax = max;
  if (onRange) bindHistoryPlot(c, onRange);
}
$('#graph-log').onchange = drawCharts;
$('#net-metric').onchange = drawCharts;

/* ------------------------------------------------------------ alarms */
const AF = {
  zoomStack: [],
  hidden: new Set(),
  hiddenLanes: new Set(),
  inputs: new Set(),
  inputCounts: new Map(),
  timer: null,
  sel: { priorities: new Set(), codes: new Set() },
  codes: [],
  pid: '',
};
const PRIORITY_COLORS = { 1: '#c33d32', 2: '#c17a16', 3: '#285ea8' };
// Colour-blind-safe and distinct from the P1/P2/P3 red, amber and blue.
const INPUT_COLORS = [
  '#009e73',
  '#cc79a7',
  '#56b4e9',
  '#7b4fb0',
  '#157b91',
  '#8a6d3b',
  '#5f7d2a',
  '#a0447a',
  '#e69f00',
  '#3d6b8a',
  '#4f9a8c',
  '#6b6b6b',
];
function inputOrder() {
  const ids = state.streams.map((s) => s.id);
  for (const id of [...AF.inputCounts.keys(), ...AF.inputs])
    if (!ids.includes(id)) ids.push(id);
  return ids;
}
const inputColor = (id) =>
  INPUT_COLORS[Math.max(0, inputOrder().indexOf(id)) % INPUT_COLORS.length];
const inputName = (id) => state.streams.find((s) => s.id === id)?.name || id;
const inputLabel = (id) =>
  inputName(id) === id ? id : `${inputName(id)} (${id})`;
// Cycle 23 U8: the input name with the id in the tooltip; an id no longer configured (once the input list is known) is marked deleted.
const inputKnown = (id) => !state.streams.length || state.streams.some((s) => s.id === id);
const inputCell = (id, label = inputName(id)) =>
  `<span class="input-tag" title="${esc(`Input id: ${id}${inputKnown(id) ? '' : ' (no longer configured)'}`)}"><i${swatch(inputColor(id))}></i>${esc(label)}${inputKnown(id) ? '' : ' <small class="muted-text">(deleted)</small>'}</span>`;
const comparing = () => AF.inputs.size >= 2;
const selectedInputs = () => inputOrder().filter((id) => AF.inputs.has(id));
const PRIORITY_NAMES = {
  1: 'P1 · service-affecting',
  2: 'P2 · transport / timing',
  3: 'P3 · advisory',
};
function alarmRange() {
  if ($('#af-range').value === 'custom') {
    const from = parseZonedInput($('#af-from').value),
      to = parseZonedInput($('#af-to').value);
    if (!from || !to || from >= to)
      throw new Error('Choose a valid From / To range');
    return { since: from, until: to };
  }
  const minutes = Number($('#af-minutes').value) * Number($('#af-unit').value);
  if (!Number.isFinite(minutes) || minutes < 1 || minutes > 43200) throw new Error('Choose a duration between 1 minute and 30 days');
  return { minutes };
}
function alarmQuery() {
  const p = new URLSearchParams(),
    r = alarmRange();
  for (const [k, v] of Object.entries(r)) p.set(k, v);
  if (AF.inputs.size) p.set('stream_ids', [...AF.inputs].join(','));
  if (AF.sel.priorities.size)
    p.set('priorities', [...AF.sel.priorities].join(','));
  if (AF.sel.codes.size) p.set('codes', [...AF.sel.codes].join(','));
  if (AF.pid !== '') p.set('pid', AF.pid);
  return p.toString();
}
function saveAlarmPrefs() {
  localStorage.setItem(
    'streamscope.alarmFilters',
    JSON.stringify({
      minutes: Number($('#af-minutes').value) * Number($('#af-unit').value),
      unit: $('#af-unit').value,
      inputs: [...AF.inputs],
      layout: $('#at-layout').value,
      scale: $('#at-scale').value,
      overlap: $('#at-overlap').checked,
      priorities: [...AF.sel.priorities],
      codes: [...AF.sel.codes],
      pid: AF.pid,
      auto: $('#af-auto').checked,
    }),
  );
}
function restoreAlarmPrefs() {
  try {
    const p = JSON.parse(
      localStorage.getItem('streamscope.alarmFilters') || '{}',
    );
    if (p.minutes) {
      $('#af-unit').value = ['1', '60', '1440'].includes(String(p.unit)) ? String(p.unit) : '1';
      $('#af-minutes').value = Number(p.minutes) / Number($('#af-unit').value);
      $('#af-minutes').max = 43200 / Number($('#af-unit').value);
    }
    AF.pending = p;
    AF.inputs = new Set(p.inputs || (p.stream ? [p.stream] : []));
    if (['lanes', 'combined'].includes(p.layout))
      $('#at-layout').value = p.layout;
    if (['shared', 'lane'].includes(p.scale)) $('#at-scale').value = p.scale;
    if (p.overlap === false) $('#at-overlap').checked = false;
    AF.sel.priorities = new Set((p.priorities || []).map(Number));
    AF.sel.codes = new Set(p.codes || []);
    AF.pid = p.pid ?? '';
    if (p.auto === false) $('#af-auto').checked = false;
  } catch {
    /* ignore broken preferences */
  }
}

/* alarm type picker: whole priority groups or individual types */
const codesOf = (p) =>
  AF.codes.filter((c) => c.priority === p).map((c) => c.code);
const codeSelected = (c) =>
  AF.sel.priorities.has(c.priority) || AF.sel.codes.has(c.code);
function normaliseSelection() {
  for (const p of [1, 2, 3]) {
    const codes = codesOf(p);
    if (codes.length && codes.every((c) => AF.sel.codes.has(c))) {
      codes.forEach((c) => AF.sel.codes.delete(c));
      AF.sel.priorities.add(p);
    }
  }
  if ([1, 2, 3].every((p) => AF.sel.priorities.has(p)) && !AF.sel.codes.size)
    AF.sel.priorities.clear(); // everything = no filter
}
function toggleGroup(p) {
  if (AF.sel.priorities.has(p)) AF.sel.priorities.delete(p);
  else {
    AF.sel.priorities.add(p);
    codesOf(p).forEach((c) => AF.sel.codes.delete(c));
  }
  normaliseSelection();
  typesChanged();
}
function toggleCode(code) {
  const item = AF.codes.find((c) => c.code === code),
    p = item?.priority;
  if (p && AF.sel.priorities.has(p)) {
    AF.sel.priorities.delete(p);
    codesOf(p)
      .filter((c) => c !== code)
      .forEach((c) => AF.sel.codes.add(c));
  } else if (AF.sel.codes.has(code)) AF.sel.codes.delete(code);
  else AF.sel.codes.add(code);
  normaliseSelection();
  typesChanged();
}
function typesSummary() {
  const g = [...AF.sel.priorities].sort().map((p) => `P${p}`),
    n = AF.sel.codes.size;
  if (!g.length && !n) return 'All types';
  if (!g.length && n === 1) return [...AF.sel.codes][0];
  return [
    g.length ? `${g.join(' + ')} (all types)` : '',
    n ? `${n} type${n > 1 ? 's' : ''}` : '',
  ]
    .filter(Boolean)
    .join(' + ');
}
function renderTypePicker() {
  const term = $('#af-types-search').value.trim().toLowerCase();
  $('#af-types-summary').textContent = typesSummary();
  $('#af-types-btn').classList.toggle(
    'active',
    AF.sel.priorities.size + AF.sel.codes.size > 0,
  );
  const groups = [1, 2, 3]
    .map((p) => {
      const items = AF.codes.filter(
        (c) =>
          c.priority === p && (!term || c.code.toLowerCase().includes(term)),
      );
      const all = codesOf(p),
        picked = AF.sel.priorities.has(p)
          ? all.length
          : all.filter((c) => AF.sel.codes.has(c)).length;
      if (term && !items.length) return '';
      const total = AF.codes
        .filter((c) => c.priority === p)
        .reduce((s, c) => s + c.count, 0);
      return `<div class="picker-group"><label class="picker-head p${p}"><input type="checkbox" data-group="${p}" ${AF.sel.priorities.has(p) ? 'checked' : ''} ${!AF.sel.priorities.has(p) && picked ? 'data-mixed="1"' : ''}>
<span class="priority p${p}">P${p}</span> ${esc(PRIORITY_NAMES[p].split(' · ')[1])}<span class="mono count">${total}</span></label>
${items.map((c) => `<label class="picker-item"><input type="checkbox" data-code="${esc(c.code)}" ${codeSelected(c) ? 'checked' : ''}>${esc(c.code)}<span class="mono count">${c.count}</span></label>`).join('') || '<span class="hint-text picker-item">No alarms of this priority in the range</span>'}</div>`;
    })
    .join('');
  $('#af-types-list').innerHTML =
    groups || '<p class="hint-text">No alarm type matches.</p>';
  $$('#af-types-list [data-mixed]').forEach((cb) => (cb.indeterminate = true));
  $$('#af-types-list [data-group]').forEach(
    (cb) => (cb.onchange = () => toggleGroup(+cb.dataset.group)),
  );
  $$('#af-types-list [data-code]').forEach(
    (cb) => (cb.onchange = () => toggleCode(cb.dataset.code)),
  );
}
function typesChanged() {
  renderTypePicker();
  renderInputPicker();
  renderChips();
  saveAlarmPrefs();
  clearTimeout(AF.typesTimer);
  AF.typesTimer = setTimeout(loadAlarms, 300);
}
function renderChips() {
  const chips = selectedInputs().map((id) => [
    'i:' + id,
    `Input: ${inputLabel(id)}`,
  ]);
  [...AF.sel.priorities]
    .sort()
    .forEach((p) => chips.push(['p' + p, `All P${p} types`]));
  [...AF.sel.codes].sort().forEach((c) => chips.push(['c:' + c, c]));
  if (AF.pid !== '') chips.push(['pid', `PID ${AF.pid} (${hex(+AF.pid)})`]);
  $('#af-chips').innerHTML =
    chips
      .map(
        ([k, t]) =>
          `<span class="chip">${esc(t)}<button type="button" data-chip="${esc(k)}" title="Remove this filter" aria-label="Remove filter ${esc(t)}">×</button></span>`,
      )
      .join('') +
    (chips.length > 1
      ? '<button type="button" class="link" id="af-chips-clear">Clear all filters</button>'
      : '');
  $$('#af-chips [data-chip]').forEach(
    (b) =>
      (b.onclick = () => {
        const k = b.dataset.chip;
        if (k.startsWith('i:')) {
          AF.inputs.delete(k.slice(2));
          AF.hiddenLanes.clear();
        } else if (k === 'pid') {
          AF.pid = '';
          $('#af-pid').value = '';
        } else if (k.startsWith('c:')) AF.sel.codes.delete(k.slice(2));
        else AF.sel.priorities.delete(+k.slice(1));
        typesChanged();
      }),
  );
  $('#af-chips-clear')?.addEventListener('click', () => {
    AF.inputs.clear();
    AF.hiddenLanes.clear();
    AF.pid = '';
    $('#af-pid').value = '';
    AF.sel.priorities.clear();
    AF.sel.codes.clear();
    typesChanged();
  });
}
function openTypePicker(open) {
  $('#af-types-panel').classList.toggle('hidden', !open);
  $('#af-types-btn').setAttribute('aria-expanded', String(open));
  if (open) {
    renderTypePicker();
    $('#af-types-search').focus();
  }
}
$('#af-types-btn').onclick = () =>
  openTypePicker($('#af-types-panel').classList.contains('hidden'));
$('#af-types-search').oninput = renderTypePicker;
document.addEventListener('pointerdown', (ev) => {
  if (!$('#af-types').contains(ev.target)) openTypePicker(false);
});
$('#af-types').addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape') {
    openTypePicker(false);
    $('#af-types-btn').focus();
  }
});
$$('#af-types-panel [data-quick]').forEach(
  (b) =>
    (b.onclick = () => {
      AF.sel.codes.clear();
      AF.sel.priorities = new Set(
        { all: [], none: [], 1: [1], 12: [1, 2] }[b.dataset.quick],
      );
      typesChanged();
    }),
);
$('#af-pid').onchange = () => {
  AF.pid = $('#af-pid').value;
  typesChanged();
};

/* input picker: several inputs are compared lane by lane */
function renderInputPicker() {
  const term = $('#af-inputs-search').value.trim().toLowerCase(),
    ids = selectedInputs();
  $('#af-inputs-summary').textContent = !ids.length
    ? 'All inputs'
    : ids.length === 1
      ? inputName(ids[0])
      : `${ids.length} inputs`;
  $('#af-inputs-btn').classList.toggle('active', ids.length > 0);
  $('#af-inputs-list').innerHTML =
    inputOrder()
      .filter(
        (id) =>
          !term ||
          id.toLowerCase().includes(term) ||
          inputName(id).toLowerCase().includes(term),
      )
      .map(
        (id) =>
          `<label class="picker-item"><input type="checkbox" data-input="${esc(id)}" ${AF.inputs.has(id) ? 'checked' : ''}>${inputCell(id, inputLabel(id))}<span class="mono count">${AF.inputCounts.get(id) || 0}</span></label>`,
      )
      .join('') || '<p class="hint-text">No input matches.</p>';
  $$('#af-inputs-list [data-input]').forEach(
    (cb) =>
      (cb.onchange = () => {
        if (cb.checked) AF.inputs.add(cb.dataset.input);
        else AF.inputs.delete(cb.dataset.input);
        AF.hiddenLanes.clear();
        typesChanged();
      }),
  );
}
function openInputPicker(open) {
  $('#af-inputs-panel').classList.toggle('hidden', !open);
  $('#af-inputs-btn').setAttribute('aria-expanded', String(open));
  if (open) {
    renderInputPicker();
    $('#af-inputs-search').focus();
  }
}
$('#af-inputs-btn').onclick = () =>
  openInputPicker($('#af-inputs-panel').classList.contains('hidden'));
$('#af-inputs-search').oninput = renderInputPicker;
document.addEventListener('pointerdown', (ev) => {
  if (!$('#af-inputs').contains(ev.target)) openInputPicker(false);
});
document.addEventListener('keydown', (ev) => {
  if (ev.key === 'Escape' && !$('#af-inputs-panel').classList.contains('hidden')) {
    openInputPicker(false);
    $('#af-inputs-btn').focus();
  }
});
$$('#af-inputs-panel [data-iquick]').forEach(
  (b) =>
    (b.onclick = () => {
      AF.inputs =
        b.dataset.iquick === 'alarming'
          ? new Set(
              [...AF.inputCounts].filter(([, n]) => n > 0).map(([id]) => id),
            )
          : new Set();
      AF.hiddenLanes.clear();
      typesChanged();
    }),
);

async function loadFacets() {
  let since = null;
  try {
    const r = alarmRange();
    since = r.since ?? Date.now() / 1000 - r.minutes * 60;
  } catch {
    /* keep all-time */
  }
  const f = await api('/api/alarms/facets' + (since ? `?since=${since}` : ''));
  $('#alarm-count').textContent = f.p1_last_hour;
  $('#alarm-count').title = 'P1 alarms in the last hour';
  AF.inputCounts = new Map(f.streams.map((s) => [s.stream_id, s.count]));
  // Keep selected types in the list even when they have no alarms in this range.
  const counts = new Map(f.codes.map((c) => [c.code, c]));
  for (const code of AF.sel.codes)
    if (!counts.has(code))
      counts.set(code, {
        code,
        priority: AF.codes.find((c) => c.code === code)?.priority || 3,
        count: 0,
      });
  AF.codes = [...counts.values()].sort(
    (a, b) => a.priority - b.priority || a.code.localeCompare(b.code),
  );
  const pids = f.pids.map((p) => String(p.pid));
  if (AF.pid !== '' && !pids.includes(String(AF.pid)))
    pids.push(String(AF.pid));
  $('#af-pid').innerHTML =
    '<option value="">All PIDs</option>' +
    pids
      .map(
        (p) =>
          `<option value="${p}">${p} (${hex(+p)})${f.pids.find((x) => String(x.pid) === p) ? ' · ' + f.pids.find((x) => String(x.pid) === p).count : ''}</option>`,
      )
      .join('');
  $('#af-pid').value = String(AF.pid);
  AF.pending = null;
  renderTypePicker();
  renderInputPicker();
  renderChips();
}
const pidCell = (pid) =>
  pid == null
    ? '<span class="muted-text">—</span>'
    : `<span class="mono">${pid} (${hex(pid)})</span>`;
async function loadAlarms() {
  let q;
  try {
    q = alarmQuery();
  } catch (e) {
    return toast(e.message);
  }
  try {
    await loadFacets();
    q = alarmQuery();
    const [summary, timeline, list] = await Promise.all([
      api('/api/alarms/summary?' + q),
      api('/api/alarms/timeline?' + q),
      api('/api/alarms/list?limit=2000&' + q),
    ]);
    state.alarms = list;
    state.alarmTimeline = timeline;
    state.alarmSummary = summary;
    const hours = (summary.until - summary.since) / 3600;
    $('#af-label').textContent =
      `${fmtTime(summary.since)} → ${fmtTime(summary.until)} · ${list.length}${list.length >= 2000 ? '+' : ''} alarm(s) shown`;
    const total = summary.rows.reduce((s, r) => s + r.count, 0);
    $('#alarm-report').innerHTML =
      summary.rows
        .map(
          (
            r,
          ) => `<tr class="clickable" title="Show only these alarms" data-rstream="${esc(r.stream_id)}" data-rcode="${esc(r.code)}" data-rpid="${r.pid ?? ''}"><td><span class="priority p${r.priority}">P${r.priority}</span></td><td>${inputCell(r.stream_id)}</td><td><b>${esc(r.code)}</b></td><td>${pidCell(r.pid)}</td>
<td class="num"><b>${r.count}</b></td><td class="num">${fmtNum(r.count / hours, 1)}</td><td class="mono">${fmtTime(r.first_ts)}</td><td class="mono">${fmtTime(r.last_ts)}</td><td class="wrap">${esc(r.last_message)}</td></tr>`,
        )
        .join('') +
      (summary.rows.length
        ? `<tr><td colspan="4"><b>Total</b></td><td class="num"><b>${total}</b></td><td class="num">${fmtNum(total / hours, 1)}</td><td colspan="3"></td></tr>`
        : '<tr><td colspan="9">No alarms match the filters in this time range.</td></tr>');
    $$('#alarm-report [data-rcode]').forEach(
      (tr) =>
        (tr.onclick = () => {
          AF.inputs = new Set([tr.dataset.rstream]);
          AF.hiddenLanes.clear();
          AF.sel.priorities.clear();
          AF.sel.codes = new Set([tr.dataset.rcode]);
          AF.pid = tr.dataset.rpid;
          typesChanged();
        }),
    );
    renderAlarms();
    renderCompare();
    drawAlarmChart();
  } catch (e) {
    toast(e.message);
  }
}
function renderAlarms() {
  $('#alarm-table').innerHTML =
    state.alarms
      .map(
        (x) =>
          `<tr><td class="mono">${fmtTime(x.ts)}</td><td><span class="priority p${x.priority}">P${x.priority}</span></td><td>${inputCell(x.stream_id)}</td><td>${esc(x.code)}</td><td>${pidCell(x.pid)}</td><td class="detail">${esc(x.message)}</td></tr>`,
      )
      .join('') || '<tr><td colspan="6">No alarms.</td></tr>';
}
function renderCompare() {
  const compare = comparing();
  $('#alarm-compare-wrap').classList.toggle('hidden', !compare);
  if (!compare) return;
  const s = state.alarmSummary,
    tl = state.alarmTimeline,
    hours = (s.until - s.since) / 3600,
    buckets = new Map(),
    shared = new Map();
  tl.rows.forEach((r) => {
    const b = Math.round((r.t - tl.since) / tl.bucket_s);
    if (!buckets.has(b)) buckets.set(b, new Set());
    buckets.get(b).add(r.stream_id);
  });
  buckets.forEach((ids) => {
    if (ids.size >= 2)
      ids.forEach((id) => shared.set(id, (shared.get(id) || 0) + 1));
  });
  $('#alarm-compare').innerHTML = selectedInputs()
    .map((id) => {
      const rows = s.rows.filter((r) => r.stream_id === id),
        by = { 1: 0, 2: 0, 3: 0 },
        codes = new Map();
      rows.forEach((r) => {
        by[r.priority] = (by[r.priority] || 0) + r.count;
        codes.set(r.code, (codes.get(r.code) || 0) + r.count);
      });
      const total = rows.reduce((a, r) => a + r.count, 0),
        common = [...codes].sort((a, b) => b[1] - a[1])[0],
        first = rows.length ? Math.min(...rows.map((r) => r.first_ts)) : null,
        last = rows.length ? Math.max(...rows.map((r) => r.last_ts)) : null;
      return `<tr><td>${inputCell(id, inputLabel(id))}</td>${[1, 2, 3].map((p) => `<td class="num">${by[p] ? `<span class="priority p${p}">${by[p]}</span>` : '0'}</td>`).join('')}<td class="num"><b>${total}</b></td><td class="num">${fmtNum(total / hours, 1)}</td><td>${common ? `${esc(common[0])} ×${common[1]}` : '—'}</td><td class="num">${shared.get(id) || 0}</td><td class="mono">${first ? fmtTime(first) : '—'}</td><td class="mono">${last ? fmtTime(last) : '—'}</td></tr>`;
    })
    .join('');
}
function drawAlarmChart() {
  const tl = state.alarmTimeline;
  if (!tl) return;
  const mode = $('#at-color').value,
    byPriority = mode === 'priority',
    compare = comparing(),
    lanesMode = compare && $('#at-layout').value === 'lanes';
  $$('#alarms .compare-only').forEach((el) =>
    el.classList.toggle('hidden', !compare),
  );
  $$('#alarms .lanes-only').forEach((el) =>
    el.classList.toggle('hidden', !lanesMode),
  );
  const keyOf = (r) =>
    byPriority ? 'P' + r.priority : mode === 'input' ? r.stream_id : r.code;
  const order = inputOrder();
  const keys = [...new Set(tl.rows.map(keyOf))].sort(
    mode === 'input' ? (a, b) => order.indexOf(a) - order.indexOf(b) : undefined,
  );
  const color = (k) =>
    byPriority
      ? PRIORITY_COLORS[k.slice(1)]
      : mode === 'input'
        ? inputColor(k)
        : COLORS[keys.indexOf(k) % COLORS.length];
  const label = (k) => (mode === 'input' ? inputName(k) : k);
  const n = Math.max(1, Math.ceil((tl.until - tl.since) / tl.bucket_s)),
    lanes = lanesMode ? selectedInputs() : [null],
    stacks = new Map(
      lanes.map((id) => [id, Array.from({ length: n }, () => ({}))]),
    ),
    active = Array.from({ length: n }, () => new Set());
  tl.rows.forEach((r) => {
    // Server buckets are exact multiples; round avoids float floor errors.
    const i = Math.max(
        0,
        Math.min(n - 1, Math.round((r.t - tl.since) / tl.bucket_s)),
      ),
      k = keyOf(r),
      lane = stacks.get(lanesMode ? r.stream_id : null);
    if (lane) lane[i][k] = (lane[i][k] || 0) + r.count;
    if (!AF.hidden.has(k) && !(lanesMode && AF.hiddenLanes.has(r.stream_id)))
      active[i].add(r.stream_id);
  });
  const visible = keys.filter((k) => !AF.hidden.has(k)),
    sum = (s) => visible.reduce((a, k) => a + (s[k] || 0), 0),
    laneMax = new Map(
      lanes.map((id) => [id, Math.max(1, ...stacks.get(id).map(sum))]),
    ),
    max = Math.max(
      1,
      ...lanes.filter((id) => !AF.hiddenLanes.has(id)).map((id) => laneMax.get(id)),
    ),
    sharedBuckets = active.filter((s) => s.size >= 2).length;
  const c = $('#alarm-chart'),
    laneH = 64,
    gap = 8,
    top = 10,
    B = 22;
  c.dataset.h = lanesMode ? top + lanes.length * (laneH + gap) - gap + B : 220;
  const { w, h, dpr } = sizeCanvas(c);
  if (!w) return;
  const x = c.getContext('2d');
  x.scale(dpr, dpr);
  x.font = '11px monospace';
  const L = lanesMode ? 190 : 44,
    W = w - L - 8,
    H = h - top - B,
    bw = W / n,
    rows = lanes.map((id, j) =>
      lanesMode
        ? { id, y: top + j * (laneH + gap), h: laneH }
        : { id, y: top, h: H },
    );
  AF.geom = { L, W, n, since: tl.since, bucket: tl.bucket_s, stacks, rows, active, label, lanesMode };
  if (compare && $('#at-overlap').checked) {
    x.fillStyle = 'rgba(123, 63, 181, 0.13)';
    active.forEach((s, i) => {
      if (s.size >= 2) x.fillRect(L + i * bw, top, Math.max(1, bw), H);
    });
  }
  const perLane = lanesMode && $('#at-scale').value === 'lane';
  rows.forEach(({ id, y: y0, h: lh }) => {
    const hidden = id != null && AF.hiddenLanes.has(id),
      m = perLane ? laneMax.get(id) : max,
      steps = lanesMode ? 2 : 4;
    x.strokeStyle = chartGrid();
    x.fillStyle = chartAxis();
    x.textAlign = lanesMode ? 'right' : 'left';
    for (let i = 0; i <= steps; i++) {
      const v = Math.round((m * i) / steps),
        y = y0 + lh * (1 - v / m);
      x.beginPath();
      x.moveTo(L, y);
      x.lineTo(w, y);
      x.stroke();
      if (!lanesMode || i) x.fillText(String(v), lanesMode ? L - 4 : 4, y + 4);
    }
    x.textAlign = 'left';
    if (lanesMode) {
      const count = stacks.get(id).reduce((a, s) => a + sum(s), 0);
      x.fillStyle = hidden ? chartHidden() : tc(inputColor(id));
      x.fillRect(4, y0 + 6, 10, 10);
      x.fillStyle = hidden ? tc('#9aa6ad') : chartText();
      x.font = 'bold 12px sans-serif';
      let name = inputName(id);
      // Middle ellipsis keeps distinguishing suffixes such as -MAIN / -BACKUP.
      for (let keep = name.length - 1; keep > 4 && x.measureText(name).width > L - 54; keep--) {
        const head = Math.ceil(keep / 2);
        name = inputName(id).slice(0, head) + '…' + inputName(id).slice(head - keep);
      }
      x.fillText(name, 18, y0 + 15);
      x.font = '11px monospace';
      x.fillStyle = chartAxis();
      x.fillText(hidden ? 'hidden · click to show' : `${count} alarm${count === 1 ? '' : 's'}`, 18, y0 + 31);
    }
    if (hidden) return;
    stacks.get(id).forEach((s, i) => {
      let y = y0 + lh;
      visible.forEach((k) => {
        if (!s[k]) return;
        const hh = (lh * s[k]) / m;
        x.fillStyle = tc(color(k));
        x.fillRect(
          L + i * bw + (bw > 3 ? 0.5 : 0),
          y - hh,
          Math.max(1, bw - (bw > 3 ? 1 : 0)),
          hh,
        );
        y -= hh;
      });
    });
  });
  x.fillStyle = chartAxis();
  for (let i = 0; i <= 5; i++) {
    const t = tl.since + ((tl.until - tl.since) * i) / 5,
      d = new Date(t * 1000);
    x.fillText(
      (tl.until - tl.since > 86400 ? d.toLocaleDateString(undefined, { timeZone: displayZone() }) + ' ' : '') +
        fmtClock(d) + (i ? '' : ' ' + zoneAbbr(t)),
      Math.min(L + (W * i) / 5 - 20, w - 120),
      h - 5,
    );
  }
  if (AF.drag) {
    x.fillStyle = tc('#20a98a') + '33';
    x.fillRect(
      Math.min(AF.drag.a, AF.drag.b),
      top,
      Math.abs(AF.drag.b - AF.drag.a),
      H,
    );
  }
  $('#at-label').textContent =
    `${tl.bucket_s >= 60 ? tl.bucket_s / 60 + ' min' : tl.bucket_s + ' s'} buckets · peak ${max} per bucket` +
    (compare ? ` · ${sharedBuckets} shared-time bucket${sharedBuckets === 1 ? '' : 's'}` : '');
  const legendHint =
    mode === 'code'
      ? 'click a legend entry to filter by that alarm type'
      : 'click a legend entry to show/hide it';
  $('#at-hint').textContent =
    'Drag across the chart to zoom into a time range; ' +
    (lanesMode
      ? `click an input name to hide its lane, Shift+click to show only that input; ${legendHint}.`
      : `${legendHint}.`) +
    (compare ? ' Shaded columns: two or more inputs alarmed in the same bucket.' : '');
  $('#alarm-legend').innerHTML =
    keys
      .map(
        (k) =>
          `<label class="${AF.hidden.has(k) ? 'dim' : ''}" data-key="${esc(k)}"><i${swatch(color(k), ";height:10px")}></i>${esc(label(k))} <span class="mono">${tl.rows.filter((r) => keyOf(r) === k).reduce((a, r) => a + r.count, 0)}</span></label>`,
      )
      .join('') || '<span class="mono">No alarms in this range.</span>';
  $$('#alarm-legend [data-key]').forEach((l) => {
    l.onclick = (ev) => {
      ev.preventDefault();
      if (mode === 'code' && !ev.shiftKey) {
        const only =
          AF.sel.codes.size === 1 &&
          AF.sel.codes.has(l.dataset.key) &&
          !AF.sel.priorities.size;
        AF.sel.priorities.clear();
        AF.sel.codes = only ? new Set() : new Set([l.dataset.key]);
        typesChanged();
      } else {
        AF.hidden.has(l.dataset.key)
          ? AF.hidden.delete(l.dataset.key)
          : AF.hidden.add(l.dataset.key);
        drawAlarmChart();
      }
    };
    l.title = mode !== 'code'
      ? 'Click to show/hide'
      : 'Click to show only this type (click again for all); Shift+click to show/hide';
  });
}
(() => {
  const c = $('#alarm-chart'),
    xOf = (ev) => ev.clientX - c.getBoundingClientRect().left,
    yOf = (ev) => ev.clientY - c.getBoundingClientRect().top,
    rowAt = (g, y) =>
      g.rows.find((r) => y >= r.y - 4 && y <= r.y + r.h + 4) || null;
  c.addEventListener('pointerdown', (ev) => {
    const g = AF.geom;
    if (g?.lanesMode && xOf(ev) < g.L) {
      const row = rowAt(g, yOf(ev));
      if (!row) return;
      const others = g.rows.map((r) => r.id).filter((id) => id !== row.id);
      if (ev.shiftKey) {
        const only = others.every((id) => AF.hiddenLanes.has(id)) && !AF.hiddenLanes.has(row.id);
        AF.hiddenLanes = only ? new Set() : new Set(others);
      } else if (AF.hiddenLanes.has(row.id)) AF.hiddenLanes.delete(row.id);
      else AF.hiddenLanes.add(row.id);
      drawAlarmChart();
      return;
    }
    AF.drag = { a: xOf(ev), b: xOf(ev) };
    c.setPointerCapture(ev.pointerId);
  });
  c.addEventListener('pointermove', (ev) => {
    const g = AF.geom;
    if (!g) return;
    if (AF.drag) {
      AF.drag.b = xOf(ev);
      drawAlarmChart();
      return;
    }
    if (g.lanesMode && xOf(ev) < g.L) {
      c.style.cursor = rowAt(g, yOf(ev)) ? 'pointer' : '';
      c.title = rowAt(g, yOf(ev))
        ? `${inputLabel(rowAt(g, yOf(ev)).id)}\nClick to hide/show; Shift+click to show only this input`
        : '';
      return;
    }
    c.style.cursor = '';
    const i = Math.floor((xOf(ev) - g.L) / (g.W / g.n)),
      row = g.lanesMode ? rowAt(g, yOf(ev)) : g.rows[0];
    if (i < 0 || i >= g.n || !row) {
      c.title = '';
      return;
    }
    const s = g.stacks.get(row.id)[i],
      t = g.since + i * g.bucket,
      alarming = [...g.active[i]];
    c.title =
      (row.id != null ? inputLabel(row.id) + '\n' : '') +
      `${fmtTime(t)} (+${g.bucket}s)\n` +
      (Object.entries(s)
        .map(([k, v]) => `${g.label(k)}: ${v}`)
        .join('\n') || 'no alarms') +
      (comparing() && alarming.length
        ? `\nInputs alarming in this bucket: ${alarming.map(inputName).join(', ')}`
        : '');
  });
  c.addEventListener('pointerup', () => {
    const g = AF.geom,
      d = AF.drag;
    AF.drag = null;
    if (!g || !d || Math.abs(d.b - d.a) < 6) {
      drawAlarmChart();
      return;
    }
    const t = (px) =>
      g.since + Math.max(0, Math.min(1, (px - g.L) / g.W)) * g.n * g.bucket;
    AF.zoomStack.push({
      range: $('#af-range').value,
      minutes: $('#af-minutes').value,
      unit: $('#af-unit').value,
      from: $('#af-from').value,
      to: $('#af-to').value,
    });
    $('#af-range').value = 'custom';
    syncRangeInputs();
    $('#af-from').value = zonedInput(t(Math.min(d.a, d.b)));
    $('#af-to').value = zonedInput(t(Math.max(d.a, d.b)));
    loadAlarms();
  });
})();
function syncRangeInputs() {
  const custom = $('#af-range').value === 'custom';
  $('#af-last').classList.toggle('hidden', custom);
  $('#af-unit-label').classList.toggle('hidden', custom);
  $('#af-presets').classList.toggle('hidden', custom);
  $('#af-from-l').classList.toggle('hidden', !custom);
  $('#af-to-l').classList.toggle('hidden', !custom);
  if (custom && !$('#af-from').value) {
    const now = Date.now() / 1000;
    $('#af-to').value = zonedInput(now);
    $('#af-from').value = zonedInput(
      now - 60 * (+$('#af-minutes').value || 15) * Number($('#af-unit').value),
    );
  }
}
$('#af-range').onchange = () => {
  syncRangeInputs();
  loadAlarms();
};
$$('#af-presets [data-min]').forEach(
  (b) =>
    (b.onclick = () => {
      const minutes = Number(b.dataset.min);
      const unit = minutes >= 1440 && minutes % 1440 === 0 ? 1440 : minutes >= 60 && minutes % 60 === 0 ? 60 : 1;
      $('#af-unit').value = String(unit);
      $('#af-minutes').value = minutes / unit;
      $('#af-minutes').max = 43200 / unit;
      saveAlarmPrefs();
      loadAlarms();
    }),
);
$('#af-apply').onclick = () => {
  saveAlarmPrefs();
  loadAlarms();
};
$$('#af-minutes,#af-unit').forEach(
  (el) =>
    (el.onchange = () => {
      $('#af-minutes').max = 43200 / Number($('#af-unit').value);
      renderChips();
      saveAlarmPrefs();
      loadAlarms();
    }),
);
$('#af-auto').onchange = saveAlarmPrefs;
$('#af-reset').onclick = () => {
  $('#af-range').value = 'last';
  $('#af-minutes').value = 15;
  $('#af-unit').value = '1';
  $('#af-minutes').max = 43200;
  AF.inputs.clear();
  AF.hiddenLanes.clear();
  AF.pid = '';
  AF.sel.priorities.clear();
  AF.sel.codes.clear();
  AF.hidden.clear();
  AF.zoomStack = [];
  syncRangeInputs();
  renderChips();
  saveAlarmPrefs();
  loadAlarms();
};
$('#at-zoom-out').onclick = () => {
  const z = AF.zoomStack.pop();
  if (!z) return;
  $('#af-range').value = z.range;
  $('#af-minutes').value = z.minutes;
  $('#af-unit').value = z.unit || '1';
  $('#af-minutes').max = 43200 / Number($('#af-unit').value);
  $('#af-from').value = z.from;
  $('#af-to').value = z.to;
  syncRangeInputs();
  loadAlarms();
};
$('#at-color').onchange = () => {
  AF.hidden.clear();
  drawAlarmChart();
};
$$('#at-layout,#at-scale,#at-overlap').forEach(
  (el) =>
    (el.onchange = () => {
      saveAlarmPrefs();
      drawAlarmChart();
    }),
);
$('#al-csv').onclick = () => {
  const q = (s) => `"${String(s ?? '').replace(/"/g, '""')}"`;
  const rows = [
    ['time_utc', 'priority', 'input', 'input_name', 'alarm', 'pid', 'message', 'value'],
    ...state.alarms.map((a) => [
      new Date(a.ts * 1000).toISOString(),
      'P' + a.priority,
      a.stream_id,
      inputName(a.stream_id),
      a.code,
      a.pid ?? '',
      a.message,
      a.value,
    ]),
  ];
  const blob = new Blob([rows.map((r) => r.map(q).join(',')).join('\n')], {
    type: 'text/csv',
  });
  const u = URL.createObjectURL(blob),
    l = document.createElement('a');
  l.href = u;
  l.download = `alarms_${new Date().toISOString().slice(0, 19).replace(/[-:]/g, '')}Z.csv`;
  l.click();
  setTimeout(() => URL.revokeObjectURL(u), 1000);
};
restoreAlarmPrefs();
syncRangeInputs();

/* ------------------------------------------------------------ SCTE-35 */
/* A row of the SCTE-35 table: the server's `fields=summary` shape (streamscope.psi.scte35_brief). scteSummary builds the same shape
   from a full decoded event (analysis reports, an older server); scteDirection mirrors psi.scte35_direction (cycle 23 A12). */
const SCTE_SEG_OUT = new Set([0x10, 0x20, 0x22, 0x30, 0x32, 0x34, 0x36, 0x38, 0x3a, 0x40, 0x44, 0x46]);
const scteSegments = (e) =>
  Array.isArray(e?.descriptors) ? e.descriptors.filter((d) => d && typeof d === 'object' && d.tag === 2) : [];
function scteSegType(d) {
  if (Number.isInteger(d.segmentation_type_id)) return d.segmentation_type_id;
  const n = typeof d.segmentation_type_hex === 'string' ? parseInt(d.segmentation_type_hex, 16) : NaN;
  return Number.isNaN(n) ? null : n;
}
function scteDirection(e) {
  const d = e?.detail;
  if (d && typeof d === 'object' && typeof d.out_of_network === 'boolean') return [d.out_of_network, 'splice_insert'];
  for (const seg of scteSegments(e)) {
    const t = scteSegType(seg);
    if (SCTE_SEG_OUT.has(t)) return [true, 'segmentation'];
    if (SCTE_SEG_OUT.has(t - 1)) return [false, 'segmentation'];
  }
  return [null, null];
}
function scteSummary(e) {
  const d = e.detail || {},
    st = d.splice_time || {},
    bd = d.break_duration || {};
  const segs = scteSegments(e);
  const [out, outSource] = scteDirection(e);
  return {
    command: e.command,
    pid: e.pid,
    event_id: d.splice_event_id ?? segs[0]?.segmentation_event_id,
    out,
    out_source: outSource,
    immediate: d.splice_immediate,
    pts_s: st.pts_time_s,
    pts: st.pts_time,
    preroll_s: e.summary?.preroll_s,
    duration_s: bd.duration_s ?? segs[0]?.segmentation_duration_s,
    auto_return: bd.auto_return,
    segmentation:
      segs
        .map((s) => `${s.segmentation_type_hex || ''} ${s.segmentation_type || ''}`.trim())
        .join(', ') || undefined,
    stream_time_s: e.stream_time_s,
    packet: e.packet,
    crc_ok: e.crc_ok,
  };
}
// A list row from either server: a summary row as is, a full row (older server) reduced, keeping the event for Decode.
const scteNormalize = (x) =>
  x && x.data && typeof x.data === 'object'
    ? { ...scteSummary(x.data), id: x.id, ts: x.ts, stream_id: x.stream_id, full: x.data }
    : x;
const sctePosition = (b) => (b.stream_time_s != null ? `${fmtSec(b.stream_time_s)} · pkt ${b.packet}` : '—');
function scteRow(b, source, i, extra = '') {
  const outTitle = b.out_source === 'segmentation' ? ' title="From the segmentation type (start = out, end = in)"' : '';
  return `<tr><td class="scte-actions"><button data-scte="${i}">Decode</button>${extra}</td><td class="mono">${source.ts ? fmtTime(source.ts) : '—'}</td><td>${source.input ? inputCell(source.name) : esc(source.name)}</td><td class="num">${b.pid ?? '—'}</td><td><b>${esc(b.command)}</b></td>
<td class="num">${b.event_id ?? '—'}</td><td${outTitle}>${yesno(b.out)}</td><td>${yesno(b.immediate)}</td><td class="num"${b.pts != null ? ` title="${b.pts} ticks (90 kHz)"` : ''}>${b.pts_s != null ? fmtNum(b.pts_s, 6) : b.immediate ? 'immediate' : '—'}</td>
<td class="num">${b.preroll_s != null ? fmtNum(b.preroll_s) + ' s' : '—'}</td><td class="num">${b.duration_s != null ? fmtNum(b.duration_s) + ' s' : '—'}</td><td>${yesno(b.auto_return)}</td>
<td class="wrap scte-seg">${esc(b.segmentation || '') || '—'}</td><td class="mono scte-pos">${esc(sctePosition(b))}</td><td>${b.crc_ok == null ? '—' : b.crc_ok ? pill('OK', 'ok') : pill('BAD', 'bad')}</td></tr>`;
}
/* The SCTE-35 tab (cycle 23 U5): summary rows; a full reload when the filters change and every SCTE_FULL_MS, otherwise only the rows
   since the newest one shown (minus SCTE_OVERLAP_S for late inserts), merged by id. */
const SF = { applied: null, facetsAt: 0, key: '', newestTs: null, fullAt: 0, truncated: false };
const SCTE_LIMIT = 2000,
  SCTE_FULL_MS = 60000,
  SCTE_OVERLAP_S = 30;
const SCTE_CONTROLS = [
  ['sf-stream', 'stream_id'],
  ['sf-pid', 'pid'],
  ['sf-command', 'command'],
  ['sf-event', 'event_id'],
  ['sf-seg', 'segmentation'],
  ['sf-out', 'out_of_network'],
  ['sf-imm', 'immediate'],
  ['sf-q', 'q'],
];
const readScteControls = () => ({
  range: $('#sf-range').value,
  from: $('#sf-from').value,
  to: $('#sf-to').value,
  crc: $('#sf-crc').checked,
  values: Object.fromEntries(
    SCTE_CONTROLS.map(([id, key]) => [key, $('#' + id).value.trim()]),
  ),
});
function scteQuery(c) {
  const p = new URLSearchParams();
  if (c.range === 'custom') {
    const from = parseZonedInput(c.from),
      to = parseZonedInput(c.to);
    if (!from || !to || from >= to)
      throw new Error('Choose a valid From / To range');
    p.set('since', from);
    p.set('until', to);
  } else if (+c.range) p.set('since', Date.now() / 1000 - +c.range);
  for (const [key, value] of Object.entries(c.values))
    if (value) p.set(key, value);
  if (c.crc) p.set('crc_bad', '1');
  p.set('limit', SCTE_LIMIT);
  p.set('fields', 'summary');
  return p.toString();
}
async function loadScteFacets() {
  const f = await api('/api/scte35/facets');
  const fill = (id, items, label) => {
    const sel = $('#' + id),
      cur = sel.value;
    sel.innerHTML = `<option value="">${label}</option>` + items.join('');
    if (cur && [...sel.options].some((o) => o.value === cur)) sel.value = cur;
  };
  fill(
    'sf-stream',
    f.streams.map(
      (s) =>
        `<option value="${esc(s.stream_id)}" title="Input id: ${esc(s.stream_id)}">${esc(inputLabel(s.stream_id))}${inputKnown(s.stream_id) ? '' : ' (deleted)'} (${s.count})</option>`,
    ),
    'All sources',
  );
  fill(
    'sf-pid',
    f.pids.map(
      (p) =>
        `<option value="${p.pid}">${p.pid} (${hex(p.pid)}) · ${p.count}</option>`,
    ),
    'All PIDs',
  );
  fill(
    'sf-command',
    f.commands.map(
      (c) =>
        `<option value="${esc(c.command)}">${esc(c.command)} (${c.count})</option>`,
    ),
    'All commands',
  );
  fill(
    'sf-seg',
    f.segmentation_types.map(
      (s) =>
        `<option value="${esc(s.label)}">${esc(s.label)} (${s.count})</option>`,
    ),
    'Any',
  );
}
function renderScte() {
  const pages = Math.max(1, Math.ceil(state.scte35.length / SCTE_PAGE_SIZE));
  sctePage = Math.min(sctePage, pages - 1);
  const start = sctePage * SCTE_PAGE_SIZE;
  const rows = state.scte35.slice(start, start + SCTE_PAGE_SIZE);
  $('#scte-table').innerHTML =
    rows
      .map((x, i) =>
        scteRow(x, { ts: x.ts, name: x.stream_id, input: true }, start + i),
      )
      .join('') ||
    '<tr><td colspan="15">No SCTE-35 events match the filters. Analyze a capture with an SCTE-35 PID or monitor a live input.</td></tr>';
  $$('#scte-table [data-scte]').forEach(
    (b) =>
      (b.onclick = async () => {
        const row = state.scte35[+b.dataset.scte];
        try {
          showScte(row.full || (await api(`/api/scte35/${encodeURIComponent(row.id)}`)).data);
        } catch (e) {
          toast(e.message);
        }
      }),
  );
  const range = rows.length ? `${start + 1}–${start + rows.length}` : '0';
  $('#scte-page-label').textContent =
    `Page ${sctePage + 1} of ${pages} · ${range} of ${state.scte35.length}`;
  $('#scte-prev').disabled = sctePage === 0;
  $('#scte-next').disabled = sctePage >= pages - 1;
  $('#scte-pagination').classList.toggle(
    'hidden',
    state.scte35.length <= SCTE_PAGE_SIZE,
  );
  const active = SF.applied
    ? Object.values(SF.applied.values).filter(Boolean).length +
      (SF.applied.crc ? 1 : 0) +
      (+SF.applied.range || SF.applied.range === 'custom' ? 1 : 0)
    : 0;
  $('#sf-label').textContent =
    `${state.scte35.length}${state.scte35.length >= SCTE_LIMIT ? '+' : ''} event(s) shown · ${active ? `${active} filter(s) active` : 'no filters'}${SF.truncated ? ' · only the newest 50,000 events were searched for these filters' : ''}`;
}
$('#scte-prev').onclick = () => {
  if (sctePage > 0) {
    sctePage--;
    renderScte();
  }
};
$('#scte-next').onclick = () => {
  if ((sctePage + 1) * SCTE_PAGE_SIZE < state.scte35.length) {
    sctePage++;
    renderScte();
  }
};
async function loadScte(apply = false) {
  try {
    if (apply || !SF.applied) {
      SF.applied = readScteControls();
      sctePage = 0;
    }
    const q = scteQuery(SF.applied),
      key = JSON.stringify(SF.applied);
    if (apply || Date.now() - SF.facetsAt > 30000) {
      SF.facetsAt = Date.now();
      await loadScteFacets().catch(() => {});
    }
    const full = apply || key !== SF.key || SF.newestTs == null || Date.now() - SF.fullAt > SCTE_FULL_MS;
    const request = (SF.request = (SF.request || 0) + 1);
    if (full) {
      const r = await apiResponse('/api/scte35?' + q);
      if (request !== SF.request) return; // a newer load (other filters) started meanwhile
      state.scte35 = r.data.map(scteNormalize);
      SF.truncated = r.headers.get('X-SI-Truncated') === '1';
      SF.key = key;
      SF.fullAt = Date.now();
    } else {
      const p = new URLSearchParams(q);
      p.set('since', Math.max(Number(p.get('since')) || 0, SF.newestTs - SCTE_OVERLAP_S));
      const r = await apiResponse('/api/scte35?' + p);
      if (request !== SF.request || key !== SF.key) return; // the filters changed while this was loading
      const known = new Set(state.scte35.map((x) => x.id));
      const fresh = r.data.map(scteNormalize).filter((x) => !known.has(x.id));
      if (fresh.length)
        state.scte35 = [...fresh, ...state.scte35].sort((a, b) => b.ts - a.ts || a.id - b.id).slice(0, SCTE_LIMIT);
      if (+SF.applied.range) {
        const cutoff = Date.now() / 1000 - +SF.applied.range;
        state.scte35 = state.scte35.filter((x) => x.ts >= cutoff);
      }
    }
    SF.newestTs = state.scte35.length ? state.scte35.reduce((m, x) => Math.max(m, x.ts), -Infinity) : null;
    renderScte();
  } catch (e) {
    toast(e.message);
  }
}
$('#sf-range').onchange = () =>
  $$('#sf-from-l,#sf-to-l').forEach((e) =>
    e.classList.toggle('hidden', $('#sf-range').value !== 'custom'),
  );
$('#sf-apply').onclick = () => loadScte(true);
$('#scte-filters').addEventListener('keydown', (e) => {
  if (e.key === 'Enter') loadScte(true);
});
$('#sf-reset').onclick = () => {
  $('#sf-range').value = '0';
  $('#sf-range').onchange();
  $('#sf-crc').checked = false;
  SCTE_CONTROLS.forEach(([id]) => ($('#' + id).value = ''));
  loadScte(true);
};
$('#sf-csv').onclick = () => {
  const cell = (v) => `"${String(v ?? '').replace(/"/g, '""')}"`;
  const rows = state.scte35.map((x) => {
    return [
      new Date(x.ts * 1000).toISOString(),
      x.stream_id,
      inputName(x.stream_id),
      x.pid,
      x.command,
      x.event_id,
      x.out,
      x.immediate,
      x.pts_s,
      x.preroll_s,
      x.duration_s,
      x.auto_return,
      x.segmentation,
      sctePosition(x),
      x.crc_ok,
    ]
      .map(cell)
      .join(',');
  });
  const blob = new Blob(
    [
      [
        'received_utc,source,source_name,pid,command,event_id,out_of_network,immediate,splice_pts_s,preroll_s,duration_s,auto_return,segmentation,position,crc_ok',
        ...rows,
      ].join('\n'),
    ],
    { type: 'text/csv' },
  );
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = 'scte35-events.csv';
  a.click();
  URL.revokeObjectURL(a.href);
};

function tree(value, key = null, open = true) {
  if (value && typeof value === 'object') {
    const entries = Array.isArray(value)
      ? value.map((v, i) => [i, v])
      : Object.entries(value);
    if (!entries.length)
      return `<div><span class="k">${esc(key)}</span>: <span class="v">${Array.isArray(value) ? '[]' : '{}'}</span></div>`;
    return `<details ${open ? 'open' : ''}><summary><span class="k">${esc(key ?? '')}</span> ${Array.isArray(value) ? `[${entries.length}]` : ''}</summary>${entries.map(([k, v]) => tree(v, k, open)).join('')}</details>`;
  }
  const cls = typeof value === 'boolean' ? `flag-${value}` : 'v';
  return `<div><span class="k">${esc(key)}</span>: <span class="${cls}">${esc(value === null ? 'null' : value)}</span></div>`;
}
function showScte(e) {
  $('#event-title').textContent = `SCTE-35 ${e.command} · PID ${e.pid ?? '—'}`;
  const s = scteSummary(e);
  $('#event-detail').innerHTML = `<div class="kv">
<dt>Command</dt><dd>${esc(e.command)} (0x${Number(e.splice_command_type).toString(16).padStart(2, '0')})</dd>
<dt>Event ID</dt><dd>${s.event_id ?? '—'}</dd><dt>Out of network</dt><dd>${s.out ?? '—'}${s.out_source === 'segmentation' ? ' (from the segmentation type)' : ''}</dd><dt>Splice immediate</dt><dd>${s.immediate ?? '—'}</dd>
<dt>Splice PTS</dt><dd>${s.pts_s != null ? fmtNum(s.pts_s, 6) + ' s' : '—'}</dd><dt>Pre-roll vs video</dt><dd>${s.preroll_s != null ? fmtNum(s.preroll_s) + ' s' : '—'}</dd>
<dt>Break duration</dt><dd>${s.duration_s != null ? fmtNum(s.duration_s) + ' s' : '—'}</dd><dt>Auto return</dt><dd>${s.auto_return ?? '—'}</dd>
<dt>Position</dt><dd>${esc(sctePosition(s))} · byte ${e.byte_offset ?? '—'}</dd><dt>CRC</dt><dd>${esc(e.crc32 || '')} ${e.crc_ok ? 'valid' : 'INVALID'}</dd>
<dt>Raw section</dt><dd>${esc(e.raw_hex)}</dd></div><div class="tree">${tree(e, 'splice_info_section')}</div>`;
  $('#event-dialog').showModal();
}
$('#close-event').onclick = () => $('#event-dialog').close();

/* ------------------------------------------------------------ files */
/* Cycle 27: one listing for every function. GET /api/library?kind=all feeds the TS Analyzer select (rows with kinds.ts,
   grouped by root) and the Inspector selects (every video row). A server without /api/library (404) keeps /api/files. */
const fileOptionLabel = (f) => {
  const g = fileGroup(f);
  return `${f.meta?.title ? esc(mediaName(f)) + (f.meta.reference ? ` [${esc(f.meta.reference)}]` : '') + ' · ' : ''}${PQ_ROLES[f.meta?.role] ? `[${PQ_ROLES[f.meta.role].toLowerCase()}] ` : ''}${esc(f.name)} · ${fmtBytes(f.size)}${g ? ` · ${g.label && !String(f.meta?.title || '').endsWith(g.label) ? esc(g.label) + ' · ' : ''}group ${esc(groupTitle(g))}` : ''}`;
};
/* Cycle 30: members of a multi-stream capture group (docs/cycle30-multi-capture.md section 4). The group comes from
   meta.origin.group (written by the server); a file with no origin whose name ends in -g<6 hex> is still recognised as a
   member (no label, no name). Pure helpers, unit-tested with node in tests/cycle30/ui. */
const GROUP_NAME_SUFFIX = /-g([0-9a-f]{6})\.ts$/;
function fileGroup(f) {
  const o = f?.meta?.origin,
    g = o && o.kind === 'capture' && o.group && o.group.id ? o.group : null;
  if (g)
    return {
      id: String(g.id), name: g.name || '', label: g.label || '', size: g.size || (g.members || []).length || null,
      index: Number.isInteger(g.index) ? g.index : null, mode: g.mode || '', t0: g.t0 || null,
      members: g.members || [], derived: false,
    };
  const m = GROUP_NAME_SUFFIX.exec(f?.name || '');
  return m ? { id: 'g' + m[1], name: '', label: '', size: null, index: null, mode: '', t0: null, members: [], derived: true } : null;
}
const groupTitle = (g) => g.name || `group ${g.id}`;
function groupSiblings(files, group) {
  if (!group) return [];
  return files
    .map((f) => ({ f, g: fileGroup(f) }))
    .filter((x) => x.g && x.g.id === group.id)
    .sort((a, b) => (a.g.index ?? 99) - (b.g.index ?? 99) || String(a.f.name).localeCompare(String(b.f.name)))
    .map((x) => x.f);
}
// Files of one group stay together (at the position of the group's first file); a single file keeps its place.
function orderForGroups(files) {
  const out = [], done = new Set();
  for (const f of files) {
    const g = fileGroup(f);
    if (!g) out.push(f);
    else if (!done.has(g.id)) {
      done.add(g.id);
      out.push(...groupSiblings(files, g));
    }
  }
  return out;
}
function groupHeaderText(files, g) {
  const sib = groupSiblings(files, g), n = g.size || sib.length;
  const bytes = sib.reduce((sum, f) => sum + (f.size || 0), 0);
  return `Group · ${g.name || g.id}${g.t0 ? ' · ' + fmtTime(g.t0) : ''} · ${n} file${n === 1 ? '' : 's'}${bytes ? ' · ' + fmtBytes(bytes) : ''}`;
}
// headers: the TS Analyzer select shows a disabled "Group · name · time · 2 files" row above the members.
const fileOptions = (files, grouped, headers = false) => {
  const build = (rows) => {
    const seen = new Set();
    return orderForGroups(rows)
      .map((f) => {
        const g = headers ? fileGroup(f) : null;
        let head = '';
        if (g && !seen.has(g.id)) {
          seen.add(g.id);
          head = `<option value="" disabled>${esc(groupHeaderText(rows, g))}</option>`;
        }
        return `${head}<option value="${esc(f.path)}">${g ? '   ' : ''}${fileOptionLabel(f)}</option>`;
      })
      .join('');
  };
  if (!grouped) return build(files);
  const groups = new Map();
  files.forEach((f) => {
    const key = f.root_label || f.root || '';
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(f);
  });
  return [...groups]
    .map(([label, rows]) => {
      const options = build(rows);
      return groups.size > 1 && label ? `<optgroup label="${esc(label)}">${options}</optgroup>` : options;
    })
    .join('');
};
async function loadFiles() {
  try {
    let all, legacy = false;
    try {
      all = (await api('/api/library?kind=all')).files;
    } catch (e) {
      if (!/not found/i.test(e.message)) throw e;
      legacy = true;
      all = (await api('/api/files')).files;
    }
    const tsFiles = legacy ? all : all.filter((f) => f.kinds?.ts);
    state.files = all;
    $$('.file-select').forEach((sel) => {
      const current = sel.value;
      const src = sel.classList.contains('src-file');
      sel.innerHTML =
        `<option value="">${src ? '— choose file —' : '— choose a capture —'}</option>` +
        (src ? fileOptions(all, false) : fileOptions(tsFiles, !legacy, true));
      if (current) sel.value = current;
    });
    updateCaptureDelete();
  } catch (e) {
    toast(e.message);
  }
}

function updateCaptureDelete() {
  const file = state.files.find(
    (item) => item.path === $('#analyze-file').value,
  );
  $('#delete-capture').disabled = !(file?.delete_api || file?.deletable);
  $('#download-ts').disabled = !file;
  $('#analyze-compare-pq').disabled = !file;
  $('#download-pcap').disabled = !file?.pcap_available;
  $('#download-pcap').title = file?.pcap_available
    ? 'Download the original PCAP'
    : 'No original PCAP was recorded; network headers and timestamps cannot be reconstructed from TS.';
  renderAnalyzeGroupBar(file);
}
function captureDownload(path, format) {
  const link = document.createElement('a');
  link.href =
    '/api/capture/download?path=' +
    encodeURIComponent(path) +
    '&format=' +
    format;
  link.download = '';
  link.click();
}
$('#download-ts').onclick = () =>
  captureDownload($('#analyze-file').value, 'ts');
$('#download-pcap').onclick = () =>
  captureDownload($('#analyze-file').value, 'pcap');
$('#analyze-file').addEventListener('change', updateCaptureDelete);
$('#delete-capture').onclick = async () => {
  const file = state.files.find(
    (item) => item.path === $('#analyze-file').value,
  );
  if (file && fileGroup(file) && groupSiblings(state.files, fileGroup(file)).length > 1)
    return deleteGroupFlow(file, false);
  if (
    !(file?.delete_api || file?.deletable) ||
    !confirm(
      `Permanently delete ${file.name} (${fmtBytes(file.size)})?\n\n${file.path}\n\nThis cannot be undone. Saved analysis reports will be kept.`,
    )
  )
    return;
  $('#delete-capture').disabled = true;
  try {
    // The row's delete_api: /api/capture for captures, /api/library/file for uploads and PQ files (both in-use guarded).
    const result = await api(file.delete_api || '/api/capture', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: file.path }),
    });
    toast(`Deleted ${file.name} (${fmtBytes(result.bytes)})`);
    await loadFiles();
  } catch (error) {
    toast(error.message);
  } finally {
    updateCaptureDelete();
  }
};

/* ------------------------------------------------------------ analyzer */
function updateDatabaseScope() {
  const scope = $('#database-form input[name="scope"]:checked').value;
  $('#database-record').disabled = scope !== 'analysis';
  $('#database-stream').disabled = scope !== 'stream';
  $('#database-reset-label').classList.toggle('hidden', scope !== 'stream');
  $('#database-warning').textContent =
    scope === 'all'
      ? 'Permanently delete all analyses, alarms, SCTE-35 events, and stored metrics. Capture files and input configuration are kept. Monitoring continues and will create new records. Live counters are not reset.'
      : scope === 'stream'
        ? 'Permanently delete the stored bitrate/network history, alarms and SCTE-35 events of this input, and clear its live graph. Capture files, analyses and the input configuration are kept. Monitoring continues.'
        : 'Permanently delete the selected analysis report only. Capture files and other database records are kept.';
}
async function openDatabaseDialog(scope = 'analysis', streamId = '') {
  try {
    await loadAnalyses();
    $('#database-form').reset();
    $('#database-error').textContent = '';
    $('#database-record').innerHTML =
      '<option value="">Choose an analysis record</option>' +
      state.analyses
        .map(
          (record) =>
            `<option value="${record.id}" ${record.status === 'running' ? 'disabled' : ''}>#${record.id} | ${esc(record.path.split('/').pop())} | ${esc(record.status)} | ${fmtTime(record.ts)}</option>`,
        )
        .join('');
    if (state.report?.status !== 'running' && state.report?.id)
      $('#database-record').value = String(state.report.id);
    $('#database-stream').innerHTML =
      '<option value="">Choose an input</option>' +
      state.streams
        .map(
          (s) =>
            `<option value="${esc(s.id)}">${esc(s.name)} (${esc(s.id)})</option>`,
        )
        .join('');
    $('#database-stream').value = streamId;
    $(`#database-form input[name="scope"][value="${scope}"]`).checked = true;
    updateDatabaseScope();
    $('#database-dialog').showModal();
  } catch (error) {
    toast(error.message);
  }
}

/* Cycle 24: Admin > Maintenance > Media cache (docs/cycle24-media-cache-cleaning.md 3.6). GET /api/cache, POST
   /api/cache/plan (dry-run preview) then POST /api/cache/clean {plan_id}; PUT /api/cache/settings (validated on the
   server, applied without restart); results of deleted files: GET /api/cache/results, POST /api/cache/results/clean
   with typed DELETE. Nothing is removed without a preview. */
const MC = {
  data: null,
  plan: null,
  ORDER: ['proxy', 'frames', 'signature', 'index', 'probe', 'garbage', 'legacy'],
  NAMES: {
    garbage: 'Leftovers',
    legacy: 'Old leftovers',
    frames: 'Decoded frames',
    proxy: 'Playback proxies',
    signature: 'Alignment signatures',
    probe: 'HDR and audio probes',
    index: 'Frame indexes',
    results: 'Job results',
  },
  HINTS: {
    garbage: 'temporary files of interrupted builds, files being deleted',
    legacy: 'files from before cache management (old alignment files, stray temporary files); removed only by you',
  },
  ago(t) {
    if (!t) return '—';
    const s = Math.max(0, Date.now() / 1000 - t);
    if (s < 90) return `${Math.round(s)} s ago`;
    if (s < 5400) return `${Math.round(s / 60)} min ago`;
    if (s < 2 * 86400) return `${Math.round(s / 3600)} h ago`;
    return `${Math.round(s / 86400)} days ago`;
  },
  async load() {
    $('#mc-error').textContent = '';
    try {
      this.data = await api('/api/cache', { timeout: 90000 });
      this.render();
    } catch (e) {
      $('#mc-error').textContent = `Media cache: ${e.message}`;
    }
  },
  render() {
    const d = this.data;
    if (!d.available) {
      $('#mc-summary').innerHTML = `<p class="muted-text">${esc(d.reason || 'Cache management is not available on this server.')}</p>`;
      $('#mc-classes tbody').innerHTML = '';
      return;
    }
    const r = d.resolved,
      fs = d.fs,
      stat = (label, value, sub, cls = '') =>
        `<div class="fleet-stat${cls ? ' ' + cls : ''}"><span>${label}</span><strong>${value}</strong><small>${sub}</small></div>`,
      mode = { on: 'On', 'dry-run': 'Preview only', off: 'Off' }[d.mode] || d.mode,
      state = { normal: 'disk space normal', high: 'freeing space (below start level)', emergency: 'emergency: new cache files refused' }[d.state] || d.state,
      last = d.last_run && d.last_run.at ? `last run ${this.ago(d.last_run.at)}, removed ${d.last_run.removed} (${fmtBytes(d.last_run.freed_bytes)})` : 'not run yet';
    $('#mc-summary').innerHTML =
      stat('Disk free', fmtBytes(fs.free), `of ${fmtBytes(fs.total)} · cleaning starts below ${fmtBytes(r.high_free)}`, d.state === 'emergency' ? 'mc-bad' : '') +
      stat('Media cache', fmtBytes(d.managed_bytes), `limit ${fmtBytes(r.max_total)}`) +
      stat('Removable now', fmtBytes(d.reclaimable_bytes), 'unused, not pinned, past the grace period') +
      stat('Automatic cleaning', esc(mode), `${esc(state)} · ${esc(last)}`);
    const by = Object.fromEntries(d.classes.map((c) => [c.class, c]));
    $('#mc-classes tbody').innerHTML = this.ORDER.filter((k) => by[k] && (by[k].entries || !['garbage', 'legacy'].includes(k)))
      .map((k) => {
        const c = by[k],
          over = c.budget != null && c.bytes > c.budget,
          reuse = c.reuse_7d == null ? '—' : fmtNum(c.reuse_7d, 1),
          hint = this.HINTS[k] ? `<br><small class="hint-text">${esc(this.HINTS[k])}</small>` : '',
          orphans = c.orphans ? `<br><small class="hint-text">${c.orphans} can never be used again</small>` : '';
        return `<tr><th scope="row">${esc(this.NAMES[k] || c.label)}${hint}${orphans}</th><td class="num">${fmtBytes(c.bytes)}</td><td class="num">${c.entries.toLocaleString()}</td><td>${esc(this.ago(c.oldest_access))}</td><td class="num">${reuse}</td><td class="num">${c.leased || '—'}</td><td class="num">${c.pinned || '—'}</td><td class="num${over ? ' mc-over' : ''}">${c.budget == null ? '—' : fmtBytes(c.budget)}${over ? ' <span class="sr-only">(over the limit)</span>' : ''}</td><td><small>${esc(c.rebuild)}</small></td><td><button type="button" class="mc-clean" data-cls="${k}" ${c.entries ? '' : 'disabled'} aria-label="Clean ${esc(this.NAMES[k] || c.label)}">Clean…</button></td></tr>`;
      })
      .join('');
    $$('#mc-classes .mc-clean').forEach((b) => (b.onclick = () => this.openPlan([b.dataset.cls])));
    const res = d.results || {};
    $('#mc-results-line').textContent = `${res.entries || 0} results (${fmtBytes(res.bytes || 0)}): ${res.pq || 0} PQ comparisons, ${res.media_jobs || 0} alignment and caption jobs. ${res.sources_gone || 0} belong to deleted files (${fmtBytes(res.sources_gone_bytes || 0)}).`;
    this.fillSettings(d.settings);
    $('#mc-effective').textContent = `Effective on this ${fmtBytes(fs.total)} disk: total ${fmtBytes(r.max_total)}, proxies ${fmtBytes(r.budgets.proxy)}, frames ${fmtBytes(r.budgets.frames)}, signatures ${fmtBytes(r.budgets.signature)}, indexes ${fmtBytes(r.budgets.index)}, probes ${fmtBytes(r.budgets.probe)}; cleaning from ${fmtBytes(r.high_free)} free until ${fmtBytes(r.low_free)} free; emergency below ${fmtBytes(r.floor)} free. Grace after last use: frames ${healthAgo(r.grace_s.frames)}, proxies ${healthAgo(r.grace_s.proxy)}, signatures and indexes ${healthAgo(r.grace_s.index)}.`;
    $('#mc-events tbody').innerHTML =
      (d.events || [])
        .map(
          (e) =>
            `<tr><td>${fmtTime(e.ts)}</td><td>${esc(e.action)}</td><td>${esc(this.NAMES[e.cls] || e.cls || '')}</td><td class="mono wrap">${esc((e.key || '').slice(0, 60))}</td><td class="num">${e.bytes ? fmtBytes(e.bytes) : '—'}</td><td>${esc(e.reason || '')}</td><td>${esc(e.actor || '')}</td></tr>`,
        )
        .join('') || '<tr><td colspan="7">No cleaner events yet.</td></tr>';
  },
  fillSettings(s) {
    const f = $('#mc-settings');
    if (f.contains(document.activeElement)) return; // do not overwrite while the user edits
    f.mode.value = s.mode;
    for (const k of ['max_total', 'high_watermark', 'low_watermark', 'floor', 'floor_min', 'pin_days', 'stale_days', 'interval_s']) f[k].value = s[k];
    for (const k of Object.keys(s.budgets)) if (f['b_' + k]) f['b_' + k].value = s.budgets[k];
    $('[data-mc="max_total_cap"]').textContent = s.max_total_cap;
  },
  async saveSettings(ev) {
    ev.preventDefault();
    const f = ev.target,
      num = (k) => Number(f[k].value),
      body = {
        mode: f.mode.value,
        max_total: f.max_total.value.trim(),
        high_watermark: f.high_watermark.value.trim(),
        low_watermark: f.low_watermark.value.trim(),
        floor: f.floor.value.trim(),
        floor_min: f.floor_min.value.trim(),
        pin_days: num('pin_days'),
        stale_days: num('stale_days'),
        interval_s: num('interval_s'),
        budgets: Object.fromEntries(['frames', 'proxy', 'signature', 'index', 'probe'].map((k) => [k, f['b_' + k].value.trim()])),
      };
    $('#mc-settings-error').textContent = '';
    try {
      await api('/api/cache/settings', { method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body) });
      toast('Media cache settings saved; the cleaner uses them from its next run.');
      document.activeElement?.blur();
      this.load();
    } catch (e) {
      $('#mc-settings-error').textContent = e.message;
    }
  },
  defaults() {
    if (!this.data?.defaults) return;
    document.activeElement?.blur();
    this.fillSettings({ ...this.data.defaults, budgets: { ...this.data.defaults.budgets } });
    $('#mc-settings-error').textContent = 'Defaults filled in; press Save cache settings to apply them.';
  },
  openPlan(classes) {
    const d = this.data;
    if (!d?.available) return;
    this.plan = null;
    $('#mc-plan-run').disabled = true;
    $('#mc-plan-error').textContent = '';
    $('#mc-plan-result').innerHTML = '';
    $('#mc-plan-older').value = 0;
    $('#mc-plan-orphans').checked = false;
    $('#mc-plan-pinned').checked = false;
    const by = Object.fromEntries(d.classes.map((c) => [c.class, c]));
    $('#mc-plan-classes').innerHTML = this.ORDER.filter((k) => by[k] && (by[k].entries || !['garbage', 'legacy'].includes(k)))
      .map(
        (k) =>
          `<label class="check"><input type="checkbox" value="${k}" ${classes.includes(k) ? 'checked' : ''} /> ${esc(this.NAMES[k])} <span class="muted-text">${fmtBytes(by[k].bytes)}</span></label>`,
      )
      .join('');
    $('#mc-plan-title').textContent = classes.length === 1 ? `Clean ${this.NAMES[classes[0]].toLowerCase()}` : 'Clean all cache';
    $('#mc-plan-dialog').showModal();
    this.preview();
  },
  async preview() {
    const classes = $$('#mc-plan-classes input:checked').map((i) => i.value);
    $('#mc-plan-run').disabled = true;
    $('#mc-plan-error').textContent = '';
    if (!classes.length) {
      $('#mc-plan-result').innerHTML = '<p class="muted-text">Choose at least one class.</p>';
      return;
    }
    $('#mc-plan-result').innerHTML = '<p class="muted-text">Preparing the preview…</p>';
    try {
      const p = (this.plan = await api('/api/cache/plan', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        timeout: 120000,
        body: JSON.stringify({
          classes,
          older_than_days: Number($('#mc-plan-older').value) || 0,
          orphans_only: $('#mc-plan-orphans').checked,
          include_pinned: $('#mc-plan-pinned').checked,
        }),
      }));
      const row = (c, why) =>
        `<tr><td>${esc(this.NAMES[c.cls] || c.cls)}</td><td class="wrap">${esc(c.source_name || c.key.split('/').pop())}${c.orphan ? ' <small class="hint-text">(can never be used again)</small>' : ''}</td><td class="num">${fmtBytes(c.bytes)}</td><td>${esc(this.ago(c.last_access))}</td><td>${esc(why)}</td></tr>`;
      const rebuild = Object.entries(p.rebuild || {})
        .map(([k, v]) => `${this.NAMES[k]}: ${v}`)
        .join('; ');
      $('#mc-plan-result').innerHTML =
        `<p class="mc-plan-sum"><strong>${p.remove_count.toLocaleString()} entries, ${fmtBytes(p.bytes)}</strong> would be removed; free space ${fmtBytes(p.free_bytes)} → ${fmtBytes(p.free_after)}. ${p.skipped_count.toLocaleString()} kept.${rebuild ? `<br><small class="hint-text">Rebuilt when needed: ${esc(rebuild)}.</small>` : ''}</p>` +
        (p.remove_count
          ? `<details open><summary>To remove (${p.remove_count})</summary><div class="table-wrap mc-plan-table"><table class="kv-table"><thead><tr><th scope="col">Class</th><th scope="col">File</th><th scope="col" class="num">Size</th><th scope="col">Last use</th><th scope="col">Why</th></tr></thead><tbody>${p.remove.map((c) => row(c, c.reason)).join('')}</tbody></table></div>${p.remove_count > p.remove.length ? `<p class="hint-text">First ${p.remove.length} shown.</p>` : ''}</details>`
          : '') +
        (p.skipped_count
          ? `<details><summary>Kept (${p.skipped_count})</summary><div class="table-wrap mc-plan-table"><table class="kv-table"><thead><tr><th scope="col">Class</th><th scope="col">File</th><th scope="col" class="num">Size</th><th scope="col">Last use</th><th scope="col">Why kept</th></tr></thead><tbody>${p.skipped.map((c) => row(c, c.reason)).join('')}</tbody></table></div></details>`
          : '');
      $('#mc-plan-run').disabled = !p.remove_count;
    } catch (e) {
      $('#mc-plan-result').innerHTML = '';
      $('#mc-plan-error').textContent = e.message;
    }
  },
  async run() {
    if (!this.plan) return;
    $('#mc-plan-run').disabled = true;
    try {
      const r = await api('/api/cache/clean', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        timeout: 300000,
        body: JSON.stringify({ plan_id: this.plan.id }),
      });
      this.plan = null;
      $('#mc-plan-dialog').close();
      toast(`Removed ${r.removed} cache entries (${fmtBytes(r.freed_bytes)})${r.skipped_count ? `; ${r.skipped_count} kept because they were used since the preview` : ''}.`);
      this.load();
    } catch (e) {
      $('#mc-plan-error').textContent = e.message;
    }
  },
  async openResults() {
    $('#mc-results-form').reset();
    $('#mc-results-error').textContent = '';
    $('#mc-results-dialog').showModal();
    await this.listResults();
  },
  async listResults() {
    const any = $('#mc-results-any').checked;
    $('#mc-results-list').innerHTML = '<p class="muted-text">Loading…</p>';
    try {
      const r = await api('/api/cache/results' + (any ? '?any=1' : ''));
      const eligible = new Set(r.eligible),
        rows = r.items.filter((i) => eligible.has(i.kind + ':' + i.id));
      this.resultIds = rows.map((i) => i.kind + ':' + i.id);
      $('#mc-results-list').innerHTML = rows.length
        ? `<p><strong>${rows.length} results, ${fmtBytes(r.eligible_bytes)}</strong></p><ul class="mc-results-ul">${rows
            .map((i) => `<li><span>${esc(i.label)}</span> <small class="hint-text">${fmtBytes(i.bytes)} · missing: ${esc(i.missing.map((m) => m.split('/').pop()).join(', '))}</small></li>`)
            .join('')}</ul>`
        : '<p class="muted-text">No results belong to deleted files.</p>';
      $('#mc-results-submit').disabled = !rows.length;
    } catch (e) {
      $('#mc-results-list').innerHTML = '';
      $('#mc-results-error').textContent = e.message;
    }
  },
  async cleanResults(ev) {
    ev.preventDefault();
    if (!ev.target.reportValidity()) return;
    try {
      const r = await api('/api/cache/results/clean', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ confirmation: ev.target.confirmation.value, ids: this.resultIds || [], any_missing: $('#mc-results-any').checked }),
      });
      $('#mc-results-dialog').close();
      toast(`Removed ${r.removed} results (${fmtBytes(r.freed_bytes)})${r.skipped.length ? `; ${r.skipped.length} kept` : ''}.`);
      this.load();
    } catch (e) {
      $('#mc-results-error').textContent = e.message;
    }
  },
};

/* Cycle 24: Inspector "Keep in cache": pins the cache entries (proxy, index, signatures, frames) built from the open
   files, so the cache cleaner keeps them for later comparisons. POST /api/cache/pins {path, pin}. */
const CachePin = {
  paths() {
    return ['a', 'b'].map((s) => Insp.src[s]?.path).filter(Boolean);
  },
  async refresh() {
    const btn = $('#cache-pin-btn'),
      paths = this.paths();
    if (!btn) return;
    btn.disabled = !paths.length;
    if (!paths.length) return btn.setAttribute('aria-pressed', 'false');
    try {
      const states = await Promise.all(paths.map((p) => api('/api/cache/pins?path=' + encodeURIComponent(p))));
      const pinned = states.every((s) => s.pinned);
      btn.setAttribute('aria-pressed', String(pinned));
      btn.textContent = pinned ? 'Kept in cache ✓' : 'Keep in cache';
    } catch {
      btn.disabled = true; // an older server without cache management
    }
  },
  async toggle() {
    const pin = $('#cache-pin-btn').getAttribute('aria-pressed') !== 'true';
    try {
      let count = 0;
      for (const path of this.paths())
        count += (await api('/api/cache/pins', { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path, pin }) })).entries;
      toast(pin ? `${count} cache entries of these files are kept until you release them.` : 'These files\' cache entries can be cleaned again.');
    } catch (e) {
      toast(e.message);
    }
    this.refresh();
  },
};
$('#cache-pin-btn').onclick = () => CachePin.toggle();
ADMIN_LOADERS['admin-maintenance'] = () => MC.load();
$('#mc-refresh').onclick = () => MC.load();
$('#mc-clean-all').onclick = () => MC.openPlan(MC.ORDER);
$('#mc-plan-preview').onclick = () => MC.preview();
$('#mc-plan-classes').onchange = () => MC.preview();
$('#mc-plan-run').onclick = () => MC.run();
$('#mc-plan-cancel').onclick = () => $('#mc-plan-dialog').close();
$('#mc-settings').onsubmit = (ev) => MC.saveSettings(ev);
$('#mc-defaults').onclick = () => MC.defaults();
$('#mc-results-clean').onclick = () => MC.openResults();
$('#mc-results-any').onchange = () => MC.listResults();
$('#mc-results-cancel').onclick = () => $('#mc-results-dialog').close();
$('#mc-results-form').onsubmit = (ev) => MC.cleanResults(ev);
$('#clean-database').onclick = () => openDatabaseDialog();
$$('#database-form input[name="scope"]').forEach(
  (input) => (input.onchange = updateDatabaseScope),
);
$('#cancel-database').onclick = () => $('#database-dialog').close();
$('#database-form').onsubmit = async (event) => {
  event.preventDefault();
  if (!event.target.reportValidity()) return;
  const form = new FormData(event.target),
    scope = form.get('scope'),
    analysisId = Number(form.get('analysis_id'));
  $('#database-submit').disabled = true;
  $('#database-error').textContent = 'Cleaning database...';
  try {
    const result = await api('/api/database', {
      method: 'DELETE',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        scope,
        analysis_id: analysisId,
        stream_id: form.get('stream_id'),
        reset_counters: form.has('reset_counters'),
        confirmation: form.get('confirmation'),
      }),
    });
    if (
      scope === 'all' ||
      (scope === 'analysis' && state.report?.id === analysisId)
    ) {
      state.report = null;
      $('#report-head').innerHTML = '<p>Select a completed analysis.</p>';
      $('#report-tabs').innerHTML = '';
      $('#report-body').innerHTML = '';
    }
    $('#database-dialog').close();
    await Promise.all([loadAnalyses(), loadAlarms(), loadScte(), refresh()]);
    const total = Object.values(result.deleted).reduce(
      (sum, count) => sum + count,
      0,
    );
    toast(
      result.warning ||
        (scope === 'stream'
          ? `Deleted ${total} stored records of ${form.get('stream_id')}${result.counters_reset ? '; live counters reset' : ''}.`
          : `Deleted ${total} database records. Database compacted.`),
    );
  } catch (error) {
    $('#database-error').textContent = error.message;
  } finally {
    $('#database-submit').disabled = false;
  }
};

function renderAnalyses() {
  $('#analysis-list').innerHTML =
    state.analyses
      .map((a) => {
        const name = a.path.split('/').pop(),
          p = a.progress,
          c = a.capture || {};
        const status =
          a.status === 'running' && p != null
            ? `running ${Math.round(p * 100)}%`
            : a.status;
        const about = c.description
          ? `<span title="${esc(c.description)}">${esc(c.description.length > 90 ? c.description.slice(0, 90) + '…' : c.description)}</span>`
          : '';
        return `<div class="job ${state.report?.id === a.id ? 'active' : ''}" data-job="${a.id}"><strong>#${a.id} · ${esc(status)}</strong><span class="job-title">${esc(c.title || name)}${c.reference ? ` · ${esc(c.reference)}` : ''}</span>${c.title ? `<span>${esc(name)}</span>` : ''}${about}<span>${fmtTime(a.ts)}</span>${a.status === 'running' ? `<div class="bar"><i style="width:${Math.round((p || 0) * 100)}%"></i></div>` : ''}${a.error ? `<span style="color:var(--red)">${esc(a.error)}</span>` : ''}</div>`;
      })
      .join('') || '<div class="job">No analyses yet.</div>';
  $$('[data-job]').forEach(
    (e) => (e.onclick = () => openReport(+e.dataset.job)),
  );
}
async function loadAnalyses() {
  const before = new Map(state.analyses.map((a) => [a.id, a.status]));
  state.analyses = await api('/api/analyses?limit=200');
  renderAnalyses();
  const done = state.analyses.find(
    (a) => before.get(a.id) === 'running' && a.status === 'complete',
  );
  if (done) {
    toast(`Analysis #${done.id} complete`);
    loadScte();
    if (!state.report || state.report.id === done.id) openReport(done.id);
  }
}
async function openReport(id) {
  try {
    const a = await api('/api/analysis/' + id);
    state.report = a;
    renderAnalyses();
    if (a.status !== 'complete') {
      $('#report-head').innerHTML =
        `<h2>#${a.id} ${esc(a.status)}</h2><p>${esc(a.error || 'Analysis is running…')}</p>`;
      $('#report-tabs').innerHTML = '';
      $('#report-body').innerHTML = '';
      return;
    }
    renderReport();
  } catch (e) {
    toast(e.message);
  }
}
/* ------------------------------------------------------------ chart helper for offline reports */
const Chart = {
  specs: new Map(),
  fmtTime(t, span) {
    if (span < 30) return t.toFixed(2) + ' s';
    const h = Math.floor(t / 3600),
      m = Math.floor((t % 3600) / 60),
      s = Math.floor(t % 60),
      pad = (v) => String(v).padStart(2, '0');
    return h ? `${h}:${pad(m)}:${pad(s)}` : `${m}:${pad(s)}`;
  },
  card(id, title, note = '') {
    return `<div class="chart-card"><div class="graph-head"><div><h3>${esc(title)}</h3><span class="mono" id="${id}-label"></span></div></div><canvas id="${id}" height="220"></canvas>
<div class="legend" id="${id}-legend"></div><p class="mono hint">${esc(note)}${note ? ' · ' : ''}Move over the chart for values · drag to zoom · double-click to reset</p></div>`;
  },
  draw(id, spec) {
    spec.hidden = spec.hidden || new Set();
    this.specs.set(id, spec);
    const c = $('#' + id);
    if (!c) return;
    if (!c.dataset.bound) {
      c.dataset.bound = '1';
      const dataX = (ev) => {
        const g = c._geom,
          px = ev.offsetX;
        return (
          g.x0 +
          (g.x1 - g.x0) *
            Math.min(Math.max((px - g.L) / (g.w - g.L - g.R), 0), 1)
        );
      };
      c.onmousemove = (ev) => {
        if (!c._geom) return;
        this.render(id, {
          x: dataX(ev),
          drag: c._drag ? { from: c._drag, to: dataX(ev) } : null,
        });
      };
      c.onmouseleave = () => {
        c._drag = null;
        this.render(id);
      };
      c.onmousedown = (ev) => {
        if (c._geom) c._drag = dataX(ev);
        c._dragPx = ev.offsetX;
      };
      c.onmouseup = (ev) => {
        const from = c._drag;
        c._drag = null;
        if (from == null || Math.abs(ev.offsetX - c._dragPx) < 6) return;
        const to = dataX(ev);
        this.specs.get(id).zoom = [Math.min(from, to), Math.max(from, to)];
        this.render(id);
      };
      c.ondblclick = () => {
        delete this.specs.get(id).zoom;
        this.render(id);
      };
    }
    const legend = $('#' + id + '-legend');
    if (legend) {
      legend.innerHTML = spec.series
        .map(
          (s) =>
            `<label class="${spec.hidden.has(s.name) ? 'dim' : ''}"><input type="checkbox" ${spec.hidden.has(s.name) ? '' : 'checked'} data-s="${esc(s.name)}"><i${swatch(s.color)}></i>${esc(s.name)}</label>`,
        )
        .join('');
      $$('#' + id + '-legend input').forEach(
        (cb) =>
          (cb.onchange = () => {
            cb.checked
              ? spec.hidden.delete(cb.dataset.s)
              : spec.hidden.add(cb.dataset.s);
            this.render(id);
            legend
              .querySelectorAll('label')
              .forEach((l) =>
                l.classList.toggle('dim', !l.querySelector('input').checked),
              );
          }),
      );
    }
    this.render(id);
  },
  render(id, hover = null) {
    const c = $('#' + id),
      spec = this.specs.get(id);
    if (!c || !spec) return;
    const { w, h, dpr } = sizeCanvas(c);
    if (!w) return;
    const g = c.getContext('2d');
    g.scale(dpr, dpr);
    g.clearRect(0, 0, w, h);
    g.font = '11px monospace';
    const series = spec.series.filter((s) => !spec.hidden.has(s.name)),
      allX = spec.series.flatMap((s) => s.x);
    if (!allX.length) {
      g.fillStyle = chartAxis();
      g.fillText('No data', 12, 30);
      return;
    }
    let [x0, x1] = spec.zoom || [Math.min(...allX), Math.max(...allX)];
    if (x1 <= x0) x1 = x0 + 1;
    const inRange = (s) =>
      s.x.map((xv, i) => i).filter((i) => s.x[i] >= x0 && s.x[i] <= x1);
    const values = series
      .flatMap((s) =>
        inRange(s)
          .flatMap((i) => [s.y?.[i], s.lo?.[i], s.hi?.[i]])
          .filter((v) => v != null),
      )
      .concat((spec.hlines || []).map((l) => l.y));
    const clamp = spec.clampY || [-Infinity, Infinity];
    let lo = Math.max(Math.min(...(values.length ? values : [0])), clamp[0]),
      hi = Math.min(Math.max(...(values.length ? values : [1])), clamp[1]);
    if (spec.zeroBase) lo = Math.min(lo, 0);
    if (hi - lo < 1e-9) {
      hi += 1;
      lo -= 1;
    }
    const pad = (hi - lo) * 0.06;
    hi += pad;
    if (!spec.zeroBase || lo < 0) lo -= pad;
    const L = 78,
      R = 10,
      T = 8,
      B = 22,
      px = (v) => L + ((w - L - R) * (v - x0)) / (x1 - x0),
      py = (v) =>
        T +
        (h - T - B) * (1 - (Math.min(Math.max(v, lo), hi) - lo) / (hi - lo));
    c._geom = { L, R, w, x0, x1 };
    const fmtY = spec.fmtY || ((v) => fmtNum(v, 1)),
      span = x1 - x0;
    g.strokeStyle = chartGrid();
    g.fillStyle = chartAxis();
    for (let i = 0; i <= 4; i++) {
      const v = lo + ((hi - lo) * i) / 4,
        y = py(v);
      g.beginPath();
      g.moveTo(L, y);
      g.lineTo(w - R, y);
      g.stroke();
      g.fillText(fmtY(v), 2, y + 4);
    }
    for (let i = 0; i <= 4; i++) {
      const t = x0 + (span * i) / 4;
      g.fillText(
        (spec.fmtX ? spec.fmtX(t, span) : this.fmtTime(t, span)) + (spec.xZone && !i ? ' ' + zoneAbbr(t) : ''),
        Math.min(Math.max(px(t) - 20, L - 10), w - 60),
        h - 5,
      );
    }
    for (const l of spec.hlines || []) {
      g.strokeStyle = tc(l.color || '#c33d32');
      g.setLineDash([6, 4]);
      g.beginPath();
      g.moveTo(L, py(l.y));
      g.lineTo(w - R, py(l.y));
      g.stroke();
      g.setLineDash([]);
      g.fillStyle = tc(l.color || '#c33d32');
      g.fillText(l.label || '', L + 4, py(l.y) - 3);
    }
    for (const s of series) {
      const idx = inRange(s);
      if (!idx.length) continue;
      if (s.lo && s.hi) {
        g.fillStyle = tc(s.color) + '33';
        g.beginPath();
        idx.forEach((i, k) =>
          k
            ? g.lineTo(px(s.x[i]), py(s.hi[i]))
            : g.moveTo(px(s.x[i]), py(s.hi[i])),
        );
        for (let k = idx.length - 1; k >= 0; k--)
          g.lineTo(px(s.x[idx[k]]), py(s.lo[idx[k]]));
        g.closePath();
        g.fill();
      }
      g.strokeStyle = tc(s.color);
      g.lineWidth = s.width || 1.4;
      g.beginPath();
      idx.forEach((i, k) => {
        const v = s.y ? s.y[i] : s.hi[i];
        k ? g.lineTo(px(s.x[i]), py(v)) : g.moveTo(px(s.x[i]), py(v));
      });
      g.stroke();
    }
    g.lineWidth = 1;
    for (const m of spec.markers || [])
      if (m.x >= x0 && m.x <= x1) {
        g.strokeStyle = tc('#c33d32');
        g.beginPath();
        g.moveTo(px(m.x), T);
        g.lineTo(px(m.x), h - B);
        g.stroke();
      }
    if (hover?.drag) {
      g.fillStyle = tc('#285ea8') + '33';
      const a = px(hover.drag.from),
        b = px(hover.drag.to);
      g.fillRect(Math.min(a, b), T, Math.abs(b - a), h - T - B);
    }
    if (hover && hover.x != null) {
      g.strokeStyle = tc('#17202a') + '88';
      g.beginPath();
      g.moveTo(px(hover.x), T);
      g.lineTo(px(hover.x), h - B);
      g.stroke();
      const rows = [
        spec.fmtX
          ? spec.fmtX(hover.x, span, true)
          : `t = ${this.fmtTime(hover.x, span)}${span >= 30 ? ` (${hover.x.toFixed(1)} s)` : ''}`,
      ];
      for (const s of series) {
        let best = null;
        s.x.forEach((xv, i) => {
          if (
            best == null ||
            Math.abs(xv - hover.x) < Math.abs(s.x[best] - hover.x)
          )
            best = i;
        });
        if (best == null) continue;
        rows.push(
          s.lo && s.hi
            ? `${s.name}: ${fmtY(s.lo[best])} \u2026 ${fmtY(s.hi[best])}`
            : `${s.name}: ${fmtY(s.y[best])}`,
        );
      }
      const width = Math.max(...rows.map((r) => g.measureText(r).width)) + 12,
        left =
          px(hover.x) + 10 + width > w
            ? px(hover.x) - 10 - width
            : px(hover.x) + 10;
      g.fillStyle = isDarkTheme() ? '#0b0d10f0' : '#17202aee';
      g.fillRect(left, T + 2, width, rows.length * 14 + 6);
      g.fillStyle = '#fff';
      rows.forEach((r, i) => g.fillText(r, left + 6, T + 15 + i * 14));
    }
  },
};
window.addEventListener('resize', () =>
  Chart.specs.forEach((_, id) => Chart.render(id)),
);

const REPORT_TABS = [
  ['summary', 'Summary'],
  ['psi', 'PSI / SI tables'],
  ['pids', 'PIDs'],
  ['timing', 'PCR & timing'],
  ['pes', 'PES timing'],
  ['graphs', 'Graphs'],
  ['video', 'Video & codecs'],
  ['audio', 'Audio levels'],
  ['captions', 'Captions & subtitles'],
  ['scte', 'SCTE-35'],
  ['raw', 'Raw JSON'],
];
const reportVideoMetadata = new Map();
function loadReportVideoMetadata(report) {
  const key = report.id + '|' + report.path;
  if (reportVideoMetadata.has(key)) return;
  reportVideoMetadata.set(key, { pending: true });
  api('/api/media/info?path=' + encodeURIComponent(report.path))
    .then((data) => {
      reportVideoMetadata.set(key, data);
    })
    .catch((error) => {
      reportVideoMetadata.set(key, { error: error.message });
    })
    .finally(() => {
      if (state.report?.id === report.id && state.reportTab === 'video')
        renderReport();
    });
}
function renderReport() {
  const a = state.report,
    r = a.result || {};
  if (state.reportTab === 'video') loadReportVideoMetadata(a);
  const tr = r.tr101290 || [],
    sum = (p) =>
      tr.filter((x) => x.priority === p).reduce((s, x) => s + x.count, 0);
  const legacy = (r.analyzer_version || 0) < 4;
  const cap = a.capture || {},
    file = state.files.find((f) => f.path === a.path),
    url = '/api/capture/download?path=' + encodeURIComponent(a.path);
  $('#report-head').innerHTML =
    `<div class="section-head"><div><h2>${esc(cap.title || r.name || a.path.split('/').pop())}${cap.reference ? ` <span class="badge">ID ${esc(cap.reference)}</span>` : ''}</h2><p class="mono">${esc(a.path)}</p>${cap.source ? `<p class="muted-text">${esc(cap.source)}</p>` : ''}${cap.description ? `<p class="capture-desc">${esc(cap.description)}</p>` : ''}${reportGroupLine(file, state.files)}
<div class="capture-links"><a href="${url}&format=ts" download>↓ TS / original</a>${file?.pcap_available ? `<a href="${url}&format=pcap" download>↓ PCAP</a>` : '<span class="muted-text" title="No original packet capture exists for this TS recording">PCAP not recorded</span>'}<button id="edit-meta" type="button">${cap.title || cap.description ? 'Edit name / description' : 'Add name / description'}</button></div></div>
<div class="toolbar-actions"><button data-open="a">Inspect video as A</button><button data-open="b">as B</button><button id="reanalyze">Re-analyze</button><button id="report-compare-pq" type="button" title="Open Picture quality with this file preselected">Compare picture quality</button><button id="dl-json">Download JSON</button></div></div>
${legacy ? '<p style="color:var(--amber);margin-top:8px">This analysis was produced by an older analyzer version. Re-analyze to add scan type (progressive/interlaced), PCR and buffer graphs, and byte-accurate decoder buffer checks.</p>' : ''}
<div class="kpis">${[
      ['Size', fmtBytes(r.size)],
      ['Duration', r.duration_s != null ? fmtSec(r.duration_s) : '—'],
      ['TS bitrate', fmtRate(r.ts_bitrate_bps)],
      ['Packets', (r.packets ?? 0).toLocaleString()],
      ['Scan', scanLabel(r)],
      [
        'Programs',
        (r.pmts || []).length || Object.keys(r.programs || {}).length,
      ],
      [
        'PIDs',
        (r.pids || []).length || Object.keys(r.pid_packets || {}).length,
      ],
      ['SCTE-35', r.scte35_count ?? 0],
      ['P1 errors', sum(1)],
      ['P2 errors', sum(2)],
      ['P3 errors', sum(3)],
    ]
      .map(
        ([k, v]) =>
          `<div class="kpi"><span>${k}</span><strong>${esc(v)}</strong></div>`,
      )
      .join('')}</div>`;
  $$('#report-head [data-open]').forEach(
    (b) => (b.onclick = () => Insp.open(b.dataset.open, a.path)),
  );
  $('#reanalyze').onclick = () => analyzePath(a.path);
  wireGroupLinks($('#report-head'));
  $('#report-compare-pq').onclick = () => pqOpenWith(a.path);
  $('#edit-meta').onclick = () => editCaptureMeta(a.path, cap);
  $('#dl-json').onclick = () => {
    const blob = new Blob([JSON.stringify(r, null, 2)], {
      type: 'application/json',
    });
    const u = URL.createObjectURL(blob);
    const l = document.createElement('a');
    l.href = u;
    l.download = (r.name || 'analysis') + '.json';
    l.click();
    URL.revokeObjectURL(u);
  };
  $('#report-tabs').innerHTML = REPORT_TABS.map(
    ([k, v]) =>
      `<button data-rt="${k}" class="${state.reportTab === k ? 'active' : ''}">${v}${k === 'scte' && r.scte35_count ? ` (${r.scte35_count})` : ''}</button>`,
  ).join('');
  $$('[data-rt]').forEach(
    (b) =>
      (b.onclick = () => {
        state.reportTab = b.dataset.rt;
        renderReport();
      }),
  );
  $('#report-body').innerHTML = (
    REPORT_RENDER[state.reportTab] || REPORT_RENDER.summary
  )(r);
  (REPORT_AFTER[state.reportTab] || (() => {}))(r);
  $$('#report-body [data-rscte]').forEach(
    (b) => (b.onclick = () => showScte(r.scte35[+b.dataset.rscte])),
  );
  $$('#report-body [data-goto]').forEach(
    (b) => (b.onclick = () => Insp.openAtByte(a.path, +b.dataset.goto)),
  );
  $$('#report-body [data-pesrow]').forEach(
    (b) => (b.onclick = () => PesTiming.open(a, ...b.dataset.pesrow.split('|').map(Number))),
  );
  $$('#report-body [data-pestab]').forEach(
    (b) => (b.onclick = () => PesTiming.open(a, +b.dataset.pestab, null)),
  );
  $$('#report-body [data-hex]').forEach(
    (b) =>
      (b.onclick = (ev) => {
        ev.preventDefault();
        $('#hex-' + b.dataset.hex).classList.toggle('hidden');
      }),
  );
  $$('#report-body [data-sframe]').forEach(
    (b) =>
      (b.onclick = () => Insp.openAtScte(a.path, r.scte35[+b.dataset.sframe])),
  );
}
function descLine(d) {
  const skip = new Set(['tag', 'tag_hex', 'name', 'length', 'hex']);
  const fields = Object.entries(d)
    .filter(([k]) => !skip.has(k))
    .map(
      ([k, v]) =>
        `${esc(k)}=${esc(typeof v === 'object' ? JSON.stringify(v) : v)}`,
    )
    .join(' · ');
  return `<div class="desc"><b>${esc(d.tag_hex)} ${esc(d.name)}</b> ${fields || `<code>${esc(d.hex)}</code>`}</div>`;
}
function findings(r) {
  const out = [];
  (r.tr101290 || [])
    .filter((x) => x.count)
    .forEach((x) =>
      out.push([
        x.priority,
        `${x.code}: ${x.count} occurrence(s) — ${x.description}` +
          (x.first_stream_time_s != null
            ? ` (first at ${fmtSec(x.first_stream_time_s)})`
            : ''),
      ]),
    );
  Object.entries(r.video_structure || {}).forEach(([pid, v]) => {
    const multi = Object.keys(v.slices_per_picture || {}).some((k) => +k > 1);
    if (multi)
      out.push([
        2,
        `PID ${pid}: pictures coded with multiple slices ${JSON.stringify(v.slices_per_picture)} — multi-slice ads caused NoOutputPics on the vDCM splicer.`,
      ]);
    if (v.ga94_caption_markers)
      out.push([
        3,
        `PID ${pid}: ${v.ga94_caption_markers} A/53 (GA94) caption markers — captions in ads caused blanked first GOPs on the vDCM.`,
      ]);
    if (v.eos_nals)
      out.push([3, `PID ${pid}: ${v.eos_nals} End-of-Sequence NAL units.`]);
    if (
      v.codec === 'H.264' &&
      v.idr_pictures != null &&
      v.picture_types?.I > v.idr_pictures * 5
    )
      out.push([
        3,
        `PID ${pid}: mostly non-IDR I-frames (${v.picture_types.I} I vs ${v.idr_pictures} IDR) — open-GOP style, fewer clean splice points.`,
      ]);
  });
  if (r.pcr_over_40ms)
    out.push([
      3,
      `${r.pcr_over_40ms} PCR intervals above 40 ms (DVB recommendation); max ${fmtNum(r.pcr_interval_max_ms, 1)} ms.`,
    ]);
  (r.scte35 || []).forEach((e) => {
    const d = e.detail || {};
    if (d.splice_immediate)
      out.push([
        3,
        `SCTE-35 ${e.command} at ${fmtSec(e.stream_time_s)} uses splice_immediate (no splice PTS).`,
      ]);
    if (e.crc_ok === false)
      out.push([2, `SCTE-35 section with invalid CRC at packet ${e.packet}.`]);
  });
  (r.timing_issues || []).forEach((t) =>
    out.push([
      t.priority,
      `Timing: ${t.parameter} on PID ${t.pid ?? '—'} — ${t.code} ×${t.count}, worst ${fmtNum(t.worst?.value, 3)} ${t.unit} at ${fmtSec(t.worst?.stream_time_s)} (see PCR & timing).`,
    ]),
  );
  return out.sort((a, b) => a[0] - b[0]);
}
const REPORT_RENDER = {
  captions() {
    return '<div id="caption-panel"><button type="button" id="caption-analyze" class="primary">Analyze captions / subtitles</button><p id="caption-status" role="status"></p></div>';
  },
  summary(r) {
    const f = findings(r);
    return `<h3>Findings</h3><div class="table-wrap"><table><tbody>${f.map(([p, t]) => `<tr><td><span class="priority p${p}">P${p}</span></td><td class="wrap">${esc(t)}</td></tr>`).join('') || '<tr><td>No issues detected.</td></tr>'}</tbody></table></div>
<h3>ETSI TR 101 290</h3><div class="table-wrap"><table><thead><tr><th>Priority</th><th>Indicator</th><th>Description</th><th class="num">Count</th><th>First at</th></tr></thead><tbody>
${(r.tr101290 || []).map((x) => `<tr><td><span class="priority p${x.priority}">P${x.priority}</span></td><td>${x.count ? pill(x.code, 'bad') : pill(x.code, 'ok')}</td><td class="wrap">${esc(x.description)}</td><td class="num">${x.count}</td><td class="mono">${x.first_stream_time_s != null ? fmtSec(x.first_stream_time_s) : '—'}</td></tr>`).join('')}</tbody></table></div>
<h3>Table versions</h3><div class="table-wrap"><table><thead><tr><th>Table</th><th>Program</th><th class="num">Version</th><th class="num">Packet</th><th>Stream time</th></tr></thead><tbody>
${(r.table_versions || []).map((v) => `<tr><td>${esc(v.table)}</td><td>${v.program_number ?? '—'}</td><td class="num">${v.version}</td><td class="num">${v.packet}</td><td class="mono">${v.stream_time_s != null ? fmtSec(v.stream_time_s) : '—'}</td></tr>`).join('') || '<tr><td colspan="5">—</td></tr>'}</tbody></table></div>`;
  },
  psi(r) {
    const pat = r.pat,
      id = state.report.id,
      base = `/api/analysis/${id}`;
    const TABLES = {
      0: 'PAT',
      1: 'CAT',
      2: 'PMT',
      0x40: 'NIT actual',
      0x41: 'NIT other',
      0x42: 'SDT actual',
      0x46: 'SDT other',
      0x4a: 'BAT',
      0x4e: 'EIT p/f actual',
      0x4f: 'EIT p/f other',
      0x70: 'TDT',
      0x73: 'TOT',
      0xc7: 'ATSC MGT',
      0xc8: 'ATSC TVCT',
      0xc9: 'ATSC CVCT',
      0xcd: 'ATSC STT',
      0xfc: 'SCTE-35',
    };
    const tname = (t) =>
      TABLES[t] || (t >= 0x50 && t <= 0x6f ? 'EIT schedule' : hex(t, 2));
    const secs = r.sections;
    let html = secs
      ? `<div class="psi-card"><header><strong>Export PSI/SI</strong><span>${secs.length} unique section(s)</span>
<a class="upload" style="text-decoration:none" href="${base}/psi.xml">⤓ XML (decoded)</a>
<a class="upload" style="text-decoration:none" href="${base}/psi.xml?mode=generic">⤓ XML (lossless generic)</a>
<a class="upload" style="text-decoration:none" href="${base}/psi.bin">⤓ BIN (all sections)</a></header>
<p style="padding:8px 12px">XML uses the TSDuck format: <b>decoded</b> shows every field and descriptor (compile back with <code>tstabcomp file.xml</code>); <b>lossless generic</b> keeps the exact section bytes. BIN is the raw section file (concatenated sections, as used by <code>tstabcomp</code>, <code>tstables --bin</code> and <code>tsp -P inject</code>).</p>
<div class="table-wrap" style="margin:0;border:0;border-top:1px solid var(--line)"><table><thead><tr><th>#</th><th>PID</th><th>Table</th><th>Ext</th><th class="num">Ver</th><th class="num">Section</th><th class="num">Bytes</th><th>CRC</th><th class="num">Seen</th><th>First at</th><th>Export</th></tr></thead><tbody>
${secs
  .map(
    (
      s,
      i,
    ) => `<tr><td>${i}</td><td class="mono">${s.pid} (${hex(s.pid)})</td><td>${esc(tname(s.table_id))} <span class="mono">${hex(s.table_id, 2)}</span></td><td class="mono">${s.table_id_ext != null ? hex(s.table_id_ext) : '—'}</td><td class="num">${s.version ?? '—'}</td><td class="num">${s.section_number != null ? `${s.section_number}/${s.last_section_number}` : '—'}</td><td class="num">${s.length}</td><td>${s.crc_ok == null ? '—' : s.crc_ok ? pill('OK', 'ok') : pill('BAD', 'bad')}</td><td class="num">${s.count}</td><td class="mono">${s.stream_time_s != null ? fmtSec(s.stream_time_s) : '—'} · pkt ${s.first_packet}</td>
<td><a href="${base}/psi.xml?index=${i}">XML</a> · <a href="${base}/psi.bin?index=${i}">BIN</a> · <a href="${base}/psi.bin?pid=${s.pid}&table_id=${s.table_id}" title="All sections of this table on this PID">table</a> · <a href="#" data-hex="${i}">hex</a></td></tr>
<tr class="hidden" id="hex-${i}"><td colspan="11"><pre class="sec-hex">${esc((s.hex.match(/.{1,32}/g) || []).map((l, k) => (k * 16).toString(16).padStart(4, '0') + '  ' + l.replace(/(..)/g, '$1 ').toUpperCase()).join('\n'))}</pre></td></tr>`,
  )
  .join('')}</tbody></table></div></div>`
      : '<p style="margin-top:10px;color:var(--amber)">Raw PSI/SI sections were not stored by this analysis. Press Re-analyze to enable XML/BIN export.</p>';
    html += pat
      ? `<div class="psi-card"><header><strong>PAT</strong><span>PID 0x0000</span><span>TSID ${pat.transport_stream_id}</span><span>version ${pat.version}</span><span>current_next ${pat.current_next}</span>${pat.crc_ok ? pill('CRC OK', 'ok') : pill('CRC BAD', 'bad')}</header>
<div class="table-wrap" style="margin:0;border:0"><table><thead><tr><th>Program</th><th>Type</th><th>PID</th></tr></thead><tbody>${pat.programs.map((p) => `<tr><td>${p.program_number}</td><td>${p.type}</td><td class="num">${p.pid} (${hex(p.pid)})</td></tr>`).join('')}</tbody></table></div></div>`
      : '<p>No PAT decoded.</p>';
    (r.pmts || []).forEach((pmt) => {
      html += `<div class="psi-card"><header><strong>PMT · program ${pmt.program_number}</strong><span>PID ${pmt.pmt_pid} (${hex(pmt.pmt_pid)})</span><span>version ${pmt.version}</span><span>PCR PID ${pmt.pcr_pid} (${hex(pmt.pcr_pid)})</span>${pmt.crc_ok ? pill('CRC OK', 'ok') : pill('CRC BAD', 'bad')}</header>
<div style="padding:8px 12px"><h3 style="margin-top:0">Program descriptors</h3>${pmt.program_descriptors.map(descLine).join('') || '<p>None</p>'}</div>
<div class="table-wrap" style="margin:0;border:0;border-top:1px solid var(--line)"><table><thead><tr><th>PID</th><th>Stream type</th><th>Codec / purpose</th><th>Kind</th><th>ES descriptors</th></tr></thead><tbody>
${pmt.streams.map((s) => `<tr><td class="num">${s.pid} (${hex(s.pid)})</td><td class="mono">${esc(s.stream_type_hex)}</td><td>${esc(s.stream_type_name)}</td><td>${esc(s.kind)}</td><td class="wrap">${s.descriptors.map(descLine).join('') || '—'}</td></tr>`).join('')}</tbody></table></div></div>`;
    });
    if (r.sdt)
      html += `<div class="psi-card"><header><strong>SDT</strong><span>TSID ${r.sdt.transport_stream_id}</span><span>ONID ${r.sdt.original_network_id}</span><span>version ${r.sdt.version}</span>${r.sdt.crc_ok ? pill('CRC OK', 'ok') : pill('CRC BAD', 'bad')}</header>
<div class="table-wrap" style="margin:0;border:0"><table><thead><tr><th>Service ID</th><th>Name</th><th>Provider</th><th>Running</th><th>Free CA</th><th>Descriptors</th></tr></thead><tbody>${r.sdt.services.map((s) => `<tr><td>${s.service_id}</td><td><b>${esc(s.service_name)}</b></td><td>${esc(s.provider)}</td><td>${s.running_status}</td><td>${yesno(s.free_ca)}</td><td class="wrap">${s.descriptors.map(descLine).join('')}</td></tr>`).join('')}</tbody></table></div></div>`;
    return html;
  },
  pids(r) {
    const rows =
      r.pids ||
      Object.entries(r.pid_packets || {}).map(([pid, n]) => ({
        pid: +pid,
        pid_hex: hex(+pid),
        packets: n,
        name: '',
        kind: '',
      }));
    return `<div class="table-wrap"><table><thead><tr><th class="num">PID</th><th>Hex</th><th>Content</th><th>Kind</th><th>Program</th><th class="num">Packets</th><th class="num">%</th><th class="num">Bitrate</th><th class="num">CC errors</th><th class="num">Scrambled</th><th>PCR</th></tr></thead><tbody>
${rows.map((p) => `<tr><td class="num">${p.pid}</td><td class="mono">${esc(p.pid_hex)}</td><td>${esc(p.name)}${p.advertised && !p.observed ? ' ' + pill('advertised; no packets captured', 'muted-pill') : ''}</td><td>${esc(p.kind)}</td><td>${p.program_number ?? '—'}</td><td class="num">${p.packets.toLocaleString()}</td><td class="num">${fmtNum(p.percent, 2)}</td><td class="num">${fmtRate(p.bitrate_bps)}</td><td class="num">${p.cc_errors ? pill(p.cc_errors, 'bad') : 0}</td><td class="num">${p.scrambled_packets || 0}</td><td>${p.pcr ? pill('PCR', 'ok') : ''}</td></tr>`).join('')}</tbody></table></div>`;
  },
  timing(r) {
    const acc = r.pcr_accuracy || {},
      name = (pid) => (r.pids || []).find((p) => p.pid === +pid)?.name || '',
      vbr = acc.applicable === false;
    const ns = (v) => (v != null ? fmtNum(v, 1) + ' ns' : '—');
    const issues = r.timing_issues || [];
    const loc = (l, unit, t) =>
      `<span class="timing-loc">${fmtSec(l.stream_time_s)} · pkt ${l.packet} · byte ${l.byte_offset} · <b>${fmtNum(l.value, 3)} ${unit}</b>${l.expected != null ? ` (expected ${fmtNum(l.expected, 3)})` : ''}<button data-goto="${l.byte_offset}">Inspect</button>${t && window.PesTiming ? PesTiming.rowButton(r, t, l) : ''}</span>`;
    const diag = issues.length
      ? issues
          .map(
            (
              t,
              i,
            ) => `<div class="psi-card"><header><span class="priority p${t.priority}">P${t.priority}</span><strong>${esc(t.parameter)}</strong><span>PID ${t.pid ?? '—'} ${esc(name(t.pid))}</span><span class="mono">${esc(t.code)}</span><span>${t.count} occurrence(s)</span>${t.limit != null ? `<span>limit ${t.limit} ${esc(t.unit)}</span>` : ''}</header>
<dl class="kv"><dt>Worst</dt><dd>${t.worst ? loc(t.worst, t.unit, t) : '—'}</dd><dt>Why it matters</dt><dd style="font-family:inherit;font-size:13px">${esc(t.explanation)}</dd>
<dt>Where</dt><dd><details ${i < 2 ? 'open' : ''}><summary>${Math.min(t.locations.length, t.count)} of ${t.count} location(s)</summary>${t.locations.map((l) => `<div>${loc(l, t.unit, t)}</div>`).join('')}</details></dd></dl></div>`,
          )
          .join('')
      : '<p style="margin-top:10px">No timing problems found: PCR repetition and accuracy, PTS/DTS order and cadence, and decoder buffer delay are all within limits.</p>';
    return `<div class="kpis">${[
      ['PCR PID', r.pcr_pid ?? '—'],
      ['PCR samples', r.pcr_count ?? '—'],
      ['Max PCR interval', fmtNum(r.pcr_interval_max_ms, 2) + ' ms'],
      ['Intervals > 40 ms', r.pcr_over_40ms ?? '—'],
      [
        'PCR accuracy min',
        vbr
          ? 'n/a (VBR)'
          : acc.min_ns != null
            ? ns(acc.min_ns)
            : acc.min_us != null
              ? acc.min_us + ' µs'
              : '—',
      ],
      [
        'PCR accuracy max',
        vbr
          ? 'n/a (VBR)'
          : acc.max_ns != null
            ? ns(acc.max_ns)
            : acc.max_us != null
              ? acc.max_us + ' µs'
              : '—',
      ],
      ['PCR samples > ±500 ns', vbr ? 'n/a (VBR)' : (acc.over_500ns ?? '—')],
      ['PCR segments', acc.segments ?? '—'],
    ]
      .map(
        ([k, v]) =>
          `<div class="kpi"><span>${k}</span><strong>${esc(v)}</strong></div>`,
      )
      .join('')}</div>
<h3>Timing diagnosis</h3>${diag}
<h3>PES timing per PID</h3><div class="table-wrap"><table><thead><tr><th class="num">PID</th><th>Content</th><th class="num">PES</th><th class="num">Common PTS step</th><th class="num">Max PTS gap</th><th class="num">DTS non-increasing</th><th class="num">DTS−PCR min (buffer)</th><th class="num">DTS−PCR max</th><th></th></tr></thead><tbody>
${Object.entries(r.pes_timing || {})
  .map(
    ([pid, t]) =>
      `<tr><td class="num">${pid}</td><td>${esc(name(pid))}</td><td class="num">${t.pes_count}</td><td class="num">${t.common_pts_step_ms != null ? fmtNum(t.common_pts_step_ms) + ' ms' : '—'}</td><td class="num">${t.max_pts_gap_s != null ? fmtNum(t.max_pts_gap_s) + ' s' : '—'}</td><td class="num">${t.dts_non_increasing}</td><td class="num">${t.dts_pcr_min_s != null ? fmtNum(t.dts_pcr_min_s) + ' s' : '—'}</td><td class="num">${t.dts_pcr_max_s != null ? fmtNum(t.dts_pcr_max_s) + ' s' : '—'}</td><td>${window.PesTiming ? PesTiming.pesLink(r, pid) : ''}</td></tr>`,
  )
  .join('')}</tbody></table></div>`;
  },
  video(r) {
    const extra = reportVideoMetadata.get(
      state.report.id + '|' + state.report.path,
    );
    const formats =
      extra?.streams?.filter((stream) => stream.type === 'video') || [];
    const sourceFormat = formats.length
      ? `<h3>Source format and capture-wide GOP evidence</h3><div class="table-wrap"><table><thead><tr><th>PID</th><th>Source format</th><th>Inspector preview</th><th>GOP structure</th><th>Hierarchy</th></tr></thead><tbody>${formats
          .map((stream) => {
            const structure = (r.video_structure || {})[stream.pid] || {};
            const gop = stream.gop;
            const status =
              gop?.status ||
              (structure.gop_headers
                ? structure.closed_gops === structure.gop_headers
                  ? 'closed GOP headers'
                  : structure.closed_gops
                    ? 'mixed open and closed GOP headers'
                    : 'open GOP headers'
                : structure.idr_pictures > 0
                  ? 'IDR closed entries observed; other GOPs not proven'
                  : 'not established');
            return `<tr><td class="mono">${stream.pid}</td><td>${esc(stream.chroma_sampling || 'unknown')} · ${stream.bit_depth || '?'}-bit · ${esc(stream.pix_fmt || '')}</td><td>8-bit RGB</td><td>${esc(status)}</td><td>${esc(gop?.hierarchy || 'not established')}${gop?.temporal_ids?.length ? ' · temporal IDs ' + gop.temporal_ids.join(', ') : ''}</td></tr>`;
          })
          .join('')}</tbody></table></div>`
      : `<p class="muted-text">${extra?.error ? esc('Source format unavailable: ' + extra.error) : 'Loading source format…'}</p>`;
    const nits = (v) =>
      v == null ? '—' : `${+v >= 10 ? Math.round(+v) : +(+v).toFixed(4)} cd/m²`;
    const xy = (p) => (p ? `${p[0].toFixed(4)}, ${p[1].toFixed(4)}` : '—');
    const colourCard = (stream) => {
      const c = stream.color;
      if (!c) return '';
      const m = c.mastering_display;
      const l = c.content_light_level;
      const dv = c.dolby_vision;
      const dyn = Object.entries(c.dynamic_metadata || {});
      const tone = c.category === 'HDR' ? 'hdr' : c.category === 'SDR' ? 'ok' : 'muted-pill';
      const rows = [
        ['Dynamic range', c.category],
        ['Transfer (EOTF)', c.transfer ? `${c.transfer_name} · ${c.transfer}` : 'not signalled'],
        ['Colour primaries', c.primaries ? `${c.primaries_name} · ${c.primaries}` : 'not signalled'],
        ['Matrix coefficients', c.matrix ? `${c.matrix_name} · ${c.matrix}` : 'not signalled'],
        ['Range', c.range || 'not signalled'],
        ['Bit depth / sampling', `${c.bit_depth ?? '?'}-bit · ${stream.chroma_sampling || '?'} · ${stream.pix_fmt || ''}`],
        ['Chroma location', c.chroma_location || 'not signalled'],
        ['Mastering display', m ? `${m.gamut || 'primaries not given'} · ${nits(m.min_luminance)} – ${nits(m.max_luminance)}` : 'not present'],
        m?.red ? ['Mastering primaries (x, y)', `R ${xy(m.red)} · G ${xy(m.green)} · B ${xy(m.blue)} · WP ${xy(m.white_point)}`] : null,
        ['MaxCLL / MaxFALL', l ? `${l.max_cll ?? '—'} / ${l.max_fall ?? '—'} cd/m²` : 'not present'],
        dv
          ? ['Dolby Vision configuration', `profile ${dv.profile ?? '?'} · level ${dv.level ?? '?'} · version ${dv.version} · ${dv.compatibility} (ID ${dv.compatibility_id ?? '?'}) · layers ${[dv.bl && 'BL', dv.el && 'EL', dv.rpu && 'RPU'].filter(Boolean).join('+') || 'none'}`]
          : null,
        ['Dynamic metadata', dyn.length ? dyn.map(([k, n]) => `${k} in ${n}/${Math.min(c.sampled_keyframes, 6)} sampled key frames`).join(' · ') : 'none found'],
        c.ambient_viewing ? ['Ambient viewing environment', `${c.ambient_viewing.illuminance_lux ?? '?'} lux · xy ${c.ambient_viewing.light_x ?? '?'}, ${c.ambient_viewing.light_y ?? '?'}`] : null,
        ['Frame side data', (c.side_data_types || []).join(' · ') || 'none'],
        ['Sampled', c.sample_error ? `frame sampling failed: ${c.sample_error}` : `${c.sampled_keyframes} key frame(s) in the first 10 s`],
      ].filter(Boolean);
      return `<div class="psi-card"><header><strong>PID ${stream.pid} · ${esc(stream.codec || '')}</strong><span class="pill ${tone}">${esc(c.format)}</span></header><dl class="kv">${rows
        .map(([k, x]) => `<dt>${esc(k)}</dt><dd>${esc(x)}</dd>`)
        .join('')}</dl>${(c.warnings || []).map((w) => `<p class="hdr-warning"><span class="pill warn">check</span> ${esc(w)}</p>`).join('')}</div>`;
    };
    const colourSection = formats.some((stream) => stream.color)
      ? `<h3>HDR &amp; colour</h3>${formats.map(colourCard).join('')}`
      : '';
    const colourByPid = new Map(
      formats.map((stream) => [String(stream.pid), stream.color]),
    );
    const hist = (h) => {
      const e = Object.entries(h || {})
        .sort((a, b) => b[1] - a[1])
        .slice(0, 12);
      return e.map(([k, v]) => `${esc(k)}×${v}`).join(' · ') || '—';
    };
    let html =
      sourceFormat +
      colourSection +
      scanTable(r) +
      Object.entries(
        r.video_structure || r.h264_structure
          ? r.video_structure || { '?': r.h264_structure }
          : {},
      )
        .map(
          ([
            pid,
            v,
          ]) => `<div class="psi-card"><header><strong>PID ${pid} · ${esc(v.codec)}</strong>${v.resolution ? `<span>${esc(v.resolution)}</span>` : ''}${v.scan?.scan_type && v.scan.scan_type !== 'unknown' ? `<span>${esc(v.scan.scan_type)}</span>` : ''}</header><dl class="kv">
${[
  ['Pictures / access units', v.access_units ?? v.pictures],
  ['Picture types', hist(v.picture_types)],
  ['Slices per picture', hist(v.slices_per_picture)],
  ['GOP lengths (frames)', hist(v.gop_lengths)],
  ['IDR pictures', v.idr_pictures],
  [
    'CRA / BLA pictures',
    v.cra_pictures != null ? `${v.cra_pictures} / ${v.bla_pictures}` : null,
  ],
  ['Leading pictures (RASL/RADL)', v.leading_pictures],
  ['Temporal layers (ID×pictures)', v.temporal_ids ? hist(v.temporal_ids) : null],
  [
    'GOP headers / closed',
    v.gop_headers != null ? `${v.gop_headers} / ${v.closed_gops}` : null,
  ],
  [
    'Picture structures',
    v.picture_structures ? hist(v.picture_structures) : null,
  ],
  ['Progressive sequence', v.progressive_sequence],
  [
    v.vps_nals != null ? 'VPS / SPS / PPS' : 'SPS / PPS',
    v.sps_nals == null
      ? null
      : v.vps_nals != null
        ? `${v.vps_nals} / ${v.sps_nals} / ${v.pps_nals}`
        : `${v.sps_nals} / ${v.pps_nals ?? '—'}`,
  ],
  [
    'SEI / AUD / Filler',
    v.sei_nals != null
      ? `${v.sei_nals} / ${v.aud_nals} / ${v.filler_nals}`
      : null,
  ],
  ['End-of-sequence NALs', v.eos_nals],
  ['A/53 GA94 caption markers', v.ga94_caption_markers],
  ['GDR pictures', v.gdr_pictures],
  ['Non-reference pictures', v.non_reference_pictures],
  ['APS / picture header NALs', v.aps_nals != null ? `${v.aps_nals} / ${v.picture_header_nals}` : null],
  ['Displayed frames (shown / hidden / show-existing)', v.shown_frames != null ? `${v.displayed_frames} (${v.shown_frames} / ${v.hidden_frames} / ${v.show_existing_frames})` : null],
  ['OBUs', v.obus ? hist(v.obus) : null],
  ['OBU framing', v.framing],
  ['Frame size (bytes)', v.frame_bytes ? `${v.frame_bytes.min} / ${v.frame_bytes.avg} / ${v.frame_bytes.max} (min / avg / max)` : null],
  ['jxes headers', v.jxes_headers],
  ['Bitstream parameters', kvText(v.sps?.[0] || v.sequence_header || v.codestream)],
  ['Parse errors', v.parse_errors || null],
]
  .filter(([, x]) => x != null)
  .map(([k, x]) => `<dt>${k}</dt><dd>${esc(x)}</dd>`)
  .join('')}</dl></div>`,
        )
        .join('');
    const streams = r.ffprobe?.streams || [];
    html += `<h3>Codec parameters (FFprobe)</h3><div class="table-wrap"><table><thead><tr><th>#</th><th>PID</th><th>Type</th><th>Codec</th><th>Profile / level</th><th>Format</th><th>Rate</th><th>Field order / layout</th><th>Colour</th><th>Bitrate</th><th>Language</th></tr></thead><tbody>
${
  streams
    .map(
      (
        s,
      ) => `<tr><td>${s.index}</td><td class="mono">${esc(s.id)}</td><td>${esc(s.codec_type)}</td><td><b>${esc(s.codec_long_name || s.codec_name)}</b></td><td>${esc(s.profile || '')} ${s.level != null && s.level > 0 ? 'L' + s.level : ''}</td>
<td>${s.codec_type === 'video' ? `${s.width}×${s.height} ${esc(s.pix_fmt)} SAR ${esc(s.sample_aspect_ratio)} DAR ${esc(s.display_aspect_ratio)}` : s.codec_type === 'audio' ? `${esc(s.sample_rate)} Hz ${s.channels} ch ${esc(s.sample_fmt)}` : ''}</td>
<td class="mono">${esc(s.r_frame_rate || '')}${s.avg_frame_rate && s.avg_frame_rate !== s.r_frame_rate ? ' (avg ' + esc(s.avg_frame_rate) + ')' : ''}</td><td>${esc(s.field_order || s.channel_layout || '')}</td>
<td>${s.codec_type === 'video' && colourByPid.get(String(parseInt(s.id, 16)))?.format ? `<b>${esc(colourByPid.get(String(parseInt(s.id, 16))).format)}</b><br>` : ''}${esc([s.color_range, s.color_space, s.color_primaries, s.color_transfer].filter(Boolean).join(' / '))}</td><td class="num">${s.bit_rate ? fmtRate(+s.bit_rate) : '—'}</td><td>${esc(s.tags?.language || '')}</td></tr>`,
    )
    .join('') || '<tr><td colspan="11">FFprobe data not available.</td></tr>'
}</tbody></table></div>`;
    return html;
  },
  scte(r) {
    const events = r.scte35 || [];
    if (!events.length) {
      const advertised = [
        ...new Set(
          (r.pmts || [])
            .flatMap((pmt) => pmt.streams || [])
            .filter(
              (stream) =>
                stream.kind === 'scte35' || stream.stream_type === 0x86,
            )
            .map((stream) => stream.pid),
        ),
      ];
      if (!advertised.length)
        return '<p style="margin-top:12px">No SCTE-35 sections decoded and no SCTE-35 PID advertised in the captured PMTs.</p>';
      const pids = advertised.map((pid) => {
        const packets =
          (r.pids || []).find((row) => row.pid === pid)?.packets ??
          r.pid_packets?.[pid] ??
          0;
        return `PID ${pid} (${hex(pid)}): ${packets.toLocaleString()} packets captured`;
      });
      return `<p style="margin-top:12px">SCTE-35 is advertised in the PMT. ${pids.join('; ')}. No SCTE-35 sections decoded in this capture. An event-driven SCTE-35 PID can remain silent between cues.</p>`;
    }
    return `<div class="table-wrap"><table class="scte-table"><thead><tr><th><span class="sr-only">Decode</span></th><th>Received</th><th>Source</th><th>PID</th><th>Command</th><th>Event ID</th><th>Out</th><th>Immediate</th><th title="Presentation time of the splice in seconds; hover a value for the 90 kHz count">Splice PTS (s)</th><th>Pre-roll</th><th>Duration</th><th>Auto return</th><th class="scte-seg">Segmentation</th><th>Position</th><th>CRC</th></tr></thead><tbody>
${events.map((e, i) => scteRow(scteSummary(e), { name: 'file' }, i, ` <button data-sframe="${i}">Show frame</button>`).replace(`data-scte="${i}"`, `data-rscte="${i}"`)).join('')}</tbody></table></div>`;
  },
  graphs(r) {
    const g = r.graphs;
    if (!g || !g.duration_s)
      return `<p style="margin-top:12px">${(r.analyzer_version || 0) < 4 ? 'This analysis predates the graphs. Press Re-analyze to build them.' : 'No graphs: the capture has no continuous PCR to build a time base from.'}</p>`;
    const acc = g.pcr_accuracy,
      kpi = (k, v, bad) =>
        `<div class="kpi"><span>${k}</span><strong style="${bad ? 'color:var(--red)' : ''}">${esc(v)}</strong></div>`;
    let html = `<p class="hint-text">Times are stream time from the PCR clock (${fmtSec(g.duration_s)} in total). ${acc.applicable ? '' : '<b>PCR accuracy is not applicable here:</b> the stream has no null packets, so it is variable bitrate and the constant-rate model does not hold. '}Decoder buffer figures use a byte-accurate model of the elementary stream buffer: bytes received by the PCR time of each decode minus the access units already removed.</p>`;
    html += Chart.card(
      'g-acc',
      'PCR accuracy',
      acc.applicable
        ? 'TR 101 290 limit ±500 ns'
        : 'reference only (VBR stream)',
    );
    html += Chart.card(
      'g-int',
      'PCR interval',
      'recommended ≤ 40 ms, hard limit 100 ms',
    );
    for (const b of g.buffers) {
      const over = b.limit_bytes && b.peak_bytes > b.limit_bytes;
      html += `<h3>PID ${b.pid} (${hex(b.pid)}) · ${esc(b.name)}</h3><div class="kpis">${[
        kpi('Peak fullness', fmtBytes(b.peak_bytes), over),
        kpi('Buffer size', b.limit_bytes ? fmtBytes(b.limit_bytes) : 'unknown'),
        kpi(
          'Peak vs size',
          b.limit_bytes
            ? Math.round((b.peak_bytes * 100) / b.limit_bytes) + ' %'
            : '—',
          over,
        ),
        kpi('Lowest after removal', fmtBytes(b.min_after_bytes)),
        kpi('Median buffer delay', fmtNum(b.median_delay_ms, 0) + ' ms'),
        kpi('Underflows', b.reliable ? b.underflows : 'n/a', b.underflows > 0),
      ].join('')}</div>`;
      html += `<p class="hint-text">${b.limit_source ? `Size reference: ${esc(b.limit_source)}. ` : 'No buffer size is signalled for this stream. '}${b.reliable ? (b.underflows ? `<b style="color:var(--red)">${b.underflows} access unit(s) were incomplete at their decode time</b>; the first ones are marked in red and listed under PCR &amp; timing.` : 'Every access unit was complete by its decode time.') : `<b>DTS and PCR do not share a time base here</b> (median delay ${fmtNum(b.median_delay_ms, 0)} ms), so buffer fullness is not meaningful for this PID.`}</p>`;
      html += Chart.card(
        `g-buf-${b.pid}`,
        `Decoder buffer fullness, PID ${b.pid}`,
        'just before and just after each access unit is removed',
      );
      html += Chart.card(
        `g-del-${b.pid}`,
        `Buffer delay, PID ${b.pid}`,
        'DTS minus arrival of the first byte; below 0 is an underflow',
      );
    }
    return html;
  },
  audio(r) {
    return `${audioBitstream(r)}<div id="audio-panel" class="audio-panel"><p style="margin-top:12px">Loading…</p></div>`;
  },
  raw(r) {
    return `<pre>${esc(JSON.stringify(r, null, 2))}</pre>`;
  },
};
const kvText = (o) =>
  o && Object.keys(o).length
    ? Object.entries(o)
        .filter(([, x]) => x != null && typeof x !== 'object')
        .map(([k, x]) => `${k.replace(/_/g, ' ')}: ${x}`)
        .join(' · ')
    : null;
function audioBitstream(r) {
  const items = Object.entries(r.audio_structure || {});
  if (!items.length) return '';
  const fmt = (x) => (x && typeof x === 'object' ? (Array.isArray(x) ? x.join(', ') : kvText(x) || Object.entries(x).map(([k, v]) => `${k}×${v}`).join(' · ')) : x);
  return `<h3>Audio bitstream</h3>${items
    .map(([pid, a]) => {
      const rows = Object.entries(a)
        .filter(([k, x]) => k !== 'codec' && x != null && x !== '' && !(typeof x === 'object' && !Object.keys(x).length))
        .flatMap(([k, x]) =>
          k === 'substreams'
            ? Object.entries(x).map(([name, s]) => [name.replace(/_/g, ' '), kvText(s)])
            : [[k.replace(/_/g, ' '), fmt(x)]],
        );
      return `<div class="psi-card"><header><strong>PID ${esc(pid)} · ${esc(a.codec)}</strong></header><dl class="kv">${rows
        .map(([k, x]) => `<dt>${esc(k)}</dt><dd>${esc(x)}</dd>`)
        .join('')}</dl></div>`;
    })
    .join('')}<p class="muted-text">Parsed from the bitstream headers without decoding.</p>`;
}
const scanLabel = (r) =>
  Object.values(r.video_scan || {})
    .map(
      (v) =>
        `${(v.resolution || '').split('x')[1] || '?'}${v.scan_type === 'progressive' ? 'p' : v.scan_type === 'interlaced' ? 'i' : v.scan_type === 'mixed' ? 'p/i' : ''}${v.frame_rate ? Math.round(v.frame_rate * 100) / 100 : ''}${v.scan_type === 'unknown' ? ' ?' : ''}`,
    )
    .join(' · ') || '—';
function scanTable(r) {
  const rows = Object.values(r.video_scan || {});
  if (!rows.length) return '';
  const chip = (t) =>
    t === 'progressive'
      ? pill('PROGRESSIVE', 'ok')
      : t === 'interlaced'
        ? pill('INTERLACED', 'warn')
        : t === 'mixed'
          ? pill('MIXED', 'warn')
          : pill('UNKNOWN', 'muted-pill');
  return `<h3>Scan type</h3><div class="table-wrap"><table><thead><tr><th class="num">PID</th><th>Codec</th><th>Scan</th><th>Format</th><th class="num">Frame rate</th><th>Field order</th><th>Evidence</th></tr></thead><tbody>${rows
    .map(
      (
        v,
      ) => `<tr><td class="num">${v.pid}</td><td>${esc(v.codec)}</td><td>${chip(v.scan_type)}</td>
<td>${esc(v.resolution || '—')}${v.scan_type === 'interlaced' ? ' (interlaced frames)' : ''}</td><td class="num">${v.frame_rate ? fmtNum(v.frame_rate, 2) + ' fps' : '—'}${v.scan_type === 'interlaced' && v.frame_rate ? ` (${fmtNum(v.frame_rate * 2, 2)} fields/s)` : ''}</td>
<td>${esc(v.field_dominance || (v.top_field_first != null && v.scan_type === 'interlaced' ? (v.top_field_first ? 'top field first' : 'bottom field first') : '—'))}</td><td class="wrap">${esc(v.detail || '')} <span class="mono">[${esc(v.source)}]</span></td></tr>`,
    )
    .join('')}</tbody></table></div>`;
}
const REPORT_AFTER = {
  captions() { loadCaptionPanel(); },
  graphs(r) {
    const g = r.graphs;
    if (!g || !g.duration_s) return;
    const acc = g.pcr_accuracy,
      int = g.pcr_interval;
    Chart.draw('g-acc', {
      series: [
        {
          name: 'accuracy (min to max)',
          x: acc.x,
          lo: acc.min,
          hi: acc.max,
          color: '#285ea8',
        },
      ],
      fmtY: (v) => fmtNum(v, 0) + ' ns',
      hlines: acc.applicable
        ? [
            { y: acc.limit_ns, label: '+500 ns' },
            { y: -acc.limit_ns, label: '−500 ns' },
          ]
        : [],
    });
    Chart.draw('g-int', {
      series: [
        {
          name: 'interval (min to max)',
          x: int.x,
          lo: int.min,
          hi: int.max,
          color: '#157b91',
        },
      ],
      fmtY: (v) => fmtNum(v, 1) + ' ms',
      zeroBase: true,
      hlines: [
        { y: int.limit_ms, label: '40 ms', color: '#c17a16' },
        { y: int.hard_limit_ms, label: '100 ms' },
      ],
    });
    g.buffers.forEach((b, i) => {
      const color = COLORS[i % COLORS.length],
        marks = (b.first_underflows || []).map((u) => ({ x: u.x }));
      Chart.draw(`g-buf-${b.pid}`, {
        series: [
          {
            name: 'before removal (peak)',
            x: b.occupancy.x,
            y: b.occupancy.max,
            color,
            width: 1.8,
          },
          {
            name: 'after removal (lowest)',
            x: b.after_removal.x,
            y: b.after_removal.min,
            color: '#7a8691',
            width: 1.2,
          },
        ],
        fmtY: fmtBytes,
        zeroBase: true,
        hlines: b.limit_bytes
          ? [
              {
                y: b.limit_bytes,
                label: `buffer size ${fmtBytes(b.limit_bytes)}`,
              },
            ]
          : [],
        markers: marks,
      });
      Chart.draw(`g-del-${b.pid}`, {
        series: [
          {
            name: 'delay (min to max)',
            x: b.delay_ms.x,
            lo: b.delay_ms.min,
            hi: b.delay_ms.max,
            color,
          },
        ],
        fmtY: (v) => fmtNum(v, 0) + ' ms',
        hlines: [{ y: 0, label: 'underflow below this', color: '#c33d32' }],
        markers: marks,
      });
    });
  },
  audio(r) {
    loadAudio(false);
  },
};

/* PES timing tab of the TS Analyzer report (cycle 25, docs/cycle25-pts-dts-analysis.md section 5). Part of app.js; uses
   its helpers ($, $$, api, esc, fmtNum, state, renderReport, Insp). The analysis result carries only the per-PID summary
   (result.pes_table.pids); the rows come from GET /api/analysis/{id}/pes-table?pid=N as columns and are paged, filtered and
   exported to CSV here. Every derived value (deltas, ms, missing frames, audio error) is computed by derive() so the screen and
   the CSV show the same numbers. Timestamps are 90 kHz ticks; differences are taken modulo 2^33, so a wrap is not an error. */
(() => {
  const PAGE = 500;
  const WRAP = 2 ** 33;
  const ROW_CODES = new Set([
    'PTS_REPETITION', 'TIMESTAMP_DISCONTINUITY', 'TIMESTAMP_IRREGULAR', 'DTS_NOT_MONOTONIC', 'PTS_BEFORE_DTS',
    'BUFFER_UNDERFLOW', 'BUFFER_OVERFLOW_RISK', 'BUFFER_DELAY_HIGH', 'LOW_BUFFER_MARGIN', 'EB_UNDERFLOW',
    'PES_HEADER_ERROR', 'DTS_MISSING', 'PTS_PCR_TIMEBASE', 'PTS_DUPLICATE', 'PTS_WITHOUT_AU', 'PES_NO_PTS',
    'MULTIPLE_AU_PER_PES', 'AUDIO_PTS_GAP', 'AUDIO_PTS_OVERLAP', 'AUDIO_PTS_JITTER', 'TIMESTAMP_STC_DRIFT',
    'FRAME_RATE_MISMATCH', 'REORDER_DEPTH',
  ]);
  const cache = new Map(); // 'analysis id|pid' -> {pending} | {error} | {data, d}
  const views = new Map(); // analysis id -> view state

  const s33 = (v) => {
    v = ((v % WRAP) + WRAP) % WRAP;
    return v > WRAP / 2 ? v - WRAP : v;
  };
  const view = (a) => {
    if (!views.has(a.id))
      views.set(a.id, { pid: null, page: 0, only: false, code: '', type: '', from: '', to: '', unit: 'ticks', flash: null, jump: null, cursor: {} });
    return views.get(a.id);
  };
  const clock = (ticks) => {
    if (ticks == null) return '';
    const t = Math.round(ticks / 90), p = (n, w) => String(n).padStart(w, '0');
    return `${p(Math.floor(t / 3600000), 2)}:${p(Math.floor(t / 60000) % 60, 2)}:${p(Math.floor(t / 1000) % 60, 2)}.${p(t % 1000, 3)}`;
  };
  const num = (v, d = 0) => (v == null ? '—' : Number(v).toLocaleString(undefined, { minimumFractionDigits: d, maximumFractionDigits: d }));
  const codeInfo = (r) => {
    const info = {};
    for (const t of r.timing_issues || []) info[t.code] ||= { priority: t.priority, parameter: t.parameter, explanation: t.explanation, unit: t.unit, limit: t.limit };
    return info;
  };

  // ---- derived columns (client side only: the stored blob keeps the raw values)
  function derive(data) {
    const c = data.columns, meta = data.meta, n = c.n.length, video = data.kind === 'video';
    const d = { ptsDelta: Array(n).fill(null), ptsDispDelta: Array(n).fill(null), dtsEff: Array(n), dtsDelta: Array(n).fill(null),
      ptsDts: Array(n).fill(null), dtsStc: Array(n).fill(null), ptsStc: Array(n).fill(null), missing: Array(n).fill(null),
      durationMs: Array(n).fill(null), expectedDelta: Array(n).fill(null), audioErr: Array(n).fill(null) };
    const ft = meta.frame_ticks, rate = meta.sample_rate;
    const byDisp = new Map();
    if (video && c.disp) c.disp.forEach((x, i) => x != null && byDisp.set(x, i));
    for (let i = 0; i < n; i++) {
      const pts = c.pts[i], dts = c.dts[i], stc = c.stc[i];
      d.dtsEff[i] = dts ?? pts;
      if (pts != null && d.dtsEff[i] != null) d.ptsDts[i] = s33(pts - d.dtsEff[i]);
      if (stc != null && d.dtsEff[i] != null) d.dtsStc[i] = s33(d.dtsEff[i] - stc) / 90;
      if (stc != null && pts != null) d.ptsStc[i] = s33(pts - stc) / 90;
      const prev = i > 0 && c.n[i] - c.n[i - 1] === 1 ? i - 1 : null; // a gap in the ordinal means rows were not stored
      if (prev != null) {
        if (pts != null && c.pts[prev] != null) d.ptsDelta[i] = s33(pts - c.pts[prev]);
        if (d.dtsEff[i] != null && d.dtsEff[prev] != null) {
          d.dtsDelta[i] = s33(d.dtsEff[i] - d.dtsEff[prev]);
          if (video && ft) {
            const gap = Math.round(d.dtsDelta[i] / ft) - 1;
            if (gap >= 1 && d.dtsDelta[i] < 90000) d.missing[i] = gap;
          }
        }
      }
      if (video && c.disp && c.disp[i] != null) {
        const before = byDisp.get(c.disp[i] - 1);
        if (before != null && pts != null && c.pts[before] != null) d.ptsDispDelta[i] = s33(pts - c.pts[before]);
      }
      if (!video && c.samples && c.samples[i] && rate) {
        d.durationMs[i] = (c.samples[i] * 1000) / rate;
        d.expectedDelta[i] = (c.samples[i] * 90000) / rate;
        if (prev != null && pts != null && c.pts[prev] != null && c.samples[prev] && c.frames[prev]) {
          d.audioErr[i] = s33(pts - c.pts[prev]) - (c.samples[prev] * 90000) / rate;
        }
      }
    }
    return d;
  }

  // ---- column definitions: raw(i) is the CSV value, html(i) the cell
  function columns(data, d, v) {
    const c = data.columns, meta = data.meta, ms = v.unit === 'ms';
    const tick = (x, digits = 2) => (x == null ? '—' : ms ? num(x / 90, digits) : num(x));
    const tickCsv = (x) => (x == null ? '' : x);
    const col = (label, raw, html, cls = 'num') => ({ label, raw, html: html || ((i) => { const x = raw(i); return x == null || x === '' ? '—' : esc(x); }), cls });
    const common = [
      col('#', (i) => c.n[i]),
      col('Packet', (i) => c.packet[i]),
      col('Time s', (i) => c.t[i], (i) => (c.t[i] == null ? '—' : fmtNum(c.t[i], 3))),
    ];
    const tail = [
      col('STC', (i) => c.stc[i], (i) => num(c.stc[i])),
      col('DTS−STC ms', (i) => d.dtsStc[i], (i) => (d.dtsStc[i] == null ? '—' : fmtNum(d.dtsStc[i], 1))),
      col('PTS−STC ms', (i) => d.ptsStc[i], (i) => (d.ptsStc[i] == null ? '—' : fmtNum(d.ptsStc[i], 1))),
    ];
    if (data.kind === 'video') {
      const hasAu = !!c.type;
      return [
        ...common,
        ...(hasAu ? [col('Type', (i) => c.type[i], (i) => (c.type[i] ? `<b>${esc(c.type[i])}</b>` : '<span class="muted-text">cont.</span>'), ''),
          col('Struct', (i) => c.st[i], null, ''), col('AUs', (i) => c.aus[i]), col('Dec#', (i) => c.dec[i])] : []),
        col('Disp#', (i) => c.disp[i]),
        col('Bytes', (i) => c.bytes[i], (i) => num(c.bytes[i])),
        col('Pkts', (i) => c.pkts[i]),
        col('RAI', (i) => (c.f[i] & 1 ? 1 : 0), (i) => (c.f[i] & 1 ? '●' : ''), ''),
        col('PTS', (i) => c.pts[i], (i) => (c.pts[i] == null ? '<span class="pes-bad">none</span>' : `<span title="${clock(c.pts[i])}">${num(c.pts[i])}</span>`)),
        col(ms ? 'ΔPTS dec ms' : 'ΔPTS dec', (i) => tickCsv(d.ptsDelta[i]), (i) => tick(d.ptsDelta[i])),
        col(ms ? 'ΔPTS disp ms' : 'ΔPTS disp', (i) => tickCsv(d.ptsDispDelta[i]), (i) => tick(d.ptsDispDelta[i])),
        col('DTS', (i) => c.dts[i] ?? d.dtsEff[i], (i) => (d.dtsEff[i] == null ? '—' : c.dts[i] == null ? `<i title="not coded: equal to the PTS">${num(d.dtsEff[i])}</i>` : num(c.dts[i]))),
        col(ms ? 'ΔDTS ms' : 'ΔDTS', (i) => tickCsv(d.dtsDelta[i]), (i) => tick(d.dtsDelta[i])),
        col('Missing fr.', (i) => d.missing[i] ?? '', (i) => (d.missing[i] ? `<span class="pes-bad">${d.missing[i]}</span>` : '')),
        col(ms ? 'PTS−DTS ms' : 'PTS−DTS', (i) => tickCsv(d.ptsDts[i]),
          (i) => (d.ptsDts[i] == null ? '—' : tick(d.ptsDts[i], 1) + (meta.frame_ticks && d.ptsDts[i] ? ` <span class="muted-text">(${fmtNum(d.ptsDts[i] / meta.frame_ticks, 1)} fr)</span>` : ''))),
        ...tail,
      ];
    }
    return [
      ...common,
      ...(c.frames ? [col('Frames', (i) => c.frames[i]), col('Dur ms', (i) => d.durationMs[i], (i) => (d.durationMs[i] == null ? '—' : fmtNum(d.durationMs[i], 2)))] : []),
      col('Bytes', (i) => c.bytes[i], (i) => num(c.bytes[i])),
      col('Pkts', (i) => c.pkts[i]),
      col('PTS', (i) => c.pts[i], (i) => (c.pts[i] == null ? '<span class="pes-bad">none</span>' : `<span title="${clock(c.pts[i])}">${num(c.pts[i])}</span>`)),
      col(ms ? 'ΔPTS ms' : 'ΔPTS', (i) => tickCsv(d.ptsDelta[i]), (i) => tick(d.ptsDelta[i])),
      ...(c.samples ? [col('Expected ΔPTS', (i) => (d.expectedDelta[i] == null ? '' : Math.round(d.expectedDelta[i] * 100) / 100), (i) => (d.expectedDelta[i] == null ? '—' : ms ? num(d.expectedDelta[i] / 90, 2) : num(d.expectedDelta[i], 1))),
        col('Error ticks', (i) => (d.audioErr[i] == null ? '' : Math.round(d.audioErr[i] * 100) / 100), (i) => (d.audioErr[i] == null ? '—' : num(d.audioErr[i], 1)))] : []),
      ...tail.filter((x) => x.label !== 'DTS−STC ms'),
    ];
  }

  // ---- row filters and jumps
  const rowCodes = (data, i) => data.codes[i] || [];
  function filtered(data, v) {
    const c = data.columns, n = c.n.length, out = [];
    const from = v.from === '' ? null : +v.from, to = v.to === '' ? null : +v.to;
    for (let i = 0; i < n; i++) {
      const codes = data.codes[i];
      if (v.only && !codes) continue;
      if (v.code && !(codes && codes.includes(v.code))) continue;
      if (v.type && (c.type ? c.type[i] : '') !== v.type) continue;
      if (from != null && (c.t[i] == null || c.t[i] < from)) continue;
      if (to != null && (c.t[i] == null || c.t[i] > to)) continue;
      out.push(i);
    }
    return out;
  }
  function jumpTo(data, v, pos) {
    let list = filtered(data, v);
    let k = list.indexOf(pos);
    if (k < 0) {
      Object.assign(v, { only: false, code: '', type: '', from: '', to: '' });
      list = filtered(data, v);
      k = list.indexOf(pos);
    }
    v.page = Math.max(0, Math.floor(k / PAGE));
    v.flash = pos;
  }

  // ---- drawing
  function kpis(r, a, pid, data, v) {
    const m = pid, items = [];
    items.push(['Rows', m.truncated ? `${num(m.rows_stored)} of ${num(m.rows_total)}` : num(m.rows_total)]);
    if (m.kind === 'video') {
      items.push(['Frame rate', m.frame_rate ? `${fmtNum(m.frame_rate, 3)} fps (${num(m.frame_ticks)} ticks)${m.field_coded ? ', field coded' : ''}` : '—']);
      items.push(['PTS−DTS max', m.reorder_max_frames != null ? `${fmtNum(m.reorder_max_frames, 1)} frames (declared reorder ${m.reorder_declared ?? '—'})` : '—']);
      items.push(['Pictures', m.types && Object.keys(m.types).length ? Object.entries(m.types).map(([k, x]) => `${k} ${num(x)}`).join(' · ') : '—']);
    } else {
      items.push(['Sample rate', m.sample_rate ? `${num(m.sample_rate)} Hz` : 'not parsed for this codec']);
      items.push(['Samples / frame', m.samples_per_frame ?? '—']);
      items.push(['Frames per PES', m.frames_per_pes && Object.keys(m.frames_per_pes).length ? Object.entries(m.frames_per_pes).map(([k, x]) => `${k}: ${num(x)}`).join(' · ') : '—']);
    }
    const range = (s) => (s ? `${fmtNum(s.min, 1)} / ${fmtNum(s.median, 1)} / ${fmtNum(s.max, 1)} ms` : '—');
    items.push(['DTS−STC min / median / max', range(m.dts_stc_ms)]);
    items.push(['PTS−STC min / median / max', range(m.pts_stc_ms)]);
    items.push(['PTS coded / DTS coded', `${num(m.pts_coded)} / ${num(m.dts_coded)}`]);
    items.push(['PTS−STC drift', m.drift_ppm != null ? `${fmtNum(m.drift_ppm, 2)} ppm` : 'needs 60 s of continuous PCR']);
    const av = (r.pes_table.av || []).find((x) => x.program_number === m.program_number && (x.video_pid === m.pid || x.audio_pid === m.pid));
    let html = `<div class="kpis">${items.map(([k, x]) => `<div class="kpi"><span>${esc(k)}</span><strong>${esc(x)}</strong></div>`).join('')}</div>`;
    if (m.truncated) html += `<p class="pes-note">Truncated: the first ${num(r.pes_table.max_rows_per_pid)} rows in decode order are stored, then only rows with a problem and their neighbours. Statistics and problem counts cover all ${num(m.rows_total)} rows.</p>`;
    if (m.stc_source === 'none') html += `<p class="pes-note pes-warn">No usable PCR on PCR PID ${m.pcr_pid ?? '—'}: the STC columns are empty and the decoder lead cannot be judged.</p>`;
    if (m.lead_median_out_of_range) html += '<p class="pes-note pes-warn">The median DTS−STC is outside 0 to 10 s: timestamps and PCR are probably not on the same clock (see PTS_PCR_TIMEBASE).</p>';
    if (av) html += `<p class="pes-note">Program ${av.program_number}: audio PTS starts ${av.start_offset_ms != null ? fmtNum(av.start_offset_ms, 1) : '—'} ms after the video PTS; median audio lead minus video lead ${av.lead_skew_ms != null ? fmtNum(av.lead_skew_ms, 1) : '—'} ms; audio drift ${av.audio_drift_ppm != null ? fmtNum(av.audio_drift_ppm, 2) : '—'} ppm. These are timestamp relations only: lip sync (content offset) cannot be measured from PTS.</p>`;
    return html;
  }

  function problemSummary(meta, info) {
    const entries = Object.entries(meta.problems || {}).sort((x, y) => (info[x[0]]?.priority ?? 9) - (info[y[0]]?.priority ?? 9) || y[1] - x[1]);
    if (!entries.length) return '<p class="pes-note">No problems found in this PID.</p>';
    return `<div class="pes-problems">${entries.map(([code, count]) => {
      const i = info[code] || {};
      return `<div class="pes-problem"><span class="priority p${i.priority ?? 3}">P${i.priority ?? 3}</span><b class="mono">${esc(code)}</b><span>${esc(i.parameter || '')}</span><span class="muted-text">${num(count)}×</span>
<button data-first="${esc(code)}">First ▸</button><button data-next="${esc(code)}">Next ▸</button><details><summary>why</summary><div class="pes-why">${esc(i.explanation || '')}</div></details></div>`;
    }).join('')}</div>`;
  }

  function draw(a) {
    const root = $('#pes-root');
    if (!root || state.reportTab !== 'pes' || !state.report || state.report.id !== a.id) return;
    const r = a.result || {}, v = view(a), table = r.pes_table;
    if (!table || !Object.keys(table.pids || {}).length) {
      root.innerHTML = `<p style="margin-top:12px">${(r.analyzer_version || 0) < 6 ? 'This analysis predates the PES timing table. Press Re-analyze to build it.' : 'No video or audio PES with timestamps were found in this capture.'}</p>`;
      return;
    }
    const pids = Object.values(table.pids);
    if (!v.pid || !table.pids[v.pid]) v.pid = String((pids.find((p) => p.kind === 'video') || pids[0]).pid);
    const meta = table.pids[v.pid], info = codeInfo(r);
    const selector = `<div class="pes-pids">${pids.map((p) => {
      const bad = Object.entries(p.problems || {}).reduce((s, [c, n]) => s + ((info[c]?.priority ?? 3) <= 2 ? n : 0), 0);
      return `<button data-pid="${p.pid}" class="${String(p.pid) === v.pid ? 'active' : ''}">PID ${p.pid} ${esc(p.codec)}${bad ? ` <span class="pill bad">${num(bad)}</span>` : ''}</button>`;
    }).join('')}</div>`;
    const key = a.id + '|' + v.pid;
    let entry = cache.get(key);
    if (!entry) {
      cache.set(key, { pending: true });
      api('/api/analysis/' + a.id + '/pes-table?pid=' + v.pid)
        .then((data) => cache.set(key, { data, d: derive(data) }))
        .catch((error) => cache.set(key, { error: error.message }))
        .finally(() => draw(a));
      entry = cache.get(key);
    }
    if (entry.pending || entry.error) {
      root.innerHTML = selector + (entry.pending ? '<p style="margin-top:12px">Loading rows…</p>' : `<p style="margin-top:12px;color:var(--amber)">${esc(entry.error)}</p>`);
      bindSelector(a, root);
      return;
    }
    const { data, d } = entry;
    if (v.jump != null) {
      const at = data.columns.packet.findIndex((p) => p >= v.jump);
      v.jump = null;
      if (at >= 0) jumpTo(data, v, at);
    }
    const cols = columns(data, d, v), list = filtered(data, v);
    const pages = Math.max(1, Math.ceil(list.length / PAGE));
    v.page = Math.min(v.page, pages - 1);
    const shown = list.slice(v.page * PAGE, (v.page + 1) * PAGE);
    const types = data.columns.type ? [...new Set(data.columns.type.filter(Boolean))].sort() : [];
    const codeOptions = Object.keys(meta.problems || {});
    const filters = `<div class="pes-filters">
<label><input type="checkbox" data-f="only" ${v.only ? 'checked' : ''}> Problems only</label>
<label>Code <select data-f="code"><option value="">any</option>${codeOptions.map((c) => `<option ${v.code === c ? 'selected' : ''}>${esc(c)}</option>`).join('')}</select></label>
${types.length ? `<label>Type <select data-f="type"><option value="">any</option>${types.map((c) => `<option ${v.type === c ? 'selected' : ''}>${esc(c)}</option>`).join('')}</select></label>` : ''}
<label>From s <input data-f="from" size="7" value="${esc(v.from)}"></label><label>to s <input data-f="to" size="7" value="${esc(v.to)}"></label>
<label>Go to packet <input data-f="goto" size="9" placeholder="packet"></label><button data-act="goto">Go</button>
<label>Deltas <select data-f="unit"><option value="ticks" ${v.unit === 'ticks' ? 'selected' : ''}>90 kHz ticks</option><option value="ms" ${v.unit === 'ms' ? 'selected' : ''}>ms</option></select></label>
<span class="pes-spacer"></span><button data-act="csv-filtered">CSV (filtered)</button><button data-act="csv-all">CSV (all stored rows)</button></div>`;
    const pager = `<div class="pes-pager"><button data-act="prev" ${v.page ? '' : 'disabled'}>◂ Prev</button><span>${num(list.length)} row(s) · page ${v.page + 1} of ${pages}</span><button data-act="next" ${v.page < pages - 1 ? '' : 'disabled'}>Next ▸</button></div>`;
    const width = cols.length + 2;
    let body = '';
    for (const i of shown) {
      const codes = rowCodes(data, i);
      const worst = codes.reduce((m, c) => Math.min(m, info[c]?.priority ?? 3), 9);
      const cls = [codes.length ? `row-p${worst}` : '', data.columns.type && !data.columns.type[i] ? 'pes-cont' : '', v.flash === i ? 'pes-flash' : ''].join(' ');
      if (data.columns.f[i] & 8) body += `<tr class="pes-splice"><td colspan="${width}">PCR discontinuity / new PCR segment before this row</td></tr>`;
      body += `<tr class="${cls}" data-pos="${i}">${cols.map((c) => `<td class="${c.cls}">${c.html(i)}</td>`).join('')}<td>${codes.map((c) => `<span class="priority p${info[c]?.priority ?? 3}" title="${esc(info[c]?.explanation || '')}">${esc(c)}</span>`).join(' ')}</td><td><button data-ptgoto="${data.columns.packet[i] * 188}">Inspect</button></td></tr>`;
    }
    root.innerHTML = `${selector}${kpis(r, a, meta, data, v)}<h3>Problems</h3>${problemSummary(meta, info)}${filters}${pager}
<div class="table-wrap pes-wrap"><table class="pes-table"><thead><tr>${cols.map((c) => `<th class="${c.cls}">${esc(c.label)}</th>`).join('')}<th>Problems</th><th></th></tr></thead><tbody>${body || `<tr><td colspan="${width}">No rows match the filters.</td></tr>`}</tbody></table></div>${pager}`;
    bindSelector(a, root);
    bindControls(a, root, data, d, list, cols);
    if (v.flash != null) {
      const row = root.querySelector(`tr[data-pos="${v.flash}"]`);
      if (row) row.scrollIntoView({ block: 'center' });
    }
  }

  function bindSelector(a, root) {
    $$('#pes-root [data-pid]').forEach((b) => (b.onclick = () => { const v = view(a); v.pid = b.dataset.pid; v.page = 0; Object.assign(v, { only: false, code: '', type: '', from: '', to: '', flash: null }); draw(a); }));
  }

  function bindControls(a, root, data, d, list, cols) {
    const v = view(a);
    $$('#pes-root [data-ptgoto]').forEach((b) => (b.onclick = () => Insp.openAtByte(a.path, +b.dataset.ptgoto)));
    $$('#pes-root [data-f]').forEach((el) => {
      const apply = () => {
        const k = el.dataset.f;
        if (k === 'goto') return;
        v[k] = el.type === 'checkbox' ? el.checked : el.value.trim();
        v.page = 0;
        v.flash = null;
        draw(a);
      };
      el.onchange = apply;
    });
    const go = () => {
      const target = +$('#pes-root [data-f="goto"]').value;
      if (!target) return;
      v.jump = target;
      draw(a);
    };
    $('#pes-root [data-f="goto"]').onkeydown = (ev) => ev.key === 'Enter' && go();
    $$('#pes-root [data-act]').forEach((b) => (b.onclick = () => {
      const act = b.dataset.act;
      if (act === 'prev') v.page--, (v.flash = null), draw(a);
      else if (act === 'next') v.page++, (v.flash = null), draw(a);
      else if (act === 'goto') go();
      else csv(a, data, d, act === 'csv-all' ? data.columns.n.map((_, i) => i) : list);
    }));
    const positions = (code) => Object.keys(data.codes).map(Number).filter((i) => data.codes[i].includes(code)).sort((x, y) => x - y);
    $$('#pes-root [data-first]').forEach((b) => (b.onclick = () => { const p = positions(b.dataset.first); if (p.length) { v.cursor[b.dataset.first] = 0; jumpTo(data, v, p[0]); draw(a); } }));
    $$('#pes-root [data-next]').forEach((b) => (b.onclick = () => {
      const code = b.dataset.next, p = positions(code);
      if (!p.length) return;
      const after = p.findIndex((i) => i > (v.flash ?? -1));
      jumpTo(data, v, p[after < 0 ? 0 : after]);
      draw(a);
    }));
  }

  function csv(a, data, d, rows) {
    const q = (x) => (x == null ? '' : /[",\n]/.test(String(x)) ? '"' + String(x).replace(/"/g, '""') + '"' : String(x));
    // always ticks, plus an ms column for every tick difference, whatever unit the table shows
    const ticks = columns(data, d, { unit: 'ticks' });
    const cols = [...ticks, ...ticks.filter((c) => /^(ΔPTS|ΔDTS|PTS−DTS)/.test(c.label)).map((c) => ({
      label: c.label + ' ms', raw: (i) => { const x = c.raw(i); return x === '' || x == null ? '' : x / 90; } }))];
    const lines = [[...cols.map((c) => c.label), 'Problems'].map(q).join(',')];
    for (const i of rows) lines.push([...cols.map((c) => c.raw(i)), (data.codes[i] || []).join(' ')].map(q).join(','));
    const base = (a.result?.name || a.path.split('/').pop() || 'analysis').replace(/\.[^.]+$/, '');
    const link = document.createElement('a');
    link.href = URL.createObjectURL(new Blob([lines.join('\n') + '\n'], { type: 'text/csv' }));
    link.download = `${base}_pid${data.pid}_pes.csv`;
    link.click();
    URL.revokeObjectURL(link.href);
  }

  // ---- hooks used by app.js
  const pesLink = (r, pid) => (r.pes_table?.pids?.[pid] ? `<button data-pestab="${pid}">Table →</button>` : '');
  const rowButton = (r, t, l) =>
    ROW_CODES.has(t.code) && t.pid != null && r.pes_table?.pids?.[t.pid] ? `<button data-pesrow="${t.pid}|${l.packet}">Row</button>` : '';
  function open(a, pid, packet) {
    const v = view(a);
    v.pid = String(pid);
    v.jump = packet ?? null;
    v.page = 0;
    state.reportTab = 'pes';
    renderReport();
  }
  window.PesTiming = { pesLink, rowButton, open, ROW_CODES };
  REPORT_RENDER.pes = () => '<div id="pes-root"></div>';
  REPORT_AFTER.pes = () => draw(state.report);
})();

/* ------------------------------------------------------------ audio levels */
const AUDIO = { timer: null };
async function loadAudio(start, force = false) {
  const panel = $('#audio-panel'),
    path = state.report?.path;
  clearTimeout(AUDIO.timer);
  if (!panel || !path || state.reportTab !== 'audio') return;
  try {
    const st = start
      ? await api('/api/audio', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path, force }),
        })
      : await api('/api/audio?path=' + encodeURIComponent(path));
    if (st.status === 'complete') return renderAudio(st.result);
    if (st.status === 'running') {
      panel.innerHTML = `<p style="margin-top:12px">Measuring audio levels… ${Math.round((st.progress || 0) * 100)} %</p><div class="bar" style="max-width:420px"><i style="width:${Math.round((st.progress || 0) * 100)}%"></i></div><p class="hint-text">Every audio PID is decoded once, at low priority, so live inputs are not affected.</p>`;
      AUDIO.timer = setTimeout(() => loadAudio(false), 1500);
      return;
    }
    panel.innerHTML = `<div class="audio-start"><p>${st.status === 'failed' ? `<b style="color:var(--red)">Audio analysis failed:</b> ${esc(st.error)}` : 'Measure the level of every audio channel: peak, RMS, true peak, silence, clipping and EBU R128 loudness over time.'}</p>
<button class="primary" id="audio-run">${st.status === 'failed' ? 'Try again' : 'Measure audio levels'}</button><p class="hint-text">All audio PIDs are decoded once, at low priority. The result is cached for this file.</p></div>`;
    $('#audio-run').onclick = () => loadAudio(true, true);
  } catch (e) {
    panel.innerHTML = `<p style="color:var(--red);margin-top:12px">${esc(e.message)}</p>`;
  }
}
const dB = (v) => (v <= -119.9 ? '−∞' : fmtNum(v, 1));
const captionReports = new Map();
function renderCaptionResult(job) {
  const report = job.result;
  const descriptors = (report.signaling || []).flatMap(pmt => [...(pmt.descriptors || []), ...(pmt.streams || []).flatMap(stream => (stream.descriptors || []).map(descriptor => ({...descriptor, pid: stream.pid})))]);
  const descriptorRows = descriptors.filter(d => [0x56,0x59,0x46,0x86].includes(d.tag));
  const link = file => `/api/media/captions/${job.key}/${encodeURIComponent(file)}`;
  $('#caption-panel').innerHTML = `<h3>Decoder capabilities</h3><p class="mono">${esc(report.backends.ccextractor)} · FFmpeg</p>
${report.warnings.length ? `<ul class="caption-warnings">${report.warnings.map(w=>`<li>${esc(w)}</li>`).join('')}</ul>` : ''}
<h3>Observed transport payload</h3><div class="table-wrap"><table><thead><tr><th>PID</th><th>Program</th><th>Codec</th><th>Classification</th><th>Payload counters</th><th>708 services / DVB pages</th></tr></thead><tbody>${report.inventory.map(stream=>`<tr><td class="mono">${stream.pid ?? '—'}</td><td>${stream.program ?? '—'}</td><td>${esc(stream.codec)}</td><td class="wrap">${esc(stream.transport?.classification || (stream.type === 'subtitle' ? 'Separate subtitle stream' : 'Not detected'))}</td><td class="wrap mono">${esc(JSON.stringify(stream.transport?.counts || {}))}</td><td class="wrap mono">${esc(JSON.stringify(stream.transport?.cea708_services || stream.transport?.page_ids || []))}</td></tr>`).join('')}</tbody></table></div>
<h3>Advertised languages and services</h3><div class="table-wrap"><table><thead><tr><th>PID</th><th>Descriptor</th><th>Details</th></tr></thead><tbody>${descriptorRows.map(d=>`<tr><td>${d.pid ?? 'program'}</td><td>${esc(d.name)}</td><td class="wrap mono">${esc(JSON.stringify(d.services || d.subtitles || d.pages))}</td></tr>`).join('') || '<tr><td colspan="3">No caption/subtitle descriptors advertised.</td></tr>'}</tbody></table></div>
<h3>Decoded text tracks</h3><div class="table-wrap"><table><thead><tr><th>Track</th><th>Cues</th><th>First</th><th>Last</th><th>Min / max duration</th><th>Overlaps</th><th>Invalid durations</th></tr></thead><tbody>${report.tracks.map(track=>`<tr><td>${esc(track.file)}</td><td>${track.cue_count}</td><td>${fmtSec(track.first_s)}</td><td>${fmtSec(track.last_s)}</td><td>${fmtSec(track.duration_min_s)} / ${fmtSec(track.duration_max_s)}</td><td>${track.overlaps}</td><td>${track.invalid_durations}</td></tr>`).join('') || '<tr><td colspan="7">No decoded text cues. See transport findings and decoder warnings.</td></tr>'}</tbody></table></div>
<h3>Transcript</h3><label>Track<select id="caption-track">${report.tracks.map((track,index)=>`<option value="${index}">${esc(track.file)} (${track.cue_count})</option>`).join('')}</select></label><div class="table-wrap"><table><thead><tr><th>Start</th><th>End</th><th>Text</th><th></th></tr></thead><tbody id="caption-cues"></tbody></table></div>
<h3>Exports</h3><div class="capture-links">${report.artifacts.map(file=>`<a href="${link(file.file)}" download>${esc(file.file)} (${fmtBytes(file.bytes)})</a>`).join('')}</div><ul class="caption-notes">${report.notes.map(note=>`<li>${esc(note)}</li>`).join('')}</ul>`;
  const render = () => {
    const track = report.tracks[Number($('#caption-track').value)];
    $('#caption-cues').innerHTML = track?.cues.slice(0,300).map((cue,index)=>`<tr><td class="mono">${fmtSec(cue.start)}</td><td class="mono">${fmtSec(cue.end)}</td><td class="caption-text">${esc(cue.text)}</td><td><button type="button" data-caption-cue="${index}">Inspect</button></td></tr>`).join('') || '<tr><td colspan="4">No cues in this track.</td></tr>';
    $$('[data-caption-cue]').forEach(button=>button.onclick=async()=>{
      const cue=track.cues[Number(button.dataset.captionCue)];
      await Insp.open('a',report.path);
      const times=Insp.src.a.index.t,target=times[0]+cue.start;
      let frame=0;for(let i=1;i<times.length&&Math.abs(times[i]-target)<Math.abs(times[frame]-target);i++)frame=i;
      Insp.go(frame);
    });
  };
  $('#caption-track').onchange=render;render();
}
function loadCaptionPanel() {
  const report = state.report, key = report.id + '|' + report.ts;
  if (captionReports.has(key)) return renderCaptionResult(captionReports.get(key));
  $('#caption-analyze').onclick = async () => {
    $('#caption-analyze').disabled = true;
    const active = () => state.report?.id === report.id && state.reportTab === 'captions' && !!$('#caption-status');
    try {
      const job = await mediaJob('captions', {path: report.path}, status => {if(active())$('#caption-status').textContent = `${status.status} · ${Math.round((status.progress || 0) * 100)}%`;}, active);
      if (job) {captionReports.set(key,job);if(active())renderCaptionResult(job);}
    } catch (error) {if(active())$('#caption-status').textContent=error.message;}
    finally {if($('#caption-analyze'))$('#caption-analyze').disabled=false;}
  };
}
function renderAudio(result) {
  const panel = $('#audio-panel');
  if (!result.streams.length) {
    panel.innerHTML =
      '<p style="margin-top:12px">No audio streams found in this file.</p>';
    return;
  }
  const th = result.thresholds || {};
  let html = `<div class="toolbar-actions" style="margin:10px 0"><button id="audio-redo">Re-measure</button><span class="hint-text">Silence below ${th.silence_dbfs} dBFS · clipping at or above ${th.clip_dbfs} dBFS · levels in 100 ms windows</span></div>`;
  result.streams.forEach((s, n) => {
    if (s.error) {
      html += `<div class="psi-card"><header><strong>Audio stream ${s.index}</strong><span>PID ${s.pid ?? '?'}</span></header><p style="padding:8px 12px;color:var(--red)">${esc(s.error)}</p></div>`;
      return;
    }
    const L = s.loudness,
      kpi = (k, v, bad) =>
        `<div class="kpi"><span>${k}</span><strong style="${bad ? 'color:var(--red)' : ''}">${esc(v)}</strong></div>`;
    const issues = [];
    s.channel_levels.forEach((c) => {
      if (c.dead)
        issues.push(
          `Channel ${c.name} is silent for the whole file (peak below ${th.silence_dbfs} dBFS).`,
        );
      else if (c.silent_percent > 5)
        issues.push(
          `Channel ${c.name} is silent for ${c.silent_s} s (${c.silent_percent} %) while other channels carry audio.`,
        );
      if (c.clipped_frames)
        issues.push(
          `Channel ${c.name} reaches digital full scale in ${c.clipped_frames} window(s): clipping.`,
        );
    });
    if (L.true_peak_dbtp > -1)
      issues.push(
        `True peak ${fmtNum(L.true_peak_dbtp, 1)} dBTP is above the EBU R128 limit of −1 dBTP.`,
      );
    const live = s.channel_levels.filter((c) => !c.dead);
    if (live.length >= 2 && s.channels === 2) {
      const d = Math.abs(live[0].rms_dbfs - live[1].rms_dbfs);
      if (d > 6)
        issues.push(
          `Left and right differ by ${fmtNum(d, 1)} dB RMS: unbalanced stereo.`,
        );
    }
    html += `<div class="psi-card"><header><strong>Audio PID ${s.pid ?? '?'} (${s.pid != null ? hex(s.pid) : '?'})</strong><span>${esc(s.codec)}</span><span>${esc(s.layout || '')} · ${s.channels} ch</span><span>${s.sample_rate} Hz</span><span>${fmtSec(s.duration_s)}</span></header>
<div class="kpis" style="padding:10px 12px">${[
      kpi(
        'Integrated loudness',
        L.integrated_lufs != null
          ? fmtNum(L.integrated_lufs, 1) + ' LUFS'
          : '—',
      ),
      kpi('Loudness range', fmtNum(L.range_lu, 1) + ' LU'),
      kpi(
        'True peak',
        fmtNum(L.true_peak_dbtp, 1) + ' dBTP',
        L.true_peak_dbtp > -1,
      ),
      kpi('Momentary max', fmtNum(L.momentary_max_lufs, 1) + ' LUFS'),
      kpi('Short-term max', fmtNum(L.short_term_max_lufs, 1) + ' LUFS'),
    ].join('')}</div>
${issues.length ? `<ul class="audio-issues">${issues.map((i) => `<li>${esc(i)}</li>`).join('')}</ul>` : '<p class="hint-text" style="padding:0 12px">No silent channels, clipping or true-peak overs.</p>'}
<div class="table-wrap" style="margin:8px 0 0;border:0;border-top:1px solid var(--line)"><table><thead><tr><th>Ch</th><th>Name</th><th class="num">Peak dBFS</th><th class="num">True peak dBTP</th><th class="num">RMS dBFS</th><th style="min-width:200px">Level</th><th class="num">Silent</th><th class="num">Clipped</th><th>Status</th></tr></thead><tbody>
${s.channel_levels
  .map(
    (
      c,
    ) => `<tr><td>${c.channel}</td><td><b>${esc(c.name)}</b></td><td class="num">${dB(c.peak_dbfs)}</td><td class="num">${dB(c.true_peak_dbtp)}</td><td class="num">${dB(c.rms_dbfs)}</td>
<td><span class="meter"><i class="rms" style="width:${Math.max(0, Math.min(100, ((c.rms_dbfs + 80) / 80) * 100))}%"></i><b class="pk" style="left:${Math.max(0, Math.min(100, ((c.peak_dbfs + 80) / 80) * 100))}%"></b></span></td>
<td class="num">${c.silent_percent}%</td><td class="num">${c.clipped_frames}</td><td>${c.dead ? pill('SILENT', 'bad') : c.clipped_frames ? pill('CLIPPING', 'bad') : c.silent_percent > 5 ? pill('GAPS', 'warn') : pill('OK', 'ok')}</td></tr>`,
  )
  .join('')}</tbody></table></div>
${Chart.card(`a-${n}-rms`, 'RMS level per channel', 'dBFS')}${Chart.card(`a-${n}-peak`, 'Peak level per channel', 'dBFS, highest sample in each interval')}${Chart.card(`a-${n}-lufs`, 'Loudness over time', 'EBU R128 momentary (400 ms) and short-term (3 s)')}</div>`;
  });
  panel.innerHTML = html;
  $('#audio-redo').onclick = () => loadAudio(true, true);
  result.streams.forEach((s, n) => {
    if (s.error) return;
    const names = s.channel_names,
      ser = s.series,
      colors = [
        '#285ea8',
        '#c33d32',
        '#167b5b',
        '#7a8691',
        '#c17a16',
        '#7b4fb0',
        '#157b91',
        '#a0447a',
      ];
    const lines = (key) =>
      names.map((name, i) => ({
        name,
        x: ser.x,
        y: ser[key][name],
        color: colors[i % colors.length],
        width: 1.3,
      }));
    Chart.draw(`a-${n}-rms`, {
      series: lines('rms'),
      fmtY: (v) => fmtNum(v, 0) + ' dB',
      clampY: [-90, 3],
    });
    Chart.draw(`a-${n}-peak`, {
      series: lines('peak'),
      fmtY: (v) => fmtNum(v, 0) + ' dB',
      clampY: [-90, 3],
      hlines: [{ y: -1, label: '−1 dBFS', color: '#c17a16' }],
    });
    Chart.draw(`a-${n}-lufs`, {
      series: [
        {
          name: 'momentary',
          x: ser.x,
          y: ser.momentary,
          color: '#285ea8',
          width: 1.1,
        },
        {
          name: 'short-term',
          x: ser.x,
          y: ser.short_term,
          color: '#c17a16',
          width: 1.8,
        },
      ],
      fmtY: (v) => fmtNum(v, 0) + ' LUFS',
      clampY: [-70, 0],
      hlines: [
        { y: -23, label: '−23 LUFS (EBU R128)', color: '#167b5b' },
        { y: -24, label: '−24 LUFS (ATSC A/85)', color: '#7b4fb0' },
      ],
    });
  });
}
async function analyzePath(path) {
  if (!path) return toast('Choose a capture first');
  try {
    const r = await api('/api/analyze', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path }),
    });
    toast(`Analysis #${r.analysis_id} started`);
    await loadAnalyses();
  } catch (e) {
    toast(e.message);
  }
}
$('#analyze-btn').onclick = () => analyzePath($('#analyze-file').value);
let metaSave = null,
  metaExtended = false;
/* Name / ID / description of any media file. `extended` (cycle 20, shared library) adds role, tags and encoder settings,
   saved through PUT /api/library/meta by the caller's onSave. */
function openMetaDialog({ heading, file, meta = {}, submit, onSave, extended = false, autoRole = '' }) {
  const form = $('#meta-form');
  form.reset();
  $('#meta-heading').textContent = heading;
  $('#meta-file').textContent = file;
  for (const key of ['title', 'reference', 'description'])
    form.elements[key].value = meta[key] || '';
  metaExtended = extended;
  $('#meta-more').classList.toggle('hidden', !extended);
  if (extended) {
    const auto = autoRole || meta.effective_role || '';
    $('#meta-role').options[0].textContent = `Automatic (from the folder${auto && !meta.role ? `: ${PQ_ROLES[auto] || auto}` : ''})`;
    $('#meta-role').value = meta.role || '';
    $('#meta-tags').value = (meta.tags || []).join(', ');
    $('#meta-settings-rows').innerHTML = '';
    (meta.settings || []).forEach(([k, v]) => metaSettingRow(k, v));
    const origin = meta.origin || {},
      bits = [];
    if (meta.source) bits.push(meta.source);
    else if (origin.kind) bits.push(`Origin: ${origin.kind}${origin.remote_path ? ` (${origin.remote_path})` : ''}`);
    if (meta.sha256) bits.push(`SHA-256 ${meta.sha256.slice(0, 16)}…${meta.sha256_verified ? ' (verified)' : ' (file changed since)'}`);
    $('#meta-origin').textContent = bits.join(' · ');
    $('#meta-more').open = !!(meta.role || meta.tags?.length || meta.settings?.length);
  }
  $('#meta-submit').textContent = submit;
  $('#meta-error').textContent = '';
  metaSave = onSave;
  $('#meta-dialog').showModal();
  form.elements.title.focus();
}
function metaSettingRow(key = '', value = '') {
  const row = document.createElement('div');
  row.className = 'lib-setting-row';
  row.innerHTML = `<input data-k list="meta-setting-keys" maxlength="32" aria-label="Setting" placeholder="setting" value="${esc(key)}"/><input data-v maxlength="200" aria-label="Value" placeholder="value" value="${esc(value)}"/><button type="button" class="icon" aria-label="Remove this setting" title="Remove">×</button>`;
  row.querySelector('button').onclick = () => {
    const next = row.nextElementSibling?.querySelector('input') || $('#meta-settings-add');
    row.remove();
    next.focus();
  };
  $('#meta-settings-rows').append(row);
  return row;
}
$('#meta-settings-add').onclick = () => {
  if ($$('#meta-settings-rows .lib-setting-row').length >= 24) return ($('#meta-error').textContent = 'At most 24 encoder settings');
  metaSettingRow().querySelector('input').focus();
};
$('#close-meta').onclick = $('#cancel-meta').onclick = () =>
  $('#meta-dialog').close();
$('#meta-form').onsubmit = async (e) => {
  e.preventDefault();
  const f = new FormData(e.target),
    data = {
      title: f.get('title'),
      reference: f.get('reference'),
      description: f.get('description'),
    };
  if (metaExtended) {
    data.role = f.get('role') || '';
    data.tags = pqParseTags(f.get('tags'));
    data.settings = $$('#meta-settings-rows .lib-setting-row')
      .map((row) => [row.querySelector('[data-k]').value.trim(), row.querySelector('[data-v]').value.trim()])
      .filter(([k, v]) => k || v);
  }
  $('#meta-submit').disabled = true;
  try {
    await metaSave(data);
    $('#meta-dialog').close();
  } catch (x) {
    $('#meta-error').textContent = x.message;
  } finally {
    $('#meta-submit').disabled = false;
  }
};
async function editCaptureMeta(path, meta) {
  // The shared library (cycle 20) stores role, tags and settings too; older servers only have /api/capture/meta.
  let full = null,
    library = false;
  try {
    full = await api('/api/library/meta?path=' + encodeURIComponent(path));
    library = true;
  } catch {
    /* no library on this server, or the file is outside it */
  }
  openMetaDialog({
    heading: 'Recording details',
    file: path,
    meta: full || meta,
    extended: library,
    submit: 'Save',
    onSave: async (data) => {
      if (library)
        await api('/api/library/meta', {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path, ...data }),
        });
      else
        await api('/api/capture/meta', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path, ...data }),
        });
      toast('Recording details saved');
      await Promise.all([loadFiles(), loadAnalyses()]);
      if (state.report?.path === path) await openReport(state.report.id);
      Insp.refreshNames();
      if (PQ.loaded) loadLibrary();
    },
  });
}
/* uploads (cycle 20 W3, cycle 32): tus 1.0.0 client for /v1/uploads. 64 MiB PATCH chunks, at most 2 files at a time. The
   upload URL is kept per file (name, size, last modified) in localStorage; si.tusmeta.* keeps what the "Interrupted"
   list needs after a reload. docs/cycle32-upload-ux.md */
/* UploadKit:start  pure: no DOM, no fetch */
const UploadKit = {
  HINT_BYTES: 20 * 2 ** 30,
  CANCEL_CONFIRM_BYTES: 2 ** 30,
  SHEET_MAX: 2 * 1024 * 1024,
  MAX_ATTEMPTS: 8,
  // copy of library.NON_MEDIA_EXTENSIONS (tests/cycle32/ui keeps them equal)
  NON_MEDIA: ['.txt', '.json', '.log', '.pcap', '.pcapng', '.xml', '.csv', '.md', '.html', '.htm', '.xlsx', '.xls', '.pdf', '.zip', '.gz', '.sha256', '.md5', '.sig', '.db', '.sqlite', '.jpg', '.jpeg', '.png', '.gif', '.yml', '.yaml', '.ini', '.cfg', '.srt', '.vtt'],
  // the name lists of servers that do not check content (MonitorManager.MEDIA_EXTENSIONS, pq_jobs.VIDEO_EXTENSIONS)
  LEGACY_NAMES: {
    uploads: ['.ts', '.mpg', '.mpeg', '.m2ts', '.mts', '.trp'],
    pq: ['.mov', '.mxf', '.mp4', '.m4v', '.mkv', '.avi', '.y4m', '.webm', '.ts', '.m2ts', '.mts', '.mpg', '.mpeg', '.trp', '.264', '.h264', '.265', '.hevc', '.266', '.vvc', '.ivf', '.obu'],
  },
  fmt: (n) => fmtBytes(n),
  ext(name) {
    const m = /\.[^./\\]+$/.exec(String(name || ''));
    return m ? m[0].toLowerCase() : '';
  },
  limit(n) {
    return n >= 2 ** 40 ? `${+(n / 2 ** 40).toFixed(1)} TiB` : `${+(n / 2 ** 30).toFixed(1)} GiB`;
  },
  // port of tsdetect.sniff_bytes: 4 sync bytes 188 or 192 apart, junk before the first one allowed
  sniffTs(u8) {
    for (const step of [188, 192]) {
      for (let s = 0; s < u8.length - 3 * step; s++)
        if (u8[s] === 0x47 && u8[s + step] === 0x47 && u8[s + 2 * step] === 0x47 && u8[s + 3 * step] === 0x47) return true;
    }
    return false;
  },
  // content of a file the head of which is known; a file too short for 4 packets is judged by its name, as the server does
  isTs(file, head) {
    if (!head) return true;
    if (file.size < 3 * 188 + 1) return UploadKit.LEGACY_NAMES.uploads.includes(UploadKit.ext(file.name));
    return UploadKit.sniffTs(head);
  },
  // advisory checks before a file starts. rules: {place, expect: 'ts'|'video'|'spreadsheet', maxBytes, hintBytes,
  // contentCheck, alternative}. -> {block: text|null, confirm: {text, actions}|null, large}
  check(file, head, rules) {
    const K = UploadKit,
      name = file.name,
      ext = K.ext(name),
      q = `“${name}”`,
      none = { block: null, confirm: null };
    if (rules.expect === 'spreadsheet') {
      if (ext !== '.xls' && ext !== '.xlsx')
        return { ...none, block: `${q} is not an Excel workbook. Choose an .xls or .xlsx file up to 2 MB.` };
      if (file.size > K.SHEET_MAX) return { ...none, block: `${q} is ${K.fmt(file.size)}, more than the 2 MiB limit for an input list.` };
      return none;
    }
    if (!file.size) return { ...none, block: `${q} is empty.` };
    if (K.NON_MEDIA.includes(ext)) return { ...none, block: `${q} is not a video file.` };
    if (rules.maxBytes && file.size > rules.maxBytes)
      return {
        ...none,
        large: true,
        block: `${q} is ${K.fmt(file.size)}, more than the ${K.limit(rules.maxBytes)} browser limit for ${rules.place}.`,
      };
    if (!rules.contentCheck) {
      const names = K.LEGACY_NAMES[rules.expect === 'ts' ? 'uploads' : 'pq'];
      if (!names.includes(ext))
        return {
          ...none,
          block: `${q}: This server accepts ${names.join(', ')} for ${rules.expect === 'ts' ? 'TS Analyzer' : 'Picture quality'}; rename the file or update StreamInsight`,
        };
    }
    const ts = K.isTs(file, head);
    if (rules.expect === 'ts' && !ts) {
      const skip = { act: 'confirm-no', label: 'Skip', safe: true };
      return {
        ...none,
        confirm: {
          kind: 'not-ts',
          text: 'Not an MPEG-TS file.',
          // the Picture quality library has no content check, so offer it only for names that look like video
          actions: rules.alternative && K.LEGACY_NAMES.pq.includes(ext) ? [skip, { act: 'confirm-alt', label: 'Add to Picture quality library' }] : [skip],
        },
      };
    }
    if (rules.expect === 'video' && !K.LEGACY_NAMES.pq.includes(ext) && !ts)
      return { ...none, block: `${q} is not a video file that Picture quality can read (MXF, MOV, MP4, MKV, AVI, Y4M, WebM, IVF, OBU, raw H.264/HEVC/VVC or an MPEG transport stream).` };
    if (file.size > (rules.hintBytes || K.HINT_BYTES))
      return {
        ...none,
        confirm: {
          kind: 'huge',
          text: `${q} is ${K.fmt(file.size)}. A browser upload this large can take hours and pauses if this tab closes.`,
          actions: [
            { act: 'confirm-yes', label: 'Upload anyway' },
            { act: 'confirm-hint', label: 'Faster ways to copy large files' },
            { act: 'confirm-no', label: 'Skip', safe: true },
          ],
        },
      };
    return none;
  },
  // bytes/s smoothed over about 10 s; null for the first 3 s. samples: [{t (ms), b (bytes)}]
  rate(samples, now) {
    if (!samples || samples.length < 2 || now - samples[0].t < 3000) return null;
    let r = null;
    for (let i = 1; i < samples.length; i++) {
      const dt = samples[i].t - samples[i - 1].t;
      if (dt <= 0) continue;
      const inst = ((samples[i].b - samples[i - 1].b) * 1000) / dt;
      r = r === null ? inst : r + (1 - Math.exp(-dt / 10000)) * (inst - r);
    }
    return r > 0 ? r : null;
  },
  eta(s) {
    return s >= 3600 ? (s / 3600).toFixed(1) + ' h' : s >= 60 ? Math.ceil(s / 60) + ' min' : Math.ceil(s) + ' s';
  },
  dur(s) {
    s = Math.max(0, Math.round(s));
    const two = (n) => String(n).padStart(2, '0');
    return s >= 3600 ? `${Math.floor(s / 3600)} h ${two(Math.floor((s % 3600) / 60))} min` : s >= 60 ? `${Math.floor(s / 60)} min ${two(s % 60)} s` : `${s} s`;
  },
  pct(p) {
    return p > 0 && p < 1 ? p.toFixed(1) : String(Math.floor(p));
  },
  stateOf(item) {
    return item.state === 'done' ? 'finished' : item.state;
  },
  // one row of the panel as plain data. item: {file:{name,size}, state, sent, error, place, pausedBy, attempt, samples,
  // t0, t1, legacy, cancelAsk, confirm, large, detailsOk, nextLinks, saved:{expires}}
  view(item, now) {
    const K = UploadKit,
      size = item.file.size || 0,
      sent = Math.min(item.sent || 0, size),
      p = size ? (sent / size) * 100 : 0,
      pct = K.pct(p),
      bytes = `${K.fmt(sent)} of ${K.fmt(size)}`,
      state = K.stateOf(item),
      cancel = { act: 'cancel', label: 'Cancel', icon: 'x' };
    const pause = item.legacy ? [] : [{ act: 'toggle', label: 'Pause', icon: 'pause' }];
    const v = { state, label: '', progress: `${bytes} · ${pct} %`, buttons: [], msg: '', bad: false, next: [], chip: item.place || '', name: item.file.name };
    switch (state) {
      case 'confirm':
        v.label = 'Needs your choice';
        v.progress = K.fmt(size);
        v.msg = item.confirm?.text || '';
        v.buttons = item.confirm?.actions || [];
        break;
      case 'blocked':
        v.label = 'Not uploaded';
        v.progress = K.fmt(size);
        v.msg = item.error || '';
        v.bad = true;
        v.buttons = [...(item.large ? [{ act: 'hint', label: 'Faster ways to copy large files' }] : []), { act: 'dismiss', label: 'Dismiss' }];
        break;
      case 'queued':
        v.label = item.resumeBase != null ? 'Resuming…' : 'Waiting';
        v.progress = K.fmt(size);
        v.buttons = [...pause, cancel];
        break;
      case 'uploading': {
        v.label = item.resumeBase != null && sent <= item.resumeBase ? 'Resuming…' : 'Uploading';
        const r = K.rate(item.samples, now);
        v.progress += r ? ` · ${K.fmt(r)}/s · ${K.eta((size - sent) / r)} left` : ' · —';
        v.buttons = [...pause, cancel];
        break;
      }
      case 'retrying':
        v.label = `Reconnecting (attempt ${item.attempt || 1} of ${K.MAX_ATTEMPTS})`;
        v.progress = bytes;
        v.buttons = [...pause, cancel];
        break;
      case 'paused':
        v.label = item.pausedBy === 'server' && item.error ? `Paused: ${item.error}` : 'Paused';
        v.buttons = [{ act: 'toggle', label: 'Resume', icon: 'play' }, cancel];
        break;
      case 'finished':
        v.label = 'Finished';
        v.progress = `${K.fmt(size)} in ${K.dur(((item.t1 ?? now) - (item.t0 ?? now)) / 1000)}`;
        v.buttons = [{ act: 'dismiss', label: 'Dismiss' }];
        v.next = (item.nextLinks || []).map((l, i) => ({ label: l.label, i }));
        break;
      case 'failed':
        v.label = `Failed: ${item.error || 'upload failed'}`;
        v.progress = bytes;
        v.bad = true;
        v.buttons = [...(item.retryable === false ? [] : [{ act: 'retry', label: 'Retry', icon: 'retry' }]), { act: 'dismiss', label: 'Dismiss' }];
        break;
      case 'interrupted': {
        v.label = 'Interrupted';
        const until = item.saved?.expires
          ? ` · kept until ${new Date(item.saved.expires).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })}`
          : '';
        v.progress = bytes + until;
        v.msg = item.error || '';
        v.bad = !!item.error;
        v.buttons = [{ act: 'resume-pick', label: 'Choose file to resume', icon: 'upload' }, { act: 'discard', label: 'Discard' }];
        break;
      }
    }
    if (item.detailsOk && ['queued', 'uploading', 'retrying', 'paused', 'finished'].includes(state)) {
      const dismiss = v.buttons.filter((b) => b.act === 'dismiss');
      v.buttons = [...v.buttons.filter((b) => b.act !== 'dismiss'), { act: 'details', label: 'Add details' }, ...dismiss];
    }
    if (item.cancelAsk && ['queued', 'uploading', 'retrying', 'paused'].includes(state)) {
      v.msg = `Stop and delete the ${K.fmt(sent)} uploaded so far?`;
      v.buttons = [{ act: 'cancel-no', label: 'Keep uploading', safe: true }, { act: 'cancel-yes', label: 'Delete upload', icon: 'x' }];
    }
    v.aria = { now: Math.floor(p), text: `${bytes}, ${pct} percent` };
    return v;
  },
  // text for the polite live region when the state changed (never for percent ticks); prev = previous view state
  announce(prev, item) {
    const K = UploadKit,
      s = K.stateOf(item),
      name = item.file.name;
    if (s === prev) return null;
    const pct = K.pct(item.file.size ? (Math.min(item.sent || 0, item.file.size) / item.file.size) * 100 : 0);
    switch (s) {
      case 'confirm':
        return `${name} needs a choice: ${item.confirm?.text || ''}`;
      case 'blocked':
        return `${name} not uploaded: ${item.error || ''}`;
      case 'uploading':
        return prev === undefined || prev === 'queued' || prev === 'confirm' ? `Upload started: ${name}` : null;
      case 'paused':
        return item.pausedBy === 'server' && item.error ? `Upload paused: ${name}. ${item.error}` : `Upload paused: ${name}, ${pct} percent`;
      case 'finished':
        return `Upload finished: ${name}.${item.result?.analysis_id ? ` Analysis ${item.result.analysis_id} started.` : ''}`;
      case 'failed':
        return `Upload failed: ${name}. ${item.error || ''}`;
      default:
        return null;
    }
  },
  // 'N uploading · N waiting · N finished' for the panel header
  summary(states) {
    const groups = [
      [['uploading', 'retrying'], 'uploading'],
      [['queued'], 'waiting'],
      [['paused'], 'paused'],
      [['confirm'], 'needing a choice'],
      [['interrupted'], 'interrupted'],
      [['failed', 'blocked'], 'not uploaded'],
      [['finished'], 'finished'],
    ];
    return groups
      .map(([of, text]) => [states.filter((s) => of.includes(s)).length, text])
      .filter(([n]) => n)
      .map(([n, text]) => `${n} ${text}`)
      .join(' · ');
  },
  // 'uploads=53687091200,pq-references=2199023255552' -> {uploads: n, ...}
  parseTargets(header) {
    const out = {};
    for (const part of String(header || '').split(',')) {
      const [k, v] = part.split('=');
      if (k && v !== undefined && /^\d+$/.test(v.trim())) out[k.trim()] = Number(v);
    }
    return out;
  },
  savedKey: (f) => `si.tus.${f.name}.${f.size}.${f.lastModified}`,
  metaKey: (f) => `si.tusmeta.${f.name}.${f.size}.${f.lastModified}`,
};
/* UploadKit:end */
const TUS_CHUNK = 64 << 20;
const TUS_TARGETS = { uploads: 'Uploads', 'pq-references': 'PQ references', 'pq-outputs': 'PQ outputs', 'pq-inbox': 'PQ inbox' };
const Uploads = { items: [], running: 0, max: 2, seq: 0, tus: null, targets: {}, maxSize: 0, contentCheck: false };
const tusKey = UploadKit.savedKey;
function tusSaved(key, value) {
  try {
    if (value === undefined) return localStorage.getItem(key);
    if (value === null) localStorage.removeItem(key);
    else localStorage.setItem(key, value);
  } catch {
    /* storage blocked: uploads still work, they just do not survive a reload */
  }
  return null;
}
/* The URL (old key, unchanged so 1.8.0 and 1.9.0 stay compatible) and what the Interrupted list needs. */
function tusRemember(item) {
  const f = item.file;
  tusSaved(UploadKit.savedKey(f), item.url);
  tusSaved(
    UploadKit.metaKey(f),
    JSON.stringify({ v: 1, url: item.url, target: item.target, name: f.name, size: f.size, lastModified: f.lastModified, title: item.meta?.title || '', place: item.place || '', started: Date.now() }),
  );
}
function tusForget(file) {
  tusSaved(UploadKit.savedKey(file), null);
  tusSaved(UploadKit.metaKey(file), null);
}
async function tusAvailable() {
  if (Uploads.tus === null) {
    try {
      const r = await fetch('/v1/uploads', { method: 'OPTIONS' });
      Uploads.tus = r.status === 204 && (r.headers.get('Tus-Version') || '').split(',').includes('1.0.0');
      if (Uploads.tus) {
        Uploads.targets = UploadKit.parseTargets(r.headers.get('X-SI-Targets'));
        Uploads.maxSize = Number(r.headers.get('Tus-Max-Size')) || 0;
        // absent on servers that only check file names (monolith before 0.22.0, media-catalog before 1.5.0)
        Uploads.contentCheck = (r.headers.get('X-SI-Content-Check') || '').toLowerCase() === 'ts-head';
      }
    } catch {
      return false;
    }
  }
  return Uploads.tus;
}
function tusB64(text) {
  let s = '';
  for (const b of new TextEncoder().encode(String(text))) s += String.fromCharCode(b);
  return btoa(s);
}
function tusRequest(method, url, headers = {}, body = null, onprogress = null, item = null) {
  return new Promise((resolve, reject) => {
    const xhr = new XMLHttpRequest();
    xhr.open(method, url);
    xhr.setRequestHeader('Tus-Resumable', '1.0.0');
    for (const [k, v] of Object.entries(headers)) xhr.setRequestHeader(k, String(v));
    if (onprogress) xhr.upload.onprogress = (e) => onprogress(e.loaded);
    xhr.onload = () => {
      let json = null;
      try {
        json = xhr.responseText ? JSON.parse(xhr.responseText) : null;
      } catch {
        /* not JSON */
      }
      resolve({ status: xhr.status, header: (n) => xhr.getResponseHeader(n), json });
    };
    xhr.onerror = xhr.onabort = xhr.ontimeout = () => reject(new Error('network'));
    if (item) item.xhr = xhr;
    xhr.send(body);
  });
}
/* Add a row to the panel. state 'queued' starts (up to Uploads.max at a time); 'confirm', 'blocked' and 'interrupted' wait
   for the user. item.done resolves with {path, analysis_id} when the server has the whole file, rejects on a refusal
   (name clash, wrong type, expired) or with 'cancelled'. Network drops and a full disk pause the item instead. */
function uploadEnqueue(file, o = {}) {
  const item = {
    id: ++Uploads.seq, file, meta: o.meta || {}, target: o.target || 'uploads', place: o.place || '', ub: o.ub || null,
    offset: 0, sent: 0, state: o.state || 'queued', error: o.error || '', large: !!o.large, confirm: o.confirm || null,
    legacy: !!o.legacy, saved: o.saved || null, detailsOk: !!o.detailsOk && !o.legacy, samples: [], nextLinks: [],
  };
  item.done = new Promise((resolve, reject) => {
    item.resolve = resolve;
    item.reject = reject;
  });
  item.done.then(() => uploadFinished(item), () => {});
  Uploads.items.push(item);
  renderUploadQueue();
  if (item.state === 'queued') pumpUploads();
  return item;
}
function tusUpload(file, meta = {}, target = 'uploads') {
  return uploadEnqueue(file, { meta, target }).done;
}
function pumpUploads() {
  while (Uploads.running < Uploads.max) {
    const item = Uploads.items.find((i) => i.state === 'queued');
    if (!item) break;
    Uploads.running++;
    item.state = 'uploading';
    item.error = '';
    item.samples = [];
    renderUploadQueue();
    (item.legacy ? runLegacy(item) : runUpload(item)).finally(() => {
      Uploads.running--;
      pumpUploads();
    });
  }
}
async function tusHead(item) {
  const r = await tusRequest('HEAD', item.url);
  if (r.status !== 200) return false;
  item.offset = item.sent = +r.header('Upload-Offset');
  return true;
}
function tusPause(item, message) {
  item.paused = true;
  item.pausedBy = 'server';
  item.state = 'paused';
  item.error = message;
  renderUploadQueue();
}
async function runUpload(item) {
  const { file } = item,
    key = UploadKit.savedKey(file);
  try {
    if (!item.url && tusSaved(key)) {
      item.url = tusSaved(key);
      if (!(await tusHead(item))) {
        item.url = null;
        tusForget(file);
      }
    } else if (item.url && !(await tusHead(item)))
      throw Object.assign(new Error('the upload expired; select the file again'), { gone: true });
    if (!item.url) {
      const m = item.meta || {},
        md = { filename: file.name, target: item.target };
      for (const k of ['title', 'reference', 'description', 'role']) if (m[k]) md[k] = m[k];
      for (const k of ['tags', 'settings']) if (m[k]?.length) md[k] = JSON.stringify(m[k]);
      if (m.analyze === false) md.analyze = 'false';
      const r = await tusRequest('POST', '/v1/uploads', {
        'Upload-Length': file.size,
        'Upload-Metadata': Object.entries(md)
          .map(([k, v]) => `${k} ${tusB64(v)}`)
          .join(','),
      });
      if (r.status !== 201) throw new Error(r.json?.error || `upload refused (HTTP ${r.status})`);
      item.url = r.header('Location');
      tusRemember(item);
    } else if (!tusSaved(UploadKit.metaKey(file))) tusRemember(item);
    item.t0 = performance.now();
    item.o0 = item.offset;
    let retries = 0;
    while (!item.result) {
      if (item.paused || item.cancelled) return;
      if (item.offset >= file.size) {
        const info = await api(item.url); // finished by an earlier attempt
        item.result = { path: info.path, analysis_id: info.analysis_id };
        break;
      }
      let r = null;
      try {
        r = await tusRequest(
          'PATCH',
          item.url,
          { 'Upload-Offset': item.offset, 'Content-Type': 'application/offset+octet-stream' },
          file.slice(item.offset, Math.min(file.size, item.offset + TUS_CHUNK)),
          (n) => {
            item.sent = item.offset + n;
            updateUploadItem(item);
          },
          item,
        );
      } catch {
        if (item.paused || item.cancelled) return;
      }
      if (r?.status === 204) {
        item.offset = item.sent = +r.header('Upload-Offset');
        retries = 0;
        if (r.header('X-SI-Path'))
          item.result = { path: r.header('X-SI-Path'), analysis_id: r.header('X-SI-Analysis-Id') };
        updateUploadItem(item);
        continue;
      }
      if (r?.status === 507) return tusPause(item, r.json?.error || 'not enough free space');
      if (r && r.status < 500 && r.status !== 423 && !(r.status === 409 && r.header('Upload-Offset')))
        throw Object.assign(new Error(r.json?.error || `upload failed (HTTP ${r.status})`), {
          gone: [404, 409, 410, 415].includes(r.status),
        });
      if (++retries > UploadKit.MAX_ATTEMPTS) return tusPause(item, 'connection lost');
      item.attempt = retries;
      item.state = 'retrying';
      renderUploadQueue();
      await new Promise((ok) => setTimeout(ok, Math.min(30000, 1000 * 2 ** retries)));
      if (item.paused || item.cancelled) return;
      await tusHead(item).catch(() => false);
      item.state = 'uploading';
      renderUploadQueue();
    }
    tusForget(file);
    item.state = 'done';
    item.sent = file.size;
    item.t1 = performance.now();
    renderUploadQueue();
    item.resolve(item.result);
  } catch (e) {
    if (item.paused || item.cancelled) return;
    if (e.gone) tusForget(file);
    item.state = 'failed';
    item.error = e.message === 'network' ? 'connection lost' : e.message;
    renderUploadQueue();
    item.reject(new Error(item.error));
  }
}
/* Old servers without /v1/uploads: one raw request (no resume, no pause). */
function runLegacy(item) {
  return new Promise((resolve) => {
    const xhr = new XMLHttpRequest(),
      f = item.file;
    item.xhr = xhr;
    item.t0 = performance.now();
    xhr.open('POST', '/api/upload');
    xhr.setRequestHeader('X-Filename', f.name);
    for (const [key, value] of Object.entries(item.meta || {}))
      if (['title', 'reference', 'description'].includes(key))
        xhr.setRequestHeader('X-Capture-' + key[0].toUpperCase() + key.slice(1), encodeURIComponent(value || ''));
    xhr.upload.onprogress = (ev) => {
      item.sent = ev.loaded;
      updateUploadItem(item);
    };
    const fail = (text) => {
      if (item.cancelled) return resolve();
      item.state = 'failed';
      item.error = text;
      renderUploadQueue();
      item.reject(new Error(text));
      resolve();
    };
    xhr.onload = () => {
      let r = null;
      try {
        r = JSON.parse(xhr.responseText);
      } catch {
        /* not JSON */
      }
      if (xhr.status >= 400) return fail(r?.error || `upload failed (HTTP ${xhr.status})`);
      item.result = { path: r?.path, analysis_id: r?.analysis_id };
      item.state = 'done';
      item.sent = f.size;
      item.t1 = performance.now();
      renderUploadQueue();
      item.resolve(item.result);
      resolve();
    };
    xhr.onerror = xhr.onabort = () => fail('connection lost');
    xhr.send(f);
  });
}
function dropUpload(item) {
  // keyboard focus must not fall back to the page when the row it is on disappears
  const li = document.querySelector(`#upq-list [data-upload="${item.id}"]`),
    had = li?.contains(document.activeElement);
  let target = null;
  if (had) target = (li.nextElementSibling || li.previousElementSibling)?.querySelector('button') || item.ub?.button || null;
  Uploads.items = Uploads.items.filter((i) => i !== item);
  renderUploadQueue();
  if (had && target && document.contains(target)) target.focus();
}
/* After the whole file is on the server: refresh the lists, build the next-action links, write details given meanwhile. */
function uploadFinished(item) {
  const ub = item.ub || UploadButton.byTarget[item.target];
  try {
    item.nextLinks = ub?.next(item) || [];
    ub?.refresh();
  } catch {
    /* the links are a convenience */
  }
  if (item.details && item.result?.path) uploadSaveDetails(item);
  renderUploadQueue();
  if (!item.nextLinks.length) setTimeout(() => Uploads.items.includes(item) && item.state === 'done' && dropUpload(item), 30000);
}
async function uploadSaveDetails(item) {
  const data = item.details;
  item.details = null;
  const body = JSON.stringify({ path: item.result.path, ...data }),
    json = { 'Content-Type': 'application/json' };
  try {
    await api('/api/library/meta', { method: 'PUT', headers: json, body });
  } catch {
    try {
      await api('/api/capture/meta', { method: 'POST', headers: json, body });
    } catch (e) {
      return toast(`Details of ${item.file.name} were not saved: ${e.message}`);
    }
  }
  toast(`Details of ${item.file.name} saved`);
  item.ub?.refresh();
}
function uploadDetails(item) {
  const ub = item.ub;
  openMetaDialog({
    heading: 'Upload details',
    file: `${item.file.name} · ${fmtBytes(item.file.size)}`,
    meta: { ...item.meta, ...(item.details || {}) },
    extended: !!ub?.opts.extended,
    autoRole: ub?.opts.role || '',
    submit: 'Save details',
    onSave: async (data) => {
      if (!item.url) item.meta = { ...item.meta, ...data }; // sent when the upload is created
      else if (item.state === 'done' && item.result?.path) {
        item.details = data;
        await uploadSaveDetails(item);
      } else {
        item.details = data; // written when the upload ends
        toast('Details are saved when the upload ends');
      }
    },
  });
}
/* A file window of its own for "Choose file to resume": the same file (name, size, modified) continues from the server offset. */
function uploadResumePick(item) {
  const input = document.createElement('input');
  input.type = 'file';
  input.hidden = true;
  input.addEventListener('cancel', () => input.remove());
  input.onchange = () => {
    const f = input.files[0],
      s = item.file;
    input.remove();
    if (!f) return;
    if (f.name !== s.name || f.size !== s.size || f.lastModified !== s.lastModified) {
      item.error = `This is a different file. Choose ${s.name} (${fmtBytes(s.size)}, modified ${new Date(s.lastModified).toLocaleString([], { day: 'numeric', month: 'short', hour: '2-digit', minute: '2-digit' })}).`;
      return renderUploadQueue();
    }
    item.file = f;
    item.url = item.saved.url;
    item.state = 'queued';
    item.error = '';
    renderUploadQueue();
    pumpUploads();
  };
  document.body.append(input);
  input.click();
}
function uploadStartItem(item) {
  item.confirm = null;
  item.state = 'queued';
  item.detailsOk = !item.legacy && item.ub?.opts.details !== false;
  renderUploadQueue();
  pumpUploads();
}
function uploadCancel(item) {
  item.cancelled = true;
  item.xhr?.abort();
  if (item.url && !item.legacy) tusRequest('DELETE', item.url).catch(() => {});
  tusForget(item.file);
  item.reject(new Error('cancelled'));
  dropUpload(item);
}
function uploadAction(item, act, arg) {
  if (act === 'toggle') {
    if (item.state === 'paused') {
      item.paused = false;
      item.pausedBy = null;
      item.state = 'queued';
      item.error = '';
      item.resumeBase = item.sent || 0; // D4: row says "Resuming…" until a byte beyond this arrives
      pumpUploads();
    } else {
      item.paused = true;
      item.pausedBy = 'user';
      item.state = 'paused';
      item.xhr?.abort();
    }
  } else if (act === 'cancel') {
    if (item.sent >= UploadKit.CANCEL_CONFIRM_BYTES && item.url && !item.legacy) item.cancelAsk = true;
    else return uploadCancel(item);
  } else if (act === 'cancel-no') item.cancelAsk = false;
  else if (act === 'cancel-yes') return uploadCancel(item);
  else if (act === 'dismiss' || act === 'confirm-no') {
    item.reject(new Error('cancelled'));
    return dropUpload(item);
  } else if (act === 'retry') {
    dropUpload(item);
    return item.ub?.start(item.file);
  } else if (act === 'confirm-yes') return uploadStartItem(item);
  else if (act === 'confirm-alt') {
    const alt = item.ub?.opts.alternative?.();
    dropUpload(item);
    return alt?.start(item.file);
  } else if (act === 'confirm-hint' || act === 'hint') return largeFileHint(`“${item.file.name}” is ${fmtBytes(item.file.size)}.`);
  else if (act === 'details') return uploadDetails(item);
  else if (act === 'resume-pick') return uploadResumePick(item);
  else if (act === 'discard') {
    if (item.saved?.url) tusRequest('DELETE', item.saved.url).catch(() => {});
    tusForget(item.file);
    return dropUpload(item);
  } else if (act === 'next') return item.nextLinks[+arg]?.run();
  renderUploadQueue();
}
function updateUploadItem(item) {
  const now = performance.now(),
    last = item.samples[item.samples.length - 1];
  if (!last || now - last.t >= 500) {
    item.samples.push({ t: now, b: item.sent });
    if (item.samples.length > 40) item.samples.shift();
  }
  const li = document.querySelector(`#upq-list [data-upload="${item.id}"]`);
  if (li) UploadQueue.patch(li, item);
}
/* Keyed panel: a row is created once and then patched, so keyboard focus stays on the button that was used. */
const UploadLive = {
  queue: [],
  timer: null,
  say(text) {
    if (!text) return;
    this.queue.push(text);
    if (!this.timer) this.flush();
  },
  flush() {
    if (!this.queue.length) return (this.timer = null);
    $('#upload-live').textContent = this.queue.splice(0).join(' ');
    this.timer = setTimeout(() => this.flush(), 1500);
  },
};
const UploadQueue = {
  button(b) {
    const el = document.createElement('button');
    el.type = 'button';
    el.dataset.act = b.act;
    if (b.arg !== undefined) el.dataset.arg = b.arg;
    el.innerHTML = `${b.icon ? `<svg class="btn-ico" aria-hidden="true" focusable="false"><use href="#i-${b.icon}"></use></svg>` : ''}<span></span>`;
    return el;
  },
  create(item) {
    const li = document.createElement('li');
    li.className = 'upload-item';
    li.dataset.upload = item.id;
    li.innerHTML = `<div class="upload-item-head"><span class="upload-item-name"></span><span class="upload-item-state"><span class="upl-chip"></span><span class="upload-item-label"></span></span></div>
<div class="upload-item-bar" role="progressbar" aria-valuemin="0" aria-valuemax="100"><span></span></div>
<div class="upload-item-foot"><span class="upload-item-progress"></span><span class="actions"></span></div>
<p class="upload-item-msg" hidden></p><p class="upload-item-next" hidden></p>`;
    const name = li.querySelector('.upload-item-name');
    name.textContent = item.file.name;
    name.title = item.file.name;
    li.querySelector('.upload-item-bar').setAttribute('aria-label', `Upload of ${item.file.name}`);
    return li;
  },
  patch(li, item) {
    const v = UploadKit.view(item, performance.now()),
      set = (sel, text) => {
        const e = li.querySelector(sel);
        if (e.textContent !== text) e.textContent = text;
      };
    const wasState = li.dataset.state,
      wasAsk = li.dataset.ask;
    li.dataset.state = v.state;
    li.dataset.ask = item.cancelAsk ? '1' : '';
    set('.upl-chip', v.chip);
    li.querySelector('.upl-chip').hidden = !v.chip;
    set('.upload-item-label', v.label);
    const bar = li.querySelector('.upload-item-bar');
    bar.hidden = v.state === 'confirm' || v.state === 'blocked';
    bar.setAttribute('aria-valuenow', v.aria.now);
    bar.setAttribute('aria-valuetext', v.aria.text);
    const w = Math.min(100, (item.sent / (item.file.size || 1)) * 100).toFixed(1) + '%';
    if (bar.firstElementChild.style.width !== w) bar.firstElementChild.style.width = w;
    set('.upload-item-progress', v.progress);
    const msg = li.querySelector('.upload-item-msg');
    set('.upload-item-msg', v.msg);
    msg.hidden = !v.msg;
    msg.classList.toggle('bad', v.bad);
    const next = li.querySelector('.upload-item-next'),
      nextSig = v.next.map((n) => n.label).join('|');
    if (next.dataset.sig !== nextSig) {
      next.dataset.sig = nextSig;
      next.replaceChildren(
        ...v.next.map((n) => {
          const b = UploadQueue.button({ act: 'next', arg: n.i });
          b.lastElementChild.textContent = n.label;
          return b;
        }),
      );
    }
    next.hidden = !v.next.length;
    // buttons: rebuilt only when the set of actions changes, otherwise label and icon are patched in place
    const box = li.querySelector('.actions'),
      sig = v.buttons.map((b) => b.act).join(',');
    const focused = box.contains(document.activeElement) ? document.activeElement.dataset.act : null;
    if (box.dataset.sig !== sig) {
      box.dataset.sig = sig;
      box.replaceChildren(...v.buttons.map((b) => UploadQueue.button(b)));
    }
    v.buttons.forEach((b, i) => {
      const el = box.children[i],
        text = el.lastElementChild;
      if (text.textContent !== b.label) text.textContent = b.label;
      if (b.safe) el.dataset.safe = '1';
      else delete el.dataset.safe;
      const use = el.querySelector('use');
      if (use && b.icon && use.getAttribute('href') !== `#i-${b.icon}`) use.setAttribute('href', `#i-${b.icon}`);
    });
    if (focused && !box.contains(document.activeElement)) (box.querySelector(`[data-act="${focused}"]`) || box.querySelector('button'))?.focus();
    // a choice line that has just appeared takes the focus on its first (safe or main) button
    const askNow = v.state === 'confirm' || item.cancelAsk;
    if (askNow && (wasState !== v.state || wasAsk !== li.dataset.ask) && wasState !== undefined) box.querySelector('button')?.focus();
    return v;
  },
  sync() {
    const box = $('#upload-queue');
    if (!box) return;
    const list = $('#upq-list'),
      ids = new Set(Uploads.items.map((i) => String(i.id)));
    for (const li of [...list.children]) if (!ids.has(li.dataset.upload)) li.remove();
    for (const item of Uploads.items) {
      let li = list.querySelector(`[data-upload="${item.id}"]`);
      const fresh = !li;
      if (fresh) list.append((li = UploadQueue.create(item)));
      const prev = li.dataset.state,
        v = UploadQueue.patch(li, item);
      if (fresh && v.state === 'confirm') li.querySelector('.actions button')?.focus();
      UploadLive.say(UploadKit.announce(prev, item));
    }
    box.hidden = !Uploads.items.length;
    const states = Uploads.items.map(UploadKit.stateOf);
    box.querySelector('.upq-sum').textContent = UploadKit.summary(states);
    box.querySelector('.upq-clear').hidden = !states.some((s) => s === 'finished' || s === 'blocked');
  },
};
const renderUploadQueue = () => UploadQueue.sync();
$('#upload-queue').addEventListener('click', (e) => {
  const clear = e.target.closest('.upq-clear'),
    min = e.target.closest('.upq-min');
  if (clear) {
    for (const i of Uploads.items.filter((x) => x.state === 'done' || x.state === 'blocked')) dropUpload(i);
    return;
  }
  if (min) {
    const list = $('#upq-list'),
      hide = !list.hidden;
    list.hidden = hide;
    min.setAttribute('aria-expanded', String(!hide));
    min.querySelector('.sr-only').textContent = hide ? 'Show uploads' : 'Hide uploads';
    return;
  }
  const button = e.target.closest('button[data-act]'),
    row = e.target.closest('[data-upload]');
  const item = row && Uploads.items.find((i) => i.id === +row.dataset.upload);
  if (button && item) uploadAction(item, button.dataset.act, button.dataset.arg);
});
$('#upload-queue').addEventListener('keydown', (e) => {
  // Escape on a choice line picks the safe answer
  if (e.key !== 'Escape') return;
  const safe = e.target.closest('[data-upload]')?.querySelector('[data-safe]');
  if (safe) {
    e.preventDefault();
    safe.click();
  }
});
window.addEventListener('beforeunload', (e) => {
  if (Uploads.items.some((i) => ['uploading', 'retrying', 'queued'].includes(i.state))) e.preventDefault();
});
/* After a reload: uploads the server still holds (HEAD) are listed as Interrupted; one file pick resumes them. */
async function uploadsRestore() {
  if (!(await tusAvailable())) return;
  const keys = [];
  try {
    for (let i = 0; i < localStorage.length; i++) if (localStorage.key(i)?.startsWith('si.tusmeta.')) keys.push(localStorage.key(i));
  } catch {
    return;
  }
  let shown = 0;
  for (const k of keys.slice(0, 20)) {
    let rec = null;
    try {
      rec = JSON.parse(localStorage.getItem(k));
    } catch {
      /* damaged record */
    }
    if (!rec?.url || !rec.name) {
      tusSaved(k, null);
      continue;
    }
    if (Uploads.items.some((i) => UploadKit.savedKey(i.file) === UploadKit.savedKey(rec))) continue;
    try {
      const r = await tusRequest('HEAD', rec.url);
      if (r.status === 404 || r.status === 410) {
        tusForget(rec);
        continue;
      }
      if (r.status !== 200) continue;
      const offset = +r.header('Upload-Offset'),
        length = +r.header('Upload-Length') || rec.size;
      if (!(offset < length)) continue;
      const item = uploadEnqueue({ name: rec.name, size: rec.size, lastModified: rec.lastModified }, {
        state: 'interrupted', target: rec.target, place: rec.place, meta: { title: rec.title },
        saved: { url: rec.url, expires: new Date(r.header('Upload-Expires') || NaN).getTime() || null }, // an HTTP-date header
      });
      item.sent = item.offset = offset;
      shown++;
    } catch {
      /* offline: try again after the next reload */
    }
  }
  if (shown) {
    renderUploadQueue();
    UploadLive.say(`${shown} interrupted upload${shown === 1 ? '' : 's'} can be resumed`);
  }
}
/* Advice for large files: the enabled upload servers, the server folders, File sources. */
async function largeFileHint(lead = '') {
  const box = $('#upload-hint'),
    opener = document.activeElement;
  const labels = { sftp: 'SFTP', ftp: 'FTPS', smb: 'SMB', nfs: 'NFS' };
  const render = (servers) => {
    const on = Object.entries(servers?.servers || {}).filter(([, s]) => s.enabled && s.endpoint?.url);
    box.innerHTML = `<div class="upl-hint-head"><h3 id="upl-hint-title" tabindex="-1">Faster ways to copy large files</h3><button type="button" class="icon" aria-label="Close the hint">×</button></div>
${lead ? `<p><b>${esc(lead)}</b></p>` : ''}
${
  servers
    ? `<h4>Upload servers</h4>${
        on.length
          ? `<ul>${on.map(([p, s]) => `<li>${esc(p === 'ftp' ? (s.endpoint.url.split(':')[0] || 'ftps').toUpperCase() : labels[p] || p)} <code>${esc(s.endpoint.url)}</code> <button type="button" class="upl-copy" data-copy="${esc(s.endpoint.url)}">Copy</button></li>`).join('')}</ul><p>Files go to the inbox and appear in Picture quality (and TS Analyzer when they are MPEG-TS) once picked up.</p>`
          : '<p>An administrator can enable SFTP, FTPS or SMB upload in Admin › Upload servers.</p>'
      }`
    : ''
}
<h4>Copy to the server folders</h4><p>${pqRootHint()}</p>
<h4>Pull from another server</h4><p>Admin › File sources copies from SFTP, FTP or SMB and resumes after a drop.</p>`;
  };
  render(null);
  box.hidden = false;
  const close = () => {
    box.hidden = true;
    if (opener && document.contains(opener)) opener.focus();
  };
  box.onclick = (e) => {
    if (e.target.closest('.icon')) return close();
    const c = e.target.closest('[data-copy]');
    if (c) navigator.clipboard?.writeText(c.dataset.copy).then(() => (c.textContent = 'Copied'), () => {});
  };
  box.onkeydown = (e) => e.key === 'Escape' && close();
  $('#upl-hint-title').focus();
  try {
    render(await api('/api/upload-servers'));
    if (!box.hidden) $('#upl-hint-title').focus();
  } catch {
    /* old server or no access: the folders and File sources text stays */
  }
}
const pqShowCopyHint = (lead = '') => largeFileHint(lead);
/* UploadButton:start */
async function uploadHead(file) {
  try {
    return new Uint8Array(await file.slice(0, 2048).arrayBuffer());
  } catch {
    return null; // cannot read: the server decides
  }
}
/* A drop target. Only drags that carry files react; the window-level guard below keeps a stray drop from leaving the app. */
const uploadHasFiles = (e) => [...(e.dataTransfer?.types || [])].includes('Files');
function uploadDropZone(el, { onFiles, overlay = null }) {
  el.setAttribute('data-upl-zone', '');
  let depth = 0;
  const mark = (on) => {
    el.classList.toggle('is-over', on);
    if (overlay) overlay.hidden = !on;
  };
  el.addEventListener('dragenter', (e) => {
    if (!uploadHasFiles(e)) return;
    e.preventDefault();
    depth++;
    mark(true);
  });
  el.addEventListener('dragover', (e) => {
    if (!uploadHasFiles(e)) return;
    e.preventDefault();
    e.dataTransfer.dropEffect = 'copy';
  });
  el.addEventListener('dragleave', (e) => {
    if (!uploadHasFiles(e)) return;
    depth = Math.max(0, depth - 1);
    if (!depth) mark(false);
  });
  el.addEventListener('drop', (e) => {
    if (!uploadHasFiles(e)) return;
    e.preventDefault();
    depth = 0;
    mark(false);
    const files = [...e.dataTransfer.files];
    if (files.length) onFiles(files);
  });
}
for (const type of ['dragover', 'drop'])
  window.addEventListener(type, (e) => {
    if (!uploadHasFiles(e) || e.target.closest?.('[data-upl-zone]')) return;
    e.preventDefault();
    if (type === 'drop') toast('Drop the file on an upload area');
  });
/* One pattern for every file control: a real button opens the file window at once, files start on selection.
   opts: {place, target, expect: 'ts'|'video'|'spreadsheet', multiple, accept, drop, overlay, dropText, meta(file), role,
   extended, details, next(result, item) -> [{label, run}], refresh(), onFiles(files), alternative() -> UploadButton} */
function UploadButton(button, input, opts) {
  const o = { multiple: true, details: true, ...opts };
  input.multiple = !!o.multiple;
  if (o.accept) input.accept = o.accept;
  const api = {
    button, input, opts: o, place: o.place,
    open() {
      input.value = '';
      input.click();
    },
    rules(tus) {
      return {
        place: o.place, expect: o.expect, alternative: !!o.alternative,
        maxBytes: tus ? Uploads.targets[o.target] || Uploads.maxSize || 0 : 0,
        contentCheck: !!tus && Uploads.contentCheck,
      };
    },
    start(file) {
      return uploadEnqueue(file, {
        meta: o.meta ? o.meta(file) : { title: mediaStem(file.name) },
        target: o.target, place: o.place, ub: api, legacy: Uploads.tus === false, detailsOk: o.details,
      });
    },
    async add(files) {
      files = [...files];
      if (!files.length) return;
      if (!o.multiple && files.length > 1) {
        toast('Only the first file is used');
        files = files.slice(0, 1);
      }
      if (o.onFiles) return o.onFiles(files, api);
      const tus = await tusAvailable();
      if (!tus && o.target !== 'uploads') return largeFileHint('This server does not accept uploads from the browser.');
      for (const file of files) {
        const v = UploadKit.check(file, await uploadHead(file), api.rules(tus)),
          base = { target: o.target, place: o.place, ub: api, legacy: !tus, meta: o.meta ? o.meta(file) : { title: mediaStem(file.name) } };
        if (v.block) uploadEnqueue(file, { ...base, state: 'blocked', error: v.block, large: v.large });
        else if (v.confirm) uploadEnqueue(file, { ...base, state: 'confirm', confirm: v.confirm });
        else api.start(file);
      }
    },
    next: (item) => (o.next ? o.next(item.result, item) : []),
    refresh: () => o.refresh?.(),
    setEnabled(on, reason = '') {
      button.disabled = !on;
      button.title = on ? '' : reason;
    },
  };
  button.addEventListener('click', () => api.open());
  input.addEventListener('change', () => {
    const files = [...input.files];
    input.value = '';
    api.add(files);
  });
  if (o.drop) {
    let overlay = null;
    if (o.overlay) {
      overlay = document.createElement('div');
      overlay.className = 'upl-overlay';
      overlay.hidden = true;
      overlay.textContent = o.dropText || 'Drop to upload';
      o.drop.append(overlay);
    }
    uploadDropZone(o.drop, { onFiles: (files) => api.add(files), overlay });
  }
  if (o.target) UploadButton.byTarget[o.target] = api;
  return api;
}
UploadButton.byTarget = {};
/* UploadButton:end */
/* TS Analyzer: Upload capture */
const TsUpload = UploadButton($('#ts-upload-btn'), $('#upload-file'), {
  place: 'TS Analyzer', target: 'uploads', expect: 'ts', drop: $('#analysis'), overlay: true, dropText: 'Drop to upload and analyze',
  alternative: () => PQ.uploadMasters,
  refresh: async () => {
    await loadAnalyses();
    await loadFiles();
  },
  next: (result) => {
    const id = result?.analysis_id,
      path = result?.path;
    if (id)
      return [{ label: `Open analysis #${id}`, run: () => { show('analysis'); openReport(+id); } }];
    return [{
      label: 'Show in TS Analyzer',
      run: () => {
        show('analysis');
        const sel = $('#analyze-file');
        if (path && [...sel.options].some((x) => x.value === path)) sel.value = path;
      },
    }];
  },
});
/* Help lines that name the server's limits (known after OPTIONS /v1/uploads). */
async function uploadHelp() {
  if (!(await tusAvailable())) return;
  const ts = Uploads.targets.uploads || Uploads.maxSize,
    pq = Uploads.targets['pq-references'] || Uploads.maxSize;
  if (ts) $('#ts-upload-help').textContent = `MPEG-TS files up to ${UploadKit.limit(ts)} each; analysis starts when the upload ends. You can also drop files here.`;
  if (pq) $('#pq-upload-help').textContent = `Any video file (MXF, MOV, MP4, MKV, TS, raw H.264, HEVC, VVC…) up to ${UploadKit.limit(pq)} each.`;
}

/* ------------------------------------------------------------ video inspector */
const GOP_START = new Set(['IDR', 'I', 'I(closed)', 'CRA', 'BLA']);
/* ------------------------------------------------------------ shared frame viewer (cycle 21) */
/* PlayGate:start */
// When may <video> playback start or resume? A pure function of the elements' state, so it can be tested
// without a browser (tests/cycle21/test_playgate.py). It is asked again on canplay, canplaythrough, progress,
// loadeddata and every animation frame while playback waits: `canplay` alone is not enough, because it may
// have fired before the handler existed (first-play freeze of 0.15).
const PlayGate = {
  AHEAD_S: 0.75,
  WATCHDOG_MS: 3000,
  create() {
    return {readySince: null};
  },
  // sides: [{readyState, seeking, bufferedAhead (s), remaining (s)}]; now: ms
  decide(gate, sides, now) {
    if (!sides.length) return {play: false, reason: 'no source', have: 0, need: this.AHEAD_S};
    const need = Math.min(this.AHEAD_S, ...sides.map((s) => Math.max(0, (s.remaining ?? Infinity) - 0.05)));
    const have = Math.min(...sides.map((s) => s.bufferedAhead || 0));
    if (sides.some((s) => s.seeking || s.readyState < 3)) {
      gate.readySince = null;
      return {play: false, reason: 'loading', have, need};
    }
    if (gate.readySince == null) gate.readySince = now;
    if (sides.every((s) => s.readyState >= 4 || (s.bufferedAhead || 0) >= Math.min(this.AHEAD_S, Math.max(0, (s.remaining ?? Infinity) - 0.05))))
      return {play: true, reason: 'buffered', have, need};
    if (now - gate.readySince >= this.WATCHDOG_MS) return {play: true, reason: 'watchdog', have, need};
    return {play: false, reason: 'buffering', have, need};
  },
};
/* PlayGate:end */

// Draws two pictures (ImageBitmap, canvas or <video>) in modes a, b, sbs, split, overlay, diff, butterfly with
// zoom, split position, opacity and difference gain. Elements are found by class inside `root`
// (canvas.frame-canvas, .stage-wrap, .stage-msg, .fbadge[data-side]), so several stages can coexist.
class FrameStage {
  constructor(root, {onSplit, redraw} = {}) {
    this.root = root;
    this.canvas = root.querySelector('canvas.frame-canvas');
    this.ctx = this.canvas.getContext('2d', {willReadFrequently: true});
    this.wrap = root.querySelector('.stage-wrap');
    this.msg = root.querySelector('.stage-msg');
    this.mode = 'split';
    this.split = 0.5;
    this.opacity = 0.5;
    this.gain = 4;
    this.zoom = 'fit';
    this.onSplit = onSplit;
    this.redraw = redraw;
    let dragging = false;
    const setSplit = (ev) => {
      if (!['split', 'butterfly'].includes(this.mode)) return;
      const r = this.canvas.getBoundingClientRect();
      this.split = Math.max(0, Math.min(1, (ev.clientX - r.left) / r.width));
      this.onSplit?.(this.split);
      this.redraw?.();
    };
    this.canvas.addEventListener('pointerdown', (ev) => {
      dragging = true;
      this.canvas.setPointerCapture(ev.pointerId);
      setSplit(ev);
    });
    this.canvas.addEventListener('pointermove', (ev) => dragging && setSplit(ev));
    this.canvas.addEventListener('pointerup', () => (dragging = false));
  }
  message(text, busy = false) {
    if (!this.msg) return;
    this.msg.textContent = text || '';
    this.msg.style.display = text ? 'block' : 'none';
    this.msg.classList.toggle('busy', !!text && busy); // centred and larger: visible on a tall empty stage
  }
  badge(side) {
    return this.root.querySelector(`.fbadge[data-side="${side}"]`);
  }
  static dims(img) {
    return img ? [img.videoWidth || img.width, img.videoHeight || img.height] : [0, 0];
  }
  setMode(mode) {
    this.mode = mode;
    this.canvas.style.cursor = ['split', 'butterfly'].includes(mode) ? 'ew-resize' : 'default';
  }
  // The output picture B is drawn scaled to A's size; returns false when there is nothing to draw.
  draw(a, b) {
    const c = this.canvas,
      x = this.ctx;
    const [aw, ah] = FrameStage.dims(a),
      [bw, bh] = FrameStage.dims(b);
    const W = aw || bw,
      H = ah || bh;
    if (!W || !H) {
      c.width = c.height = 0;
      return false;
    }
    const mode = !b && this.mode !== 'a' ? 'a' : !a && this.mode !== 'b' ? 'b' : this.mode;
    const cw = mode === 'sbs' ? W * 2 : W;
    if (c.width !== cw || c.height !== H) {
      c.width = cw;
      c.height = H;
    }
    x.save();
    x.globalCompositeOperation = 'source-over';
    x.globalAlpha = 1;
    x.fillStyle = '#000';
    x.fillRect(0, 0, cw, H);
    const drawB = (sx, sy, sw, sh, dx, dy, dw, dh) =>
      x.drawImage(b, (sx * bw) / W, (sy * bh) / H, (sw * bw) / W, (sh * bh) / H, dx, dy, dw, dh);
    if (mode === 'a') x.drawImage(a, 0, 0, W, H);
    else if (mode === 'b') drawB(0, 0, W, H, 0, 0, W, H);
    else if (mode === 'sbs') {
      x.drawImage(a, 0, 0, W, H);
      drawB(0, 0, W, H, W, 0, W, H);
    } else if (mode === 'split') {
      const s = Math.round(W * this.split);
      x.drawImage(a, 0, 0, W, H);
      if (s < W) drawB(s, 0, W - s, H, s, 0, W - s, H);
      this.divider(s, H);
    } else if (mode === 'overlay') {
      x.drawImage(a, 0, 0, W, H);
      x.globalAlpha = this.opacity;
      drawB(0, 0, W, H, 0, 0, W, H);
    } else if (mode === 'diff') {
      x.drawImage(a, 0, 0, W, H);
      x.globalCompositeOperation = 'difference';
      drawB(0, 0, W, H, 0, 0, W, H);
      x.globalCompositeOperation = 'source-over';
      if (this.gain > 1) {
        const d = x.getImageData(0, 0, W, H),
          p = d.data,
          g = this.gain;
        for (let i = 0; i < p.length; i += 4) {
          p[i] = p[i] * g;
          p[i + 1] = p[i + 1] * g;
          p[i + 2] = p[i + 2] * g;
        }
        x.putImageData(d, 0, 0);
      }
    } else if (mode === 'butterfly') {
      const half = Math.floor(W / 2),
        sx = Math.max(0, Math.min(Math.round(W * this.split - half / 2), W - half));
      x.drawImage(a, sx, 0, half, H, 0, 0, half, H);
      x.save();
      x.translate(W, 0);
      x.scale(-1, 1);
      drawB(sx, 0, half, H, 0, 0, W - half, H);
      x.restore();
      this.divider(half, H);
    }
    x.restore();
    this.fit();
    return true;
  }
  divider(xpos, H) {
    const x = this.ctx;
    x.save();
    x.globalAlpha = 0.85;
    x.fillStyle = '#20a98a';
    x.fillRect(xpos, 0, 1, H);
    x.restore();
  }
  fit() {
    const c = this.canvas,
      wrap = this.wrap;
    if (!c.width) return;
    const scale =
      this.zoom === 'fit'
        ? Math.min((wrap.clientWidth - 4) / c.width, (wrap.clientHeight - 4) / c.height)
        : +this.zoom;
    c.style.width = Math.round(c.width * scale) + 'px';
    c.style.height = Math.round(c.height * scale) + 'px';
    c.classList.toggle('pixelated', scale >= 2);
    wrap.classList.toggle('zoomed', this.zoom !== 'fit');
  }
}

// Decoded pictures from /api/media/frame with an LRU bitmap cache (80 pictures / 96 MiB), request
// de-duplication and abortable prefetch. A spec is {path, stream, version, n | t, field, fmt, deint, single}.
const FrameSource = {
  cache: new Map(),
  pending: new Map(),
  LIMIT: 80,
  BYTES: 96 * 1024 * 1024,
  inUse: () => [],
  key(spec) {
    return `${spec.path}|${spec.stream}|${spec.n != null ? spec.n : 't' + spec.t}|${spec.field ?? ''}|${spec.fmt}|${spec.deint}`;
  },
  url(spec) {
    const where = spec.n != null ? `n=${spec.n}` : `t=${spec.t}`;
    return (
      `/api/media/frame?path=${encodeURIComponent(spec.path)}&stream=${spec.stream}&${where}&fmt=${spec.fmt}` +
      `&index=${spec.version || 4}&${spec.deint}${spec.field != null ? '&field=' + spec.field : ''}${spec.single ? '&win=1' : ''}`
    );
  },
  peek(spec) {
    const key = this.key(spec);
    if (!this.cache.has(key)) return null;
    const value = this.cache.get(key);
    this.cache.delete(key);
    this.cache.set(key, value);
    return value;
  },
  async fetch(spec, signal = null) {
    const hit = this.peek(spec);
    if (hit) return hit;
    const key = this.key(spec);
    if (!this.pending.has(key)) {
      const request = (async () => {
        const r = await fetch(this.url(spec), signal ? {signal} : {});
        if (!r.ok) throw new Error((await r.json().catch(() => ({}))).error || r.statusText);
        const info = JSON.parse(r.headers.get('X-Frame-Info') || '{}');
        info.format = spec.fmt === 'png' ? 'lossless' : 'JPEG';
        const value = {bitmap: await createImageBitmap(await r.blob()), info};
        this.store(key, value);
        return value;
      })();
      this.pending.set(key, request);
      request.catch(() => {}).finally(() => this.pending.get(key) === request && this.pending.delete(key));
    }
    try {
      return await this.pending.get(key);
    } catch (error) {
      // A prefetch that was aborted must not fail a request that still wants the picture.
      if (error.name === 'AbortError' && !signal) return this.fetch(spec);
      throw error;
    }
  },
  store(key, value) {
    this.cache.set(key, value);
    const keep = new Set(this.inUse());
    let bytes = [...this.cache.values()].reduce((t, f) => t + f.bitmap.width * f.bitmap.height * 4, 0);
    for (const [cachedKey, frame] of this.cache) {
      if (this.cache.size <= this.LIMIT && bytes <= this.BYTES) break;
      if (frame === value || keep.has(frame.bitmap)) continue;
      bytes -= frame.bitmap.width * frame.bitmap.height * 4;
      frame.bitmap.close?.();
      this.cache.delete(cachedKey);
    }
  },
  clear() {
    this.cache.clear();
  },
};

const Insp = {
  src: { a: null, b: null },
  n: 0,
  offsets: { a: 0, b: 0 },
  offsetMap: null, // {target: 'a'|'b', runs: [[b_from, b_to, b_minus_a], ...]} from auto-align v2
  token: 0,
  images: { a: null, b: null },
  info: { a: null, b: null },
  playing: false,
  playKind: null,
  proxies: { a: null, b: null },
  prefetchState: {},
  lastGo: 0,
  stage: new FrameStage($('#inspector .stage-box'), {
    onSplit: (value) => ($('#split').value = Math.round(value * 100)),
    redraw: () => Insp.render(),
  }),
  get canvas() { return this.stage.canvas; },
  get ctx() { return this.stage.ctx; },
  get cache() { return FrameSource.cache; },
  get mode() { return this.stage.mode; },
  set mode(value) { this.stage.setMode(value); },
  get split() { return this.stage.split; },
  set split(value) { this.stage.split = value; },
  get opacity() { return this.stage.opacity; },
  set opacity(value) { this.stage.opacity = value; },
  get gain() { return this.stage.gain; },
  set gain(value) { this.stage.gain = value; },
  get zoom() { return this.stage.zoom; },
  set zoom(value) { this.stage.zoom = value; },

  async open(side, path, n = null) {
    show('inspector');
    const box = $(`.source[data-side="${side}"]`);
    box.querySelector('.src-file').value = path;
    await this.loadSource(side, path);
    if (n != null) this.go(n);
  },
  async openAtScte(path, event) {
    await this.open('a', path);
    const idx = this.src.a?.index;
    if (!idx) return;
    const target =
      event.detail?.splice_time?.pts_time ?? event.video_pts_at_arrival;
    if (target == null) return;
    let best = 0,
      bestD = Infinity;
    const M = 2 ** 33;
    idx.pts.forEach((p, i) => {
      let d = Math.abs((((p - target) % M) + M) % M);
      d = Math.min(d, M - d);
      if (d < bestD) {
        bestD = d;
        best = i;
      }
    });
    this.go(best);
    toast(
      `Frame ${best} — ${event.detail?.splice_time?.pts_time != null ? 'splice point PTS' : 'SCTE-35 arrival (splice_immediate)'}`,
    );
  },
  async loadSource(side, path) {
    const box = $(`.source[data-side="${side}"]`),
      streamSel = box.querySelector('.src-stream');
    this.stop();
    this.src[side] = null;
    this.images[side] = null;
    this.proxies[side] = null;
    this.offsetMap = null;
    if (!path) {
      streamSel.innerHTML = '';
      box.querySelector('.src-meta').textContent = '';
      this.renderRecordings();
      this.render();
      return;
    }
    try {
      this.message('Probing…');
      const info = await api(
        '/api/media/info?path=' + encodeURIComponent(path),
      );
      const videos = info.streams.filter((s) => s.type === 'video');
      if (!videos.length) throw new Error('No video stream in this file');
      streamSel.innerHTML = videos
        .map(
          (s) =>
            `<option value="${s.index}">PID ${s.pid} (${hex(s.pid)}) · ${esc(s.codec)} ${s.width}×${s.height} ${s.fps ? s.fps.toFixed(2) : ''} ${s.field_order && s.field_order !== 'progressive' ? 'i' : 'p'}${s.program != null ? ' · prog ' + s.program : ''}</option>`,
        )
        .join('');
      await this.loadStream(side, path, +streamSel.value);
    } catch (e) {
      this.message(e.message);
      toast(e.message);
    }
  },
  // Sides whose frame index is being fetched: the first opening of a file (or after a cache-key change or a cache
  // clean) reads the whole file, about 10 s per 100 MiB; the stage says so instead of staying blank.
  loading: {},
  loadingText() {
    const now = Date.now();
    const parts = Object.entries(this.loading)
      .filter(([, at]) => at)
      .map(([side, at]) => `${side.toUpperCase()} ${Math.round((now - at) / 1000)} s`);
    return parts.length
      ? `Indexing frames (${parts.join(', ')})… The first opening of a file reads it completely; later openings are instant.`
      : '';
  },
  async loadStream(side, path, stream) {
    this.loading[side] = Date.now();
    const tick = () => this.message(this.loadingText(), true);
    tick();
    clearInterval(this.loadingTimer);
    this.loadingTimer = setInterval(tick, 1000);
    let index;
    try {
      index = await api(
        `/api/media/index?path=${encodeURIComponent(path)}&stream=${stream}`,
      );
    } finally {
      this.loading[side] = null;
      if (!this.loadingText()) clearInterval(this.loadingTimer);
      this.message(this.loadingText(), true);
    }
    this.src[side] = {
      path,
      stream,
      index,
      gops: index.types
        ? index.types
            .map((t, i) => (GOP_START.has(t) ? i : -1))
            .filter((i) => i >= 0)
        : index.key,
    };
    const s = index.stream;
    this.describeSource(side);
    for (const key of reportVideoMetadata.keys())
      if (key.endsWith('|' + path)) reportVideoMetadata.delete(key);
    if (
      s.field_order &&
      !['progressive', 'unknown'].includes(s.field_order) &&
      side === 'a' &&
      $('#deint').value === 'off'
    )
      $('#deint').value = 'auto';
    const master = this.src.a || this.src.b;
    this.updateRange();
    const firstKey = index.key?.[0] ?? 0;
    // Captures that start mid-GOP have no references for the first pictures; open on the first keyframe.
    if (this.n === 0 && side === this.masterSide() && firstKey > 0) {
      toast(
        `Capture starts mid-GOP: frames 0–${firstKey - 1} precede the first keyframe and cannot be fully decoded. Opening frame ${firstKey}.`,
      );
      return this.go(firstKey);
    }
    this.go(Math.min(this.n, this.timelineMax()));
    this.ensureProxies().catch(error => toast(error.message));
    CachePin.refresh();
  },
  message(text, busy = false) {
    this.stage.message(text, busy);
  },
  deintParams() {
    return `deint=${$('#deint').value}&parity=${$('#parity').value}`;
  },
  master() {
    return this.src.a || this.src.b;
  },
  masterSide() {
    return this.src.a ? 'a' : 'b';
  },
  frameFor(side, at = this.n) {
    const s = this.src[side];
    if (!s) return null;
    const n = this.offsetMap?.target === side ? this.mappedFrame(side, at) : at + this.offsets[side];
    return n >= 0 && n < s.index.count ? n : null;
  },
  // Follow the per-frame map of auto-align v2: the target side's picture comes from the other side's picture
  // and the offset (B minus A) of the run that contains it; outside every run the nearest run's offset applies.
  mapOffsetAt(bFrame, aFrame) {
    const runs = this.offsetMap.runs;
    let best = runs[0], distance = Infinity;
    for (const run of runs) {
      const [from, to, off] = run;
      const lo = aFrame == null ? from : from - off, hi = aFrame == null ? to : to - off;
      const at = aFrame == null ? bFrame : aFrame;
      const d = at < lo ? lo - at : at > hi ? at - hi : 0;
      if (d < distance) [best, distance] = [run, d];
      if (!d) break;
    }
    return best[2];
  },
  mappedFrame(side, at) {
    if (side === 'b') {
      const a = at + this.offsets.a;
      return a + this.mapOffsetAt(null, a);
    }
    const b = at + this.offsets.b;
    return b - this.mapOffsetAt(b, null);
  },
  timelineMax() {
    const ends = ['a', 'b']
      .filter((s) => this.src[s])
      .map((s) => this.src[s].index.count - 1 - this.offsets[s]);
    return Math.max(0, ...ends);
  },
  updateRange() {
    const max = this.timelineMax();
    $('#scrub').max = max;
    $('#frame-n').max = max;
  },
  setOffset(side, value) {
    this.offsetMap = null;
    this.offsets[side] = Math.round(+value || 0);
    $(`#${side}-offset`).value = this.offsets[side];
    this.updateRange();
    this.stop();
    this.go(Math.min(this.n, this.timelineMax()));
  },

  spec(side, n, fmt = 'jpg') {
    const s = this.src[side];
    return {path: s.path, stream: s.stream, version: s.index.version, n, fmt, deint: this.deintParams()};
  },
  async fetchFrame(side, n, fmt = 'jpg') {
    return FrameSource.fetch(this.spec(side, n, fmt));
  },
  // Pictures are fetched as JPEG while moving; once the view settles (350 ms), or in Difference mode, or at
  // 200 % zoom and more, the visible pictures are swapped for lossless PNG (single-picture decode, win=1).
  wantsLosslessNow() {
    return this.mode === 'diff' || (this.zoom !== 'fit' && +this.zoom >= 2);
  },
  scheduleLossless() {
    clearTimeout(this.losslessTimer);
    this.losslessAbort?.abort();
    if (!$('#lossless')?.checked || this.playing) return;
    const token = this.token;
    this.losslessTimer = setTimeout(async () => {
      const controller = (this.losslessAbort = new AbortController());
      const results = await Promise.all(['a', 'b'].map(async (side) => {
        const n = this.frameFor(side);
        if (!this.src[side] || n == null || this.info[side]?.format === 'lossless') return null;
        try {
          return {side, frame: await FrameSource.fetch({...this.spec(side, n, 'png'), single: true}, controller.signal)};
        } catch {
          return null;
        }
      }));
      if (token !== this.token || controller.signal.aborted || this.playing) return;
      let changed = false;
      for (const result of results)
        if (result) {
          this.images[result.side] = result.frame.bitmap;
          this.info[result.side] = result.frame.info;
          changed = true;
        }
      if (changed) {
        this.render();
        this.renderInfo();
      }
    }, this.wantsLosslessNow() ? 0 : 350);
  },
  // Keep up to 4 requests per side in flight for the next 8 pictures in the direction of travel; a change of
  // direction or a jump aborts them.
  prefetch(current, direction) {
    for (const side of ['a', 'b']) {
      if (!this.src[side]) continue;
      const state = (this.prefetchState[side] ||= {controller: null, direction: 0, anchor: current});
      if (state.controller && (state.direction !== direction || Math.abs(current - state.anchor) > 8)) {
        state.controller.abort();
        state.controller = null;
      }
      if (!state.controller) state.controller = new AbortController();
      state.direction = direction;
      state.anchor = current;
      const signal = state.controller.signal;
      const queue = [];
      for (let k = 1; k <= 8; k++) {
        const n = this.frameFor(side, current + direction * k);
        if (n != null && !FrameSource.peek(this.spec(side, n))) queue.push(n);
      }
      state.active ||= 0;
      const next = () => {
        while (state.active < 4 && queue.length && !signal.aborted) {
          const n = queue.shift();
          state.active++;
          FrameSource.fetch(this.spec(side, n), signal)
            .catch(() => {})
            .finally(() => {
              state.active--;
              next();
            });
        }
      };
      next();
    }
  },
  async go(n) {
    const m = this.master();
    if (!m) return;
    const previous = this.n;
    this.n = Math.max(0, Math.min(n, this.timelineMax()));
    const direction = this.n < previous ? -1 : 1;
    this.renderGopMaps();
    $('#frame-n').value = this.n;
    $('#scrub').value = this.n;
    this.showTime();
    const token = ++this.token;
    clearTimeout(this.losslessTimer);
    this.losslessAbort?.abort();
    const lossless = $('#lossless')?.checked && !this.playing;
    const tasks = ['a', 'b'].map(async (side) => {
      const fn = this.frameFor(side);
      if (!this.src[side]) return {side, bitmap: null, info: null};
      if (fn == null) return {side, bitmap: null, info: {error: 'out of range'}};
      try {
        // A lossless picture already fetched for this frame is shown directly.
        const f = (lossless && FrameSource.peek(this.spec(side, fn, 'png'))) || (await this.fetchFrame(side, fn));
        return {side, bitmap: f.bitmap, info: f.info};
      } catch (e) {
        return {side, bitmap: null, info: {n: fn, error: e.message}};
      }
    });
    const slow = setTimeout(() => token === this.token && this.message('Decoding…'), 150);
    const pair = await Promise.all(tasks);
    clearTimeout(slow);
    if (token !== this.token) return;
    for (const frame of pair) {
      this.images[frame.side] = frame.bitmap;
      this.info[frame.side] = frame.info;
    }
    this.message('');
    this.render();
    this.renderInfo();
    this.prefetch(this.n, direction);
    this.scheduleLossless();
  },
  gopOf(side, f) {
    const g = this.src[side].gops,
      count = this.src[side].index.count;
    let lo = 0,
      hi = g.length - 1,
      k = -1;
    while (lo <= hi) {
      const mid = (lo + hi) >> 1;
      if (g[mid] <= f) {
        k = mid;
        lo = mid + 1;
      } else hi = mid - 1;
    }
    const start = k >= 0 ? g[k] : 0,
      end = (k + 1 < g.length ? g[k + 1] : count) - 1;
    return { k, total: g.length, start, end };
  },
  renderGopMaps() {
    for (const side of ['a', 'b']) {
      const box = $(`.gop-map[data-side="${side}"]`),
        s = this.src[side];
      if (!s) {
        box.innerHTML = '';
        continue;
      }
      const f = Math.max(
        0,
        Math.min(this.n + this.offsets[side], s.index.count - 1),
      );
      const out = this.n + this.offsets[side] !== f;
      const { k, total, start, end } = this.gopOf(side, f);
      const access = s.index.access?.[start];
      const gopStatus = ['IDR', 'BLA', 'I(closed)'].includes(access)
        ? 'closed entry'
        : s.index.gop_closed?.[start] === false
          ? 'open'
          : access === 'CRA'
            ? 'CRA; open leading pictures allowed'
            : 'not established (I-picture is not an IDR)';
      const MAX = 400,
        from = end - start + 1 > MAX ? Math.max(start, f - MAX / 2) : start,
        to = Math.min(end, from + MAX - 1);
      const types = (s.index.types || []).map((type, i) =>
          ['IDR', 'CRA', 'BLA', 'I(closed)'].includes(s.index.access?.[i])
            ? s.index.access[i]
            : type,
        ),
        sizes = s.index.size,
        lead = new Set(s.index.leading || []);
      let maxSize = 1;
      for (let i = from; i <= to; i++) maxSize = Math.max(maxSize, sizes[i]);
      const label = (t) =>
        t === 'IDR'
          ? 'IDR'
          : t === 'I(closed)'
            ? 'I'
            : (t || '?').replace('P/B', 'PB');
      const cls = (t) =>
        t === 'IDR'
          ? 't-IDR'
          : ['I', 'I(closed)', 'CRA', 'BLA'].includes(t)
            ? 't-I'
            : t === 'P'
              ? 't-P'
              : t === 'B'
                ? 't-B'
                : 't-x';
      const counts = {};
      let cells = '',
        pattern = '';
      for (let i = from; i <= to; i++) {
        const t = types[i] || (s.index.key.includes(i) ? 'I' : '?');
        counts[label(t)] = (counts[label(t)] || 0) + 1;
        pattern += t === 'IDR' ? '[IDR]' : label(t)[0];
        cells += `<div class="gop-cell ${cls(t)} ${i === f && !out ? 'cur' : ''} ${lead.has(i) ? 'lead' : ''}" data-f="${i}" title="frame ${i} · ${esc(t)}${t === 'I(closed)' ? ' (closed GOP)' : ''} · ${fmtBytes(sizes[i])} · ${fmtSec(s.index.t[i])}${lead.has(i) ? ' · not decodable (before first keyframe)' : ''}"><span>${label(t)}</span><i class="sz" style="height:${Math.max(2, Math.round((14 * sizes[i]) / maxSize))}px"></i></div>`;
      }
      box.innerHTML = `<div class="gop-head"><span class="tag ${side}">${side.toUpperCase()}</span>
<button data-gop="-1" title="Previous GOP">◀ GOP</button><b>GOP ${k + 1}/${total}</b><button data-gop="1" title="Next GOP">GOP ▶</button>
<span>frames ${start}–${end} · length ${end - start + 1}${to - from < end - start ? ` (showing ${from}–${to})` : ''} · ${Object.entries(
        counts,
      )
        .map(([t, c]) => `${t}×${c}`)
        .join(' ')}</span>
<span class="pattern" title="${esc(pattern)}">${esc(pattern)}</span>${out ? '<span style="color:#f08a7d">current position is outside this source</span>' : ''}</div><div class="gop-evidence">Current GOP: ${esc(gopStatus)}</div><div class="gop-cells">${cells}</div>`;
      box.querySelectorAll('[data-f]').forEach(
        (c) =>
          (c.onclick = () => {
            this.stop();
            this.go(+c.dataset.f - this.offsets[side]);
          }),
      );
      box.querySelectorAll('[data-gop]').forEach(
        (b) =>
          (b.onclick = () => {
            const g = s.gops,
              idx = Math.max(0, Math.min(k + +b.dataset.gop, g.length - 1));
            this.stop();
            this.go((g[idx] ?? 0) - this.offsets[side]);
          }),
      );
      box
        .querySelector('.cur')
        ?.scrollIntoView({ block: 'nearest', inline: 'center' });
    }
  },
  renderInfo() {
    const ptype = (i, s) => {
      const t = this.typeOf(i, s);
      return `<span class="fbadge-pt pt ${t === 'IDR' ? 'pt-IDR' : ['I', 'P', 'B'].includes(t) ? 'pt-' + t : 'pt-other'}">${esc(t)}${i.key && t !== 'IDR' ? ' key' : ''}</span>`;
    };
    const line = (side, cls) => {
      const s = this.src[side],
        i = this.info[side];
      if (!s)
        return `<span class="${cls}">${side.toUpperCase()}</span> — no source`;
      if (!i) return `<span class="${cls}">${side.toUpperCase()}</span> …`;
      if (i.error)
        return `<span class="${cls}">${side.toUpperCase()}</span> frame ${i.n ?? '—'}: <span style="color:#f08a7d">${esc(i.error)}</span>`;
      const seg = s.index.segment_starts.filter((x) => x <= i.n).length - 1;
      return `<span class="${cls}"><b>${side.toUpperCase()}</b></span> <b>${esc(this.titleOf(side))}</b> · frame <b>${i.n}</b>/${s.index.count - 1}${i.format ? ` · <span class="img-format ${i.format === 'lossless' ? 'lossless' : ''}" title="${i.format === 'lossless' ? 'Lossless PNG of the decoded picture' : 'JPEG (quality 2, 4:4:4) while moving; lossless follows when the view settles'}">${i.format}</span>` : ''}${this.offsetMap?.target === side ? ' · <span title="The offset follows the per-frame alignment map">mapped</span>' : ''} · picture type ${ptype(i, s)} · ${fmtSec(i.t)} · PTS ${i.pts} · ${fmtBytes(i.size)}<br>${esc(i.interlace || '')}${i.deinterlacer && i.deinterlacer !== 'off' ? ` · deinterlaced with ${esc(i.deinterlacer)}` : ''} · checksum ${esc(i.checksum || '')} · segment ${seg}${i.exact === false ? ' · <span style="color:#f08a7d">not exact</span>' : ''}${i.reference_warning ? '<br><span style="color:#f08a7d">Decoder reported reference/concealment warnings in the preceding decode history.</span>' : ''}${i.n < (s.index.key?.[0] ?? 0) ? `<br><span style="color:#f08a7d">Before the first keyframe (frame ${s.index.key[0]}): the capture starts mid-GOP, references are missing and the picture is incomplete.</span>` : ''}`;
    };
    $('#info-a').innerHTML = line('a', 'a');
    $('#info-b').innerHTML = line('b', 'b');
    this.renderRecordings();
    this.renderBadges();
  },
  fileOf(side) {
    const s = this.src[side];
    return s ? state.files.find((file) => file.path === s.path) : null;
  },
  titleOf(side) {
    const s = this.src[side];
    if (!s) return '';
    return this.fileOf(side)?.meta?.title || s.path.split('/').pop();
  },
  refreshNames() {
    for (const side of ['a', 'b'])
      if (this.src[side]) this.describeSource(side);
    this.renderInfo();
  },
  describeSource(side) {
    const s = this.src[side],
      index = s.index;
    $(`.source[data-side="${side}"] .src-meta`).textContent =
      `${this.titleOf(side)} · ${index.count} decoded frames · ${index.key.length} keyframes · ${index.segments} segment(s) · ${index.stream.field_order || ''}`;
  },
  renderRecordings() {
    const block = (side) => {
      const s = this.src[side];
      if (!s)
        return `<div><h4><span class="${side}">${side.toUpperCase()}</span> · no recording loaded</h4></div>`;
      const file = this.fileOf(side) || {},
        m = file.meta || {},
        st = s.index.stream || {},
        times = s.index.t || [],
        duration = times.length ? times[times.length - 1] : null;
      return `<div><h4><span class="${side}">${side.toUpperCase()}</span> · ${esc(this.titleOf(side))}${m.reference ? ` · ID ${esc(m.reference)}` : ''}</h4>
${esc(s.path)}<br>${file.size ? fmtBytes(file.size) + ' · ' : ''}${file.mtime ? 'saved ' + fmtTime(file.mtime) + ' · ' : ''}${esc(st.codec || '')} ${st.width || ''}×${st.height || ''} ${esc(st.field_order || '')} · PID ${st.pid ?? '—'} · ${s.index.count} frames${duration != null ? ' · ' + fmtSec(duration) : ''}${m.source ? `<br>${esc(m.source)}` : ''}${m.description ? `<p>${esc(m.description)}</p>` : ''}${inspectorSiblingHint(file, side, this.src)}<br><a href="#" data-edit-side="${side}">${m.title || m.description ? 'Edit details' : 'Add name / description'}</a></div>`;
    };
    const box = $('#rec-info');
    box.innerHTML =
      this.src.a || this.src.b ? block('a') + block('b') : '';
    wireGroupLinks(box);
    box.querySelectorAll('[data-edit-side]').forEach(
      (link) =>
        (link.onclick = (ev) => {
          ev.preventDefault();
          const side = link.dataset.editSide;
          editCaptureMeta(this.src[side].path, this.fileOf(side)?.meta || {});
        }),
    );
  },
  renderBadges() {
    const show = $('#badges').checked,
      mode = this.mode;
    for (const side of ['a', 'b']) {
      const el = this.stage.badge(side),
        i = this.info[side],
        s = this.src[side];
      const visible =
        show &&
        s &&
        i &&
        !(mode === 'a' && side === 'b') &&
        !(mode === 'b' && side === 'a');
      el.style.display = visible ? 'block' : 'none';
      if (!visible) continue;
      el.className = `fbadge ${side} ${mode === 'b' && side === 'b' ? 'left' : side === 'a' ? 'left' : 'right'}`;
      el.innerHTML = i.error
        ? `${side.toUpperCase()} · ${esc(this.titleOf(side))} · frame ${i.n ?? '—'} · not decodable`
        : `${side.toUpperCase()} · ${esc(this.titleOf(side))}<span class="pt ${this.typeOf(i, s) === 'IDR' ? 'pt-IDR' : ['I', 'P', 'B'].includes(i.pict_type) ? 'pt-' + i.pict_type : 'pt-other'}">${esc(this.typeOf(i, s))}</span>#${i.n}${i.key && this.typeOf(i, s) !== 'IDR' ? ' · key' : ''} · ${fmtSec(i.t)}`;
    }
  },
  typeOf(info, src) {
    const indexed = src?.index.access?.[info.n] || src?.index.types?.[info.n];
    return indexed === 'IDR'
      ? 'IDR'
      : indexed === 'I(closed)'
        ? 'I (closed GOP)'
        : info.pict_type || indexed || '?';
  },
  async save(what) {
    const stamp = (n) => String(n).padStart(6, '0');
    const download = (blob, name) => {
      const u = URL.createObjectURL(blob);
      const l = document.createElement('a');
      l.href = u;
      l.download = name;
      l.click();
      setTimeout(() => URL.revokeObjectURL(u), 1000);
    };
    if (what === 'view') {
      if (!this.canvas.width) return toast('Nothing to save');
      const parts = ['a', 'b']
        .filter((s) => this.src[s] && this.frameFor(s) != null)
        .map(
          (s) =>
            `${s.toUpperCase()}${stamp(this.frameFor(s))}${this.info[s]?.pict_type || ''}`,
        );
      this.canvas.toBlob(
        (b) => download(b, `compare_${this.mode}_${parts.join('_')}.png`),
        'image/png',
      );
      return;
    }
    const s = this.src[what],
      n = this.frameFor(what);
    if (!s || n == null) return toast(`No ${what.toUpperCase()} frame to save`);
    try {
      const r = await fetch(
        `/api/media/frame?path=${encodeURIComponent(s.path)}&stream=${s.stream}&n=${n}&fmt=png&index=${s.index.version || 4}&${this.deintParams()}`,
      );
      if (!r.ok)
        throw new Error(
          (await r.json().catch(() => ({}))).error || r.statusText,
        );
      const info = JSON.parse(r.headers.get('X-Frame-Info') || '{}');
      const base = s.path
        .split('/')
        .pop()
        .replace(/\.[^.]+$/, '');
      download(
        await r.blob(),
        `${base}_pid${s.index.stream.pid}_frame${stamp(n)}_${info.pict_type || 'X'}_pts${info.pts}.png`,
      );
    } catch (e) {
      toast(e.message);
    }
  },
  async openAtByte(path, byte) {
    await this.open('a', path);
    const idx = this.src.a?.index;
    if (!idx?.pos) return;
    let best = 0;
    idx.pos.forEach((p, i) => {
      if (p <= byte && p > idx.pos[best]) best = i;
    });
    this.go(best - this.offsets.a);
    toast(`Frame ${best} — nearest picture at or before byte ${byte}`);
  },

  sources() {
    if (this.playKind === 'video' && this.pairedPlayback) return {a: this.images.a, b: this.images.b};
    if (this.playKind === 'video')
      return {
        a: this.src.a ? $('#vid-a') : null,
        b: this.src.b ? $('#vid-b') : null,
      };
    return { a: this.images.a, b: this.images.b };
  },
  dims(img) {
    return FrameStage.dims(img);
  },
  render() {
    const {a, b} = this.sources();
    if (!this.stage.draw(a, b) && !this.master()) this.message('Choose a video source for A and optionally B.');
  },
  divider(xpos, H) {
    this.stage.divider(xpos, H);
  },
  fit() {
    this.stage.fit();
  },

  step(what) {
    const m = this.master();
    if (!m) return;
    const keys = this.src[this.masterSide()].gops,
      off = this.offsets[this.masterSide()],
      cur = this.n + off;
    let n = this.n;
    if (what === 'first') n = 0;
    else if (what === 'last') n = this.timelineMax();
    else if (what === 'gop') n = (keys.find((k) => k > cur) ?? cur) - off;
    else if (what === '-gop')
      n = ([...keys].reverse().find((k) => k < cur) ?? off) - off;
    else n += +what;
    this.stop();
    this.go(n);
  },
  showTime() {
    const m = this.master(),
      fn = this.frameFor(this.masterSide());
    const frames = ['a', 'b']
      .filter((s) => this.src[s])
      .map((s) => `${s.toUpperCase()}#${this.frameFor(s) ?? '—'}`)
      .join(' ');
    $('#frame-time').textContent =
      `${fn != null ? fmtSec(m.index.t[fn]) : '—'} / ${fmtSec(m.index.t[m.index.count - 1])} · ${frames}`;
  },

  async play() {
    if (this.playing) return this.stop();
    const m = this.master();
    if (!m) return;
    const request = (this.playRequest = (this.playRequest || 0) + 1);
    this.playing = true;
    clearTimeout(this.losslessTimer);
    this.losslessAbort?.abort();
    $('#play-btn').textContent = '❚❚';
    const ready = await this.ensureProxies();
    if (request !== this.playRequest || !this.playing) return;
    if (ready) return this.playVideo();
    if (ready === null) {
      // The proxy failed: frame-by-frame playback.
      this.playKind = 'frames';
      return this.playFrames();
    }
    // Proxies are being built: show progress and start real-time playback when they are complete.
    this.playKind = 'preparing';
    this.renderPreparing();
  },
  playFramesNow() {
    if (!this.playing || this.playKind !== 'preparing') return;
    this.playKind = 'frames';
    $('#play-btn').textContent = '❚❚';
    this.playFrames();
  },
  renderPreparing() {
    const sides = ['a', 'b'].filter((s) => this.proxies[s]);
    const progress = sides.length ? Math.min(...sides.map((s) => this.proxies[s].progress || 0)) : 0;
    const percent = Math.round(progress * 100);
    $('#play-btn').textContent = `${percent}%`;
    $('#play-btn').title = 'Preparing playback; press to cancel';
    this.message(`Preparing playback ${percent} %`);
    $('#info-m').innerHTML = `Preparing playback ${percent} % · playback starts when it is ready. <a href="#" id="play-frames-now">Play frame by frame now</a>`;
    $('#play-frames-now').onclick = (ev) => {
      ev.preventDefault();
      this.playFramesNow();
    };
  },
  quality() {
    return Number($('#proxy-width').value);
  },
  async ensureProxies() {
    const deint = $('#deint').value,
      parity = $('#parity').value;
    const sides = ['a', 'b'].filter((s) => this.src[s]);
    const statuses = await Promise.all(
      sides.map((s) =>
        api('/api/media/proxy', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            path: this.src[s].path,
            stream: this.src[s].stream,
            deint,
            parity,
            width: this.quality(),
          }),
        }),
      ),
    );
    sides.forEach((s, i) => (this.proxies[s] = statuses[i]));
    if (statuses.every((x) => x.status === 'complete')) return true;
    const failed = statuses.find((x) => x.status === 'failed');
    if (failed) {
      toast('Proxy failed: ' + failed.error + '; frame-by-frame playback');
      return null;
    }
    this.pollProxies();
    return false;
  },
  async pollProxies() {
    clearTimeout(this.proxyTimer);
    const pending = ['a', 'b'].filter(
      (s) => this.proxies[s] && this.proxies[s].status === 'running',
    );
    if (!pending.length) return;
    for (const s of pending)
      this.proxies[s] = await api(
        '/api/media/proxy/' + this.proxies[s].key,
      ).catch(() => this.proxies[s]);
    const sides = ['a', 'b'].filter((s) => this.proxies[s]);
    if (sides.some((s) => this.proxies[s].status === 'failed')) {
      toast('Proxy failed: ' + (sides.map((s) => this.proxies[s]).find((x) => x.status === 'failed').error || ''));
      if (this.playKind === 'preparing') this.playFramesNow();
      return;
    }
    if (sides.every((s) => this.proxies[s].status === 'complete')) {
      if (this.playing && this.playKind === 'preparing') {
        $('#info-m').innerHTML = '';
        $('#play-btn').textContent = '❚❚';
        $('#play-btn').title = 'Play / pause (Space)';
        this.message('');
        this.playVideo().catch((error) => {
          this.stop();
          toast(error.message);
        });
      } else
        $('#info-m').innerHTML = 'Playback proxy ready — press ▶ for real-time synchronized playback.';
      return;
    }
    if (this.playing && this.playKind === 'preparing') this.renderPreparing();
    else
      $('#info-m').innerHTML = `Playback proxy: ${esc(pending.map((s) => `${s.toUpperCase()} ${Math.round((this.proxies[s].progress || 0) * 100)}%`).join(' · '))}`;
    this.proxyTimer = setTimeout(() => this.pollProxies(), 1500);
  },
  // Two stalls within 30 s: suggest the next smaller playback size with the measured link rate.
  async noteStall(sides, video) {
    const now = performance.now();
    this.stalls = (this.stalls || []).filter((t) => now - t < 30000);
    this.stalls.push(now);
    const options = [0, 1280, 960];
    const current = options.indexOf(this.quality());
    if (this.stalls.length < 2 || current < 0 || current === options.length - 1 || this.qualityHinted === this.quality()) return;
    this.qualityHinted = this.quality();
    let need = 0;
    for (const side of sides) {
      try {
        const head = await fetch(video[side].currentSrc || video[side].src, {method: 'HEAD'});
        const size = Number(head.headers.get('Content-Length') || 0);
        if (size && video[side].duration) need += (size * 8) / video[side].duration;
      } catch {}
    }
    const entries = performance.getEntriesByType('resource').filter((e) => e.name.includes('/media/proxy/') && e.transferSize && e.responseEnd > e.requestStart);
    const bits = entries.reduce((t, e) => t + e.transferSize * 8, 0),
      seconds = entries.reduce((t, e) => t + (e.responseEnd - e.requestStart) / 1000, 0);
    const link = seconds ? bits / seconds : null;
    const next = options[current + 1];
    const label = next === 1280 ? '720p' : '540p';
    $('#info-m').innerHTML = `Playback stalled twice in 30 s${link ? `: the link delivers ${fmtRate(link)}` : ''}${need ? `, ${sides.length > 1 ? 'A+B need' : 'this source needs'} ${fmtRate(need)}` : ''}. <button type="button" id="quality-down">Switch to ${label}</button>`;
    $('#quality-down').onclick = () => {
      $('#proxy-width').value = String(next);
      $('#proxy-width').dispatchEvent(new Event('change'));
    };
  },
  proxyTime(side, n) {
    const s = this.src[side],
      p = this.proxies[side];
    return Math.max(
      0,
      s.index.t[n] - (p?.source_first_frame || 0) + (p?.proxy_video_start || 0),
    );
  },
  frameAt(side, time) {
    const s = this.src[side],
      p = this.proxies[side],
      t = time - (p?.proxy_video_start || 0) + (p?.source_first_frame || 0),
      arr = s.index.t;
    let lo = 0,
      hi = arr.length - 1;
    while (lo < hi) {
      const mid = (lo + hi) >> 1;
      if (arr[mid] < t) lo = mid + 1;
      else hi = mid;
    }
    return lo > 0 && Math.abs(arr[lo - 1] - t) < Math.abs(arr[lo] - t)
      ? lo - 1
      : lo;
  },
  pictureRate(side) {
    const times = this.src[side]?.index.t || [];
    const intervals = times.slice(1, 200).map((value, i) => value - times[i]).filter(value => value > .0001 && value < 1).sort((a, b) => a - b);
    return intervals.length ? 1 / intervals[Math.floor(intervals.length / 2)] : 30;
  },
  queuePresentedFrame(side, video, metadata) {
    const number = this.frameAt(side, metadata.mediaTime) - this.offsets[side];
    if (number < this.n) return;
    const queue = this.presentationQueues[side], pool = this.presentationPools[side];
    const canvas = pool.pop() || document.createElement('canvas');
    if (canvas.width !== video.videoWidth || canvas.height !== video.videoHeight) {canvas.width = video.videoWidth; canvas.height = video.videoHeight;}
    canvas.getContext('2d').drawImage(video, 0, 0);
    if (queue.has(number)) pool.push(queue.get(number));
    queue.set(number, canvas);
    while (queue.size > 4) {const oldest = queue.keys().next().value; pool.push(queue.get(oldest)); queue.delete(oldest);}
    const matches = [...this.presentationQueues.a.keys()].filter(frame => this.presentationQueues.b.has(frame) && frame >= this.n);
    if (!matches.length) return;
    const frame = Math.max(...matches);
    for (const name of ['a', 'b']) {
      const previous = this.images[name];
      this.images[name] = this.presentationQueues[name].get(frame);
      if (previous?.tagName === 'CANVAS') this.presentationPools[name].push(previous);
      for (const [key, image] of this.presentationQueues[name]) if (key <= frame) {
        if (key !== frame) this.presentationPools[name].push(image);
        this.presentationQueues[name].delete(key);
      }
    }
    this.n = frame;
    this.lastPairAt = performance.now();
    this.message('');
    this.presentedPair = {a: frame + this.offsets.a, b: frame + this.offsets.b};
    this.render();
    const now = performance.now();
    if (!this.lastPresentationUi || now - this.lastPresentationUi > 100) {
      $('#scrub').value = frame; $('#frame-n').value = frame; this.showTime(); this.lastPresentationUi = now;
    }
    if (!this.lastPresentationMap || now - this.lastPresentationMap > 300) {this.renderGopMaps(); this.lastPresentationMap = now;}
  },
  // Cycle 24: the proxy answered 404 (removed by the media-cache cleaner while not leased, e.g. after a long pause):
  // request it again (it is rebuilt) and resume real-time playback when it is ready.
  proxyLost(side, generation) {
    if (generation !== this.videoGeneration || !this.playing) return;
    const v = side === 'a' ? $('#vid-a') : $('#vid-b');
    v.onerror = null;
    v.removeAttribute('src');
    v.load();
    this.proxies[side] = null;
    this.stop();
    toast('The playback copy is no longer in the media cache; it is being rebuilt and playback resumes when it is ready.');
    this.play();
  },
  async playVideo() {
    this.playKind = 'video';
    const va = $('#vid-a'),
      vb = $('#vid-b'),
      sides = ['a', 'b'].filter((s) => this.src[s]);
    const video = { a: va, b: vb };
    const generation = this.videoGeneration = (this.videoGeneration || 0) + 1;
    if (this.offsetMap) {
      // Proxy playback keeps the constant offset of the current segment of the per-frame map.
      const target = this.offsetMap.target, n = this.frameFor(target);
      if (n != null) this.offsets[target] = n - this.n;
    }
    this.pairedPlayback = sides.length === 2;
    if (this.pairedPlayback && sides.some(side => !video[side].requestVideoFrameCallback)) {
      this.pairedPlayback = false; this.playKind = 'frames'; return this.playFrames();
    }
    this.presentationQueues = {a: new Map(), b: new Map()};
    this.presentationPools = {a: [], b: []};
    this.lastPairAt = performance.now();
    this.resyncingPair = false;
    await Promise.all(
      sides.map(
        (s) =>
          new Promise((res, reject) => {
            const v = video[s],
              url = `/media/proxy/${this.proxies[s].key}.mp4`;
            if (!v.src.endsWith(url)) v.src = url;
            v.onerror = () => this.proxyLost(s, generation);
            const n = Math.max(
              0,
              Math.min(this.n + this.offsets[s], this.src[s].index.count - 1),
            );
            const timer = setTimeout(() => {cleanup(); reject(new Error(`Source ${s.toUpperCase()} could not seek to the aligned frame`));}, 15000);
            const cleanup = () => {clearTimeout(timer); v.removeEventListener('seeked', done); v.removeEventListener('loadedmetadata', seek);};
            const done = () => {cleanup(); res();};
            const seek = () => {
              const target = this.proxyTime(s, n);
              if (Math.abs(v.currentTime - target) < .001 && v.readyState >= 2) return done();
              v.addEventListener('seeked', done, {once: true}); v.currentTime = target;
            };
            if (v.readyState >= 1) seek(); else v.addEventListener('loadedmetadata', seek, {once: true});
          }),
      ),
    ).catch(error => {this.stop(); throw error;});
    if (!this.playing || generation !== this.videoGeneration) return;
    va.muted = !this.src.a;
    vb.muted = true;
    const master = this.src.a ? va : vb;
    let resuming = false;
    const bufferedAhead = v => {
      for (let i = 0; i < v.buffered.length; i++) if (v.buffered.start(i) <= v.currentTime + .05 && v.buffered.end(i) >= v.currentTime) return v.buffered.end(i) - v.currentTime;
      return 0;
    };
    const gate = PlayGate.create();
    // Asked on every media event that can mean "enough data now" and on every animation frame while waiting:
    // the first press of Play must start even when canplay already fired during the seek.
    const resume = async () => {
      if (resuming || sides.every(side => !video[side].paused)) return;
      if (!this.playing || generation !== this.videoGeneration) return;
      const decision = PlayGate.decide(gate, sides.map(side => ({
        readyState: video[side].readyState, seeking: video[side].seeking, bufferedAhead: bufferedAhead(video[side]),
        remaining: (video[side].duration || Infinity) - video[side].currentTime,
      })), performance.now());
      if (!decision.play) {
        this.message(`Buffering… ${fmtNum(decision.have, 1)} s of ${fmtNum(decision.need, 2)} s`);
        return;
      }
      resuming = true;
      try {
        await Promise.all(sides.map(side => video[side].play()));
        this.lastPairAt = performance.now();
        this.message('');
      } catch (error) {this.stop(); toast(error.message);}
      finally {resuming = false;}
    };
    this.resumePlayback = resume;
    for (const side of sides) {
      video[side].onwaiting = () => {
        if (!this.playing || generation !== this.videoGeneration) return;
        if (this.pairedPlayback) sides.forEach(name => video[name].pause());
        this.noteStall(sides, video);
      };
      video[side].oncanplay = video[side].oncanplaythrough = video[side].onprogress = video[side].onloadeddata = resume;
      if (this.pairedPlayback) {
        const present = (_, metadata) => {
          if (!this.playing || generation !== this.videoGeneration) return;
          this.queuePresentedFrame(side, video[side], metadata);
          video[side].requestVideoFrameCallback(present);
        };
        video[side].requestVideoFrameCallback(present);
      }
    }
    if (this.pairedPlayback) vb.playbackRate = Math.max(.25, Math.min(4, this.pictureRate('a') / this.pictureRate('b')));
    await resume();
    const fpsB = this.src.b ? this.pictureRate('b') : 30;
    const loop = () => {
      if (!this.playing || this.playKind !== 'video' || generation !== this.videoGeneration) return;
      if (this.src.a && this.src.b && !vb.paused) {
        const frame = this.frameAt('a', va.currentTime) - this.offsets.a + this.offsets.b;
        const want = this.proxyTime('b', Math.max(0, Math.min(frame, this.src.b.index.count - 1)));
        if (!vb.seeking && Math.abs(vb.currentTime - want) > 3 / fpsB) vb.currentTime = want;
      }
      if (this.pairedPlayback) {
        if (sides.some(side => video[side].ended)) return this.stop();
        if (!this.resyncingPair) resume();
        // Re-synchronise only after 1.5 s without a matched pair while both play with data (not while buffering).
        if (!this.resyncingPair && !va.paused && !vb.paused && !va.seeking && !vb.seeking && performance.now() - this.lastPairAt > 1500 && va.readyState >= 3 && vb.readyState >= 3) {
          this.resyncingPair = true;
          this.message('Buffering synchronized pair…');
          const frame = Math.max(this.n, Math.min(this.frameAt('a', va.currentTime) - this.offsets.a, this.frameAt('b', vb.currentTime) - this.offsets.b));
          Promise.all(sides.map(side => new Promise((resolve, reject) => {
            const v = video[side]; v.pause();
            const target = this.proxyTime(side, Math.max(0, Math.min(frame + this.offsets[side], this.src[side].index.count - 1)));
            const timer = setTimeout(() => {v.removeEventListener('seeked', done); reject(new Error('Could not restore a synchronized pair'));}, 10000);
            const done = () => {clearTimeout(timer); resolve();};
            if (Math.abs(v.currentTime - target) < .001 && !v.seeking) done();
            else {v.addEventListener('seeked', done, {once: true}); v.currentTime = target;}
          }))).then(() => {if (generation === this.videoGeneration) {this.lastPairAt = performance.now(); this.resyncingPair = false; resume();}})
            .catch(error => {if (generation === this.videoGeneration) {this.stop(); toast(error.message);}});
        }
        requestAnimationFrame(loop); return;
      }
      if (master.paused && !master.ended) resume();
      const side = this.masterSide();
      this.n = Math.max(
        0,
        this.frameAt(side, master.currentTime) - this.offsets[side],
      );
      const shown = this.n;
      $('#scrub').value = this.n;
      $('#frame-n').value = this.n;
      this.showTime();
      if (shown !== this.mapN) {
        this.mapN = shown;
        this.renderGopMaps();
      }
      this.render();
      if (master.ended) return this.stop();
      requestAnimationFrame(loop);
    };
    requestAnimationFrame(loop);
  },
  // Frame-by-frame playback: pictures come from the directional prefetch; the pace adapts to the delivery
  // rate, which is shown.
  async playFrames() {
    let shown = 0,
      since = performance.now();
    while (this.playing && this.playKind === 'frames' && this.n < this.timelineMax()) {
      const started = performance.now();
      await this.go(this.n + 1);
      shown++;
      const now = performance.now();
      if (now - since >= 1000) {
        $('#info-m').textContent = `Frame playback ${fmtNum((shown * 1000) / (now - since), 1)} fps (target ${fmtNum(this.pictureRate(this.masterSide()), 2)})`;
        shown = 0;
        since = now;
      }
      await new Promise((r) => setTimeout(r, Math.max(0, 1000 / this.pictureRate(this.masterSide()) - (performance.now() - started))));
    }
    if (this.playKind === 'frames') this.stop();
  },
  stop() {
    this.playRequest = (this.playRequest || 0) + 1;
    this.videoGeneration = (this.videoGeneration || 0) + 1;
    const wasVideo = this.playKind === 'video';
    const wasPreparing = this.playKind === 'preparing';
    this.playing = false;
    $('#play-btn').textContent = '▶';
    $('#play-btn').title = 'Play / pause (Space)';
    if (wasPreparing) {
      this.message('');
      $('#info-m').innerHTML = '';
    }
    if (wasVideo) {
      $('#vid-a').pause();
      $('#vid-b').pause();
      const side = this.masterSide();
      this.playKind = null;
      this.message('');
      if (this.src[side])
        this.go(
          this.frameAt(
            side,
            (side === 'a' ? $('#vid-a') : $('#vid-b')).currentTime,
          ) - this.offsets[side],
        );
    } else {
      this.playKind = null;
      this.scheduleLossless();
    }
  },
  stillLoading() {
    const sides = ['a', 'b'].filter((s) => this.loading[s]).map((s) => s.toUpperCase());
    return sides.length ? `${sides.join(' and ')} still indexing (first opening of the file); try again when the picture appears` : '';
  },
  async metrics() {
    if (this.stillLoading()) return toast(this.stillLoading());
    if (!this.src.a || !this.src.b) return toast('Load both A and B');
    const an = this.frameFor('a'),
      bn = this.frameFor('b');
    if (an == null || bn == null) return toast('Frame out of range');
    $('#info-m').textContent = 'Measuring…';
    try {
      const r = await api(
        `/api/media/metrics?a=${encodeURIComponent(this.src.a.path)}&as=${this.src.a.stream}&an=${an}&b=${encodeURIComponent(this.src.b.path)}&bs=${this.src.b.stream}&bn=${bn}&${this.deintParams()}`,
      );
      const p = r.psnr || {},
        s = r.ssim || {};
      $('#info-m').innerHTML =
        `<b>A#${an} vs B#${bn}</b><br>PSNR Y ${fmtNum(p.y, 2)} U ${fmtNum(p.u, 2)} V ${fmtNum(p.v, 2)} · avg <b>${fmtNum(p.average, 2)} dB</b><br>SSIM Y ${fmtNum(s.y, 4)} · all <b>${fmtNum(s.all, 4)}</b>`;
    } catch (e) {
      $('#info-m').textContent = e.message;
    }
  },
  setMode(mode) {
    this.mode = mode;
    if (mode === 'diff') this.scheduleLossless();
    $$('#mode-bar button').forEach((b) =>
      b.classList.toggle('active', b.dataset.mode === mode),
    );
    $('#split-ctl').classList.toggle(
      'hidden',
      !['split', 'butterfly'].includes(mode),
    );
    $('#opacity-ctl').classList.toggle('hidden', mode !== 'overlay');
    $('#gain-ctl').classList.toggle('hidden', mode !== 'diff');
    this.render();
    this.renderBadges();
  },
  // Auto-align v2 dialog: confidence, lag over time with events, constant offset or per-frame map.
  renderAlignment(result) {
    const confidence = result.confidence || (result.reliable ? 'high' : 'low');
    const pill = `<span class="align-conf ${confidence}">${esc(confidence)} confidence</span>`;
    const kpis = `<div class="kpis"><div class="kpi"><span>B minus A</span><strong>${result.offset_frames} frames</strong></div><div class="kpi"><span>Time offset</span><strong>${fmtNum(result.offset_seconds, 4)} s</strong></div><div class="kpi"><span>Similarity</span><strong>${result.similarity != null ? fmtNum(result.similarity * 100, 2) + '%' : '—'}</strong></div><div class="kpi"><span>Confidence</span><strong>${pill}</strong></div></div>`;
    const runs = result.map || [];
    let chart = '';
    if (runs.length) {
      const W = 560, H = 120, pad = 28;
      const x0 = runs[0][0], x1 = Math.max(runs[runs.length - 1][1], x0 + 1);
      const values = runs.map((r) => r[2]);
      let lo = Math.min(...values), hi = Math.max(...values);
      if (hi - lo < 4) {lo -= 2; hi += 2;}
      const X = (v) => pad + ((v - x0) / (x1 - x0)) * (W - pad - 8), Y = (v) => H - 18 - ((v - lo) / (hi - lo)) * (H - 30);
      const path = runs.map((r, i) => `${i ? 'L' : 'M'}${X(r[0]).toFixed(1)},${Y(r[2]).toFixed(1)}H${X(r[1] + 1).toFixed(1)}`).join('');
      const marks = (result.events || []).map((e) => `<line x1="${X(e.output_frame).toFixed(1)}" x2="${X(e.output_frame).toFixed(1)}" y1="6" y2="${H - 18}" class="align-event ${esc(e.kind)}"><title>${esc(e.text)} (B frame ${e.output_frame})</title></line>`).join('');
      chart = `<figure class="align-track"><figcaption>Offset (B minus A, frames) along B</figcaption><svg viewBox="0 0 ${W} ${H}" role="img" aria-label="Offset of B relative to A along the file">${marks}<path d="${path}" class="align-line"/><text x="2" y="${Y(hi) + 4}">${hi}</text><text x="2" y="${Y(lo) + 4}">${lo}</text><text x="${pad}" y="${H - 4}">B ${x0}</text><text x="${W - 8}" y="${H - 4}" text-anchor="end">${x1}</text></svg></figure>`;
    }
    const events = (result.events || []).length
      ? `<div class="table-wrap"><table><thead><tr><th>B frame</th><th>Event</th></tr></thead><tbody>${result.events.map((e) => `<tr><td>${e.output_frame}</td><td>${esc(e.text)}</td></tr>`).join('')}</tbody></table></div>`
      : '';
    const segments = (result.segments || []).length > 1
      ? `<p class="muted">${result.segments.length} segments; the constant offset uses the dominant one (${fmtNum((result.dominant_share || 0) * 100, 1)}% of the pictures).</p>`
      : '';
    $('#align-result').innerHTML = kpis + chart + segments + events;
  },
};

$$('.source').forEach((box) => {
  const side = box.dataset.side;
  box.querySelector('.src-file').onchange = (e) =>
    Insp.loadSource(side, e.target.value);
  box.querySelector('.src-stream').onchange = (e) =>
    Insp.loadStream(
      side,
      box.querySelector('.src-file').value,
      +e.target.value,
    ).catch((x) => toast(x.message));
});
$$('#mode-bar button').forEach(
  (b) => (b.onclick = () => Insp.setMode(b.dataset.mode)),
);
$('#split').oninput = (e) => {
  Insp.split = e.target.value / 100;
  Insp.render();
};
$('#opacity').oninput = (e) => {
  Insp.opacity = e.target.value / 100;
  Insp.render();
};
$('#gain').onchange = (e) => {
  Insp.gain = +e.target.value;
  Insp.render();
};
$('#zoom').onchange = (e) => {
  Insp.zoom = e.target.value;
  Insp.fit();
  if (Insp.wantsLosslessNow()) Insp.scheduleLossless();
};
$('#deint').onchange = $('#parity').onchange = () => {
  FrameSource.clear();
  Insp.stop();
  Insp.proxies = { a: null, b: null };
  Insp.go(Insp.n);
};
$('#lossless').onchange = () => {
  try { localStorage.setItem('si-insp-lossless', $('#lossless').checked ? '1' : '0'); } catch {}
  Insp.scheduleLossless();
};
(() => {
  // Playback quality: Original by default; the choice is remembered per browser.
  let quality = null, lossless = null;
  try { quality = localStorage.getItem('si-insp-quality'); lossless = localStorage.getItem('si-insp-lossless'); } catch {}
  if (quality != null && [...$('#proxy-width').options].some((o) => o.value === quality)) $('#proxy-width').value = quality;
  if (lossless != null) $('#lossless').checked = lossless === '1';
})();
$('#proxy-width').onchange = () => {
  try { localStorage.setItem('si-insp-quality', $('#proxy-width').value); } catch {}
  Insp.stop(); Insp.stalls = []; Insp.proxies = {a: null, b: null}; Insp.ensureProxies().catch(error=>toast(error.message));
};
$('#metrics-btn').onclick = () => Insp.metrics();
$('#align-btn').onclick = () => {
  if (Insp.stillLoading()) return toast(Insp.stillLoading());
  if (!Insp.src.a || !Insp.src.b) return toast('Load video A and B first');
  Insp.stop(); Insp.alignment = null;
  $('#align-status').textContent = '';
  $('#align-result').textContent = '';
  $('#align-apply').disabled = true;
  $('#align-follow').disabled = true;
  $('#align-dialog').showModal();
};
$('#align-run').onclick = async () => {
  const generation = Insp.alignGeneration = (Insp.alignGeneration || 0) + 1;
  const a = Insp.src.a, b = Insp.src.b;
  const expected = {a: a.path, b: b.path, as: a.stream, bs: b.stream, aCount: a.index.count, bCount: b.index.count};
  $('#align-run').disabled = true; $('#align-apply').disabled = true;
  try {
    const job = await mediaJob('align', {...expected, search_s: Number($('#align-search').value), allow_rate_conversion: $('#align-convert').checked},
      state => {$('#align-status').textContent = `${state.status} · ${Math.round((state.progress || 0) * 100)}%`;},
      () => $('#align-dialog').open && generation === Insp.alignGeneration);
    if (!job) return;
    const result = job.result;
    Insp.alignment = {result, expected, sources: {a, b}};
    $('#align-status').textContent = result.reason;
    Insp.renderAlignment(result);
    const usable = result.reliable || result.confidence === 'medium';
    $('#align-apply').disabled = !usable;
    $('#align-follow').disabled = !usable || !(result.map || []).length || (result.map || []).length < 2;
  } catch (error) {$('#align-status').textContent = error.message;}
  finally {$('#align-run').disabled = false;}
};
const applyAlignment = async (follow) => {
  const match = Insp.alignment, a = Insp.src.a, b = Insp.src.b;
  if (!(match?.result.reliable || match?.result.confidence === 'medium') || a !== match.sources.a || b !== match.sources.b || a?.path !== match.expected.a || b?.path !== match.expected.b || a.stream !== match.expected.as || b.stream !== match.expected.bs || a.index.count !== match.expected.aCount || b.index.count !== match.expected.bCount) return toast('Sources changed; run alignment again');
  const side = $('#align-target').value, lag = match.result.offset_frames;
  Insp.offsets[side] = side === 'b' ? Insp.offsets.a + lag : Insp.offsets.b - lag;
  $('#' + side + '-offset').value = Insp.offsets[side];
  Insp.stop(); Insp.updateRange();
  Insp.offsetMap = follow ? {target: side, runs: match.result.map} : null;
  const first = Math.max(0, -Insp.offsets.a, -Insp.offsets.b);
  const last = Math.min(a.index.count - 1 - Insp.offsets.a, b.index.count - 1 - Insp.offsets.b);
  await Insp.go(Math.max(first, Math.min(Insp.n, last)));
  $('#align-dialog').close();
  toast(follow ? `Aligned: ${side.toUpperCase()} follows the per-frame map (${match.result.map.length} segments)` : `Aligned: ${side.toUpperCase()} offset ${Insp.offsets[side]} frames`);
};
$('#align-apply').onclick = () => applyAlignment(false);
$('#align-follow').onclick = () => applyAlignment(true);
$$('[data-save]').forEach((b) => (b.onclick = () => Insp.save(b.dataset.save)));
$('#badges').onchange = () => Insp.renderBadges();
$('#play-btn').onclick = () => Insp.play().catch(error => {Insp.stop(); toast(error.message);});
$$('[data-step]').forEach((b) => (b.onclick = () => Insp.step(b.dataset.step)));
$('#frame-n').onchange = (e) => {
  Insp.stop();
  Insp.go(+e.target.value);
};
let scrubTimer;
$('#scrub').oninput = (e) => {
  Insp.stop();
  clearTimeout(scrubTimer);
  const n = +e.target.value;
  Insp.n = n;
  Insp.showTime();
  $('#frame-n').value = n;
  scrubTimer = setTimeout(() => Insp.go(n), 120);
};
$$('.offset').forEach(
  (input) =>
    (input.onchange = (e) =>
      Insp.setOffset(input.dataset.side, e.target.value)),
);
$$('[data-off]').forEach(
  (b) =>
    (b.onclick = () => {
      const [side, delta] = b.dataset.off.split(':');
      Insp.setOffset(side, Insp.offsets[side] + +delta);
    }),
);
$('#reset-offsets').onclick = () => {
  Insp.offsets = { a: 0, b: 0 };
  $('#a-offset').value = 0;
  Insp.setOffset('b', 0);
};
$('#fs-btn').onclick = () =>
  document.fullscreenElement
    ? document.exitFullscreen()
    : $('#insp-main')
        .requestFullscreen()
        .catch((e) => toast(e.message));
document.addEventListener('fullscreenchange', () =>
  requestAnimationFrame(() => Insp.fit()),
);
window.addEventListener('resize', () => {
  drawCharts();
  drawAlarmChart();
  Insp.fit();
});
document.addEventListener('keydown', (ev) => {
  if (
    !$('#inspector').classList.contains('active') ||
    ev.target.closest('input,select,textarea') ||
    ev.metaKey ||
    ev.ctrlKey
  )
    return;
  const map = {
    ArrowRight: ev.shiftKey ? 'gop' : '1',
    ArrowLeft: ev.shiftKey ? '-gop' : '-1',
    Home: 'first',
    End: 'last',
  };
  if (map[ev.key]) {
    ev.preventDefault();
    Insp.step(map[ev.key]);
  } else if (ev.key === ' ') {
    ev.preventDefault();
    Insp.play();
  } else if (ev.key === 'f' || ev.key === 'F') $('#fs-btn').click();
  else if ('1234567'.includes(ev.key))
    Insp.setMode(
      ['a', 'b', 'sbs', 'split', 'overlay', 'diff', 'butterfly'][+ev.key - 1],
    );
});

/* ------------------------------------------------------------ stream dialog / refresh */
$('#add-stream').onclick = () => openStreamDialog(null);
async function openStreamDialog(s) {
  const form = $('#stream-form'),
    list = await api('/api/interfaces').catch(() => []);
  form.reset();
  $('#interface-select').innerHTML =
    '<option value="">System default</option>' +
    list
      .map(
        (i) =>
          `<option value="${esc(i.name)}">${esc(i.name)} · ${esc(i.address)}</option>`,
      )
      .join('');
  form.dataset.mode = s ? 'edit' : 'add';
  $('#stream-title').textContent = s ? `Edit input · ${s.name}` : 'Add input';
  $('#stream-submit').textContent = s ? 'Save changes' : 'Add input';
  form.elements.id.readOnly = !!s;
  $('#stream-note').textContent = s
    ? 'Saving restarts monitoring of this input: live counters, the rolling buffer and the 1-hour bitrate graph start again. Stored alarms and history are kept.'
    : '';
  if (s) {
    if (
      s.interface &&
      ![...$('#interface-select').options].some((o) => o.value === s.interface)
    )
      $('#interface-select').insertAdjacentHTML(
        'beforeend',
        `<option value="${esc(s.interface)}">${esc(s.interface)} (not found)</option>`,
      );
    for (const key of [
      'name',
      'id',
      'url',
      'interface',
      'capture_seconds',
      'bitrate_tolerance_percent',
      'df_limit_ms',
      'pcr_jitter_limit_ms',
      'srt_latency_ms',
      'link_mode',
      'rist_buffer_ms',
    ])
      if (s[key] != null) form.elements[key].value = s[key];
    form.elements.expected_mbps.value = s.expected_bitrate_bps
      ? +(s.expected_bitrate_bps / 1e6).toFixed(6)
      : 0;
    form.elements.enabled.checked =
      s.enabled !== false && s.status !== 'disabled';
    form.elements.pcr_accuracy_alarm.checked = s.pcr_accuracy_alarm !== false;
    if (s.pcr_repetition_limit_ms != null)
      form.elements.pcr_repetition_limit_ms.value = String(+s.pcr_repetition_limit_ms);
    if (s.psi_profile) form.elements.psi_profile.value = s.psi_profile;
  }
  // TR 101 290 settings (cycle 23): sent only when this server reports them or they differ from the defaults,
  // so a server without them (an older baseline) keeps accepting the dialog.
  form.dataset.tr101290 = (s || state.streams?.[0])?.psi_profile !== undefined ? '1' : '';
  form.dataset.passphraseSet = s?.passphrase_set ? '1' : '';
  form.dataset.encryption = s?.passphrase_set ? String(s.encryption_bits || 0) : 'off';
  $('#encryption-select').innerHTML = '';
  updateSrtFields();
  $('#stream-dialog').showModal();
}
function updateSrtFields() {
  const form = $('#stream-form'),
    url = form.elements.url.value.trim(),
    proto = /^rist:/i.test(url) ? 'rist' : /^srt:/i.test(url) ? 'srt' : '';
  $('#link-fields').classList.toggle('hidden', !proto);
  if (!proto) return;
  $('#srt-latency-field').classList.toggle('hidden', proto !== 'srt');
  $('#rist-buffer-field').classList.toggle('hidden', proto !== 'rist');
  const select = $('#encryption-select'),
    current = select.value || form.dataset.encryption || 'off',
    options = [
      ['off', 'None'],
      ...(proto === 'srt' ? [['0', 'AES · key length set by the sender']] : []),
      ['128', 'AES-128'],
      ...(proto === 'srt' ? [['192', 'AES-192']] : []),
      ['256', 'AES-256'],
    ];
  select.innerHTML = options.map(([value, text]) => `<option value="${value}">${text}</option>`).join('');
  select.value = options.some(([value]) => value === current) ? current : current === 'off' ? 'off' : '128';
  const saved = form.dataset.passphraseSet === '1';
  $('#passphrase-field').classList.toggle('hidden', select.value === 'off');
  form.elements.passphrase.placeholder = saved ? 'saved — leave blank to keep it' : '';
  $('#passphrase-hint').textContent =
    (proto === 'srt' ? '10–79 characters' : '1–128 characters') +
    ', exactly as on the sender. Stored on the server only; never shown again or exported. Allowed: letters, digits and !$()*+,-./:;<>@[]^_{|}~';
  const listener = form.elements.link_mode.value === 'listener';
  $('#link-mode-hint').textContent = listener
    ? `This server opens the UDP port in the URL and the sender connects to it (${proto}://<this server>:port). Leave the host empty (${proto}://:9000) or enter a local IP to bind; open the port in the firewall.`
    : 'StreamInsight connects to the host and port in the URL; the sender must be in listener mode.';
}
$('#encryption-select').addEventListener('change', updateSrtFields);
$('#stream-form').elements.link_mode.addEventListener('change', updateSrtFields);
$('#stream-form').elements.url.addEventListener('input', updateSrtFields);
$('#close-dialog').onclick = $('#cancel-dialog').onclick = () =>
  $('#stream-dialog').close();
/* ===== cycle 30: multi-stream (companion) capture; docs/cycle30-multi-capture.md section 7, docs/cycle30-wp2-implementation.md =====
   A group is N ordinary recordings that share a start instant and one Stop. The UI only talks to POST /api/capture,
   /api/capture/trigger, /api/capture/stop, DELETE /api/capture/trigger and GET /api/capture/capabilities (section 6).
   Everything between the C30-MODEL markers is pure (no DOM access): tests/cycle30/ui runs it with node against a fake API. */
/* C30-MODEL:BEGIN */
// esc() leaves double quotes alone (it only fills text nodes); attribute values need them escaped.
const escA = (v) => esc(v).replace(/"/g, '&quot;');
const CAP_LABELS = ['Source', 'Output', 'Encoder in', 'Encoder out', 'Primary', 'Backup'];
const CAP_RESERVE = 2 * 1024 ** 3; // the server stops recordings below 2 GiB free
const capGroup = { main: '', label: '', companions: [], watch: 'main', onStop: 'stop_all', open: false, query: '', active: -1, free: null, freeLabel: 'Captures' };
let captureCaps = null; // GET /api/capture/capabilities; null = the server cannot record groups, so the control stays hidden
let capSession = 0;
const capSupportsGroups = (caps) => !!caps && caps.groups === true;
const capMax = (caps) => Math.min(8, Math.max(2, Math.floor(+caps?.max_members || 4)));
async function loadCaptureCaps(apiFn) {
  try {
    const caps = await apiFn('/api/capture/capabilities');
    return capSupportsGroups(caps) ? caps : null;
  } catch (e) {
    return null; // 404 on an old server (or any failure): single captures only
  }
}
async function loadCaptureFree(apiFn) {
  try {
    const disks = (await apiFn('/api/health')).disks || [];
    const d = disks.find((x) => /capture/i.test(x.label || '')) || null;
    return d && Number.isFinite(d.free_bytes) ? { bytes: d.free_bytes, label: d.label } : null;
  } catch (e) {
    return null;
  }
}
const capBitrate = (s) => +(s?.metrics?.bitrate_bps || 0);
const capBufferS = (s) => +(s?.capture_seconds ?? 60);
const capIsMpts = (s) => /^MPTS/.test(s?.thumbnail?.reason || '');
// One row of the companion picker: blocking reasons disable the row, notes are informational (section 7.1).
function companionOption(s, ctx) {
  const reasons = [], notes = [];
  if (ctx.chosen.includes(s.id)) reasons.push('already added');
  else if (ctx.chosen.length >= ctx.max) reasons.push(`a group can have at most ${ctx.max} streams`);
  let state = s.status === 'running' ? 'running' : s.status === 'disabled' ? 'disabled' : 'not running';
  if (s.recording) state = 'recording now';
  if (state === 'disabled' || state === 'not running') reasons.unshift('not running');
  if (s.recording) reasons.unshift('recording now');
  const buf = capBufferS(s), mainBuf = ctx.mainBuffer;
  if (!reasons.length) {
    if (buf < mainBuf) notes.push(`buffer ${buf} s: “before” limited to ${buf} s`);
    if (ctx.mainMpts != null && capIsMpts(s) !== ctx.mainMpts)
      notes.push('MPTS vs SPTS: fine for side-by-side; the Inspector compares one program at a time');
    if (!capBitrate(s)) notes.push('no bitrate yet: size estimate excludes this stream');
    if (s.trigger) notes.push('has an armed trigger');
  }
  return { id: s.id, name: s.name || s.id, url: s.url || '', bitrate: capBitrate(s), state, disabled: reasons.length > 0, reason: reasons[0] || '', notes };
}
function companionOptions(streams, grp, caps, query) {
  const main = streams.find((s) => s.id === grp.main);
  const ctx = {
    chosen: [grp.main, ...grp.companions.map((c) => c.stream_id)], max: capMax(caps),
    mainBuffer: capBufferS(main), mainMpts: main ? capIsMpts(main) : null,
  };
  const q = String(query || '').trim().toLowerCase();
  return streams
    .filter((s) => s.id !== grp.main && (!q || `${s.name} ${s.id} ${s.url}`.toLowerCase().includes(q)))
    .map((s) => companionOption(s, ctx))
    .sort((a, b) => a.disabled - b.disabled || a.name.localeCompare(b.name));
}
// Rolling buffer shared by the group: "before" and the prepend cannot be longer than the shortest member buffer.
const groupRollingS = (streams, grp) =>
  Math.min(...[grp.main, ...grp.companions.map((c) => c.stream_id)].map((id) => capBufferS(streams.find((s) => s.id === id))));
function groupEstimate(members, opts) {
  const withRate = members.filter((s) => capBitrate(s) > 0), bps = withRate.reduce((n, s) => n + capBitrate(s), 0);
  const est = { n: members.length, bps, perHour: (bps / 8) * 3600, missing: members.filter((s) => !capBitrate(s)).map((s) => s.name || s.id), bytes: null, needed: null, available: null, over: false };
  if (opts.mode === 'record' && opts.durationS > 0) {
    est.bytes = (bps / 8) * (opts.durationS + (opts.includeBuffer ? opts.rollingS : 0));
    if (opts.freeBytes != null) {
      est.needed = est.bytes;
      est.available = Math.max(0, opts.freeBytes - CAP_RESERVE);
      est.over = est.bytes > est.available;
    }
  }
  return est;
}
const capDur = (s) => (s >= 3600 ? `${+(s / 3600).toFixed(2)} h` : s >= 120 ? `${+(s / 60).toFixed(1)} min` : `${+s.toFixed(1)} s`);
function groupSummary(est, opts) {
  const free = opts.freeBytes != null ? ` · ${fmtBytes(opts.freeBytes)} free on ${opts.freeLabel || 'Captures'}` : '';
  const miss = est.missing.length ? ` · size estimate excludes ${est.missing.join(', ')}` : '';
  if (est.over)
    return { over: true, text: `About ${fmtBytes(est.needed)} needed, ${fmtBytes(est.available)} free: shorten the duration or remove a stream` };
  const head = `${est.n} streams`;
  let text;
  if (opts.mode === 'record' && est.bytes != null) text = `${head} · ${capDur(opts.durationS)} · about ${fmtBytes(est.bytes)} in total`;
  else if (opts.mode === 'buffer') text = `${head} · the last ${opts.rollingS} s of every stream`;
  else text = `${head} · about ${fmtBytes(est.perHour)} per hour (${fmtRate(est.bps)})`;
  return { over: false, text: text + free + miss };
}
function submitText(mode, n) {
  if (!(n > 1)) return { trigger: 'Arm trigger', buffer: 'Save snapshot' }[mode] || 'Start';
  return { trigger: `Arm trigger on ${n} streams`, buffer: `Save ${n} snapshots` }[mode] || `Start ${n} recordings`;
}
// Extra request fields. No companion = {}: the single-capture request stays byte for byte what it was before cycle 30.
function captureGroupFields(mode, grp) {
  if (!grp.companions.length) return {};
  const out = { companions: grp.companions.map((c) => ({ stream_id: c.stream_id, ...(c.label ? { label: c.label } : {}) })) };
  if (grp.label) out.label = grp.label;
  if (mode === 'trigger') out.group = { watch: grp.watch, on_member_stop: grp.onStop };
  else if (mode !== 'buffer') out.group = { on_member_stop: grp.onStop };
  return out;
}
// Everything the dialog shows for the current state (rendered by renderCaptureGroup; tested without a DOM).
function captureGroupView(grp, streams, caps, form) {
  const n = grp.companions.length + 1, grouped = grp.companions.length > 0;
  const members = [grp.main, ...grp.companions.map((c) => c.stream_id)].map((id) => streams.find((s) => s.id === id) || { id, name: id });
  const rollingS = grouped ? groupRollingS(streams, grp) : capBufferS(members[0]);
  const est = groupEstimate(members, { mode: form.mode, durationS: form.durationS, includeBuffer: form.includeBuffer, rollingS, freeBytes: grp.free?.bytes ?? null });
  const sum = grouped ? groupSummary(est, { mode: form.mode, durationS: form.durationS, rollingS, freeBytes: grp.free?.bytes ?? null, freeLabel: grp.free?.label }) : { text: '', over: false };
  const max = capMax(caps);
  return {
    supported: capSupportsGroups(caps), grouped, n, rollingS, summary: sum.text, over: sum.over,
    submit: submitText(form.mode, n),
    submitDisabled: grouped && sum.over,
    showOnStop: grouped && form.mode !== 'buffer',
    showWatch: grouped && form.mode === 'trigger',
    showNote: grouped,
    addDisabled: n >= max,
    addText: n >= max ? `A group can have at most ${max} streams` : '+ Add companion stream',
    mainName: members[0].name,
  };
}
// Keyboard model of the picker (ARIA 1.2 combobox with a listbox popup). Returns the action to apply or null.
function nextEnabled(options, from, dir) {
  const len = options.length;
  for (let i = 1; i <= len; i++) {
    const idx = (((from + dir * i) % len) + len) % len;
    if (!options[idx].disabled) return idx;
  }
  return -1;
}
function pickerKey(key, st) {
  if (key === 'ArrowDown' || key === 'ArrowUp') {
    const idx = nextEnabled(st.options, st.active < 0 && key === 'ArrowDown' ? -1 : st.active < 0 ? 0 : st.active, key === 'ArrowDown' ? 1 : -1);
    return idx < 0 ? null : { type: 'move', index: idx };
  }
  if (key === 'Enter') return st.active >= 0 && st.options[st.active] && !st.options[st.active].disabled ? { type: 'add', id: st.options[st.active].id } : { type: 'none' };
  if (key === 'Escape') return { type: 'close' };
  if (key === 'Backspace' && !st.query && st.chips > 0) return { type: 'removeLast' };
  return null;
}
const capOptionName = (o) => `${o.name}, ${o.url}${o.bitrate ? ', ' + fmtRate(o.bitrate) : ''}, ${o.state}${o.reason && o.reason !== o.state ? ': ' + o.reason : ''}${o.notes.length ? '. ' + o.notes.join('; ') : ''}`;
function pickerHtml(options, active, listId) {
  if (!options.length) return '<li class="cs-empty" role="presentation">No input matches.</li>';
  return options
    .map(
      (o, i) =>
        `<li role="option" id="${listId}-${i}" class="cs-opt${o.disabled ? ' disabled' : ''}${i === active ? ' active' : ''}" data-cs-id="${escA(o.id)}" aria-selected="${i === active}"${o.disabled ? ' aria-disabled="true"' : ''} aria-label="${escA(capOptionName(o))}"><span class="cs-opt-name">${esc(o.name)}</span><span class="cs-opt-url mono">${esc(o.url)}</span><span class="cs-opt-rate mono">${o.bitrate ? esc(fmtRate(o.bitrate)) : '—'}</span><span class="cs-opt-state${o.state === 'running' ? ' ok' : ''}">${esc(o.state)}</span>${o.reason && o.reason !== o.state ? `<span class="cs-opt-note bad">${esc(o.reason)}</span>` : ''}${o.notes.map((t) => `<span class="cs-opt-note">${esc(t)}</span>`).join('')}</li>`,
    )
    .join('');
}
function chipsHtml(grp, streams) {
  const name = (id) => streams.find((s) => s.id === id)?.name || id;
  const row = (id, label, main) =>
    `<li class="cs-chip${main ? ' cs-main' : ''}"><span class="cs-chip-name">${esc(name(id))}${main ? ' <small>main stream</small>' : ''}</span><input class="cs-label" data-cs-label="${main ? '' : esc(id)}" list="cs-label-list" maxlength="32" autocomplete="off" aria-label="Label for ${esc(name(id))}" placeholder="Label (default: input name)" value="${escA(label)}">${main ? '<span class="cs-fixed"></span>' : `<button type="button" class="cs-remove icon" data-cs-remove="${escA(id)}" aria-label="Remove companion ${esc(name(id))}" title="Remove">×</button>`}</li>`;
  return row(grp.main, grp.label, true) + grp.companions.map((c) => row(c.stream_id, c.label || '', false)).join('');
}
// ---- the Group captures strip of the overview (section 7.2)
function groupStripModel(streams) {
  const byId = new Map(streams.map((s) => [s.id, s]));
  const groups = new Map();
  for (const s of streams) {
    const act = s.recording?.group || s.trigger?.group;
    if (!act) continue;
    const kind = s.recording?.group ? 'rec' : 'armed';
    let g = groups.get(act.id);
    if (!g) {
      g = { id: act.id, name: act.name || '', reference: act.reference || '', kind, size: act.size || 0, onStop: act.on_member_stop || 'stop_all', t0: act.t0 || null, elapsed_s: null, duration_s: null, bytes: 0, fired: 0, ids: new Set(), members: [] };
      groups.set(act.id, g);
    }
    if (kind === 'rec') g.kind = 'rec';
    (act.siblings || []).forEach((id) => g.ids.add(id));
    g.ids.add(s.id);
    g.size = Math.max(g.size, act.size || 0);
  }
  for (const g of groups.values()) {
    const items = [...g.ids].map((id) => {
      const s = byId.get(id) || { id, name: id };
      const act = s.recording?.group?.id === g.id ? s.recording.group : s.trigger?.group?.id === g.id ? s.trigger.group : s.last_recording?.group?.id === g.id ? s.last_recording.group : null;
      return { s, act };
    });
    g.size = Math.max(g.size, items.length);
    items.sort((a, b) => (a.act?.index ?? 99) - (b.act?.index ?? 99) || String(a.s.name).localeCompare(String(b.s.name)));
    for (const { s, act } of items) {
      const rec = s.recording?.group?.id === g.id ? s.recording : null, trg = s.trigger?.group?.id === g.id ? s.trigger : null;
      if (rec) {
        g.bytes += rec.bytes || 0;
        if (g.elapsed_s == null || (act?.index ?? 1) === 0) { g.elapsed_s = rec.elapsed_s; g.duration_s = rec.duration_s; }
      }
      if (trg) g.fired = Math.max(g.fired, trg.fired || 0);
      if (!g.name && act?.name) g.name = act.name;
      let word, tone = 'ok';
      if (rec) {
        const noData = rec.no_data_s > 2 ? `no data for ${Math.round(rec.no_data_s)} s` : s.status && s.status !== 'running' ? (s.status === 'reconnecting' ? 'no data (reconnecting)' : s.status) : '';
        word = noData || 'recording';
        if (noData) tone = 'warn';
      } else if (g.kind === 'armed') {
        if (trg) word = /follow/i.test(act?.role || trg.group?.role || '') ? 'follows' : 'watching';
        else { word = 'not armed (restarted)'; tone = 'bad'; }
      } else {
        const why = s.last_recording?.group?.id === g.id ? s.last_recording.reason || 'stopped' : 'not recording';
        word = `stopped: ${why}${/others/.test(why) ? '' : g.onStop === 'continue' ? ' — the others keep recording' : ' — the others were stopped too'}`;
        tone = 'bad';
      }
      g.members.push({ id: s.id, name: s.name || s.id, label: act?.label || '', index: act?.index ?? null, bitrate: capBitrate(s), bytes: rec?.bytes ?? null, word, tone });
    }
    delete g.ids;
  }
  return [...groups.values()].sort((a, b) => String(a.id).localeCompare(String(b.id)));
}
function groupStripHtml(groups) {
  return groups
    .map((g) => {
      const title = esc(g.name || `Group of ${g.size}`) + (g.reference ? ` <span class="badge">${esc(g.reference)}</span>` : '');
      const head =
        g.kind === 'rec'
          ? `<span class="rec-dot" aria-hidden="true"></span><b>REC</b> <span class="gc-name">${title}</span> <span class="mono">${esc(fmtSec(g.elapsed_s ?? 0).slice(0, 8))}${g.duration_s ? ' / ' + esc(fmtSec(g.duration_s).slice(0, 8)) : ' (until stopped)'}</span> <span>${g.size} streams</span> <span class="mono">${esc(fmtBytes(g.bytes))}</span>`
          : `<span class="arm-dot" aria-hidden="true"></span><b>ARMED</b> <span class="gc-name">${title}</span> <span>${g.size} streams</span>${g.fired ? ` <span>fired ${g.fired}×</span>` : ''}`;
      const btn = g.kind === 'rec' ? `<button type="button" class="danger" data-group-act="stop-group" data-group="${escA(g.id)}">■ Stop all</button>` : `<button type="button" data-group-act="disarm-group" data-group="${escA(g.id)}">Disarm all</button>`;
      return `<article class="gc-group" data-group="${escA(g.id)}"><div class="gc-head">${head}${btn}</div><ul class="gc-members">${g.members
        .map(
          (m) =>
            `<li class="gc-member tone-${m.tone}"><span class="gc-line1"><b class="gc-label">${esc(m.label || '—')}</b> <span class="gc-input">${esc(m.name)}</span></span><span class="gc-line2"><span class="mono">${m.bitrate ? esc(fmtRate(m.bitrate)) : '—'}</span> <span class="mono">${m.bytes != null ? esc(fmtBytes(m.bytes)) : ''}</span> <span class="gc-state">${esc(m.word)}</span></span></li>`,
        )
        .join('')}</ul></article>`;
    })
    .join('');
}
// "Group saved: 2 files (640 MiB); analyses #1, #2 started" from a group stop / buffer response (section 6.2).
function groupSavedText(r) {
  const members = r?.group?.members || [];
  if (!members.length) return null;
  const bytes = members.reduce((n, m) => n + (m.bytes || 0), 0), ids = members.map((m) => m.analysis_id).filter(Boolean);
  return `Group saved: ${members.length} files${bytes ? ` (${fmtBytes(bytes)})` : ''}${ids.length ? `; analys${ids.length === 1 ? 'is' : 'es'} ${ids.map((i) => '#' + i).join(', ')} started` : ''}`;
}
const groupNote = (g) => (g ? ` · group ${esc(g.name || g.id)} (${g.label ? esc(g.label) + ', ' : ''}${(g.index ?? 0) + 1} of ${g.size})` : '');
// ---- files of a group: report line, Inspector hint, TS Analyzer bar, delete
const runningGroupIds = (streams) => new Set(streams.map((s) => s.recording?.group?.id).filter(Boolean));
function reportGroupLine(file, files) {
  const g = file && fileGroup(file);
  if (!g) return '';
  const sib = groupSiblings(files, g).filter((f) => f.path !== file.path);
  const other = sib[0];
  const missing = g.members.filter((m) => m.name !== file.name && !files.some((f) => f.name === m.name));
  const idx = g.index != null && g.size ? `${g.label ? esc(g.label) + ', ' : ''}${g.index + 1} of ${g.size}` : g.label ? esc(g.label) : '';
  return `<p class="muted-text group-line">Part of group <b>${esc(g.name || g.id)}</b>${idx ? ` (${idx})` : ''}${other ? ` · sibling: <span class="mono">${esc(other.name)}</span> <button type="button" class="linklike" data-group-report="${escA(other.path)}">open report</button> <button type="button" class="linklike" data-group-both="${escA(file.path)}">open both in Video Inspector</button>` : ''}${missing.length ? ` · <span class="muted-text">${missing.map((m) => esc(m.label || m.name) + ' deleted').join(', ')}</span>` : ''}</p>`;
}
function inspectorSiblingHint(file, side, src) {
  const g = file && fileGroup(file);
  if (!g) return '';
  const otherSide = side === 'a' ? 'b' : 'a', loaded = src[otherSide]?.path;
  const sib = groupSiblings(state.files, g).find((f) => f.path !== file.path && f.path !== loaded);
  if (!sib) return '';
  const sg = fileGroup(sib);
  return `<br><span class="group-hint">Sibling: <span class="mono">${esc(sib.name)}</span>${sg?.label ? ` (${esc(sg.label)})` : ''} · <a href="#" data-load-sib="${otherSide}" data-path="${escA(sib.path)}">Load as ${otherSide.toUpperCase()}</a></span>`;
}
function analyzeGroupBarHtml(file, files, running) {
  const g = file && fileGroup(file);
  if (!g) return '';
  const sib = groupSiblings(files, g);
  const live = running.has(g.id);
  return `<span class="gb-text">${esc(groupHeaderText(files, g))}${g.label ? ` · this file: ${esc(g.label)}` : ''}</span> <button type="button" data-group-both="${escA(file.path)}"${sib.length < 2 ? ' disabled title="The other file of this group is not available"' : ''}>Open both in Video Inspector</button> <button type="button" data-group-delete="${escA(file.path)}"${live ? ' disabled title="The group is still recording"' : ''}>Delete group…</button>`;
}
// Delete one request per file, in order, after one confirmation (no new endpoint, section 4.5).
async function deleteFilesOneByOne(files, apiFn) {
  const done = [], failed = [];
  let bytes = 0;
  for (const f of files) {
    try {
      const r = await apiFn(f.delete_api || '/api/capture', { method: 'DELETE', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ path: f.path }) });
      done.push(f.name);
      bytes += r?.bytes || 0;
    } catch (e) {
      failed.push({ name: f.name, error: e.message });
    }
  }
  return { done, failed, bytes };
}
function deleteSummary(r) {
  if (!r.failed.length) return `Deleted ${r.done.length} file${r.done.length === 1 ? '' : 's'} (${fmtBytes(r.bytes)})`;
  return `${r.done.length} deleted, ${r.failed.length} refused: ${[...new Set(r.failed.map((f) => f.error))].join('; ')}`;
}
/* C30-MODEL:END */

// ---- DOM glue for the model above
function captureFormValues() {
  const f = $('#capture-form').elements;
  const unit = +f.unit.value || 1;
  return { mode: f.mode.value, durationS: +f.duration.value * unit, includeBuffer: !!f.include_buffer.checked };
}
function renderCaptureGroup() {
  const box = $('#capture-streams'), view = captureGroupView(capGroup, state.streams, captureCaps, captureFormValues());
  box.classList.toggle('hidden', !view.supported);
  $('#cs-group').classList.toggle('hidden', !view.grouped);
  $('#cs-summary').classList.toggle('hidden', !view.grouped);
  $('#cs-summary').textContent = view.summary;
  $('#cs-summary').classList.toggle('over', view.over);
  const add = $('#cs-add');
  add.disabled = view.addDisabled;
  add.textContent = view.addText;
  $('#cs-onstop').classList.toggle('hidden', !view.showOnStop);
  $('#cs-watch').classList.toggle('hidden', !view.showWatch);
  $('#cs-note').classList.toggle('hidden', !view.showNote);
  $('#cs-watch-main-name').textContent = view.mainName;
  const form = $('#capture-form').elements;
  form.cs_onstop.value = capGroup.onStop;
  form.cs_watch.value = capGroup.watch;
  const submit = $('#capture-submit');
  submit.textContent = view.submit;
  submit.disabled = view.submitDisabled;
  if (view.grouped) {
    $('#capture-buffer').textContent = view.rollingS;
    form.t_pre.max = view.rollingS;
    if (+form.t_pre.value > view.rollingS) form.t_pre.value = view.rollingS;
  }
}
function renderCaptureChips() {
  $('#cs-chips').innerHTML = chipsHtml(capGroup, state.streams);
  renderCaptureGroup();
}
function renderCapturePicker() {
  const options = companionOptions(state.streams, capGroup, captureCaps, capGroup.query);
  capGroup.options = options;
  if (capGroup.active >= options.length || (options[capGroup.active] && options[capGroup.active].disabled)) capGroup.active = -1;
  $('#cs-list').innerHTML = pickerHtml(options, capGroup.active, 'cs-opt');
  const search = $('#cs-search');
  search.setAttribute('aria-expanded', capGroup.open ? 'true' : 'false');
  if (capGroup.active >= 0) search.setAttribute('aria-activedescendant', `cs-opt-${capGroup.active}`);
  else search.removeAttribute('aria-activedescendant');
  $('#cs-picker').classList.toggle('hidden', !capGroup.open);
  $('#cs-add').setAttribute('aria-expanded', capGroup.open ? 'true' : 'false');
  const sel = $('#cs-list .active');
  if (sel && sel.scrollIntoView) sel.scrollIntoView({ block: 'nearest' });
}
function setPickerOpen(open, focus) {
  capGroup.open = open;
  if (!open) { capGroup.query = ''; $('#cs-search').value = ''; capGroup.active = -1; }
  renderCapturePicker();
  if (focus === 'search') $('#cs-search').focus();
  else if (focus === 'add') $('#cs-add').focus();
}
function addCompanion(id) {
  const o = capGroup.options?.find((x) => x.id === id);
  if (!o || o.disabled) return;
  capGroup.companions.push({ stream_id: id, label: '' });
  capGroup.query = '';
  $('#cs-search').value = '';
  capGroup.active = -1;
  const full = capGroup.companions.length + 1 >= capMax(captureCaps);
  renderCaptureChips();
  if (full) setPickerOpen(false, 'add');
  else { renderCapturePicker(); $('#cs-search').focus(); }
}
function removeCompanion(id) {
  capGroup.companions = capGroup.companions.filter((c) => c.stream_id !== id);
  renderCaptureChips();
  if (capGroup.open) renderCapturePicker();
  (capGroup.open ? $('#cs-search') : $('#cs-add')).focus();
}
function captureGroupOpen(id) {
  Object.assign(capGroup, { main: id, label: '', companions: [], watch: 'main', onStop: 'stop_all', open: false, query: '', active: -1, free: null, options: [] });
  captureCaps = null;
  $('#cs-search').value = '';
  $('#cs-chips').innerHTML = '';
  renderCaptureGroup();
  const token = ++capSession;
  loadCaptureCaps(api).then(async (caps) => {
    if (token !== capSession) return;
    captureCaps = caps;
    if (caps) {
      const free = await loadCaptureFree(api);
      if (token !== capSession) return;
      capGroup.free = free ? { bytes: free.bytes, label: free.label } : null;
    }
    renderCaptureChips();
    renderCapturePicker();
  });
}
$('#cs-add').onclick = () => setPickerOpen(!capGroup.open, capGroup.open ? 'add' : 'search');
$('#cs-search').addEventListener('input', (e) => {
  capGroup.query = e.target.value;
  capGroup.active = -1;
  renderCapturePicker();
});
$('#cs-search').addEventListener('keydown', (e) => {
  const act = pickerKey(e.key, { options: capGroup.options || [], active: capGroup.active, query: capGroup.query, chips: capGroup.companions.length });
  if (e.key === 'Enter' || e.key === 'Escape') e.preventDefault(); // Enter must not submit the form; Escape closes the list, not the dialog
  if (e.key === 'Escape') e.stopPropagation();
  if (!act) return;
  if (act.type === 'move') { e.preventDefault(); capGroup.active = act.index; renderCapturePicker(); }
  else if (act.type === 'add') addCompanion(act.id);
  else if (act.type === 'close') setPickerOpen(false, 'add');
  else if (act.type === 'removeLast') removeCompanion(capGroup.companions[capGroup.companions.length - 1].stream_id);
});
$('#cs-list').addEventListener('mousedown', (e) => e.preventDefault()); // keep focus in the search box
$('#cs-list').addEventListener('click', (e) => {
  const li = e.target.closest('[data-cs-id]');
  if (li && !li.classList.contains('disabled')) addCompanion(li.dataset.csId);
});
$('#cs-chips').addEventListener('input', (e) => {
  if (!e.target.classList.contains('cs-label')) return;
  const id = e.target.dataset.csLabel;
  if (!id) capGroup.label = e.target.value.trim();
  else { const c = capGroup.companions.find((x) => x.stream_id === id); if (c) c.label = e.target.value.trim(); }
});
$('#cs-chips').addEventListener('click', (e) => {
  const b = e.target.closest('[data-cs-remove]');
  if (b) removeCompanion(b.dataset.csRemove);
});
$('#capture-form').addEventListener('change', (e) => {
  if (e.target.name === 'cs_onstop') capGroup.onStop = e.target.value;
  if (e.target.name === 'cs_watch') capGroup.watch = e.target.value;
});
$('#capture-form').addEventListener('input', () => { if (capGroup.companions.length) renderCaptureGroup(); });
$('#capture-dialog').addEventListener('close', () => { capSession++; });
$('#cs-label-list').innerHTML = CAP_LABELS.map((l) => `<option value="${esc(l)}">`).join('');

// ---- Group captures strip and group actions
let groupLiveSignature = '';
function renderGroupStrip() {
  const groups = groupStripModel(state.streams), box = $('#group-captures');
  box.classList.toggle('hidden', !groups.length);
  $('#group-captures-body').innerHTML = groupStripHtml(groups);
  const signature = groups.map((g) => `${g.id}:${g.members.map((m) => m.word).join('|')}`).join(';');
  if (signature !== groupLiveSignature) {
    $('#group-live').textContent = groups.map((g) => `${g.name || 'Group'}: ${g.members.map((m) => `${m.label || m.name} ${m.word}`).join(', ')}`).join('. ');
    groupLiveSignature = signature;
  }
}
const streamGroupId = (s) => s?.recording?.group?.id || s?.trigger?.group?.id || null;
function toastAction(text, label, fn) {
  const e = $('#toast');
  e.textContent = text + ' ';
  const b = document.createElement('button');
  b.type = 'button';
  b.textContent = label;
  b.onclick = () => { e.style.display = 'none'; fn(); };
  e.appendChild(b);
  e.style.display = 'block';
  clearTimeout(toast.t);
  toast.t = setTimeout(() => (e.style.display = 'none'), 12000);
}
async function groupAction(act, gid) {
  const post = (method, path) => api(path, { method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ group_id: gid }) });
  if (act === 'disarm-group' || act === 'stop-disarm-group') {
    await post('DELETE', '/api/capture/trigger');
    if (act === 'disarm-group') {
      toast('Group trigger disarmed');
      await refresh();
      setTimeout(refresh, 1000);
      return;
    }
  }
  const r = await post('POST', '/api/capture/stop');
  const text = groupSavedText(r) || `Recording saved: ${r.name} (${fmtBytes(r.bytes)})`;
  const names = (r.group?.members || []).map((m) => m.name);
  await refresh();
  await loadFiles();
  await loadAnalyses();
  const files = names.map((n) => state.files.find((f) => f.name === n)).filter(Boolean);
  if (files.length > 1) toastAction(text + (act === 'stop-disarm-group' ? '; trigger disarmed' : ''), 'Open both in Video Inspector', () => openGroupInInspector(files));
  else toast(text);
}
$('#group-captures').addEventListener('click', async (e) => {
  const b = e.target.closest('[data-group-act]');
  if (!b) return;
  b.disabled = true;
  try { await groupAction(b.dataset.groupAct, b.dataset.group); } catch (x) { toast(x.message); b.disabled = false; }
});
async function openGroupInInspector(files) {
  const [a, b] = files;
  if (!a || !b) return toast('The other file of this group is no longer available');
  Insp.offsets = { a: 0, b: 0 };
  Insp.offsetMap = null;
  try {
    await Insp.open('a', a.path);
    await Insp.open('b', b.path);
    toast('Both files are loaded as A and B with offset 0. Use Alignment to auto-align them.');
  } catch (x) { toast(x.message); }
}
function renderAnalyzeGroupBar(file) {
  const bar = $('#analyze-group');
  if (!bar) return;
  const html = analyzeGroupBarHtml(file, state.files, runningGroupIds(state.streams));
  bar.classList.toggle('hidden', !html);
  bar.innerHTML = html;
  wireGroupLinks(bar);
}
function wireGroupLinks(root) {
  const fileAt = (path) => state.files.find((f) => f.path === path);
  root.querySelectorAll('[data-group-both]').forEach((b) => (b.onclick = () => { const f = fileAt(b.dataset.groupBoth); if (f) openGroupInInspector(groupSiblings(state.files, fileGroup(f))); }));
  root.querySelectorAll('[data-group-report]').forEach((b) => (b.onclick = () => { show('analysis'); analyzePath(b.dataset.groupReport); }));
  root.querySelectorAll('[data-group-delete]').forEach((b) => (b.onclick = () => { const f = fileAt(b.dataset.groupDelete); if (f) deleteGroupFlow(f, true); }));
  root.querySelectorAll('[data-load-sib]').forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); Insp.open(a.dataset.loadSib, a.dataset.path).catch((x) => toast(x.message)); }));
}
function askGroupDelete(file, sib, groupOnly) {
  const g = fileGroup(file), n = sib.length, dlg = $('#group-delete-dialog');
  $('#gd-title').textContent = groupOnly ? 'Delete group' : 'Delete a group file';
  $('#gd-text').textContent = groupOnly ? `Delete all ${n} files of the group "${g.name || g.id}"?` : `This file is one of ${n} in the group "${g.name || g.id}". Delete only this file, or all ${n} files?`;
  $('#gd-note').textContent = `${sib.map((f) => f.name).join(', ')} (${fmtBytes(sib.reduce((t, f) => t + (f.size || 0), 0))}). This cannot be undone. Saved analysis reports are kept.`;
  $('#gd-one').classList.toggle('hidden', !!groupOnly);
  $('#gd-all').textContent = `Delete all ${n} files`;
  return new Promise((resolve) => {
    let answer = null;
    const done = (v) => { answer = v; dlg.close(); };
    $('#gd-one').onclick = () => done('one');
    $('#gd-all').onclick = () => done('all');
    $('#gd-cancel').onclick = () => done(null);
    dlg.addEventListener('close', () => resolve(answer), { once: true });
    dlg.showModal();
    $('#gd-cancel').focus();
  });
}
async function deleteGroupFlow(file, groupOnly) {
  const g = fileGroup(file), sib = groupSiblings(state.files, g);
  if (runningGroupIds(state.streams).has(g.id)) return toast('This group is still recording');
  const choice = await askGroupDelete(file, sib, groupOnly);
  if (!choice) return;
  const list = (choice === 'all' ? sib : [file]).filter((f) => f.delete_api || f.deletable);
  if (!list.length) return toast('These files cannot be deleted from here');
  toast(deleteSummary(await deleteFilesOneByOne(list, api)));
  await loadFiles();
}
/* ===== end of cycle 30 block ===== */

$('#close-capture').onclick = $('#cancel-capture').onclick = () =>
  $('#capture-dialog').close();
function updateCaptureMode() {
  const mode = $('#capture-form').elements.mode.value;
  $('#trigger-fields').classList.toggle('hidden', mode !== 'trigger');
  $$('#capture-form [data-for]').forEach((e) =>
    e.classList.toggle('hidden', !e.dataset.for.split(' ').includes(mode)),
  );
  $('#capture-submit').textContent =
    { trigger: 'Arm trigger', buffer: 'Save snapshot' }[mode] || 'Start';
  renderCaptureGroup(); // cycle 30: companion fields and "Start N recordings"
}
$$('#capture-form input[name="mode"]').forEach(
  (r) => (r.onchange = updateCaptureMode),
);
$('#capture-form').onsubmit = async (e) => {
  e.preventDefault();
  const f = new FormData(e.target),
    id = e.target.dataset.id,
    mode = f.get('mode'),
    analyze = f.has('analyze'),
    meta = {
      title: f.get('m_title'),
      reference: f.get('m_reference'),
      description: f.get('m_description'),
    };
  if (mode === 'trigger') {
    const body = {
      stream_id: id,
      meta,
      scte35: f.has('t_scte35'),
      scte35_commands: f.getAll('t_commands'),
      packet_loss: f.has('t_loss'),
      alarm: f.has('t_alarm'),
      alarm_priority: +f.get('t_priority'),
      alarm_codes: String(f.get('t_codes') || '')
        .split(/[\s,]+/)
        .filter(Boolean),
      pre_s: +f.get('t_pre'),
      post_s: +f.get('t_post') * +f.get('t_unit'),
      analyze,
      rearm: f.has('t_rearm'),
      cooldown_s: +f.get('t_cooldown') || 0,
      ...captureGroupFields('trigger', capGroup),
    };
    try {
      const t = await api('/api/capture/trigger', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      });
      $('#capture-dialog').close();
      toast(`Trigger armed${t.group ? ` on ${t.group.members?.length || capGroup.companions.length + 1} streams` : ''}: ${triggerText(t)}`);
      await refresh();
    } catch (x) {
      toast(x.message);
    }
    return;
  }
  const body = { stream_id: id, analyze, meta };
  if (mode === 'buffer') body.mode = 'buffer';
  else
    Object.assign(body, {
      mode: 'record',
      include_buffer: f.has('include_buffer'),
      duration_s:
        mode === 'record' ? +f.get('duration') * +f.get('unit') : null,
    });
  Object.assign(body, captureGroupFields(mode, capGroup));
  try {
    const r = await api('/api/capture', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    $('#capture-dialog').close();
    if (mode === 'buffer') {
      toast(
        r.group?.members?.length
          ? groupSavedText(r).replace('Group saved', 'Group snapshot saved')
          : `Buffer saved${r.analysis_id ? `; analysis #${r.analysis_id} started` : ''}`,
      );
      if (r.analysis_id) show('analysis');
      await loadAnalyses();
      await loadFiles();
    } else {
      toast(
        r.group?.members?.length
          ? `Group recording started on ${r.group.members.length} streams${r.duration_s ? ` for ${fmtSec(r.duration_s).slice(0, 8)}` : ' — press Stop all to finish'}`
          : `Recording ${r.name} started${r.duration_s ? ` for ${fmtSec(r.duration_s).slice(0, 8)}` : ' — press Stop on the card to finish'}`,
      );
      await refresh();
    }
  } catch (x) {
    toast(x.message);
  }
};
$('#stream-form').onsubmit = async (e) => {
  e.preventDefault();
  const f = new FormData(e.target),
    d = Object.fromEntries(f),
    editing = e.target.dataset.mode === 'edit';
  const expectedMbps = d.expected_mbps.trim() === '' ? 0 : +d.expected_mbps;
  if (!Number.isFinite(expectedMbps) || expectedMbps < 0)
    return toast('Expected bitrate must be 0, blank, or a positive Mb/s value');
  const body = {
    id: d.id,
    name: d.name.trim(),
    url: d.url.trim(),
    interface: d.interface,
    enabled: f.has('enabled'),
    expected_bitrate_bps: Math.round(expectedMbps * 1e6),
    bitrate_tolerance_percent: +d.bitrate_tolerance_percent,
    capture_seconds: +d.capture_seconds,
    df_limit_ms: +d.df_limit_ms,
    pcr_jitter_limit_ms: +d.pcr_jitter_limit_ms,
    pcr_accuracy_alarm: f.has('pcr_accuracy_alarm'),
    srt_latency_ms: Math.round(+d.srt_latency_ms || 0),
  };
  if (
    e.target.dataset.tr101290 === '1' ||
    d.pcr_repetition_limit_ms !== '40' ||
    d.psi_profile !== 'atsc'
  )
    Object.assign(body, {
      pcr_repetition_limit_ms: +d.pcr_repetition_limit_ms,
      psi_profile: d.psi_profile,
    });
  const proto = /^rist:/i.test(body.url) ? 'rist' : /^srt:/i.test(body.url) ? 'srt' : '';
  Object.assign(body, { link_mode: 'caller', rist_buffer_ms: 0, encryption_bits: 0 });
  if (!proto || d.encryption_bits === 'off') body.passphrase = '';
  if (proto) {
    body.link_mode = d.link_mode;
    if (proto === 'rist') body.rist_buffer_ms = Math.round(+d.rist_buffer_ms || 0);
    if (d.encryption_bits !== 'off') {
      body.encryption_bits = +d.encryption_bits;
      if (d.passphrase) body.passphrase = d.passphrase;
      else if (e.target.dataset.passphraseSet !== '1')
        return toast('Enter the passphrase, or choose Encryption: None');
    }
  }
  if (!editing && state.streams.some((s) => s.id === body.id))
    return toast(
      `An input with ID "${body.id}" already exists; use Edit on its card`,
    );
  try {
    await api('/api/streams', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(body),
    });
    $('#stream-dialog').close();
    toast(`${body.name} ${editing ? 'updated' : 'added'}`);
    await refresh();
  } catch (x) {
    toast(x.message);
  }
};
$('#refresh').onclick = () => refresh();
$('#graph-stream').onchange = () => {
  const input = state.streams.find((x) => x.id === $('#graph-stream').value);
  if (isSrt(input) && LINK_NA.has($('#net-metric').value)) $('#net-metric').value = 'loss_ts_packets';
  loadGraph();
};

function applyStatus(s) {
  state.streams = s.streams;
  STATUS.okAt = Date.now();
  STATUS.serverTime = typeof s.server_time === 'number' ? s.server_time : null;
  if (s.telemetry_window_s) STATUS.telemetryWindow = s.telemetry_window_s;
  if (s.error_window_s) STATUS.errorWindow = s.error_window_s;
  STATUS.error = '';
  STATUS.failures = 0;
  renderStatus();
  renderStale();
}
// The visible "stale data" state (U2): no good /api/status for STALE_AFTER_MS.
function staleText(nowMs = Date.now()) {
  const since = STATUS.okAt || STATUS.startedAt;
  if (nowMs - since <= STALE_AFTER_MS) return '';
  const reason = STATUS.error ? ` Last error: ${STATUS.error}.` : '';
  return STATUS.okAt
    ? `Live data is stale: the last update was at ${fmtClock(new Date(STATUS.okAt))} (${fmtAgo((nowMs - STATUS.okAt) / 1000)} ago). Input states below are from that time.${reason} Retrying every 5 s.`
    : `No live data yet: the server has not answered for ${fmtAgo((nowMs - since) / 1000)}.${reason} Retrying every 5 s.`;
}
function renderStale() {
  const text = staleText(),
    banner = $('#stale-banner');
  if (!banner) return;
  banner.textContent = text;
  banner.classList.toggle('hidden', !text);
  document.body.classList.toggle('stale-data', !!text);
}
// View loaders run beside the status refresh, one at a time each, so a slow view never holds /api/status back (U2).
const loaderBusy = new Set();
function background(name, fn) {
  if (loaderBusy.has(name)) return;
  loaderBusy.add(name);
  Promise.resolve()
    .then(fn)
    .catch((e) => toast(e.message))
    .finally(() => loaderBusy.delete(name));
}
async function refresh() {
  if (!refreshPending) {
    refreshPending = true;
    try {
      applyStatus(await api('/api/status?lite=1'));
    } catch (e) {
      STATUS.error = e.message;
      if (++STATUS.failures === 1) toast(e.message);
      renderStale();
    } finally {
      refreshPending = false;
    }
  }
  if ($('#overview').classList.contains('active') && $('#graph-stream').value)
    background('graph', loadGraph);
  const view = $$('.view.active')[0]?.id;
  if (view === 'alarms') {
    const alarmsLive =
      !state.alarmTimeline ||
      ($('#af-auto').checked && $('#af-range').value === 'last');
    background('alarms', alarmsLive ? loadAlarms : loadFacets);
  } else if (view === 'scte35') background('scte35', () => loadScte());
  else if (view === 'analysis') background('analysis', loadAnalyses);
  else if (view === 'health') background('health', loadHealth);
  else if (view === 'notifications') background('notifications', loadNotifications);
}
setInterval(() => {
  $('#clock').textContent = clockText();
  renderStale();
}, 1000);
setInterval(() => {
  // playback in the Video Inspector pauses the poll only while the Inspector is shown: a video left playing there
  // used to freeze every other view (an input card kept showing ARMED after Disarm)
  if (!document.hidden && !(Insp.playing && $('#inspector').classList.contains('active'))) refresh();
}, 5000);
setInterval(refreshThumbnails, 1000);
Insp.setMode('split');
renderZoneLabels();
refresh();
loadFiles();
loadServerZone();

let importPreview = null,
  healthPending = false;
function resetImportPreview() {
  importPreview = null;
  $('#import-confirm').checked = false;
  $('#import-confirm-label').classList.add('hidden');
  $('#import-preview').classList.add('hidden');
  $('#import-apply').disabled = true;
  $('#import-message').textContent = '';
}
$('#import-close').onclick = () => $('#import-dialog').close();
$('#import-confirm').onchange = () => {
  $('#import-apply').disabled = !$('#import-confirm').checked || !importPreview;
};
$('#export-inputs').onclick = () => {
  if (
    !confirm(
      'Export input settings? URLs can contain SRT passphrases or other credentials. Keep the spreadsheet private.',
    )
  )
    return;
  const link = document.createElement('a');
  link.href = '/api/inputs/export?format=' + $('#export-format').value;
  link.download = 'streaminsight-inputs.' + $('#export-format').value;
  link.click();
};
/* Import inputs (cycle 32): the button opens the file window; the chosen workbook is previewed at once. */
const ImportUpload = UploadButton($('#import-inputs'), $('#import-file'), {
  place: 'Import', expect: 'spreadsheet', multiple: false, drop: $('#import-dialog'),
  onFiles: ([file]) => importOpen(file),
});
$('#import-choose').onclick = () => ImportUpload.open();
$('#import-form').onsubmit = (event) => event.preventDefault();
function importOpen(file) {
  const dialog = $('#import-dialog');
  if (!dialog.open) dialog.showModal();
  resetImportPreview();
  $('#import-file-line').textContent = `${file.name} · ${fmtBytes(file.size)}`;
  const check = UploadKit.check(file, null, { expect: 'spreadsheet', place: 'Import' });
  if (check.block) return ($('#import-message').textContent = check.block);
  runImportPreview(file);
}
async function runImportPreview(file) {
  $('#import-message').textContent = `Checking ${file.name}…`;
  try {
    const result = await api('/api/inputs/import', {
      method: 'POST',
      body: file,
    });
    $('#import-preview').innerHTML =
      `<table><thead><tr><th>Row</th><th>Action</th><th>ID</th><th>Name</th><th>URL</th><th>Interface</th><th>Enabled</th><th>SRT latency</th></tr></thead><tbody>${result.changes
        .map((item) => {
          const c = item.config;
          return `<tr><td>${item.row}</td><td>${esc(item.action)}</td><td>${esc(c.id)}</td><td>${esc(c.name)}</td><td class="wrap">${esc(c.url)}</td><td>${esc(c.interface || 'default')}</td><td>${yesno(c.enabled)}</td><td>${c.srt_latency_ms} ms</td></tr>`;
        })
        .join('')}</tbody></table>`;
    $('#import-preview').classList.remove('hidden');
    if (result.errors.length) {
      $('#import-message').textContent = result.errors
        .map(
          (item) =>
            `${item.row ? 'Row ' + item.row + ': ' : ''}${item.message}`,
        )
        .join('\n');
      return;
    }
    importPreview = result;
    $('#import-message').textContent =
      `${result.changes.filter((item) => item.action === 'add').length} additions · ${result.changes.filter((item) => item.action === 'update').length} updates · ${result.changes.filter((item) => item.action === 'unchanged').length} unchanged`;
    $('#import-confirm-label').classList.remove('hidden');
  } catch (error) {
    $('#import-message').textContent = error.message;
  }
}
$('#import-apply').onclick = async () => {
  if (!importPreview || !$('#import-confirm').checked) return;
  $('#import-apply').disabled = true;
  try {
    const response = await fetch('/api/inputs/apply', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        rows: importPreview.rows,
        revision: importPreview.revision,
        confirmation: 'IMPORT',
      }),
    });
    const result = await response.json();
    if (!response.ok || !result.applied)
      throw new Error(
        result.error ||
          result.errors?.map((item) => item.message).join('; ') ||
          'Import failed',
      );
    $('#import-dialog').close();
    toast('Input list imported.');
    await refresh();
  } catch (error) {
    resetImportPreview();
    $('#import-message').textContent =
      error.message + ' Choose the file again to preview it.';
  }
};

$('#health-refresh').onclick = loadHealth;
$('#health-range').onchange = () => {
  for (const id of ['health-cpu', 'health-memory'])
    delete Chart.specs.get(id)?.zoom;
  loadHealth();
};
$('#health-severity').onchange = () => renderHealthEvents();
let healthEvents = [];
function renderHealthEvents() {
  const level = $('#health-severity').value,
    rank = { critical: 2, warning: 1, info: 0 },
    min = level === 'critical' ? 2 : level === 'warning' ? 1 : 0,
    rows = healthEvents.filter((e) => (rank[e.severity] ?? 0) >= min);
  $('#health-events').innerHTML = rows.length
    ? rows
        .map(
          (e) =>
            `<tr><td class="mono">${esc(fmtTime(e.ts))}</td><td><span class="badge sev-${esc(e.severity)}">${esc(e.severity)}</span></td><td>${esc(e.source)}</td><td class="mono">${esc(e.code)}</td><td class="wrap">${esc(e.message)}</td></tr>`,
        )
        .join('')
    : `<tr><td colspan="5" class="health-good">No ${level === 'all' ? '' : level === 'critical' ? 'critical ' : 'critical or warning '}events in the selected range.</td></tr>`;
}
function healthTime(t, span, full = false) {
  const d = new Date(t * 1000);
  if (full) return fmtClock(d, true);
  // clockOptions() carries the display zone (cycle 18 B)
  if (span > 2 * 86400)
    return d.toLocaleString([], {
      month: 'short',
      day: 'numeric',
      hour: '2-digit',
      minute: '2-digit',
      ...clockOptions(),
    });
  return d.toLocaleTimeString([], {
    hour: '2-digit',
    minute: '2-digit',
    ...(span < 3600 ? { second: '2-digit' } : {}),
    ...clockOptions(),
  });
}
function drawHealthChart(id, series, hlines) {
  const previous = Chart.specs.get(id);
  Chart.draw(id, {
    series,
    hlines,
    zeroBase: true,
    clampY: [0, 100],
    fmtY: (v) => fmtNum(v, 1) + '%',
    fmtX: healthTime,
    xZone: true,
    hidden: previous?.hidden,
    zoom: previous?.zoom,
  });
}
// Health page alerts (pure: unit-tested with node in tests/cycle19). Receiver telemetry alerts only on RECENT loss: telemetry_drops is a
// lifetime counter of the receiver child, telemetry_drops_recent counts the last telemetry_window_s (an old server lacks it: old rule).
function healthAlerts(h, nowS = Date.now() / 1000) {
  const alerts = [];
  if (nowS - h.at > 15) alerts.push('Health sample is stale.');
  if (h.cpu.percent >= 90) alerts.push('Host CPU usage is above 90%.');
  if (h.memory.used_percent >= 90) alerts.push('Available memory is below 10%.');
  for (const disk of h.disks || [])
    if (disk.free_bytes < 2 * 1024 ** 3 || disk.used_percent >= 90)
      alerts.push(`${disk.label}: low disk space (${fmtBytes(disk.free_bytes)} free).`);
  if (h.inputs.socket_drops_recent > 0) alerts.push('UDP receiver is currently dropping packets.');
  if (h.inputs.live < h.inputs.enabled)
    alerts.push(`${h.inputs.enabled - h.inputs.live} enabled input(s) have no live signal.`);
  const minutes = Math.round((h.telemetry_window_s || 600) / 60);
  for (const receiver of h.receivers || []) {
    if (receiver.lag_ms > 500)
      alerts.push(`${receiver.id}: receiver is ${fmtNum(receiver.lag_ms, 0)} ms behind packet arrival.`);
    if (receiver.telemetry_error)
      alerts.push(`${receiver.id}: telemetry error (${receiver.telemetry_error}).`);
    else if (receiver.telemetry_drops_recent == null) {
      if (receiver.telemetry_drops) alerts.push(`${receiver.id}: telemetry is incomplete.`);
    } else if (receiver.telemetry_drops_recent > 0)
      alerts.push(
        `${receiver.id}: ${receiver.telemetry_drops_recent} receiver update(s) lost in the last ${minutes} min (telemetry incomplete).`,
      );
    if (receiver.snapshot_age_s > 5) alerts.push(`${receiver.id}: receiver status is stale.`);
  }
  return alerts;
}
function healthClock(t, nowS = Date.now() / 1000) {
  if (!t) return '—';
  return nowS - t < 20 * 3600 ? fmtClock(new Date(t * 1000), false, { second: undefined }) : fmtTime(t);
}
// Receivers table, Telemetry column: {text, cls}.
function telemetryCell(r, nowS = Date.now() / 1000) {
  if (r.telemetry_error) return { text: r.telemetry_error, cls: 'tele-error' };
  const lifetime = r.telemetry_drops || 0;
  if (r.telemetry_drops_recent == null)
    return lifetime ? { text: `${lifetime} updates lost`, cls: '' } : { text: 'ok', cls: '' };
  if (r.telemetry_drops_recent > 0)
    return {
      text: `${r.telemetry_drops_recent} lost · last ${healthClock(r.telemetry_drops_last_at, nowS)}`,
      cls: 'tele-recent',
    };
  if (lifetime)
    return {
      text: `ok · ${lifetime} lost earlier${r.telemetry_drops_last_at ? ` (last ${healthClock(r.telemetry_drops_last_at, nowS)})` : ''}`,
      cls: 'tele-earlier',
    };
  return { text: 'ok', cls: '' };
}
function healthAgo(s) {
  if (s == null) return '';
  if (s < 60) return `${Math.max(0, Math.round(s))} s`;
  if (s < 5400) return `${Math.round(s / 60)} min`;
  return `${fmtNum(s / 3600, 1)} h`;
}
// Disk usage band model (pure). null when the server sends no `storage` block (old server): the UI shows the old table.
function storageModel(storage, nowS = Date.now() / 1000) {
  if (!storage || !Array.isArray(storage.categories)) return null;
  const cats = storage.categories,
    color = {};
  cats.forEach((c, i) => (color[c.key] = `c${(i % 8) + 1}`));
  const row = (c) => ({
    key: c.key,
    label: c.label,
    path: c.path || '',
    bytes: c.bytes || 0,
    files: c.files,
    lower: c.complete === false,
    unreadable: c.unreadable || 0,
    missing: !!c.missing,
    live: !!c.live,
    shareFs: c.share_fs_percent,
    shareApp: c.share_app_percent,
    cls: color[c.key],
    children: (c.children || []).filter((k) => k.bytes > 0),
  });
  const filesystems = (storage.filesystems || []).map((fs) => {
    const total = fs.total_bytes || 0,
      mine = cats.filter((c) => c.fs === fs.id),
      pct = (b) => (total ? (100 * b) / total : 0),
      nfs = /^nfs/.test(fs.fstype || '');
    const segments = mine
      .filter((c) => c.bytes > 0)
      .map((c) => ({ key: c.key, label: c.label, bytes: c.bytes, pct: pct(c.bytes), cls: color[c.key] }));
    if (fs.other_bytes > 0)
      segments.push({ key: 'other', label: 'Not attributed', bytes: fs.other_bytes, pct: pct(fs.other_bytes), cls: 'other' });
    segments.push({ key: 'free', label: 'Free', bytes: fs.free_bytes, pct: pct(fs.free_bytes), cls: 'free' });
    if (fs.reserved_bytes > 0)
      segments.push({
        key: 'reserved',
        label: 'Reserved for the system',
        bytes: fs.reserved_bytes,
        pct: pct(fs.reserved_bytes),
        cls: 'reserved',
      });
    const app = mine.filter((c) => !String(c.key).startsWith('extra:')).reduce((a, c) => a + (c.bytes || 0), 0);
    return {
      id: fs.id,
      title: [fs.label || fs.mount, nfs ? 'NFS share' : fs.fstype, fmtBytes(total)].filter(Boolean).join(' · '),
      mount: fs.mount,
      used: fs.used_bytes,
      usedPct: fs.used_percent,
      free: fs.free_bytes,
      app,
      other: fs.other_bytes || 0,
      segments,
      rows: [
        ...mine.map(row),
        {
          key: 'other',
          label: 'Not attributed',
          path: '',
          bytes: fs.other_bytes || 0,
          files: null,
          lower: false,
          unreadable: 0,
          shareFs: total ? (100 * (fs.other_bytes || 0)) / total : null,
          shareApp: null,
          cls: 'other',
          children: [],
          hint: "files outside StreamInsight's data paths or not readable by the service (OS, backups, releases)",
        },
      ],
    };
  });
  const services = cats.filter((c) => !c.fs).map(row);
  const scanned = storage.scanned_at;
  let meta;
  if (storage.state === 'pending' && !scanned) meta = 'Measuring disk usage: the first scan runs shortly after start.';
  else {
    meta = scanned
      ? `Sizes from a scan ${healthAgo(nowS - scanned)} ago (${fmtNum(storage.duration_s || 0, 1)} s, ${Number(storage.entries || 0).toLocaleString()} files)`
      : 'No completed scan yet';
    if (storage.state === 'scanning') meta += '; scanning now';
    else if (storage.next_at) meta += `; next in ${healthAgo(Math.max(0, storage.next_at - nowS))}`;
    meta += '.';
    if (scanned && storage.complete === false)
      meta += ' The scan stopped at its time or file limit: sizes marked ≥ are lower bounds.';
    if (storage.state === 'error') meta += ` Last scan failed: ${storage.error || 'unknown error'}.`;
  }
  return { meta, filesystems, services, appBytes: storage.app_bytes || 0 };
}
let healthCacheBlock = null; // cycle 24: /api/health `cache` (managed and removable bytes on the cache row)
function storageRowHtml(r) {
  const size = `${r.lower ? '≥ ' : ''}${fmtBytes(r.bytes)}`,
    notes = [r.missing ? 'not created yet' : '', r.unreadable ? 'partly unreadable' : '', r.live ? 'live' : ''].filter(Boolean),
    swatch = `<i class="storage-sw ${r.cls}" aria-hidden="true"></i>`,
    label = r.children.length
      ? `<details class="storage-child"><summary>${swatch}${esc(r.label)}</summary><ul>${r.children
          .map((k) => `<li><span>${esc(k.label)}</span><span class="mono">${fmtBytes(k.bytes)}</span></li>`)
          .join('')}</ul></details>`
      : `${swatch}${esc(r.label)}`,
    share =
      r.shareFs == null
        ? '—'
        : `<span class="storage-share" aria-hidden="true"><span style="width:${Math.min(100, r.shareFs).toFixed(1)}%"></span></span>${fmtNum(r.shareFs, 1)}%`;
  const c = r.key === 'cache' ? healthCacheBlock : null,
    manage =
      c && !c.error && !c.pending
        ? `<br><small class="hint-text">Managed ${fmtBytes(c.managed_bytes)} · removable now ${fmtBytes(c.reclaimable_bytes)} · job results ${fmtBytes(c.results_bytes)} · automatic cleaning ${esc(c.mode)}${c.state === 'emergency' ? ' · <strong>disk almost full: new cache files refused</strong>' : ''} · <a href="#admin/maintenance" class="mc-manage">Manage</a></small>`
        : c
          ? ` <small class="hint-text"><a href="#admin/maintenance" class="mc-manage">Manage</a></small>`
          : '';
  return `<tr${r.key === 'other' ? ' class="storage-other"' : ''}><td>${label}${notes.length ? ` <small class="hint-text">${esc(notes.join(' · '))}</small>` : ''}${r.hint ? `<br><small class="hint-text">${esc(r.hint)}</small>` : ''}${manage}</td><td class="wrap mono">${esc(r.path)}</td><td class="num">${size}</td><td class="num">${r.files == null ? '—' : Number(r.files).toLocaleString()}</td><td>${share}</td><td class="num">${r.shareApp == null ? '—' : fmtNum(r.shareApp, 1) + '%'}</td></tr>`;
}
function renderStorage(h) {
  const pct = (value) => fmtNum(value, 1) + '%';
  healthCacheBlock = h.cache || null;
  $('#health-disks').innerHTML = (h.disks || [])
    .map(
      (d) =>
        `<tr><td>${esc(d.label)}</td><td class="wrap mono">${esc(d.path)}</td><td class="num">${fmtBytes(d.free_bytes)}</td><td class="num">${fmtBytes(d.total_bytes)}</td><td><meter min="0" max="100" low="75" high="90" optimum="0" value="${d.used_percent}" aria-label="${esc(d.label)} disk used"></meter> ${pct(d.used_percent)}</td></tr>`,
    )
    .join('');
  const model = storageModel(h.storage);
  $('#health-storage-wrap').hidden = !model;
  $('#health-filesystems').hidden = !model;
  if (!model) {
    $('#health-storage-meta').textContent =
      'This server does not report disk usage per category; free space per configured path:';
    $('#health-disks-legacy').open = true;
    return;
  }
  $('#health-storage-meta').textContent = model.meta;
  $('#health-filesystems').innerHTML = model.filesystems
    .map(
      (fs) =>
        `<div class="storage-fs"><div class="storage-fs-head"><strong>${esc(fs.title)}</strong></div><div class="storage-bar" role="img" aria-label="${esc(
          fs.segments.map((s) => `${s.label} ${fmtBytes(s.bytes)}`).join(', '),
        )}">${fs.segments
          .map(
            (s) =>
              `<span class="storage-seg ${s.cls}" style="width:${Math.max(0, s.pct).toFixed(2)}%" title="${esc(`${s.label}: ${fmtBytes(s.bytes)} (${fmtNum(s.pct, 1)}%)`)}"></span>`,
          )
          .join('')}</div><ul class="storage-legend">${fs.segments
          .map(
            (s) =>
              `<li><i class="storage-sw ${s.cls}" aria-hidden="true"></i>${esc(s.label)} <span class="mono">${fmtBytes(s.bytes)}</span></li>`,
          )
          .join('')}</ul><p class="storage-fs-line">Used ${fmtBytes(fs.used)} (${pct(fs.usedPct)}) · Free ${fmtBytes(fs.free)} · StreamInsight data ${fmtBytes(fs.app)} · Other ${fmtBytes(fs.other)}</p></div>`,
    )
    .join('');
  const groups = model.filesystems.map(
    (fs) =>
      `<tr class="storage-group"><th colspan="6" scope="rowgroup">${esc(fs.title)}</th></tr>${fs.rows.map(storageRowHtml).join('')}`,
  );
  if (model.services.length)
    groups.push(
      `<tr class="storage-group"><th colspan="6" scope="rowgroup">Databases and streams (not on a mounted volume)</th></tr>${model.services.map(storageRowHtml).join('')}`,
    );
  $('#health-storage').innerHTML = groups.join('') || '<tr><td colspan="6">No storage paths reported.</td></tr>';
}
async function loadHealth() {
  if (healthPending) return;
  healthPending = true;
  try {
    const h = await api(`/api/health?range=${$('#health-range').value}`);
    if (h.error) throw new Error(h.error);
    if (!h.cpu) {
      $('#health-error').textContent = 'Waiting for the first server sample…';
      return;
    }
    $('#health-error').textContent = '';
    $('#health-host').textContent =
      `${h.hostname} · ${h.platform} · StreamInsight ${h.version}${h.deployment === 'docker' ? ` · Docker image ${h.image || 'unknown'}` : ''}${h.server_time_zone ? ` · server zone ${h.server_time_zone}` : ''}`;
    noteServerZone(h.server_time_zone);
    $('#health-updated').textContent = `Sample ${fmtTime(h.at)}`;
    const stat = (label, value, sub) =>
      `<div class="fleet-stat"><span>${label}</span><strong>${value}</strong><small>${sub}</small></div>`;
    const pct = (value) => fmtNum(value, 1) + '%';
    const minDisk = Math.min(...h.disks.map((d) => d.free_bytes));
    $('#health-summary').innerHTML =
      stat('CPU · host', pct(h.cpu.percent), `${h.cpu.cores} logical cores`) +
      stat(
        'Memory available',
        fmtBytes(h.memory.available_bytes),
        `${pct(h.memory.used_percent)} used`,
      ) +
      stat('Minimum disk free', fmtBytes(minDisk), 'configured storage paths') +
      stat(
        'Inputs live',
        `${h.inputs.live} / ${h.inputs.enabled}`,
        `${h.inputs.configured} configured · ${fmtRate(h.inputs.bitrate_bps)}`,
      );
    const alerts = healthAlerts(h);
    $('#health-alerts').innerHTML = alerts.length
      ? alerts.map((text) => `<p>${esc(text)}</p>`).join('')
      : '<p class="health-good">No current resource warnings.</p>';
    const resource = (label, value) =>
      `<div><span>${label}</span><strong>${value}</strong></div>`;
    $('#health-resources').innerHTML =
      resource(
        'Load · 1 / 5 / 15 min',
        h.cpu.load.map((v) => fmtNum(v, 2)).join(' / '),
      ) +
      resource('Physical memory', fmtBytes(h.memory.total_bytes)) +
      resource(
        'Swap · used / total',
        `${fmtBytes(h.swap.used_bytes)} / ${fmtBytes(h.swap.total_bytes)}`,
      ) +
      resource('Host uptime', fmtDuration(h.uptime_s)) +
      resource('StreamInsight uptime', fmtDuration(h.service_uptime_s));
    renderStorage(h);
    $('#health-network').innerHTML = h.interfaces
      .map(
        (n) =>
          `<tr><td class="mono">${esc(n.name)}</td><td>${n.up ? 'up' : 'down'}${n.speed_mbps > 0 ? ` · ${n.speed_mbps} Mb/s` : ''}</td><td class="num">${fmtBytes(n.rx_bytes)}</td><td class="num">${fmtBytes(n.tx_bytes)}</td><td class="num">${n.rx_errors} / ${n.rx_drops}</td><td class="num">${n.tx_errors} / ${n.tx_drops}</td></tr>`,
      )
      .join('');
    $('#health-service').innerHTML =
      resource(
        'Main process CPU · 100% = one core',
        pct(h.process.cpu_percent),
      ) +
      resource('Main process memory', fmtBytes(h.process.rss_bytes)) +
      resource(
        'All StreamInsight processes · CPU / memory',
        `${pct(h.process.tree_cpu_percent)} of host / ${fmtBytes(h.process.tree_rss_bytes)} (${h.process.tree_processes} processes)`,
      ) +
      resource('Threads / PID', `${h.process.threads} / ${h.process.pid}`) +
      resource('UDP socket drops · total', h.inputs.socket_drops_total) +
      resource(
        'UDP socket drops · latest interval',
        h.inputs.socket_drops_recent,
      ) +
      resource('Reconnects · total', h.inputs.reconnects) +
      resource(
        'Captures / armed triggers',
        `${h.inputs.recording} / ${h.inputs.armed}`,
      ) +
      resource('Running analyses', h.inputs.running_analyses);
    $('#health-receivers').innerHTML = (h.receivers || [])
      .map(
        (r) =>
          `<tr><td>${esc(r.id)}</td><td>${esc(r.status)}</td><td class="num">${r.pid || '—'}</td><td class="num">${r.cpu_percent == null ? '—' : pct(r.cpu_percent)}</td><td class="num">${fmtBytes(r.rss_bytes)}</td><td class="num">${r.lag_ms == null ? 'n/a' : fmtNum(r.lag_ms, 1) + ' ms'}</td><td class="num">${r.sample_interval_s == null ? '—' : fmtNum(r.sample_interval_s, 2) + ' s'}</td><td class="num">${r.socket_drops}</td><td class="num">${r.restarts}</td>${((t) => `<td${t.cls ? ` class="${t.cls}"` : ''}>${esc(t.text)}</td>`)(telemetryCell(r))}</tr>`,
      )
      .join('');
    const history = h.history || [],
      xs = history.map((p) => p.t),
      line = (name, key, color, width = 2) => ({
        name,
        color,
        width,
        x: xs,
        y: history.map((p) => p[key]),
      });
    drawHealthChart(
      'health-cpu',
      [
        line('Host CPU (average)', 'cpu', '#285ea8'),
        ...(history.some((p) => p.cpu_max != null && p.cpu_max !== p.cpu)
          ? [line('Host CPU (peak)', 'cpu_max', '#9db7dc', 1)]
          : []),
        line('StreamInsight CPU', 'app_cpu', '#c06a1b'),
      ],
      [{ y: 90, label: 'alert 90%', color: '#c33d32' }],
    );
    drawHealthChart(
      'health-memory',
      [
        line('Host memory used', 'memory', '#167b5b'),
        line('StreamInsight memory', 'app_memory', '#8a4fb0'),
        line('Swap used', 'swap', '#c33d32', 1.4),
      ],
      [{ y: 90, label: 'alert 90%', color: '#c33d32' }],
    );
    const last = history[history.length - 1] || {};
    $('#health-cpu-label').textContent = last.t
      ? `now: host ${fmtNum(last.cpu, 1)}% · StreamInsight ${fmtNum(last.app_cpu, 1)}% · load ${fmtNum(last.load1, 2)}`
      : '';
    $('#health-memory-label').textContent = last.t
      ? `now: host ${fmtNum(last.memory, 1)}% · StreamInsight ${fmtBytes(h.process.tree_rss_bytes)} · swap ${fmtNum(last.swap, 1)}%`
      : '';
    healthEvents = h.events || [];
    renderHealthEvents();
    const recentCritical = healthEvents.filter(
      (e) => e.severity === 'critical' && Date.now() / 1000 - e.ts < 3600,
    ).length;
    if (recentCritical)
      $('#health-alerts').insertAdjacentHTML(
        'afterbegin',
        `<p>${recentCritical} critical event(s) in the last hour — see Critical events below.</p>`,
      );
  } catch (error) {
    $('#health-error').textContent = error.message;
  } finally {
    healthPending = false;
  }
}

/* ------------------------------------------------------------ notifications */
const NT = { data: null, channel: null, rule: null, generalDirty: false };
const NT_TYPES = { teams: 'Microsoft Teams', slack: 'Slack', telegram: 'Telegram', email: 'Email' };
const NT_GUIDE = '/notifications-guide.html';
const NT_HELP = {
  teams: `In Teams open the channel’s ••• menu → <b>Workflows</b> → “Send webhook alerts to a channel”, then copy the webhook URL. <a href="${NT_GUIDE}#teams" target="_blank" rel="noopener">Step-by-step</a>`,
  slack: `Create a Slack app with <b>Incoming Webhooks</b>, add it to a channel and copy the <span class="mono">https://hooks.slack.com/services/…</span> URL. <a href="${NT_GUIDE}#slack" target="_blank" rel="noopener">Step-by-step</a>`,
  telegram: `Create a bot with <b>@BotFather</b>, add it to your group or channel, then look up the chat ID. <a href="${NT_GUIDE}#telegram" target="_blank" rel="noopener">Step-by-step</a>`,
  email: `Use your mail server (an internal relay, on-premises Exchange or any SMTP service). The password is stored on this server only and is never shown again. <a href="${NT_GUIDE}#email" target="_blank" rel="noopener">Step-by-step</a>`,
  email_graph: `Sends through Microsoft 365 with an app registration, so no mailbox password is needed. <a href="${NT_GUIDE}#email-m365" target="_blank" rel="noopener">Step-by-step</a>`,
};
const NT_SMTP_PORT = { starttls: 587, tls: 465, none: 25 };
const NT_SECURITY = { starttls: 'STARTTLS', tls: 'TLS', none: 'no encryption' };
const NT_EMAIL_RE = /^[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[A-Za-z0-9!#$%&'*+/=?^_`{|}~-]+)*@(?:localhost|(?:[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?\.)+[A-Za-z0-9](?:[A-Za-z0-9-]{0,61}[A-Za-z0-9])?)$/;
const ntEmailOk = (a) => NT_EMAIL_RE.test(a) && a.split('@')[0].length <= 64 && !a.includes('..') && a.length <= 318;
const ntRecipients = (c) => [...(c.to || []), ...(c.cc || []), ...(c.bcc || [])];
function ntEmailTarget(c) {
  const n = ntRecipients(c).length,
    people = `${n} recipient${n === 1 ? '' : 's'}`;
  return c.transport === 'graph'
    ? `Microsoft 365 · ${c.sender} · ${people}`
    : `${c.host}:${c.port} · ${NT_SECURITY[c.security] || c.security} · ${c.auth === 'login' ? 'as ' + c.username : 'relay, no sign-in'} · ${people}`;
}
const NT_REPEAT = { 0: 'every alarm', 60: '1 min', 300: '5 min', 900: '15 min', 1800: '30 min', 3600: '1 h', 14400: '4 h', 86400: '24 h' };
const ntCfg = () => NT.data.settings;
const ntClone = () => JSON.parse(JSON.stringify(ntCfg()));
const ntKind = (type) => `<span class="nt-kind ${type}">${esc(NT_TYPES[type])}</span>`;
const ntStreamName = (id) => state.streams.find((s) => s.id === id)?.name || id;

async function loadNotifications() {
  try {
    NT.data = await api('/api/notifications');
    $('#nt-error').textContent = NT.data.load_error || '';
    renderNotifications();
  } catch (e) {
    $('#nt-error').textContent = e.message;
  }
}
async function ntSave(next, message = 'Notification settings saved') {
  NT.data = await api('/api/notifications', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ settings: next, revision: NT.data.revision }),
  });
  NT.generalDirty = false;
  renderNotifications();
  if (message) toast(message);
}
function ntBadge() {
  const cfg = NT.data?.settings,
    badge = $('#nt-badge');
  if (!cfg) return;
  const failing = cfg.channels.some((c) => {
    const s = NT.data.stats[c.id];
    return c.enabled && s?.last_error && !(s.last_ok > s.last_error_at);
  });
  badge.classList.toggle('hidden', !(failing || (!cfg.enabled && cfg.channels.length)));
  badge.textContent = failing && cfg.enabled ? '!' : 'off';
  badge.style.background = failing && cfg.enabled ? 'var(--red-fill)' : '';
  badge.style.color = failing && cfg.enabled ? '#fff' : '';
}
function renderNotifications() {
  const d = NT.data,
    cfg = d.settings;
  ntBadge();
  $('#nt-enabled').checked = cfg.enabled;
  $('#nt-enabled-label').textContent = cfg.enabled ? 'On' : 'Off';
  const sent = d.log.filter((l) => l.status === 'sent').length,
    failed = d.log.filter((l) => l.status === 'failed').length,
    activeRules = cfg.rules.filter((r) => r.enabled).length;
  $('#nt-summary').innerHTML = [
    ['Status', cfg.enabled ? 'On' : 'Off', cfg.enabled ? (activeRules ? 'sending matching events' : 'no active rule yet') : 'nothing is sent'],
    ['Destinations', `${cfg.channels.filter((c) => c.enabled).length}`, `${cfg.channels.length} configured`],
    ['Rules', `${activeRules}`, `${cfg.rules.length} configured`],
    ['Delivered', `${sent}`, failed ? `${failed} failed` : 'no failures'],
    ['Inputs down', `${d.inputs_down.length}`, d.inputs_down.map(ntStreamName).join(', ') || 'all receiving'],
  ]
    .map(([k, v, s]) => `<div class="fleet-stat"><span>${k}</span><strong>${esc(v)}</strong><small>${esc(s)}</small></div>`)
    .join('');
  const usedBy = (id) => cfg.rules.filter((r) => r.channels.includes(id)).map((r) => r.name);
  $('#nt-channels').innerHTML =
    cfg.channels
      .map((c) => {
        const s = d.stats[c.id],
          failing = s?.last_error && !(s.last_ok > s.last_error_at),
          status = failing
            ? `<span class="nt-bad">✕ ${esc(s.last_error)}</span>`
            : s?.last_ok
              ? `<span class="nt-ok">✓ delivered ${esc(fmtTime(s.last_ok))}</span>`
              : 'No messages yet',
          rules = usedBy(c.id),
          target =
            c.type === 'telegram'
              ? `chat ${c.chat_id}${c.thread_id ? ' · topic ' + c.thread_id : ''} · bot ${c.hint}`
              : c.type === 'email'
                ? ntEmailTarget(c)
                : c.hint,
          listed = c.type === 'email' ? ntRecipients(c).slice(0, 10).join('\n') + (ntRecipients(c).length > 10 ? `\n… and ${ntRecipients(c).length - 10} more` : '') : '',
          unverified = c.type === 'email' && c.transport === 'smtp' && c.security !== 'none' && !c.tls_verify;
        return `<article class="nt-card ${c.type} ${c.enabled ? '' : 'off'}"><header>${ntKind(c.type)}<strong>${esc(c.name)}</strong>
<label class="nt-switch small" title="Enable or pause this destination"><input type="checkbox" data-ch-toggle="${c.id}" ${c.enabled ? 'checked' : ''}><span></span></label></header>
<div class="nt-meta" ${listed ? `title="${esc(listed).replace(/"/g, '&quot;')}"` : ''}>${esc(target)}${unverified ? ' <span class="nt-tag nt-tag-warn">TLS not verified</span>' : ''}</div><div>${status}</div>
<div class="nt-meta">${rules.length ? 'Used by: ' + esc(rules.join(', ')) : 'Not used by any rule yet'}</div>
<footer><button type="button" data-ch-test="${c.id}">Send test</button><span class="spacer"></span><button type="button" data-ch-edit="${c.id}">Edit</button><button type="button" class="danger-text" data-ch-del="${c.id}">Delete</button></footer></article>`;
      })
      .join('') ||
    `<div class="nt-empty">No destinations yet. Add a Microsoft Teams, Slack, Telegram or email destination, then a rule that uses it. <a href="${NT_GUIDE}" target="_blank" rel="noopener">How to get a webhook URL, bot token or mail server</a></div>`;
  const channelNames = new Map(cfg.channels.map((c) => [c.id, c]));
  $('#nt-rules').innerHTML =
    cfg.rules
      .map((r) => {
        const tags = [
          r.inputs.length ? `${r.inputs.length} input${r.inputs.length > 1 ? 's' : ''}: ${r.inputs.slice(0, 3).map(ntStreamName).join(', ')}${r.inputs.length > 3 ? '…' : ''}` : 'All inputs',
          r.input_state && 'Input down / restored',
          r.alarms && `Alarms: ${[...r.priorities.map((p) => 'P' + p), ...(r.codes.length ? [`${r.codes.length} type${r.codes.length > 1 ? 's' : ''}`] : [])].join(' + ')}`,
          r.health && `Health ≥ ${r.health_min_severity}`,
          r.resolved && 'Recovery messages',
          r.repeat_window_s ? `Repeats: once per ${NT_REPEAT[r.repeat_window_s] || r.repeat_window_s + ' s'}${r.repeat_digest ? ' + summary' : ''}` : 'Repeats: every alarm',
        ].filter(Boolean);
        return `<article class="nt-card rule ${r.enabled ? '' : 'off'}"><header><strong>${esc(r.name)}</strong>
<label class="nt-switch small" title="Activate or pause this rule"><input type="checkbox" data-rule-toggle="${r.id}" ${r.enabled ? 'checked' : ''}><span></span></label></header>
<div>→ ${r.channels.map((id) => channelNames.get(id)).filter(Boolean).map((c) => `${ntKind(c.type)} ${esc(c.name)}`).join(' &nbsp; ')}</div>
<div class="nt-tags">${tags.map((t) => `<span class="nt-tag">${esc(t)}</span>`).join('')}</div>
<footer><span class="spacer"></span><button type="button" data-rule-edit="${r.id}">Edit</button><button type="button" data-rule-copy="${r.id}">Duplicate</button><button type="button" class="danger-text" data-rule-del="${r.id}">Delete</button></footer></article>`;
      })
      .join('') ||
    `<div class="nt-empty">No rules yet. A good start: <b>all inputs · P1 alarms · input down/restored · server health · repeats once per 15 min</b>.</div>`;
  if (!NT.generalDirty) {
    const form = $('#nt-general');
    for (const key of ['instance_name', 'public_url', 'input_down_after_s', 'group_window_s', 'max_per_minute', 'heartbeat_url', 'heartbeat_interval_s'])
      form.elements[key].value = cfg[key] ?? '';
    form.elements.instance_name.placeholder = d.default_instance || 'host name';
    if (!cfg.public_url) form.elements.public_url.placeholder = location.origin;
  }
  const hb = d.heartbeat;
  $('#nt-heartbeat').innerHTML = !cfg.heartbeat_url
    ? ''
    : hb.at
      ? hb.ok
        ? `<span class="nt-ok">✓ heartbeat ${esc(fmtTime(hb.at))}</span>`
        : `<span class="nt-bad">✕ heartbeat failed: ${esc(hb.error)}</span>`
      : 'Heartbeat not sent yet';
  $('#nt-log').innerHTML =
    d.log
      .map(
        (l) =>
          `<tr><td class="mono">${esc(fmtTime(l.ts))}</td><td>${esc(l.channel || '—')}</td><td>${l.status === 'sent' ? pill('sent', 'ok') : pill(l.status, 'bad')}</td><td>${esc(l.title)}${l.count > 1 ? ` <span class="muted-text">(${l.count} events)</span>` : ''}</td><td class="wrap">${esc(l.error || (l.attempts > 1 ? `after ${l.attempts} attempts` : ''))}</td></tr>`,
      )
      .join('') || '<tr><td colspan="5">Nothing sent since the service started.</td></tr>';
  $$('[data-ch-toggle]').forEach(
    (cb) =>
      (cb.onchange = () => {
        const next = ntClone();
        next.channels.find((c) => c.id === cb.dataset.chToggle).enabled = cb.checked;
        ntSave(next, cb.checked ? 'Destination enabled' : 'Destination paused').catch((e) => {
          toast(e.message);
          loadNotifications();
        });
      }),
  );
  $$('[data-rule-toggle]').forEach(
    (cb) =>
      (cb.onchange = () => {
        const next = ntClone();
        next.rules.find((r) => r.id === cb.dataset.ruleToggle).enabled = cb.checked;
        ntSave(next, cb.checked ? 'Rule activated' : 'Rule paused').catch((e) => {
          toast(e.message);
          loadNotifications();
        });
      }),
  );
  $$('[data-ch-test]').forEach(
    (b) =>
      (b.onclick = async () => {
        b.disabled = true;
        try {
          await ntTest(cfg.channels.find((c) => c.id === b.dataset.chTest));
          toast('Test message sent');
        } catch (e) {
          toast(e.message);
        } finally {
          b.disabled = false;
          loadNotifications();
        }
      }),
  );
  $$('[data-ch-edit]').forEach((b) => (b.onclick = () => openChannel(cfg.channels.find((c) => c.id === b.dataset.chEdit))));
  $$('[data-ch-del]').forEach(
    (b) =>
      (b.onclick = () => {
        const next = ntClone(),
          id = b.dataset.chDel,
          channel = next.channels.find((c) => c.id === id);
        next.rules.forEach((r) => (r.channels = r.channels.filter((c) => c !== id)));
        const orphaned = next.rules.filter((r) => !r.channels.length);
        if (!confirm(`Delete destination “${channel.name}”?` + (orphaned.length ? `\n\nThese rules send only to it and will be deleted too: ${orphaned.map((r) => r.name).join(', ')}` : ''))) return;
        next.channels = next.channels.filter((c) => c.id !== id);
        next.rules = next.rules.filter((r) => r.channels.length);
        ntSave(next, 'Destination deleted').catch((e) => toast(e.message));
      }),
  );
  $$('[data-rule-edit]').forEach((b) => (b.onclick = () => openRule(cfg.rules.find((r) => r.id === b.dataset.ruleEdit))));
  $$('[data-rule-copy]').forEach(
    (b) =>
      (b.onclick = () => {
        const source = cfg.rules.find((r) => r.id === b.dataset.ruleCopy);
        openRule({ ...JSON.parse(JSON.stringify(source)), id: undefined, name: source.name + ' (copy)' });
      }),
  );
  $$('[data-rule-del]').forEach(
    (b) =>
      (b.onclick = () => {
        const next = ntClone(),
          rule = next.rules.find((r) => r.id === b.dataset.ruleDel);
        if (!confirm(`Delete rule “${rule.name}”?`)) return;
        next.rules = next.rules.filter((r) => r !== rule);
        ntSave(next, 'Rule deleted').catch((e) => toast(e.message));
      }),
  );
}
async function ntTest(channel, testTo = '') {
  return api('/api/notifications/test', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ channel, ...(testTo ? { test_to: testTo } : {}) }),
  });
}
$('#nt-enabled').onchange = () => {
  const next = ntClone();
  next.enabled = $('#nt-enabled').checked;
  ntSave(next, next.enabled ? (next.rules.some((r) => r.enabled) ? 'Notifications on' : 'Notifications on — add a rule to send something') : 'Notifications off').catch((e) => {
    toast(e.message);
    loadNotifications();
  });
};
$('#nt-general').oninput = () => (NT.generalDirty = true);
$('#nt-general').onsubmit = (ev) => {
  ev.preventDefault();
  const form = ev.target,
    next = ntClone();
  for (const key of ['instance_name', 'public_url', 'heartbeat_url']) next[key] = form.elements[key].value.trim();
  for (const key of ['input_down_after_s', 'group_window_s', 'max_per_minute', 'heartbeat_interval_s']) next[key] = Number(form.elements[key].value);
  ntSave(next).catch((e) => toast(e.message));
};
$$('#nt-channel-dialog [data-close], #nt-rule-dialog [data-close]').forEach((b) => (b.onclick = () => b.closest('dialog').close()));

/* destination dialog */
NT.recip = { to: [], cc: [], bcc: [] };
NT.portEdited = false;
function ntEmailSaved() {
  return NT.channel && NT.channel.type === 'email' ? NT.channel : null;
}
function ntChipsRender() {
  const all = ntRecipients(NT.recip),
    invalid = all.filter((a) => !ntEmailOk(a)).length;
  for (const key of ['to', 'cc', 'bcc']) {
    const box = $(`[data-chips-box="${key}"]`),
      input = box.querySelector('input');
    box.querySelectorAll('.nt-chip').forEach((c) => c.remove());
    NT.recip[key].forEach((addr, i) => {
      const bad = !ntEmailOk(addr),
        chip = document.createElement('span'),
        label = document.createElement('span'),
        remove = document.createElement('button');
      chip.className = 'nt-chip' + (bad ? ' bad' : '');
      chip.title = bad ? `“${addr}” is not a valid email address` : addr;
      label.textContent = (bad ? '⚠ ' : '') + addr;
      remove.type = 'button';
      remove.textContent = '×';
      remove.setAttribute('aria-label', `Remove ${addr}`);
      remove.onclick = () => {
        NT.recip[key].splice(i, 1);
        ntChipsRender();
        input.focus();
      };
      chip.append(label, remove);
      box.insertBefore(chip, input);
    });
  }
  const note = $('#nt-recip-note');
  note.classList.toggle('nt-bad', invalid > 0 || all.length > 50);
  note.textContent = invalid
    ? `${invalid} address${invalid === 1 ? ' is' : 'es are'} not valid. Fix or remove the red entries.`
    : all.length > 50
      ? `${all.length} recipients: at most 50 are allowed.`
      : `${all.length} of 50 recipients`;
}
function ntChipAdd(key, text) {
  for (const part of String(text).split(/[,;\s]+/)) {
    const addr = part.trim();
    if (!addr || ntRecipients(NT.recip).some((a) => a.toLowerCase() === addr.toLowerCase())) continue;
    NT.recip[key].push(addr);
  }
  ntChipsRender();
}
$$('[data-chip-input]').forEach((input) => {
  const key = input.dataset.chipInput,
    commit = () => {
      if (input.value.trim()) ntChipAdd(key, input.value);
      input.value = '';
    };
  input.onkeydown = (ev) => {
    if (['Enter', ',', ';'].includes(ev.key) || (ev.key === ' ' && input.value.trim())) {
      ev.preventDefault();
      commit();
    } else if (ev.key === 'Backspace' && !input.value && NT.recip[key].length) {
      NT.recip[key].pop();
      ntChipsRender();
    }
  };
  input.onpaste = (ev) => {
    const text = ev.clipboardData?.getData('text');
    if (text && /[,;\s]/.test(text.trim())) {
      ev.preventDefault();
      ntChipAdd(key, text);
    }
  };
  input.onblur = commit;
});
document.addEventListener('click', (ev) => {
  const box = ev.target.closest?.('[data-chips-box]');
  if (box && ev.target === box) box.querySelector('input').focus();
});
function ntEmailUi() {
  const f = $('#nt-channel-form').elements,
    saved = ntEmailSaved(),
    graph = f.transport.value === 'graph',
    login = f.auth.value === 'login';
  $$('#nt-channel-form [data-tr]').forEach((el) => el.classList.toggle('hidden', (el.dataset.tr === 'graph') !== graph));
  $$('#nt-channel-form [data-auth]').forEach((el) => el.classList.toggle('hidden', !login));
  $('#nt-channel-help').innerHTML = graph ? NT_HELP.email_graph : NT_HELP.email;
  $('#nt-insecure-warn').hidden = !f.insecure.checked;
  if (!NT.portEdited) f.port.value = '';
  f.port.placeholder = String(NT_SMTP_PORT[f.security.value]);
  f.host.required = !graph;
  f.username.required = !graph && login;
  for (const name of ['tenant_id', 'client_id', 'sender']) f[name].required = graph;
  // a saved password / client secret is kept only while the server and account stay the same (the server enforces the same rule)
  const same = saved && saved.transport === (graph ? 'graph' : 'smtp'),
    port = f.port.value ? Number(f.port.value) : NT_SMTP_PORT[f.security.value],
    changed = !same
      ? true
      : graph
        ? f.tenant_id.value.trim() !== saved.tenant_id || f.client_id.value.trim() !== saved.client_id
        : f.host.value.trim().toLowerCase() !== saved.host ||
          port !== saved.port ||
          f.username.value.trim() !== saved.username ||
          f.security.value !== saved.security ||
          !f.insecure.checked !== saved.tls_verify,
    kept = same && saved.configured && (graph || saved.auth === 'login') && !changed,
    secret = graph ? f.client_secret : f.password;
  secret.required = (graph || login) && !kept;
  secret.placeholder = kept
    ? 'Saved — leave blank to keep'
    : same && saved.configured && (graph || saved.auth === 'login')
      ? `Enter the ${graph ? 'client secret' : 'password'} again: the ${graph ? 'tenant or application' : 'server or account'} changed`
      : '';
  const user = f.username.value.trim();
  f.from_addr.placeholder = (graph ? f.sender.value.trim() : NT_EMAIL_RE.test(user) ? user : '') || 'alerts@example.com';
}
function channelType() {
  const form = $('#nt-channel-form'),
    type = form.elements.type.value || 'teams';
  $$('#nt-channel-form [data-for]').forEach((el) => el.classList.toggle('hidden', !el.dataset.for.split(' ').includes(type)));
  $('#nt-channel-dialog').classList.toggle('wide', type === 'email');
  $('#nt-channel-help').innerHTML = NT_HELP[type];
  const saved = NT.channel && NT.channel.type === type;
  form.elements.url.placeholder = saved && type !== 'telegram'
    ? `Saved (${NT.channel.hint}) — leave blank to keep`
    : type === 'slack'
      ? 'https://hooks.slack.com/services/…'
      : 'https://….logic.azure.com/workflows/… or …powerplatform.com/…';
  form.elements.bot_token.placeholder = saved && type === 'telegram' ? `Saved (${NT.channel.hint}) — leave blank to keep` : '123456789:AA…';
  form.elements.url.required = !saved && type !== 'telegram' && type !== 'email';
  form.elements.bot_token.required = !saved && type === 'telegram';
  form.elements.chat_id.required = type === 'telegram';
  if (type === 'email') {
    ntEmailUi();
    ntChipsRender();
  } else {
    for (const name of ['host', 'username', 'password', 'tenant_id', 'client_id', 'client_secret', 'sender']) form.elements[name].required = false;
  }
}
function openChannel(channel) {
  NT.channel = channel || null;
  const form = $('#nt-channel-form'),
    f = form.elements,
    mail = channel?.type === 'email' ? channel : null;
  form.reset();
  $('#nt-channel-title').textContent = channel ? `Edit ${channel.name}` : 'Add destination';
  f.type.value = channel?.type || 'teams';
  f.name.value = channel?.name || '';
  f.enabled.checked = channel ? channel.enabled : true;
  f.chat_id.value = channel?.chat_id || '';
  f.thread_id.value = channel?.thread_id || '';
  f.transport.value = mail?.transport || 'smtp';
  f.host.value = mail?.host || '';
  f.security.value = mail?.security || 'starttls';
  NT.portEdited = !!mail && mail.transport === 'smtp' && mail.port !== NT_SMTP_PORT[mail.security];
  f.port.value = NT.portEdited ? mail.port : '';
  f.auth.value = mail?.auth || 'login';
  f.username.value = mail?.username || '';
  f.ca_pem.value = mail?.ca_pem || '';
  f.insecure.checked = !!mail && mail.transport === 'smtp' && mail.tls_verify === false;
  f.tenant_id.value = mail?.tenant_id || '';
  f.client_id.value = mail?.client_id || '';
  f.sender.value = mail?.sender || '';
  f.from_addr.value = mail?.from_addr || '';
  f.from_name.value = mail ? mail.from_name : 'StreamInsight';
  f.reply_to.value = mail?.reply_to || '';
  f.subject_prefix.value = mail ? mail.subject_prefix : '[StreamInsight]';
  const interval = String(mail ? mail.min_interval_s : 60);
  if (![...f.min_interval_s.options].some((o) => o.value === interval)) f.min_interval_s.add(new Option(`${interval} seconds`, interval));
  f.min_interval_s.value = interval;
  f.format.value = mail?.format || 'html';
  f.test_to.value = '';
  NT.recip = { to: [...(mail?.to || [])], cc: [...(mail?.cc || [])], bcc: [...(mail?.bcc || [])] };
  $$('[data-chip-input]').forEach((i) => (i.value = ''));
  $('#nt-channel-status').textContent = '';
  channelType();
  $('#nt-channel-dialog').showModal();
}
function ntEmailDraft() {
  const f = $('#nt-channel-form').elements,
    graph = f.transport.value === 'graph';
  for (const input of $$('[data-chip-input]')) if (input.value.trim()) ntChipAdd(input.dataset.chipInput, input.value), (input.value = '');
  return {
    transport: f.transport.value,
    from_addr: f.from_addr.value.trim(),
    from_name: f.from_name.value.trim(),
    reply_to: f.reply_to.value.trim(),
    to: [...NT.recip.to],
    cc: [...NT.recip.cc],
    bcc: [...NT.recip.bcc],
    subject_prefix: f.subject_prefix.value.trim(),
    min_interval_s: Number(f.min_interval_s.value),
    format: f.format.value,
    ...(graph
      ? { tenant_id: f.tenant_id.value.trim(), client_id: f.client_id.value.trim(), client_secret: f.client_secret.value, sender: f.sender.value.trim() }
      : {
          host: f.host.value.trim(),
          security: f.security.value,
          port: f.port.value ? Number(f.port.value) : null,
          auth: f.auth.value,
          username: f.auth.value === 'login' ? f.username.value.trim() : '',
          password: f.auth.value === 'login' ? f.password.value : '',
          tls_verify: !f.insecure.checked,
          ca_pem: f.ca_pem.value,
        }),
  };
}
function channelDraft() {
  const f = $('#nt-channel-form').elements,
    type = f.type.value;
  return {
    ...(NT.channel ? { id: NT.channel.id } : {}),
    type,
    name: f.name.value.trim(),
    enabled: f.enabled.checked,
    ...(type === 'email'
      ? ntEmailDraft()
      : type === 'telegram'
        ? { bot_token: f.bot_token.value.trim(), chat_id: f.chat_id.value.trim(), thread_id: f.thread_id.value ? Number(f.thread_id.value) : null }
        : { url: f.url.value.trim() }),
  };
}
function ntEmailCheck(draft) {
  const all = ntRecipients(draft);
  if (!all.length) return 'Add at least one recipient.';
  const bad = all.filter((a) => !ntEmailOk(a));
  if (bad.length) return `“${bad[0]}” is not a valid email address.`;
  if (all.length > 50) return `At most 50 recipients are allowed (there are ${all.length}).`;
  return '';
}
$$('#nt-channel-form [name="type"]').forEach((r) => (r.onchange = channelType));
$$('#nt-channel-form [name="transport"], #nt-channel-form [name="auth"], #nt-channel-form [name="insecure"]').forEach((el) => (el.onchange = ntEmailUi));
$('#nt-channel-form [name="security"]').onchange = () => {
  if (!NT.portEdited) $('#nt-channel-form').elements.port.value = '';
  ntEmailUi();
};
$('#nt-channel-form [name="port"]').addEventListener('input', () => (NT.portEdited = !!$('#nt-channel-form').elements.port.value));
$('#nt-channel-form').addEventListener('input', () => {
  if ($('#nt-channel-form').elements.type.value === 'email') ntEmailUi();
});
$('#nt-add-channel').onclick = () => openChannel(null);
$('#nt-channel-test').onclick = async () => {
  const status = $('#nt-channel-status'),
    draft = channelDraft();
  if (!draft.name) draft.name = NT_TYPES[draft.type];
  status.className = '';
  if (draft.type === 'email') {
    const problem = ntEmailCheck(draft);
    if (problem) {
      status.className = 'nt-bad';
      status.textContent = '✕ ' + problem;
      return;
    }
  }
  status.textContent = draft.type === 'email' ? 'Sending test email…' : 'Sending test message…';
  try {
    const result = await ntTest(draft, draft.type === 'email' ? $('#nt-channel-form').elements.test_to.value.trim() : '');
    status.className = 'nt-ok';
    status.textContent =
      draft.type === 'email'
        ? `✓ ${result.detail || 'Test email sent'}. Check that it arrived.`
        : `✓ Test message sent to ${NT_TYPES[draft.type]} — check that it arrived.`;
  } catch (e) {
    status.className = 'nt-bad';
    status.textContent = '✕ ' + e.message;
  }
};
async function ntPreview() {
  const status = $('#nt-channel-status'),
    draft = channelDraft(),
    sample = $('#nt-preview-dialog [name="preview-sample"]:checked').value;
  if (!draft.name) draft.name = NT_TYPES.email;
  try {
    const mail = await api('/api/notifications/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ channel: draft, sample }),
    });
    $('#nt-preview-subject').textContent = mail.subject;
    $('#nt-preview-frame').srcdoc = mail.html;
    $('#nt-preview-text').textContent = mail.text;
    $('#nt-preview-size').textContent = `${(mail.bytes / 1024).toFixed(1)} KB`;
    ntPreviewPart();
    if (!$('#nt-preview-dialog').open) $('#nt-preview-dialog').showModal();
    status.textContent = '';
  } catch (e) {
    status.className = 'nt-bad';
    status.textContent = '✕ ' + e.message;
  }
}
function ntPreviewPart() {
  const text = $('#nt-preview-dialog [name="preview-part"]:checked').value === 'text';
  $('#nt-preview-frame').hidden = text;
  $('#nt-preview-text').hidden = !text;
}
$('#nt-channel-preview').onclick = ntPreview;
$$('#nt-preview-dialog [name="preview-part"]').forEach((r) => (r.onchange = ntPreviewPart));
$$('#nt-preview-dialog [name="preview-sample"]').forEach((r) => (r.onchange = ntPreview));
$('#nt-preview-close').onclick = () => $('#nt-preview-dialog').close();
$('#nt-channel-form').onsubmit = async (ev) => {
  ev.preventDefault();
  const draft = channelDraft(),
    next = ntClone(),
    index = next.channels.findIndex((c) => c.id === draft.id);
  if (draft.type === 'email') {
    const problem = ntEmailCheck(draft);
    if (problem) {
      $('#nt-channel-status').className = 'nt-bad';
      $('#nt-channel-status').textContent = '✕ ' + problem;
      return;
    }
  }
  if (index >= 0) next.channels[index] = draft;
  else next.channels.push(draft);
  try {
    await ntSave(next, 'Destination saved');
    $('#nt-channel-dialog').close();
    if (!ntCfg().rules.length) toast('Destination saved — now add a rule that sends to it');
  } catch (e) {
    $('#nt-channel-status').className = 'nt-bad';
    $('#nt-channel-status').textContent = '✕ ' + e.message;
  }
};

/* rule dialog */
function ruleToggles() {
  const f = $('#nt-rule-form').elements;
  $('#nt-rule-alarm-opts').classList.toggle('disabled', !f.alarms.checked);
  f.health_min_severity.closest('.nt-indent').classList.toggle('disabled', !f.health.checked);
  $('#nt-rule-inputs').classList.toggle('hidden', f.input_scope.value !== 'some');
  const codes = $$('#nt-rule-codes input:checked').length;
  $('#nt-rule-codes-count').textContent = codes ? `(${codes} selected)` : '';
}
function openRule(rule) {
  const cfg = ntCfg(),
    form = $('#nt-rule-form'),
    f = form.elements;
  if (!cfg.channels.length) {
    toast('Add a destination first');
    return openChannel(null);
  }
  NT.rule = rule?.id ? rule : null;
  rule = rule || { name: 'Critical alarms', enabled: true, channels: cfg.channels.map((c) => c.id), inputs: [], alarms: true, priorities: [1], codes: [], input_state: true, health: true, health_min_severity: 'warning', resolved: true, repeat_window_s: 900, repeat_digest: true };
  form.reset();
  $('#nt-rule-title').textContent = NT.rule ? `Edit ${rule.name}` : 'Add rule';
  $('#nt-rule-status').textContent = '';
  f.name.value = rule.name;
  f.enabled.checked = rule.enabled;
  $('#nt-rule-channels').innerHTML = cfg.channels
    .map((c) => `<label class="check"><input type="checkbox" data-rc="${c.id}" ${rule.channels.includes(c.id) ? 'checked' : ''}> ${ntKind(c.type)} ${esc(c.name)}${c.enabled ? '' : ' <span class="muted-text">(paused)</span>'}</label>`)
    .join('');
  const ids = [...state.streams.map((s) => s.id), ...rule.inputs.filter((id) => !state.streams.some((s) => s.id === id))];
  $('#nt-rule-inputs').innerHTML = ids
    .map((id) => `<label class="check"><input type="checkbox" data-ri="${esc(id)}" ${rule.inputs.includes(id) ? 'checked' : ''}> ${esc(ntStreamName(id))}${ntStreamName(id) !== id ? ` <span class="muted-text">${esc(id)}</span>` : ''}</label>`)
    .join('');
  f.input_scope.value = rule.inputs.length ? 'some' : 'all';
  f.alarms.checked = rule.alarms;
  [1, 2, 3].forEach((p) => (f['p' + p].checked = rule.priorities.includes(p)));
  const catalog = [...NT.data.catalog.alarms, ...rule.codes.filter((c) => !NT.data.catalog.alarms.some((a) => a.code === c)).map((code) => ({ code, priority: 3, label: code }))];
  $('#nt-rule-codes').innerHTML = catalog
    .map((a) => `<label class="check" title="${esc(a.code)}"><input type="checkbox" data-code="${esc(a.code)}" ${rule.codes.includes(a.code) ? 'checked' : ''}><span class="priority p${a.priority}">P${a.priority}</span> ${esc(a.label)}</label>`)
    .join('');
  $('#nt-rule-codes-box').open = rule.codes.length > 0;
  f.input_state.checked = rule.input_state;
  f.health.checked = rule.health;
  f.health_min_severity.value = rule.health_min_severity;
  f.resolved.checked = rule.resolved;
  f.repeat_window_s.value = String(rule.repeat_window_s);
  if (f.repeat_window_s.value !== String(rule.repeat_window_s)) f.repeat_window_s.value = '900';
  f.repeat_digest.checked = rule.repeat_digest;
  ruleToggles();
  $('#nt-rule-dialog').showModal();
}
$('#nt-rule-form').onchange = ruleToggles;
$('#nt-add-rule').onclick = () => openRule(null);
$('#nt-rule-form').onsubmit = async (ev) => {
  ev.preventDefault();
  const f = ev.target.elements,
    rule = {
      ...(NT.rule ? { id: NT.rule.id } : {}),
      name: f.name.value.trim(),
      enabled: f.enabled.checked,
      channels: $$('#nt-rule-channels [data-rc]:checked').map((c) => c.dataset.rc),
      inputs: f.input_scope.value === 'some' ? $$('#nt-rule-inputs [data-ri]:checked').map((c) => c.dataset.ri) : [],
      alarms: f.alarms.checked,
      priorities: [1, 2, 3].filter((p) => f['p' + p].checked),
      codes: $$('#nt-rule-codes [data-code]:checked').map((c) => c.dataset.code),
      input_state: f.input_state.checked,
      health: f.health.checked,
      health_min_severity: f.health_min_severity.value,
      resolved: f.resolved.checked,
      repeat_window_s: Number(f.repeat_window_s.value),
      repeat_digest: f.repeat_digest.checked,
    },
    status = $('#nt-rule-status');
  if (f.input_scope.value === 'some' && !rule.inputs.length) {
    status.className = 'nt-bad';
    status.textContent = '✕ Select at least one input, or choose All inputs.';
    return;
  }
  const next = ntClone(),
    index = next.rules.findIndex((r) => r.id === rule.id);
  if (index >= 0) next.rules[index] = rule;
  else next.rules.push(rule);
  try {
    await ntSave(next, ntCfg().enabled ? 'Rule saved' : 'Rule saved — turn notifications on to start sending');
    $('#nt-rule-dialog').close();
  } catch (e) {
    status.className = 'nt-bad';
    status.textContent = '✕ ' + e.message;
  }
};
loadNotifications();

/* ------------------------------------------------------------ picture quality
   Cycle 20 W2 (docs/cycle20-pq-library-ingest-reports.md section 1.2): library with shared metadata (/api/library),
   three-step new comparison, comparison sets (batch) with ranking and progress phases, results with per-picture,
   rate-quality and distribution charts, and the report builder (/api/pq/report*, feature-detected).
   Cycle 21 W4 mounts its viewer in #pq-viewer and draws on #pq-chart through PQ.hooks (draw, click). */
const PQ = {eta: new Map(), files: [], probes: new Map(), selected: new Map(), jobs: [], overlay: new Set(), results: new Map(),
  metric: 'vmaf', view: 'frames', timer: null, models: {}, maxSeconds: 3600, maxOutputs: 12, rows: [], loaded: false,
  loading: null, picked: new Set(), libPicked: new Set(), openSets: new Set(), seenSets: new Set(), editing: null,
  renaming: null, appendTo: null, sig: '', resultTitle: '', setLimit: 15, uploadTarget: 'pq-outputs',
  hooks: {draw: [], click: []}};
const Lib = {available: null, files: [], roots: [], facets: {tags: [], roles: {}}, byPath: new Map(), truncated: false, error: ''};
const PQ_METRICS = {vmaf: ['VMAF', 2], vmaf_neg: ['VMAF NEG', 2], psnr_y: ['PSNR-Y (dB)', 2], ssim: ['SSIM', 4], ms_ssim: ['MS-SSIM', 4]};
const PQ_ROLES = {reference: 'Reference', encode: 'Encode', capture: 'Capture', other: 'Other'};
const PQ_SCANS = {auto: 'Scan: auto', progressive: 'Progressive', tff: 'Interlaced TFF', bff: 'Interlaced BFF'};
const pqScan = (order) => (order === 'progressive' ? 'progressive' : ['tt', 'bb', 'tb', 'bt'].includes(order) ? `interlaced (container tag ${order}; checked from the pictures when compared)` : 'scan checked from the pictures when compared');
const pqStream = (s) => `#${s.index} ${s.codec || '?'} ${s.width}×${s.height} ${s.fps ? fmtNum(s.fps, 3) + ' fps' : ''} ${s.bit_depth}-bit ${s.pix_fmt || ''} · ${pqScan(s.field_order)}`;
const pqStreamShort = (s) => `${s.codec || '?'} ${s.width}×${s.height}${s.field_order === 'progressive' ? 'p' : ['tt', 'bb', 'tb', 'bt'].includes(s.field_order) ? 'i' : ''} ${s.fps ? fmtNum(s.fps, s.fps % 1 ? 3 : 0) + ' fps' : ''} ${s.bit_depth}-bit`;
/* Display name of a media file everywhere (PQ, TS Analyzer selects, reports): the title if set, else the file stem. */
function mediaStem(name) {
  const base = String(name || '').split('/').pop();
  return base.replace(/\.[^.]+$/, '') || base;
}
function mediaName(file) {
  const title = String(file?.meta?.title || '').trim();
  return title || mediaStem(file?.name || file?.path);
}
const pqFile = (side) => Lib.byPath.get(side?.path);
/* Live metadata wins; the job's snapshot (cycle 20 D9) keeps history readable after a rename or delete. */
/* MPTS side (cycle 26): the chosen service or video PID, shown after the file name everywhere. */
const pqPidHex = (pid) => `0x${Number(pid).toString(16).toUpperCase().padStart(4, '0')}`;
const pqSelLabel = (side) => {
  const sel = side?.selection;
  if (!sel) return '';
  if (sel.service_id != null) return `service ${sel.service_id}${sel.service_name ? ' · ' + sel.service_name : ''}`;
  return sel.video_pid != null ? `video PID ${pqPidHex(sel.video_pid)}` : '';
};
const pqSideName = (side) => {
  const name = pqFile(side) ? mediaName(pqFile(side)) : String(side?.meta?.title || '').trim() || mediaStem(side?.name);
  return pqSelLabel(side) ? `${name} · ${pqSelLabel(side)}` : name;
};
const pqSvcName = (p) => `${p.service_id}${p.name ? ' · ' + p.name : ''}`;
const pqPidLabel = (s) => `PID ${s.pid} (${pqPidHex(s.pid)})${s.program != null ? ' · service ' + s.program : ''} · ${pqStreamShort(s)}`;
function pqServiceOptions(info, selected) {
  return (
    '<option value="">Choose the service…</option>' +
    info.programs
      .map((p) => {
        const v = p.video[0];
        return v
          ? `<option value="${p.service_id}" ${p.service_id === selected ? 'selected' : ''}>${esc(pqSvcName(p))} · ${esc(pqStreamShort(v))}</option>`
          : `<option value="${p.service_id}" disabled>${esc(pqSvcName(p))} · audio only</option>`;
      })
      .join('')
  );
}
function pqAudioOptions(info, service, selected) {
  return '<option value="">None</option>' + (info.audio || []).filter((a) => service == null || a.program === service).map((a) => `<option value="${a.pid}" ${a.pid === selected ? 'selected' : ''}>PID ${a.pid} (${pqPidHex(a.pid)}) · ${esc(a.codec || '?')}${a.language ? ' ' + esc(a.language) : ''}${a.channels ? ' · ' + a.channels + ' ch' : ''}</option>`).join('');
}
const pqSideMeta = (side) => pqFile(side)?.meta || side?.meta || {};
const pqRoleChip = (role) => `<span class="chip-role chip-role-${PQ_ROLES[role] ? role : 'none'}">${PQ_ROLES[role] || 'No role'}</span>`;
const pqTags = (tags) => (tags || []).map((t) => `<span class="lib-tag">${esc(t)}</span>`).join('');
/* TS Analyzer can open it: only the library's kinds.ts (content sniffing on the server) decides, never the extension. */
const pqTsOk = (path) => !!Lib.byPath.get(path)?.kinds?.ts;
/* The TS button is always shown for library rows; disabled with the reason when the TS Analyzer cannot open the file. */
function pqTsReason(path) {
  if (pqTsOk(path)) return '';
  if (Lib.byPath.get(path)?.root === 'pq-inbox') return 'Available once the file is picked up from the inbox';
  return 'Transport analysis needs an MPEG-TS file (a transport stream with 188- or 192-byte packets, whatever the file extension)';
}
const pqTsButton = (path, attr = 'data-act="ts"') => {
  const why = pqTsReason(path);
  return why ? `<button type="button" ${attr} disabled title="${esc(why)}">TS</button>` : `<button type="button" ${attr} title="Transport analysis in TS Analyzer">TS</button>`;
};
const pqModelShort = (key) => (PQ.models[key] || key || '').split(':')[0];
function pqParseTags(text) {
  const seen = new Set();
  return String(text || '')
    .split(',')
    .map((t) => t.trim())
    .filter((t) => t && !seen.has(t.toLowerCase()) && seen.add(t.toLowerCase()));
}
function pqDur(s) {
  if (s == null || !isFinite(s)) return '—';
  if (s < 60) return 'less than a minute';
  if (s < 3600) return `${Math.round(s / 60)} min`;
  return `${Math.floor(s / 3600)} h ${Math.round((s % 3600) / 60)} min`;
}

/* ---- loading */
function loadPq() {
  if (!PQ.loading) PQ.loading = loadPqNow().finally(() => (PQ.loading = null));
  return PQ.loading;
}
async function loadPqNow() {
  if (!PQ.loaded) {
    try {
      const f = await api('/api/pq/files'); // viewing models and limits (and the files of servers without /api/library)
      PQ.models = f.models;
      PQ.maxSeconds = f.max_seconds || 3600;
      PQ.maxOutputs = f.max_outputs || 12;
      $('#pq-model').innerHTML = Object.entries(f.models).map(([key, label]) => `<option value="${key}">${esc(label)}</option>`).join('');
      $('#pq-max-duration').max = PQ.maxSeconds;
      PQ.legacy = f;
      PQ.loaded = true;
    } catch (e) {
      Lib.error = e.message;
    }
  }
  await loadLibrary();
  pqReportDetect();
  await loadPqJobs();
}
async function loadLibrary() {
  let data;
  try {
    data = await api('/api/library?kind=pq');
    Lib.available = true;
    Lib.error = '';
  } catch (e) {
    if (!/not found/i.test(e.message)) {
      Lib.error = e.message;
      return renderPqLibrary();
    }
    // Server without the shared library (before cycle 20): plain PQ file list, no metadata editing.
    Lib.available = false;
    try {
      const f = PQ.legacy && Date.now() - (PQ.legacyAt || 0) < 1000 ? PQ.legacy : await api('/api/pq/files');
      PQ.legacyAt = Date.now();
      data = {
        roots: f.roots.map((r) => ({id: r.label, label: r.label, path: r.path, kind: 'local', hint: r.path, kinds: {pq: true}})),
        files: f.files.map((x) => ({...x, root_label: x.root, kinds: {pq: true, ts: false},
          meta: {title: '', tags: [], settings: [], effective_role: ''}, deletable: false})),
        facets: {tags: [], roles: {}},
      };
    } catch (x) {
      Lib.error = x.message;
      return renderPqLibrary();
    }
  }
  Lib.files = data.files;
  Lib.roots = data.roots || [];
  Lib.facets = data.facets || {tags: [], roles: {}};
  Lib.truncated = !!data.truncated;
  Lib.byPath = new Map(Lib.files.map((f) => [f.path, f]));
  PQ.files = Lib.files;
  for (const path of [...PQ.libPicked]) if (!Lib.byPath.has(path)) PQ.libPicked.delete(path);
  renderPqLibrary();
  renderPqForm();
  if (PQ.jobs.length) renderPqSets();
}

/* ---- library */
function pqRootHint() {
  const refs = Lib.roots.find((r) => r.id === 'pq-references'),
    outs = Lib.roots.find((r) => r.id === 'pq-outputs'),
    inbox = Lib.roots.find((r) => r.kind === 'inbox');
  const parts = [];
  if (refs || outs)
    parts.push(`Masters go to <code>${esc(refs?.path || '')}</code>, encodes to <code>${esc(outs?.path || '')}</code>`);
  if (inbox) parts.push(`or drop them into the inbox <code>${esc(inbox.path)}</code> (subfolders <code>references</code>, <code>encodes</code>, <code>other</code> set the role)`);
  return parts.length
    ? `${parts.join(', ')}. Copy with <code>scp</code>, <code>rsync</code> or any file transfer to the server, then press Refresh. Browser uploads resume after a dropped connection but suit files up to tens of GB; for larger masters copy them to the server.`
    : 'Copy files to the picture-quality folders on the server, then press Refresh.';
}
function pqLibShown() {
  const q = $('#pq-lib-q').value.trim().toLowerCase(),
    role = $('#pq-lib-role').value,
    tag = $('#pq-lib-tag').value.toLowerCase(),
    root = $('#pq-lib-root').value;
  return Lib.files.filter((f) => {
    const m = f.meta || {};
    if (role && (m.effective_role || 'none') !== role) return false;
    if (root && f.root !== root) return false;
    if (tag && !(m.tags || []).some((t) => t.toLowerCase() === tag)) return false;
    if (q) {
      const text = [f.name, f.relative, m.title, m.reference, m.description, ...(m.tags || []), ...(m.settings || []).map((s) => s.join(' '))].join(' ').toLowerCase();
      if (!text.includes(q)) return false;
    }
    return true;
  });
}
function renderPqLibrary() {
  const tagSel = $('#pq-lib-tag'),
    rootSel = $('#pq-lib-root'),
    keepTag = tagSel.value,
    keepRoot = rootSel.value;
  tagSel.innerHTML = '<option value="">All tags</option>' + (Lib.facets.tags || []).map(([t, n]) => `<option value="${esc(t)}">${esc(t)} (${n})</option>`).join('');
  tagSel.value = keepTag;
  tagSel.disabled = !(Lib.facets.tags || []).length;
  rootSel.innerHTML = '<option value="">All locations</option>' + Lib.roots.filter((r) => r.kinds?.pq !== false).map((r) => `<option value="${esc(r.id)}">${esc(r.label)}</option>`).join('');
  rootSel.value = keepRoot;
  $('#pq-tag-list').innerHTML = (Lib.facets.tags || []).map(([t]) => `<option value="${esc(t)}"></option>`).join('');
  const empty = $('#pq-lib-empty'),
    wrap = $('#pq-lib-wrap'),
    filters = $('#pq-lib-filters');
  if (Lib.error && !Lib.files.length) {
    $('#pq-lib-count').textContent = '';
    empty.innerHTML = `<p class="pq-warn">The file list could not be read: ${esc(Lib.error)}</p><div class="lib-empty-actions"><button type="button" data-empty="retry">Try again</button></div>`;
    empty.classList.remove('hidden');
    wrap.classList.add('hidden');
    filters.classList.add('hidden');
    return pqLibBindEmpty();
  }
  if (!Lib.files.length) {
    $('#pq-lib-count').textContent = 'No video files yet';
    empty.innerHTML = `<h3>Add your first files</h3><p>Picture quality compares an encode (or a capture) with its master. Add the master and one or more encodes to start.</p>
<div class="lib-empty-actions"><button type="button" class="primary" data-empty="pq-references">Upload masters</button><button type="button" data-empty="pq-outputs">Upload encodes</button><button type="button" data-empty="copy">Faster ways to copy large files</button></div>
<p class="muted-text">Live captures and TS uploads appear here too once they exist.</p>`;
    empty.classList.remove('hidden');
    wrap.classList.add('hidden');
    filters.classList.add('hidden');
    $('#pq-lib-selbar').classList.add('hidden');
    return pqLibBindEmpty();
  }
  empty.classList.add('hidden');
  wrap.classList.remove('hidden');
  filters.classList.remove('hidden');
  const shown = pqLibShown(),
    roles = Lib.facets.roles || {},
    refPath = $('#pq-reference').value;
  $('#pq-lib-count').textContent = `${shown.length === Lib.files.length ? '' : `${shown.length} of `}${Lib.files.length} file${Lib.files.length === 1 ? '' : 's'} · ${roles.reference || 0} reference${roles.reference === 1 ? '' : 's'}, ${roles.encode || 0} encode${roles.encode === 1 ? '' : 's'}, ${roles.capture || 0} capture${roles.capture === 1 ? '' : 's'}${Lib.truncated ? ' · list cut at the newest files' : ''}${Lib.available === false ? ' · names and roles need a newer server' : ''}`;
  $('#pq-lib-rows').innerHTML =
    shown
      .map((f) => {
        const m = f.meta || {},
          name = mediaName(f),
          isRef = refPath === f.path,
          isEnc = pqPicked(f.path),
          folder = f.relative && f.relative.includes('/') ? ' · ' + f.relative.slice(0, f.relative.lastIndexOf('/')) : '';
        const action = isRef
          ? `<button type="button" data-act="unref" aria-pressed="true" title="Chosen as the reference of the new comparison">Reference ✓</button>`
          : isEnc
            ? `<button type="button" data-act="unenc" aria-pressed="true" title="Chosen as an encode of the new comparison">Encode ✓</button>`
            : m.effective_role === 'reference'
              ? `<button type="button" data-act="ref">Use as reference</button>`
              : `<button type="button" data-act="enc">Add as encode</button>`;
        return `<tr data-path="${esc(f.path)}"${isRef || isEnc ? ' class="lib-in-use"' : ''}><td class="lib-pick"><input type="checkbox" data-pick ${PQ.libPicked.has(f.path) ? 'checked' : ''} aria-label="Select ${esc(name)}"/></td>
<td class="wrap lib-name"><b>${esc(name)}</b>${m.reference ? ` <span class="badge">ID ${esc(m.reference)}</span>` : ''}<small class="mono">${esc(f.name)} · ${esc(f.root_label || f.root)}${esc(folder)}</small>${m.description ? `<small class="lib-desc">${esc(m.description)}</small>` : ''}</td>
<td>${pqRoleChip(m.effective_role)}</td><td class="wrap lib-tags">${pqTags(m.tags)}</td><td class="num">${fmtBytes(f.size)}</td><td class="mono">${fmtTime(f.mtime)}</td>
<td class="nowrap lib-actions">${action}${Lib.available ? `<button type="button" data-act="edit" aria-expanded="${PQ.editing === f.path}">Edit</button>` : ''}${pqTsButton(f.path)}${f.delete_api === '/api/library/file' ? `<button type="button" data-act="delete" class="danger-text" aria-label="Delete ${esc(name)}" title="Delete this file">×</button>` : ''}</td></tr>${PQ.editing === f.path ? pqEditRow(f) : ''}`;
      })
      .join('') || `<tr><td colspan="7" class="muted-text">No file matches the filters. <button type="button" class="link" data-act="clear-filters">Clear filters</button></td></tr>`;
  $('#pq-lib-all').checked = shown.length > 0 && shown.every((f) => PQ.libPicked.has(f.path));
  pqLibSelbar();
  const edit = $('#pq-lib-rows .lib-edit-row');
  if (edit && !edit.contains(document.activeElement) && PQ.focusEdit) {
    PQ.focusEdit = false;
    edit.querySelector('[data-k="title"]').focus();
  }
}
function pqLibBindEmpty() {
  $$('#pq-lib-empty [data-empty]').forEach(
    (b) =>
      (b.onclick = () => {
        const what = b.dataset.empty;
        if (what === 'retry') return loadPq();
        if (what === 'copy') return pqShowCopyHint();
        pqPickUpload(what);
      }),
  );
}
function pqEditRow(f) {
  const m = f.meta || {},
    auto = Lib.roots.find((r) => r.id === f.root)?.default_role;
  return `<tr class="lib-edit-row" data-edit="${esc(f.path)}"><td></td><td colspan="6"><div class="lib-edit" role="group" aria-label="Edit ${esc(mediaName(f))}">
<label>Name<input data-k="title" maxlength="120" value="${esc(m.title || '')}" placeholder="${esc(mediaStem(f.name))}"/></label>
<label>Role<select data-k="role"><option value="">Automatic${auto ? ` (${PQ_ROLES[auto] || auto})` : ''}</option>${Object.entries(PQ_ROLES).map(([k, v]) => `<option value="${k}" ${m.role === k ? 'selected' : ''}>${v}</option>`).join('')}</select></label>
<label>Tags<input data-k="tags" list="pq-tag-list" value="${esc((m.tags || []).join(', '))}" placeholder="comma separated"/></label>
<label>ID / ticket<input data-k="reference" maxlength="64" value="${esc(m.reference || '')}"/></label>
<label class="lib-edit-desc">Description<textarea data-k="description" rows="2" maxlength="2000">${esc(m.description || '')}</textarea></label>
<div class="lib-edit-actions"><span class="pq-warn" data-err role="alert"></span><button type="button" data-act="more">Encoder settings…</button><button type="button" data-act="cancel-edit">Cancel</button><button type="button" class="primary" data-act="save-edit">Save</button></div></div></td></tr>`;
}
function pqLibSelbar() {
  const n = PQ.libPicked.size;
  $('#pq-lib-selbar').classList.toggle('hidden', !n);
  $('#pq-lib-selcount').textContent = `${n} selected`;
  $$('#pq-lib-selbar [data-bulk="tag-add"], #pq-lib-selbar [data-bulk="tag-remove"], #pq-bulk-role, #pq-bulk-tag').forEach((el) => (el.disabled = !Lib.available));
}
async function pqSaveEdit(path) {
  const row = $(`#pq-lib-rows .lib-edit-row[data-edit="${CSS.escape(path)}"]`),
    val = (k) => row.querySelector(`[data-k="${k}"]`).value;
  const body = {path, title: val('title').trim(), reference: val('reference').trim(), description: val('description'), role: val('role'), tags: pqParseTags(val('tags'))};
  try {
    const saved = await api('/api/library/meta', {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const f = Lib.byPath.get(path);
    if (f) f.meta = {...f.meta, ...saved};
    PQ.editing = null;
    toast(`Saved ${mediaName(f || {path})}`);
    await loadLibrary(); // facets and roles
    $(`#pq-lib-rows tr[data-path="${CSS.escape(path)}"] [data-act="edit"]`)?.focus();
  } catch (e) {
    row.querySelector('[data-err]').textContent = e.message;
  }
}
function pqEditMore(path) {
  const f = Lib.byPath.get(path);
  if (!f) return;
  openMetaDialog({
    heading: 'File details',
    file: f.path,
    meta: f.meta,
    extended: true,
    autoRole: Lib.roots.find((r) => r.id === f.root)?.default_role,
    submit: 'Save',
    onSave: async (data) => {
      await api('/api/library/meta', {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path, ...data})});
      PQ.editing = null;
      toast(`Saved ${data.title || mediaStem(f.name)}`);
      await loadLibrary();
    },
  });
}
async function pqDeleteFile(path) {
  const f = Lib.byPath.get(path);
  if (!f || !confirm(`Delete ${mediaName(f)} (${fmtBytes(f.size)})?\n\n${f.path}\n\nThe file is removed from the server. This cannot be undone. Comparisons already made keep their results.`)) return;
  try {
    await api('/api/library/file', {method: 'DELETE', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({path})});
    pqDropPath(path);
    PQ.libPicked.delete(path);
    if ($('#pq-reference').value === path) $('#pq-reference').value = '';
    toast(`Deleted ${f.name}`);
    await loadLibrary();
  } catch (e) {
    toast(e.message);
  }
}
$('#pq-lib-rows').addEventListener('click', (event) => {
  const button = event.target.closest('button[data-act]');
  if (!button) return;
  const act = button.dataset.act,
    path = button.closest('[data-path], [data-edit]')?.dataset.path || button.closest('[data-edit]')?.dataset.edit;
  if (act === 'clear-filters') {
    $('#pq-lib-q').value = $('#pq-lib-role').value = $('#pq-lib-tag').value = $('#pq-lib-root').value = '';
    return renderPqLibrary();
  }
  if (act === 'ref') return pqSetReference(path, true);
  if (act === 'unref') return pqSetReference('', false);
  if (act === 'enc') return togglePqOutput(path, true);
  if (act === 'unenc') return togglePqOutput(path, false);
  if (act === 'ts') return pqTransport(path);
  if (act === 'delete') return pqDeleteFile(path);
  if (act === 'edit') {
    PQ.editing = PQ.editing === path ? null : path;
    PQ.focusEdit = !!PQ.editing;
    return renderPqLibrary();
  }
  if (act === 'cancel-edit') {
    PQ.editing = null;
    renderPqLibrary();
    return $(`#pq-lib-rows tr[data-path="${CSS.escape(path)}"] [data-act="edit"]`)?.focus();
  }
  if (act === 'save-edit') return pqSaveEdit(path);
  if (act === 'more') return pqEditMore(path);
});
$('#pq-lib-rows').addEventListener('keydown', (event) => {
  const row = event.target.closest('.lib-edit-row');
  if (!row) return;
  if (event.key === 'Escape') {
    event.preventDefault();
    row.querySelector('[data-act="cancel-edit"]').click();
  } else if (event.key === 'Enter' && event.target.tagName === 'INPUT') {
    event.preventDefault();
    pqSaveEdit(row.dataset.edit);
  }
});
$('#pq-lib-rows').addEventListener('change', (event) => {
  if (!event.target.matches('[data-pick]')) return;
  const path = event.target.closest('[data-path]').dataset.path;
  event.target.checked ? PQ.libPicked.add(path) : PQ.libPicked.delete(path);
  $('#pq-lib-all').checked = pqLibShown().every((f) => PQ.libPicked.has(f.path));
  pqLibSelbar();
});
$('#pq-lib-all').onchange = () => {
  for (const f of pqLibShown()) $('#pq-lib-all').checked ? PQ.libPicked.add(f.path) : PQ.libPicked.delete(f.path);
  renderPqLibrary();
};
['#pq-lib-q', '#pq-lib-role', '#pq-lib-tag', '#pq-lib-root'].forEach((id) => ($(id)[id === '#pq-lib-q' ? 'oninput' : 'onchange'] = renderPqLibrary));
async function pqBulk(body, done) {
  try {
    const r = await api('/api/library/meta/bulk', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({paths: [...PQ.libPicked], ...body})});
    toast(`${done} on ${r.updated} file${r.updated === 1 ? '' : 's'}`);
    await loadLibrary();
  } catch (e) {
    toast(e.message);
  }
}
$('#pq-lib-selbar').addEventListener('click', (event) => {
  const what = event.target.closest('button[data-bulk]')?.dataset.bulk;
  if (!what) return;
  const paths = [...PQ.libPicked],
    tag = $('#pq-bulk-tag').value.trim();
  if (what === 'clear') {
    PQ.libPicked.clear();
    return renderPqLibrary();
  }
  if (what === 'reference') {
    if (paths.length !== 1) return toast('Tick exactly one file to use it as the reference');
    return pqSetReference(paths[0], true);
  }
  if (what === 'encodes') {
    const ref = $('#pq-reference').value;
    paths.filter((p) => p !== ref).forEach((p) => togglePqOutput(p, true));
    return pqScrollToForm();
  }
  if (!tag) return $('#pq-bulk-tag').focus(), toast('Type the tag first');
  pqBulk(what === 'tag-add' ? {tags_add: [tag]} : {tags_remove: [tag]}, what === 'tag-add' ? `Tag "${tag}" added` : `Tag "${tag}" removed`);
});
$('#pq-bulk-role').onchange = () => {
  const role = $('#pq-bulk-role').value;
  $('#pq-bulk-role').value = '';
  if (role) pqBulk({role}, `Role set to ${PQ_ROLES[role].toLowerCase()}`);
};
$('#pq-bulk-tag').onkeydown = (event) => {
  if (event.key === 'Enter') {
    event.preventDefault();
    $('#pq-lib-selbar [data-bulk="tag-add"]').click();
  }
};

/* ---- add files (cycle 32: Upload masters / Upload encodes are buttons; the menu keeps the inbox and the large-file advice) */
function pqMenu(open) {
  const menu = $('#pq-add-menu'),
    button = $('#pq-add-files');
  menu.hidden = !open;
  button.setAttribute('aria-expanded', String(open));
  if (open) menu.querySelector('[role="menuitem"]')?.focus();
}
$('#pq-add-files').onclick = () => pqMenu($('#pq-add-menu').hidden);
$('#pq-add-menu').addEventListener('keydown', (event) => {
  const items = $$('#pq-add-menu [role="menuitem"]'),
    i = items.indexOf(document.activeElement);
  if (event.key === 'Escape') {
    pqMenu(false);
    $('#pq-add-files').focus();
  } else if (event.key === 'ArrowDown' || event.key === 'ArrowUp') {
    event.preventDefault();
    items[(i + (event.key === 'ArrowDown' ? 1 : items.length - 1)) % items.length].focus();
  } else if (event.key === 'Tab') pqMenu(false);
});
document.addEventListener('click', (event) => {
  if (!$('#pq-add-menu').hidden && !event.target.closest('.pq-menu-wrap')) pqMenu(false);
});
$('#pq-add-menu').addEventListener('click', (event) => {
  const item = event.target.closest('[role="menuitem"]');
  if (!item) return;
  pqMenu(false);
  if (item.dataset.menu === 'copy-hint') largeFileHint();
});
function pqUploadOptions(place, target, role) {
  return {
    place, target, expect: 'video', role, extended: true,
    refresh: () => loadLibrary(),
    next: (result) => {
      const path = result?.path,
        links = [];
      if (target === 'pq-references' && path) links.push({ label: 'Compare against this master', run: () => pqOpenWith(path) });
      links.push({
        label: target === 'pq-inbox' ? 'Show in library (inbox)' : 'Show in library',
        run: () => {
          show('quality');
          $('#pq-library').scrollIntoView?.({ block: 'start' });
        },
      });
      return links;
    },
  };
}
PQ.uploadMasters = UploadButton($('#pq-upload-masters-btn'), $('#pq-upload-masters'), pqUploadOptions('Masters', 'pq-references', 'reference'));
PQ.uploadEncodes = UploadButton($('#pq-upload-encodes-btn'), $('#pq-upload-encodes'), pqUploadOptions('Encodes', 'pq-outputs', 'encode'));
PQ.uploadInbox = UploadButton($('#pq-upload-inbox-btn'), $('#pq-upload-inbox'), pqUploadOptions('Inbox', 'pq-inbox', ''));
function pqPickUpload(target) {
  ({ 'pq-references': PQ.uploadMasters, 'pq-outputs': PQ.uploadEncodes, 'pq-inbox': PQ.uploadInbox })[target]?.open();
}
/* Dropped files ask for their role in one line (no remembered choice). */
function pqAskRole(files) {
  const box = $('#pq-drop-role'),
    n = files.length;
  box.hidden = false;
  box.innerHTML = `<span>Add ${n} file${n === 1 ? '' : 's'} as:</span><button type="button" data-role="masters">Masters</button><button type="button" data-role="encodes">Encodes</button><button type="button" data-role="inbox">Inbox: decide later</button><button type="button" data-role="cancel" data-safe>Cancel</button>`;
  box.querySelector('button').focus();
  const close = (role) => {
    box.hidden = true;
    box.innerHTML = '';
    ({ masters: PQ.uploadMasters, encodes: PQ.uploadEncodes, inbox: PQ.uploadInbox })[role]?.add(files);
  };
  box.onclick = (e) => {
    const b = e.target.closest('button[data-role]');
    if (b) close(b.dataset.role);
  };
  box.onkeydown = (e) => e.key === 'Escape' && close('cancel');
}
uploadDropZone($('#pq-drop'), { onFiles: pqAskRole });
uploadHelp();
uploadsRestore();

/* ---- new comparison: 1 reference, 2 encodes, 3 settings */
function pqProbe(path) {
  if (!PQ.probes.has(path))
    PQ.probes.set(path, api('/api/pq/probe?path=' + encodeURIComponent(path)).catch((e) => {
      PQ.probes.delete(path);
      throw e;
    }));
  return PQ.probes.get(path);
}
function renderPqForm() {
  const reference = $('#pq-reference'),
    current = reference.value,
    option = (f) => `<option value="${esc(f.path)}">${esc(mediaName(f))}${f.meta?.title ? ` · ${esc(f.name)}` : ''} · ${fmtBytes(f.size)}</option>`;
  const refs = Lib.files.filter((f) => f.meta?.effective_role === 'reference'),
    others = Lib.files.filter((f) => f.meta?.effective_role !== 'reference');
  reference.innerHTML =
    `<option value="">${Lib.files.length ? 'Choose the master…' : 'No files yet: add a master first'}</option>` +
    (refs.length ? `<optgroup label="References">${refs.map(option).join('')}</optgroup>` : '') +
    (others.length ? `<optgroup label="${refs.length ? 'Other files' : 'All files'}">${others.map(option).join('')}</optgroup>` : '');
  if (current && !Lib.byPath.has(current)) reference.insertAdjacentHTML('beforeend', `<option value="${esc(current)}">${esc(mediaStem(current))}</option>`);
  reference.value = current;
  renderPqOutputs();
  renderPqSelected();
}
function renderPqOutputs() {
  const refPath = $('#pq-reference').value,
    ref = Lib.byPath.get(refPath),
    filter = $('#pq-output-filter').value.trim().toLowerCase(),
    all = $('#pq-all-roles').checked,
    sameTags = $('#pq-same-tags').checked,
    refTags = new Set((ref?.meta?.tags || []).map((t) => t.toLowerCase()));
  $('#pq-same-tags').disabled = !refTags.size;
  $('#pq-same-tags').parentElement.title = refTags.size ? '' : 'The reference has no tags';
  const sameFile = !!PQ.refInfo?.mpts && PQ.refInfo.path === refPath; // an MPTS reference may also be an encode (other service)
  const candidates = Lib.files.filter((f) => f.path !== refPath || sameFile);
  const shown = candidates.filter((f) => {
    const m = f.meta || {};
    if (!all && !pqPicked(f.path) && f.path !== refPath && !['encode', 'capture', ''].includes(m.effective_role || '')) return false;
    if (sameTags && refTags.size && !(m.tags || []).some((t) => refTags.has(t.toLowerCase()))) return false;
    return !filter || [mediaName(f), f.name, ...(m.tags || [])].join(' ').toLowerCase().includes(filter);
  });
  $('#pq-outputs').innerHTML = shown.length
    ? shown
        .map((f) => `<label class="check pq-pick"><input type="checkbox" value="${esc(f.path)}" ${pqPicked(f.path) ? 'checked' : ''}/><span><b>${esc(mediaName(f))}</b>${f.path === refPath ? ' <span class="lib-tag">same file as the reference</span>' : ''} ${pqRoleChip(f.meta?.effective_role)}${pqTags(f.meta?.tags)}<small class="mono">${esc(f.name)} · ${fmtBytes(f.size)} · ${fmtTime(f.mtime)}</small></span></label>`)
        .join('')
    : `<p class="muted-text pq-empty-line">${candidates.length ? `No ${all ? '' : 'encode or capture '}file matches.${all ? '' : ' Tick “Show all files” to pick any file.'}` : 'Add encodes to the library first (Add files ▸ Upload encodes).'}</p>`;
}
$('#pq-outputs').addEventListener('change', (event) => {
  if (event.target.matches('input[type="checkbox"]')) togglePqOutput(event.target.value, event.target.checked);
});
/* PQ.selected: entry key -> item. The first entry of a file is keyed by its path; more services of one MPTS file add
   path#svc<n> entries (cycle 26). */
const pqEntries = (path) => [...PQ.selected].filter(([, item]) => item.path === path);
const pqPicked = (path) => pqEntries(path).length > 0;
function pqDropPath(path) {
  const entries = pqEntries(path);
  entries.forEach(([key]) => PQ.selected.delete(key));
  return entries.length > 0;
}
const pqRefStream = () => ($('#pq-ref-stream').value === '' ? null : +$('#pq-ref-stream').value);
const pqRefService = () => ($('#pq-ref-service').value === '' ? null : +$('#pq-ref-service').value);
/* First service with video that is not `avoid` (the reference's, or one already chosen) or null. */
const pqFreeService = (info, avoid) => info.programs.find((p) => p.video.length && !avoid.has(p.service_id)) || null;
function pqUseService(item, service) {
  const p = item.info.programs.find((x) => x.service_id === service);
  Object.assign(item, {program: p ? p.service_id : null, stream: p?.video[0] ? p.video[0].index : null, pidManual: false, audio_pid: null});
}
function pqInitItem(item) {
  const info = item.info;
  if (!info.mpts) return Object.assign(item, {stream: info.streams[0].index});
  const withVideo = info.programs.filter((p) => p.video.length);
  const sameFile = PQ.refInfo?.mpts && PQ.refInfo.path === item.path;
  if (withVideo.length === 1) pqUseService(item, withVideo[0].service_id);
  else if (sameFile) {
    const free = pqFreeService(info, new Set([pqRefService()]));
    if (free) {
      pqUseService(item, free.service_id);
      item.auto = true; // follows the reference's service until the user chooses
    }
  }
}
function pqRepreselect() {
  for (const item of PQ.selected.values()) {
    if (!item.auto || !item.info?.mpts) continue;
    const free = pqFreeService(item.info, new Set([pqRefService()]));
    if (free) pqUseService(item, free.service_id);
  }
}
async function togglePqOutput(path, on) {
  if (!path) return;
  if (!on) {
    pqDropPath(path);
    return pqFormChanged();
  }
  if (pqPicked(path)) return;
  if (path === $('#pq-reference').value && !(PQ.refInfo?.mpts && PQ.refInfo.path === path)) return toast('This file is the reference; choose another reference first');
  if (PQ.selected.size >= PQ.maxOutputs) {
    pqFormChanged();
    return toast(`At most ${PQ.maxOutputs} encodes per comparison set`);
  }
  PQ.selected.set(path, {path, stream: null, program: null, audio_pid: null, scan: 'auto', info: null, adv: false});
  pqFormChanged();
  try {
    const info = await pqProbe(path),
      item = PQ.selected.get(path);
    if (!info.streams.length) throw new Error(`${path.split('/').pop()} has no video stream`);
    if (item) {
      item.info = info;
      pqInitItem(item);
    }
  } catch (e) {
    toast(e.message);
    pqDropPath(path);
  }
  pqFormChanged();
}
function pqAnotherService(key) {
  const item = PQ.selected.get(key);
  if (!item?.info?.mpts) return;
  if (PQ.selected.size >= PQ.maxOutputs) return toast(`At most ${PQ.maxOutputs} encodes per comparison set`);
  const used = new Set(pqEntries(item.path).map(([, i]) => i.program));
  if (PQ.refInfo?.path === item.path) used.add(pqRefService());
  const copy = {path: item.path, stream: null, program: null, audio_pid: null, scan: item.scan, info: item.info, adv: false};
  const free = pqFreeService(item.info, used);
  if (free) pqUseService(copy, free.service_id);
  PQ.selected.set(`${item.path}#svc${Date.now().toString(36)}${PQ.selected.size}`, copy);
  pqFormChanged();
}
function pqFormChanged() {
  renderPqOutputs();
  renderPqSelected();
  if (!$('#pq-lib-wrap').classList.contains('hidden') && !$('#pq-lib-rows').contains(document.activeElement?.closest('.lib-edit-row'))) {
    const focused = document.activeElement?.closest('#pq-lib-rows tr[data-path]')?.dataset.path,
      act = document.activeElement?.dataset?.act;
    renderPqLibrary();
    if (focused && act) $(`#pq-lib-rows tr[data-path="${CSS.escape(focused)}"] .lib-actions button`)?.focus();
  }
}
function renderPqSelected() {
  const refStream = PQ.refInfo?.streams.find((x) => x.index === pqRefStream());
  $('#pq-selected').innerHTML = PQ.selected.size
    ? [...PQ.selected]
        .map(([key, item]) => {
          const path = item.path,
            f = Lib.byPath.get(path) || {path, name: path.split('/').pop()},
            streams = item.info?.streams || [],
            s = streams.find((x) => x.index === item.stream),
            mp = !!item.info?.mpts,
            ts = streams.some((x) => x.pid != null),
            sameFile = PQ.refInfo?.mpts && PQ.refInfo.path === path,
            sameStream = sameFile && s && refStream && s.pid === refStream.pid;
          const detail = item.info ? (s ? pqStreamShort(s) : mp ? 'choose the service' : 'no video stream') : 'reading…';
          const service = mp ? `<label class="pq-svc-pick">Service<select data-k="service" aria-label="Service of ${esc(f.name)}">${pqServiceOptions(item.info, item.program)}</select></label>` : '';
          const audio = mp ? `<label>Audio PID (label only)<select data-k="audio_pid">${pqAudioOptions(item.info, item.program, item.audio_pid)}</select></label>` : '';
          return `<div class="pq-enc" data-key="${esc(key)}" data-path="${esc(path)}"><div class="pq-enc-main"><b title="${esc(f.name)}">${esc(mediaName(f))}</b>${sameFile ? ' <span class="lib-tag">same file as reference</span>' : ''}<small class="mono">${esc(detail)}${streams.length > 1 && !mp ? ` · stream #${item.stream} of ${streams.length}` : ''}${item.info?.probe === 'deep' ? ' · probed deeply: the file starts mid-GOP' : ''}</small>${service}${sameStream ? '<small class="pq-warn">Same stream as the reference: scores will be near-perfect</small>' : ''}${mp ? '<button type="button" class="link" data-another>+ another service of this file</button>' : ''}</div>
<details class="pq-adv pq-enc-adv" ${item.adv ? 'open' : ''}><summary>${mp ? 'Advanced: PIDs and scan' : 'Advanced'}</summary><div class="field-row"><label>${ts ? 'Video PID' : 'Video stream'}<select data-k="stream">${item.stream == null ? '<option value="" selected>Choose…</option>' : ''}${streams.map((x) => `<option value="${x.index}" ${x.index === item.stream ? 'selected' : ''}>${esc(ts ? pqPidLabel(x) : pqStream(x))}</option>`).join('')}</select></label>${audio}<label>Scan<select data-k="scan">${Object.entries(PQ_SCANS).map(([value, text]) => `<option value="${value}" ${value === item.scan ? 'selected' : ''}>${text}</option>`).join('')}</select></label></div></details>
<button type="button" class="icon pq-enc-remove" data-remove aria-label="Remove ${esc(mediaName(f))} from the comparison" title="Remove">×</button></div>`;
        })
        .join('')
    : '<p class="muted-text pq-empty-line">No encode chosen yet. Tick files below, or press “Add as encode” in the library.</p>';
  $$('#pq-selected .pq-enc').forEach((row) => {
    const item = PQ.selected.get(row.dataset.key);
    row.querySelector('details').ontoggle = (e) => (item.adv = e.target.open);
    row.querySelectorAll('select').forEach((select) => (select.onchange = () => {
      const k = select.dataset.k;
      if (k === 'service') {
        item.auto = false;
        pqUseService(item, select.value === '' ? null : +select.value);
      } else if (k === 'stream') {
        item.stream = select.value === '' ? null : +select.value;
        const x = item.info.streams.find((y) => y.index === item.stream);
        if (item.info.mpts && x) Object.assign(item, {program: x.program, pidManual: true, auto: false, audio_pid: null});
      } else if (k === 'audio_pid') item.audio_pid = select.value === '' ? null : +select.value;
      else item[k] = select.value;
      if (k !== 'scan') renderPqSelected();
    }));
    row.querySelector('[data-another]')?.addEventListener('click', () => pqAnotherService(row.dataset.key));
    row.querySelector('[data-remove]').onclick = () => {
      const next = row.nextElementSibling || row.previousElementSibling;
      PQ.selected.delete(row.dataset.key);
      pqFormChanged();
      (next && $(`#pq-selected .pq-enc[data-key="${CSS.escape(next.dataset.key || '')}"] [data-remove]`) || $('#pq-output-filter')).focus();
    };
  });
  pqUpdateSteps();
}
function pqAvgRun() {
  const done = PQ.jobs.filter((j) => j.status === 'complete' && j.started && j.finished).slice(0, 10);
  return done.length ? done.reduce((s, j) => s + (j.finished - j.started), 0) / done.length : null;
}
function pqUpdateSteps() {
  const refPath = $('#pq-reference').value,
    refReady = !!refPath && $('#pq-ref-stream').value !== '',
    items = [...PQ.selected.values()],
    ready = items.filter((i) => i.stream != null).length,
    chooseSvc = items.filter((i) => i.info && i.stream == null).length,
    n = items.length;
  $('#pq-step-1').classList.toggle('done', refReady);
  $('#pq-step-2').classList.toggle('done', n > 0 && ready === n);
  $('#pq-step-3').classList.toggle('done', refReady && n > 0 && ready === n);
  let text = '';
  if (!refPath) text = 'Step 1: choose the master to compare against.';
  else if (!refReady && PQ.refInfo?.mpts) text = `Step 1: choose which service of ${PQ.refInfo.name} is the reference.`;
  else if (!refReady) text = 'Reading the reference…';
  else if (!n) text = 'Step 2: add at least one encode.';
  else if (chooseSvc) text = `Choose the service for ${chooseSvc} encode${chooseSvc === 1 ? '' : 's'}.`;
  else if (ready < n) text = `Reading ${n - ready} encode${n - ready === 1 ? '' : 's'}…`;
  else {
    const avg = pqAvgRun(),
      ahead = PQ.jobs.filter((j) => j.status === 'queued' || j.status === 'running').length;
    text = `${n} comparison${n === 1 ? '' : 's'}${ahead ? ` after ${ahead} already queued or running` : ', starts right away'}.`;
    text += avg ? ` Recent comparisons took about ${pqDur(avg)} each, so expect results in about ${pqDur(avg * (n + ahead))}.` : ' Time depends on length and resolution; you can leave this page meanwhile.';
  }
  $('#pq-estimate').textContent = text;
  const submit = $('#pq-submit');
  submit.disabled = !(refReady && n && ready === n);
  submit.textContent = PQ.appendTo ? `Add ${n || ''} to the set`.replace('  ', ' ') : n > 1 ? `Start ${n} comparisons` : 'Start comparison';
  const note = $('#pq-append-note');
  note.classList.toggle('hidden', !PQ.appendTo);
  if (PQ.appendTo) {
    note.innerHTML = `Adding to the set <b>${esc(PQ.appendTo.name)}</b>. <button type="button" class="link" id="pq-append-cancel">Start a new set instead</button>`;
    $('#pq-append-cancel').onclick = () => {
      PQ.appendTo = null;
      $('#pq-set-name').disabled = false;
      pqUpdateSteps();
    };
  }
  $('#pq-set-name').disabled = !!PQ.appendTo;
  $('#pq-set-name').placeholder = refPath ? `e.g. ${pqSideName({path: refPath, name: refPath})} ladder ${new Date().toISOString().slice(0, 10)}` : 'e.g. Ladder test 2026-11-21';
}
async function pqSetReference(path, scroll) {
  $('#pq-reference').value = path;
  await pqReferenceChanged();
  if (scroll) pqScrollToForm();
}
function pqRefDetail() {
  const info = PQ.refInfo,
    path = $('#pq-reference').value,
    f = Lib.byPath.get(path),
    s = info.streams.find((x) => x.index === pqRefStream()) || (info.mpts ? null : info.streams[0]),
    tail = `${esc(info.format || '')} · ${info.duration ? fmtSec(info.duration) : 'unknown duration'}${info.probe === 'deep' ? ' · probed deeply: the file starts mid-GOP' : ''}`;
  if (info.mpts) {
    const sel = info.programs.find((p) => p.service_id === pqRefService());
    return `MPTS · ${info.programs.length} services · ${s ? `service ${esc(sel ? pqSvcName(sel) : s.program)} · video PID ${s.pid} (${pqPidHex(s.pid)}) · ${esc(pqStreamShort(s))}` : 'choose the reference service'} · ${tail}${f?.meta?.tags?.length ? ' · ' + pqTags(f.meta.tags) : ''}`;
  }
  return `${s ? esc(pqStreamShort(s)) : '<span class="pq-warn">no video stream</span>'} · ${tail}${info.streams.length > 1 ? ` · ${info.streams.length} video streams (see Stream and scan)` : ''}${f?.meta?.tags?.length ? ' · ' + pqTags(f.meta.tags) : ''}`;
}
function pqRefAudio() {
  const info = PQ.refInfo;
  $('#pq-ref-audio').innerHTML = info?.mpts ? pqAudioOptions(info, pqRefService(), null) : '';
}
function pqRefChosen() {
  pqRefAudio();
  if (PQ.refInfo) $('#pq-ref-info').innerHTML = pqRefDetail();
  pqRepreselect();
  renderPqSelected();
}
async function pqReferenceChanged() {
  const path = $('#pq-reference').value;
  PQ.refInfo = null;
  pqFormChanged();
  $('#pq-ref-stream').innerHTML = '';
  $('#pq-ref-service').innerHTML = '';
  $('#pq-ref-service-wrap').classList.add('hidden');
  $('#pq-ref-audio-wrap').classList.add('hidden');
  $('#pq-ref-info').textContent = path ? 'Reading…' : '';
  pqUpdateSteps();
  if (!path) return;
  try {
    const info = await pqProbe(path);
    if ($('#pq-reference').value !== path) return;
    const ts = info.streams.some((s) => s.pid != null),
      onlyOne = info.mpts && info.programs.filter((p) => p.video.length).length === 1;
    PQ.refInfo = info;
    if (!info.mpts && pqDropPath(path)) toast('The new reference was removed from the encodes');
    $('#pq-ref-stream').innerHTML = (info.mpts ? '<option value="">Choose…</option>' : '') + info.streams.map((s) => `<option value="${s.index}">${esc(ts ? pqPidLabel(s) : pqStream(s))}</option>`).join('');
    $('#pq-ref-stream-label').textContent = ts ? 'Video PID' : 'Video stream';
    $('#pq-ref-adv-sum').textContent = info.mpts ? 'Advanced: PIDs and scan' : 'Stream and scan';
    $('#pq-ref-service-wrap').classList.toggle('hidden', !info.mpts);
    $('#pq-ref-audio-wrap').classList.toggle('hidden', !info.mpts);
    if (info.mpts) {
      $('#pq-ref-service').innerHTML = pqServiceOptions(info, null);
      if (onlyOne) {
        $('#pq-ref-service').value = String(info.programs.find((p) => p.video.length).service_id);
        $('#pq-ref-stream').value = String(info.programs.find((p) => p.video.length).video[0].index);
      }
    }
    pqRefAudio();
    $('#pq-ref-info').innerHTML = pqRefDetail();
    pqRepreselect();
    pqFormChanged();
  } catch (e) {
    if (pqDropPath(path)) pqFormChanged();
    $('#pq-ref-info').innerHTML = `<span class="pq-warn">${esc(e.message)}</span>`;
  }
  pqUpdateSteps();
}
function pqScrollToForm() {
  pqFormOpen(true);
  $('#pq-new').scrollIntoView({behavior: 'smooth', block: 'start'});
}
function pqFormOpen(open) {
  $('#pq-form').classList.toggle('hidden', !open);
  $('#pq-new-toggle').setAttribute('aria-expanded', String(open));
  $('#pq-new-toggle').textContent = open ? 'Hide' : 'Show';
}
$('#pq-new-toggle').onclick = () => pqFormOpen($('#pq-form').classList.contains('hidden'));
$('#pq-new-btn').onclick = () => {
  pqScrollToForm();
  $('#pq-reference').focus({preventScroll: true});
};
$('#pq-reference').onchange = pqReferenceChanged;
$('#pq-ref-service').onchange = () => {
  const info = PQ.refInfo,
    service = pqRefService(),
    p = info?.programs.find((x) => x.service_id === service);
  $('#pq-ref-stream').value = p?.video[0] ? String(p.video[0].index) : '';
  pqRefChosen();
};
$('#pq-ref-stream').onchange = () => {
  const info = PQ.refInfo,
    s = info?.streams.find((x) => x.index === pqRefStream());
  if (info?.mpts) $('#pq-ref-service').value = s?.program != null ? String(s.program) : '';
  pqRefChosen();
  pqUpdateSteps();
};
$('#pq-output-filter').oninput = renderPqOutputs;
$('#pq-same-tags').onchange = $('#pq-all-roles').onchange = renderPqOutputs;
$('#pq-refresh').onclick = () => {
  PQR.checked = false;
  loadPq();
};
function pqResetForm() {
  $('#pq-reference').value = '';
  PQ.selected.clear();
  PQ.appendTo = null;
  $('#pq-set-name').value = '';
  $('#pq-form').elements.manual_offset_s.value = '';
  pqReferenceChanged();
}
$('#pq-reset').onclick = pqResetForm;
/* Request body of one side: stream index as before, plus the service / PID choice of an MPTS file (cycle 26). */
function pqSideBody(item) {
  const side = {path: item.path, stream: item.stream, scan: item.scan, meta: pqSnapshot(item.path)};
  if (item.info?.mpts) {
    const s = item.info.streams.find((x) => x.index === item.stream);
    if (item.program != null) side.program = item.program;
    if (item.pidManual && s?.pid != null) side.video_pid = s.pid;
    if (item.audio_pid != null) side.audio_pid = item.audio_pid;
  }
  return side;
}
function pqSnapshot(path) {
  const m = Lib.byPath.get(path)?.meta;
  return m && Lib.available ? {title: m.title || '', role: m.effective_role || '', tags: m.tags || [], settings: m.settings || []} : undefined;
}
$('#pq-form').onsubmit = async (e) => {
  e.preventDefault();
  const f = e.target.elements,
    outputs = [...PQ.selected.values()].map((item) => pqSideBody(item));
  if (!f.reference.value || f.ref_stream.value === '') return toast(PQ.refInfo?.mpts ? `Choose which service of ${PQ.refInfo.name} is the reference` : 'Choose the reference and wait until it has been read');
  if (!outputs.length) return toast('Add at least one encode');
  if (outputs.some((o) => o.stream == null)) return toast('Wait until every encode has been read');
  const duration = +f.max_duration_s.value;
  if (!(duration >= 5 && duration <= PQ.maxSeconds)) {
    f.max_duration_s.focus();
    return toast(`Compare between 5 and ${PQ.maxSeconds} seconds`);
  }
  const refItem = {path: f.reference.value, stream: +f.ref_stream.value, program: pqRefService(), scan: f.ref_scan.value, info: PQ.refInfo,
      audio_pid: f.ref_audio.value === '' ? null : +f.ref_audio.value, pidManual: PQ.refInfo?.mpts && pqRefService() == null};
  if (PQ.refInfo?.mpts) {
    const p = PQ.refInfo.programs.find((x) => x.service_id === refItem.program);
    refItem.pidManual = !p || p.video[0]?.index !== refItem.stream;
  }
  const body = {reference: pqSideBody(refItem),
    outputs, model: f.model.value, max_duration_s: duration, extended: f.extended.checked};
  if (PQ.appendTo) body.batch = PQ.appendTo.batch;
  else body.batch_name = f.batch_name.value.trim();
  if (f.manual_offset_s.value.trim() !== '') body.manual_offset_s = +f.manual_offset_s.value;
  $('#pq-submit').disabled = true;
  try {
    const created = await api('/api/pq/jobs', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    const batch = created[0]?.batch || created[0]?.id;
    toast(`${created.length} comparison${created.length === 1 ? '' : 's'} queued`);
    PQ.selected.clear();
    PQ.appendTo = null;
    $('#pq-set-name').value = '';
    pqFormChanged();
    PQ.openSets.add(batch);
    await loadPqJobs();
    $(`#pq-sets .pq-set[data-set="${CSS.escape(batch)}"]`)?.scrollIntoView({behavior: 'smooth', block: 'center'});
  } catch (x) {
    toast(x.message);
    pqUpdateSteps();
  }
};

/* ---- comparison sets (jobs grouped by batch; old jobs without batch are their own set) */
async function loadPqJobs() {
  clearTimeout(PQ.timer);
  try {
    PQ.jobs = await api('/api/pq/jobs');
    const polled = Date.now() / 1000;
    for (const j of PQ.jobs) if (j.status === 'running') PqEta.observe(pqEtaState(j), j, polled);
    for (const id of [...PQ.eta.keys()]) if (!PQ.jobs.some((j) => j.id === id && j.status === 'running')) PQ.eta.delete(id);
  } catch (e) {
    if (!PQ.jobs.length) $('#pq-sets').innerHTML = `<p class="pq-warn">Comparisons could not be read: ${esc(e.message)}</p>`;
    return;
  }
  const sig = PQ.jobs.map((j) => `${j.id}:${j.status}:${j.batch_name || ''}:${j.summary?.vmaf ?? ''}`).join('|');
  // keep a half-typed set name: no full re-render while a text field of the sets has focus
  const typing = document.activeElement?.closest('#pq-sets') && document.activeElement.matches('input:not([type="checkbox"]), textarea');
  if (sig !== PQ.sig && !typing) {
    PQ.sig = sig;
    renderPqSets();
  } else pqUpdateProgress();
  pqUpdateSteps();
  if (PQ.jobs.some((j) => j.status === 'queued' || j.status === 'running') && $('#quality').classList.contains('active'))
    PQ.timer = setTimeout(loadPqJobs, 2000);
}
/* PqEta:start */
/* Time estimate of a comparison (cycle 28). Pure: `now` is passed in (seconds). Progress is a fixed-weight pipeline value
   (signatures .00-.40, align .40-.45, scoring .45-1.0), so nothing is estimated before Scoring; in Scoring the speed is
   measured from frames (new service: stage, stage_started, frames_done, frames_total, attempt, eta_hint) or,
   with an old service, from the UI's own samples of `progress`. */
const PqEta = {
  MAX_ATTEMPTS: 3, WINDOW: 150, MIN_SPAN: 60, MIN_DISTINCT: 3, FLOOR: 60, TAIL: 30,
  STAGES: {signatures_reference: 'Reading reference', signatures_output: 'Reading encode', align: 'Aligning', score: 'Scoring', finalize: 'Finishing'},
  create() { return {key: null, lastP: 0, samples: [], first: null, mode: null, seen: 0, lastV: null}; },
  phase(job) {
    if (job.stage && PqEta.STAGES[job.stage]) return PqEta.STAGES[job.stage];
    const p = job.progress || 0;
    return p < 0.25 ? 'Reading reference' : p < 0.4 ? 'Reading encode' : p < 0.45 ? 'Aligning' : 'Scoring';
  },
  scoring(job) { return job.stage ? job.stage === 'score' : (job.progress || 0) >= 0.45; },
  framed(job) { return job.stage === 'score' && job.frames_total > 0 && job.frames_done != null; },
  observe(st, job, now) {
    const key = `${job.started || 0}|${job.attempt || 1}`;
    if (st.key !== key || (job.progress || 0) < st.lastP - 1e-9) Object.assign(st, PqEta.create(), {key});  // restart: forget
    st.lastP = job.progress || 0;
    if (!PqEta.scoring(job)) { st.samples = []; st.first = null; st.seen = 0; st.lastV = null; return st; }
    const mode = PqEta.framed(job) ? 'frames' : 'progress', v = mode === 'frames' ? job.frames_done : job.progress;
    if (st.mode !== mode) { st.samples = []; st.first = null; st.seen = 0; st.lastV = null; st.mode = mode; }
    if (!st.first) st.first = {t: now, v};
    if (v !== st.lastV) { st.seen++; st.lastV = v; }  // distinct values since Scoring began
    st.samples.push({t: now, v});
    while (st.samples.length > 2 && st.samples[0].t < now - PqEta.WINDOW) st.samples.shift();
    return st;
  },
  hint(job) {  // eta_hint {samples, s_per_frame, pre_s, tail_s, seconds?}: history of similar comparisons; none when < 2 samples
    const h = job.eta_hint;
    if (!h || !(h.samples >= 2)) return null;
    let spf = h.s_per_frame > 0 ? h.s_per_frame : 0;
    if (!spf && h.seconds > 0 && job.frames_total > 0) spf = Math.max(0, h.seconds - (h.pre_s || 0) - (h.tail_s || 0)) / job.frames_total;
    return spf > 0 ? {spf, tail: h.tail_s} : null;
  },
  distinct(list) {
    const vals = [];
    for (const s of list) if (!vals.length || s.v !== vals[vals.length - 1]) vals.push(s.v);
    return vals;
  },
  slope(list) {  // least squares: smooths the 25-pair steps
    const n = list.length, mt = list.reduce((a, s) => a + s.t, 0) / n, mv = list.reduce((a, s) => a + s.v, 0) / n;
    let num = 0, den = 0;
    for (const s of list) { num += (s.t - mt) * (s.v - mv); den += (s.t - mt) ** 2; }
    return den > 0 ? num / den : 0;
  },
  estimate(st, job, now) {
    const out = {phase: PqEta.phase(job), scoring: PqEta.scoring(job), ready: false, attempt: job.attempt || 1,
      elapsed: job.started ? Math.max(0, now - job.started) : 0};
    if (out.phase === 'Finishing' || !out.scoring || !st.first) return out;
    const framed = PqEta.framed(job), cur = framed ? job.frames_done : job.progress;
    const rem = framed ? job.frames_total - job.frames_done : 1 - job.progress;
    if (!(rem > 0)) return out;
    const useStart = framed && job.stage_started, age = now - (useStart ? Math.min(job.stage_started, st.first.t) : st.first.t);
    let rate = null;
    if (useStart) {  // the service says when the stage began: no local history needed (page reload)
      if (job.frames_done >= 50 && age >= PqEta.MIN_SPAN) rate = job.frames_done / age;
    } else if (age >= PqEta.MIN_SPAN && st.seen >= PqEta.MIN_DISTINCT) rate = (cur - st.first.v) / age;
    if (!(rate > 0)) return out;
    const cum = rate, win = st.samples.filter((s) => s.t >= now - PqEta.WINDOW), wv = PqEta.distinct(win);
    let q = 0.02;
    if (win.length > 2 && win[win.length - 1].t - win[0].t >= PqEta.MIN_SPAN && wv.length >= PqEta.MIN_DISTINCT) {
      const r = PqEta.slope(win);
      if (r > 0) {
        rate = r;
        const steps = wv.slice(1).map((x, i) => x - wv[i]).sort((a, b) => a - b), step = steps[steps.length >> 1];
        q = step / Math.max(wv[wv.length - 1] - wv[0], step);
      }
    }
    const spread = Math.min(0.5, Math.max(0.1, 0.08 + q + Math.abs(rate - cum) / cum));
    let mid = rem / rate, low = rem / (rate * (1 + spread)), high = rem / (rate * (1 - spread));
    const hint = PqEta.hint(job), prior = hint && framed ? hint.spf : 0;
    if (prior > 0) {  // history prior, its weight fades out over the first 2 min of Scoring
      const w = Math.min(1, age / 120), k = (w * mid + (1 - w) * rem * prior) / mid;
      mid *= k; low *= k; high *= k;
    }
    const tail = hint && hint.tail > 0 ? hint.tail : PqEta.TAIL;
    low = Math.max(PqEta.FLOOR, low + tail); high = Math.max(low, high + tail); mid = Math.min(high, Math.max(low, mid + tail));
    return Object.assign(out, {ready: true, low, high, mid});
  },
  round(s) { return s < 600 ? Math.round(s / 60) * 60 : Math.round(s / 300) * 300; },
  fmt(e) {  // "55-70 min", or one number when the spread is under 2 min
    const lo = PqEta.round(e.low), hi = PqEta.round(e.high);
    if (e.high - e.low < 120 || lo === hi) return pqDur(Math.max(PqEta.FLOOR, PqEta.round(e.mid)));
    if (hi < 7200) return `${Math.round(lo / 60)}-${Math.round(hi / 60)} min`;
    return `${(lo / 3600).toFixed(1)}-${(hi / 3600).toFixed(1)} h`;
  },
  text(e) {  // card text after the stage name and percent
    const run = `running ${pqDur(e.elapsed)}`, att = e.attempt > 1 ? ` · attempt ${e.attempt} of ${PqEta.MAX_ATTEMPTS}` : '';
    if (e.phase === 'Finishing') return `finishing up · ${run}${att}`;
    if (!e.ready) return `estimating time left… · ${run}${att}`;
    return `about ${PqEta.fmt(e)} left · ${run}${att}`;
  },
};
/* PqEta:end */
function pqPhase(p) {
  return PqEta.phase({progress: p});
}
function pqEtaState(j) {
  if (!PQ.eta.has(j.id)) PQ.eta.set(j.id, PqEta.create());
  return PQ.eta.get(j.id);
}
function pqQueue() {
  const queued = PQ.jobs.filter((j) => j.status === 'queued').sort((a, b) => a.created - b.created);
  return new Map(queued.map((j, i) => [j.id, i + 1]));
}
function pqRunText(j) {
  const st = pqEtaState(j);
  return `<b>${PqEta.phase(j)}</b> ${Math.round(j.progress * 100)}% · ${PqEta.text(PqEta.estimate(st, j, Date.now() / 1000))}`;
}
function pqSets() {
  const sets = new Map(),
    queue = pqQueue();
  for (const j of PQ.jobs) {
    const key = j.batch || j.id;
    if (!sets.has(key)) sets.set(key, {key, batch: j.batch || null, jobs: []});
    sets.get(key).jobs.push(j);
  }
  return [...sets.values()]
    .map((s) => {
      const jobs = s.jobs,
        done = jobs.filter((j) => j.status === 'complete'),
        best = Math.max(...done.map((j) => j.summary?.vmaf ?? -Infinity)),
        refs = [...new Set(jobs.map((j) => j.reference.path))],
        first = jobs[jobs.length - 1];
      const order = {complete: 0, running: 1, queued: 2, failed: 3};
      jobs.sort((a, b) => order[a.status] - order[b.status] || (b.summary?.vmaf ?? 0) - (a.summary?.vmaf ?? 0) || (queue.get(a.id) || 0) - (queue.get(b.id) || 0));
      const name = first.batch_name || (jobs.length === 1 ? `${pqSideName(first.output)} vs ${pqSideName(first.reference)}` : `${jobs.length} encodes vs ${pqSideName(first.reference)}`);
      return {...s, name, named: !!first.batch_name, done, best: isFinite(best) ? best : null, refs, first, queue,
        created: Math.max(...jobs.map((j) => j.created)), running: jobs.filter((j) => j.status === 'running').length,
        queued: jobs.filter((j) => j.status === 'queued').length, failed: jobs.filter((j) => j.status === 'failed').length,
        progress: jobs.reduce((sum, j) => sum + (j.status === 'running' ? j.progress : j.status === 'queued' ? 0 : 1), 0) / jobs.length};
    })
    .sort((a, b) => b.created - a.created);
}
function pqSetStatus(s) {
  const n = s.jobs.length,
    parts = [];
  if (s.done.length === n) parts.push(`<span class="chip-status chip-ok">${n === 1 ? 'complete' : `all ${n} complete`}</span>`);
  else parts.push(`<span class="chip-status">${s.done.length} of ${n} done</span>`);
  if (s.running) parts.push(`<span class="chip-status chip-run">running</span>`);
  if (s.queued) parts.push(`<span class="chip-status">${s.queued} queued</span>`);
  if (s.failed) parts.push(`<span class="chip-status chip-bad">${s.failed} failed</span>`);
  return parts.join('');
}
function renderPqSets() {
  const box = $('#pq-sets'),
    q = $('#pq-sets-q').value.trim().toLowerCase();
  if (!PQ.jobs.length) {
    box.innerHTML = `<div class="lib-empty"><h3>No comparisons yet</h3><p>Choose a master and its encodes in <b>New comparison</b>, then press Start. Results appear here, ranked, while they run.</p><div class="lib-empty-actions"><button type="button" data-empty-new>Start a comparison</button></div></div>`;
    box.querySelector('[data-empty-new]').onclick = () => $('#pq-new-btn').click();
    pqPickedButtons();
    return;
  }
  const focusKey = pqFocusKey();
  const all = pqSets(),
    sets = all.filter((s) => !q || [s.name, ...s.jobs.flatMap((j) => [pqSideName(j.output), pqSideName(j.reference), j.output.name, j.reference.name])].join(' ').toLowerCase().includes(q));
  const first = !PQ.seenSets.size;
  for (const s of all) {
    if (!PQ.seenSets.has(s.key) && (first ? s === all[0] || s.running || s.queued : true)) PQ.openSets.add(s.key);
    PQ.seenSets.add(s.key);
  }
  const shown = sets.slice(0, PQ.setLimit),
    n = (v, d) => (v == null ? '—' : fmtNum(v, d));
  box.innerHTML =
    shown
      .map((s) => {
        const refName = s.refs.length === 1 ? pqSideName(s.first.reference) : `${s.refs.length} references`;
        const rows = s.jobs
          .map((j) => {
            const sm = j.summary || {},
              meta = pqSideMeta(j.output),
              rank = j.status === 'complete' && s.done.length > 1 ? s.done.slice().sort((a, b) => (b.summary?.vmaf ?? 0) - (a.summary?.vmaf ?? 0)).indexOf(j) + 1 : '';
            const delta = j.status === 'complete' && s.best != null && sm.vmaf != null ? (s.best - sm.vmaf < 0.005 ? (s.done.length > 1 ? '<span class="chip-status chip-ok">best</span>' : '') : `−${fmtNum(s.best - sm.vmaf, 2)}`) : '';
            const status =
              j.status === 'complete'
                ? `complete${sm.events ? ` · <span class="pq-warn">${sm.events} sync event${sm.events === 1 ? '' : 's'}</span>` : ''}${sm.warnings ? ` · <span class="pq-warn">${sm.warnings} warning${sm.warnings === 1 ? '' : 's'}</span>` : ''}`
                : j.status === 'running'
                  ? `<div class="pq-run" data-progress="${esc(j.id)}"><span class="pq-bar" role="progressbar" aria-label="Progress" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${Math.round(j.progress * 100)}"><i style="width:${Math.round(j.progress * 100)}%"></i></span><span class="pq-run-text">${pqRunText(j)}</span></div>`
                  : j.status === 'queued'
                    ? `queued · ${s.queue.get(j.id) === 1 ? 'next in line' : `#${s.queue.get(j.id)} in line`}`
                    : '<span class="chip-status chip-bad">failed</span>';
            return `<tr data-id="${esc(j.id)}" class="pq-row-${j.status}"><td><input type="checkbox" data-pick aria-label="Tick ${esc(pqSideName(j.output))}" ${PQ.picked.has(j.id) ? 'checked' : ''} ${j.status === 'complete' ? '' : 'disabled'}/></td>
<td class="num">${rank}</td><td class="wrap pq-enc-cell"><b title="${esc(j.output.name)}">${esc(pqSideName(j.output))}</b> ${pqTags(meta.tags)}<small class="mono">${esc(j.output.name)}${sm.output_format ? ' · ' + esc(sm.output_format) : ''}</small></td>
<td class="wrap">${status}</td><td class="num"><b>${n(sm.vmaf, 2)}</b></td><td class="num">${delta}</td><td class="num">${n(sm.vmaf_harmonic, 2)}</td><td class="num">${n(sm.vmaf_p5, 2)}</td><td class="num">${n(sm.vmaf_min, 2)}</td><td class="num">${n(sm.psnr_y, 2)}</td><td class="num">${n(sm.ssim, 4)}</td><td class="num">${n(sm.ms_ssim, 4)}</td>
<td class="nowrap">${j.status === 'complete' ? '<button type="button" data-act="view">View</button><button type="button" data-act="csv" title="Per-picture scores as CSV">CSV</button>' : ''}${pqTsButton(j.output.path)}<button type="button" data-act="delete" class="danger-text" aria-label="${j.status === 'running' ? 'Cancel and delete' : 'Delete'} ${esc(pqSideName(j.output))}" title="${j.status === 'running' ? 'Cancel and delete' : 'Delete'}">×</button></td></tr>${
              j.status === 'failed'
                ? `<tr class="pq-fail-row" data-id="${esc(j.id)}"><td></td><td colspan="12"><details><summary>Why it failed</summary><pre class="pq-error">${esc(j.error || 'no message')}</pre></details><button type="button" data-act="rerun">Re-run</button></td></tr>`
                : ''
            }`;
          })
          .join('');
        const active = s.running || s.queued;
        return `<details class="pq-set${active ? ' pq-set-active' : ''}" data-set="${esc(s.key)}" ${PQ.openSets.has(s.key) ? 'open' : ''}>
<summary><span class="pq-set-title"><b class="pq-set-name">${esc(s.name)}</b><span class="pq-set-meta">reference <b>${esc(refName)}</b> · ${esc(pqModelShort(s.first.model))} · ${fmtTime(s.created)}</span></span><span class="pq-set-status">${pqSetStatus(s)}${active ? `<span class="pq-bar pq-set-bar" data-set-bar="${esc(s.key)}"><i style="width:${Math.round(s.progress * 100)}%"></i></span>` : ''}</span></summary>
<div class="pq-set-body">${PQ.renaming === s.key ? `<form class="pq-rename" data-rename="${esc(s.key)}"><label>Set name<input name="name" maxlength="120" value="${esc(s.first.batch_name || '')}" placeholder="${esc(s.name)}"/></label><button type="submit" class="primary">Save</button><button type="button" data-act="rename-cancel">Cancel</button></form>` : ''}
<div class="table-wrap"><table class="pq-set-table"><thead><tr><th><span class="sr-only">Tick</span></th><th class="num" title="Rank by mean VMAF">#</th><th>Encode</th><th>Status</th><th class="num" title="Mean VMAF">VMAF</th><th class="num" title="Distance to the best mean VMAF of this set">Δ best</th><th class="num" title="Harmonic mean: weights bad pictures more">Harm.</th><th class="num" title="5th percentile: the worst 5% of pictures are at or below">5%</th><th class="num">Min</th><th class="num">PSNR-Y</th><th class="num">SSIM</th><th class="num">MS-SSIM</th><th><span class="sr-only">Actions</span></th></tr></thead><tbody>${rows}</tbody></table></div>
<div class="pq-set-actions">${s.done.length ? '<button type="button" class="primary" data-act="set-view">View results</button>' : ''}${s.done.length && PQR.available ? '<button type="button" data-act="set-report">Report…</button>' : ''}<button type="button" data-act="set-add">Add encodes</button>${s.failed ? `<button type="button" data-act="set-rerun">Re-run failed (${s.failed})</button>` : ''}${s.batch ? '<button type="button" data-act="set-rename">Rename</button>' : ''}<span class="spacer"></span><button type="button" class="danger-text" data-act="set-delete">${active ? 'Cancel and delete set' : 'Delete set'}</button></div></div></details>`;
      })
      .join('') +
    (sets.length > shown.length ? `<div class="pq-more"><button type="button" id="pq-more-sets">Show ${Math.min(15, sets.length - shown.length)} older sets (${sets.length - shown.length} more)</button></div>` : '') +
    (!sets.length ? '<p class="muted-text">No set matches the filter.</p>' : '');
  $$('#pq-sets details.pq-set').forEach((d) => (d.ontoggle = () => (d.open ? PQ.openSets.add(d.dataset.set) : PQ.openSets.delete(d.dataset.set))));
  if ($('#pq-more-sets')) $('#pq-more-sets').onclick = () => {
    PQ.setLimit += 15;
    renderPqSets();
  };
  const rename = $('#pq-sets .pq-rename');
  if (rename) {
    const input = rename.elements.name;
    if (PQ.focusRename) {
      PQ.focusRename = false;
      input.focus();
      input.select();
    }
    rename.onsubmit = async (e) => {
      e.preventDefault();
      try {
        await api(`/api/pq/batches/${encodeURIComponent(rename.dataset.rename)}`, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({name: input.value.trim()})});
        PQ.renaming = null;
        toast('Set renamed');
        PQ.sig = '';
        await loadPqJobs();
      } catch (x) {
        toast(x.message);
      }
    };
    input.onkeydown = (e) => e.key === 'Escape' && (e.preventDefault(), rename.querySelector('[data-act="rename-cancel"]').click());
  }
  pqRestoreFocus(focusKey);
  pqPickedButtons();
}
/* The 2 s refresh re-renders the sets; keep keyboard focus on the same control. */
function pqFocusKey() {
  const el = document.activeElement;
  if (!el || !$('#pq-sets').contains(el)) return null;
  return {set: el.closest('[data-set]')?.dataset.set, id: el.closest('tr[data-id]')?.dataset.id, act: el.dataset.act, pick: el.matches('[data-pick]'), summary: el.tagName === 'SUMMARY'};
}
function pqRestoreFocus(key) {
  if (!key) return;
  const set = key.set && $(`#pq-sets [data-set="${CSS.escape(key.set)}"]`);
  if (!set) return;
  const scope = key.id ? set.querySelector(`tr[data-id="${CSS.escape(key.id)}"]`) || set : set;
  const el = key.summary ? set.querySelector('summary') : key.pick ? scope.querySelector('[data-pick]') : key.act && scope.querySelector(`[data-act="${key.act}"]`);
  el?.focus({preventScroll: true});
}
function pqUpdateProgress() {
  for (const j of PQ.jobs) {
    if (j.status !== 'running') continue;
    const el = $(`#pq-sets [data-progress="${CSS.escape(j.id)}"]`);
    if (!el) continue;
    el.querySelector('i').style.width = Math.round(j.progress * 100) + '%';
    el.querySelector('.pq-bar').setAttribute('aria-valuenow', Math.round(j.progress * 100));
    el.querySelector('.pq-run-text').innerHTML = pqRunText(j);
  }
  for (const s of pqSets()) {
    const bar = $(`#pq-sets [data-set-bar="${CSS.escape(s.key)}"] i`);
    if (bar) bar.style.width = Math.round(s.progress * 100) + '%';
  }
}
function pqPickedButtons() {
  for (const id of [...PQ.picked]) if (!PQ.jobs.some((j) => j.id === id && j.status === 'complete')) PQ.picked.delete(id);
  const n = PQ.picked.size;
  $('#pq-show-picked').disabled = !n;
  $('#pq-show-picked').textContent = n ? `Show ${n} ticked` : 'Show ticked';
  $('#pq-report-picked').disabled = !n;
}
function pqSetOf(key) {
  return pqSets().find((s) => s.key === key);
}
async function pqRerun(job) {
  const side = (x) => ({path: x.path, stream: x.stream, scan: x.scan, ...(x.meta ? {meta: x.meta} : {}),
    ...(x.selection ? {selection: x.selection, ...(x.selection.service_id != null ? {program: x.selection.service_id} : {}),
      ...(x.selection.video_pid != null ? {video_pid: x.selection.video_pid} : {}), ...(x.selection.audio_pid != null ? {audio_pid: x.selection.audio_pid} : {})} : {})});
  const body = {reference: side(job.reference), outputs: [side(job.output)], model: job.model, max_duration_s: job.max_duration_s, extended: !!job.extended};
  if (job.manual_offset_s != null) body.manual_offset_s = job.manual_offset_s;
  if (job.allow_rate_conversion) body.allow_rate_conversion = true;
  if (job.anchors?.length) body.anchors = job.anchors;
  if (job.batch) body.batch = job.batch;
  else body.batch_name = job.batch_name || '';
  await api('/api/pq/jobs', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
  await api(`/api/pq/jobs/${encodeURIComponent(job.id)}`, {method: 'DELETE'});
}
function pqAppend(s) {
  const j = s.first,
    f = $('#pq-form').elements;
  PQ.appendTo = s.batch ? {batch: s.batch, name: s.name} : null;
  if (!s.batch) $('#pq-set-name').value = s.name;
  f.model.value = j.model;
  f.max_duration_s.value = j.max_duration_s;
  f.extended.checked = !!j.extended;
  f.manual_offset_s.value = j.manual_offset_s ?? '';
  pqSetReference(j.reference.path, true).then(() => {
    const sel = j.reference.selection;
    if (PQ.refInfo?.mpts && sel?.service_id != null && $('#pq-ref-service').querySelector(`option[value="${sel.service_id}"]`)) {
      $('#pq-ref-service').value = String(sel.service_id);
      $('#pq-ref-service').onchange();
    }
    if ($('#pq-ref-stream').querySelector(`option[value="${j.reference.stream}"]`)) $('#pq-ref-stream').value = j.reference.stream;
    if (PQ.refInfo?.mpts) {
      $('#pq-ref-stream').onchange();
      if (sel?.audio_pid != null && $('#pq-ref-audio').querySelector(`option[value="${sel.audio_pid}"]`)) $('#pq-ref-audio').value = String(sel.audio_pid);
    }
    $('#pq-ref-scan').value = j.reference.scan || 'auto';
    pqUpdateSteps();
    $('#pq-output-filter').focus({preventScroll: true});
  });
}
$('#pq-sets').addEventListener('change', (event) => {
  if (!event.target.matches('[data-pick]')) return;
  const id = event.target.closest('tr[data-id]').dataset.id;
  event.target.checked ? PQ.picked.add(id) : PQ.picked.delete(id);
  pqPickedButtons();
});
$('#pq-sets').addEventListener('click', async (event) => {
  const button = event.target.closest('button[data-act]');
  if (!button) return;
  const act = button.dataset.act,
    setKey = button.closest('[data-set]')?.dataset.set,
    s = setKey && pqSetOf(setKey),
    id = button.closest('tr[data-id]')?.dataset.id,
    job = id && PQ.jobs.find((j) => j.id === id);
  try {
    if (act === 'view') await showPqResults(s.done.map((j) => j.id), {title: s.name, focus: id});
    else if (act === 'csv') location.href = `/api/pq/jobs/${encodeURIComponent(id)}/csv`;
    else if (act === 'ts') await pqTransport(job.output.path);
    else if (act === 'delete') {
      if (!confirm(job.status === 'running' ? `Cancel the comparison of ${pqSideName(job.output)} and delete it?` : `Delete the comparison of ${pqSideName(job.output)}?`)) return;
      await api(`/api/pq/jobs/${encodeURIComponent(id)}`, {method: 'DELETE'});
      pqForget([id]);
      await loadPqJobs();
    } else if (act === 'rerun') {
      await pqRerun(job);
      toast('Comparison queued again');
      await loadPqJobs();
    } else if (act === 'set-view') await showPqResults(s.done.map((j) => j.id), {title: s.name});
    else if (act === 'set-report') pqReportOpen(s.done.map((j) => j.id), s.named ? s.name : '');
    else if (act === 'set-add') pqAppend(s);
    else if (act === 'set-rerun') {
      for (const j of s.jobs.filter((x) => x.status === 'failed')) await pqRerun(j);
      toast(`${s.failed} comparison${s.failed === 1 ? '' : 's'} queued again`);
      await loadPqJobs();
    } else if (act === 'set-rename') {
      PQ.renaming = setKey;
      PQ.focusRename = true;
      renderPqSets();
    } else if (act === 'rename-cancel') {
      PQ.renaming = null;
      renderPqSets();
      $(`#pq-sets [data-set="${CSS.escape(setKey)}"] [data-act="set-rename"]`)?.focus();
    } else if (act === 'set-delete') {
      const active = s.running + s.queued;
      if (!confirm(`Delete the set “${s.name}” and its ${s.jobs.length} comparison${s.jobs.length === 1 ? '' : 's'}?${active ? `\n\n${active} comparison${active === 1 ? ' is' : 's are'} still queued or running and will be cancelled.` : ''}\n\nThe files stay in the library.`)) return;
      if (s.batch) await api(`/api/pq/batches/${encodeURIComponent(s.batch)}`, {method: 'DELETE'});
      else for (const j of s.jobs) await api(`/api/pq/jobs/${encodeURIComponent(j.id)}`, {method: 'DELETE'});
      pqForget(s.jobs.map((j) => j.id));
      toast('Set deleted');
      await loadPqJobs();
    }
  } catch (e) {
    toast(e.message);
  }
});
function pqForget(ids) {
  let shown = false;
  for (const id of ids) {
    shown = PQ.overlay.delete(id) || shown;
    PQ.results.delete(id);
    PQ.picked.delete(id);
  }
  if (shown) showPqResults([...PQ.overlay], {title: PQ.resultTitle, scroll: false});
}
$('#pq-sets-q').oninput = renderPqSets;
$('#pq-show-picked').onclick = () => showPqResults([...PQ.picked], {title: `${PQ.picked.size} ticked comparisons`});
$('#pq-report-picked').onclick = () => pqReportOpen([...PQ.picked], '');

/* ---- TS Analyzer links (cycle 20 W7a). W7b (TR 101 290 markers on the per-picture chart) is not built: the TS analysis
   keeps only counts and the first occurrence per error, on a PCR clock that is not the encode's picture timeline. */
async function pqOpenWith(path) {
  show('quality');
  await loadPq();
  const local = state.files.find((f) => f.path === path),
    f = Lib.byPath.get(path) || Lib.files.find((x) => x.name === path.split('/').pop() && (!local || x.size === local.size));
  if (!f) return toast('This file cannot be compared: it is not a video file in a picture-quality location');
  if (f.meta?.effective_role === 'reference') await pqSetReference(f.path, true);
  else {
    await togglePqOutput(f.path, true);
    pqScrollToForm();
  }
  toast(`${mediaName(f)} added as ${f.meta?.effective_role === 'reference' ? 'the reference' : 'an encode'}`);
}
async function pqTransport(path) {
  const name = path.split('/').pop();
  try {
    const list = await api('/api/analyses?limit=500'),
      hit = list.find((a) => a.path === path);
    if (hit) {
      show('analysis');
      return openReport(hit.id);
    }
    if (!confirm(`${name} has no transport analysis yet. Analyze it now in TS Analyzer?`)) return;
    show('analysis');
    await analyzePath(path);
  } catch (e) {
    toast(e.message);
  }
}
$('#analyze-compare-pq').onclick = () => $('#analyze-file').value && pqOpenWith($('#analyze-file').value);

/* ---- results */
async function showPqResults(ids, opts = {}) {
  ids = ids.filter((id) => PQ.jobs.some((j) => j.id === id && j.status === 'complete'));
  PQ.overlay = new Set(ids);
  $('#pq-result').classList.toggle('hidden', !ids.length);
  if (!ids.length) {
    PQ.rows = [];
    return;
  }
  PQ.resultTitle = opts.title || '';
  $('#pq-result-title').textContent = 'Loading results…';
  try {
    await Promise.all(ids.filter((id) => !PQ.results.has(id)).map(async (id) => PQ.results.set(id, (await api(`/api/pq/jobs/${encodeURIComponent(id)}`)).result)));
  } catch (e) {
    $('#pq-result-title').textContent = 'Results';
    return toast(e.message);
  }
  const job = (id) => PQ.jobs.find((j) => j.id === id);
  ids.sort((a, b) => (job(b).summary?.vmaf ?? 0) - (job(a).summary?.vmaf ?? 0));
  PQ.rows = ids.map((id, i) => ({id, job: job(id), r: PQ.results.get(id), color: COLORS[i % COLORS.length]}));
  renderPqResults();
  if (opts.scroll !== false) $('#pq-result').scrollIntoView({behavior: 'smooth', block: 'start'});
}
function pqBitrate(row) {
  const f = Lib.byPath.get(row.r.output.path) || Lib.byPath.get(row.job?.output.path),
    o = row.r.output,
    duration = o.duration || (o.pictures && o.rate ? o.pictures / o.rate : null);
  return f && duration ? (f.size * 8) / duration : null;
}
const pqRate = (bps) => (bps == null ? '—' : bps >= 1e6 ? fmtNum(bps / 1e6, bps >= 1e7 ? 1 : 2) + ' Mb/s' : Math.round(bps / 1e3) + ' kb/s');
const pqRowName = (row) => pqSideName(row.job?.output || row.r.output);
function renderPqResults() {
  const rows = PQ.rows,
    first = rows[0].r,
    n = (v, d = 2) => (v == null ? '—' : fmtNum(v, d)),
    has = (metric) => rows.some(({r}) => r.frames[metric]);
  $$('#pq-metric button').forEach((button) => {
    button.disabled = !has(button.dataset.metric);
    button.title = button.disabled ? 'Not computed: tick "Also VMAF NEG and MS-SSIM" when starting the comparison' : '';
  });
  if (!has(PQ.metric)) PQ.metric = 'vmaf';
  $$('#pq-metric button').forEach((b) => {
    b.classList.toggle('active', b.dataset.metric === PQ.metric);
    b.setAttribute('aria-pressed', String(b.dataset.metric === PQ.metric));
  });
  const refs = [...new Set(rows.map(({r}) => r.reference.path))],
    models = [...new Set(rows.map(({r}) => r.model))];
  $('#pq-result-title').textContent = PQ.resultTitle || `Reference: ${pqSideName(rows[0].job?.reference || first.reference)}`;
  $('#pq-result-note').textContent = `${rows.length} encode${rows.length === 1 ? '' : 's'} · reference ${refs.length === 1 ? pqSideName(rows[0].job?.reference || first.reference) : `${refs.length} different references`} · ${models.length === 1 ? first.model_label : 'different viewing models: scores are not comparable'} · compared at ${first.compare.width}×${first.compare.height} ${first.compare.bit_depth}-bit`;
  $('#pq-legend').innerHTML = rows.map((row) => `<label title="${esc(row.r.output.name)}"><i${swatch(row.color)}></i>${esc(pqRowName(row))}</label>`).join('');
  const best = Math.max(...rows.map(({r}) => r.summary.vmaf.mean));
  $('#pq-details').innerHTML = `<div class="table-wrap"><table class="pq-summary"><thead><tr><th class="num">#</th><th>Encode</th><th>Format</th><th class="num" title="File size × 8 / duration">Bitrate</th><th class="num">Pictures</th><th class="num">VMAF mean</th><th class="num" title="Distance to the best mean VMAF">Δ best</th><th class="num">Harmonic</th><th class="num">1%</th><th class="num">5%</th><th class="num">Min</th><th class="num">VMAF NEG</th><th class="num">PSNR Y / Cb / Cr</th><th class="num">SSIM</th><th class="num">MS-SSIM</th><th class="num">Offset</th></tr></thead><tbody>${rows
    .map((row, i) => {
      const {r, color} = row,
        s = r.summary,
        meta = pqSideMeta(row.job?.output || r.output),
        d = best - s.vmaf.mean;
      return `<tr><td class="num">${i + 1}</td><td class="wrap pq-enc-cell"><i class="pq-dot"${swatch(color)}></i> <b>${esc(pqRowName(row))}</b> ${pqRoleChip(meta.effective_role || meta.role)}${pqTags(meta.tags)}<small class="mono">${esc(r.output.name)}</small></td><td>${r.output.width}×${r.output.height}${r.output.interlaced ? 'i' : 'p'} ${fmtNum(r.output.rate / (r.output.interlaced ? 2 : 1), 3)} ${esc(r.output.codec || '')}</td><td class="num">${pqRate(pqBitrate(row))}</td><td class="num">${r.compare.frames}</td><td class="num"><b>${n(s.vmaf.mean)}</b></td><td class="num">${rows.length > 1 ? (d < 0.005 ? '<span class="chip-status chip-ok">best</span>' : '−' + fmtNum(d, 2)) : ''}</td><td class="num">${n(s.vmaf.harmonic_mean)}</td><td class="num">${n(s.vmaf.p1)}</td><td class="num">${n(s.vmaf.p5)}</td><td class="num">${n(s.vmaf.min)}</td><td class="num">${n(s.vmaf_neg?.mean)}</td><td class="num">${n(s.psnr_y.mean)} / ${n(s.psnr_cb?.mean)} / ${n(s.psnr_cr?.mean)}</td><td class="num">${n(s.ssim.mean, 4)}</td><td class="num">${n(s.ms_ssim?.mean, 4)}</td><td class="num">${r.alignment.offset_s != null ? fmtNum(r.alignment.offset_s, 3) + ' s' : '—'}</td></tr>`;
    })
    .join('')}</tbody></table></div>${rows
    .map((row) => {
      const {r, color} = row,
        a = r.alignment,
        meta = pqSideMeta(row.job?.output || r.output),
        events = a.events || [];
      return `<details class="pq-detail"><summary><i class="pq-dot"${swatch(color)}></i> ${esc(pqRowName(row))}: details, alignment and warnings${r.warnings.length || events.length ? ` <span class="pq-warn">(${r.warnings.length + events.length})</span>` : ''}</summary>
${meta.description ? `<p class="capture-desc">${esc(meta.description)}</p>` : ''}${meta.settings?.length ? `<dl class="pq-settings">${meta.settings.map(([k, v]) => `<dt>${esc(k)}</dt><dd>${esc(v)}</dd>`).join('')}</dl>` : ''}
<p><b>Alignment:</b> ${a.manual ? 'manual offset, refined' : 'automatic'}, content match ${fmtNum(a.similarity, 4)}${a.separation != null ? ` (next candidate ${fmtNum(a.separation, 4)} lower)` : ''}; reference starts ${fmtNum(a.offset_s, 3)} s ahead of the encode; compared at ${fmtNum(a.rate, 3)} pictures/s${a.ref_step > 1 ? `, every ${a.ref_step}${a.ref_step === 2 ? 'nd' : 'th'} reference picture (phase ${a.phase})` : ''}${a.dis_step > 1 ? `, every ${a.dis_step}${a.dis_step === 2 ? 'nd' : 'th'} encode picture (phase ${a.phase})` : ''}.</p>
${events.length ? `<p class="pq-warn"><b>Sync events:</b> ${events.map((e) => `${esc(e.text)} at ${fmtSec(e.time)}`).join('; ')}. Pictures are re-paired after each event; the scores show what a viewer saw.</p>` : '<p>No pictures missing or repeated in the encode.</p>'}
${r.warnings.map((w) => `<p class="pq-warn">⚠ ${esc(w)}</p>`).join('')}
<p><b>Reference:</b> ${esc(pqSideName(row.job?.reference || r.reference))} (${esc(r.reference.name)}) · ${r.reference.width}×${r.reference.height} ${esc(r.reference.codec || '')} ${r.reference.bit_depth}-bit · ${r.reference.interlaced ? `interlaced ${String(r.reference.parity).toUpperCase()}` : 'progressive'} (${esc(r.reference.source)})<br><code>${esc(r.reference.filters)}</code></p>
<p><b>Encode:</b> ${esc(r.output.name)} · ${r.output.width}×${r.output.height} ${esc(r.output.codec || '')} ${r.output.bit_depth}-bit · ${r.output.interlaced ? `interlaced ${String(r.output.parity).toUpperCase()}` : 'progressive'} (${esc(r.output.source)})<br><code>${esc(r.output.filters)}</code></p>
<p><b>Scorer:</b> <code>${esc(r.compare.vmaf_filter)}</code> · ${r.compare.threads} threads</p>
<p class="pq-detail-actions"><button type="button" data-csv="${esc(row.id)}">Download CSV</button>${pqTsOk(r.output.path) ? `<button type="button" data-ts="${esc(r.output.path)}">Transport analysis</button>` : `<button type="button" disabled title="${esc(pqTsReason(r.output.path))}">Transport analysis</button>`}</p></details>`;
    })
    .join('')}`;
  $$('#pq-details [data-csv]').forEach((b) => (b.onclick = () => (location.href = `/api/pq/jobs/${encodeURIComponent(b.dataset.csv)}/csv`)));
  $$('#pq-details [data-ts]').forEach((b) => (b.onclick = () => pqTransport(b.dataset.ts)));
  PqViewer.sync();
  pqShowView(PQ.view);
}
const PQ_HINTS = {
  frames: 'x: encode time · hover for per-picture values · click to see the pictures · markers on top: sync events · grey bands: low alignment match',
  rq: 'x: bitrate (file size × 8 / duration) · y: mean of the metric · encodes sharing their first tag are joined',
  cdf: 'x: metric · y: share of pictures at or below · a curve further right is better; its left tail shows the worst pictures',
};
function pqShowView(view) {
  PQ.view = view;
  $$('#pq-tabs [role="tab"]').forEach((b) => {
    b.classList.toggle('active', b.dataset.view === view);
    b.setAttribute('aria-selected', String(b.dataset.view === view));
    b.tabIndex = b.dataset.view === view ? 0 : -1;
  });
  $('#pq-chart').classList.toggle('hidden', view !== 'frames');
  $('#pq-chart-rq').classList.toggle('hidden', view !== 'rq');
  $('#pq-chart-cdf').classList.toggle('hidden', view !== 'cdf');
  $('#pq-chart-hint').textContent = PQ_HINTS[view];
  drawPqChart();
}
$('#pq-tabs').addEventListener('click', (event) => {
  const tab = event.target.closest('[role="tab"]');
  if (tab) pqShowView(tab.dataset.view);
});
$('#pq-tabs').addEventListener('keydown', (event) => {
  if (!['ArrowLeft', 'ArrowRight', 'Home', 'End'].includes(event.key)) return;
  event.preventDefault();
  const tabs = $$('#pq-tabs [role="tab"]'),
    i = tabs.findIndex((t) => t.dataset.view === PQ.view),
    next = event.key === 'Home' ? 0 : event.key === 'End' ? tabs.length - 1 : (i + (event.key === 'ArrowRight' ? 1 : tabs.length - 1)) % tabs.length;
  pqShowView(tabs[next].dataset.view);
  tabs[next].focus();
});
$('#pq-close-result').onclick = () => {
  PqViewer.clear();
  PQ.overlay.clear();
  PQ.rows = [];
  $('#pq-result').classList.add('hidden');
  $('#pq-sets-band').scrollIntoView({behavior: 'smooth', block: 'start'});
};
$('#pq-report-result').onclick = () => pqReportOpen(PQ.rows.map((r) => r.id), PQ.resultTitle);
/* Axes shared by the three charts: grid, tick labels, axis titles. Returns pixel mappers. */
function pqAxes(x, w, h, o) {
  const L = 60,
    R = 14,
    T = 12,
    B = 26,
    lx = (v) => (o.xlog ? Math.log10(v) : v),
    px = (v) => L + ((w - L - R) * (lx(v) - lx(o.x0))) / (lx(o.x1) - lx(o.x0) || 1),
    py = (v) => T + (h - T - B) * (1 - (v - o.y0) / (o.y1 - o.y0 || 1));
  x.font = '11px monospace';
  x.strokeStyle = chartGrid();
  x.fillStyle = chartAxis();
  x.lineWidth = 1;
  for (let i = 0; i <= 4; i++) {
    const v = o.y0 + ((o.y1 - o.y0) * i) / 4;
    x.beginPath();
    x.moveTo(L, py(v));
    x.lineTo(w - R, py(v));
    x.stroke();
    x.fillText(o.yfmt(v), 4, py(v) + 4);
  }
  for (const v of o.xticks) {
    const X = px(v);
    x.beginPath();
    x.moveTo(X, T);
    x.lineTo(X, h - B);
    x.stroke();
    const label = o.xfmt(v);
    x.fillText(label, Math.max(L - 10, Math.min(X - x.measureText(label).width / 2, w - R - x.measureText(label).width)), h - 8);
  }
  if (o.ytitle) {
    x.fillStyle = chartText();
    x.fillText(o.ytitle, L + 4, T + 10);
  }
  return {L, R, T, B, px, py};
}
function pqTip(event, text) {
  let tip = $('#pq-tip');
  if (!tip) {
    tip = document.createElement('div');
    tip.id = 'pq-tip';
    tip.className = 'pq-tip';
    tip.setAttribute('role', 'tooltip');
    document.body.append(tip);
  }
  if (!text) return (tip.style.display = 'none');
  tip.textContent = text;
  tip.style.display = 'block';
  tip.style.left = Math.max(8, Math.min(event.clientX + 14, innerWidth - tip.offsetWidth - 8)) + 'px';
  tip.style.top = Math.min(event.clientY + 14, innerHeight - tip.offsetHeight - 8) + 'px';
}
function pqFrameAt(r, t) {
  const times = r.frames.t;
  let low = 0,
    high = times.length - 1;
  while (low < high) {
    const mid = (low + high) >> 1;
    times[mid] < t ? (low = mid + 1) : (high = mid);
  }
  return low;
}
function drawPqChart() {
  if (!PQ.rows.length || $('#pq-result').classList.contains('hidden')) return;
  if (PQ.view === 'rq') return drawPqRateQuality();
  if (PQ.view === 'cdf') return drawPqCdf();
  const c = $('#pq-chart');
  const {w, h, dpr} = sizeCanvas(c);
  if (!w) return;
  const x = c.getContext('2d');
  x.scale(dpr, dpr);
  x.clearRect(0, 0, w, h);
  const metric = PQ.metric;
  let t1 = 1,
    lo = Infinity,
    hi = -Infinity;
  for (const {r} of PQ.rows) {
    t1 = Math.max(t1, r.frames.t[r.frames.t.length - 1] || 0);
    for (const v of r.frames[metric] || []) {
      if (v < lo) lo = v;
      if (v > hi) hi = v;
    }
  }
  if (metric.startsWith('vmaf')) [lo, hi] = [0, 100];
  else {
    const pad = Math.max((hi - lo) * 0.08, metric === 'psnr_y' ? 0.5 : 0.001);
    lo -= pad;
    hi = metric === 'psnr_y' ? hi + pad : Math.min(1, hi + pad);
  }
  const ax = pqAxes(x, w, h, {x0: 0, x1: t1, y0: lo, y1: hi, xticks: [0, 1, 2, 3, 4].map((i) => (t1 * i) / 4),
      xfmt: (t) => fmtSec(t).slice(0, 8), yfmt: (v) => fmtNum(v, metric.startsWith('vmaf') || metric === 'psnr_y' ? 1 : 3)}),
    {L, px, py} = ax;
  for (const {r, color} of PQ.rows) {
    if (!r.frames[metric]) continue;
    const t = r.frames.t,
      v = r.frames[metric];
    x.strokeStyle = tc(color);
    x.lineWidth = 1.3;
    x.beginPath();
    // One vertical min-max stroke per pixel column keeps long files fast without hiding dips.
    let column = -1, cmin = 0, cmax = 0;
    const flush = () => {
      if (column < 0) return;
      x.lineTo(column, py(cmin));
      x.lineTo(column, py(cmax));
    };
    for (let i = 0; i < t.length; i++) {
      const cx = Math.round(px(t[i]));
      if (cx !== column) {
        flush();
        if (column < 0) x.moveTo(cx, py(v[i]));
        column = cx;
        cmin = cmax = v[i];
      } else {
        cmin = Math.min(cmin, v[i]);
        cmax = Math.max(cmax, v[i]);
      }
    }
    flush();
    x.stroke();
    x.fillStyle = tc(color);
    for (const event of r.alignment.events || []) x.fillRect(px(event.time) - 1, 2, 3, 8);
  }
  const rect = () => c.getBoundingClientRect();
  c._pq = {...ax, t1, lo, hi, w, h, metric, ctx: x,
    tAt: (clientX) => {
      const t = ((clientX - rect().left - L) / (w - L - ax.R)) * t1;
      return t < 0 || t > t1 ? null : t;
    }};
  for (const hook of PQ.hooks.draw) hook(x, c._pq);
}
function drawPqRateQuality() {
  const c = $('#pq-chart-rq'),
    {w, h, dpr} = sizeCanvas(c);
  if (!w) return;
  const x = c.getContext('2d');
  x.scale(dpr, dpr);
  x.clearRect(0, 0, w, h);
  const metric = PQ.metric,
    [label, decimals] = PQ_METRICS[metric];
  const pts = PQ.rows
    .map((row) => {
      const meta = pqSideMeta(row.job?.output || row.r.output);
      return {row, bps: pqBitrate(row), y: row.r.summary[metric]?.mean, group: (meta.tags || [])[0] || ''};
    })
    .filter((p) => p.bps && p.y != null);
  const missing = PQ.rows.length - pts.length;
  $('#pq-chart-hint').textContent = PQ_HINTS.rq + (missing ? ` · ${missing} encode${missing === 1 ? '' : 's'} without a known bitrate (file no longer in the library) not shown` : '');
  if (!pts.length) {
    x.fillStyle = chartAxis();
    x.font = '13px sans-serif';
    x.fillText('No bitrate is known for these encodes (their files are no longer in the library).', 20, h / 2);
    c._rq = null;
    return;
  }
  let b0 = Math.min(...pts.map((p) => p.bps)) / 1.25,
    b1 = Math.max(...pts.map((p) => p.bps)) * 1.15,
    y0 = Math.min(...pts.map((p) => p.y)),
    y1 = Math.max(...pts.map((p) => p.y));
  const xlog = b1 / b0 > 6;
  if (metric.startsWith('vmaf')) [y0, y1] = [Math.max(0, Math.floor((y0 - 4) / 5) * 5), Math.min(100, Math.ceil((y1 + 2) / 5) * 5)];
  else {
    const pad = Math.max((y1 - y0) * 0.15, metric === 'psnr_y' ? 0.5 : 0.002);
    [y0, y1] = [y0 - pad, metric === 'psnr_y' ? y1 + pad : Math.min(1, y1 + pad)];
  }
  let xticks = [];
  if (xlog) for (let e = Math.floor(Math.log10(b0)); e <= Math.ceil(Math.log10(b1)); e++) for (const m of [1, 2, 5]) {
    const v = m * 10 ** e;
    if (v >= b0 && v <= b1) xticks.push(v);
  }
  if (!xlog || xticks.length < 2) xticks = [0, 1, 2, 3, 4].map((i) => b0 + ((b1 - b0) * i) / 4);
  const {px, py} = pqAxes(x, w, h, {x0: b0, x1: b1, y0, y1, xlog, xticks, xfmt: pqRate, yfmt: (v) => fmtNum(v, metric.startsWith('vmaf') || metric === 'psnr_y' ? 1 : 3), ytitle: `mean ${label}`});
  const groups = new Map();
  const anyTag = pts.some((p) => p.group);
  for (const p of pts) {
    const key = anyTag ? p.group : '*';
    if (!key) continue;
    if (!groups.has(key)) groups.set(key, []);
    groups.get(key).push(p);
  }
  x.strokeStyle = chartAxis();
  x.lineWidth = 1.5;
  x.setLineDash([4, 3]);
  for (const list of groups.values()) {
    if (list.length < 2) continue;
    list.sort((a, b) => a.bps - b.bps);
    x.beginPath();
    list.forEach((p, i) => (i ? x.lineTo(px(p.bps), py(p.y)) : x.moveTo(px(p.bps), py(p.y))));
    x.stroke();
  }
  x.setLineDash([]);
  x.font = '12px sans-serif';
  for (const p of pts) {
    p.X = px(p.bps);
    p.Y = py(p.y);
    x.fillStyle = tc(p.row.color);
    x.beginPath();
    x.arc(p.X, p.Y, 5, 0, Math.PI * 2);
    x.fill();
    const text = pqRowName(p.row).slice(0, 30),
      tw = x.measureText(text).width;
    x.fillStyle = chartText();
    x.fillText(text, p.X + 8 + tw > w - 14 ? p.X - 8 - tw : p.X + 8, p.Y - 6);
  }
  c._rq = {pts, label, decimals};
}
function drawPqCdf() {
  const c = $('#pq-chart-cdf'),
    {w, h, dpr} = sizeCanvas(c);
  if (!w) return;
  const x = c.getContext('2d');
  x.scale(dpr, dpr);
  x.clearRect(0, 0, w, h);
  const metric = PQ.metric,
    [label] = PQ_METRICS[metric],
    series = PQ.rows
      .filter(({r}) => r.frames[metric])
      .map((row) => {
        row.sorted ||= {};
        row.sorted[metric] ||= Float64Array.from(row.r.frames[metric]).sort();
        return {row, v: row.sorted[metric]};
      });
  if (!series.length) return;
  let x0 = Math.min(...series.map((s) => s.v[0])),
    x1 = Math.max(...series.map((s) => s.v[s.v.length - 1]));
  if (metric.startsWith('vmaf')) [x0, x1] = [Math.max(0, Math.floor(x0 / 10) * 10), 100];
  else {
    const pad = Math.max((x1 - x0) * 0.05, metric === 'psnr_y' ? 0.2 : 0.001);
    [x0, x1] = [x0 - pad, metric === 'psnr_y' ? x1 + pad : Math.min(1, x1 + pad)];
  }
  const d = metric.startsWith('vmaf') || metric === 'psnr_y' ? 1 : 3;
  const {px, py, L, R} = pqAxes(x, w, h, {x0, x1, y0: 0, y1: 100, xticks: [0, 1, 2, 3, 4].map((i) => x0 + ((x1 - x0) * i) / 4), xfmt: (v) => fmtNum(v, d), yfmt: (v) => Math.round(v) + '%', ytitle: `share of pictures at or below (${label})`});
  for (const {row, v} of series) {
    x.strokeStyle = tc(row.color);
    x.lineWidth = 1.6;
    x.beginPath();
    const step = Math.max(1, Math.floor(v.length / 1200));
    x.moveTo(px(v[0]), py(0));
    for (let i = 0; i < v.length; i += step) x.lineTo(px(v[i]), py(((i + 1) / v.length) * 100));
    x.lineTo(px(v[v.length - 1]), py(100));
    x.stroke();
  }
  c._cdf = {series, L, R, w, x0, x1, label, d};
}
$('#pq-chart').addEventListener('mousemove', (event) => {
  const plot = $('#pq-chart')._pq;
  if (!plot) return;
  const t = plot.tAt(event.clientX);
  if (t == null) return pqTip(event, '');
  const [label, decimals] = PQ_METRICS[PQ.metric];
  const lines = PQ.rows.filter(({r}) => r.frames[PQ.metric]).map((row) => {
    const r = row.r,
      i = pqFrameAt(r, t);
    return `${pqRowName(row).slice(0, 34).padEnd(34)} ${label} ${fmtNum(r.frames[PQ.metric][i], decimals)}  enc #${r.frames.output_frame[i]} ↔ ref #${r.frames.reference_frame[i]} (${fmtSec(r.frames.ref_t[i])})`;
  });
  pqTip(event, `encode time ${fmtSec(t)}\n` + lines.join('\n'));
});
$('#pq-chart').addEventListener('click', (event) => {
  const plot = $('#pq-chart')._pq;
  if (!plot || !PQ.hooks.click.length) return;
  const t = plot.tAt(event.clientX);
  if (t == null) return;
  const hits = PQ.rows.map((row) => ({row, index: pqFrameAt(row.r, t)}));
  for (const hook of PQ.hooks.click) hook({t, hits, event});
});
$('#pq-chart-rq').addEventListener('mousemove', (event) => {
  const plot = $('#pq-chart-rq')._rq;
  if (!plot) return;
  const rect = $('#pq-chart-rq').getBoundingClientRect(),
    mx = event.clientX - rect.left,
    my = event.clientY - rect.top,
    p = plot.pts.find((q) => Math.hypot(q.X - mx, q.Y - my) < 10);
  pqTip(event, p ? `${pqRowName(p.row)}\n${p.row.r.output.name}\nbitrate ${pqRate(p.bps)}\nmean ${plot.label} ${fmtNum(p.y, plot.decimals)}${p.group ? `\ntag ${p.group}` : ''}` : '');
});
$('#pq-chart-cdf').addEventListener('mousemove', (event) => {
  const plot = $('#pq-chart-cdf')._cdf;
  if (!plot) return;
  const rect = $('#pq-chart-cdf').getBoundingClientRect(),
    v = plot.x0 + ((event.clientX - rect.left - plot.L) / (plot.w - plot.L - plot.R)) * (plot.x1 - plot.x0);
  if (v < plot.x0 || v > plot.x1) return pqTip(event, '');
  const lines = plot.series.map(({row, v: sorted}) => {
    let low = 0,
      high = sorted.length;
    while (low < high) {
      const mid = (low + high) >> 1;
      sorted[mid] <= v ? (low = mid + 1) : (high = mid);
    }
    return `${pqRowName(row).slice(0, 34).padEnd(34)} ${fmtNum((low / sorted.length) * 100, 1).padStart(5)}% of pictures`;
  });
  pqTip(event, `${plot.label} at or below ${fmtNum(v, plot.d)}\n${lines.join('\n')}`);
});
['#pq-chart', '#pq-chart-rq', '#pq-chart-cdf'].forEach((id) => $(id).addEventListener('mouseleave', (event) => pqTip(event, '')));
$$('#pq-metric button').forEach(
  (button) =>
    (button.onclick = () => {
      PQ.metric = button.dataset.metric;
      $$('#pq-metric button').forEach((b) => {
        b.classList.toggle('active', b === button);
        b.setAttribute('aria-pressed', String(b === button));
      });
      drawPqChart();
    }),
);

/* ---- frame viewer (cycle 21 W4, docs/cycle21-alignment-viewer-inspector.md 3.1, 3.3): click the per-picture chart
   -> the aligned reference and encode pictures of that pair, drawn by a FrameStage of its own. Pictures come from the
   frame API by path + stream + picture number (found from the pair's pts_time in the file's index) + field, i.e.
   original resolution, deinterlaced exactly as the comparison scored them. Results made before cycle 21 have no
   pts: the picture nearest the relative time is shown and labelled approximate. */
const PQV_LOW = 0.8, PQV_HIGH = 0.9, PQV_WORST = 12;
const PQV_MODES = ['a', 'b', 'sbs', 'split', 'overlay', 'diff', 'butterfly'];
const PqViewer = {
  root: $('#pq-viewer'),
  stage: new FrameStage($('#pq-viewer .pqv-stage'), {
    onSplit: (value) => ($('#pqv-split').value = Math.round(value * 100)),
    redraw: () => PqViewer.render(),
  }),
  id: null, // job id of the encode on show
  i: null, // pair index into that result's frames arrays
  images: {a: null, b: null},
  info: {a: null, b: null},
  pair: null, // resolved specs of the pair on show
  indexes: new Map(),
  token: 0,
  worst: [],
  worstKey: '',
  prefetchAbort: null,
  losslessTimer: null,
  losslessAbort: null,
  row(id = this.id) {
    return PQ.rows.find((row) => row.id === id) || null;
  },
  exact(row) {
    return !!row?.r.frames.ref_pts?.length;
  },
  // Called by renderPqResults: keep the pair when its encode is still shown, else start empty.
  sync() {
    const select = $('#pqv-output');
    select.innerHTML = PQ.rows.map((row) => `<option value="${esc(row.id)}">${esc(pqRowName(row))}</option>`).join('');
    $('.pqv-output-ctl').classList.toggle('hidden', PQ.rows.length < 2);
    if (!this.row()) {
      this.clear();
      this.id = PQ.rows[0]?.id || null;
    }
    select.value = this.id || '';
    this.worstKey = '';
    this.renderWorst();
    this.renderPair();
  },
  clear() {
    this.token++;
    this.i = null;
    this.pair = null;
    this.images = {a: null, b: null};
    this.info = {a: null, b: null};
    this.prefetchAbort?.abort();
    this.losslessAbort?.abort();
    clearTimeout(this.losslessTimer);
    this.render();
  },
  index(path, stream) {
    const key = `${path}|${stream}`;
    if (!this.indexes.has(key)) {
      const request = api(`/api/media/index?path=${encodeURIComponent(path)}&stream=${stream}`, {timeout: 0});
      request.catch(() => this.indexes.get(key) === request && this.indexes.delete(key));
      this.indexes.set(key, request);
    }
    return this.indexes.get(key);
  },
  // Picture of `index` whose pts_time is nearest t (within half a picture), as media.frame_at_time; `near` (index
  // timeline seconds) chooses between repeated timestamps after a PTS reset.
  pictureAt(index, t, near) {
    const pts = index.pts, wrap = 2 ** 33, target = (((t * 90000) % wrap) + wrap) % wrap;
    let half = 1501.5;
    if (pts.length > 1) {
      const steps = [];
      for (let k = 1; k < pts.length && steps.length < 400; k++) if (pts[k] > pts[k - 1]) steps.push(pts[k] - pts[k - 1]);
      if (steps.length) half = steps.sort((p, q) => p - q)[steps.length >> 1] / 2;
    }
    let best = null, bestKey = Infinity;
    for (let k = 0; k < pts.length; k++) {
      const d = Math.abs((pts[k] % wrap) - target);
      if (d > half + 1) continue;
      const key = near != null && index.t ? Math.abs(index.t[k] - near) * 1e6 + d : d;
      if (key < bestKey) [best, bestKey] = [k, key];
    }
    return best;
  },
  // Median step of a time list (seconds), or null.
  medianStep(times) {
    const steps = [];
    for (let k = 1; k < times.length && steps.length < 400; k++) if (times[k] > times[k - 1]) steps.push(times[k] - times[k - 1]);
    return steps.length ? steps.sort((p, q) => p - q)[steps.length >> 1] : null;
  },
  async resolve(row, i) {
    const r = row.r, f = r.frames, exact = this.exact(row);
    const side = async (info, key, relative, numbers, pairTimes) => {
      const index = await this.index(info.path, info.index);
      if (!exact && numbers && numbers[i] != null && index.t?.length > 1) {
        // Before v1.1 the result has no pts, but it keeps the scored picture number. A field-rate comparison
        // (bwdif send_field: two pictures per coded frame) maps picture k to frame k/2, field k%2 exactly; picking
        // by rounded time instead lands on ties half way between two frames and can show neighbours a frame apart.
        const perFrame = Math.round((this.medianStep(index.t) || 0) / (this.medianStep(pairTimes) || Infinity));
        if (perFrame === 1 || perFrame === 2) {
          const k = numbers[i], n = perFrame === 2 ? Math.floor(k / 2) : k;
          if (n >= 0 && n < index.count) {
            return {path: info.path, stream: info.index, version: index.version, n, field: perFrame === 2 ? k % 2 : null,
              count: index.count, deint: `deint=off&parity=${info.parity || 'auto'}`, name: info.name, t: index.pts[n] / 90000};
          }
        }
      }
      const t = exact ? f[`${key}_pts`][i] : index.pts[0] / 90000 + relative;
      const n = this.pictureAt(index, t, relative);
      if (n == null) throw new Error(`No picture at ${fmtNum(t, 3)} s in ${info.name}`);
      const field = exact ? f[`${key}_field`]?.[i] ?? null : null;
      return {path: info.path, stream: info.index, version: index.version, n, field, count: index.count,
        deint: `deint=off&parity=${info.parity || 'auto'}`, name: info.name, t};
    };
    const [a, b] = await Promise.all([
      side(r.reference, 'ref', f.ref_t[i], f.reference_frame, f.ref_t),
      side(r.output, 'out', f.t[i], f.output_frame, f.t),
    ]);
    return {a, b, exact};
  },
  spec(s, fmt = 'jpg', single = false) {
    return {path: s.path, stream: s.stream, version: s.version, n: s.n, field: s.field, fmt, deint: s.deint, single};
  },
  async select(id, i, {focus = false, direction = 1} = {}) {
    const row = this.row(id);
    if (!row) return;
    const total = row.r.frames.t.length;
    if (this.id !== id) $('#pqv-output').value = id;
    this.id = id;
    this.i = Math.max(0, Math.min(total - 1, i));
    if (focus) this.root.focus({preventScroll: true});
    this.renderPair();
    this.renderWorst();
    drawPqChart();
    const token = ++this.token;
    clearTimeout(this.losslessTimer);
    this.losslessAbort?.abort();
    const slow = setTimeout(() => token === this.token && this.stage.message('Decoding…'), 150);
    try {
      const pair = await this.resolve(row, this.i);
      if (token !== this.token) return;
      this.pair = pair;
      // A lossless picture already fetched for this pair is shown directly.
      const pictures = await Promise.all(['a', 'b'].map((side) =>
        FrameSource.peek(this.spec(pair[side], 'png')) || FrameSource.fetch(this.spec(pair[side]))));
      if (token !== this.token) return;
      ['a', 'b'].forEach((side, k) => {
        this.images[side] = pictures[k].bitmap;
        this.info[side] = pictures[k].info;
      });
      clearTimeout(slow);
      this.stage.message('');
      this.render();
      this.renderPair();
      this.prefetch(direction);
      this.scheduleLossless();
    } catch (error) {
      clearTimeout(slow);
      if (token !== this.token) return;
      this.images = {a: null, b: null};
      this.render();
      this.stage.message(`Pictures not available: ${error.message}${/does not exist|outside/.test(error.message) ? ' (the file was moved or deleted after the comparison)' : ''}`);
    }
  },
  wantsLossless() {
    return this.stage.mode === 'diff' || (this.stage.zoom !== 'fit' && +this.stage.zoom >= 2);
  },
  // As the Inspector: JPEG while stepping, lossless PNG of the visible pair after 350 ms (at once in Difference mode).
  scheduleLossless() {
    clearTimeout(this.losslessTimer);
    this.losslessAbort?.abort();
    if (!this.pair || ($('#lossless') && !$('#lossless').checked)) return;
    const token = this.token, pair = this.pair;
    this.losslessTimer = setTimeout(async () => {
      if (this.info.a?.format === 'lossless' && this.info.b?.format === 'lossless') return;
      const controller = (this.losslessAbort = new AbortController());
      try {
        const pictures = await Promise.all(['a', 'b'].map((side) => FrameSource.fetch(this.spec(pair[side], 'png', true), controller.signal)));
        if (token !== this.token || controller.signal.aborted) return;
        ['a', 'b'].forEach((side, k) => {
          this.images[side] = pictures[k].bitmap;
          this.info[side] = pictures[k].info;
        });
        this.render();
      } catch {}
    }, this.wantsLossless() ? 0 : 350);
  },
  // The next 6 pairs in the direction of travel, at most 4 requests in flight; a new selection aborts them.
  prefetch(direction) {
    this.prefetchAbort?.abort();
    const controller = (this.prefetchAbort = new AbortController()),
      row = this.row(),
      total = row.r.frames.t.length,
      queue = [];
    for (let k = 1; k <= 6; k++) {
      const j = this.i + direction * k;
      if (j >= 0 && j < total) queue.push(j);
    }
    let active = 0;
    const next = () => {
      while (active < 4 && queue.length && !controller.signal.aborted) {
        const j = queue.shift();
        active++;
        this.resolve(row, j)
          .then((pair) => Promise.all(['a', 'b'].map((side) => FrameSource.fetch(this.spec(pair[side]), controller.signal))))
          .catch(() => {})
          .finally(() => {
            active--;
            next();
          });
      }
    };
    next();
  },
  render() {
    const drawn = this.stage.draw(this.images.a, this.images.b);
    if (!drawn && this.i == null) this.stage.message('No pair selected yet');
    this.renderBadges();
  },
  renderBadges() {
    const mode = this.stage.mode, pair = this.pair, row = this.row();
    for (const side of ['a', 'b']) {
      const el = this.stage.badge(side), s = pair?.[side], info = this.info[side];
      const visible = !!(s && info && this.images[side] && !(mode === 'a' && side === 'b') && !(mode === 'b' && side === 'a'));
      el.style.display = visible ? 'block' : 'none';
      if (!visible) continue;
      el.className = `fbadge ${side} ${side === 'a' || mode === 'b' ? 'left' : 'right'}`;
      const name = side === 'a' ? 'Reference' : pqRowName(row).slice(0, 28);
      el.textContent = `${side === 'a' ? 'Reference' : 'Encode'}${side === 'b' ? ' · ' + name : ''} · #${s.n}${s.field != null ? ` field ${s.field}` : ''} · ${info.format === 'lossless' ? 'lossless' : 'JPEG'}`;
    }
  },
  renderPair() {
    const row = this.row(), box = $('#pqv-pair');
    const ready = row && this.i != null;
    $('#pqv-prev').disabled = $('#pqv-next').disabled = !row;
    $('#pqv-inspector').disabled = !ready;
    $('#pqv-help').classList.toggle('hidden', !!ready);
    if (!ready) {
      box.innerHTML = row ? '<span class="muted-text">No pair selected yet.</span>' : '';
      if (this.i == null) this.stage.message(row ? 'Click a point on the chart above, or a worst picture below' : '');
      return;
    }
    const f = row.r.frames, i = this.i, sim = f.similarity?.[i];
    const scores = Object.entries(PQ_METRICS).filter(([key]) => f[key]).map(([key, [label, d]]) =>
      `<span class="pqv-score${key === PQ.metric ? ' current' : ''}">${esc(label.replace(' (dB)', ''))} <b>${fmtNum(f[key][i], d)}</b>${key === 'psnr_y' ? ' dB' : ''}</span>`).join('');
    const level = sim == null ? null : sim >= PQV_HIGH ? 'high' : sim >= PQV_LOW ? 'medium' : 'low';
    const match = sim == null ? '' : `<span class="pqv-match" title="Content similarity of the two pictures used for alignment (1 = identical structure)">match ${fmtNum(sim, 3)} <span class="align-conf ${level}">${level === 'low' ? 'low match' : level}</span></span>`;
    box.innerHTML = `<div class="pqv-where"><b>Pair ${i + 1} / ${f.t.length}</b> · encode #${f.output_frame[i]} ↔ reference #${f.reference_frame[i]} · encode time ${fmtSec(f.t[i])}${this.exact(row) ? '' : ' · <span class="pqv-approx" title="This comparison was made before pictures carried timestamps: the nearest picture in time is shown">approximate (comparison made before v1.1)</span>'}</div><div class="pqv-scores">${scores}${match}</div>`;
  },
  // Lowest values of the metric, at least 1 s apart (local minima), 12 at most, worst first.
  computeWorst(row, metric) {
    const f = row.r.frames, v = f[metric];
    if (!v) return [];
    const order = [...v.keys()].filter((k) => v[k] != null).sort((p, q) => v[p] - v[q]), picked = [];
    for (const k of order) {
      if (picked.length >= PQV_WORST) break;
      if (picked.every((p) => Math.abs(f.t[p] - f.t[k]) >= 1)) picked.push(k);
    }
    return picked;
  },
  renderWorst() {
    const row = this.row(), box = $('#pqv-worst');
    if (!row) return (box.innerHTML = '');
    const key = `${row.id}|${PQ.metric}`;
    if (key !== this.worstKey) {
      this.worstKey = key;
      this.worst = this.computeWorst(row, PQ.metric);
    }
    const [label, d] = PQ_METRICS[PQ.metric], f = row.r.frames;
    box.innerHTML = this.worst.length
      ? `<span class="worst-label">Worst ${esc(label.replace(' (dB)', ''))}:</span>` +
        this.worst.map((k, rank) => `<button type="button" class="worst-chip${k === this.i ? ' active' : ''}" data-i="${k}" aria-pressed="${k === this.i}" title="Rank ${rank + 1}: ${esc(label)} ${fmtNum(f[PQ.metric][k], d)} at encode time ${fmtSec(f.t[k])}${f.similarity?.[k] != null && f.similarity[k] < PQV_LOW ? ' (low alignment match)' : ''}"><b>${fmtNum(f[PQ.metric][k], PQ.metric.startsWith('vmaf') ? 1 : d)}</b> @ ${fmtSec(f.t[k]).replace(/^00:/, '').slice(0, 8)}</button>`).join('')
      : '<span class="muted-text">This metric was not computed for this encode.</span>';
  },
  step(delta) {
    const row = this.row();
    if (!row) return;
    if (this.i == null) return this.select(row.id, delta < 0 ? row.r.frames.t.length - 1 : 0);
    this.select(row.id, this.i + delta, {direction: delta < 0 ? -1 : 1});
  },
  stepSeconds(seconds) {
    const row = this.row();
    if (!row) return;
    const f = row.r.frames, from = this.i == null ? 0 : f.t[this.i];
    let j = pqFrameAt(row.r, from + seconds);
    if (seconds < 0 && f.t[j] > from + seconds && j > 0) j--;
    this.select(row.id, j, {direction: seconds < 0 ? -1 : 1});
  },
  stepWorst(direction) {
    const row = this.row();
    if (!row || !this.worst.length) return;
    const at = this.worst.indexOf(this.i);
    const next = at < 0 ? (direction > 0 ? 0 : this.worst.length - 1) : (at + direction + this.worst.length) % this.worst.length;
    this.select(row.id, this.worst[next]);
  },
  setMode(mode) {
    this.stage.setMode(mode);
    $$('#pqv-modes button').forEach((b) => {
      b.classList.toggle('active', b.dataset.mode === mode);
      b.setAttribute('aria-pressed', String(b.dataset.mode === mode));
    });
    $('#pqv-split-ctl').classList.toggle('hidden', !['split', 'butterfly'].includes(mode));
    $('#pqv-opacity-ctl').classList.toggle('hidden', mode !== 'overlay');
    $('#pqv-gain-ctl').classList.toggle('hidden', mode !== 'diff');
    try { localStorage.setItem('si-pqv-mode', mode); } catch {}
    this.render();
    if (mode === 'diff') this.scheduleLossless();
  },
  // Chart overlay: grey bands where the alignment match is low, and the cursor of the pair on show.
  lowRuns(row) {
    if (row.lowRuns) return row.lowRuns;
    const f = row.r.frames, s = f.similarity || [], runs = [];
    let start = null;
    for (let k = 0; k <= s.length; k++) {
      const low = k < s.length && s[k] != null && s[k] < PQV_LOW;
      if (low && start == null) start = k;
      else if (!low && start != null) {
        runs.push([f.t[start], f.t[k - 1]]);
        start = null;
      }
    }
    return (row.lowRuns = runs);
  },
  draw(x, plot) {
    const {px, py, T, B, h} = plot;
    x.save();
    x.fillStyle = cssVar('--chart-hidden');
    x.globalAlpha = 0.35;
    for (const row of PQ.rows)
      for (const [t0, t1] of this.lowRuns(row)) {
        const x0 = px(t0) - 1, x1 = px(t1) + 1;
        x.fillRect(x0, T, Math.max(3, x1 - x0), h - T - B);
      }
    x.restore();
    const row = this.row();
    if (row && this.i != null) {
      const f = row.r.frames, X = Math.round(px(f.t[this.i])) + 0.5;
      x.save();
      x.strokeStyle = chartText();
      x.lineWidth = 1;
      x.setLineDash([4, 3]);
      x.beginPath();
      x.moveTo(X, T);
      x.lineTo(X, h - B);
      x.stroke();
      x.setLineDash([]);
      const v = f[plot.metric]?.[this.i];
      if (v != null) {
        x.fillStyle = tc(row.color);
        x.strokeStyle = cssVar('--panel');
        x.lineWidth = 2;
        x.beginPath();
        x.arc(X, py(v), 5, 0, Math.PI * 2);
        x.fill();
        x.stroke();
      }
      x.restore();
    }
    if (this.worstKey !== `${this.id}|${PQ.metric}`) this.renderWorst();
  },
  // Click on the chart: the encode whose curve is nearest the pointer (within 30 px), else the one in the viewer.
  click({t, hits, event}) {
    const plot = $('#pq-chart')._pq, y = event.clientY - $('#pq-chart').getBoundingClientRect().top;
    let best = null, distance = 30;
    for (const {row, index} of hits) {
      const v = row.r.frames[PQ.metric]?.[index];
      if (v == null) continue;
      const d = Math.abs(plot.py(v) - y);
      if (d < distance) [best, distance] = [{row, index}, d];
    }
    best ||= hits.find((hit) => hit.row.id === this.id) || hits[0];
    if (!best) return;
    this.select(best.row.id, best.index, {focus: true});
    const box = this.root.getBoundingClientRect();
    if (box.top > innerHeight - 120 || box.bottom < 0) this.root.scrollIntoView({behavior: 'smooth', block: 'nearest'});
  },
  async openInInspector() {
    const row = this.row();
    if (!row || this.i == null) return;
    try {
      const pair = await this.resolve(row, this.i);
      show('inspector');
      Insp.offsets = {a: 0, b: 0};
      $('#a-offset').value = 0;
      $('#b-offset').value = 0;
      for (const [side, s] of [['a', pair.a], ['b', pair.b]]) {
        const box = $(`.source[data-side="${side}"]`), select = box.querySelector('.src-file');
        if (![...select.options].some((o) => o.value === s.path)) select.add(new Option(`${s.name} (picture quality)`, s.path));
        select.value = s.path;
        await Insp.loadSource(side, s.path);
        if (Insp.src[side] && Insp.src[side].stream !== s.stream) {
          box.querySelector('.src-stream').value = s.stream;
          await Insp.loadStream(side, s.path, s.stream);
        }
      }
      if (!Insp.src.a || !Insp.src.b) return;
      Insp.offsets.b = pair.b.n - pair.a.n;
      $('#b-offset').value = Insp.offsets.b;
      Insp.updateRange();
      await Insp.go(pair.a.n);
      toast(`Video Inspector: A = reference #${pair.a.n}, B = encode #${pair.b.n} (B offset ${Insp.offsets.b > 0 ? '+' : ''}${Insp.offsets.b} frames)`);
    } catch (error) {
      toast(error.message);
    }
  },
  key(ev) {
    if (ev.target.closest('input,select,textarea') || ev.metaKey || ev.ctrlKey || ev.altKey || !this.row()) return;
    const actions = {
      ArrowRight: () => (ev.shiftKey ? this.stepSeconds(1) : this.step(1)),
      ArrowLeft: () => (ev.shiftKey ? this.stepSeconds(-1) : this.step(-1)),
      Home: () => this.select(this.id, 0),
      End: () => this.select(this.id, Infinity),
      ']': () => this.stepWorst(1),
      '[': () => this.stepWorst(-1),
      f: () => $('#pqv-fs').click(),
      F: () => $('#pqv-fs').click(),
    };
    const action = actions[ev.key] || ('1234567'.includes(ev.key) && ev.key.length === 1 ? () => this.setMode(PQV_MODES[+ev.key - 1]) : null);
    if (!action) return;
    ev.preventDefault();
    action();
  },
};
FrameSource.inUse = () => [Insp.images.a, Insp.images.b, PqViewer.images.a, PqViewer.images.b].filter(Boolean);
PQ.hooks.draw.push((x, plot) => PqViewer.draw(x, plot));
PQ.hooks.click.push((hit) => PqViewer.click(hit));
$$('#pqv-modes button').forEach((b) => (b.onclick = () => PqViewer.setMode(b.dataset.mode)));
$('#pqv-output').onchange = (e) => {
  const row = PqViewer.row(e.target.value), current = PqViewer.row();
  // Same encode time on the other encode, so switching compares like with like.
  const t = current && PqViewer.i != null ? current.r.frames.t[PqViewer.i] : null;
  PqViewer.id = e.target.value;
  PqViewer.worstKey = '';
  if (t == null) {
    PqViewer.clear();
    PqViewer.renderWorst();
    PqViewer.renderPair();
    return drawPqChart();
  }
  PqViewer.select(row.id, pqFrameAt(row.r, t));
};
$('#pqv-split').oninput = (e) => {
  PqViewer.stage.split = e.target.value / 100;
  PqViewer.render();
};
$('#pqv-opacity').oninput = (e) => {
  PqViewer.stage.opacity = e.target.value / 100;
  PqViewer.render();
};
$('#pqv-gain').onchange = (e) => {
  PqViewer.stage.gain = +e.target.value;
  PqViewer.render();
};
$('#pqv-zoom').onchange = (e) => {
  PqViewer.stage.zoom = e.target.value;
  PqViewer.stage.fit();
  if (PqViewer.wantsLossless()) PqViewer.scheduleLossless();
};
$('#pqv-prev').onclick = () => PqViewer.step(-1);
$('#pqv-next').onclick = () => PqViewer.step(1);
$('#pqv-inspector').onclick = () => PqViewer.openInInspector();
$('#pqv-worst').addEventListener('click', (event) => {
  const chip = event.target.closest('[data-i]');
  if (chip) PqViewer.select(PqViewer.id, +chip.dataset.i, {focus: false});
});
$('#pqv-fs').onclick = () =>
  document.fullscreenElement ? document.exitFullscreen() : PqViewer.root.requestFullscreen().catch((e) => toast(e.message));
document.addEventListener('fullscreenchange', () => requestAnimationFrame(() => PqViewer.stage.fit()));
window.addEventListener('resize', () => PqViewer.stage.fit());
PqViewer.root.addEventListener('keydown', (ev) => PqViewer.key(ev));
$('#pq-chart').addEventListener('keydown', (ev) => PqViewer.key(ev));
(() => {
  let mode = null;
  try { mode = localStorage.getItem('si-pqv-mode'); } catch {}
  PqViewer.setMode(PQV_MODES.includes(mode) ? mode : 'sbs');
})();

/* ---- reports (cycle 20 W6 API, section 7; feature-detected: without /api/pq/reports/capabilities the buttons stay hidden) */
const PQR = {available: false, checked: false, caps: {formats: [], thumbnails: false}, templates: [], reports: [], timer: null};
const PQR_SECTIONS = [
  ['cover', 'Cover page with title and notes', {notes: true}],
  ['metadata', 'File details: names, descriptions, encoder settings', {fields: ['title', 'description', 'reference', 'role', 'tags', 'settings', 'origin', 'sha256', 'format']}],
  ['summary_table', 'Summary table', {stats: ['mean', 'harmonic_mean', 'p1', 'p5', 'min', 'max'], sort: 'vmaf', delta_to_best: true}],
  ['rate_quality', 'Rate-quality chart', {}],
  ['per_frame', 'Per-picture chart', {smoothing_s: 0, one_chart_per_encode: false}],
  ['distribution', 'Distribution (share of pictures at or below)', {}],
  ['worst_segments', 'Worst segments', {count: 5, window_s: 2.0, thumbnails: false}],
  ['thresholds', 'Pass / warn thresholds', {pass: 93, warn: 85}],
  ['alignment', 'Alignment and sync events', {warnings: true, sync_events: true}],
  ['method', 'Method and scorer settings', {}],
];
const PQR_FORMATS = {html: 'HTML (self-contained page)', pdf: 'PDF', xlsx: 'Excel (XLSX)', csv: 'CSV (zip)'};
const PQR_BUILTIN = [
  {id: 'builtin-summary', builtin: true, template: {version: 1, name: 'Summary', paper: 'letter', orientation: 'portrait', title: '{set name}', metrics: ['vmaf', 'psnr_y', 'ssim'],
    sections: ['cover', 'metadata', 'summary_table', 'rate_quality', 'thresholds'], formats: ['html']}},
  {id: 'builtin-full', builtin: true, template: {version: 1, name: 'Full technical', paper: 'letter', orientation: 'landscape', title: '{set name}', metrics: ['vmaf', 'vmaf_neg', 'psnr_y', 'psnr_cb', 'psnr_cr', 'ssim', 'ms_ssim'],
    sections: PQR_SECTIONS.map(([type]) => type), formats: ['html', 'xlsx']}},
  {id: 'builtin-data', builtin: true, template: {version: 1, name: 'Data only', paper: 'letter', orientation: 'portrait', title: '{set name}', metrics: ['vmaf', 'psnr_y', 'ssim'], sections: ['summary_table'], formats: ['csv', 'xlsx']}},
];
const pqrList = (data, key) => (Array.isArray(data) ? data : data?.[key] || []);
async function pqReportDetect() {
  if (PQR.checked) return;
  PQR.checked = true;
  let available = false;
  try {
    const r = await fetch('/api/pq/reports/capabilities');
    if (r.ok) {
      PQR.caps = {formats: ['html', 'csv', 'xlsx'], thumbnails: false, ...(await r.json())};
      available = true;
    }
  } catch {
    /* no report API on this server */
  }
  const changed = available !== PQR.available;
  PQR.available = available;
  $$('.pq-report-btn').forEach((b) => b.classList.toggle('hidden', !available));
  $('#pq-reports').classList.toggle('hidden', !available);
  if (changed) renderPqSets();
  if (available) {
    loadPqReportTemplates();
    loadPqReports();
  }
}
async function loadPqReportTemplates() {
  try {
    const list = pqrList(await api('/api/pq/report-templates'), 'templates').map((t) => ({id: t.id, builtin: !!t.builtin, template: t.template || t}));
    // The server lists its built-in templates (Summary, Full technical, Data only); older lists may hold only saved ones.
    PQR.templates = list.some((t) => t.builtin) ? list : [...PQR_BUILTIN, ...list];
  } catch {
    PQR.templates = PQR_BUILTIN;
  }
}
function pqReportOpen(jobIds, title) {
  if (!PQR.available) return;
  const f = $('#pq-report-form'),
    wanted = new Set(jobIds);
  f.reset();
  $('#pq-report-error').textContent = '';
  const tplSel = $('#pq-report-template');
  tplSel.innerHTML = PQR.templates.map((t, i) => `<option value="${i}">${esc(t.template.name || 'Template')}${t.builtin ? '' : ' (saved)'}</option>`).join('');
  $('#pq-report-title').value = title || '';
  $('#pq-report-title').placeholder = title || 'Name of the set (from the comparisons)';
  const sets = pqSets().filter((s) => s.done.length);
  $('#pq-report-jobs').innerHTML = sets
    .map((s) => `<div class="pq-report-set"><b>${esc(s.name)}</b>${s.done.map((j) => `<label class="check"><input type="checkbox" name="job" value="${esc(j.id)}" ${wanted.has(j.id) ? 'checked' : ''}/> ${esc(pqSideName(j.output))} <small class="mono">VMAF ${fmtNum(j.summary?.vmaf, 2)}</small></label>`).join('')}</div>`)
    .join('') || '<p class="muted-text">No completed comparison yet.</p>';
  $('#pq-report-metrics').innerHTML = Object.entries({vmaf: 'VMAF', vmaf_neg: 'VMAF NEG', psnr_y: 'PSNR-Y', psnr_cb: 'PSNR-Cb', psnr_cr: 'PSNR-Cr', ssim: 'SSIM', ms_ssim: 'MS-SSIM'})
    .map(([k, v]) => `<label class="check"><input type="checkbox" name="metric" value="${k}"/> ${v}</label>`)
    .join('');
  $('#pq-report-sections').innerHTML = PQR_SECTIONS.map(([type, text]) => {
    let opts = '';
    if (type === 'summary_table') opts = '<label class="check"><input type="checkbox" data-opt="delta_to_best" checked/> Δ to best</label>';
    if (type === 'per_frame') opts = '<label class="check"><input type="checkbox" data-opt="one_chart_per_encode"/> One chart per encode</label>';
    if (type === 'worst_segments')
      opts = `<label class="lib-inline">Count<input type="number" data-opt="count" min="1" max="20" value="5"/></label><label class="lib-inline">Window (s)<input type="number" data-opt="window_s" min="0.2" max="30" step="0.1" value="2"/></label><label class="check" ${PQR.caps.thumbnails ? '' : 'title="Picture thumbnails become available after the PQ viewer update"'}><input type="checkbox" data-opt="thumbnails" ${PQR.caps.thumbnails ? '' : 'disabled'}/> Thumbnails${PQR.caps.thumbnails ? '' : ' (available after the PQ viewer update)'}</label>`;
    if (type === 'thresholds') opts = '<label class="lib-inline">Pass ≥<input type="number" data-opt="pass" min="0" max="100" step="0.5" value="93"/></label><label class="lib-inline">Warn ≥<input type="number" data-opt="warn" min="0" max="100" step="0.5" value="85"/></label>';
    return `<div class="pq-report-section" data-section="${type}"><label class="check"><input type="checkbox" name="section" value="${type}"/> ${esc(text)}</label>${opts ? `<div class="pq-report-opts">${opts}</div>` : ''}</div>`;
  }).join('');
  const formats = PQR.caps.formats || [];
  $('#pq-report-formats').innerHTML = Object.entries(PQR_FORMATS)
    .map(([k, v]) => `<label class="check"${formats.includes(k) ? '' : ' title="Not available on this server"'}><input type="checkbox" name="format" value="${k}" ${formats.includes(k) ? '' : 'disabled'}/> ${v}</label>`)
    .join('');
  $('#pq-report-pdf-hint').textContent = formats.includes('pdf') ? '' : PQR.caps.pdf_reason || "PDF output is not available on this server; use HTML and the browser's Save as PDF.";
  pqReportApplyTemplate(0);
  pqReportCount();
  $('#pq-report-dialog').showModal();
  tplSel.focus();
}
function pqReportApplyTemplate(index) {
  const entry = PQR.templates[index];
  if (!entry) return;
  const t = entry.template,
    sections = new Map((t.sections || []).map((s) => (typeof s === 'string' ? [s, {}] : [s.type, s])));
  $('#pq-report-template').value = String(index);
  $$('#pq-report-metrics input').forEach((b) => (b.checked = (t.metrics || ['vmaf']).includes(b.value)));
  $$('#pq-report-sections [data-section]').forEach((box) => {
    const s = sections.get(box.dataset.section);
    box.querySelector('input[name="section"]').checked = !!s;
    box.querySelectorAll('[data-opt]').forEach((o) => {
      if (!s || !(o.dataset.opt in s) || o.disabled) return;
      o.type === 'checkbox' ? (o.checked = !!s[o.dataset.opt]) : (o.value = s[o.dataset.opt]);
    });
  });
  $$('#pq-report-formats input').forEach((b) => (b.checked = !b.disabled && (t.formats || ['html']).includes(b.value)));
  if (!$$('#pq-report-formats input').some((b) => b.checked)) {
    const html = $('#pq-report-formats input[value="html"]');
    if (html && !html.disabled) html.checked = true;
  }
  $('#pq-report-paper').value = t.paper || 'letter';
  $('#pq-report-orientation').value = t.orientation || 'portrait';
  $('#pq-report-del-tpl').classList.toggle('hidden', !!entry.builtin || !entry.id);
}
function pqReportCount() {
  const n = $$('#pq-report-jobs input[name="job"]:checked').length;
  $('#pq-report-jobcount').textContent = `${n} chosen (at most 48)`;
  $('#pq-report-sub').textContent = n ? `${n} comparison${n === 1 ? '' : 's'}; jobs of different references are grouped by reference.` : 'Choose at least one completed comparison.';
}
function pqReportCollect() {
  const f = $('#pq-report-form'),
    checked = (sel) => $$(sel).filter((b) => b.checked).map((b) => b.value),
    metrics = checked('#pq-report-metrics input'),
    jobIds = checked('#pq-report-jobs input[name="job"]');
  const chosenTemplate = PQR.templates[+$('#pq-report-template').value]?.template,
    templateOptions = new Map((chosenTemplate?.sections || []).map((s) => (typeof s === 'string' ? [s, {}] : [s.type, s])));
  const sections = $$('#pq-report-sections [data-section]')
    .filter((box) => box.querySelector('input[name="section"]').checked)
    .map((box) => {
      const type = box.dataset.section,
        {type: _type, ...kept} = templateOptions.get(type) || {},
        // The template's own options (e.g. the stats of a saved template) over the defaults.
        base = {...PQR_SECTIONS.find(([t]) => t === type)[2], ...kept},
        main = metrics.includes('vmaf') ? 'vmaf' : metrics[0];
      // W6 contract 2.2: summary_table sorts by `sort` and has no `metric` option (the server refuses unknown keys).
      if (['rate_quality', 'per_frame', 'distribution', 'worst_segments', 'thresholds'].includes(type) && !metrics.includes(base.metric)) base.metric = main;
      if (type === 'summary_table' && base.sort && !metrics.includes(base.sort)) base.sort = main;
      box.querySelectorAll('[data-opt]').forEach((o) => (base[o.dataset.opt] = o.type === 'checkbox' ? o.checked : +o.value));
      return {type, ...base};
    });
  const formats = checked('#pq-report-formats input');
  const entry = PQR.templates[+$('#pq-report-template').value];
  const error = !jobIds.length ? 'Choose at least one comparison.' : jobIds.length > 48 ? 'Choose at most 48 comparisons.' : !metrics.length ? 'Choose at least one metric.' : !sections.length ? 'Choose at least one section.' : !formats.length ? 'Choose at least one format.' : '';
  return {error, jobIds, body: {template: {version: 1, name: entry?.template.name || 'Custom', paper: f.paper.value, orientation: f.orientation.value, title: entry?.template.title || '{set name}', metrics, sections, formats},
    job_ids: jobIds, ...(f.title.value.trim() ? {title: f.title.value.trim()} : {}), ...(f.notes.value.trim() ? {notes: f.notes.value.trim()} : {})}};
}
$('#pq-report-template').onchange = () => pqReportApplyTemplate(+$('#pq-report-template').value);
$('#pq-report-jobs').addEventListener('change', pqReportCount);
$('#pq-report-close').onclick = $('#pq-report-cancel').onclick = () => $('#pq-report-dialog').close();
$('#pq-report-form').onsubmit = async (event) => {
  event.preventDefault();
  const {error, body} = pqReportCollect();
  if (error) return ($('#pq-report-error').textContent = error);
  $('#pq-report-generate').disabled = true;
  try {
    await api('/api/pq/reports', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body)});
    $('#pq-report-dialog').close();
    toast('Report queued; it appears under Reports when it is ready');
    await loadPqReports();
    $('#pq-reports').scrollIntoView({behavior: 'smooth', block: 'start'});
  } catch (e) {
    $('#pq-report-error').textContent = e.message;
  } finally {
    $('#pq-report-generate').disabled = false;
  }
};
$('#pq-report-preview').onclick = async () => {
  const {error, body, jobIds} = pqReportCollect();
  if (error) return ($('#pq-report-error').textContent = error);
  if (jobIds.length > 12) return ($('#pq-report-error').textContent = 'Preview shows at most 12 comparisons; generate the report for more.');
  const win = window.open('', '_blank');
  try {
    const r = await fetch('/api/pq/reports/preview', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({...body, template: {...body.template, formats: ['html']}})});
    const text = await r.text();
    if (!r.ok) throw new Error((() => { try { return JSON.parse(text).error; } catch { return r.statusText; } })());
    // Sandboxed frame without scripts: the report is data, never code running with this page's origin.
    if (!win) return pqReportPreviewInPage(text); // pop-ups blocked (or an embedded browser): show it in the page
    win.document.title = 'Report preview';
    win.document.body.style.margin = '0';
    const frame = win.document.createElement('iframe');
    frame.setAttribute('sandbox', '');
    frame.style.cssText = 'border:0;width:100%;height:100vh;display:block';
    frame.srcdoc = text;
    win.document.body.append(frame);
  } catch (e) {
    win?.close();
    $('#pq-report-error').textContent = e.message;
  }
};
function pqReportPreviewInPage(html) {
  let dialog = $('#pq-report-preview-dialog');
  if (!dialog) {
    dialog = document.createElement('dialog');
    dialog.id = 'pq-report-preview-dialog';
    dialog.className = 'pq-report-preview-dialog';
    dialog.setAttribute('aria-label', 'Report preview');
    dialog.innerHTML = '<div class="dialog-head"><h3>Report preview</h3><button type="button" data-close aria-label="Close the preview">Close</button></div><iframe sandbox="" title="Report preview"></iframe>';
    dialog.querySelector('[data-close]').onclick = () => dialog.close();
    document.body.append(dialog);
  }
  dialog.querySelector('iframe').srcdoc = html;
  dialog.showModal();
}
$('#pq-report-save-tpl').onclick = async () => {
  const {body} = pqReportCollect(),
    name = prompt('Name of the new template', `${body.template.name} (copy)`);
  if (!name || !name.trim()) return;
  try {
    await api('/api/pq/report-templates', {method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({...body.template, name: name.trim()})});
    await loadPqReportTemplates();
    const i = PQR.templates.findIndex((t) => t.template.name === name.trim());
    $('#pq-report-template').innerHTML = PQR.templates.map((t, k) => `<option value="${k}">${esc(t.template.name || 'Template')}${t.builtin ? '' : ' (saved)'}</option>`).join('');
    if (i >= 0) pqReportApplyTemplate(i);
    toast(`Template “${name.trim()}” saved`);
  } catch (e) {
    $('#pq-report-error').textContent = e.message;
  }
};
$('#pq-report-del-tpl').onclick = async () => {
  const entry = PQR.templates[+$('#pq-report-template').value];
  if (!entry?.id || entry.builtin || !confirm(`Delete the template “${entry.template.name}”?`)) return;
  try {
    await api(`/api/pq/report-templates/${encodeURIComponent(entry.id)}`, {method: 'DELETE'});
    await loadPqReportTemplates();
    $('#pq-report-template').innerHTML = PQR.templates.map((t, k) => `<option value="${k}">${esc(t.template.name || 'Template')}${t.builtin ? '' : ' (saved)'}</option>`).join('');
    pqReportApplyTemplate(0);
  } catch (e) {
    $('#pq-report-error').textContent = e.message;
  }
};
$('#pq-report-new').onclick = () => pqReportOpen(PQ.rows.length ? PQ.rows.map((r) => r.id) : [...PQ.picked], PQ.resultTitle);
async function loadPqReports() {
  clearTimeout(PQR.timer);
  if (!PQR.available) return;
  try {
    const data = await api('/api/pq/reports');
    PQR.reports = pqrList(data, 'reports');
    PQR.warning = (!Array.isArray(data) && data?.warning) || '';
  } catch (e) {
    $('#pq-reports-sub').textContent = e.message;
    return;
  }
  renderPqReports();
  if (PQR.reports.some((r) => r.status === 'queued' || r.status === 'running') && $('#quality').classList.contains('active'))
    PQR.timer = setTimeout(loadPqReports, 3000);
}
function renderPqReports() {
  const total = PQR.reports.reduce((s, r) => s + (r.size ?? r.bytes ?? 0), 0);
  $('#pq-reports-sub').textContent = (PQR.reports.length ? `${PQR.reports.length} report${PQR.reports.length === 1 ? '' : 's'} · ${fmtBytes(total)} · pinned (★) reports are never deleted automatically` : 'Reports you generate are kept here until you delete them.') + (PQR.warning ? ` · ${PQR.warning}` : '');
  $('#pq-reports-rows').innerHTML =
    PQR.reports
      .map((r) => {
        const id = encodeURIComponent(r.id),
          // Files actually written (W6 contract 3.3 `files`); a format that failed at render time is in `unavailable`.
          formats = r.files?.length ? r.files.map((f) => f.format) : r.formats || r.template?.formats || r.request?.template?.formats || [],
          status =
            r.status === 'complete'
              ? '<span class="chip-status chip-ok">ready</span>'
              : r.status === 'failed'
                ? `<span class="chip-status chip-bad" title="${esc(r.error || '')}">failed</span>${r.error ? `<small class="pq-warn">${esc(r.error)}</small>` : ''}`
                : `<span class="pq-bar"><i style="width:${Math.round((r.progress || 0) * 100)}%"></i></span>${esc(r.status)}${r.status === 'running' ? ` ${Math.round((r.progress || 0) * 100)}%` : ''}`;
        const links = r.status === 'complete'
          ? formats.map((k) => `<a href="/api/pq/reports/${id}/download?format=${encodeURIComponent(k)}" download>${esc(k.toUpperCase())}</a>`).join(' ') + (formats.includes('html') ? ` <a href="/api/pq/reports/${id}/download?format=html&inline=1" target="_blank" rel="noopener">Open</a>` : '')
          : '';
        return `<tr data-report="${esc(r.id)}"><td class="wrap"><b>${esc(r.title || r.template?.name || 'Report')}</b>${r.template?.name ? `<small class="mono">${esc(r.template.name)}</small>` : ''}</td><td class="wrap">${status}</td><td class="mono">${fmtTime(r.created)}</td><td class="num">${(r.job_ids || r.jobs || []).length || '—'}</td><td class="num">${fmtBytes(r.size ?? r.bytes ?? null)}</td><td class="pq-report-links">${links}${Object.entries(r.unavailable || {}).map(([k, why]) => `<small class="pq-warn" title="${esc(why)}">${esc(k.toUpperCase())} not available</small>`).join('')}${(r.warnings || []).length ? `<small class="pq-warn" title="${esc(r.warnings.join('\n'))}">${r.warnings.length} warning${r.warnings.length === 1 ? '' : 's'}</small>` : ''}</td><td class="pq-report-acts"><button type="button" class="pq-pin${r.pinned ? ' pinned' : ''}" data-pin-report aria-pressed="${!!r.pinned}" aria-label="${r.pinned ? 'Unpin' : 'Pin'} report ${esc(r.title || '')}" title="${r.pinned ? 'Pinned: never deleted automatically. Click to unpin' : 'Pin: never delete automatically'}">${r.pinned ? '★' : '☆'}</button><button type="button" class="danger-text" data-del-report aria-label="Delete report ${esc(r.title || '')}" title="Delete">×</button></td></tr>`;
      })
      .join('') || '<tr><td colspan="7" class="muted-text">No reports yet. Use Report… on a comparison set.</td></tr>';
  $$('#pq-reports-rows [data-pin-report]').forEach(
    (b) =>
      (b.onclick = async () => {
        const id = b.closest('[data-report]').dataset.report,
          pinned = b.getAttribute('aria-pressed') !== 'true';
        try {
          await api(`/api/pq/reports/${encodeURIComponent(id)}`, {method: 'PUT', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({pinned})});
          await loadPqReports();
        } catch (e) {
          toast(e.message);
        }
      }),
  );
  $$('#pq-reports-rows [data-del-report]').forEach(
    (b) =>
      (b.onclick = async () => {
        const id = b.closest('[data-report]').dataset.report;
        if (!confirm('Delete this report and its files?')) return;
        try {
          await api(`/api/pq/reports/${encodeURIComponent(id)}`, {method: 'DELETE'});
          await loadPqReports();
        } catch (e) {
          toast(e.message);
        }
      }),
  );
}
window.addEventListener('resize', drawPqChart);

/* ------------------------------------------------------------ Admin (cycle 18) */
async function loadAdminInputs() {
  try {
    const n = (await api('/api/status')).streams.length;
    $('#admin-input-count').textContent = `${n} input${n === 1 ? '' : 's'} configured.`;
  } catch (error) {
    $('#admin-input-count').textContent = 'Input count unavailable: ' + error.message;
  }
}
async function loadAdminServer() {
  const [health, status] = await Promise.allSettled([api('/api/health?range=300'), api('/api/status')]);
  const errors = [];
  const h = health.status === 'fulfilled' && !health.value.error ? health.value : {};
  if (health.status === 'rejected') errors.push('Server facts: ' + health.reason.message);
  else if (health.value.error) errors.push('Server facts: ' + health.value.error);
  if (status.status === 'rejected') errors.push('Retention: ' + status.reason.message);
  const retention = status.status === 'fulfilled' ? status.value.retention_days : null;
  const fact = (label, value) => `<dt>${esc(label)}</dt><dd>${esc(value ?? '—')}</dd>`;
  $('#admin-server-facts').innerHTML =
    fact('StreamInsight version', h.version) +
    fact('Host', h.hostname) +
    fact('Platform', h.platform) +
    fact('Host uptime', h.uptime_s == null ? null : fmtDuration(h.uptime_s)) +
    fact('StreamInsight uptime', h.service_uptime_s == null ? null : fmtDuration(h.service_uptime_s)) +
    fact('History retention', retention == null ? null : `${retention} day${retention === 1 ? '' : 's'}`);
  const disks = h.disks || [];
  $('#admin-storage tbody').innerHTML = disks.length
    ? disks.map((d) => `<tr><td>${esc(d.label)}</td><td class="mono">${esc(d.path)}</td></tr>`).join('')
    : '<tr><td colspan="2" class="muted-text">Not reported yet.</td></tr>';
  $('#admin-server-error').textContent = errors.join(' · ');
}
$('#admin-server-refresh').onclick = loadAdminServer;
function resetAlarmView() {
  for (const id of ['af-unit', 'at-layout', 'at-scale']) {
    const select = $('#' + id);
    select.value = ([...select.options].find((o) => o.defaultSelected) || select.options[0]).value;
  }
  $('#af-minutes').value = $('#af-minutes').defaultValue;
  $('#af-minutes').max = 43200;
  $('#at-overlap').checked = $('#at-overlap').defaultChecked;
  $('#af-auto').checked = $('#af-auto').defaultChecked;
  AF.inputs = new Set();
  AF.hidden.clear();
  AF.hiddenLanes.clear();
  AF.sel.priorities = new Set();
  AF.sel.codes = new Set();
  AF.pid = '';
  AF.pending = null;
}
$('#admin-reset-filters').onclick = () => {
  try {
    localStorage.removeItem('streamscope.alarmFilters');
    localStorage.removeItem('streaminsight.adminSection');
  } catch {
    /* nothing stored */
  }
  resetAlarmView();
  toast('Saved view filters cleared');
};

/* ------------------------------------------------------------ Admin: upload servers and file sources (cycle 20 W5/W9)
   Upload servers: /api/upload-servers*, /api/inbox*. File sources: /api/ingest/*. Secrets are write-only: the API answers
   password_set / private_key_set, never a value; a blank secret field keeps the stored one. Polled every 5 s only while
   one of these two sections is open (not from refresh()). */
const US_LABELS = {sftp: 'SFTP', ftp: 'FTPS / FTP', smb: 'SMB', nfs: 'NFS'};
const US_STATE = {running: 'ok', applying: 'warn', error: 'bad', off: 'muted-pill', 'not permitted': 'muted-pill'};
const TR_STATE = {complete: 'ok', running: 'ok', queued: 'muted-pill', waiting: 'warn', paused: 'muted-pill',
  conflict: 'warn', failed: 'bad', cancelled: 'muted-pill'};
const INBOX_STATE = {receiving: 'muted-pill', settling: 'warn', ready: 'ok', moved: 'ok', conflict: 'warn', failed: 'bad'};
const US = {data: null, timer: null, editing: null};
const ING = {caps: null, sources: [], browse: null, editing: null};
const jsonReq = (method, body) => ({method, headers: {'Content-Type': 'application/json'}, body: JSON.stringify(body ?? {})});
const csvList = (v) => String(v || '').split(',').map((s) => s.trim()).filter(Boolean);
const lineList = (v) => String(v || '').split('\n').map((s) => s.trim()).filter(Boolean);
function copyText(text) {
  if (navigator.clipboard) navigator.clipboard.writeText(text).then(() => toast('Copied'), () => toast(text));
  else toast(text);
}
function adminPoll() {
  clearTimeout(US.timer);
  US.timer = setTimeout(() => {
    if ($('#admin-uploads').classList.contains('active')) loadAdminUploads(true);
    else if ($('#admin-sources').classList.contains('active')) loadIngestTransfers(true);
  }, 5000);
}
$$('#upload-account-dialog [data-close], #ingest-source-dialog [data-close], #ingest-browse-dialog [data-close]').forEach(
  (b) => (b.onclick = () => b.closest('dialog').close()),
);

/* --- upload servers */
async function loadAdminUploads(poll = false) {
  try {
    const [data, inbox] = await Promise.all([api('/api/upload-servers'), api('/api/inbox')]);
    US.data = data;
    $('#uploads-error').textContent = '';
    renderUploadServers(data, poll);
    renderUploadAccounts(data.accounts);
    renderInbox(data.inbox, inbox.files, poll);
  } catch (error) {
    $('#uploads-error').textContent = 'Upload servers unavailable: ' + error.message;
  }
  adminPoll();
}
function renderUploadServers(data, poll) {
  const helper = data.helper;
  const box = $('#uploads-helper');
  box.classList.toggle('hidden', helper.installed && helper.compatible);
  box.innerHTML = !helper.installed
    ? `<span class="muted-text"><b>The system helper is not installed.</b> SFTP, SMB and NFS need a one-time install by an
       administrator (as root): <span class="mono">${esc(helper.install_command)}</span>. FTPS works without it.</span>`
    : `<span class="muted-text"><b>Helper version ${esc(helper.version)} is not supported.</b> Reinstall it from this
       release: <span class="mono">${esc(helper.install_command)}</span></span>`;
  const cards = $('#uploads-servers');
  const editing = cards.contains(document.activeElement) || cards.querySelector('.us-card[data-dirty]');
  if (poll && editing) {
    for (const [proto, s] of Object.entries(data.servers)) {
      const chip = cards.querySelector(`.us-card[data-proto="${proto}"] .us-state`);
      if (chip) chip.outerHTML = `<span class="pill us-state ${US_STATE[s.state] || 'muted-pill'}">${esc(s.state)}</span>`;
    }
    return;
  }
  cards.innerHTML = Object.entries(data.servers).map(([proto, s]) => {
    const blocked = s.state === 'not permitted';
    const o = s.options || {};
    const ep = s.endpoint || {};
    let options = '';
    if (proto === 'sftp')
      options = `<label class="check"><input type="checkbox" data-k="password_auth" ${o.password_auth !== false ? 'checked' : ''}> Allow passwords (keys always work)</label>`;
    if (proto === 'ftp')
      options = `<label class="check"><input type="checkbox" data-k="plain_allowed" ${o.plain_allowed ? 'checked' : ''}> Also allow plain FTP (clear text)</label>
        <div class="field-row"><label>Control port<input data-k="port" type="number" min="1" max="65535" value="${esc(o.port || 21)}"></label>
        <label>Passive ports<input data-k="passive" value="${esc((o.passive_ports || []).join('-'))}" placeholder="50000-50049"></label></div>
        <div class="field-row">
        <label>Public address (NAT)<input data-k="masquerade" value="${esc(o.masquerade_address || '')}" placeholder="optional IPv4"></label></div>`;
    if (proto === 'smb')
      options = `<label>Encryption<select data-k="encrypt"><option value="desired" ${o.encrypt !== 'required' ? 'selected' : ''}>When the client supports it</option><option value="required" ${o.encrypt === 'required' ? 'selected' : ''}>Required (SMB 3 clients only)</option></select></label>`;
    const prints = [
      ...(ep.host_key_fingerprints || []).map((f) => `<li class="mono">${esc(f)}</li>`),
      ...(ep.tls_fingerprint ? [`<li class="mono">TLS ${esc(ep.tls_fingerprint)}</li>`] : []),
    ].join('');
    return `<article class="us-card" data-proto="${proto}">
      <div class="us-card-head"><h4>${US_LABELS[proto]}</h4><span class="pill us-state ${US_STATE[s.state] || 'muted-pill'}">${esc(s.state)}</span>
        <label class="check us-switch"><input type="checkbox" data-k="enabled" ${s.enabled ? 'checked' : ''} ${blocked ? 'disabled' : ''}> Enabled</label></div>
      <p class="us-endpoint"><span class="mono">${esc(ep.url || '')}</span> <button type="button" class="icon" data-copy="${esc(ep.url || '')}" title="Copy address" aria-label="Copy ${US_LABELS[proto]} address">⧉</button></p>
      ${prints ? `<ul class="us-prints">${prints}</ul>` : ''}
      ${(s.warnings || []).map((w) => `<p class="us-warn">${esc(w)}</p>`).join('')}
      <label>Allowed client networks (CIDR, comma separated)<input data-k="networks" value="${esc((s.allowed_networks || []).join(', '))}" placeholder="${proto === 'nfs' ? 'required, e.g. 192.0.2.0/24' : 'empty = every network the administrator allows'}"></label>
      ${options}
      ${s.firewall ? `<p class="muted-text">${esc(s.firewall)}</p>` : ''}
      ${s.error ? `<p class="us-error">${esc(s.error)}</p>` : ''}
      <div class="us-card-actions"><button type="button" data-save ${blocked ? 'disabled' : ''}>Save ${US_LABELS[proto]}</button></div>
    </article>`;
  }).join('');
  cards.querySelectorAll('[data-copy]').forEach((b) => (b.onclick = () => copyText(b.dataset.copy)));
  cards.querySelectorAll('.us-card').forEach((card) => {
    card.oninput = () => (card.dataset.dirty = '1');
    card.querySelector('[data-save]').onclick = () => saveUploadServer(card);
  });
}
async function saveUploadServer(card) {
  const proto = card.dataset.proto;
  const k = (key) => card.querySelector(`[data-k="${key}"]`);
  const body = {enabled: k('enabled').checked, allowed_networks: csvList(k('networks').value), options: {}};
  if (proto === 'sftp') body.options.password_auth = k('password_auth').checked;
  if (proto === 'smb') body.options.encrypt = k('encrypt').value;
  if (proto === 'ftp') {
    const ports = k('passive').value.split('-').map((p) => parseInt(p, 10));
    body.options = {plain_allowed: k('plain_allowed').checked, masquerade_address: k('masquerade').value.trim(), port: +k('port').value || 21,
      passive_ports: ports.length === 2 ? ports : ports.concat(ports)};
  }
  try {
    const result = await api('/api/upload-servers/' + proto, jsonReq('PUT', body));
    delete card.dataset.dirty;
    toast(`${US_LABELS[proto]}: ${result.state}`);
    loadAdminUploads();
  } catch (error) {
    $('#uploads-error').textContent = `${US_LABELS[proto]}: ${error.message}`;
  }
}
function renderUploadAccounts(accounts) {
  $('#upload-accounts tbody').innerHTML = accounts.length
    ? accounts.map((a) => `<tr><td class="mono">${esc(a.name)}</td><td>${a.protocols.map((p) => esc(p.toUpperCase())).join(', ')}</td>
      <td>${a.password_set ? 'password' : ''}${a.password_set && a.keys.length ? ' + ' : ''}${a.keys.length ? `${a.keys.length} SSH key${a.keys.length > 1 ? 's' : ''}` : ''}</td>
      <td>${esc([a.default_role, ...(a.default_tags || []), a.subfolder ? 'folder ' + a.subfolder : ''].filter(Boolean).join(' · ') || '—')}</td>
      <td>${a.locked ? pill('locked', 'muted-pill') : pill('active', 'ok')}</td>
      <td class="us-row-actions"><button type="button" data-edit="${esc(a.name)}">Edit</button><button type="button" data-del="${esc(a.name)}">Delete</button></td></tr>`).join('')
    : '<tr><td colspan="6" class="muted-text">No upload accounts yet.</td></tr>';
  $$('#upload-accounts [data-edit]').forEach((b) => (b.onclick = () => openUploadAccount(accounts.find((a) => a.name === b.dataset.edit))));
  $$('#upload-accounts [data-del]').forEach((b) => (b.onclick = () => uploadAccountDelete(b.dataset.del)));
}
function openUploadAccount(account) {
  const form = $('#upload-account-form');
  form.reset();
  US.editing = account || null;
  $('#upload-account-title').textContent = account ? `Edit ${account.name}` : 'Add upload account';
  form.name.value = account?.name || '';
  form.name.readOnly = !!account;
  form.password.placeholder = account?.password_set ? 'leave blank to keep' : '8-128 characters';
  form.ssh_keys.placeholder = account?.keys.length ? `${account.keys.length} key(s) stored; paste all keys to replace them` : 'ssh-ed25519 AAAA… user@host';
  $$('#upload-account-form [name="protocols"]').forEach((c) => (c.checked = (account?.protocols || ['sftp']).includes(c.value)));
  form.default_role.value = account?.default_role || '';
  form.default_tags.value = (account?.default_tags || []).join(', ');
  form.subfolder.value = account?.subfolder || '';
  form.locked.checked = !!account?.locked;
  $('#upload-account-error').textContent = '';
  $('#upload-account-dialog').showModal();
}
$('#upload-account-add').onclick = () => openUploadAccount(null);
$('#upload-account-form').onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target;
  const body = {protocols: $$('#upload-account-form [name="protocols"]:checked').map((c) => c.value),
    default_role: form.default_role.value, default_tags: csvList(form.default_tags.value),
    subfolder: form.subfolder.value.trim(), locked: form.locked.checked};
  if (form.password.value) body.password = form.password.value;
  if (form.ssh_keys.value.trim() || !US.editing) body.ssh_keys = lineList(form.ssh_keys.value);
  try {
    if (US.editing) await api('/api/upload-servers/accounts/' + encodeURIComponent(US.editing.name), jsonReq('PUT', body));
    else await api('/api/upload-servers/accounts', jsonReq('POST', {name: form.name.value.trim(), ...body}));
    form.password.value = '';
    $('#upload-account-dialog').close();
    loadAdminUploads();
  } catch (error) {
    $('#upload-account-error').textContent = error.message;
  }
};
async function uploadAccountDelete(name) {
  if (!confirm(`Delete upload account ${name}? Its system user is removed; files it uploaded stay.`)) return;
  try {
    await api('/api/upload-servers/accounts/' + encodeURIComponent(name), {method: 'DELETE'});
    loadAdminUploads();
  } catch (error) {
    $('#uploads-error').textContent = error.message;
  }
}
function renderInbox(inbox, files, poll) {
  const pct = inbox.quota_bytes ? Math.min(100, (100 * (inbox.used_bytes || 0)) / inbox.quota_bytes) : 0;
  $('#uploads-inbox').innerHTML = `<p class="mono">${esc(inbox.path)}</p>
    <div class="us-bar" role="img" aria-label="Inbox usage ${pct.toFixed(0)} percent"><span style="width:${pct.toFixed(1)}%"></span></div>
    <p class="muted-text">${fmtBytes(inbox.used_bytes || 0)} of ${fmtBytes(inbox.quota_bytes)} used</p>
    ${inbox.closed ? `<p class="us-error">Inbox closed: ${esc(inbox.reason || 'quota')}. Uploads are refused until usage drops below 90 %.</p>` : ''}`;
  const form = $('#uploads-inbox-form');
  if (!(poll && form.contains(document.activeElement))) {
    $('#inbox-quota').value = Math.round(inbox.quota_bytes / 2 ** 30);
    $('#inbox-quiet').value = inbox.quiet_s;
    $('#inbox-auto-move').checked = !!inbox.auto_move;
  }
  $('#inbox-files tbody').innerHTML = files.length
    ? files.map((f) => `<tr><td><span class="mono">${esc(f.name)}</span>${f.error ? `<br><span class="us-error">${esc(f.error)}</span>` : ''}${f.warning ? `<br><span class="muted-text">${esc(f.warning)}</span>` : ''}</td>
      <td>${fmtBytes(f.size)}</td><td>${pill(f.state, INBOX_STATE[f.state] || 'muted-pill')}</td>
      <td>${esc([f.protocol, f.account].filter(Boolean).join(' · ') || '—')}</td>
      <td class="us-row-actions">${['ready', 'conflict'].includes(f.state) ? `<button type="button" data-move="pq-references" data-path="${esc(f.path)}">To references</button><button type="button" data-move="pq-outputs" data-path="${esc(f.path)}">To outputs</button>` : ''}</td></tr>`).join('')
    : '<tr><td colspan="5" class="muted-text">The inbox is empty.</td></tr>';
  $$('#inbox-files [data-move]').forEach((b) => (b.onclick = () => inboxMove(b.dataset.path, b.dataset.move)));
}
async function inboxMove(path, target, name) {
  try {
    await api('/api/inbox/move', jsonReq('POST', {path, target, ...(name ? {name} : {})}));
    loadAdminUploads();
  } catch (error) {
    const fresh = /already exists/.test(error.message) && prompt(`${error.message}. New name:`, path.split('/').pop());
    if (fresh) return inboxMove(path, target, fresh);
    $('#uploads-error').textContent = error.message;
  }
}
$('#uploads-inbox-form').onsubmit = async (event) => {
  event.preventDefault();
  try {
    await api('/api/upload-servers/inbox', jsonReq('PUT', {quota_bytes: Math.round(+$('#inbox-quota').value * 2 ** 30),
      quiet_s: Math.round(+$('#inbox-quiet').value), auto_move: $('#inbox-auto-move').checked}));
    toast('Inbox settings saved');
    loadAdminUploads();
  } catch (error) {
    $('#uploads-error').textContent = error.message;
  }
};
$('#admin-uploads-refresh').onclick = () => loadAdminUploads();

/* --- file sources */
async function loadAdminSources() {
  try {
    const [caps, list] = await Promise.all([api('/api/ingest/capabilities'), api('/api/ingest/sources')]);
    ING.caps = caps;
    ING.sources = list.sources;
    $('#sources-error').textContent = caps.enabled ? '' : 'File sources are turned off on this server (ingest_enabled in config.json).';
    const missing = Object.entries(caps.types).filter(([, t]) => !t.available).map(([k, t]) => `${k.toUpperCase()}: ${t.reason}`);
    $('#sources-caps').textContent = `Mounted folders must be below ${caps.folder_prefixes.join(', ')}. Servers must be in ${caps.allowed_networks.join(', ')}.` +
      (missing.length && caps.enabled ? ` Not available: ${missing.join('; ')}.` : '');
    $('#ingest-source-add').disabled = !caps.enabled;
    renderIngestSources();
  } catch (error) {
    $('#sources-error').textContent = 'File sources unavailable: ' + error.message;
  }
  loadIngestTransfers();
}
function sourceWhere(s) {
  if (s.type === 'folder') return s.path + (s.mode === 'in_place' ? ' (in place)' : '');
  return `${s.username ? s.username + '@' : ''}${s.host}:${s.port}${s.type === 'smb' ? '/' + s.share : ''}${s.base_path ? ' ' + s.base_path : ''}`;
}
function renderIngestSources() {
  const rows = ING.sources;
  $('#ingest-sources tbody').innerHTML = rows.length
    ? rows.map((s) => `<tr><td>${esc(s.name)}<br><span class="mono muted-text">${esc(s.id)}</span></td><td>${esc(s.type.toUpperCase())}</td>
      <td class="mono">${esc(sourceWhere(s))}</td>
      <td>${s.enabled ? pill('enabled', 'ok') : pill('disabled', 'muted-pill')}${s.available ? '' : ' ' + pill('library missing', 'bad')}${(s.warnings || []).map((w) => `<br><span class="us-warn">${esc(w)}</span>`).join('')}</td>
      <td class="us-row-actions"><button type="button" data-act="test" data-id="${esc(s.id)}">Test</button><button type="button" data-act="browse" data-id="${esc(s.id)}" ${s.enabled ? '' : 'disabled'}>Browse</button><button type="button" data-act="edit" data-id="${esc(s.id)}">Edit</button><button type="button" data-act="${s.enabled ? 'disable' : 'enable'}" data-id="${esc(s.id)}">${s.enabled ? 'Disable' : 'Enable'}</button><button type="button" data-act="delete" data-id="${esc(s.id)}">Delete</button></td></tr>`).join('')
    : '<tr><td colspan="5" class="muted-text">No file sources yet.</td></tr>';
  $$('#ingest-sources [data-act]').forEach((b) => (b.onclick = () => ingestSourceAction(b.dataset.act, b.dataset.id)));
}
async function ingestSourceAction(act, id) {
  const source = ING.sources.find((s) => s.id === id);
  const out = $('#source-test-result');
  try {
    if (act === 'edit') return openIngestSource(source);
    if (act === 'browse') return openIngestBrowse(source, '');
    if (act === 'delete') {
      if (!confirm(`Delete source ${source.name}? Its waiting transfers are cancelled; imported files stay.`)) return;
      await api('/api/ingest/sources/' + encodeURIComponent(id), {method: 'DELETE'});
    } else if (act === 'enable' || act === 'disable') {
      await api(`/api/ingest/sources/${encodeURIComponent(id)}/${act}`, jsonReq('POST'));
    } else if (act === 'test') {
      out.textContent = `Testing ${source.name}…`;
      const r = await api(`/api/ingest/sources/${encodeURIComponent(id)}/test`, jsonReq('POST'));
      out.innerHTML = `${esc(source.name)}: ${r.ok ? 'connected' : 'failed'}${r.latency_ms != null ? ` in ${r.latency_ms} ms` : ''}${r.banner ? ` · ${esc(r.banner)}` : ''}${r.free != null ? ` · ${fmtBytes(r.free)} free` : ''}${r.error ? ` · ${esc(r.error)}` : ''}` +
        (r.fingerprint && source.type === 'sftp' && !r.host_key_matches ? `<br>Server host key <b>${esc(r.fingerprint)}</b> <button type="button" id="accept-host-key">Accept this key</button>` : '');
      const accept = $('#accept-host-key');
      if (accept) accept.onclick = async () => {
        await api('/api/ingest/sources/' + encodeURIComponent(id), jsonReq('PUT', {host_key: r.fingerprint}));
        out.textContent = `Host key accepted for ${source.name}.`;
        loadAdminSources();
      };
      return;
    }
    loadAdminSources();
  } catch (error) {
    out.textContent = `${source.name}: ${error.message}`;
  }
}
function ingestTypeFields() {
  const type = $('#ingest-type').value;
  $$('#ingest-source-form [data-types]').forEach((el) => el.classList.toggle('hidden', !el.dataset.types.split(' ').includes(type)));
  $('#ingest-source-warning').textContent = type === 'ftp' ? 'Plain FTP sends the user name and password in clear text.' : '';
}
$('#ingest-type').onchange = ingestTypeFields;
function openIngestSource(source) {
  const form = $('#ingest-source-form');
  form.reset();
  ING.editing = source || null;
  $('#ingest-source-title').textContent = source ? `Edit ${source.name}` : 'Add file source';
  $('#ingest-target').innerHTML = (ING.caps?.targets || []).map((t) => `<option value="${esc(t.id)}">${esc(t.label)}</option>`).join('');
  const s = source || {type: 'sftp', enabled: true, include: ING.caps?.default_include || [], watch: {}};
  for (const key of ['name', 'host', 'share', 'base_path', 'username', 'domain', 'host_key', 'ca_pem', 'path'])
    form[key].value = s[key] || '';
  form.type.value = s.type;
  form.type.disabled = !!source;
  form.port.value = s.port || '';
  form.mode.value = s.mode || 'in_place';
  form.default_target.value = s.default_target || 'pq-references';
  form.default_role.value = s.default_role || '';
  form.default_tags.value = (s.default_tags || []).join(', ');
  form.include.value = (s.include || []).join(', ');
  form.max_parallel.value = s.max_parallel || 1;
  form.bandwidth_mbps.value = s.bandwidth_mbps || 0;
  form.tls_verify.checked = s.tls_verify !== false;
  form.smb_encrypt.checked = s.smb_encrypt !== false;
  form.watch_enabled.checked = !!s.watch?.enabled;
  form.watch_interval.value = s.watch?.interval_s || 300;
  form.watch_auto.checked = !!s.watch?.auto_import;
  form.enabled.checked = s.enabled !== false;
  form.password.placeholder = s.password_set ? 'stored; leave blank to keep' : '';
  form.private_key.placeholder = s.private_key_set ? 'stored; leave blank to keep' : '-----BEGIN OPENSSH PRIVATE KEY-----';
  $('#ingest-source-error').textContent = '';
  ingestTypeFields();
  $('#ingest-source-dialog').showModal();
}
$('#ingest-source-add').onclick = () => openIngestSource(null);
$('#ingest-source-form').onsubmit = async (event) => {
  event.preventDefault();
  const form = event.target;
  const type = form.type.value;
  const net = type !== 'folder';
  const body = {name: form.name.value.trim(), enabled: form.enabled.checked, default_target: form.default_target.value,
    default_role: form.default_role.value, default_tags: csvList(form.default_tags.value),
    include: csvList(form.include.value).length ? csvList(form.include.value) : undefined,
    watch: {enabled: form.watch_enabled.checked, interval_s: Math.max(60, +form.watch_interval.value || 300), auto_import: form.watch_auto.checked}};
  if (!ING.editing) body.type = type;
  if (net) {
    Object.assign(body, {host: form.host.value.trim(), base_path: form.base_path.value.trim(), username: form.username.value.trim(),
      max_parallel: +form.max_parallel.value || 1, bandwidth_mbps: +form.bandwidth_mbps.value || 0});
    if (form.port.value) body.port = +form.port.value;
    if (form.password.value) body.password = form.password.value;
  } else Object.assign(body, {path: form.path.value.trim(), mode: form.mode.value});
  if (type === 'smb') Object.assign(body, {share: form.share.value.trim(), domain: form.domain.value.trim(), smb_encrypt: form.smb_encrypt.checked});
  if (type === 'sftp') {
    body.host_key = form.host_key.value.trim();
    if (form.private_key.value.trim()) body.private_key = form.private_key.value;
  }
  if (type === 'ftps') Object.assign(body, {tls_verify: form.tls_verify.checked, ca_pem: form.ca_pem.value.trim()});
  try {
    if (ING.editing) await api('/api/ingest/sources/' + encodeURIComponent(ING.editing.id), jsonReq('PUT', body));
    else await api('/api/ingest/sources', jsonReq('POST', body));
    form.password.value = form.private_key.value = '';
    $('#ingest-source-dialog').close();
    loadAdminSources();
  } catch (error) {
    $('#ingest-source-error').textContent = error.message;
  }
};
async function openIngestBrowse(source, path, cursor = 0) {
  const dialog = $('#ingest-browse-dialog');
  if (!cursor) {
    ING.browse = {source, path, entries: []};
    $('#ingest-browse-title').textContent = `Import from ${source.name}`;
    $('#ingest-browse-target').innerHTML = (ING.caps?.targets || []).map((t) => `<option value="${esc(t.id)}" ${t.id === source.default_target ? 'selected' : ''}>${esc(t.label)}</option>`).join('');
    $('#ingest-browse-error').textContent = '';
    $('#ingest-browse-rows').innerHTML = '<tr><td colspan="4" class="muted-text">Loading…</td></tr>';
    if (!dialog.open) dialog.showModal();
  }
  try {
    const page = await api(`/api/ingest/sources/${encodeURIComponent(source.id)}/browse?path=${encodeURIComponent(path)}&cursor=${cursor}`);
    ING.browse.entries = ING.browse.entries.concat(page.entries);
    ING.browse.cursor = page.cursor;
    ING.browse.inPlace = page.in_place;
    $('#ingest-browse-path').textContent = '/' + page.path + (page.in_place ? '   (in place: these files are already in the library)' : '');
    renderIngestBrowse(page);
  } catch (error) {
    $('#ingest-browse-rows').innerHTML = '';
    $('#ingest-browse-error').textContent = error.message;
  }
}
function renderIngestBrowse(page) {
  const b = ING.browse;
  const up = page.parent !== null && page.parent !== undefined
    ? `<tr><td></td><td colspan="3"><button type="button" class="link-btn" data-dir="${esc(page.parent)}">↑ Parent folder</button></td></tr>` : '';
  $('#ingest-browse-rows').innerHTML = up + (b.entries.map((e, i) => e.type === 'dir'
    ? `<tr><td></td><td colspan="3"><button type="button" class="link-btn" data-dir="${esc(e.path)}">${esc(e.name)}/</button></td></tr>`
    : `<tr><td>${e.importable && !b.inPlace ? `<input type="checkbox" data-i="${i}" aria-label="Select ${esc(e.name)}">` : ''}</td><td class="mono">${esc(e.name)}</td><td>${e.type === 'file' ? fmtBytes(e.size) : esc(e.type)}</td><td>${e.mtime ? fmtTime(e.mtime) : '—'}</td></tr>`).join('') ||
    '<tr><td colspan="4" class="muted-text">Empty folder.</td></tr>');
  $$('#ingest-browse-rows [data-dir]').forEach((d) => (d.onclick = () => openIngestBrowse(b.source, d.dataset.dir)));
  const sync = () => ($('#ingest-browse-import').disabled = !$$('#ingest-browse-rows input:checked').length);
  $$('#ingest-browse-rows input').forEach((c) => (c.onchange = sync));
  sync();
  $('#ingest-browse-more').classList.toggle('hidden', b.cursor == null);
}
$('#ingest-browse-more').onclick = () => openIngestBrowse(ING.browse.source, ING.browse.path, ING.browse.cursor);
$('#ingest-browse-form').onsubmit = async (event) => {
  event.preventDefault();
  const b = ING.browse;
  const items = $$('#ingest-browse-rows input:checked').map((c) => b.entries[+c.dataset.i].path);
  try {
    const r = await api('/api/ingest/transfers', jsonReq('POST', {source_id: b.source.id, items,
      target: $('#ingest-browse-target').value, verify: $('#ingest-browse-verify').value}));
    toast(`${r.transfers.length} transfer${r.transfers.length === 1 ? '' : 's'} queued`);
    $('#ingest-browse-dialog').close();
    loadIngestTransfers();
  } catch (error) {
    $('#ingest-browse-error').textContent = error.message;
  }
};
async function loadIngestTransfers(poll = false) {
  try {
    const {transfers} = await api('/api/ingest/transfers');
    const label = (id) => (ING.caps?.targets || []).find((t) => t.id === id)?.label || id;
    $('#ingest-transfers tbody').innerHTML = transfers.length
      ? transfers.slice(0, 200).map((t) => {
        const pct = t.size ? (100 * t.bytes_done) / t.size : 0;
        const acts = {queued: ['pause'], running: ['pause'], waiting: ['pause', 'retry'], paused: ['resume'],
          failed: ['retry'], conflict: ['rename', 'retry']}[t.status] || [];
        return `<tr><td class="mono">${esc(t.name)}${t.error ? `<br><span class="${t.status === 'failed' ? 'us-error' : 'muted-text'}">${esc(t.error)}</span>` : ''}</td>
        <td>${esc(t.source_name)}<br><span class="mono muted-text">${esc(t.remote_path)}</span></td><td>${esc(label(t.target))}</td>
        <td><div class="us-bar" role="img" aria-label="${pct.toFixed(0)} percent"><span style="width:${pct.toFixed(1)}%"></span></div>
          <span class="muted-text">${fmtBytes(t.bytes_done)}${t.size ? ' / ' + fmtBytes(t.size) : ''}${t.status === 'running' && t.rate_bps ? ` · ${fmtBytes(t.rate_bps)}/s` : ''}${t.status === 'complete' ? ` · ${esc(t.checksum)}` : ''}</span></td>
        <td>${pill(t.status, TR_STATE[t.status] || 'muted-pill')}</td>
        <td class="us-row-actions">${acts.map((a) => `<button type="button" data-tr="${a}" data-id="${esc(t.id)}">${a[0].toUpperCase() + a.slice(1)}</button>`).join('')}<button type="button" data-tr="delete" data-id="${esc(t.id)}">${['running', 'queued', 'waiting', 'paused'].includes(t.status) ? 'Cancel' : 'Remove'}</button></td></tr>`;
      }).join('')
      : '<tr><td colspan="6" class="muted-text">No transfers.</td></tr>';
    $$('#ingest-transfers [data-tr]').forEach((b) => (b.onclick = () => ingestTransferAction(b.dataset.tr, b.dataset.id, transfers)));
  } catch (error) {
    if (!poll) $('#sources-error').textContent = 'Transfers unavailable: ' + error.message;
  }
  adminPoll();
}
async function ingestTransferAction(act, id, transfers) {
  try {
    if (act === 'delete') await api('/api/ingest/transfers/' + id, {method: 'DELETE'});
    else if (act === 'rename') {
      const name = prompt('New file name:', transfers.find((t) => t.id === id)?.name || '');
      if (!name) return;
      await api(`/api/ingest/transfers/${id}/rename`, jsonReq('POST', {name}));
    } else await api(`/api/ingest/transfers/${id}/${act}`, jsonReq('POST'));
    loadIngestTransfers();
  } catch (error) {
    $('#sources-error').textContent = error.message;
  }
}
$('#admin-sources-refresh').onclick = () => loadAdminSources();

/* deep links from notifications: #alarms/<input>, #health, #notifications, #admin/<section> (#admin/notifications, used
   while Notifications sat under Admin, opens the Notifications tab) */
function openFromHash() {
  const [view, arg] = decodeURIComponent(location.hash.slice(1)).split('/');
  if (!['overview', 'alarms', 'scte35', 'analysis', 'inspector', 'quality', 'health', 'notifications', 'admin', 'reports'].includes(view)) return;
  if (view === 'admin' && arg === 'notifications') return show('notifications');
  if (view === 'admin') return showAdmin(arg);
  if (view === 'alarms' && arg) {
    AF.inputs = new Set([arg]);
    AF.hiddenLanes.clear();
    saveAlarmPrefs();
  }
  show(view);
}
window.addEventListener('hashchange', openFromHash);
openFromHash();
