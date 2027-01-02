// The one alarm list of the Alarms page (2.9.0, docs/design/release-2.9.0.md 2.1 and 2.2): the alarms of the time range, or of the
// moment that was clicked in the graph, grouped by type; "Records" is the second view of the same list.
// It changes on a click, never on pointing, and a live refresh waits while it is being read. `group`, `inMoment` and the HTML
// functions are pure and run in node for tests.
(function (root) {
  'use strict';
  const DAY = 86400, MAX_BACK = 7 * DAY, PAGE = 20;
  // 2.10.0: the sections are the TR 101 290 priorities, then everything outside the standard.
  const SECTIONS = [['P1', 'Priority 1'], ['P2', 'Priority 2'], ['P3', 'Priority 3'], ['other', 'Other alarms']];
  const st = () => root.siStatus;
  const esc = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'})[c]);
  const name = (code) => st()?.alarmName(code) || code;
  const span = (s) => root.siEpisodes.span(s);
  const tr = () => root.siTr;
  const countOf = (rows) => rows.reduce((n, r) => n + (r.alarms || 1), 0);
  const many = (n, word) => `${Number(n).toLocaleString()} ${word}${n === 1 ? '' : 's'}`;

  // One alarm, also across refreshes: the start of one that has been going for days moves with the time range.
  const alarmKey = (a) => `${a.stream_id}|${a.code}|${a.pid ?? ''}|${a.active ? 'going' : a.start}`;
  const longRunning = (r) => !!r.active && r.duration_s >= DAY;
  function durationText(r) {
    if (r.duration_s >= MAX_BACK) return r.active ? '7 days or more, still going' : '7 days or more';
    if (longRunning(r)) return `constant for ${span(r.duration_s)}`;
    if (r.active) return `${span(r.duration_s)}, still going`;
    return span(r.duration_s);
  }
  // The alarms that overlap the moment; one still going lasts until `now`. Both edges count.
  function inMoment(rows, around, now = Infinity) {
    if (!around) return rows;
    return rows.filter((r) => r.start <= around.until && (r.end ?? now) >= around.since);
  }
  const newest = (r) => (r.active ? Infinity : r.end ?? r.start);
  // Sections (P1, P2, P3, Other) of groups: one per type, and per channel when several are shown.
  // In a section: still going, then urgency, then newest.
  function group(rows, {many: channels = false} = {}) {
    const groups = new Map();
    for (const row of rows) {
      const cls = tr()?.group(row.code) || 'other';
      const key = `${cls}|${channels ? row.stream_id : ''}|${row.code}`;
      let g = groups.get(key);
      if (!g) groups.set(key, (g = {key, cls, code: row.code, stream_id: channels ? row.stream_id : null, priority: row.priority,
        rows: [], active: false, last: 0, latest: 0, pids: 0, viewers: false}));
      g.rows.push(row);
      g.priority = Math.min(g.priority, row.priority);
      g.active ||= !!row.active;
      g.viewers ||= row.class === 'viewer';
      g.last = Math.max(g.last, newest(row));
      g.latest = Math.max(g.latest, row.end ?? row.start);
    }
    for (const g of groups.values()) {
      g.rows.sort((a, b) => Number(b.active) - Number(a.active) || newest(b) - newest(a) || (a.pid ?? -1) - (b.pid ?? -1) || b.start - a.start);
      g.pids = new Set(g.rows.filter((r) => r.pid != null).map((r) => `${r.stream_id}|${r.pid}`)).size;
    }
    const order = (a, b) => Number(b.active) - Number(a.active) || a.priority - b.priority || b.last - a.last || a.key.localeCompare(b.key);
    return SECTIONS.map(([cls, title]) => ({cls, title, groups: [...groups.values()].filter((g) => g.cls === cls).sort(order)}))
      .filter((s) => s.groups.length);
  }

  /* ---------------------------------------------------------- HTML */
  const badge = (code, urgency) => tr()?.badge(code, urgency) || '';
  const titleHtml = (code) => (tr()?.number(code) ? `${esc(tr().title(code))} <span class="alarm-plain">${esc(name(code))}</span>` : esc(name(code)));
  const action = (act, text, key, more = '') => `<button type="button" class="link" data-act="${act}" data-key="${esc(act + ':' + key)}"${more}>${text}</button>`;

  // ctx: {channelName(id), when(t), pidName(channel, pid), details: Map alarmKey -> {messages, cause}}
  const pidText = (row, ctx) => (row.pid == null ? 'Whole stream' : `PID ${row.pid}${ctx.pidName?.(row.stream_id, row.pid) ? ' ' + ctx.pidName(row.stream_id, row.pid) : ''}`);
  function alarmHtml(row, ui, ctx) {
    const id = alarmKey(row), open = ui.openAlarm === id;
    const head = `<button type="button" class="al-alarm" data-act="alarm" data-key="${esc('alarm:' + id)}" data-alarm="${esc(id)}" aria-expanded="${open}">` +
      `<span class="al-pid">${esc(pidText(row, ctx))}</span><span>${esc(ctx.when(row.start))}</span><span>${esc(durationText(row))}</span>` +
      `<span class="al-reports">${(row.alarms || 1) > 1 ? many(row.alarms, 'alarm') + ', short pauses joined · ' : ''}${many(row.records, 'report')}</span></button>`;
    if (!open) return `<li>${head}</li>`;
    const d = ctx.details?.get(id);
    const messages = !d || d.messages === null ? '<p class="muted-text">Loading…</p>'
      : d.messages === false ? '<p class="muted-text">The messages could not be loaded.</p>'
        : !d.messages.length ? `<p class="muted-text">${esc(row.last_message || 'No stored message')}</p>`
          : d.messages.map((m) => `<div class="tl-message"><span class="mono">${esc(ctx.when(m.ts))}</span><span>${esc(m.message)}</span></div>`).join('');
    const more = longRunning(row)
      ? `<p class="al-long">This has not stopped for more than a day. Change the limit, or fix it?</p>` : '';
    return `<li>${head}<div class="al-one" data-alarm="${esc(id)}">${d?.cause ? `<p class="tl-cause"><b>Cause:</b> ${esc(d.cause)}</p>` : ''}` +
      `${messages}${more}<p class="al-actions">${action('show', 'Show on graph', id)}` +
      `${action('only-pid', row.pid == null ? 'Only whole-stream alarms' : `Only PID ${esc(row.pid)}`, id)}` +
      `${longRunning(row) ? action('limit', 'Change limit', id) + action('channel', 'Open channel details', id) : ''}</p></div></li>`;
  }
  function groupHtml(g, ui, ctx) {
    const open = ui.open.has(g.key), known = st()?.entry(g.code);
    const counted = g.pids ? `${many(g.pids, 'PID')}, ${many(countOf(g.rows), 'alarm')}` : many(countOf(g.rows), 'alarm');
    let html = `<div class="al-group"><button type="button" class="al-row" data-act="group" data-key="${esc('group:' + g.key)}" data-group="${esc(g.key)}" ` +
      `aria-expanded="${open}" title="${esc(g.code)}">${badge(g.code, g.priority)}<b>${g.stream_id != null ? esc(ctx.channelName(g.stream_id)) + ' · ' : ''}${titleHtml(g.code)}</b>` +
      `<span class="al-meta">${counted}${g.viewers ? ' <span class="al-viewers">viewers may notice</span>' : ''}</span><span class="al-last">${g.active ? '<em>still going</em>' : 'last ' + esc(ctx.when(g.latest))}</span></button>`;
    if (!open) return html + '</div>';
    const advice = known ? `<dl class="ch-advice"><dt>Viewers</dt><dd>${esc(known.viewers)}</dd><dt>First step</dt><dd>${esc(known.first_step)}</dd>` +
      `<dt>Tell</dt><dd>${esc(st().role(known.tell))}</dd></dl>` : '';
    const shown = ui.more.get(g.key) || PAGE;
    html += `<div class="al-detail">${advice}<p class="al-actions">${known ? `<button type="button" class="link" data-explain="${esc(g.code)}">What does this mean?</button>` : ''}` +
      `${action('only-type', 'Only this type', g.key)}${action('hide-type', 'Hide this type', g.key)}<span class="code">${esc(g.code)}</span></p>` +
      `<ul>${g.rows.slice(0, shown).map((r) => alarmHtml(r, ui, ctx)).join('')}</ul>` +
      (g.rows.length > shown ? `<button type="button" class="al-show-more" data-act="more" data-key="${esc('more:' + g.key)}" data-group="${esc(g.key)}">Show more (${g.rows.length - shown})</button>` : '') +
      '</div>';
    return html + '</div>';
  }
  // Never empty without a reason. model: {rows, total, filtered, around}
  function emptyHtml(model) {
    if (model.filtered && model.total)
      return `<p class="al-empty">No alarm matches these filters. ${Number(model.total).toLocaleString()} ${model.total === 1 ? 'is' : 'are'} hidden. ` +
        '<button type="button" data-act="clear" data-key="clear">Clear filters</button></p>';
    if (model.around && model.total)
      return '<p class="al-empty">No alarm at this time. <button type="button" data-act="range" data-key="range">Show the whole range</button></p>';
    return '<p class="al-empty">No alarms in this time range.</p>';
  }
  function listHtml(model, ui, ctx) {
    const sections = group(model.rows, {many: model.many});
    if (!sections.length) return emptyHtml(model);
    return sections.map((s) => `<section data-group="${s.cls}"><h4>${s.title}</h4>${s.groups.map((g) => groupHtml(g, ui, ctx)).join('')}</section>`).join('');
  }
  // model.records: the loaded pages of the records that pass the filter, null while they load, false when they could not be
  // loaded. model.recordsTotal: how many pass it in all; model.recordsMore: there is another page.
  function recordsHtml(model, ui, ctx) {
    const rows = model.records;
    if (rows === false) return '<p class="al-empty">The stored records could not be loaded.</p>';
    if (!rows) return '<p class="al-empty">Loading…</p>';
    if (!rows.length) return emptyHtml(model);
    const total = model.recordsTotal ?? rows.length;
    return `<table class="al-records"><thead><tr><th>Time <span class="tz" data-tz-label></span></th><th>Alarm</th><th>PID</th><th>Message</th></tr></thead><tbody>${rows
      .map((r) => `<tr><td class="mono">${esc(ctx.when(r.ts))}</td><td title="${esc(r.code)}">${badge(r.code, r.priority)} ${model.many ? esc(ctx.channelName(r.stream_id)) + ' · ' : ''}${titleHtml(r.code)}</td>` +
        `<td class="mono">${r.pid == null ? '—' : esc(r.pid)}</td><td>${esc(r.message)}</td></tr>`).join('')}</tbody></table>` +
      (model.recordsMore ? `<button type="button" class="al-show-more" data-act="more-records" data-key="more-records">Show more (${Math.max(0, total - rows.length).toLocaleString()})</button>` : '');
  }

  /* ---------------------------------------------------------- the list on the page */
  const ui = {open: new Set(), more: new Map(), openAlarm: null, view: 'alarms'};
  let box = null, ctx = null, model = null, pending = null, pointer = false, touched = 0;
  const $ = (cls) => box.querySelector('.' + cls);

  function mount(element, context) {
    box = element;
    ctx = {...context, details: new Map()};
    box.innerHTML = '<div class="al-head"><h3 class="al-title" tabindex="-1"></h3><div class="al-line"><span class="al-count"></span>' +
      '<span class="al-steps"><button type="button" data-act="earlier">‹ earlier</button><button type="button" data-act="later">later ›</button></span>' +
      '<div class="segmented al-views" role="group" aria-label="View of the list"><button type="button" data-view="alarms">Alarms</button>' +
      '<button type="button" data-view="records">Records</button></div><button type="button" data-act="range" class="al-range hidden">Show the whole range</button>' +
      '<button type="button" data-act="csv" class="al-csv hidden">⤓ CSV</button></div>' +
      '<button type="button" class="al-new hidden" data-act="show-new"></button></div><div class="al-body" tabindex="0" role="region" aria-label="Alarms"></div>';
    box.addEventListener('click', onClick);
    box.addEventListener('pointerenter', (e) => {if (e.pointerType !== 'touch') pointer = true;});
    box.addEventListener('pointerleave', () => {pointer = false;});
  }
  // Is somebody reading it? Then a refresh must not move a row.
  function held() {
    const body = $('al-body'), focus = root.document.activeElement;
    return pointer || (!!focus && box.contains(focus)) || body.scrollTop > 0 || (ui.view === 'alarms' && ui.open.size > 0) || Date.now() - touched < 1000;
  }
  const ids = (m) => (ui.view === 'records' ? (m.records || []).map((r) => r.id ?? `${r.ts}|${r.code}|${r.pid}`) : m.rows.map(alarmKey));
  // How many of `next` are not on the screen. An alarm that only ended, or grew, is not new.
  function countNew(shown, next) {
    if (ui.view === 'records') {
      const seen = new Set(ids(shown));
      return ids(next).filter((id) => !seen.has(id)).length;
    }
    const same = (a, b) => a.stream_id === b.stream_id && a.code === b.code && (a.pid ?? null) === (b.pid ?? null) &&
      a.start <= (b.end ?? Infinity) && (a.end ?? Infinity) >= b.start;
    return next.rows.filter((r) => !shown.rows.some((o) => same(o, r))).length;
  }
  // `refresh`: new data of the same view (a live page); anything the person did is shown at once.
  function show(next, {refresh = false} = {}) {
    if (refresh && model && model.loaded && held()) {
      pending = next;
      const added = countNew(model, next);
      const button = $('al-new');
      // alarms that left the range stay on screen too; say so, or the list and the status line would disagree for no visible reason
      const gone = !added && ids(model).length !== ids(next).length;
      button.textContent = gone ? 'Some have left the range - update' : `${added} new - show`;
      button.classList.toggle('hidden', !added && !gone);
      return;
    }
    model = next;
    pending = null;
    render();
  }
  // A filter or a moment changes what the data is about: the old rows must not stay.
  function reset() {
    pending = null;
    if (box) $('al-body').scrollTop = 0;
  }
  function render() {
    if (!box || !model) return;
    $('al-title').textContent = model.title;
    $('al-count').textContent = model.count;
    $('al-range').classList.toggle('hidden', !model.around);
    $('al-new').classList.add('hidden');
    $('al-csv').classList.toggle('hidden', ui.view !== 'records' || !model.records || !model.records.length);
    $('al-csv').textContent = `⤓ CSV (${Number(model.recordsTotal || 0).toLocaleString()} record${model.recordsTotal === 1 ? '' : 's'})`;
    for (const b of box.querySelectorAll('[data-view]')) {
      b.classList.toggle('active', b.dataset.view === ui.view);
      b.setAttribute('aria-pressed', String(b.dataset.view === ui.view));
    }
    const body = $('al-body'), top = body.scrollTop;
    const focused = root.document.activeElement, key = focused && body.contains(focused) ? focused.dataset.key || focused.dataset.explain : null;
    body.innerHTML = model.error ? `<p class="al-empty">${esc(model.error)}</p>`
      : !model.loaded ? '<p class="al-empty">Loading…</p>'
        : (model.truncated ? `<p class="muted-text">${esc(model.truncated)}</p>` : '') +
          (ui.view === 'records' ? recordsHtml(model, ui, ctx) : listHtml(model, ui, ctx));
    ctx.rendered?.();
    body.scrollTop = top;
    if (key) [...body.querySelectorAll('button')].find((b) => (b.dataset.key || b.dataset.explain) === key)?.focus({preventScroll: true});
  }
  const find = (id) => model?.rows.find((r) => alarmKey(r) === id);
  function close() {
    if (!ui.openAlarm) return;
    ui.openAlarm = null;
    ctx.unmark?.();
  }
  async function open(row) {
    const id = alarmKey(row);
    ui.openAlarm = id;
    ctx.mark?.(row);
    render();
    const d = ctx.details.get(id);
    if (d && d.messages) return;
    ctx.details.set(id, {messages: null, cause: ''});
    if (ctx.details.size > 50) ctx.details.delete(ctx.details.keys().next().value);
    const [messages, cause] = await Promise.all([ctx.messages(row).catch(() => false), ctx.cause(row).catch(() => '')]);
    ctx.details.set(id, {messages, cause});
    render();
  }
  function onClick(ev) {
    const t = ev.target.closest('button');
    if (!t || !box.contains(t) || t.dataset.explain) return;
    touched = Date.now();
    if (t.dataset.view) {
      ui.view = t.dataset.view;
      $('al-body').scrollTop = 0;
      render();
      return void ctx.view?.(ui.view);
    }
    const act = t.dataset.act, key = (t.dataset.key || '').slice(act.length + 1);
    if (act === 'earlier' || act === 'later') return void ctx.step(act === 'later' ? 1 : -1);
    if (act === 'range') return void ctx.range();
    if (act === 'clear') return void ctx.clear();
    if (act === 'csv') return void ctx.csv();
    if (act === 'show-new') {
      if (pending) model = pending;
      pending = null;
      return void render();
    }
    if (act === 'group') {
      const g = t.dataset.group;
      if (ui.open.has(g)) {
        ui.open.delete(g);
        if (model.rows.some((r) => alarmKey(r) === ui.openAlarm && g.endsWith('|' + r.code))) close();
      } else ui.open.add(g);
      return void render();
    }
    if (act === 'more') {ui.more.set(t.dataset.group, (ui.more.get(t.dataset.group) || PAGE) + PAGE); return void render();}
    if (act === 'more-records') {t.disabled = true; return void ctx.moreRecords();}
    if (act === 'only-type' || act === 'hide-type') {
      const code = key.slice(key.lastIndexOf('|') + 1);
      close();
      return void ctx[act === 'only-type' ? 'onlyType' : 'hideType'](code);
    }
    const row = find(t.dataset.alarm || key);
    if (!row) return;
    if (act === 'alarm') {
      if (ui.openAlarm === alarmKey(row)) {close(); return void render();}
      return void open(row);
    }
    if (act === 'only-pid') return void ctx.onlyPid(row.pid ?? 'none');
    if (act === 'show') return void ctx.showOnGraph(row);
    if (act === 'limit') return void ctx.changeLimit(row.stream_id);
    if (act === 'channel') return void ctx.openDetails(row.stream_id);
  }

  const api = {group, inMoment, alarmKey, durationText, longRunning, listHtml, recordsHtml, emptyHtml, mount, show, reset, held,
    view: () => ui.view, ui,
    // for tests: hold() / release() stand for the pointer entering and leaving
    hold: () => {pointer = true;}, release: () => {pointer = false;}};
  root.siAlarmList = api;
  if (typeof module !== 'undefined' && module.exports) module.exports = api;
})(typeof window === 'undefined' ? globalThis : window);
