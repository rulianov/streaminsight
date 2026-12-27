'use strict';
/* Alarm limits of one channel (2.6.0, A4): four profiles and "Learn normal". Nothing is saved until the person has seen
   the values and presses "Save these limits"; exactly the values shown are sent.
     GET  /api/channel-profiles                  profiles, names of the settings
     GET  /api/channel-profiles/{id}             revision, saved record, current values
     GET  /api/learn-normal/{id}?hours=24|168    a proposal (saves nothing)
     POST /api/channel-profiles/{id}             {revision, profile, values, learned?}
   Both answers about one channel may carry `warning`: the saved settings are not yet in effect on the running receiver. */
(() => {
  const LIST = '/api/channel-profiles';
  const LEARN = '/api/learn-normal';
  const at = (base, id) => `${base}/${encodeURIComponent(id)}`;
  const h = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

  /* ------------------------------------------------------------ pure parts */
  function show(key, value, field = {}) {
    if (value === undefined || value === null) return '—';
    if (typeof value === 'boolean') return value ? 'On' : 'Off';
    if (key === 'psi_profile') return value === 'dvb' ? 'DVB (European)' : value === 'atsc' ? 'ATSC (US)' : String(value);
    if (key === 'expected_bitrate_bps') return value ? `${+(value / 1e6).toFixed(3)} Mb/s` : 'not set (bitrate alarm off)';
    const unit = field.unit || '';
    return `${+(+value).toFixed(3)}${unit ? (unit === '%' ? '' : ' ') + unit : ''}`;
  }

  /* The rows of the preview: every value that would be saved, with what it is now. */
  function rows(values, state, fields) {
    return Object.keys(values || {}).map((key) => ({
      key,
      label: fields?.[key]?.label || key,
      effect: fields?.[key]?.effect || '',
      now: show(key, state?.current?.[key], fields?.[key]),
      next: show(key, values[key], fields?.[key]),
      changes: state?.current?.[key] !== values[key],
      unused: (state?.not_checked || []).includes(key),
    }));
  }

  function tableHtml(list, evidence, fields) {
    const seen = (row) => {
      const e = evidence?.[row.key];
      return e ? `usual ${show(row.key, e.median, fields?.[row.key])}, highest ${show(row.key, e.max, fields?.[row.key])}` : '—';
    };
    return `<div class="table-wrap"><table class="profile-table"><thead><tr><th>Setting</th><th>Now</th><th>After saving</th>${evidence ? '<th>Measured</th>' : ''}</tr></thead><tbody>${list
      .map((row) => `<tr class="${row.changes ? 'profile-changes' : ''}"><th scope="row">${h(row.label)}<small class="muted-text">${h(row.effect)}${row.unused ? ' Not measured on SRT and RIST channels.' : ''}</small></th>
        <td>${h(row.now)}</td><td>${row.changes ? `<b>${h(row.next)}</b>` : `${h(row.next)} <small class="muted-text">no change</small>`}</td>${evidence ? `<td>${h(seen(row))}</td>` : ''}</tr>`)
      .join('')}</tbody></table></div>`;
  }

  /* The body of the POST: the values of the preview, and for a learned one how much it rests on. */
  function bodyOf(revision, preview) {
    const body = { revision, profile: preview.id, values: { ...preview.values } };
    if (preview.id === 'learned') body.learned = { hours: preview.hours, used_seconds: preview.used };
    return body;
  }

  function recordText(state, profiles, fmt) {
    const record = state?.record;
    if (!record) return 'No profile has been applied to this channel.';
    const name = record.id === 'learned' ? 'Learned from this channel' : profiles.find((p) => p.id === record.id)?.name || record.id;
    const n = (state.differs || []).length;
    return `Applied: ${name}${record.applied_at ? `, ${fmt(record.applied_at)}` : ''}.${n ? ` ${n} of its values ${n === 1 ? 'has' : 'have'} been changed since.` : ''}`;
  }

  /* A learned answer as a preview; null when there is nothing to save. */
  function previewOf(answer) {
    if (!answer?.enough || !Object.keys(answer.values || {}).length) return null;
    return { id: 'learned', values: answer.values, evidence: answer.evidence, hours: answer.hours, used: Math.round(answer.samples?.used || 0) };
  }

  /* ------------------------------------------------------------ the dialog */
  const P = { id: null, list: null, state: null, preview: null, warnings: [], run: 0, busy: false };
  const byId = (id) => document.getElementById(id);
  const request = (method, path, body) => globalThis.siCare.request(method, path, body);
  const problem = (answer, what) => (answer.status === 404 && !/unknown/.test(answer.data?.error || '')
    ? 'This is not available on this server yet.'
    : globalThis.siCare.problem(answer, what));

  function render() {
    const ready = !!(P.list && P.state);
    byId('profile-body').classList.toggle('hidden', !ready);
    if (!ready) return;
    byId('profile-effect').textContent = P.list.effect || '';
    byId('profile-record').textContent = recordText(P.state, P.list.profiles, fmtTime);
    byId('profile-warning').textContent = P.state.warning || '';
    const preview = P.preview;
    const list = preview ? rows(preview.values, P.state, P.list.fields) : [];
    const changes = list.some((row) => row.changes);
    byId('profile-preview').innerHTML = `${P.warnings.length ? `<ul class="profile-warnings">${P.warnings.map((w) => `<li>${h(w)}</li>`).join('')}</ul>` : ''}${
      preview ? tableHtml(list, preview.evidence, P.list.fields) : ''}${
      preview && !changes ? '<p class="muted-text">The channel already has these values. Saving only records the profile.</p>' : ''}`;
    byId('profile-save').disabled = !preview || P.busy;
    for (const button of document.querySelectorAll('[data-profile]')) button.setAttribute('aria-pressed', String(preview?.id === button.dataset.profile));
  }

  function choose(ident) {
    const profile = P.list.profiles.find((p) => p.id === ident);
    if (!profile) return;
    P.run += 1; // a running "Learn normal" must not replace the choice
    P.preview = { id: profile.id, values: profile.values };
    P.warnings = [];
    byId('profile-error').textContent = '';
    byId('profile-status').textContent = `Showing what “${profile.name}” would set. Nothing is saved yet.`;
    render();
    byId('profile-preview').scrollIntoView?.({ block: 'nearest' });
  }

  async function learn() {
    const run = (P.run += 1);
    const hours = byId('profile-hours').value;
    P.preview = null;
    P.warnings = [];
    byId('profile-error').textContent = '';
    byId('profile-status').textContent = 'Reading the stored measurements…';
    render();
    const answer = await request('GET', `${at(LEARN, P.id)}?hours=${encodeURIComponent(hours)}`);
    if (run !== P.run) return;
    if (!answer.ok) {
      byId('profile-status').textContent = '';
      byId('profile-error').textContent = problem(answer, 'The measurements could not be read');
      return;
    }
    P.warnings = answer.data.warnings || [];
    P.preview = previewOf(answer.data);
    const used = Math.round((answer.data.samples?.used || 0) / 360) / 10;
    byId('profile-status').textContent = P.preview
      ? `Proposed from ${used} h of normal operation. Nothing is saved yet. Check that the channel was working normally.`
      : 'Nothing to propose.';
    render();
  }

  async function loadState(run) {
    const answer = await request('GET', at(LIST, P.id));
    if (run !== P.run) return false;
    if (!answer.ok) {
      byId('profile-error').textContent = problem(answer, 'The settings of this channel could not be read');
      return false;
    }
    P.state = answer.data;
    return true;
  }

  async function save() {
    if (P.busy || !P.preview) return;
    if (!confirm('Save these limits? If a value changes, the receiver of this channel restarts and there is a short gap in monitoring.')) return;
    P.busy = true;
    render();
    const run = P.run;
    const answer = await request('POST', at(LIST, P.id), bodyOf(P.state.revision, P.preview));
    P.busy = false;
    if (run !== P.run) return;
    if (answer.status === 409) {
      if (await loadState(run)) byId('profile-error').textContent = 'Someone changed this channel in the meantime. Check the values again, then save.';
      return render();
    }
    if (!answer.ok) {
      byId('profile-error').textContent = problem(answer, 'The limits could not be saved');
      return render();
    }
    P.state = answer.data;
    P.preview = null;
    P.warnings = [];
    byId('profile-error').textContent = '';
    byId('profile-status').textContent = P.state.warning ? 'Saved, with a warning.' : 'Saved.';
    toast('Alarm limits saved');
    render();
  }

  let wired = false;
  function wire() {
    if (wired) return;
    wired = true;
    byId('profile-choices').onclick = (event) => {
      const button = event.target.closest('[data-profile]');
      if (button) choose(button.dataset.profile);
    };
    byId('profile-learn').onclick = learn;
    byId('profile-save').onclick = save;
    byId('profile-close').onclick = () => byId('profile-dialog').close();
    byId('profile-dialog').onclose = () => (P.run += 1);
  }

  async function open(id, name) {
    wire();
    const run = (P.run += 1);
    Object.assign(P, { id, list: null, state: null, preview: null, warnings: [], busy: false });
    byId('profile-title').textContent = `Alarm limits · ${name || id}`;
    byId('profile-error').textContent = '';
    byId('profile-status').textContent = 'Loading…';
    byId('profile-preview').innerHTML = '';
    render();
    byId('profile-dialog').showModal();
    const answer = await request('GET', LIST);
    if (run !== P.run) return;
    byId('profile-status').textContent = '';
    if (!answer.ok || !Array.isArray(answer.data.profiles)) {
      byId('profile-error').textContent = problem(answer, 'The profiles could not be read');
      return;
    }
    if (!(await loadState(run))) return;
    P.list = answer.data;
    byId('profile-choices').innerHTML = P.list.profiles
      .map((p) => `<button type="button" data-profile="${h(p.id)}" aria-pressed="false"><b>${h(p.name)}</b><small>${h(p.description)}</small></button>`)
      .join('');
    render();
  }

  globalThis.siProfiles = { open, show, rows, tableHtml, bodyOf, recordText, previewOf };
})();
