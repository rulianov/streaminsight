'use strict';
/* Notifications > Webhooks (2.6.0, C4): the management side of /api/webhooks (streamscope/webhooks.py).
   The address and the secret are write-only: the server answers with a shortened `address` and `secret_set`, and an empty
   field keeps what is saved. A test message goes out only when a person presses "Send test message". */
(() => {
  const PATH = '/api/webhooks';
  const at = (id) => `${PATH}/${encodeURIComponent(id)}`;
  const h = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);

  /* ------------------------------------------------------------ pure parts */
  /* The body of POST (editing == null) or PUT. `form`: {name, url, secret, enabled, degraded, delay_s, all, channels}. */
  function bodyOf(form, editing) {
    const body = {
      name: String(form.name).trim(),
      enabled: !!form.enabled,
      degraded: !!form.degraded,
      delay_s: Math.round(Number(form.delay_s)),
      inputs: form.all ? [] : [...form.channels],
    };
    const url = String(form.url || '').trim();
    const secret = String(form.secret || '');
    if (url || !editing) body.url = url;
    if (secret || !editing) body.secret = secret;
    return body;
  }

  function statusText(status, fmt) {
    const s = status || {};
    const parts = [];
    if (s.last_error && !(s.last_ok > s.last_error_at)) parts.push(`<span class="nt-bad">✕ ${h(s.last_error)}${s.last_error_at ? `, ${h(fmt(s.last_error_at))}` : ''}</span>`);
    else if (s.last_ok) parts.push(`<span class="nt-ok">✓ delivered ${h(fmt(s.last_ok))}</span>`);
    else parts.push('No messages yet');
    if (s.queued) parts.push(`${h(s.queued)} waiting`);
    if (s.dropped) parts.push(`${h(s.dropped)} given up`);
    return parts.join(' · ');
  }

  function cardHtml(hook, names, fmt) {
    const channels = hook.inputs?.length
      ? hook.inputs.map((id) => names.get(id) ?? `${id} (deleted)`).join(', ')
      : 'All channels';
    return `<article class="share-card" data-webhook="${h(hook.id)}">
      <h4>${h(hook.name)} <span class="pill ${hook.enabled ? 'ok' : 'muted-pill'}">${hook.enabled ? 'On' : 'Off'}</span></h4>
      <p class="mono">${h(hook.address)}</p>
      <p class="muted-text">${h(channels)} · ${hook.degraded ? 'down, degraded and recovery' : 'down and recovery'} · after ${h(hook.delay_s)} s${hook.secret_set ? '' : ' · <span class="nt-bad">no secret saved</span>'}</p>
      <p>${statusText(hook.status, fmt)}</p>
      <p class="webhook-test-result" role="status"></p>
      <div class="share-buttons">
        <button type="button" data-webhook-act="test" aria-label="${h(`Send a test message to ${hook.name}`)}">Send test message</button>
        <button type="button" data-webhook-act="edit" aria-label="${h(`Edit ${hook.name}`)}">Edit</button>
        <button type="button" class="danger-text" data-webhook-act="delete" aria-label="${h(`Delete ${hook.name}`)}">Delete</button>
      </div></article>`;
  }

  /* ------------------------------------------------------------ data */
  const W = { data: null, names: new Map(), editing: null, busy: false };
  const byId = (id) => document.getElementById(id);
  const request = (method, path, body) => globalThis.siCare.request(method, path, body);
  const problem = (answer, what) => (answer.status === 404 && !/webhook/.test(answer.data?.error || '')
    ? 'Webhooks are not available on this server yet.'
    : globalThis.siCare.problem(answer, what));

  async function load() {
    wire();
    const [answer, status] = await Promise.all([request('GET', PATH), request('GET', '/api/status?lite=1')]);
    if (status.ok) W.names = new Map((status.data.streams || []).map((s) => [s.id, s.name]));
    const ok = answer.ok && Array.isArray(answer.data.webhooks);
    W.data = ok ? answer.data : null;
    byId('webhook-error').textContent = ok ? '' : problem(answer, 'The webhooks could not be read');
    render();
  }

  function render() {
    const hooks = W.data?.webhooks || [];
    const max = W.data?.limits?.webhooks;
    byId('webhook-add').disabled = !W.data || (!!max && hooks.length >= max);
    byId('webhook-list').innerHTML = hooks.length
      ? hooks.map((hook) => cardHtml(hook, W.names, fmtTime)).join('')
      : W.data ? '<p class="muted-text">No webhook yet.</p>' : '';
  }

  /* ------------------------------------------------------------ the form */
  const checked = () => [...byId('webhook-channels').querySelectorAll('input:checked')].map((b) => b.value);
  function scope() {
    byId('webhook-pick').classList.toggle('hidden', byId('webhook-form').elements.scope.value === 'all');
  }
  function openForm(hook) {
    const form = byId('webhook-form');
    const f = form.elements;
    const limits = W.data.limits || {};
    form.reset();
    W.editing = hook;
    byId('webhook-form-title').textContent = hook ? `Edit ${hook.name}` : 'Add webhook';
    f.name.value = hook?.name || '';
    f.url.required = !hook;
    f.url.placeholder = hook ? `saved: ${hook.address} — leave empty to keep` : 'https://example.com/streaminsight';
    f.secret.required = !hook?.secret_set;
    f.secret.minLength = limits.secret_min || 16;
    f.secret.maxLength = limits.secret_max || 256;
    f.secret.placeholder = hook?.secret_set ? 'saved — leave empty to keep' : '';
    f.delay_s.max = limits.delay_s_max ?? 3600;
    f.delay_s.value = hook ? hook.delay_s : limits.delay_s_default ?? 15;
    f.enabled.checked = hook ? hook.enabled : true;
    f.degraded.checked = !!hook?.degraded;
    f.scope.value = hook?.inputs?.length ? 'some' : 'all';
    const chosen = new Set(hook?.inputs || []);
    const list = new Map(W.names);
    for (const id of chosen) if (!list.has(id)) list.set(id, `${id} (deleted)`);
    byId('webhook-channels').innerHTML = [...list]
      .sort((a, b) => String(a[1]).localeCompare(String(b[1])))
      .map(([id, name]) => `<label class="share-check"><input type="checkbox" value="${h(id)}"${chosen.has(id) ? ' checked' : ''}> <span>${h(name)}</span></label>`)
      .join('') || '<p class="muted-text">No channels configured.</p>';
    byId('webhook-form-error').textContent = '';
    scope();
    byId('webhook-dialog').showModal();
  }

  async function save(event) {
    event.preventDefault();
    if (W.busy) return;
    const f = byId('webhook-form').elements;
    const all = f.scope.value === 'all';
    const channels = checked();
    if (!all && !channels.length) {
      byId('webhook-form-error').textContent = 'Choose at least one channel, or “All channels”.';
      return;
    }
    const body = bodyOf({ name: f.name.value, url: f.url.value, secret: f.secret.value, enabled: f.enabled.checked,
      degraded: f.degraded.checked, delay_s: f.delay_s.value, all, channels }, W.editing);
    W.busy = true;
    const answer = await request(W.editing ? 'PUT' : 'POST', W.editing ? at(W.editing.id) : PATH, body);
    W.busy = false;
    if (!answer.ok) {
      byId('webhook-form-error').textContent = problem(answer, 'The webhook could not be saved');
      return;
    }
    byId('webhook-dialog').close();
    toast('Webhook saved');
    await load();
  }

  async function act(event) {
    const button = event.target.closest('[data-webhook-act]');
    if (!button) return;
    const card = button.closest('[data-webhook]');
    const hook = W.data.webhooks.find((w) => w.id === card.dataset.webhook);
    const what = button.dataset.webhookAct;
    if (what === 'edit') return openForm(hook);
    if (what === 'delete') {
      if (!confirm(`Delete the webhook "${hook.name}"? Messages still waiting for it are dropped.`)) return;
      const answer = await request('DELETE', at(hook.id));
      if (!answer.ok) return (byId('webhook-error').textContent = problem(answer, 'The webhook could not be deleted'));
      toast('Webhook deleted');
      return load();
    }
    const out = card.querySelector('.webhook-test-result');
    button.disabled = true;
    out.textContent = 'Sending a test message…';
    const answer = await request('POST', `${at(hook.id)}/test`, {});
    button.disabled = false;
    out.textContent = answer.ok && answer.data.ok
      ? `Test message accepted: ${answer.data.detail}`
      : problem(answer, 'The test failed');
  }

  let wired = false;
  function wire() {
    if (wired) return;
    wired = true;
    byId('webhook-add').onclick = () => openForm(null);
    byId('webhook-list').onclick = act;
    byId('webhook-form').onsubmit = save;
    byId('webhook-form').onchange = scope;
    byId('webhook-cancel').onclick = () => byId('webhook-dialog').close();
    // the typed address and secret do not stay in the page
    byId('webhook-dialog').onclose = () => byId('webhook-form').reset();
  }

  globalThis.siWebhooks = { load, bodyOf, cardHtml, statusText };
})();
