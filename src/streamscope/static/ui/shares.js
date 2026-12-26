'use strict';
/* Admin > Channels > Read-only page (2.5.0): the management side of /api/shares (streamscope/share.py). Loaded before app.js;
   app.js calls siShares.load() when the section opens. The link and token of a new share exist only in the answer to the POST:
   they are kept in the link window until it is closed, and nowhere else. */
(() => {
  const PATH = '/api/shares';
  const SH = { data: null, names: new Map(), editing: null, publishing: null, busy: false };
  const byId = (id) => document.getElementById(id);
  /* Also for attributes: app.js esc() leaves quotes as they are. */
  const h = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  const json = (method, body) => ({ method, headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body ?? {}) });
  const at = (id) => PATH + '/' + encodeURIComponent(id);

  /* ------------------------------------------------------------ pure parts */
  const OFF_HTML = `<p><b>Sharing is switched off.</b> No read-only link works, and new links cannot be made.</p>
    <p>The person who installed StreamInsight can switch it on:</p>
    <ul>
      <li><b>Docker:</b> add <code>SI_SHARE_PORT</code> (a free port, for example 8443) and <code>SI_SHARE_PUBLIC_URL</code> (the address
        viewers will type) to the <code>.env</code> file, then run <code>si-docker.sh reconfigure</code>.</li>
      <li><b>Kubernetes:</b> install the optional part with <code>si-release.sh install share-service</code>.</li>
      <li><b>Installed without Docker:</b> add <code>"share": {"port": 8443, "public_url": "https://…"}</code> to <code>config.json</code>
        and restart StreamInsight.</li>
    </ul>`;

  /* The body of POST (share == null) or PUT. An empty "days" keeps the expiry of an existing share. */
  function bodyOf(form, editing) {
    const body = { name: String(form.name).trim(), channels: [...form.channels], pictures: !!form.pictures };
    const days = String(form.days ?? '').trim();
    if (days || !editing) body.days = Number(days);
    return body;
  }

  function cardHtml(share, names, fmt) {
    const channels = share.channels.map((id) => `<li>${h(names.get(id) ?? `${id} (deleted)`)}</li>`).join('');
    const reports = share.reports.map((r) => `<li><span><b>${h(r.name)}</b> · ${h(r.period)}${r.visible ? '' : ' <span class="pill warn">hidden from viewers: it has channels that are no longer shared</span>'}</span>
      <button type="button" data-share-act="unpublish" data-run="${h(r.run_id)}" aria-label="${h(`Remove report ${r.name}, ${r.period}, from ${share.name}`)}">Remove</button></li>`).join('');
    return `<article class="share-card" data-share="${h(share.id)}">
      <h4>${h(share.name)} ${share.expired ? '<span class="pill bad">Expired</span>' : '<span class="pill ok">Active</span>'}</h4>
      <p class="muted-text">${share.expired ? 'Expired' : 'Expires'} ${h(fmt(share.expires))} · created ${h(fmt(share.created))} · ${share.pictures ? 'with pictures' : 'no pictures'}</p>
      <details><summary>${share.channels.length} channel${share.channels.length === 1 ? '' : 's'}</summary><ul>${channels}</ul></details>
      ${reports ? `<p class="share-sub">Published reports</p><ul class="share-reports">${reports}</ul>` : ''}
      <div class="share-buttons">
        <button type="button" data-share-act="edit" aria-label="${h(`Edit ${share.name}`)}">Edit</button>
        <button type="button" data-share-act="publish" aria-label="${h(`Publish a report in ${share.name}`)}">Publish a report</button>
        <button type="button" class="danger-text" data-share-act="revoke" aria-label="${h(`Revoke ${share.name}`)}">Revoke link</button>
      </div></article>`;
  }

  /* Report runs that have a report to publish. */
  const finished = (runs) => (runs || []).filter((r) => r.view && r.status !== 'running' && r.status !== 'queued');

  /* ------------------------------------------------------------ data */
  async function getShares() {
    const answer = await fetch(PATH, { signal: AbortSignal.timeout(15000) });
    if (answer.status === 404) return { enabled: false, shares: [], limits: {} };
    const data = await answer.json().catch(() => ({}));
    if (!answer.ok) throw new Error(data.error || answer.statusText);
    return data;
  }
  async function getNames() {
    const status = await api('/api/status?lite=1');
    return new Map(status.streams.map((s) => [s.id, s.name]));
  }

  async function load() {
    wire();
    try {
      const [data, names] = await Promise.all([getShares(), getNames()]);
      SH.data = data;
      SH.names = names;
      byId('share-error').textContent = '';
    } catch (error) {
      SH.data = null;
      byId('share-error').textContent = 'Sharing settings could not be read: ' + error.message;
    }
    render();
  }

  function render() {
    const data = SH.data;
    const off = !!data && !data.enabled;
    byId('share-off').innerHTML = off ? OFF_HTML : '';
    byId('share-off').classList.toggle('hidden', !off);
    const shares = data?.shares || [];
    const full = !!data?.limits?.shares && shares.length >= data.limits.shares;
    byId('share-new').disabled = !data || off || full;
    byId('share-note').textContent = !data || off ? ''
      : full ? `At most ${data.limits.shares} shares: revoke old ones first.`
      : data.public_url ? `Viewers open ${data.public_url}`
      : 'No public address is set, so a new share gives a code instead of a complete link.';
    byId('share-list').innerHTML = shares.length
      ? shares.map((s) => cardHtml(s, SH.names, fmtTime)).join('')
      : data && !off ? '<p class="muted-text">Nothing is shared yet.</p>' : '';
    // a share that is switched off can still be revoked, but not edited or published to
    if (off) byId('share-list').querySelectorAll('[data-share-act="edit"], [data-share-act="publish"]').forEach((b) => (b.disabled = true));
  }

  /* ------------------------------------------------------------ create and edit */
  function openForm(share) {
    const form = byId('share-form');
    form.reset();
    SH.editing = share;
    const limits = SH.data.limits;
    byId('share-form-title').textContent = share ? `Edit ${share.name}` : 'Share channels';
    form.elements.name.value = share?.name || '';
    form.elements.days.max = limits.max_days;
    form.elements.days.value = share ? '' : limits.default_days;
    form.elements.days.required = !share;
    byId('share-days-hint').textContent = share ? 'Leave empty to keep the current expiry date.' : 'After this the link stops working.';
    form.elements.pictures.checked = !!share?.pictures;
    const chosen = new Set(share?.channels || []);
    byId('share-channels').innerHTML = [...SH.names]
      .sort((a, b) => String(a[1]).localeCompare(String(b[1])))
      .map(([id, name]) => `<label class="share-check"><input type="checkbox" name="channel" value="${h(id)}"${chosen.has(id) ? ' checked' : ''}> <span>${h(name)}</span></label>`)
      .join('') || '<p class="muted-text">No channels configured.</p>';
    byId('share-form-error').textContent = '';
    count();
    byId('share-dialog').showModal();
  }
  const checked = () => [...byId('share-channels').querySelectorAll('input:checked')].map((b) => b.value);
  function count() {
    const n = checked().length;
    byId('share-count').textContent = `${n} selected`;
  }
  function filter() {
    const q = byId('share-filter').value.toLowerCase();
    byId('share-channels').querySelectorAll('label').forEach((l) => l.classList.toggle('hidden', !l.textContent.toLowerCase().includes(q)));
  }
  /* "Select all" and "Clear" act on the channels the filter shows. */
  function select(on) {
    byId('share-channels').querySelectorAll('label:not(.hidden) input').forEach((b) => (b.checked = on));
    count();
  }

  async function save(event) {
    event.preventDefault();
    if (SH.busy) return;
    const form = event.target;
    const channels = checked();
    if (!channels.length) {
      byId('share-form-error').textContent = 'Choose at least one channel.';
      return;
    }
    const body = bodyOf({ name: form.elements.name.value, channels, days: form.elements.days.value, pictures: form.elements.pictures.checked }, SH.editing);
    SH.busy = true;
    try {
      if (SH.editing) {
        await api(at(SH.editing.id), json('PUT', body));
        byId('share-dialog').close();
        toast('Share saved');
      } else {
        const made = await api(PATH, json('POST', body));
        byId('share-dialog').close();
        showLink(made);
      }
      await load();
    } catch (error) {
      byId('share-form-error').textContent = error.message;
    } finally {
      SH.busy = false;
    }
  }

  /* ------------------------------------------------------------ the link, shown once */
  function showLink(made) {
    const link = !!made.link;
    byId('share-link-title').textContent = link ? `Link for ${made.name}` : `Code for ${made.name}`;
    byId('share-link-label').textContent = link ? 'Link' : 'Code';
    byId('share-link').value = link ? made.link : made.token;
    byId('share-link-how').textContent = link ? ''
      : `No public address is set, so there is no complete link. Viewers open the address of the read-only page followed by /# and this code (port ${SH.data?.port ?? 'of the read-only page'} on a single server).`;
    byId('share-copied').textContent = '';
    byId('share-link-dialog').showModal();
    byId('share-link').select();
  }
  async function copy() {
    const field = byId('share-link');
    field.select();
    let done = false;
    try {
      if (navigator.clipboard) {
        await navigator.clipboard.writeText(field.value);
        done = true;
      }
    } catch {
      /* refused: try the old way */
    }
    if (!done) done = document.execCommand('copy'); // plain http on another host has no clipboard API
    byId('share-copied').textContent = done ? 'Copied.' : 'Could not copy: the text is selected, copy it with the keyboard.';
  }
  function forgetLink() {
    byId('share-link').value = '';
  }

  /* ------------------------------------------------------------ reports */
  async function openPublish(share) {
    SH.publishing = share;
    const select = byId('share-run');
    select.innerHTML = '';
    byId('share-report-title').textContent = `Publish a report in ${share.name}`;
    byId('share-report-error').textContent = '';
    byId('share-report-submit').disabled = true;
    byId('share-report-dialog').showModal();
    try {
      const runs = finished((await api('/api/reports/runs?limit=30')).runs);
      select.innerHTML = runs.map((r) => `<option value="${h(r.id)}">${h([r.name, r.label, r.created ? fmtTime(r.created) : ''].filter(Boolean).join(' · '))}</option>`).join('');
      byId('share-report-submit').disabled = !runs.length;
      if (!runs.length) byId('share-report-error').textContent = 'There is no finished report yet. Make one on the Reports tab, of the shared channels only.';
    } catch (error) {
      byId('share-report-error').textContent = 'Reports could not be read: ' + error.message;
    }
  }
  async function publish(event) {
    event.preventDefault();
    const run_id = byId('share-run').value;
    if (!run_id || SH.busy) return;
    SH.busy = true;
    try {
      await api(at(SH.publishing.id) + '/reports', json('POST', { run_id }));
      byId('share-report-dialog').close();
      toast('Report published');
      await load();
    } catch (error) {
      byId('share-report-error').textContent = error.message;
    } finally {
      SH.busy = false;
    }
  }

  async function act(event) {
    const button = event.target.closest('[data-share-act]');
    if (!button) return;
    const share = SH.data.shares.find((s) => s.id === button.closest('[data-share]').dataset.share);
    const what = button.dataset.shareAct;
    if (what === 'edit') return openForm(share);
    if (what === 'publish') return openPublish(share);
    try {
      if (what === 'revoke') {
        if (!confirm(`Revoke the link of "${share.name}"? Everyone using it loses access at once. This cannot be undone.`)) return;
        await api(at(share.id), { method: 'DELETE' });
        toast('Link revoked');
      } else {
        await api(`${at(share.id)}/reports/${encodeURIComponent(button.dataset.run)}`, { method: 'DELETE' });
        toast('Report removed');
      }
      await load();
    } catch (error) {
      byId('share-error').textContent = error.message;
    }
  }

  let wired = false;
  function wire() {
    if (wired) return;
    wired = true;
    byId('share-new').onclick = () => openForm(null);
    byId('share-list').onclick = act;
    byId('share-form').onsubmit = save;
    byId('share-filter').oninput = filter;
    byId('share-all').onclick = () => select(true);
    byId('share-none').onclick = () => select(false);
    byId('share-channels').onchange = count;
    byId('share-copy').onclick = copy;
    // Escape must not throw the only copy of the link away
    byId('share-link-dialog').oncancel = (event) => event.preventDefault();
    byId('share-link-dialog').onclose = forgetLink;
    byId('share-link-done').onclick = () => byId('share-link-dialog').close();
    byId('share-report-form').onsubmit = publish;
    document.querySelectorAll('[data-share-close]').forEach((b) => (b.onclick = () => b.closest('dialog').close()));
  }

  globalThis.siShares = { load, bodyOf, cardHtml, finished, OFF_HTML };
})();
