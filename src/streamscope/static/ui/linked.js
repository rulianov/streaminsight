// Linked channels and ad marker supervision (2.7.0): the `links` and `markers` of PUT /api/channel-settings/{id},
// /api/channel-links, /api/channel-markers and /api/scte35/watch (docs/design/incidents-contract.md).
// A server without them (404) offers neither. Loaded before app.js.
(function (root) {
  'use strict';
  const RELATIONS = { backup: 'is the backup of this channel', downstream: 'is the same channel, measured later' };
  const MARKERS = [
    ['no_marker_h', 'No marker for', 'hours', 1, 168],
    ['no_return_s', 'Break not ended after', 'seconds', 10, 86400],
    ['overrun_s', 'Break longer than announced by', 'seconds', 1, 3600],
  ];
  const MAX_LINKS = 8;
  const esc = (v) => root.siStatus.esc(v);
  const care = () => root.siCare;
  const state = { links: null, linksAt: 0, linksOk: null, markers: null, markersOk: null, watch: null, watchOk: null };
  let app = { streams: () => [], fmtTime: (t) => String(t), toast() {}, changed() {} };
  const gone = (r) => r.status === 404 || r.status === 405 || r.status === 501;

  /* ------------------------------------------------------------ pure parts */
  // {id: {name, state}} from the items of /api/status; an item without `channel` counts as not monitored.
  const statesOf = (streams) =>
    Object.fromEntries(streams.map((s) => [s.id, { name: s.name || s.id, state: s.channel?.state || 'not_monitored' }]));
  // The same table as incidents.compare_links (status only, not content). `rows`: [{stream_id, other, relation}].
  function compare(rows, states, only = null) {
    const out = [];
    const bad = { ok: false, down: true, degraded: true };
    for (const { stream_id, other, relation } of rows) {
      const a = states[stream_id],
        b = states[other];
      if (other === stream_id || !a || !b || (only && !only.includes(stream_id) && !only.includes(other))) continue;
      const x = bad[a.state],
        y = bad[b.state];
      let verdict, text;
      if (x === undefined || y === undefined) [verdict, text] = ['unknown', 'One of the two is not monitored'];
      else if (relation === 'backup')
        [verdict, text] = !x && !y ? ['both_ok', 'Main and backup good']
          : x && !y ? ['main_bad', 'Main bad, backup good']
          : !x ? ['backup_bad', 'Main good, backup bad']
          : ['both_bad', 'Main and backup both bad'];
      else
        [verdict, text] = !x && !y ? ['both_ok', 'Good at both points']
          : x && y ? ['fault_at_or_before', `The fault starts at or before ${a.name}`]
          : y ? ['fault_between', `The fault starts between ${a.name} and ${b.name}`]
          : ['only_earlier_bad', `Bad at ${a.name}, good at ${b.name}`];
      out.push({ stream_id, other, relation, verdict, text });
    }
    return out;
  }
  const tone = (verdict) => (verdict === 'both_ok' ? 'ok' : verdict === 'unknown' ? 'unknown' : 'bad');
  const pair = (l, nameOf) =>
    l.relation === 'backup'
      ? `${nameOf(l.stream_id)} (main) and ${nameOf(l.other)} (backup)`
      : `${nameOf(l.stream_id)}, then ${nameOf(l.other)}`;
  const verdictsHtml = (list, nameOf) =>
    `<ul class="link-verdicts">${list
      .map((l) => `<li class="link-${tone(l.verdict)}"><b>${esc(l.text)}</b> <span class="muted-text">${esc(pair(l, nameOf))}</span></li>`)
      .join('')}</ul>`;
  // Under the status sentence of a card: only when a linked pair is not simply good.
  function noteHtml(id, rows, streams) {
    const states = statesOf(streams);
    return compare(rows || [], states, [id])
      .filter((l) => tone(l.verdict) === 'bad')
      .map((l) => {
        const other = states[l.stream_id === id ? l.other : l.stream_id].name;
        return `<p class="ch-linked"><b>${esc(l.text)}</b> (linked: ${esc(other)})</p>`;
      })
      .join('');
  }
  // What the form holds -> the value of `links`; a string explains what is wrong.
  function linksValue(id, rows, inbound) {
    const items = rows.filter((r) => r.stream_id);
    const seen = new Set();
    for (const r of items) {
      if (r.stream_id === id) return 'A channel cannot be linked to itself.';
      if (seen.has(r.stream_id)) return 'Each channel can be linked once.';
      if (inbound.includes(r.stream_id)) return 'These two are already linked: the link is saved on the other channel. Change it there.';
      seen.add(r.stream_id);
    }
    if (items.length > MAX_LINKS) return `At most ${MAX_LINKS} links.`;
    return { links: items.length ? { items: items.map(({ stream_id, relation }) => ({ stream_id, relation })) } : null };
  }
  // {no_marker_h: "6", ...} -> the value of `markers` (empty = off); a string explains what is wrong.
  function markersValue(form) {
    const out = {};
    for (const [key, label, unit, low, high] of MARKERS) {
      const text = String(form[key] ?? '').trim();
      const n = Number(text);
      if (text && !(Number.isInteger(n) && n >= low && n <= high))
        return `“${label}” is a whole number of ${unit} from ${low} to ${high}, or empty.`;
      out[key] = text ? n : null;
    }
    return { markers: Object.values(out).some((v) => v !== null) ? out : null };
  }
  const checksText = (m) =>
    MARKERS.filter(([key]) => m?.[key] != null)
      .map(([key, label, unit]) => `${label.toLowerCase()} ${m[key]} ${unit}`)
      .join('; ') || 'none';
  function watchHtml(channels, nameOf, fmt) {
    if (!channels.length) return '<p class="muted-text">No channel has a check switched on.</p>';
    return `<div class="share-list">${channels
      .map((c) => {
        const running = c.break
          ? `A break is running since ${esc(fmt(c.break.since))}${c.break.announced_s != null ? `, announced ${esc(Math.round(c.break.announced_s))} s` : ''}.`
          : 'No break is running.';
        const bad = !!c.alarms?.length;
        return `<article class="share-card"><h4>${esc(nameOf(c.stream_id))} <span class="pill ${bad ? 'bad' : 'ok'}">${bad ? 'Warning' : 'No warning'}</span></h4>
${(c.alarms || []).map((a) => `<p class="nt-bad">${esc(a.text)} <span class="muted-text">(since ${esc(fmt(a.since))})</span></p>`).join('')}
<p>Last marker: ${c.last_marker_at ? esc(fmt(c.last_marker_at)) : 'none since watching started'}. ${running}</p>
<p class="muted-text">Checks: ${esc(checksText(c.markers))}. Watched since ${esc(fmt(c.watched_since))}.</p>
<div class="share-buttons"><button type="button" data-markers="${esc(c.stream_id)}" aria-label="${esc(`Change the checks of ${nameOf(c.stream_id)}`)}">Change checks</button></div></article>`;
      })
      .join('')}</div>`;
  }

  /* ------------------------------------------------------------ data */
  const nameOf = (id) => app.streams().find((s) => s.id === id)?.name || id;
  async function loadLinks(fetcher) {
    const r = await care().request('GET', '/api/channel-links', undefined, fetcher);
    state.linksAt = Date.now();
    if (r.ok && Array.isArray(r.data.links)) [state.links, state.linksOk] = [r.data.links, true];
    else if (gone(r)) [state.links, state.linksOk] = [null, false];
    return state.links;
  }
  async function loadMarkers(fetcher) {
    const r = await care().request('GET', '/api/channel-markers', undefined, fetcher);
    if (r.ok && r.data.markers) [state.markers, state.markersOk] = [r.data.markers, true];
    else if (gone(r)) [state.markers, state.markersOk] = [null, false];
  }
  const cardNote = (id) => (state.links ? noteHtml(id, state.links, app.streams()) : '');

  /* ---- the channel details: "Linked channels" and "Ad marker checks" ---- */
  function detailHtml(id) {
    let html = '';
    if (state.linksOk) {
      const list = compare(state.links, statesOf(app.streams()), [id]);
      html += `<h3>Linked channels</h3>${list.length ? verdictsHtml(list, nameOf) : '<p class="muted-text">Not linked to another channel.</p>'}
<p><button type="button" data-links="${esc(id)}">Edit links…</button></p>`;
    }
    if (state.markersOk)
      html += `<h3>Ad marker checks</h3><p class="muted-text">${esc(checksText(state.markers[id]))}</p>
<p><button type="button" data-markers="${esc(id)}">Edit ad marker checks…</button></p>`;
    return html;
  }
  async function mountDetail(box, id) {
    if (!box) return;
    const fill = () => {
      box.innerHTML = detailHtml(id);
    };
    box.dataset.id = id;
    fill();
    await Promise.all([loadLinks(), loadMarkers()]);
    if (box.dataset.id === id) fill();
  }

  /* ---- the dialogs (in the care dialog) ---- */
  const body = () => root.document.getElementById('care-body');
  async function settingsOf(id) {
    const r = await care().request('GET', '/api/channel-settings/' + encodeURIComponent(id));
    return r.ok && r.data.settings ? { known: r.data } : { message: care().problem(r, 'The saved settings could not be read') };
  }
  // One PUT with the revision that was shown. 409: the other person's version becomes the shown one.
  async function put(id, revision, settings, fetcher) {
    const r = await care().request('PUT', '/api/channel-settings/' + encodeURIComponent(id), { revision, settings }, fetcher);
    // the contacts kept by ui/care.js carry the old revision now
    if (r.ok || r.status === 409) care().state.contacts.delete(id);
    if (r.ok) return { saved: true };
    if (r.status === 409 && r.data?.settings)
      return { saved: false, known: r.data, message: 'Someone else changed this channel. Their version is shown now: make your change again and save.' };
    return { saved: false, message: care().problem(r, 'Could not save') };
  }
  function wireSave(form, id, revision, read, done, redraw) {
    form.onsubmit = async (e) => {
      e.preventDefault();
      const alert = form.querySelector('[role=alert]');
      const value = read();
      if (typeof value === 'string') return (alert.textContent = value);
      const button = form.querySelector('button.primary');
      button.disabled = true;
      const out = await put(id, revision, value);
      button.disabled = false;
      if (!form.isConnected) return;
      if (out.saved) {
        root.document.getElementById('care-dialog').close();
        app.toast(done);
        await Promise.all([loadLinks(), loadMarkers()]);
        loadWatch();
        return app.changed();
      }
      if (out.known) redraw(out.known);
      body().querySelector('[role=alert]').textContent = out.message;
    };
  }
  const actions = (label) =>
    `<p class="nt-bad" role="alert"></p><div class="dialog-actions"><button type="button" data-care-close>Cancel</button><button class="primary">${label}</button></div>`;
  function linkRow(id, link, n) {
    const others = app.streams().filter((s) => s.id !== id);
    if (link.stream_id && !others.some((s) => s.id === link.stream_id)) others.push({ id: link.stream_id, name: `${link.stream_id} (deleted)` });
    return `<fieldset class="link-row"><legend>Link ${n}</legend>
<label>Channel<select name="other"><option value="">None</option>${others.map((s) => `<option value="${esc(s.id)}"${s.id === link.stream_id ? ' selected' : ''}>${esc(s.name)}</option>`).join('')}</select></label>
<label>That channel<select name="relation">${Object.entries(RELATIONS).map(([k, v]) => `<option value="${k}"${k === link.relation ? ' selected' : ''}>${v}</option>`).join('')}</select></label>
<button type="button" data-link-remove>Remove link ${n}</button></fieldset>`;
  }
  function drawLinks(id, known) {
    const items = known.settings.links?.items || [];
    const inbound = (state.links || []).filter((l) => l.other === id);
    body().innerHTML = `<form id="links-form" autocomplete="off"><p>Link the same content on another channel: its backup, or a later point of the same path. The two are compared by status only, not by picture or sound. Linked channels that fail together join one incident.</p>
${inbound.length ? `<p>Saved on the other channel:</p><ul class="care-list">${inbound.map((l) => `<li><span>${esc(nameOf(id))} is ${l.relation === 'backup' ? 'the backup of' : 'measured after'} ${esc(nameOf(l.stream_id))}</span><button type="button" data-links="${esc(l.stream_id)}">Edit there</button></li>`).join('')}</ul>` : ''}
<div id="link-rows">${(items.length ? items : [{}]).map((l, i) => linkRow(id, l, i + 1)).join('')}</div>
<button type="button" data-link-add>Add another link</button>
${actions('Save links')}</form>`;
    const form = root.document.getElementById('links-form'),
      rows = root.document.getElementById('link-rows');
    form.addEventListener('click', (e) => {
      if (e.target.closest('[data-link-remove]')) e.target.closest('.link-row').remove();
      if (e.target.closest('[data-link-add]') && rows.children.length < MAX_LINKS) {
        rows.insertAdjacentHTML('beforeend', linkRow(id, {}, rows.children.length + 1));
        rows.lastElementChild.querySelector('select').focus();
      }
    });
    const read = () =>
      linksValue(
        id,
        [...rows.querySelectorAll('.link-row')].map((f) => ({ stream_id: f.querySelector('[name=other]').value, relation: f.querySelector('[name=relation]').value })),
        inbound.map((l) => l.stream_id),
      );
    wireSave(form, id, known.revision, read, 'Links saved', (next) => drawLinks(id, next));
  }
  function drawMarkers(id, known) {
    const m = known.settings.markers || {};
    body().innerHTML = `<form id="markers-form" autocomplete="off" novalidate><p>Warnings about the advertisement markers (SCTE-35) of this channel. They never change its status. Leave a field empty to switch that check off.</p>
${MARKERS.map(([key, label, unit, low, high]) => `<label>${label} (${unit})<input type="number" name="${key}" min="${low}" max="${high}" step="1" value="${esc(m[key] ?? '')}" placeholder="off"></label>`).join('')}
${actions('Save checks')}</form>`;
    const form = root.document.getElementById('markers-form');
    const read = () =>
      markersValue(Object.fromEntries(MARKERS.map(([key]) => [key, form.elements[key].validity.badInput ? '?' : form.elements[key].value])));
    wireSave(form, id, known.revision, read, 'Ad marker checks saved', (next) => drawMarkers(id, next));
  }
  async function openEditor(kind, id) {
    const session = care().open(`${kind === 'links' ? 'Linked channels' : 'Ad marker checks'} · ${nameOf(id)}`, '<p class="muted-text">Loading…</p>');
    const [out] = await Promise.all([settingsOf(id), kind === 'links' ? loadLinks() : null]);
    if (!care().current(session)) return;
    if (!out.known) return (body().innerHTML = `<p class="nt-bad">${esc(out.message)}</p>`);
    (kind === 'links' ? drawLinks : drawMarkers)(id, out.known);
  }

  /* ---- the supervision on the "Ad markers" page ---- */
  async function loadWatch(fetcher) {
    const panel = root.document?.getElementById('marker-watch');
    if (!panel) return;
    const r = await care().request('GET', '/api/scte35/watch', undefined, fetcher);
    if (r.ok && Array.isArray(r.data.channels)) [state.watch, state.watchOk] = [r.data.channels, true];
    else if (gone(r)) [state.watch, state.watchOk] = [null, false];
    panel.classList.toggle('hidden', !state.watchOk);
    if (!state.watchOk) return;
    const list = root.document.getElementById('marker-watch-list');
    const html = watchHtml(state.watch, nameOf, app.fmtTime);
    // unchanged content is left alone, so the keyboard focus stays
    if (list.siHtml !== html) list.innerHTML = list.siHtml = html;
    const select = root.document.getElementById('marker-watch-add');
    const watched = new Set(state.watch.map((c) => c.stream_id));
    const options = `<option value="">Choose a channel</option>${app.streams().filter((s) => !watched.has(s.id)).map((s) => `<option value="${esc(s.id)}">${esc(s.name)}</option>`).join('')}`;
    if (select.siHtml !== options && root.document.activeElement !== select) select.innerHTML = select.siHtml = options;
  }

  // Called at every status refresh with the id of the view that is shown.
  async function tick(view) {
    if (view === 'scte35') await loadWatch();
    // links change seldom; the verdicts follow the status at every refresh
    if (Date.now() - state.linksAt > (state.linksOk === false ? 300000 : 30000)) {
      const before = JSON.stringify(state.links);
      await loadLinks();
      if (before !== JSON.stringify(state.links)) app.changed();
    }
  }

  function init(hooks) {
    app = { ...app, ...hooks };
    const doc = root.document;
    if (!doc) return;
    doc.addEventListener('click', (ev) => {
      const t = ev.target.closest?.('[data-links], [data-markers]');
      if (!t) return;
      ev.preventDefault();
      const detail = doc.getElementById('stream-detail');
      if (detail?.open) detail.close();
      if (t.dataset.links) openEditor('links', t.dataset.links);
      else openEditor('markers', t.dataset.markers);
    });
    const add = doc.getElementById('marker-watch-add');
    if (add)
      add.onchange = () => {
        if (add.value) openEditor('markers', add.value);
        add.value = '';
      };
    loadLinks().then(() => app.changed());
  }

  root.siLinks = {
    state, init, tick, compare, statesOf, noteHtml, verdictsHtml, linksValue, markersValue, checksText, watchHtml,
    cardNote, detailHtml, mountDetail, loadLinks, loadWatch, openEditor, put,
  };
})(typeof window === 'undefined' ? globalThis : window);
