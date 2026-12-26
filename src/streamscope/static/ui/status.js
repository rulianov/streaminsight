// Channel status on the page (2.2.0): the status word, its sentence and the advice from alarm-catalog.json.
// The server sends `channel` with every status item; without it (an older server) the page derives a coarse one.
// Loaded before app.js; no other script is needed to use (or test) it.
(function (root) {
  'use strict';
  const STATES = {
    down: { word: 'Down', icon: '✕', rank: 4 },
    degraded: { word: 'Degraded', icon: '▲', rank: 3 },
    not_monitored: { word: 'Not monitored', icon: '–', rank: 1 },
    ok: { word: 'OK', icon: '✓', rank: 0 },
  };
  let catalog = null;
  let pending = null;

  const esc = (v) =>
    String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

  function setCatalog(value) {
    catalog = value && typeof value === 'object' && value.alarms ? value : null;
  }
  // One request; a failure is retried at the next call, and the page shows codes and messages meanwhile.
  function loadCatalog(fetcher = root.fetch) {
    if (catalog) return Promise.resolve(catalog);
    if (!pending)
      pending = Promise.resolve()
        .then(() => fetcher('/ui/alarm-catalog.json'))
        .then((r) => (r.ok ? r.json() : null))
        .then((value) => {
          setCatalog(value);
          return catalog;
        })
        .catch(() => null)
        .finally(() => (pending = null));
    return pending;
  }
  const entry = (code, variant) => {
    const base = catalog?.alarms?.[code];
    if (!base) return null;
    return { ...base, ...(variant ? base.variants?.[variant] || {} : {}) };
  };
  const alarmName = (code, variant) => entry(code, variant)?.name || code || '';
  const alarmClass = (code) => entry(code)?.class || '';
  const role = (key) => catalog?.roles?.[key] || key || '';
  const word = (term) => catalog?.words?.[term] || '';
  const draft = () => !!catalog && catalog.reviewed === false;

  // Readable name first, the code in small print; a code the catalogue does not know is shown as it is.
  const nameHtml = (code, variant) =>
    entry(code, variant)
      ? `<span class="alarm-name">${esc(alarmName(code, variant))}</span> <small class="code">${esc(code)}</small>`
      : `<span class="alarm-name">${esc(code)}</span>`;

  // `page` is what app.js itself knows: {problems: [text], signalLoss, monitoring: [text]}.
  function fallback(s, page) {
    const make = (state, sentence, code = '', since = null) => ({
      state, sentence, code, since, causes: [], technical: 0, recovering: false, monitorProblem: '', basis: 'page',
    });
    if (s.status === 'disabled') return make('not_monitored', 'Monitoring is switched off');
    if (s.status === 'unresponsive' || s.status === 'restarting') return make('not_monitored', 'No current data from the monitor');
    if (s.status === 'starting') return make('not_monitored', 'Monitoring is starting');
    const active = (s.active_alarms || []).filter((a) => ['viewer', ''].includes(alarmClass(a.code)) && a.priority === 1);
    if (s.status === 'failed') return make('down', 'The channel could not be opened', 'INPUT_FAILED');
    if (s.status === 'reconnecting') return make('down', 'The connection is lost', 'INPUT_RECONNECT');
    if (page.signalLoss) return make('down', 'No signal', 'NO_SIGNAL', s.last_packet_at || null);
    if (page.problems?.length)
      return make(
        'degraded',
        active[0] && entry(active[0].code) ? alarmName(active[0].code) : 'There is a problem: ' + page.problems.join(', '),
        active[0]?.code || '',
        active[0]?.since || null,
      );
    return make('ok', 'Packets are arriving');
  }
  function channelOf(s, page = {}) {
    const c = s.channel;
    let out;
    if (c && STATES[c.state])
      out = {
        state: c.state, sentence: c.sentence || '', code: c.code || '', since: c.since ?? null, causes: c.causes || [],
        technical: c.technical || 0, recovering: !!c.recovering, monitorProblem: c.monitor_problem || '', basis: c.basis || '', planned: c.planned || null,
      };
    else out = fallback(s, page);
    // The switch on this page takes effect before the next server status.
    if (s.status === 'disabled')
      out = { ...out, state: 'not_monitored', sentence: 'Monitoring is switched off', code: '', since: null, causes: [] };
    return out;
  }
  // PID_ERROR reads differently for picture and for sound.
  function variantOf(model, s) {
    if (model.code !== 'PID_ERROR') return '';
    const video = model.causes.includes('NO_VIDEO'),
      audio = model.causes.includes('NO_AUDIO');
    if (video !== audio) return video ? 'video' : 'audio';
    if (video) return '';
    const missing = (kind) => s?.service?.tracks?.[kind]?.[0] > 0;
    if (missing('video') !== missing('audio')) return missing('video') ? 'video' : 'audio';
    return '';
  }
  function advice(model, s) {
    if (model.state === 'ok') return null;
    if (model.state === 'not_monitored') {
      const off = s?.status === 'disabled' || /switched off/i.test(model.sentence);
      return {
        viewers: 'Unknown: nobody is checking this channel.',
        first_step: off ? 'Press Enable if this channel should be watched.' : 'Wait a minute. If it stays, open the Health page.',
        tell: role('admin') || 'StreamInsight administrator',
        code: '', variant: '',
      };
    }
    const variant = variantOf(model, s),
      e = entry(model.code, variant);
    if (!e) return null;
    return {
      viewers: e.viewers, first_step: e.first_step, tell: role(e.tell), tellKey: e.tell, name: e.name, code: model.code, variant, draft: draft(),
    };
  }
  const badge = (state) => {
    const st = STATES[state] || STATES.not_monitored;
    return `<span class="ch-badge ch-${esc(state)}"><i aria-hidden="true">${st.icon}</i> ${st.word}</span>`;
  };
  // The sentence ends with the time the trouble started, in the zone of the page.
  function sentenceHtml(model, fmtSince) {
    let text = String(model.sentence || STATES[model.state].word).replace(/\.$/, '');
    const since =
      model.since && model.state !== 'ok' && fmtSince
        ? ` <span class="ch-since">(${model.recovering ? 'started' : 'since'} ${esc(fmtSince(model.since))})</span>`
        : '';
    return `${esc(text)}${since}.`;
  }
  // Status sentence, what viewers notice, first step, whom to tell, the monitor's own problem.
  function block(model, s, { fmtSince, monitoring = [], contact, notes = '' } = {}) {
    const a = advice(model, s);
    const who = a?.tellKey && contact ? contact(a.tellKey) : '';
    const monitor = [model.monitorProblem, ...monitoring].filter(Boolean);
    const rows = a
      ? `<dl class="ch-advice"><dt>Viewers</dt><dd>${esc(a.viewers)}</dd><dt>First step</dt><dd>${esc(a.first_step)}</dd><dt>Tell</dt><dd>${esc(a.tell)}${who ? `: <b>${esc(who)}</b>` : ''}</dd></dl>`
      : '';
    const links = [
      a?.code
        ? `<button type="button" class="link" data-explain="${esc(a.code)}" data-variant="${esc(a.variant)}">What does this mean?</button>`
        : '',
      model.technical
        ? `<button type="button" class="link" data-tech title="Timing and table alarms. They do not change the status.">+${model.technical} technical</button>`
        : '',
      a?.draft ? '<span class="draft-tag" title="An engineer has not yet approved this advice">draft text</span>' : '',
    ].join('');
    return `<p class="ch-sentence">${sentenceHtml(model, fmtSince)}</p>${notes}${rows}${
      monitor.length
        ? `<p class="ch-monitor"><b>Problem of the monitor, not of the channel:</b> ${esc(monitor.join(' · '))}. Tell: ${esc(role('admin') || 'StreamInsight administrator')}.</p>`
        : ''
    }${links ? `<p class="ch-links">${links}</p>` : ''}`;
  }
  function counts(models) {
    const out = { ok: 0, degraded: 0, down: 0, not_monitored: 0 };
    for (const m of models) out[m.state] += 1;
    out.bad = out.down + out.degraded;
    return out;
  }
  const rank = (model, attention = false) => STATES[model.state].rank + (attention && model.state === 'ok' ? 2 : 0);

  root.siStatus = {
    STATES, setCatalog, loadCatalog, catalog: () => catalog, entry, alarmName, alarmClass, role, word, draft, nameHtml,
    channelOf, variantOf, advice, badge, sentenceHtml, block, counts, rank, esc,
  };
})(typeof window === 'undefined' ? globalThis : window);
