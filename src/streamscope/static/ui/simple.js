// Simple view, the 24 h history bar and the wall (2.5.0). The same channel data and status components as the Expert view:
// app.js draws the cards, this file holds the choice of view, the history of GET /api/channels/history and the wall screen.
// Loaded before app.js; everything that needs no page can be tested on its own.
(function (root) {
  'use strict';
  const VIEW_KEY = 'si-view';
  const HISTORY_HOURS = 24;
  const HISTORY_EVERY_MS = 60000,
    HISTORY_MISSING_MS = 300000; // a server without the address is asked again now and then: it may be upgraded
  const HEALTHY_PICTURE_MS = 30000,
    FAULTY_PICTURE_MS = 5000;
  const STATE_WORDS = { ok: 'OK', degraded: 'Degraded', down: 'Down', planned: 'Planned work', not_monitored: 'Not monitored', unknown: 'No data' };
  const CAUSE_WORDS = {
    NO_SIGNAL: 'no signal', SYNC_LOSS: 'sync lost', NO_PAT: 'no program table', NO_PMT: 'no program map', NO_VIDEO: 'no picture',
    NO_AUDIO: 'no sound', HEAVY_LOSS: 'heavy loss', PARTIAL: 'part missing', ERRORED: 'errors',
  };
  const esc = (v) => root.siStatus.esc(v);

  /* ---- input type (2.8.0): a short label from the address. The label and its tooltip never repeat the address, which may hold a
     passphrase. ---- */
  const isMulticast = (host) =>
    /^(22[4-9]|23\d)\.\d{1,3}\.\d{1,3}\.\d{1,3}$/.test(host) || (host.includes(':') && /^ff/i.test(host));
  function inputType(url, linkMode, encrypted) {
    const m = /^\s*([a-z][a-z0-9+.-]*):\/\/([^/?#]*)/i.exec(String(url || ''));
    if (!m) return { label: '', title: '' };
    const scheme = m[1].toLowerCase(),
      authority = m[2].slice(m[2].lastIndexOf('@') + 1),
      host = authority.startsWith('[') ? authority.slice(1).split(']')[0] : authority.split(':')[0];
    if (scheme === 'srt' || scheme === 'rist') {
      const label = scheme.toUpperCase();
      let title = linkMode === 'listener' ? `${label} listener: the sender calls this server` : `${label} caller: this server calls the sender`;
      if (scheme === 'srt' && encrypted !== undefined) title += encrypted ? '. Encrypted.' : '. Not encrypted.';
      return { label, title };
    }
    if (scheme === 'udp' || scheme === 'rtp') {
      const name = scheme.toUpperCase(),
        multicast = isMulticast(host);
      return {
        label: multicast ? `${name} multicast` : name,
        title: multicast ? `${name} sent to a multicast group` : `${name} sent to one address (unicast)`,
      };
    }
    return { label: scheme.toUpperCase(), title: `${scheme.toUpperCase()} input` };
  }

  /* ---- the overview filter (2.8.0): Active, Attention, Inactive. Inactive means switched off. ---- */
  const inactive = (s) => s.status === 'disabled';
  const matches = (s, query) => `${s.name} ${s.id} ${s.url}`.toLowerCase().includes(query);
  // `rank` says how much a channel needs attention (2 or more: yes).
  const inFilter = (s, filter, rank) =>
    filter === 'inactive' ? inactive(s) : !inactive(s) && (filter !== 'attention' || rank(s) >= 2);
  const filterChannels = (list, filter, query, rank) => list.filter((s) => matches(s, query) && inFilter(s, filter, rank));
  function filterCounts(list, rank) {
    const count = (filter) => list.filter((s) => inFilter(s, filter, rank)).length;
    return { active: count('active'), attention: count('attention'), inactive: count('inactive') };
  }
  // What to say when no card is shown. `showInactive`: offer the button that opens Inactive.
  function emptyFilter(list, filter, query) {
    if (!list.length) return { title: 'No channels configured', text: 'Use + Add channel to start monitoring.', showInactive: false };
    if (filter !== 'inactive' && list.every(inactive))
      return { title: 'All channels are switched off.', text: '', showInactive: true };
    const off = filter === 'active' && query ? list.filter((s) => inactive(s) && matches(s, query)).length : 0;
    if (off)
      return {
        title: `No active channel matches. ${off} inactive channel${off === 1 ? ' does' : 's do'}.`,
        text: '',
        showInactive: true,
      };
    if (filter === 'inactive' && !list.some(inactive))
      return { title: 'No channel is switched off.', text: '', showInactive: false };
    return { title: 'No channels match these filters', text: 'Change the search or status filter.', showInactive: false };
  }
  // The channel list of the timeline: switched-off channels come last, under their own heading (their history stays available).
  function channelOptions(list) {
    const option = (s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`,
      off = list.filter(inactive);
    return (
      list.filter((s) => !inactive(s)).map(option).join('') +
      (off.length ? `<optgroup label="Inactive">${off.map(option).join('')}</optgroup>` : '')
    );
  }

  /* ---- the view: Simple unless this browser chose Expert ---- */
  const storage = () => {
    try {
      return root.localStorage || null;
    } catch {
      return null;
    }
  };
  function readMode(store = storage()) {
    try {
      return store?.getItem(VIEW_KEY) === 'expert' ? 'expert' : 'simple';
    } catch {
      return 'simple';
    }
  }
  let current = readMode();
  const mode = () => current;
  const simple = () => current === 'simple';
  function setMode(value, store = storage()) {
    current = value === 'expert' ? 'expert' : 'simple';
    try {
      store?.setItem(VIEW_KEY, current);
    } catch {
      /* storage blocked: the choice lasts until the page is closed */
    }
    applyMode();
    return current;
  }
  function applyMode() {
    const doc = root.document;
    if (!doc) return;
    doc.body.dataset.ui = current;
    delete doc.body.dataset.graph;
    for (const b of doc.querySelectorAll('[data-ui-mode]')) {
      const on = b.dataset.uiMode === current;
      b.classList.toggle('active', on);
      b.setAttribute('aria-pressed', String(on));
    }
  }
  // Somebody asked for the graphs of a channel: they open in the Simple view too.
  function revealGraph() {
    if (root.document) root.document.body.dataset.graph = 'open';
  }

  /* ---- pictures: on the wall and on a phone, healthy channels every 30 s and faulty ones every 5 s ---- */
  function pictureEvery({ relaxed, state, hasPicture }, normal) {
    if (!relaxed || !hasPicture) return normal;
    return state === 'down' || state === 'degraded' ? FAULTY_PICTURE_MS : HEALTHY_PICTURE_MS;
  }

  /* ---- history: per channel [[start, end, state, cause]], in epoch seconds ----
     Read with care, because the address is new: the list may sit under `channels`, `history` or at the top, as a map by channel id or a
     list of {id, intervals}. A state that is not known, and time that no interval covers, is "No data", never OK. */
  const isObject = (v) => !!v && typeof v === 'object' && !Array.isArray(v);
  function stateName(value) {
    const s = String(value ?? '').toLowerCase().replace(/[ -]/g, '_');
    if (s === 'maintenance') return 'planned';
    return Object.hasOwn(STATE_WORDS, s) ? s : 'unknown';
  }
  function interval(row, since, until) {
    const [start, end, state, cause] = Array.isArray(row) ? row : isObject(row) ? [row.start, row.end, row.state, row.cause] : [];
    if (typeof start !== 'number' || !Number.isFinite(start)) return null;
    const stop = end == null ? until : end;
    if (typeof stop !== 'number' || !Number.isFinite(stop)) return null;
    const a = Math.max(start, since),
      b = Math.min(stop, until);
    return b > a ? [a, b, stateName(state), typeof cause === 'string' ? cause : ''] : null;
  }
  function parseHistory(data, now, hours = HISTORY_HOURS) {
    if (!isObject(data)) return null;
    const until = Number.isFinite(data.until) ? data.until : now,
      since = Number.isFinite(data.since) && data.since < until ? data.since : until - hours * 3600;
    const source = data.channels ?? data.history ?? data.rows ?? data;
    const listed = Array.isArray(source)
      ? source.filter(isObject).map((c) => [c.id ?? c.stream_id ?? c.channel, c.intervals ?? c.history ?? c.segments])
      : isObject(source)
        ? Object.entries(source).map(([id, v]) => [id, Array.isArray(v) ? v : (v?.intervals ?? v?.history ?? v?.segments)])
        : [];
    const channels = new Map();
    for (const [id, rows] of listed)
      if (id != null && Array.isArray(rows))
        channels.set(String(id), rows.map((r) => interval(r, since, until)).filter(Boolean).sort((a, b) => a[0] - b[0]));
    return { since, until, channels };
  }
  const span = (seconds) =>
    seconds >= 3600
      ? `${Math.floor(seconds / 3600)} h ${Math.floor((seconds % 3600) / 60)} min`
      : seconds >= 60
        ? `${Math.floor(seconds / 60)} min`
        : `${Math.max(1, Math.round(seconds))} s`;
  const causeWord = (cause) => CAUSE_WORDS[cause] || String(cause || '').toLowerCase().replace(/_/g, ' ');
  // "Down 4 min (no sound), degraded 2 min" in words, for the eye and for a screen reader.
  function summary(intervals, since, until) {
    const total = { down: 0, degraded: 0, planned: 0 };
    let known = 0,
      worst = null;
    for (const [a, b, state, cause] of intervals) {
      if (state !== 'unknown' && state !== 'not_monitored') known += b - a;
      if (state in total) total[state] += b - a;
      if (state === 'down' && cause && (!worst || b - a > worst[1] - worst[0])) worst = [a, b, cause];
    }
    if (!known) return 'No history yet';
    const parts = [];
    if (total.down) parts.push(`down ${span(total.down)}${worst ? ` (${causeWord(worst[2])})` : ''}`);
    if (total.degraded) parts.push(`degraded ${span(total.degraded)}`);
    if (total.planned) parts.push(`planned work ${span(total.planned)}`);
    let text = parts.join(', ') || 'no interruption';
    if (known < 0.95 * (until - since)) text += `; only ${span(known)} measured`;
    return text[0].toUpperCase() + text.slice(1);
  }
  function barHtml(history, id, fmtTime = (t) => String(t)) {
    const intervals = history?.channels.get(String(id));
    if (!intervals) return '';
    const { since, until } = history,
      width = until - since;
    const parts = intervals
      .filter((i) => i[2] !== 'unknown')
      .map(([a, b, state, cause]) => {
        const title = `${STATE_WORDS[state]}, ${fmtTime(a)} to ${fmtTime(b)}${cause ? `: ${causeWord(cause)}` : ''}`;
        return `<i class="h-${state}" style="left:${(((a - since) / width) * 100).toFixed(3)}%;width:${(((b - a) / width) * 100).toFixed(3)}%" title="${esc(title)}"></i>`;
      })
      .join('');
    const text = summary(intervals, since, until);
    return `<div class="history"><div class="history-bar" role="img" aria-label="${esc(`Last ${HISTORY_HOURS} hours: ${text}`)}">${parts}</div><p class="history-text" aria-hidden="true"><span>Last ${HISTORY_HOURS} h</span> ${esc(text)}</p></div>`;
  }

  const hist = { data: null, at: 0, missing: false, busy: false };
  // Resolves to true when the cards should be drawn again. Never throws.
  async function loadHistory(now, fetcher = root.fetch, clock = Date.now) {
    if (hist.busy || clock() - hist.at < (hist.missing ? HISTORY_MISSING_MS : HISTORY_EVERY_MS)) return false;
    hist.busy = true;
    try {
      const init = { cache: 'no-store' };
      if (root.AbortSignal?.timeout) init.signal = root.AbortSignal.timeout(20000);
      const r = await fetcher(`/api/channels/history?hours=${HISTORY_HOURS}`, init);
      if ([404, 405, 501].includes(r.status)) {
        const had = !!hist.data;
        Object.assign(hist, { data: null, missing: true });
        return had;
      }
      const parsed = r.ok ? parseHistory(await r.json(), now) : null;
      if (!parsed) return false; // a passing failure keeps what was known; the bar carries its own times
      Object.assign(hist, { data: parsed, missing: false });
      return true;
    } catch {
      return false;
    } finally {
      hist.at = clock();
      hist.busy = false;
    }
  }
  const history = () => hist.data;

  /* ---- the wall: large pictures, name and status, no buttons on a channel ---- */
  const faulty = (state) => state === 'down' || state === 'degraded';
  // Channels that became Down or Degraded since the last look. `seen` null: the first look, nothing is new.
  function newFaults(seen, list) {
    const now = new Set(list.filter((c) => faulty(c.model.state)).map((c) => c.s.id));
    return { seen: now, fresh: seen ? [...now].filter((id) => !seen.has(id)) : [] };
  }
  const wallColumns = (n) => (n <= 1 ? 1 : n <= 4 ? 2 : n <= 9 ? 3 : n <= 16 ? 4 : n <= 25 ? 5 : 0); // 0: as many as fit
  function tileHtml({ s, model }, url, fmtSince) {
    const eligible = s.thumbnail?.eligible;
    const picture = eligible
      ? `<img data-thumb="${esc(s.id)}" alt="${esc(`Picture of ${s.name}`)}"${url ? ` src="${esc(url)}" class="ready"` : ''}>${model.state === 'down' && url ? '<span class="wall-old">Last picture received</span>' : ''}`
      : `<span>${esc(s.thumbnail?.reason || 'No picture')}</span>`;
    return `<article class="wall-tile wall-${esc(model.state)}"><div class="wall-picture">${picture}</div><div class="wall-name"><strong>${esc(s.name)}</strong>${root.siStatus.badge(model.state)}</div>${model.state === 'ok' ? '' : `<p>${root.siStatus.sentenceHtml(model, fmtSince)}</p>`}</article>`;
  }
  function wallSummary(list, off) {
    const bad = list.filter((c) => faulty(c.model.state)).length,
      unknown = list.filter((c) => c.model.state === 'not_monitored').length;
    const head = !list.length
      ? 'No channel is switched on'
      : bad
        ? `${bad} of ${list.length} down or degraded`
        : unknown === list.length
          ? 'No channel is monitored right now'
          : 'No channel is down or degraded';
    return `${head}${unknown && unknown < list.length ? ` · ${unknown} not monitored` : ''}${off ? ` · ${off} switched off, not shown` : ''}`;
  }

  const wall = { seen: null, sound: false, audio: null };
  let app = null;
  const $ = (sel) => root.document.querySelector(sel);
  function beep() {
    const ctx = wall.audio;
    if (!ctx) return;
    ctx.resume?.();
    for (const [at, hz] of [[0, 880], [0.3, 660]]) {
      const tone = ctx.createOscillator(),
        gain = ctx.createGain();
      tone.frequency.value = hz;
      gain.gain.value = 0.2;
      tone.connect(gain).connect(ctx.destination);
      tone.start(ctx.currentTime + at);
      tone.stop(ctx.currentTime + at + 0.22);
    }
  }
  // The dialog itself says whether the wall is up: its close event can come a frame late.
  const wallOpen = () => !!root.document?.querySelector('#wall')?.open;
  // Called with every status and once a second for the stale warning.
  function renderWall() {
    if (!app || !wallOpen()) return;
    const all = app.streams();
    const list = app.sort(all.filter((s) => s.status !== 'disabled')).map((s) => ({ s, model: app.model(s) }));
    const stale = app.stale();
    $('#wall-summary').textContent = app.loaded() ? wallSummary(list, all.length - list.length) : 'Loading channel state…';
    $('#wall-stale').textContent = stale;
    $('#wall-stale').classList.toggle('hidden', !stale);
    const grid = $('#wall-grid'),
      cols = wallColumns(list.length);
    grid.dataset.cols = cols || 'fill';
    grid.classList.toggle('stale', !!stale);
    const html = list.map((c) => tileHtml(c, app.pictureUrl(c.s.id), app.fmtSince)).join('');
    if (grid.siHtml !== html) grid.innerHTML = grid.siHtml = html;
    if (!app.loaded() || stale) return;
    const faults = newFaults(wall.seen, list);
    wall.seen = faults.seen;
    if (faults.fresh.length) {
      $('#wall-new').textContent = 'New fault: ' + list.filter((c) => faults.fresh.includes(c.s.id)).map((c) => c.s.name).join(', ');
      if (wall.sound) beep();
    }
  }
  function soundButton() {
    const b = $('#wall-sound');
    b.setAttribute('aria-pressed', String(wall.sound));
    b.textContent = `Sound on a new fault: ${wall.sound ? 'on' : 'off'}`;
  }
  function openWall() {
    if (wallOpen()) return;
    wall.seen = null;
    $('#wall-new').textContent = '';
    soundButton();
    $('#wall').showModal();
    root.history.replaceState(null, '', '#wall');
    renderWall();
    app.pictures();
  }
  function closed() {
    if (root.document.fullscreenElement) root.document.exitFullscreen?.()?.catch?.(() => {});
    if (root.location.hash === '#wall') root.history.replaceState(null, '', root.location.pathname + root.location.search);
  }
  function init(hooks) {
    app = hooks;
    applyMode();
    for (const b of root.document.querySelectorAll('[data-ui-mode]'))
      b.onclick = () => {
        setMode(b.dataset.uiMode);
        hooks.changed();
      };
    $('#wall-open').onclick = openWall;
    $('#wall-close').onclick = () => $('#wall').close();
    $('#wall').addEventListener('close', closed);
    $('#wall-sound').onclick = () => {
      wall.sound = !wall.sound;
      const Audio = root.AudioContext || root.webkitAudioContext;
      if (wall.sound && Audio) wall.audio = wall.audio || new Audio();
      soundButton();
      if (wall.sound) beep(); // so the person hears what to expect, and that it works
    };
    const full = $('#wall-full');
    full.classList.toggle('hidden', !$('#wall').requestFullscreen);
    full.onclick = () =>
      root.document.fullscreenElement ? root.document.exitFullscreen() : $('#wall').requestFullscreen().catch(() => {});
  }
  root.siSimple = {
    VIEW_KEY, readMode, mode, simple, setMode, applyMode, revealGraph, pictureEvery, parseHistory, summary, barHtml, loadHistory, history,
    newFaults, wallColumns, tileHtml, wallSummary, init, openWall, wallOpen, renderWall,
    inputType, filterChannels, filterCounts, emptyFilter, channelOptions,
  };
})(typeof window === 'undefined' ? globalThis : window);
