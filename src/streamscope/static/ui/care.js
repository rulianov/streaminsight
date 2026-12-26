// Acting on a channel (2.3.0): mute, planned work (maintenance calendar), saved evidence and contacts.
// Each part asks its own endpoint; a server without it (404) simply does not offer it. Loaded before app.js.
(function (root) {
  'use strict';
  const ROLES = ['sender', 'network', 'encoder', 'admin'];
  const ROLE_NAMES = { sender: 'Sender of the stream', network: 'Network team', encoder: 'Encoder team', admin: 'StreamInsight administrator' };
  const MUTE_TIMES = [[900, '15 minutes'], [3600, '1 hour'], [14400, '4 hours'], [28800, '8 hours'], [86400, '1 day'], [604800, '7 days']];
  const WEEKDAYS = ['Monday', 'Tuesday', 'Wednesday', 'Thursday', 'Friday', 'Saturday', 'Sunday'];
  const CONTACT_TTL_MS = 60000,
    EVIDENCE_TTL_MS = 60000;
  const state = {
    mutes: [],
    muteOk: null, // null: not asked yet; false: this server has no mutes
    evidenceOk: null,
    evidenceAt: 0,
    contacts: new Map(), // id -> {revision, contacts, at}
    contactOk: null,
  };
  let app = { fmtTime: (t) => String(t), fmtBytes: (n) => n + ' B', toast() {}, changed() {}, streams: () => [], zoneOffset: () => 0 };
  const esc = (v) => root.siStatus.esc(v);
  const gone = (status) => status === 404 || status === 405 || status === 501;

  // Never throws: {ok, status, data}. status 0: the server was not reached; data null: the answer was not JSON.
  async function request(method, path, body, fetcher = root.fetch) {
    const init = { method, cache: 'no-store' };
    if (body !== undefined) {
      init.headers = { 'Content-Type': 'application/json' };
      init.body = JSON.stringify(body);
    }
    const ctrl = typeof AbortController === 'function' ? new AbortController() : null,
      timer = ctrl && setTimeout(() => ctrl.abort(), 20000);
    if (ctrl) init.signal = ctrl.signal;
    try {
      const r = await fetcher(path, init);
      const data = await r.json().catch(() => null);
      return { ok: r.ok && data !== null && typeof data === 'object', status: r.status, data };
    } catch {
      return { ok: false, status: 0, data: null };
    } finally {
      clearTimeout(timer);
    }
  }
  const problem = (r, fallback) => r.data?.error || (r.status ? `${fallback} (error ${r.status})` : `${fallback}: the server did not answer`);

  /* ---- mutes: GET/POST /api/mutes, DELETE /api/mutes/{id} ---- */
  async function loadMutes(fetcher) {
    const r = await request('GET', '/api/mutes', undefined, fetcher);
    if (r.ok && Array.isArray(r.data.mutes)) {
      state.mutes = r.data.mutes;
      state.muteOk = true;
    } else if (gone(r.status)) {
      state.mutes = [];
      state.muteOk = false;
    } // any other failure keeps what was known
    return state.mutes;
  }
  // The mute of a channel that lasts longest, or null.
  function muteOf(id, now, list = state.mutes) {
    return list.filter((m) => m.stream_id === id && m.start <= now + 5 && m.end > now).sort((a, b) => b.end - a.end)[0] || null;
  }
  // Lines under the status sentence: planned work (from the server) and a mute.
  function notes(planned, mute) {
    const out = [];
    if (planned?.name)
      out.push(
        `<p class="ch-planned"><b>Planned work:</b> ${esc(planned.name)}${planned.until ? `, until ${esc(app.fmtTime(planned.until))}` : ''}. Messages about this channel are held back.</p>`,
      );
    if (mute)
      out.push(
        `<p class="ch-muted"><b>Messages muted</b> until ${esc(app.fmtTime(mute.end))}${mute.reason ? ` (${esc(mute.reason)})` : ''}. The status is still shown.</p>`,
      );
    return out.join('');
  }
  async function unmute(id, fetcher) {
    const mine = state.mutes.filter((m) => m.stream_id === id);
    let failed = '';
    for (const m of mine) {
      const r = await request('DELETE', '/api/mutes/' + encodeURIComponent(m.id), undefined, fetcher);
      if (!r.ok && r.status !== 404) failed = problem(r, 'Could not unmute');
    }
    await loadMutes(fetcher);
    app.toast(failed || 'Messages are on again');
    app.changed();
  }

  /* ---- contacts: GET/PUT /api/channel-settings/{id} ---- */
  async function loadContacts(id, fetcher, force = false) {
    const known = state.contacts.get(id);
    if (known && !force && Date.now() - known.at < CONTACT_TTL_MS) return known;
    // mark first, so a refresh every 5 s does not ask again while this one is on its way or has failed
    state.contacts.set(id, { revision: known?.revision ?? null, contacts: known?.contacts || {}, at: Date.now() });
    const r = await request('GET', '/api/channel-settings/' + encodeURIComponent(id), undefined, fetcher);
    if (r.ok && r.data.settings) {
      state.contactOk = true;
      state.contacts.set(id, { revision: r.data.revision, contacts: r.data.settings.contacts || {}, at: Date.now() });
    } else if (gone(r.status) && r.data?.error !== 'unknown input') state.contactOk = false;
    return state.contacts.get(id);
  }
  const contactFor = (id, role) => state.contacts.get(id)?.contacts?.[role] || '';
  const contactsHtml = (contacts = {}) => {
    const rows = ROLES.filter((r) => contacts[r]);
    return rows.length
      ? `<dl class="ch-advice">${rows.map((r) => `<dt>${esc(ROLE_NAMES[r])}</dt><dd>${esc(contacts[r])}</dd>`).join('')}</dl>`
      : '<p class="muted-text">No contacts saved for this channel.</p>';
  };
  // One save. 409: the answer carries the other person's version, which becomes the known one.
  async function saveContacts(id, contacts, fetcher) {
    const known = state.contacts.get(id);
    const r = await request(
      'PUT',
      '/api/channel-settings/' + encodeURIComponent(id),
      { revision: known?.revision ?? 0, settings: { contacts } },
      fetcher,
    );
    const body = r.data;
    if ((r.ok || r.status === 409) && body?.settings)
      state.contacts.set(id, { revision: body.revision, contacts: body.settings.contacts || {}, at: Date.now() });
    if (r.ok) return { saved: true };
    if (r.status === 409)
      return { saved: false, conflict: true, message: 'Someone else changed these contacts. Their version is shown now: make your change again and save.' };
    return { saved: false, message: problem(r, 'Could not save') };
  }

  /* ---- evidence: POST /api/evidence, GET /api/evidence, GET /api/evidence/{id}/download ---- */
  async function loadEvidence(fetcher) {
    const r = await request('GET', '/api/evidence', undefined, fetcher);
    state.evidenceAt = Date.now();
    if (r.ok && Array.isArray(r.data.packages)) {
      state.evidenceOk = true;
      return { packages: r.data.packages };
    }
    if (gone(r.status)) state.evidenceOk = false;
    return { packages: null, message: gone(r.status) ? 'This server cannot save evidence yet.' : problem(r, 'The list could not be read') };
  }
  const running = (p) => p.state !== 'done' && p.state !== 'failed';
  function evidenceHtml(packages, id) {
    const mine = packages.filter((p) => p.stream_id === id).sort((a, b) => b.created - a.created);
    if (!mine.length) return '<p class="muted-text">Nothing saved for this channel yet.</p>';
    return `<ul class="care-list">${mine
      .map((p) => {
        const what =
          p.state === 'done'
            ? `<a class="button-link" href="/api/evidence/${encodeURIComponent(p.id)}/download" download>Download (${esc(app.fmtBytes(p.size_bytes || 0))})</a>`
            : p.state === 'failed'
              ? `<span class="nt-bad">✕ Not saved: ${esc(p.error || 'unknown error')}</span>`
              : '<span class="muted-text">Saving and analysing… this takes about a minute.</span>';
        return `<li><div><b>${esc(app.fmtTime(p.created))}</b>${p.automatic ? ' <span class="muted-text">saved automatically</span>' : ''}${p.sentence ? `<br>${esc(p.sentence)}` : ''}</div>${what}</li>`;
      })
      .join('')}</ul>`;
  }

  /* ---- planned work: /api/reports/maintenance (the same calendar the reports use) ---- */
  // Epoch seconds of a wall-clock time "YYYY-MM-DDTHH:MM" in a zone; zoneOffset(t, zone) gives minutes east of UTC.
  function zonedEpoch(text, zone, zoneOffset) {
    const wall = Date.parse(text.slice(0, 16) + ':00Z') / 1000;
    const first = wall - zoneOffset(wall, zone) * 60;
    return wall - zoneOffset(first, zone) * 60;
  }
  const wallText = (t, zone, zoneOffset) => new Date((t + zoneOffset(t, zone) * 60) * 1000).toISOString().slice(0, 16);
  // The times each window applies between `now` and `days` later, soonest first: [{id, name, start, end, window}].
  function occurrences(windows, now, days, zoneOffset, settingsZone) {
    const until = now + days * 86400,
      out = [];
    const add = (w, start, end) => {
      if (end > now && start < until) out.push({ id: w.id, name: w.name, start, end, window: w });
    };
    for (const w of windows) {
      if (w.recurrence !== 'weekly') {
        add(w, Number(w.start), Number(w.end));
        continue;
      }
      const zone = w.zone && w.zone !== 'settings' ? w.zone : settingsZone;
      for (let day = -8; day <= days + 1; day += 1) {
        const date = wallText(now + day * 86400, zone, zoneOffset).slice(0, 10);
        if ((new Date(date + 'T00:00:00Z').getUTCDay() || 7) !== Number(w.weekday || 1)) continue;
        const start = zonedEpoch(`${date}T${w.at}`, zone, zoneOffset);
        if (!out.some((o) => o.id === w.id && o.start === start)) add(w, start, start + Number(w.duration_s || 3600));
      }
    }
    return out.sort((a, b) => a.start - b.start);
  }
  function scopeText(scope = {}, names = {}, sets = {}) {
    if (scope.all) return 'All channels';
    return (
      [...(scope.inputs || []).map((id) => names[id] || id), ...(scope.sets || []).map((id) => 'Set: ' + (sets[id] || id))].join(', ') || 'No channel'
    );
  }
  // The object to POST as `window`; a string explains what is missing.
  function windowBody(v) {
    if (!v.name.trim()) return 'Give the work a name.';
    if (!v.all && !v.inputs.length) return 'Choose at least one channel, or All channels.';
    const base = { name: v.name.trim(), scope: { inputs: v.all ? [] : v.inputs, sets: [], all: v.all }, recurrence: v.recurrence, zone: 'settings' };
    if (v.recurrence === 'weekly') {
      if (!v.at) return 'Enter the time it starts.';
      if (!(v.minutes >= 1 && v.minutes <= 10080)) return 'The duration is 1 to 10080 minutes.';
      return { ...base, weekday: Number(v.weekday), at: v.at, duration_s: Math.round(v.minutes * 60) };
    }
    if (!v.start || !v.end) return 'Enter when it starts and when it ends.';
    if (v.end <= v.start) return 'The work must end after it starts.';
    return { ...base, start: v.start, end: v.end };
  }

  /* ---- the one dialog ---- */
  const $ = (id) => root.document.getElementById(id);
  let session = 0; // a newer opening cancels what an older one still waits for
  let timer = null;
  function open(title, html) {
    const dialog = $('care-dialog');
    session += 1;
    clearTimeout(timer);
    $('care-title').textContent = title;
    $('care-body').innerHTML = html;
    if (!dialog.open) dialog.showModal();
    return session;
  }
  const current = (s) => s === session && $('care-dialog').open;
  const nameOf = (id) => app.streams().find((x) => x.id === id)?.name || id;

  function openMute(id) {
    open(
      `Mute messages · ${nameOf(id)}`,
      `<form id="mute-form"><p>No messages are sent about this channel for the chosen time. The status on screen and the reports do not change.</p>
<label>For<select name="duration">${MUTE_TIMES.map(([s, t]) => `<option value="${s}"${s === 3600 ? ' selected' : ''}>${t}</option>`).join('')}</select></label>
<label>Reason (optional)<input name="reason" maxlength="200" placeholder="Encoder restart"></label>
<p class="nt-bad" role="alert"></p>
<div class="dialog-actions"><button type="button" data-care-close>Cancel</button><button class="primary">Mute</button></div></form>`,
    );
    const form = $('mute-form');
    form.onsubmit = async (e) => {
      e.preventDefault();
      const button = form.querySelector('button.primary');
      button.disabled = true;
      const r = await request('POST', '/api/mutes', {
        stream_id: id,
        duration_s: Number(form.elements.duration.value),
        reason: form.elements.reason.value.trim(),
      });
      button.disabled = false;
      if (!r.ok) return (form.querySelector('[role=alert]').textContent = problem(r, 'Could not mute'));
      await loadMutes();
      $('care-dialog').close();
      app.toast(`Messages about ${nameOf(id)} are muted`);
      app.changed();
    };
  }

  async function openContacts(id) {
    const s = open(`Who to call · ${nameOf(id)}`, '<p class="muted-text">Loading…</p>');
    const known = await loadContacts(id, undefined, true);
    if (!current(s)) return;
    if (known.revision == null)
      return ($('care-body').innerHTML = `<p>${state.contactOk === false ? 'This server cannot store contacts yet.' : 'The contacts could not be read. Try again.'}</p>`);
    $('care-body').innerHTML = `<form id="contact-form" autocomplete="off"><p class="muted-text">A name or a phone number for each. Everyone who can open StreamInsight sees them.</p>
${ROLES.map((r) => `<label>${esc(ROLE_NAMES[r])}<input name="${r}" maxlength="200" value="${esc(known.contacts[r] || '')}"></label>`).join('')}
<p class="nt-bad" role="alert"></p>
<div class="dialog-actions"><button type="button" data-care-close>Cancel</button><button class="primary">Save contacts</button></div></form>`;
    const form = $('contact-form');
    form.onsubmit = async (e) => {
      e.preventDefault();
      const button = form.querySelector('button.primary');
      button.disabled = true;
      const out = await saveContacts(id, Object.fromEntries(ROLES.map((r) => [r, form.elements[r].value.trim()])));
      button.disabled = false;
      if (!current(s)) return;
      if (out.saved) {
        $('care-dialog').close();
        app.toast('Contacts saved');
        return app.changed();
      }
      if (out.conflict) for (const r of ROLES) form.elements[r].value = state.contacts.get(id).contacts[r] || '';
      form.querySelector('[role=alert]').textContent = out.message;
    };
  }

  // save: true is the "Save evidence" button (one request to save, then the list).
  async function openEvidence(id, save) {
    const s = open(
      `Evidence · ${nameOf(id)}`,
      `<p>A package holds the last minute: a summary in plain words, a picture, a timeline, the technical report and the stream. Attach it to the message to whoever must fix the fault.</p>
<p id="evidence-message" role="status"></p><div id="evidence-list"><p class="muted-text">Loading…</p></div>
<div class="dialog-actions"><button type="button" data-evidence="${esc(id)}">Save another</button><button type="button" data-care-close>Close</button></div>`,
    );
    const note = (text, bad) => {
      const e = $('evidence-message');
      e.textContent = text;
      e.className = bad ? 'nt-bad' : 'muted-text';
    };
    if (save) {
      note('Saving the last minute…');
      const r = await request('POST', '/api/evidence', { stream_id: id });
      if (!current(s)) return;
      if (r.ok) note('Saving started.');
      else note(gone(r.status) && r.data?.error !== 'unknown input' ? 'This server cannot save evidence yet.' : problem(r, 'Not saved'), true);
    }
    const poll = async () => {
      const out = await loadEvidence();
      if (!current(s)) return;
      const list = $('evidence-list');
      const html = out.packages ? evidenceHtml(out.packages, id) : `<p class="nt-bad">${esc(out.message)}</p>`;
      if (list.innerHTML !== html && !list.contains(root.document.activeElement)) list.innerHTML = html;
      if (out.packages?.some((p) => p.stream_id === id && running(p))) timer = setTimeout(poll, 2000);
    };
    await poll();
  }

  async function openPlanned(id) {
    const s = open('Planned work', '<p class="muted-text">Loading…</p>');
    const [list, caps, sets] = await Promise.all(
      ['maintenance', 'capabilities', 'sets'].map((part) => request('GET', '/api/reports/' + part)),
    );
    if (!current(s)) return;
    if (!list.ok || !Array.isArray(list.data.maintenance))
      return ($('care-body').innerHTML = `<p class="nt-bad">${esc(problem(list, 'The calendar could not be read'))}</p>`);
    const windows = list.data.maintenance,
      zone = caps.data?.timezone?.effective || 'UTC',
      streams = app.streams(),
      names = Object.fromEntries(streams.map((x) => [x.id, x.name])),
      setNames = Object.fromEntries((sets.data?.sets || []).map((x) => [x.id, x.name])),
      now = Date.now() / 1000,
      next = occurrences(windows, now, 14, app.zoneOffset, zone);
    const days = [];
    for (const o of next) {
      const day = app.fmtTime(o.start);
      days.push(
        `<li><div><b>${esc(o.name)}</b>${o.start <= now ? ' <span class="ch-planned-now">now</span>' : ''}<br>${esc(day)} to ${esc(app.fmtTime(o.end))}<br><span class="muted-text">${esc(scopeText(o.window.scope, names, setNames))}${o.window.recurrence === 'weekly' ? ' · every week' : ''}</span></div><button type="button" class="danger-text" data-window="${esc(o.id)}" aria-label="Delete ${esc(o.name)}">Delete</button></li>`,
      );
    }
    const start = wallText(Math.ceil(now / 3600) * 3600, zone, app.zoneOffset),
      end = wallText(Math.ceil(now / 3600) * 3600 + 3600, zone, app.zoneOffset);
    $('care-body').innerHTML = `<p>While work is planned, the status stays true, messages are held back and reports count the time as planned.</p>
<h3>Next 14 days</h3>${days.length ? `<ul class="care-list">${days.join('')}</ul>` : '<p class="muted-text">Nothing is planned.</p>'}
<details id="planned-add"${id || !days.length ? ' open' : ''}><summary>Plan work</summary><form id="planned-form" autocomplete="off" novalidate>
<label>What is being done<input name="name" maxlength="60" placeholder="Encoder upgrade"></label>
<label class="check"><input type="checkbox" name="all"> All channels</label>
<fieldset class="care-channels"><legend>Channels</legend>${streams.map((x) => `<label class="check"><input type="checkbox" name="input" value="${esc(x.id)}"${x.id === id ? ' checked' : ''}> ${esc(x.name)}</label>`).join('') || '<p class="muted-text">No channels yet.</p>'}</fieldset>
<label>Repeats<select name="recurrence"><option value="none">Once</option><option value="weekly">Every week</option></select></label>
<div data-once><label>Starts (${esc(zone)})<input type="datetime-local" name="start" value="${start}"></label><label>Ends (${esc(zone)})<input type="datetime-local" name="end" value="${end}"></label></div>
<div data-weekly class="hidden"><label>Weekday<select name="weekday">${WEEKDAYS.map((d, i) => `<option value="${i + 1}">${d}</option>`).join('')}</select></label>
<label>Starts at (${esc(zone)})<input type="time" name="at" value="02:00"></label><label>Minutes<input type="number" name="minutes" min="1" max="10080" value="60"></label></div>
<p class="nt-bad" role="alert"></p><div class="dialog-actions"><button class="primary">Save planned work</button></div></form></details>
<p class="muted-text">To change an entry, or to use input sets, open <a href="#reports" data-care-close>Reports</a>.</p>`;
    const form = $('planned-form');
    form.onchange = () => {
      const weekly = form.elements.recurrence.value === 'weekly';
      form.querySelector('[data-once]').classList.toggle('hidden', weekly);
      form.querySelector('[data-weekly]').classList.toggle('hidden', !weekly);
      form.querySelector('.care-channels').disabled = form.elements.all.checked;
    };
    form.onsubmit = async (e) => {
      e.preventDefault();
      const f = form.elements,
        body = windowBody({
          name: f.name.value,
          all: f.all.checked,
          inputs: [...form.querySelectorAll('[name=input]:checked')].map((x) => x.value),
          recurrence: f.recurrence.value,
          start: f.start.value,
          end: f.end.value,
          weekday: f.weekday.value,
          at: f.at.value,
          minutes: Number(f.minutes.value),
        });
      const alert = form.querySelector('[role=alert]');
      if (typeof body === 'string') return (alert.textContent = body);
      const button = form.querySelector('button.primary');
      button.disabled = true;
      const r = await request('POST', '/api/reports/maintenance', { window: body });
      button.disabled = false;
      if (!r.ok) return (alert.textContent = problem(r, 'Not saved'));
      app.toast('Planned work saved');
      app.changed();
      if (current(s)) openPlanned();
    };
    $('care-body').querySelectorAll('[data-window]').forEach((b) => {
      b.onclick = async () => {
        const w = windows.find((x) => x.id === b.dataset.window);
        if (!root.confirm(`Delete “${w.name}”${w.recurrence === 'weekly' ? ' and all its future weeks' : ''}? Reports will count that time normally again.`)) return;
        const r = await request('DELETE', '/api/reports/maintenance/' + encodeURIComponent(w.id));
        if (!r.ok) return app.toast(problem(r, 'Not deleted'));
        app.changed();
        if (current(s)) openPlanned();
      };
    });
  }

  // Called at every status refresh: mutes each time, the evidence list once a minute (to know it exists), contacts of troubled channels.
  async function refresh(troubled = []) {
    const before = JSON.stringify([state.mutes, state.muteOk, state.evidenceOk, [...state.contacts].map(([k, v]) => [k, v.contacts])]);
    const jobs = [loadMutes()];
    if (state.evidenceOk === null || Date.now() - state.evidenceAt > EVIDENCE_TTL_MS) jobs.push(loadEvidence());
    if (state.contactOk !== false) jobs.push(...troubled.map((id) => loadContacts(id)));
    await Promise.all(jobs);
    if (before !== JSON.stringify([state.mutes, state.muteOk, state.evidenceOk, [...state.contacts].map(([k, v]) => [k, v.contacts])])) app.changed();
  }
  function init(hooks) {
    app = { ...app, ...hooks };
    const doc = root.document,
      dialog = doc && $('care-dialog');
    if (!dialog) return;
    dialog.addEventListener('click', (ev) => {
      if (ev.target.closest('[data-care-close]')) dialog.close();
      const again = ev.target.closest('[data-evidence]');
      if (again) openEvidence(again.dataset.evidence, true);
    });
    dialog.addEventListener('close', () => clearTimeout(timer));
  }

  root.siCare = {
    ROLES, ROLE_NAMES, state, request, problem, init, refresh, open, current,
    loadMutes, muteOf, notes, unmute, openMute,
    loadContacts, saveContacts, contactFor, contactsHtml, openContacts,
    loadEvidence, evidenceHtml, openEvidence,
    occurrences, zonedEpoch, windowBody, scopeText, openPlanned,
  };
})(typeof window === 'undefined' ? globalThis : window);
