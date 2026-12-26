// What a channel shows and sounds like (2.4.0): the saved "expected content" and the black, frozen and silent checks.
// Both are kept by /api/channel-settings/{id} (keys `expected` and `content`). The status item brings `service_info` and, only where the
// server can check picture and sound, `content`; without it no check switch is offered. Loaded after care.js, before app.js.
(function (root) {
  'use strict';
  const CHECKS = [
    ['black', 'black_s', 'Black picture'],
    ['frozen', 'frozen_s', 'Frozen picture'],
    ['silent', 'silent_s', 'No sound'],
  ];
  const SINCE = { black: 'Black picture', frozen: 'Frozen picture', silent: 'No sound heard' };
  const DAYS = ['Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat', 'Sun'];
  const DEFAULT_S = 10,
    MIN_S = 5,
    MAX_S = 3600,
    MAX_QUIET = 4;
  const CODECS = { h264: 'H.264', avc: 'H.264', hevc: 'HEVC', h265: 'HEVC', mpeg2video: 'MPEG-2', aac: 'AAC', ac3: 'AC-3', eac3: 'E-AC-3', mp2: 'MPEG audio', mp3: 'MP3' };
  let app = { fmtTime: (t) => String(t), toast() {}, changed() {}, streams: () => [] };
  const esc = (v) => root.siStatus.esc(v);
  const care = () => root.siCare;

  /* ---- expected content ---- */
  const list = (v) => (Array.isArray(v) ? v : []);
  const programsOf = (info) => list(info?.programs).filter((p) => list(p.video).length || list(p.audio).length);
  const present = (v) => (Array.isArray(v) ? v.length > 0 : !!v);
  const codec = (c) => CODECS[String(c || '').toLowerCase()] || String(c || 'unknown format');
  function language(code) {
    if (!code || code === 'und') return '';
    try {
      return new Intl.DisplayNames(['en'], { type: 'language' }).of(code) || code;
    } catch {
      return code;
    }
  }
  const picture = (v) => `${codec(v.codec)}${v.width && v.height ? ` ${v.width}×${v.height}` : ''}`;
  const sound = (a) => `${language(a.language) || 'no language'} (${codec(a.codec)})`;
  function summary(program) {
    return [
      list(program.video).length ? `Picture: ${list(program.video).map(picture).join(', ')}` : 'No picture',
      list(program.audio).length ? `Sound: ${list(program.audio).map(sound).join(', ')}` : 'No sound track',
      present(program.captions) ? 'Captions' : '',
      present(program.scte35) ? 'Ad markers (SCTE-35)' : '',
    ]
      .filter(Boolean)
      .join(' · ');
  }
  const programLines = (programs) =>
    `<ul class="content-list">${programs.map((p) => `<li>${programs.length > 1 ? `<b>Program ${esc(p.number)}:</b> ` : ''}${esc(summary(p))}</li>`).join('')}</ul>`;

  // An unknown format is not compared (the same rule as the server's compare()).
  const sameCodec = (a, b) => !a.codec || !b.codec || codec(a.codec).toLowerCase() === codec(b.codec).toLowerCase();
  // Sound tracks are matched by language first, not by PID: a renumbered stream is the same content.
  function compareSound(want, have) {
    const gone = [...want],
      left = [...have],
      out = [];
    const pair = (test, text) => {
      for (const a of [...gone]) {
        const b = left.find((x) => test(a, x));
        if (!b) continue;
        gone.splice(gone.indexOf(a), 1);
        left.splice(left.indexOf(b), 1);
        if (text) out.push(text(a, b));
      }
    };
    const spoken = (a, b) => (a.language || '') === (b.language || '');
    pair((a, b) => spoken(a, b) && sameCodec(a, b));
    pair(spoken, (a, b) => `Sound in ${language(a.language) || 'no language'} changed from ${codec(a.codec)} to ${codec(b.codec)}`);
    pair(
      (a, b) => a.pid != null && a.pid === b.pid && sameCodec(a, b),
      (a, b) => `Sound language changed from ${language(a.language) || 'none'} to ${language(b.language) || 'none'}`,
    );
    return [...out, ...gone.map((a) => `Sound track gone: ${sound(a)}`), ...left.map((a) => `New sound track: ${sound(a)}`)];
  }
  function compareProgram(want, have) {
    const out = [],
      w = list(want.video),
      h = list(have.video);
    for (let i = 0; i < Math.max(w.length, h.length); i += 1) {
      if (!h[i]) out.push(`Picture gone: ${picture(w[i])}`);
      else if (!w[i]) out.push(`New picture: ${picture(h[i])}`);
      else {
        if (!sameCodec(w[i], h[i])) out.push(`Picture format changed from ${codec(w[i].codec)} to ${codec(h[i].codec)}`);
        if (w[i].width && h[i].width && (w[i].width !== h[i].width || w[i].height !== h[i].height))
          out.push(`Picture size changed from ${w[i].width}×${w[i].height} to ${h[i].width}×${h[i].height}`);
      }
    }
    out.push(...compareSound(list(want.audio), list(have.audio)));
    for (const [key, name] of [['captions', 'Captions'], ['scte35', 'Ad markers (SCTE-35)']])
      if (want[key] != null && have[key] != null && present(want[key]) !== present(have[key])) out.push(`${name} ${present(want[key]) ? 'gone' : 'now present'}`);
    return out;
  }
  // Plain-word differences between the saved state and what is on the channel now.
  function differences(expected, info) {
    const want = programsOf(expected),
      have = programsOf(info);
    if (want.length === 1 && have.length === 1) return compareProgram(want[0], have[0]);
    const out = [];
    for (const w of want) {
      const h = have.find((p) => p.number === w.number);
      if (!h) out.push(`Program ${w.number} is gone`);
      else out.push(...compareProgram(w, h).map((t) => `Program ${w.number}: ${t}`));
    }
    for (const h of have) if (!want.some((w) => w.number === h.number)) out.push(`New program ${h.number}`);
    return out;
  }
  const snapshot = (info, now) => ({ v: 1, saved_at: Math.floor(now), programs: info.programs });

  function expectedHtml(s, expected) {
    if (!s.service_info && !expected) return '';
    const live = s.status === 'running' && s.channel?.state !== 'down' && programsOf(s.service_info).length > 0;
    const save = (label, cls = '') => `<button type="button"${cls} data-content-action="accept">${label}</button>`,
      stop = '<button type="button" data-content-action="forget">Stop comparing</button>';
    let body;
    if (!expected)
      body = live
        ? `<p>Nothing saved yet. Save what is on the channel now to be told when it changes.</p>${programLines(programsOf(s.service_info))}<div class="content-actions">${save('Save as expected')}</div>`
        : '<p class="muted-text">Nothing saved yet. It can be saved once the picture and sound of this channel are known.</p>';
    else {
      const saved = expected.saved_at ? ` (saved ${esc(app.fmtTime(expected.saved_at))})` : '',
        readable = programsOf(expected).length > 0,
        diff = live && readable ? differences(expected, s.service_info) : [];
      const wanted = readable ? `<p class="muted-text">Expected${saved}:</p>${programLines(programsOf(expected))}` : '';
      if (!live) body = `<p>Cannot compare now: the picture and sound of this channel are not known.</p>${wanted}<div class="content-actions">${stop}</div>`;
      else if (!readable) body = `<p>The saved state cannot be shown here.</p><div class="content-actions">${save('Save what is there now')}${stop}</div>`;
      else if (diff.length)
        body = `<p class="content-diff"><b><i aria-hidden="true">▲</i> Different from expected:</b></p><ul class="content-list">${diff.map((t) => `<li>${esc(t)}</li>`).join('')}</ul>${wanted}<div class="content-actions">${save('Accept what is there now', ' class="primary"')}${stop}</div>`;
      else body = `<p><i aria-hidden="true">✓</i> The same as expected.</p>${wanted}<div class="content-actions">${stop}</div>`;
    }
    return `<h3>Expected picture and sound</h3>${body}`;
  }

  /* ---- black, frozen and silent checks ---- */
  const form = (content) => ({
    enabled: !!content?.enabled,
    black_s: content?.black_s ?? DEFAULT_S,
    frozen_s: content?.frozen_s ?? DEFAULT_S,
    silent_s: content?.silent_s ?? DEFAULT_S,
    quiet: list(content?.quiet),
  });
  function quietText(q) {
    const names = CHECKS.filter(([k]) => list(q.checks).includes(k)).map((c) => c[2].toLowerCase()),
      days = list(q.days).length === 7 ? 'every day' : list(q.days).map((d) => DAYS[d - 1]).join(', ');
    return `${names.join(', ')}: ${days}, ${q.from} to ${q.to}`;
  }
  function stateLine(c) {
    if (c.state === 'fault') {
      const found = CHECKS.map(([k]) => (c[k + '_since'] ? `${SINCE[k]} since ${app.fmtTime(c[k + '_since'])}` : '')).filter(Boolean);
      return `<p class="content-diff"><b><i aria-hidden="true">▲</i> ${esc(found.join(' · ') || c.reason || 'A fault was found')}</b></p>`;
    }
    if (c.state === 'unavailable') return `<p><i aria-hidden="true">–</i> <b>Content not checked:</b> ${esc(c.reason || 'no reason was given')}</p>`;
    if (c.state === 'ok') return '<p><i aria-hidden="true">✓</i> Checked: no fault found.</p>';
    return '<p>Not checked.</p>';
  }
  // cpu_percent is the share of one processor core.
  function costText(c, others = []) {
    const pct = (v) => (v < 1 ? 'less than 1%' : `about ${Math.round(v)}%`);
    if (c.state !== 'off' && typeof c.cpu_percent === 'number') return `Checking this channel uses ${pct(c.cpu_percent)} of one processor core of the server.`;
    const used = others.filter((o) => o && o.state !== 'off' && typeof o.cpu_percent === 'number').map((o) => o.cpu_percent);
    const base = 'Checking costs processor time on the server for every channel it is on.';
    return used.length
      ? `${base} The channels checked now use ${pct(used.reduce((a, b) => a + b, 0) / used.length)} of one processor core each, on average.`
      : `${base} How much is shown here once it is on.`;
  }
  function checksHtml(s, content, others) {
    if (!s.content) return '';
    const f = form(content),
      on = CHECKS.filter(([, key]) => f.enabled && f[key] > 0).map(([, key, name]) => `${name.toLowerCase()} after ${f[key]} s`);
    return `<h3>Black, frozen and silent checks</h3>${f.enabled ? stateLine(s.content) : '<p>Off for this channel.</p>'}
${on.length ? `<p>Reports ${esc(on.join(', '))}.</p>` : ''}${f.enabled && f.quiet.length ? `<p class="muted-text">Not reported at these times:</p><ul class="content-list">${f.quiet.map((q) => `<li>${esc(quietText(q))}</li>`).join('')}</ul>` : ''}
<p class="muted-text">${esc(costText(f.enabled ? s.content : { state: 'off' }, others))}</p>
<div class="content-actions"><button type="button" data-content-action="checks">${f.enabled ? 'Change checks…' : 'Set up checks…'}</button></div>`;
  }
  // The object to save as `content`; a string says what is wrong.
  function contentBody(v) {
    const out = { v: 1, enabled: !!v.enabled };
    for (const [k, key, name] of CHECKS) {
      const n = Number(v[key]);
      if (v.on[k] && !(Number.isInteger(n) && n >= MIN_S && n <= MAX_S)) {
        if (v.enabled) return `${name}: enter ${MIN_S} to ${MAX_S} seconds.`;
        out[key] = DEFAULT_S;
      } else out[key] = v.on[k] ? n : 0; // 0: this check is off
    }
    if (v.enabled && !CHECKS.some(([, key]) => out[key])) return 'Choose at least one check.';
    out.quiet = [];
    for (const q of v.quiet) {
      if (!q.checks.length) return 'Quiet time: choose what is not reported.';
      if (!q.days.length) return 'Quiet time: choose at least one day.';
      if (!q.from || !q.to || q.from === q.to) return 'Quiet time: enter two different times.';
      out.quiet.push({ checks: q.checks, days: q.days, from: q.from, to: q.to });
    }
    return out;
  }

  /* ---- loading and saving ---- */
  // {revision, settings}; {missing: true} from a server without channel settings; {message} when it could not be read.
  async function load(id, fetcher) {
    const r = await care().request('GET', '/api/channel-settings/' + encodeURIComponent(id), undefined, fetcher);
    if (r.ok && r.data.settings) return { revision: r.data.revision, settings: r.data.settings };
    if ([404, 405, 501].includes(r.status) && r.data?.error !== 'unknown input') return { missing: true };
    return { message: care().problem(r, 'The saved settings could not be read') };
  }
  // Save one key. A conflict is retried once when the other change did not touch this key.
  async function save(id, key, value, known, fetcher, retry = true) {
    const r = await care().request('PUT', '/api/channel-settings/' + encodeURIComponent(id), { revision: known.revision, settings: { [key]: value } }, fetcher);
    if (r.ok && r.data.settings) return { saved: true, known: { revision: r.data.revision, settings: r.data.settings } };
    if (r.status === 409 && r.data?.settings) {
      const theirs = { revision: r.data.revision, settings: r.data.settings };
      if (retry && JSON.stringify(theirs.settings[key] ?? null) === JSON.stringify(known.settings[key] ?? null)) return save(id, key, value, theirs, fetcher, false);
      return { saved: false, known: theirs, message: 'Someone else changed this. Their version is shown now: check it and try again.' };
    }
    return { saved: false, known, message: care().problem(r, 'Could not save') };
  }

  /* ---- the dialog of the checks ---- */
  const box = (name, value, label, checked, aria = '') =>
    `<label class="check"><input type="checkbox" name="${name}" value="${value}"${checked ? ' checked' : ''}${aria}> ${label}</label>`;
  function quietRow(q, i) {
    return `<fieldset class="content-quiet"><legend>Quiet time ${i + 1}</legend>
<div class="content-boxes">${CHECKS.map(([k, , name]) => box('q-check', k, name, q.checks.includes(k))).join('')}</div>
<div class="content-boxes">${DAYS.map((d, n) => box('q-day', n + 1, d, q.days.includes(n + 1))).join('')}</div>
<div class="field-row"><label>From<input type="time" name="q-from" value="${esc(q.from)}"></label><label>To<input type="time" name="q-to" value="${esc(q.to)}"></label></div>
<button type="button" data-quiet-remove>Remove quiet time ${i + 1}</button></fieldset>`;
  }
  function formHtml(content, cost, zone) {
    const f = form(content);
    return `<form id="content-form" autocomplete="off" novalidate><p>A channel with a fault is shown as Degraded and a message is sent. Availability figures do not change.</p>
${box('enabled', '1', 'Check picture and sound on this channel', f.enabled)}
${CHECKS.map(
  ([k, key, name]) =>
    `<div class="content-check">${box('on-' + k, '1', name, f[key] > 0)}<label>after <input type="number" name="${key}" min="${MIN_S}" max="${MAX_S}" value="${f[key] || DEFAULT_S}" aria-label="${name}: seconds"> seconds</label></div>`,
).join('')}
<h3>Quiet times</h3><p class="muted-text">For channels that are meant to be still or silent at certain hours. Times are ${esc(zone)}; an end before the start runs past midnight.</p>
<div id="content-quiets">${f.quiet.map(quietRow).join('')}</div>
<button type="button" data-quiet-add>Add a quiet time</button>
<p class="muted-text">${esc(cost)}</p>
<p class="nt-bad" role="alert"></p>
<div class="dialog-actions"><button type="button" data-care-close>Cancel</button><button class="primary">Save checks</button></div></form>`;
  }
  const readForm = (el) => ({
    enabled: el.elements.enabled.checked,
    on: Object.fromEntries(CHECKS.map(([k]) => [k, el.elements['on-' + k].checked])),
    ...Object.fromEntries(CHECKS.map(([, key]) => [key, el.elements[key].value])),
    quiet: [...el.querySelectorAll('.content-quiet')].map((f) => ({
      checks: [...f.querySelectorAll('[name=q-check]:checked')].map((x) => x.value),
      days: [...f.querySelectorAll('[name=q-day]:checked')].map((x) => Number(x.value)),
      from: f.querySelector('[name=q-from]').value,
      to: f.querySelector('[name=q-to]').value,
    })),
  });
  const others = (s) => app.streams().filter((x) => x.id !== s.id).map((x) => x.content);
  async function openChecks(s, known, done) {
    const session = care().open(`Picture and sound checks · ${s.name}`, '<p class="muted-text">Loading…</p>');
    const [fresh, caps] = await Promise.all([load(s.id), care().request('GET', '/api/reports/capabilities')]);
    if (!care().current(session)) return;
    const body = root.document.getElementById('care-body');
    if (!fresh.settings) return (body.innerHTML = `<p class="nt-bad">${esc(fresh.message || 'This server cannot store these settings.')}</p>`);
    known = fresh;
    const zone = caps.data?.timezone?.effective ? `in ${caps.data.timezone.effective}` : 'in the time zone of the server';
    body.innerHTML = formHtml(known.settings.content, costText(s.content, others(s)), zone);
    const el = root.document.getElementById('content-form'),
      quiets = root.document.getElementById('content-quiets'),
      add = el.querySelector('[data-quiet-add]');
    const rows = (values) => {
      quiets.innerHTML = values.map(quietRow).join('');
      add.disabled = values.length >= MAX_QUIET;
    };
    add.disabled = quiets.children.length >= MAX_QUIET;
    el.onclick = (ev) => {
      const remove = ev.target.closest('[data-quiet-remove]');
      if (!remove && ev.target !== add) return;
      const values = readForm(el).quiet;
      if (remove) values.splice([...quiets.children].indexOf(remove.closest('fieldset')), 1);
      else values.push({ checks: ['silent'], days: [1, 2, 3, 4, 5, 6, 7], from: '01:00', to: '05:00' });
      rows(values);
      (remove ? add : quiets.lastElementChild.querySelector('input')).focus();
    };
    el.onsubmit = async (e) => {
      e.preventDefault();
      const alert = el.querySelector('[role=alert]'),
        value = contentBody(readForm(el));
      if (typeof value === 'string') return (alert.textContent = value);
      const button = el.querySelector('button.primary');
      button.disabled = true;
      const out = await save(s.id, 'content', value, known);
      button.disabled = false;
      known = out.known;
      done(known);
      if (!care().current(session)) return;
      if (!out.saved) {
        if (out.message.startsWith('Someone else')) body.querySelector('#content-quiets').innerHTML = form(known.settings.content).quiet.map(quietRow).join('');
        return (alert.textContent = out.message);
      }
      root.document.getElementById('care-dialog').close();
      app.toast(value.enabled ? 'Checks saved' : 'Checks are off for this channel');
      app.changed();
    };
  }

  /* ---- the part of the channel details ---- */
  function sectionHtml(s, known) {
    if (known.missing) return '';
    if (!known.settings) return s.content || s.service_info ? `<p class="muted-text">${esc(known.message)}</p>` : '';
    return checksHtml(s, known.settings.content, others(s)) + expectedHtml(s, known.settings.expected);
  }
  function mount(element, s, known, now = () => Date.now() / 1000) {
    let note = '';
    const draw = () => (element.innerHTML = `${sectionHtml(s, known)}${note ? `<p class="nt-bad" role="alert">${esc(note)}</p>` : ''}`);
    const update = (next) => {
      known = next;
      draw();
      element.querySelector('button')?.focus();
    };
    element.onclick = async (ev) => {
      const button = ev.target.closest('[data-content-action]');
      if (!button) return;
      const action = button.dataset.contentAction;
      if (action === 'checks') return openChecks(s, known, update);
      button.disabled = true;
      const out = await save(s.id, 'expected', action === 'accept' ? snapshot(s.service_info, now()) : null, known);
      note = out.saved ? '' : out.message;
      if (out.saved) app.toast(action === 'accept' ? 'Saved as expected' : 'No longer compared');
      update(out.known);
    };
    draw();
  }
  function init(hooks) {
    app = { ...app, ...hooks };
  }

  root.siContent = { init, load, save, mount, differences, snapshot, expectedHtml, checksHtml, contentBody, costText, formHtml, sectionHtml };
})(typeof window === 'undefined' ? globalThis : window);
