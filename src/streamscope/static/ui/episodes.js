// The Alarms page by episode (2.2.0): GET /api/alarms/episodes, one line per continuing problem.
// Stored records are untouched; "accept" only hides a line in this browser.
(function (root) {
  'use strict';
  const KEY = 'streaminsight.acceptedEpisodes';
  const LIMIT = 500;
  // The server may need about a second for this: it is asked on a new view or filter, else at most this often.
  const REFRESH_MS = 30000;
  const DAY = 86400,
    MAX_BACK = 7 * DAY;
  const CLASS = {
    viewer: { word: 'Viewer impact', icon: '✕', order: 0 },
    monitor: { word: 'Monitor', icon: '!', order: 1 },
    technical: { word: 'Technical', icon: '·', order: 2 },
  };
  const state = { data: null, ctx: null, showTechnical: false, showAccepted: false, request: 0, asked: '', askedAt: 0, failed: false };
  const st = () => root.siStatus;
  const esc = (v) => st().esc(v);

  const key = (r) => `${r.stream_id}|${r.code}|${r.pid ?? ''}`;
  function span(seconds) {
    const s = Math.max(0, Math.round(seconds || 0));
    if (s >= DAY) return `${Math.floor(s / DAY)} day${s >= 2 * DAY ? 's' : ''}`;
    if (s >= 3600) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
    if (s >= 120) return `${Math.floor(s / 60)} min`;
    return `${s} s`;
  }
  const longRunning = (r) => !!r.active && r.duration_s >= DAY;
  function durationText(r) {
    if (r.duration_s >= MAX_BACK) return r.active ? '7 days or more, still going' : '7 days or more';
    if (longRunning(r)) return `constant for ${span(r.duration_s)}`;
    if (r.active) return `${span(r.duration_s)}, still going`;
    return span(r.duration_s);
  }
  function accepted() {
    try {
      const list = JSON.parse(root.localStorage.getItem(KEY) || '[]');
      return new Set(Array.isArray(list) ? list : []);
    } catch {
      return new Set();
    }
  }
  function store(set) {
    try {
      root.localStorage.setItem(KEY, JSON.stringify([...set]));
    } catch {
      /* storage blocked: the choice lasts until the page is reloaded */
    }
  }
  // An accepted problem that has ended is forgotten, so that a new one shows again.
  function prune(rows) {
    const set = accepted(),
      ended = rows.filter((r) => !r.active && set.has(key(r)) && !rows.some((x) => x.active && key(x) === key(r)));
    if (ended.length) {
      ended.forEach((r) => set.delete(key(r)));
      store(set);
    }
    return set;
  }
  // Same order as the server: viewer, monitor, technical; within a class the running ones first, then the newest.
  function visible(rows, options = {}) {
    const hidden = options.accepted || new Set();
    return rows
      .filter((r) => options.showTechnical || r.class !== 'technical')
      .filter((r) => options.showAccepted || !(longRunning(r) && hidden.has(key(r))))
      .sort(
        (a, b) =>
          (CLASS[a.class]?.order ?? 2) - (CLASS[b.class]?.order ?? 2) ||
          Number(b.active) - Number(a.active) ||
          b.start - a.start,
      );
  }
  function rowHtml(r, ctx, hidden) {
    const cls = CLASS[r.class] || CLASS.technical,
      known = st().entry(r.code),
      id = esc(key(r)),
      name = esc(ctx.inputName(r.stream_id));
    const actions = longRunning(r)
      ? `<p class="ep-actions"><span>This has not stopped for more than a day. Accept it, change the limit, or fix it?</span>
<button type="button" data-ep="${hidden.has(key(r)) ? 'unaccept' : 'accept'}" data-key="${id}">${hidden.has(key(r)) ? 'Show again' : 'Accept (hide on this browser)'}</button>
<button type="button" data-ep="limit" data-key="${id}">Change limit</button>
<button type="button" data-ep="details" data-key="${id}">Open Details</button></p>`
      : '';
    return `<li class="ep ep-${esc(r.class)}${r.active ? ' ep-active' : ''}">
<span class="ep-class"><i aria-hidden="true">${cls.icon}</i> ${cls.word}</span>
<div class="ep-main"><b class="ep-channel">${name}</b>
<p class="ep-what">${st().nameHtml(r.code)}${r.pid != null ? ` <small class="code">PID ${esc(r.pid)}</small>` : ''}</p>
${known && r.class !== 'technical' ? `<p class="ep-advice">Viewers: ${esc(known.viewers)} First step: ${esc(known.first_step)} Tell: ${esc(st().role(known.tell))}.</p>` : ''}
<p class="ep-links">${typeof TL !== 'undefined' ? `<button type="button" class="link" data-ep="timeline" data-key="${id}" data-start="${esc(r.start)}">Show on timeline</button>` : ''}${known ? `<button type="button" class="link" data-explain="${esc(r.code)}">What does this mean?</button>` : ''}<span class="muted-text">${esc(r.last_message || '')}</span></p>${actions}</div>
<div class="ep-when"><b>${esc(durationText(r))}</b><span>from ${esc(ctx.fmtTime(r.start))}</span>${r.end ? `<span>to ${esc(ctx.fmtTime(r.end))}</span>` : ''}<span class="muted-text">${Number(r.records || 0).toLocaleString()} record${r.records === 1 ? '' : 's'}</span></div></li>`;
  }
  function render() {
    const box = state.ctx?.box;
    if (!box || !state.data) return;
    const rows = state.data.rows || [],
      totals = state.data.totals || {},
      hidden = prune(rows),
      list = visible(rows, { ...state, accepted: hidden }),
      acceptedCount = rows.filter((r) => longRunning(r) && hidden.has(key(r))).length;
    const summary = `<p class="ep-summary"><b>${totals.viewer || 0}</b> with viewer impact · <b>${totals.monitor || 0}</b> of the monitor · <b>${totals.technical || 0}</b> technical
<span class="muted-text">(${Number(totals.records || 0).toLocaleString()} stored records)</span></p>
<p class="ep-toggles"><label class="check"><input type="checkbox" data-ep="technical"${state.showTechnical ? ' checked' : ''}> Show technical problems (${totals.technical || 0})</label>${
      acceptedCount
        ? `<label class="check"><input type="checkbox" data-ep="show-accepted"${state.showAccepted ? ' checked' : ''}> Show accepted (${acceptedCount})</label>`
        : ''
    }</p>`;
    const empty = !list.length
      ? `<p class="muted-text">${rows.length ? 'Nothing to show with these settings.' : 'No problems in this time range.'}</p>`
      : '';
    const cut = state.data.truncated
      ? `<p class="muted-text">Only the first ${rows.length} lines are listed. The totals are complete; narrow the time range or pick a channel.</p>`
      : '';
    const focused = root.document.activeElement,
      mark = focused && box.contains(focused) ? [focused.dataset?.ep, focused.dataset?.key, focused.dataset?.explain] : null;
    box.innerHTML = `${summary}<ul class="ep-list">${list.map((r) => rowHtml(r, state.ctx, hidden)).join('')}</ul>${empty}${cut}`;
    if (mark)
      [...box.querySelectorAll('button,input')]
        .find((e) => e.dataset.ep === mark[0] && e.dataset.key === mark[1] && e.dataset.explain === mark[2])
        ?.focus();
  }
  // Zooms the chart above to the problem and selects it there.
  function showOnTimeline(row) {
    if (!row || typeof TL === 'undefined') return;
    TL.selectAlarm({ stream_id: row.stream_id, code: row.code, pid: row.pid ?? null, start: row.start, end: row.end ?? TL.now() }, { zoom: true });
    const chart = root.document.getElementById('tl-alarms-view');
    chart?.focus({ preventScroll: true });
    chart?.scrollIntoView({ block: 'start' });
  }
  function onClick(ev) {
    const t = ev.target.closest?.('[data-ep]');
    if (!t) return;
    const what = t.dataset.ep,
      row = (state.data?.rows || []).find((r) => key(r) === t.dataset.key);
    if (what === 'timeline')
      return void showOnTimeline((state.data?.rows || []).find((r) => key(r) === t.dataset.key && String(r.start) === t.dataset.start));
    if (what === 'technical') state.showTechnical = t.checked;
    else if (what === 'show-accepted') state.showAccepted = t.checked;
    else if (what === 'accept' || what === 'unaccept') {
      const set = accepted();
      set[what === 'accept' ? 'add' : 'delete'](t.dataset.key);
      store(set);
    } else if (row) return void state.ctx[what === 'limit' ? 'changeLimit' : 'openDetails']?.(row.stream_id);
    render();
  }
  // ctx: {box, api, query, inputName, fmtTime, changeLimit, openDetails, unavailable}
  // A new view asks again at once.
  const expire = () => {
    state.askedAt = 0;
  };
  // A moving window differs only by rounding from one refresh to the next.
  const askKey = (query) => query.replace(/minutes=([\d.]+)/, (_, m) => `minutes=${Math.round(m)}`);
  async function load(ctx, now = Date.now()) {
    state.ctx = ctx;
    if (!ctx.box.dataset.bound) {
      ctx.box.dataset.bound = '1';
      ctx.box.addEventListener('click', onClick);
    }
    const asked = askKey(ctx.query);
    if (asked === state.asked && now - state.askedAt < REFRESH_MS) return;
    state.asked = asked;
    state.askedAt = now;
    const request = ++state.request;
    try {
      const [data] = await Promise.all([ctx.api(`/api/alarms/episodes?limit=${LIMIT}&${ctx.query}`), st().loadCatalog()]);
      if (request !== state.request) return;
      if (!data || !Array.isArray(data.rows)) throw new Error('unexpected answer');
      state.data = data;
      state.failed = false;
      render();
    } catch (e) {
      if (request !== state.request) return;
      state.data = null;
      ctx.box.innerHTML = `<p class="muted-text">The list of problems is not available from this server (${esc(e.message)}). The stored alarm records are below.</p>`;
      // Open the records once; the person may close them again.
      if (!state.failed) ctx.unavailable?.();
      state.failed = true;
    }
  }
  root.siEpisodes = { load, expire, render, span, durationText, longRunning, visible, rowHtml, prune, key };
})(typeof window === 'undefined' ? globalThis : window);
