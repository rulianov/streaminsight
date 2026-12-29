'use strict';
/* Reports view (cycle 22 W3, docs/cycle22-live-stream-reports.md section 9). Loaded after app.js and uses its helpers
   ($, $$, api, esc, toast). Registers window.siViews.reports so app.js show('reports') calls RP.show(); deep link
   #reports/<run_id> opens a stored run (links in report mails); #reports/channel/<id> and #reports/channels/<id>,<id>
   (2.8.0, ids URL-encoded) make and run a report of those channels over the last 24 hours. Every number shown comes from the server's report view
   model: the same tables as the CSV and XLSX files. Times in a report are shown in the report's time zone. */
(() => {
  const RP = {
    built: false,
    caps: null,
    defs: [],
    sets: [],
    windows: [],
    inputs: [],
    runs: [],
    current: null, // definition being edited (saved one or a new draft)
    report: null,
    view: null,
    runId: '',
    busy: false,
    editingSet: null,
    editingWindow: null,
    sort: {},
  };
  const JSON_POST = (body, method = 'POST') => ({
    method,
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(body),
    timeout: 120000,
  });
  const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
  const FORMAT_LABEL = { pdf: 'PDF', xlsx: 'XLSX', csv: 'CSV', html: 'HTML' };
  const e = (v) => esc(v == null ? '' : String(v));

  /* ------------------------------------------------------------ formatting (report zone) */
  function fmtDuration(s) {
    if (s == null || !isFinite(s)) return '–';
    const neg = s < 0;
    let t = Math.round(Math.abs(s));
    const d = Math.floor(t / 86400);
    t -= d * 86400;
    const h = Math.floor(t / 3600),
      m = Math.floor((t % 3600) / 60),
      sec = t % 60;
    const hms = `${d ? String(h).padStart(2, '0') : h}:${String(m).padStart(2, '0')}:${String(sec).padStart(2, '0')}`;
    return (neg ? '-' : '') + (d ? `${d} d ${hms}` : hms);
  }
  /* When something happened on this page (a run was made) follows the display zone of Admin > This browser (app.js fmtTime and
     zoneAbbr, cycle 18 B); the report content stays in the report zone, which the report always names. */
  const fmtShown = (t) => (t ? `${fmtTime(t)} ${zoneAbbr(t)}` : '–');
  const dtfCache = {};
  function fmtDate(t, zone, seconds = true) {
    if (t == null || t === '') return '–';
    const key = zone + seconds;
    if (!dtfCache[key])
      dtfCache[key] = new Intl.DateTimeFormat('sv-SE', {
        timeZone: zone || 'UTC',
        year: 'numeric',
        month: '2-digit',
        day: '2-digit',
        hour: '2-digit',
        minute: '2-digit',
        ...(seconds ? { second: '2-digit' } : {}),
        hourCycle: 'h23',
      });
    return dtfCache[key].format(new Date(t * 1000));
  }
  function fmtCell(raw, col, zone) {
    const cell = raw && typeof raw === 'object' && 'v' in raw ? raw : { v: raw };
    const v = cell.v;
    let text;
    if (cell.d != null) text = cell.d;
    else if (v == null || v === '' || (typeof v === 'number' && !isFinite(v))) text = '–';
    else if (col.kind === 'int') text = Number(v).toLocaleString();
    else if (col.kind === 'float') text = Number(v).toLocaleString(undefined, { minimumFractionDigits: col.digits, maximumFractionDigits: col.digits });
    else if (col.kind === 'pct') text = Number(v).toFixed(col.digits) + ' %';
    else if (col.kind === 'duration') text = fmtDuration(Number(v));
    else if (col.kind === 'datetime') text = fmtDate(Number(v), zone);
    else if (col.kind === 'bool') text = v ? 'yes' : 'no';
    else text = String(v);
    const label = { ok: 'OK', warn: 'Warning', bad: 'Fail', unknown: 'Unknown' }[cell.s];
    if (label && text === '–') text = label;
    return { text, status: cell.s || '', sort: v == null ? null : v };
  }
  const numeric = (col) => ['int', 'float', 'pct', 'duration', 'datetime'].includes(col.kind);

  /* ------------------------------------------------------------ which channels (2.8.0) */
  const NOTHING_CHOSEN = 'Choose at least one channel';
  const scopeProblem = (scope) => (!scope.all && !(scope.inputs || []).length && !(scope.sets || []).length ? NOTHING_CHOSEN : '');
  // Active channels first, then inactive, then removed; otherwise the order of the server.
  const channelRank = (i) => (i.removed ? 2 : i.enabled ? 0 : 1);
  const channelOrder = (list) => [...list].sort((a, b) => channelRank(a) - channelRank(b));
  // The line under the heading of a report: the names of up to five channels, otherwise how many.
  function scopeLine(scope, inputs, sets) {
    if (!scope || scope.all || !((scope.inputs || []).length || (scope.sets || []).length)) return 'All channels';
    const ids = new Set(scope.inputs || []);
    for (const set of sets) if ((scope.sets || []).includes(set.id)) set.inputs.forEach((id) => ids.add(id));
    if (!ids.size) return '';
    if (ids.size > 5) return `${ids.size} channels`;
    return [...ids].map((id) => inputs.find((i) => i.id === id)?.name || id).join(', ');
  }
  function parseLink(hash) {
    const run = /^#reports\/([0-9a-f]{16})$/.exec(hash);
    if (run) return { run: run[1] };
    const m = /^#reports\/(channel|channels)\/([^/]+)$/.exec(hash);
    if (!m) return null;
    try {
      const ids = (m[1] === 'channel' ? [m[2]] : m[2].split(',')).map(decodeURIComponent).filter(Boolean);
      return ids.length ? { ids } : null;
    } catch {
      return null; // a broken %-sequence: an ordinary link to the page
    }
  }
  // A new, unsaved report of these channels over the last 24 hours; null when none of them is known.
  function reportFor(ids, inputs, base) {
    const known = ids.map((id) => inputs.find((i) => i.id === id)).filter(Boolean);
    if (!known.length) return null;
    const name = known.length === 1 ? `${known[0].name} report` : `${known.length} channels report`;
    return { ...base, name: name.slice(0, 80), scope: { all: false, inputs: known.map((i) => i.id), sets: [] } };
  }

  /* ------------------------------------------------------------ data */
  async function loadAll() {
    const [caps, defs, sets, windows, inputs, runs] = await Promise.all([
      api('/api/reports/capabilities'),
      api('/api/reports/definitions'),
      api('/api/reports/sets'),
      api('/api/reports/maintenance'),
      api('/api/reports/inputs'),
      api('/api/reports/runs?limit=30'),
    ]);
    RP.caps = caps;
    RP.defs = defs.definitions;
    RP.sets = sets.sets;
    RP.windows = windows.maintenance;
    RP.inputs = inputs.inputs;
    RP.runs = runs.runs;
  }
  function newDefinition() {
    return {
      id: '',
      name: 'New report',
      scope: { all: true, inputs: [], sets: [] },
      range: { preset: 'last_24h', from: null, to: null },
      timezone: 'settings',
      sections: [...(RP.caps?.defaults.sections || [])],
      options: { ...(RP.caps?.defaults.options || {}) },
      formats: ['pdf', 'xlsx'],
      schedule: { enabled: false, freq: 'daily', at: '07:00', weekday: 1, monthday: 1, destinations: [], attach: ['pdf'], subject: '' },
      notes: '',
    };
  }
  const settingsZone = () => RP.caps?.timezone.effective || 'UTC';
  function zoneOf(def) {
    const tz = def.timezone || 'settings';
    if (tz === 'settings') return settingsZone();
    if (tz.toLowerCase() === 'utc') return 'UTC';
    return tz.startsWith('zone:') ? tz.slice(5) : tz;
  }

  /* ------------------------------------------------------------ layout */
  function build() {
    const root = $('#reports');
    root.innerHTML = `
      <div class="fleet-head">
        <div>
          <p class="eyebrow">SERVICE ASSURANCE</p>
          <h2 class="view-title">Reports</h2>
          <p id="rp-status">Loading report settings…</p>
        </div>
        <div class="fleet-head-actions">
          <a href="/reports-guide.html" target="_blank" rel="noopener" class="report-guide-link">How reports work</a
          ><button id="rp-refresh" type="button" class="icon" title="Reload reports" aria-label="Reload reports">↻</button>
        </div>
      </div>
      <p id="rp-error" class="report-error" role="alert"></p>
      <div class="report-layout">
        <aside class="report-side">
          <section class="report-card">
            <div class="report-card-head"><h2>Saved reports</h2><button id="rp-new" type="button" class="primary">New report</button></div>
            <ul id="rp-defs" class="report-list"></ul>
          </section>
          <section class="report-card">
            <div class="report-card-head"><h2>Recent runs</h2><button id="rp-runs-refresh" type="button" class="icon" title="Reload runs" aria-label="Reload runs">↻</button></div>
            <ul id="rp-runs" class="report-list report-runs"></ul>
          </section>
          <section class="report-card">
            <div class="report-card-head"><h2>Channel sets</h2><button id="rp-set-new" type="button">New set</button></div>
            <ul id="rp-sets" class="report-list"></ul>
            <div id="rp-set-editor" class="report-mini-editor hidden"></div>
          </section>
          <section class="report-card">
            <div class="report-card-head"><h2>Maintenance windows</h2><button id="rp-win-new" type="button">New window</button></div>
            <p class="report-hint">Planned work: time inside a window is excluded from availability.</p>
            <ul id="rp-wins" class="report-list"></ul>
            <div id="rp-win-editor" class="report-mini-editor hidden"></div>
          </section>
        </aside>
        <div class="report-main">
          <form id="rp-editor" class="report-card report-editor" autocomplete="off"></form>
          <div class="report-actions" role="toolbar" aria-label="Report actions">
            <button id="rp-run" type="button" class="primary">Run</button>
            <button type="button" data-export="pdf">PDF</button>
            <button type="button" data-export="xlsx">XLSX</button>
            <button type="button" data-export="csv">CSV</button>
            <button type="button" data-export="html">HTML</button>
            <button id="rp-print" type="button">Print</button>
            <span class="report-actions-gap"></span>
            <button id="rp-save" type="button">Save</button>
            <button id="rp-delete" type="button" class="danger-text">Delete</button>
          </div>
          <p id="rp-progress" class="report-progress" role="status" aria-live="polite"></p>
          <div id="rp-out" class="report-doc" aria-live="polite"></div>
        </div>
      </div>`;
    $('#rp-refresh').onclick = () => refreshAll();
    $('#rp-runs-refresh').onclick = () => loadRuns();
    $('#rp-new').onclick = () => edit(newDefinition());
    $('#rp-run').onclick = () => runReport();
    $('#rp-print').onclick = () => printReport();
    $('#rp-save').onclick = () => saveReport();
    $('#rp-delete').onclick = () => deleteReport();
    $$('#reports [data-export]').forEach((b) => (b.onclick = () => exportReport(b.dataset.export)));
    $('#rp-set-new').onclick = () => editSet({ id: '', name: '', inputs: [] });
    $('#rp-win-new').onclick = () => editWindow({ id: '', name: '', scope: { all: true, inputs: [], sets: [] }, recurrence: 'none', zone: 'settings', weekday: 7, at: '02:00', duration_s: 3600 });
    RP.built = true;
  }

  function setError(message) {
    $('#rp-error').textContent = message || '';
  }
  function status() {
    const c = RP.caps;
    if (!c) return;
    const b = c.backfill;
    const bits = [`Report zone: ${c.timezone.effective} (server)`];
    bits.push(c.data_from ? `history from ${fmtDate(c.data_from, c.timezone.effective, false)}` : 'no history rolled up yet');
    if (!b.done) bits.push(`preparing older history: ${b.pct.toFixed(0)} %`);
    bits.push(c.pdf ? 'PDF available' : 'PDF: use Print / Save as PDF (not installed on the server)');
    $('#rp-status').textContent = bits.join(' · ');
    const pdf = $('#reports [data-export="pdf"]');
    pdf.title = c.pdf ? 'Download PDF' : 'PDF is not available on this server: opens the print dialog (Save as PDF)';
  }

  /* ------------------------------------------------------------ lists */
  function renderLists() {
    const defs = $('#rp-defs');
    defs.innerHTML = RP.defs.length
      ? RP.defs
          .map((d) => {
            const s = d.schedule || {};
            const sch = s.enabled ? `${s.freq} ${s.freq === 'weekly' ? WEEKDAYS[(s.weekday || 1) - 1].slice(0, 3) + ' ' : ''}${s.at}` : 'not scheduled';
            return `<li><button type="button" class="report-item${RP.current && RP.current.id === d.id ? ' active' : ''}" data-def="${e(d.id)}">
              <strong>${e(d.name)}</strong><small>${e(rangeLabel(d.range))} · ${e(sch)}</small></button></li>`;
          })
          .join('')
      : '<li class="report-empty">No saved reports. Choose channels and a period, then Run or Save.</li>';
    $$('#rp-defs [data-def]').forEach((b) => (b.onclick = () => edit(RP.defs.find((d) => d.id === b.dataset.def))));
    renderRuns();
    const sets = $('#rp-sets');
    sets.innerHTML = RP.sets.length
      ? RP.sets.map((s) => `<li><button type="button" class="report-item" data-set="${e(s.id)}"><strong>${e(s.name)}</strong><small>${s.inputs.length} channel${s.inputs.length === 1 ? '' : 's'}</small></button></li>`).join('')
      : '<li class="report-empty">No channel sets. A set is a named group of channels, with its own totals in a report.</li>';
    $$('#rp-sets [data-set]').forEach((b) => (b.onclick = () => editSet(RP.sets.find((s) => s.id === b.dataset.set))));
    const wins = $('#rp-wins');
    wins.innerHTML = RP.windows.length
      ? RP.windows
          .map((w) => `<li><button type="button" class="report-item" data-win="${e(w.id)}"><strong>${e(w.name)}</strong><small>${e(windowLabel(w))}</small></button></li>`)
          .join('')
      : '<li class="report-empty">No maintenance windows.</li>';
    $$('#rp-wins [data-win]').forEach((b) => (b.onclick = () => editWindow(RP.windows.find((w) => w.id === b.dataset.win))));
  }
  function renderRuns() {
    const list = $('#rp-runs');
    if (!list) return;
    list.innerHTML = RP.runs.length
      ? RP.runs
          .map((r) => {
            const pill = { done: 'ok', failed: 'bad', running: 'warn', queued: 'warn', sending: 'warn' }[r.status] || '';
            const files = (r.files || []).map((f) => `<a href="/api/reports/runs/${e(r.id)}/file?format=${e(f.format)}" download>${e(FORMAT_LABEL[f.format] || f.format)}</a>`).join(' ');
            const who = { ui: 'on demand', schedule: 'scheduled', manual: 'sent now' }[r.trigger] || r.trigger;
            return `<li class="report-run"><button type="button" class="report-item${r.id === RP.runId ? ' active' : ''}" data-run="${e(r.id)}" ${r.view ? '' : 'disabled'}>
              <strong>${e(r.name)}</strong><small>${e(r.label || '')} · ${e(who)}${r.created ? ` · ${e(fmtShown(r.created))}` : ''} · <span class="report-st report-st-${pill}">${e(r.status)}</span>${r.error ? ' · ' + e(r.error) : ''}</small></button>
              ${files ? `<span class="report-files">${files}</span>` : ''}</li>`;
          })
          .join('')
      : '<li class="report-empty">No runs yet.</li>';
    $$('#rp-runs [data-run]').forEach((b) => (b.onclick = () => openRun(b.dataset.run)));
  }
  async function loadRuns() {
    try {
      RP.runs = (await api('/api/reports/runs?limit=30')).runs;
      renderRuns();
    } catch (err) {
      setError(err.message);
    }
  }
  function rangeLabel(range) {
    const p = RP.caps?.presets.find((x) => x.id === range?.preset);
    if (range?.preset === 'custom') return `${String(range.from || '?').replace('T', ' ')} to ${String(range.to || '?').replace('T', ' ')}`;
    return p ? p.label : range?.preset || '';
  }
  function windowLabel(w) {
    if (w.recurrence === 'weekly') return `every ${WEEKDAYS[(w.weekday || 1) - 1]} ${w.at}, ${fmtDuration(w.duration_s)} (${w.zone})`;
    return `${fmtDate(w.start, w.zone, false)} to ${fmtDate(w.end, w.zone, false)} (${w.zone})`;
  }

  /* ------------------------------------------------------------ editor */
  function toLocalInput(value, zone) {
    if (value == null || value === '') return '';
    if (typeof value === 'number' || /^\d{9,11}(\.\d+)?$/.test(String(value))) return fmtDate(Number(value), zone, false).replace(' ', 'T');
    return String(value).slice(0, 16);
  }
  function check(name, value, checked, label) {
    return `<label class="report-check"><input type="checkbox" name="${name}" value="${e(value)}"${checked ? ' checked' : ''} /> ${e(label)}</label>`;
  }
  // `tools`: the buttons and the count of the "Report for" block.
  function inputPicker(name, chosen, tools = false) {
    const filter = '<input type="search" class="report-picker-filter" placeholder="Filter channels" aria-label="Filter channels" />';
    return `<div class="report-picker">
      ${tools ? `<div class="report-picker-tools">${filter}<button type="button" data-pick="shown">Select shown</button><button type="button" data-pick="clear">Clear</button><span class="report-hint report-chosen" role="status"></span></div>` : filter}
      <div class="report-picker-list">${channelOrder(RP.inputs)
        .map((i) => check(name, i.id, chosen.includes(i.id), i.name + (i.removed ? ' (removed)' : i.enabled ? '' : ' (inactive)')))
        .join('') || '<span class="report-hint">No channels configured.</span>'}</div></div>`;
  }
  function chosenText(channels, sets) {
    return `${channels} chosen${sets ? ` · ${sets} set${sets === 1 ? '' : 's'}` : ''}`;
  }
  // The "Report for" block: ticking a channel or a set means "Chosen channels".
  function wireChannels(form) {
    const box = form.querySelector('.report-channels');
    const some = () => (box.querySelector('[name=scopeall][value=some]').checked = true);
    const count = () =>
      (box.querySelector('.report-chosen').textContent = chosenText(
        box.querySelectorAll('[name=inputs]:checked').length,
        box.querySelectorAll('[name=sets]:checked').length,
      ));
    const changed = () => {
      count();
      if ($('#rp-error').textContent === NOTHING_CHOSEN && !scopeProblem(readForm().scope)) setError('');
    };
    box.addEventListener('change', (ev) => {
      if (ev.target.name === 'inputs' || ev.target.name === 'sets') some();
      changed();
    });
    box.querySelector('[data-pick=shown]').onclick = () => {
      box.querySelectorAll('.report-picker-list label:not(.hidden) input').forEach((x) => (x.checked = true));
      some();
      changed();
    };
    box.querySelector('[data-pick=clear]').onclick = () => {
      box.querySelectorAll('[name=inputs], [name=sets]').forEach((x) => (x.checked = false));
      changed();
    };
    count();
  }
  function wirePickers(scope) {
    $$(`${scope} .report-picker-filter`).forEach((f) => {
      f.oninput = () => {
        const q = f.value.toLowerCase();
        f.closest('.report-picker').querySelectorAll('.report-picker-list label').forEach((l) => l.classList.toggle('hidden', !l.textContent.toLowerCase().includes(q)));
      };
    });
  }
  function zoneOptions(selected) {
    const zones = typeof Intl.supportedValuesOf === 'function' ? Intl.supportedValuesOf('timeZone') : [];
    return `<datalist id="rp-zones">${zones.map((z) => `<option value="${e(z)}"></option>`).join('')}</datalist>`;
  }
  function edit(def) {
    RP.current = JSON.parse(JSON.stringify(def));
    const d = RP.current;
    const caps = RP.caps;
    const zone = zoneOf(d);
    const tzMode = d.timezone === 'settings' || !d.timezone ? 'settings' : d.timezone.toLowerCase() === 'utc' ? 'utc' : 'zone';
    const s = d.schedule || newDefinition().schedule;
    const o = { ...caps.defaults.options, ...(d.options || {}) };
    const dests = caps.destinations || [];
    $('#rp-editor').innerHTML = `
      <div class="report-card-head"><h2>${d.id ? 'Edit report' : 'New report'}</h2><span class="report-hint">${d.id ? 'Saved' : 'Not saved yet'}</span></div>
      <label class="report-name">Name<input name="name" maxlength="80" required value="${e(d.name)}" /></label>
      <fieldset class="report-fieldset report-channels"><legend>Report for</legend>
        <div class="report-inline">
          <label class="report-check" title="Also removed channels that still have history"><input type="radio" name="scopeall" value="all"${d.scope.all ? ' checked' : ''} /> All channels</label>
          <label class="report-check"><input type="radio" name="scopeall" value="some"${d.scope.all ? '' : ' checked'} /> Chosen channels</label>
        </div>
        ${RP.sets.length ? `<div class="report-inline">${RP.sets.map((x) => check('sets', x.id, d.scope.sets.includes(x.id), 'Set: ' + x.name)).join('')}</div>` : ''}
        ${inputPicker('inputs', d.scope.inputs, true)}
      </fieldset>
      <div class="report-grid">
        <label>Period<select name="preset">${caps.presets.map((p) => `<option value="${p.id}"${p.id === d.range.preset ? ' selected' : ''}>${e(p.label)}</option>`).join('')}</select></label>
        <label class="report-custom">From<input type="datetime-local" name="from" value="${e(toLocalInput(d.range.from, zone))}" /></label>
        <label class="report-custom">To<input type="datetime-local" name="to" value="${e(toLocalInput(d.range.to, zone))}" /></label>
        <label>Time zone<select name="tzmode">
          <option value="settings"${tzMode === 'settings' ? ' selected' : ''}>Server (${e(settingsZone())})</option>
          <option value="utc"${tzMode === 'utc' ? ' selected' : ''}>UTC</option>
          <option value="zone"${tzMode === 'zone' ? ' selected' : ''}>Other zone…</option></select></label>
        <label class="report-zone">Zone name<input name="zone" list="rp-zones" placeholder="Europe/London" value="${e(tzMode === 'zone' ? zone : '')}" />${zoneOptions()}</label>
      </div>
      <fieldset class="report-fieldset"><legend>Sections</legend><div class="report-inline">
        ${caps.sections.map((x) => (x.id === 'summary' ? '' : check('sections', x.id, d.sections.includes(x.id), x.label))).join('')}
      </div></fieldset>
      <details class="report-details"><summary>Definitions and thresholds</summary>
        <div class="report-grid">
          <label>Availability calculation<select name="availability_method"><option value="2"${String(o.availability_method) !== '1' ? ' selected' : ''}>2: signal, loss, PAT/PMT, picture and sound</option><option value="1"${String(o.availability_method) === '1' ? ' selected' : ''}>1: as 2.1.0 (signal loss only)</option></select></label>
          <label>Outage threshold (s)<input type="number" name="outage_min_s" min="1" max="300" value="${e(o.outage_min_s)}" /></label>
          <label class="report-method1">Merge gap (s)<input type="number" name="merge_gap_s" min="0" max="60" value="${e(o.merge_gap_s)}" /></label>
          <label>SLA target (%)<input type="number" name="sla_target_pct" min="0" max="100" step="0.001" value="${e(o.sla_target_pct)}" /></label>
          <label>Top offenders<input type="number" name="top_n" min="1" max="50" value="${e(o.top_n)}" /></label>
          <label>Unknown time<select name="unknown_as"><option value="excluded"${o.unknown_as === 'excluded' ? ' selected' : ''}>Excluded (monitor not running)</option><option value="down"${o.unknown_as === 'down' ? ' selected' : ''}>Counted as down (strict SLA)</option></select></label>
          <label>Maintenance windows<select name="maintenance"><option value="exclude"${o.maintenance === 'exclude' ? ' selected' : ''}>Excluded (planned)</option><option value="ignore"${o.maintenance === 'ignore' ? ' selected' : ''}>Ignored</option></select></label>
        </div>
        <label>Notes for readers<textarea name="notes" rows="2" maxlength="2000">${e(d.notes || '')}</textarea></label>
      </details>
      <details class="report-details"${s.enabled ? ' open' : ''}><summary>Schedule and email${s.enabled ? ' (on)' : ''}</summary>
        <label class="report-check"><input type="checkbox" name="sch_enabled"${s.enabled ? ' checked' : ''} /> Send this report by email on a schedule (it always reports a closed period: daily = yesterday, weekly = last week, monthly = last month)</label>
        <div class="report-grid">
          <label>Frequency<select name="freq">${['daily', 'weekly', 'monthly'].map((f) => `<option value="${f}"${s.freq === f ? ' selected' : ''}>${f}</option>`).join('')}</select></label>
          <label>At (report zone)<input type="time" name="at" value="${e(s.at)}" /></label>
          <label class="report-weekly">Weekday<select name="weekday">${WEEKDAYS.map((w, i) => `<option value="${i + 1}"${s.weekday === i + 1 ? ' selected' : ''}>${w}</option>`).join('')}</select></label>
          <label class="report-monthly">Day of month<select name="monthday">${[...Array(28).keys()].map((i) => `<option value="${i + 1}"${s.monthday === i + 1 ? ' selected' : ''}>${i + 1}</option>`).join('')}<option value="-1"${s.monthday === -1 ? ' selected' : ''}>Last day</option></select></label>
          <label>Subject<input name="subject" maxlength="120" placeholder="[StreamInsight] ${e(d.name)}: <period>" value="${e(s.subject)}" /></label>
        </div>
        <div class="report-inline"><span class="report-label">Email destinations</span>${
          dests.length ? dests.map((x) => check('dest', x.id, (s.destinations || []).includes(x.id), x.name + (x.enabled ? '' : ' (disabled)'))).join('') : '<span class="report-hint">No email destination yet: add one in <a href="#notifications">Notifications</a>.</span>'
        }</div>
        <div class="report-inline"><span class="report-label">Attach</span>${['pdf', 'xlsx', 'csv', 'html'].map((f) => check('attach', f, (s.attach || []).includes(f), FORMAT_LABEL[f])).join('')}
          ${caps.pdf ? '' : '<span class="report-hint">PDF is not installed on the server: mails attach XLSX and HTML instead.</span>'}</div>
        <div class="report-inline">
          <button type="button" id="rp-send" ${d.id ? '' : 'disabled title="Save the report first"'}>Send now</button>
          <input type="email" name="test_to" placeholder="test@example.com" aria-label="Send a test to one address" />
          <button type="button" id="rp-send-test" ${d.id ? '' : 'disabled title="Save the report first"'}>Send test</button>
          <span class="report-hint">Attachments up to 3 MB; larger files are linked when the StreamInsight address is set on the Notifications tab.</span>
        </div>
      </details>`;
    const form = $('#rp-editor');
    const sync = () => {
      form.querySelectorAll('.report-custom').forEach((x) => x.classList.toggle('hidden', form.preset.value !== 'custom'));
      form.querySelector('.report-zone').classList.toggle('hidden', form.tzmode.value !== 'zone');
      form.querySelector('.report-weekly').classList.toggle('hidden', form.freq.value !== 'weekly');
      form.querySelector('.report-monthly').classList.toggle('hidden', form.freq.value !== 'monthly');
      form.querySelector('.report-method1').classList.toggle('hidden', form.availability_method.value !== '1');
    };
    form.onchange = sync;
    form.onsubmit = (ev) => ev.preventDefault();
    sync();
    wirePickers('#rp-editor');
    wireChannels(form);
    $('#rp-send').onclick = () => sendReportNow('');
    $('#rp-send-test').onclick = () => sendReportNow(form.test_to.value.trim() || null);
    $('#rp-delete').disabled = !d.id;
    renderLists();
  }
  function readForm() {
    const f = $('#rp-editor');
    const all = (n) => [...f.querySelectorAll(`[name="${n}"]:checked`)].map((x) => x.value);
    const d = RP.current;
    const tzmode = f.tzmode.value;
    const timezone = tzmode === 'settings' ? 'settings' : tzmode === 'utc' ? 'utc' : 'zone:' + f.zone.value.trim();
    return {
      id: d.id || undefined,
      name: f.name.value.trim(),
      scope: f.querySelector('[name=scopeall]:checked').value === 'all' ? { all: true, inputs: [], sets: [] } : { all: false, inputs: all('inputs'), sets: all('sets') },
      range: { preset: f.preset.value, from: f.preset.value === 'custom' ? f.from.value : null, to: f.preset.value === 'custom' ? f.to.value : null },
      timezone,
      sections: ['summary', ...all('sections')],
      options: {
        availability_method: Number(f.availability_method.value),
        outage_min_s: Number(f.outage_min_s.value),
        merge_gap_s: Number(f.merge_gap_s.value),
        sla_target_pct: Number(f.sla_target_pct.value),
        top_n: Number(f.top_n.value),
        unknown_as: f.unknown_as.value,
        maintenance: f.maintenance.value,
      },
      formats: d.formats || ['pdf', 'xlsx'],
      notes: f.notes.value,
      schedule: {
        enabled: f.sch_enabled.checked,
        freq: f.freq.value,
        at: f.at.value || '07:00',
        weekday: Number(f.weekday.value),
        monthday: Number(f.monthday.value),
        destinations: all('dest'),
        attach: all('attach'),
        subject: f.subject.value,
      },
    };
  }

  /* ------------------------------------------------------------ actions */
  async function guard(label, work) {
    if (RP.busy) return;
    RP.busy = true;
    setError('');
    $('#rp-progress').textContent = label;
    $$('#reports .report-actions button').forEach((b) => (b.disabled = true));
    try {
      await work();
    } catch (err) {
      setError(err.message);
      $('#rp-progress').textContent = '';
    } finally {
      RP.busy = false;
      $$('#reports .report-actions button').forEach((b) => (b.disabled = false));
      $('#rp-delete').disabled = !RP.current?.id;
    }
  }
  // "Chosen channels" with nothing ticked would report every channel: stop and say so.
  function channelsChosen() {
    const problem = scopeProblem(readForm().scope);
    if (problem) setError(problem);
    return !problem;
  }
  async function saveReport() {
    if (!channelsChosen()) return;
    await guard('Saving…', async () => {
      const def = readForm();
      const saved = await api('/api/reports/definitions', JSON_POST({ definition: def, revision: RP.current.revision }));
      RP.defs = (await api('/api/reports/definitions')).definitions;
      edit(saved);
      $('#rp-progress').textContent = '';
      toast(`Report “${saved.name}” saved`);
    });
  }
  async function deleteReport() {
    const d = RP.current;
    if (!d?.id || !confirm(`Delete the report “${d.name}”? Its past runs stay in the run log.`)) return;
    await guard('Deleting…', async () => {
      await api('/api/reports/definitions/' + encodeURIComponent(d.id), { method: 'DELETE' });
      RP.defs = (await api('/api/reports/definitions')).definitions;
      edit(newDefinition());
      $('#rp-progress').textContent = '';
    });
  }
  async function pollRun(id, label) {
    for (let i = 0; i < 900; i++) {
      const run = await api('/api/reports/runs/' + id);
      if (run.status === 'done' || run.status === 'failed') return run;
      $('#rp-progress').textContent = `${label} (${run.status}, ${i} s)`;
      await new Promise((ok) => setTimeout(ok, 1000));
    }
    throw new Error('the report is still running; see Recent runs');
  }
  async function runReport() {
    if (!channelsChosen()) return;
    await guard('Running the report…', async () => {
      const started = performance.now();
      const res = await api('/api/reports/run', JSON_POST({ definition: readForm() }));
      let run = res;
      if (!res.report) {
        await pollRun(res.run_id, 'Running the report');
        run = await api(`/api/reports/runs/${res.run_id}?report=1`);
        if (run.status === 'failed') throw new Error(run.error || 'the report failed');
      }
      RP.runId = res.run_id;
      render(run.report, run.view);
      $('#rp-progress').textContent = `Done in ${((performance.now() - started) / 1000).toFixed(1)} s`;
      loadRuns();
    });
  }
  async function exportReport(fmt) {
    if (!channelsChosen()) return;
    if (fmt === 'pdf' && RP.caps && !RP.caps.pdf) {
      toast('PDF is not installed on the server: use Save as PDF in the print dialog');
      return printReport();
    }
    await guard(`Preparing ${FORMAT_LABEL[fmt]}…`, async () => {
      const { run_id } = await api('/api/reports/export', JSON_POST({ definition: readForm(), format: fmt }));
      const run = await pollRun(run_id, `Preparing ${FORMAT_LABEL[fmt]}`);
      if (run.status === 'failed') throw new Error(run.error || 'export failed');
      const file = (run.files || []).find((f) => f.format === fmt);
      if (!file) throw new Error((run.unavailable || {})[fmt] || `no ${fmt} file was produced`);
      const a = document.createElement('a');
      a.href = `/api/reports/runs/${run_id}/file?format=${fmt}`;
      a.download = file.filename;
      document.body.appendChild(a);
      a.click();
      a.remove();
      $('#rp-progress').textContent = `${file.filename} (${(file.size / 1024).toFixed(0)} KiB)`;
      loadRuns();
    });
  }
  async function printReport() {
    if (!channelsChosen()) return;
    if (!RP.report) await runReport();
    if (RP.report) window.print();
  }
  async function sendReportNow(to) {
    const d = RP.current;
    if (!d?.id) return toast('Save the report first');
    if (to === null) return toast('Type the test address first');
    if (!channelsChosen()) return;
    await guard(to ? `Sending a test to ${to}…` : 'Sending…', async () => {
      const res = await api(`/api/reports/definitions/${encodeURIComponent(d.id)}/send`, JSON_POST(to ? { to } : {}));
      const failed = res.delivery.filter((x) => !x.ok);
      $('#rp-progress').textContent = '';
      loadRuns();
      if (!res.delivery.length) throw new Error('no destination');
      if (failed.length) throw new Error('Not sent: ' + failed.map((x) => x.error).join('; '));
      toast(to ? `Test report sent to ${to}` : `Report sent to ${res.delivery.length} destination(s)`);
    });
  }
  function runLine() {
    const o = RP.opened;
    if (o) $('#rp-progress').textContent = `Run of ${fmtShown(o.created)} (${o.trigger}) · report times in ${o.zone}`;
  }
  async function openRun(id) {
    await guard('Opening the run…', async () => {
      const run = await api(`/api/reports/runs/${encodeURIComponent(id)}?report=1`);
      if (!run.report) throw new Error('this run has no stored report');
      RP.runId = id;
      render(run.report, run.view);
      RP.opened = { created: run.created, trigger: run.trigger, zone: run.report.meta.period.zone };
      runLine();
      renderRuns();
    });
  }

  /* ------------------------------------------------------------ sets and maintenance */
  function editSet(set) {
    RP.editingSet = set;
    const box = $('#rp-set-editor');
    box.classList.remove('hidden');
    box.innerHTML = `<form autocomplete="off">
      <label>Set name<input name="name" maxlength="60" value="${e(set.name)}" required /></label>
      ${inputPicker('set_inputs', set.inputs || [])}
      <div class="report-inline"><button type="button" class="primary" data-act="save">Save set</button>
      ${set.id ? '<button type="button" class="danger-text" data-act="delete">Delete</button>' : ''}<button type="button" data-act="cancel">Cancel</button></div></form>`;
    wirePickers('#rp-set-editor');
    const form = box.querySelector('form');
    box.querySelector('[data-act=cancel]').onclick = () => box.classList.add('hidden');
    box.querySelector('[data-act=save]').onclick = async () => {
      try {
        await api('/api/reports/sets', JSON_POST({ set: { id: set.id || undefined, name: form.name.value, inputs: [...form.querySelectorAll('[name=set_inputs]:checked')].map((x) => x.value) }, revision: set.revision }));
        RP.sets = (await api('/api/reports/sets')).sets;
        box.classList.add('hidden');
        renderLists();
        if (RP.current) edit({ ...readForm(), id: RP.current.id, revision: RP.current.revision });
      } catch (err) {
        setError(err.message);
      }
    };
    const del = box.querySelector('[data-act=delete]');
    if (del)
      del.onclick = async () => {
        if (!confirm(`Delete the channel set “${set.name}”?`)) return;
        await api('/api/reports/sets/' + encodeURIComponent(set.id), { method: 'DELETE' }).catch((err) => setError(err.message));
        RP.sets = (await api('/api/reports/sets')).sets;
        box.classList.add('hidden');
        renderLists();
      };
  }
  function editWindow(w) {
    RP.editingWindow = w;
    const box = $('#rp-win-editor');
    box.classList.remove('hidden');
    const zone = w.zone && w.zone !== 'settings' ? w.zone : settingsZone();
    box.innerHTML = `<form autocomplete="off">
      <label>Name<input name="name" maxlength="60" value="${e(w.name)}" placeholder="Encoder upgrade" required /></label>
      <label>Repeats<select name="recurrence"><option value="none"${w.recurrence !== 'weekly' ? ' selected' : ''}>Once</option><option value="weekly"${w.recurrence === 'weekly' ? ' selected' : ''}>Every week</option></select></label>
      <div class="report-once"><label>Start (${e(zone)})<input type="datetime-local" name="start" value="${e(toLocalInput(w.start, zone))}" /></label>
      <label>End<input type="datetime-local" name="end" value="${e(toLocalInput(w.end, zone))}" /></label></div>
      <div class="report-week"><label>Weekday<select name="weekday">${WEEKDAYS.map((d, i) => `<option value="${i + 1}"${(w.weekday || 7) === i + 1 ? ' selected' : ''}>${d}</option>`).join('')}</select></label>
      <label>Starts at (${e(zone)})<input type="time" name="at" value="${e(w.at || '02:00')}" /></label>
      <label>Duration (minutes)<input type="number" name="minutes" min="1" max="10080" value="${Math.round((w.duration_s || 3600) / 60)}" /></label></div>
      <label class="report-check"><input type="checkbox" name="all"${w.scope?.all ? ' checked' : ''} /> All channels</label>
      <div class="report-win-scope">${RP.sets.map((s) => check('win_sets', s.id, (w.scope?.sets || []).includes(s.id), 'Set: ' + s.name)).join('')}${inputPicker('win_inputs', w.scope?.inputs || [])}</div>
      <div class="report-inline"><button type="button" class="primary" data-act="save">Save window</button>
      ${w.id ? '<button type="button" class="danger-text" data-act="delete">Delete</button>' : ''}<button type="button" data-act="cancel">Cancel</button></div></form>`;
    wirePickers('#rp-win-editor');
    const form = box.querySelector('form');
    const sync = () => {
      box.querySelector('.report-once').classList.toggle('hidden', form.recurrence.value === 'weekly');
      box.querySelector('.report-week').classList.toggle('hidden', form.recurrence.value !== 'weekly');
      box.querySelector('.report-win-scope').classList.toggle('hidden', form.all.checked);
    };
    form.onchange = sync;
    sync();
    box.querySelector('[data-act=cancel]').onclick = () => box.classList.add('hidden');
    box.querySelector('[data-act=save]').onclick = async () => {
      const pick = (n) => [...form.querySelectorAll(`[name=${n}]:checked`)].map((x) => x.value);
      const body = {
        id: w.id || undefined,
        name: form.name.value,
        zone: w.zone || 'settings',
        recurrence: form.recurrence.value,
        scope: { all: form.all.checked, inputs: pick('win_inputs'), sets: pick('win_sets') },
        start: form.start.value,
        end: form.end.value,
        weekday: Number(form.weekday.value),
        at: form.at.value,
        duration_s: Number(form.minutes.value) * 60,
      };
      try {
        await api('/api/reports/maintenance', JSON_POST({ window: body, revision: w.revision }));
        RP.windows = (await api('/api/reports/maintenance')).maintenance;
        box.classList.add('hidden');
        renderLists();
      } catch (err) {
        setError(err.message);
      }
    };
    const del = box.querySelector('[data-act=delete]');
    if (del)
      del.onclick = async () => {
        if (!confirm(`Delete the maintenance window “${w.name}”? Reports will count that time normally again.`)) return;
        await api('/api/reports/maintenance/' + encodeURIComponent(w.id), { method: 'DELETE' }).catch((err) => setError(err.message));
        RP.windows = (await api('/api/reports/maintenance')).maintenance;
        box.classList.add('hidden');
        renderLists();
      };
  }

  /* ------------------------------------------------------------ rendered report */
  function tableHtml(t, zone, key) {
    const sort = RP.sort[key];
    let rows = t.rows.map((r) => r.map((v, i) => fmtCell(v, t.columns[i], zone)));
    if (sort) {
      const i = sort.col;
      rows = [...rows].sort((a, b) => {
        const x = a[i].sort,
          y = b[i].sort;
        if (x == null) return 1;
        if (y == null) return -1;
        return (x < y ? -1 : x > y ? 1 : 0) * sort.dir;
      });
    }
    const max = 500;
    const head = t.columns
      .map((c, i) => `<th scope="col" class="${numeric(c) ? 'num' : ''}"><button type="button" class="report-sort" data-table="${e(key)}" data-col="${i}" aria-label="Sort by ${e(c.label)}">${e(c.label)}${sort && sort.col === i ? (sort.dir > 0 ? ' ▲' : ' ▼') : ''}</button></th>`)
      .join('');
    const body = rows.length
      ? rows
          .slice(0, max)
          .map((r) => `<tr>${r.map((c, i) => `<td class="${numeric(t.columns[i]) ? 'num' : ''}${c.status ? ' report-st-' + c.status : ''}">${e(c.text)}</td>`).join('')}</tr>`)
          .join('')
      : `<tr><td colspan="${t.columns.length}" class="report-empty">No data for this period.</td></tr>`;
    const more = rows.length > max ? `<p class="report-hint">Showing ${max} of ${rows.length} rows; CSV and XLSX contain all rows.</p>` : '';
    return `<div class="table-wrap report-table"><table>${t.title ? `<caption>${e(t.title)}</caption>` : ''}<thead><tr>${head}</tr></thead><tbody>${body}</tbody></table></div>${t.note ? `<p class="report-hint">${e(t.note)}</p>` : ''}${more}`;
  }
  function statusOf(v, target) {
    if (v == null) return 'unknown';
    return v >= target ? 'ok' : v >= target - 0.5 ? 'warn' : 'bad';
  }
  function availabilityChart(report) {
    const target = report.meta.options.sla_target_pct;
    const rows = report.inputs.filter((i) => i.availability_pct != null).sort((a, b) => a.availability_pct - b.availability_pct).slice(0, 40);
    if (!rows.length) return '';
    const low = Math.min(...rows.map((i) => i.availability_pct));
    const floor = low < 90 ? 0 : Math.max(0, Math.floor(low) - (low % 1 < 0.2 ? 1 : 0));
    return `<figure class="report-figure"><figcaption>Availability per channel, worst first${floor ? ` (axis starts at ${floor} %)` : ''}</figcaption>
      <div class="report-bars" role="img" aria-label="Availability per channel">${rows
        .map((i) => {
          const w = Math.max(0.5, ((i.availability_pct - floor) / (100 - floor)) * 100);
          return `<div class="report-bar-row"><span class="report-bar-name" title="${e(i.name)}">${e(i.name)}</span><span class="report-bar-track"><i class="report-bar report-fill-${statusOf(i.availability_pct, target)}" style="width:${w.toFixed(2)}%"></i></span><span class="report-bar-value">${i.availability_pct.toFixed(3)} %</span></div>`;
        })
        .join('')}</div></figure>`;
  }
  function timelineChart(report) {
    const tl = report.timeline;
    const lanes = tl.lanes.filter(([, segs]) => segs.length).slice(0, 40);
    if (!lanes.length) return '';
    const span = tl.to - tl.from;
    const zone = report.meta.period.zone;
    const ticks = [0, 0.25, 0.5, 0.75, 1].map((f) => `<span style="left:${f * 100}%">${e(fmtDate(tl.from + f * span, zone, false).slice(5))}</span>`).join('');
    const label = { down: 'Outage', unknown: 'Unknown (monitor not running)', maint: 'Maintenance' };
    return `<figure class="report-figure"><figcaption>Outages and unknown time</figcaption>
      <div class="report-timeline" role="img" aria-label="Outage timeline">${lanes
        .map(
          ([name, segs]) => `<div class="report-lane"><span class="report-bar-name" title="${e(name)}">${e(name)}</span><span class="report-lane-track">${segs
            .map(([a, b, st]) => {
              const left = ((Math.max(a, tl.from) - tl.from) / span) * 100;
              const width = ((Math.min(b, tl.to) - Math.max(a, tl.from)) / span) * 100;
              return `<i class="report-seg report-seg-${st}" style="left:${left.toFixed(3)}%;width:max(2px,${width.toFixed(3)}%)" title="${e(label[st] || st)}: ${e(fmtDate(a, zone))} – ${e(fmtDate(b, zone))} (${fmtDuration(b - a)})"></i>`;
            })
            .join('')}</span></div>`,
        )
        .join('')}<div class="report-lane report-axis"><span class="report-bar-name"></span><span class="report-lane-track">${ticks}</span></div></div>
      <div class="legend report-legend"><span><i class="report-seg-down"></i>Outage</span><span><i class="report-seg-unknown"></i>Unknown</span><span><i class="report-seg-maint"></i>Maintenance</span></div></figure>`;
  }
  function dailyChart(report) {
    const days = report.daily || [];
    if (days.length < 2 || days.length > 62) return '';
    const vals = days.map((d) => d.availability_pct).filter((v) => v != null);
    if (!vals.length) return '';
    const low = Math.min(...vals);
    const floor = low < 90 ? 0 : Math.floor(low);
    const target = report.meta.options.sla_target_pct;
    return `<figure class="report-figure"><figcaption>Availability per day, all channels in the report${floor ? ` (axis starts at ${floor} %)` : ''}</figcaption>
      <div class="report-days" role="img" aria-label="Availability per day">${days
        .map((d) => {
          const v = d.availability_pct;
          const h = v == null ? 0 : Math.max(1, ((v - floor) / (100 - floor)) * 100);
          return `<div class="report-day" title="${e(d.day)}: ${v == null ? 'no data' : v.toFixed(3) + ' %'}"><span class="report-day-track"><i class="report-fill-${statusOf(v, target)}" style="height:${h.toFixed(1)}%"></i></span><small>${e(d.day.slice(5))}</small></div>`;
        })
        .join('')}</div></figure>`;
  }
  function render(report, view) {
    RP.report = report;
    RP.view = view;
    RP.sort = {};
    draw();
  }
  function draw() {
    const report = RP.report,
      view = RP.view;
    if (!report) return;
    const m = report.meta;
    const zone = m.period.zone;
    const charts = { availability: availabilityChart(report), outages: timelineChart(report), daily: dailyChart(report) };
    const out = $('#rp-out');
    out.innerHTML = `
      <div class="report-title">
        <p class="eyebrow">LIVE-STREAM HEALTH REPORT</p>
        <h2>${e(m.name)}</h2>
        <p class="report-for">${e(scopeLine(m.scope, RP.inputs, RP.sets))}</p>
        <p>${e(fmtDate(m.period.from, zone, false))} to ${e(fmtDate(m.period.to, zone, false))} · ${e(zone)} (UTC${e(m.period.offsets.join(', UTC'))}) · ${e(m.period.hours)} h · generated ${e(fmtDate(m.generated, zone))}${m.instance ? ' by ' + e(m.instance) : ''}</p>
        ${m.notes ? `<p class="report-notes-text">${e(m.notes)}</p>` : ''}
      </div>
      <div class="fleet-summary report-tiles">${view.tiles
        .map((t) => `<div class="fleet-stat${t.status ? ' report-tile-' + t.status : ''}"><span>${e(t.label)}</span><strong>${e(t.value)}</strong><small>${e([{ ok: 'OK', warn: 'Warning', bad: 'Fail', unknown: 'Unknown' }[t.status], t.note].filter(Boolean).join(' · '))}</small></div>`)
        .join('')}</div>
      ${m.data_notes.length ? `<aside class="report-notes" role="note"><strong>Notes</strong><ul>${m.data_notes.map((n) => `<li>${e(n)}</li>`).join('')}</ul></aside>` : ''}
      ${view.sections
        .map(
          (s) => `<section class="report-section" id="rp-sec-${e(s.id)}"><h2>${e(s.title)}</h2>${charts[s.id] || ''}${s.tables
            .filter((t) => t.name !== 'Daily by input')
            .map((t, i) => tableHtml(t, zone, s.id + i))
            .join('')}</section>`,
        )
        .join('')}
      <details class="report-section report-defs"><summary>Summary figures and definitions</summary>
        ${view.summary.map((t, i) => tableHtml(t, zone, 'summary' + i)).join('')}
        ${view.definitions.map((t, i) => tableHtml(t, zone, 'defs' + i)).join('')}
      </details>`;
    $$('#rp-out .report-sort').forEach(
      (b) =>
        (b.onclick = () => {
          const key = b.dataset.table,
            col = Number(b.dataset.col);
          const cur = RP.sort[key];
          RP.sort[key] = { col, dir: cur && cur.col === col ? -cur.dir : 1 };
          draw();
        }),
    );
  }

  /* ------------------------------------------------------------ entry */
  async function refreshAll() {
    setError('');
    try {
      await loadAll();
      status();
      if (!RP.current) edit(RP.defs[0] || newDefinition());
      else edit(RP.defs.find((d) => d.id === RP.current.id) || RP.current);
      return true;
    } catch (err) {
      setError(err.message);
      return false;
    }
  }
  async function channelReport(ids) {
    const def = reportFor(ids, RP.inputs, newDefinition());
    if (!def) return setError('Reports does not know this channel.');
    edit(def);
    await runReport();
  }
  async function show() {
    const link = parseLink(location.hash);
    // Used once: opening the tab again must not run it again, and the same button must work a second time.
    if (link?.ids) history.replaceState(null, '', '#reports');
    if (!RP.built) build();
    const loaded = await refreshAll();
    if (link?.ids && loaded) await channelReport(link.ids);
    else if (link?.run && link.run !== RP.runId) openRun(link.run);
  }
  window.siViews = window.siViews || {};
  window.siViews.reports = {
    show,
    pure: { parseLink, scopeProblem, channelOrder, scopeLine, reportFor, chosenText },
    retime() {
      if (!RP.built) return;
      renderRuns();
      if (/^Run of /.test($('#rp-progress')?.textContent || '')) runLine();
    },
  };
  if ($('#reports').classList.contains('active')) show(); // the page was opened on #reports before this script loaded
})();
