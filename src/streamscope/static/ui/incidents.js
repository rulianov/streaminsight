// The Incidents page (2.7.0): /api/incidents, one incident with "I am on it" and notes, and which notification rules
// and webhooks get incident messages (/api/incident-messages). docs/design/incidents-contract.md. A server without them
// (404) says so on the page. Loaded before app.js.
(function (root) {
  'use strict';
  const PATH = '/api/incidents',
    MESSAGES = '/api/incident-messages',
    NAME_KEY = 'streaminsight.enteredName',
    LIMIT = 100,
    RETRY_MS = 300000;
  const RELATED = { interface: 'same network interface', sender: 'same sender', linked: 'linked channels' };
  const esc = (v) => root.siStatus.esc(v);
  const care = () => root.siCare;
  const badge = (v) => root.siStatus.badge(v);
  const span = (s) => root.siEpisodes.span(s);
  let app = { streams: () => [], fmtTime: (t) => String(t), now: () => Date.now() / 1000, openChannel() {} };
  const I = { filter: 'open', list: null, open: 0, id: null, doc: null, ok: null, askedAt: 0, request: 0, error: '' };

  /* ------------------------------------------------------------ pure parts */
  const relatedText = (incident) =>
    incident.channels.length > 1 && incident.related?.length
      ? `Possibly related: ${incident.related.map((r) => RELATED[r] || r).join(', ')}`
      : '';
  const lasted = (i, now) => span((i.closed || now) - i.started);
  const ownerText = (i, fmt) =>
    i.owner ? `${i.owner.name} (entered name) ${i.state === 'open' ? 'is' : 'was'} on it, since ${fmt(i.owner.at)}` : '';
  const statePill = (i) => `<span class="pill ${i.state === 'open' ? 'bad' : 'muted-pill'}">${i.state === 'open' ? 'Open' : 'Closed'}</span>`;
  function listHtml(incidents, filter, fmt, now) {
    if (!incidents.length)
      return `<p class="muted-text">${filter === 'open' ? 'No open incident.' : filter === 'closed' ? 'No closed incident.' : 'No incident yet.'}</p>`;
    return `<ul class="incident-list">${incidents
      .map((i) => {
        const names = i.channels.map((c) => c.name).join(', ');
        const extra = [relatedText(i), ownerText(i, fmt) || (i.state === 'open' ? 'Nobody is on it' : ''), i.note_count ? `${i.note_count} note${i.note_count > 1 ? 's' : ''}` : ''].filter(Boolean);
        return `<li><a class="incident-item incident-${esc(i.state === 'open' ? i.severity : 'closed')}" href="#incidents/${esc(i.id)}" data-incident="${esc(i.id)}">
<span class="incident-title"><b>#${esc(i.id)} ${esc(i.title)}</b> ${statePill(i)}</span>
<span>${esc(names)}</span>
<span class="muted-text">${i.state === 'open' ? 'Started' : 'From'} ${esc(fmt(i.started))} · ${i.state === 'open' ? 'for' : 'lasted'} ${esc(lasted(i, now))}</span>
<span class="muted-text">${extra.map(esc).join(' · ')}</span></a></li>`;
      })
      .join('')}</ul>`;
  }
  function factsHtml(i, fmt, now) {
    const related = relatedText(i);
    return `<p class="incident-title">${statePill(i)} ${badge(i.severity)}</p>
<p>Started ${esc(fmt(i.started))}${i.closed ? `, closed ${esc(fmt(i.closed))} (lasted ${esc(lasted(i, now))})` : `, for ${esc(lasted(i, now))}`}.
${i.state === 'open' ? 'It closes by itself when every channel has been OK for 5 minutes.' : ''}</p>${related ? `<p><b>${esc(related)}</b></p>` : ''}`;
  }
  function ownerHtml(i, fmt, typed) {
    const who = i.owner ? `<p><b>${esc(ownerText(i, fmt))}</b></p>` : `<p>${i.state === 'open' ? 'Nobody is on it.' : 'Nobody took it.'}</p>`;
    if (i.state !== 'open') return who;
    return `${who}<form class="incident-own" data-own autocomplete="off"><label>Your name<input name="name" required maxlength="60" value="${esc(typed)}" data-key="own-name"></label>
<button class="primary" data-key="own">${i.owner ? 'Take it over' : 'I am on it'}</button>
${i.owner ? '<button type="button" data-release data-key="release">Release</button>' : ''}</form>
<p class="muted-text">There is no sign-in: the name is shown as typed, to everyone.</p>`;
  }
  // `actions(channel)` gives the mute and evidence buttons of a channel that still exists.
  function channelsHtml(i, fmt, actions) {
    return `<ul class="care-list incident-channels">${i.channels
      .map((c) => {
        const where = [c.interface ? `interface ${c.interface}` : '', c.sender ? `sender ${c.sender}` : ''].filter(Boolean).join(', ');
        return `<li><div><p class="incident-title"><button type="button" class="link" data-channel="${esc(c.id)}" data-key="ch-${esc(c.id)}">${esc(c.name)}</button> ${badge(c.state)}</p>
<p>${esc(c.sentence || 'Problem')}${c.state === 'ok' && c.ok_since ? `; OK again since ${esc(fmt(c.ok_since))}` : ''}</p>
<p class="muted-text">Fault began ${esc(fmt(c.began))}${where ? ` · ${esc(where)}` : ''}</p></div>
<div class="share-buttons">${actions(c)}</div></li>`;
      })
      .join('')}</ul>`;
  }
  const notesHtml = (notes, fmt) =>
    notes.length
      ? `<ul class="care-list">${notes
          .map((n) => `<li><div><p class="incident-note">${esc(n.text)}</p><p class="muted-text">${n.name ? `${esc(n.name)} (entered name)` : 'No name'} · ${esc(fmt(n.at))}</p></div></li>`)
          .join('')}</ul>`
      : '<p class="muted-text">No notes yet.</p>';
  // The answer of a refused action.
  function answerText(r, what) {
    if (r.status === 409) return 'The incident is closed, so nobody can take it now.';
    if (r.status === 404) return r.data?.error === 'unknown incident' ? 'This incident is no longer stored.' : 'Incidents are not available on this server yet.';
    return care().problem(r, what);
  }

  /* ------------------------------------------------------------ the page */
  const $ = (id) => root.document.getElementById(id);
  const remembered = () => {
    try {
      return root.localStorage.getItem(NAME_KEY) || '';
    } catch {
      return '';
    }
  };
  const remember = (name) => {
    try {
      root.localStorage.setItem(NAME_KEY, name);
    } catch {
      /* storage blocked: the name is typed again next time */
    }
  };
  const gone = (r) => r.status === 405 || r.status === 501 || (r.status === 404 && r.data?.error !== 'unknown incident');

  // Unchanged parts are left alone; in a changed part the focus and a typed name stay.
  function fill(el, html) {
    if (el.siHtml === html) return;
    const active = el.contains(root.document.activeElement) ? { ...root.document.activeElement.dataset } : null;
    const typed = el.querySelector('[data-own] input');
    const value = typed && typed.value !== typed.defaultValue ? typed.value : null;
    el.innerHTML = el.siHtml = html;
    if (value !== null) {
      const next = el.querySelector('[data-own] input');
      if (next) next.value = value;
    }
    if (!active) return;
    const again = [...el.querySelectorAll('[data-key], [data-incident]')].find(
      (e) => (active.key && e.dataset.key === active.key) || (active.incident && e.dataset.incident === active.incident),
    );
    again?.focus({ preventScroll: true });
  }
  function channelActions(c) {
    const s = app.streams().find((x) => x.id === c.id);
    if (!s) return '<span class="muted-text">This channel was deleted.</span>';
    const muted = care().muteOf(c.id, app.now());
    const name = esc(c.name),
      act = muted ? 'unmute' : 'mute';
    return `${care().state.muteOk ? `<button type="button" data-${act}="${esc(c.id)}" data-key="mute-${esc(c.id)}" aria-label="${muted ? 'Unmute' : 'Mute'} ${name}">${muted ? 'Unmute' : 'Mute…'}</button>` : ''}${care().state.evidenceOk && s.status !== 'disabled' ? `<button type="button" data-incident-evidence="${esc(c.id)}" data-key="ev-${esc(c.id)}" aria-label="Save evidence of ${name}">Save evidence</button>` : ''}${muted ? `<span class="muted-text">Messages muted until ${esc(app.fmtTime(muted.end))}</span>` : ''}`;
  }
  function paintBadge() {
    const e = $('incident-count');
    if (!e) return;
    e.textContent = I.open;
    e.classList.toggle('hidden', !I.ok || !I.open);
    e.classList.toggle('badge-hot', I.open > 0);
    e.setAttribute('aria-label', `${I.open} open incidents`);
  }
  function paint() {
    if (!root.document || !$('incidents')) return;
    paintBadge();
    const one = I.id !== null;
    $('incident-toolbar').classList.toggle('hidden', one || I.ok === false);
    $('incident-list').classList.toggle('hidden', one || I.ok === false);
    $('incident-detail').classList.toggle('hidden', !one || I.ok === false);
    $('incident-error').textContent = I.ok === false ? 'Incidents are not available on this server yet.' : I.error;
    if (I.ok === false) return;
    const now = app.now();
    if (!one) {
      for (const b of root.document.querySelectorAll('#incident-filter button')) {
        const on = b.dataset.state === I.filter;
        b.classList.toggle('active', on);
        b.setAttribute('aria-pressed', String(on));
      }
      fill($('incident-list'), I.list ? listHtml(I.list, I.filter, app.fmtTime, now) : I.error ? '' : '<p class="muted-text">Loading…</p>');
      return;
    }
    const d = I.doc;
    $('incident-body').classList.toggle('hidden', !d);
    $('incident-title').textContent = d ? `#${d.id} ${d.title}` : `Incident #${I.id}`;
    if (!d) return;
    fill($('incident-facts'), factsHtml(d, app.fmtTime, now));
    fill($('incident-owner'), ownerHtml(d, app.fmtTime, remembered()));
    fill($('incident-channels'), channelsHtml(d, app.fmtTime, channelActions));
    const name = (id) => app.streams().find((s) => s.id === id)?.name || d.channels.find((c) => c.id === id)?.name || id;
    fill($('incident-links'), d.links?.length ? `<h3>Linked channels</h3>${root.siLinks.verdictsHtml(d.links, name)}` : '');
    fill($('incident-notes'), notesHtml(d.notes || [], app.fmtTime));
  }
  // A late answer must not undo a newer one.
  function take(doc) {
    if (doc.id !== I.id || (I.doc && doc.revision < I.doc.revision)) return;
    I.doc = doc;
  }
  async function load(fetcher) {
    const mine = ++I.request;
    const onPage = !!root.document?.getElementById('incidents')?.classList.contains('active');
    const id = onPage ? I.id : null;
    const listed = onPage && id === null;
    const [list, one] = await Promise.all([
      care().request('GET', `${PATH}?state=${listed ? I.filter : 'open'}&limit=${listed ? LIMIT : 1}`, undefined, fetcher),
      id !== null ? care().request('GET', `${PATH}/${encodeURIComponent(id)}`, undefined, fetcher) : null,
    ]);
    if (mine !== I.request) return;
    I.askedAt = Date.now();
    I.error = '';
    if (list.ok && Array.isArray(list.data.incidents)) {
      I.ok = true;
      I.open = list.data.open || 0;
      if (listed) I.list = list.data.incidents;
    } else if (gone(list)) I.ok = false;
    else if (onPage) I.error = `${care().problem(list, 'The incidents could not be read')}. What is shown may be out of date.`;
    if (one) {
      if (one.ok && one.data.channels) take(one.data);
      else if (one.status === 404) [I.doc, I.error] = [null, answerText(one, '')];
      else I.error = `${care().problem(one, 'The incident could not be read')}. What is shown may be out of date.`;
    }
    paint();
  }
  // Called at every status refresh: the number in the menu always, the page while it is shown.
  async function tick() {
    if (I.ok === false && Date.now() - I.askedAt < RETRY_MS) return;
    await load();
  }
  function select(id) {
    I.id = id;
    I.doc = null;
    I.error = '';
    const form = $('incident-note');
    if (form) {
      form.reset();
      form.elements.name.value = remembered();
      $('incident-note-status').textContent = '';
      $('incident-action-status').textContent = '';
    }
  }
  async function open(value) {
    const id = Number(value);
    if (!Number.isInteger(id) || id < 1) return;
    select(id);
    root.history.replaceState(null, '', `#incidents/${id}`);
    paint();
    $('incident-back').focus({ preventScroll: true });
    root.scrollTo(0, 0);
    await load();
  }
  function back() {
    const from = I.id;
    select(null);
    root.history.replaceState(null, '', '#incidents');
    paint();
    $('incident-list').querySelector(`[data-incident="${from}"]`)?.focus();
    load();
  }
  // The page was opened from the menu: the list.
  function show() {
    select(null);
    paint();
    care().refresh([]);
    load();
  }

  async function send(path, body, out, what) {
    const id = I.id;
    const r = await care().request('POST', `${PATH}/${encodeURIComponent(id)}/${path}`, body);
    if (id !== I.id) return false;
    out.textContent = r.ok ? '' : answerText(r, what);
    if (r.ok) take(r.data);
    paint();
    if (!r.ok) await load();
    return r.ok;
  }
  async function own(name) {
    const out = $('incident-action-status');
    if (await send('own', { name }, out, 'Not saved')) {
      if (name) remember(name);
      const noteName = $('incident-note').elements.name;
      if (name && !noteName.value) noteName.value = name;
      out.textContent = name ? 'Saved: you are shown as on it.' : 'Released.';
      $('incident-owner').querySelector('[data-key="own"]')?.focus();
    }
  }
  async function addNote(event) {
    event.preventDefault();
    const f = event.target.elements,
      out = $('incident-note-status'),
      text = f.text.value.trim(),
      name = f.name.value.trim();
    if (!text) return (out.textContent = 'Write the note first.');
    const button = event.target.querySelector('button.primary');
    button.disabled = true;
    const saved = await send('notes', name ? { text, name } : { text }, out, 'The note was not saved');
    button.disabled = false;
    if (saved) {
      if (name) remember(name);
      f.text.value = '';
      out.textContent = 'Note added.';
    }
  }
  function click(event) {
    const t = event.target.closest('button, a');
    if (!t) return;
    const d = t.dataset;
    if (d.incident) {
      if (event.ctrlKey || event.metaKey || event.shiftKey) return;
      event.preventDefault();
      open(d.incident);
    } else if (d.state) {
      I.filter = d.state;
      I.list = null;
      paint();
      load();
    } else if (t.id === 'incident-back') back();
    else if (d.release !== undefined) own('');
    else if (d.channel) app.openChannel(d.channel);
    else if (d.mute) care().openMute(d.mute);
    else if (d.unmute) care().unmute(d.unmute);
    else if (d.incidentEvidence) care().openEvidence(d.incidentEvidence, true);
  }

  /* ------------------------------------------------------------ Notifications > Incident messages */
  const M = { rules: [], webhooks: [], dirty: false };
  const choice = (kind, item, on) =>
    `<label class="share-check"><input type="checkbox" name="${kind}" value="${esc(item.id)}"${on ? ' checked' : ''}> <span>${esc(item.name)}</span></label>`;
  function messagesHtml(saved, rules, webhooks) {
    const list = (kind, title, items, none) =>
      `<fieldset class="share-pick"><legend>${title}</legend>${items.map((x) => choice(kind, x, saved[kind]?.includes(x.id))).join('') || `<p class="muted-text">${none}</p>`}</fieldset>`;
    return `${list('rules', 'Notification rules', rules, 'No rule yet.')}${list('webhooks', 'Webhooks', webhooks, 'No webhook yet.')}`;
  }
  // Only what still exists is sent back.
  const messagesBody = (chosen, rules, webhooks) => ({
    rules: rules.map((r) => r.id).filter((id) => chosen.rules.includes(id)),
    webhooks: webhooks.map((w) => w.id).filter((id) => chosen.webhooks.includes(id)),
  });
  const chosen = () => {
    const pick = (kind) => [...$('incident-messages-form').querySelectorAll(`input[name=${kind}]:checked`)].map((x) => x.value);
    return { rules: pick('rules'), webhooks: pick('webhooks') };
  };
  async function loadMessages(fetcher) {
    const panel = root.document?.getElementById('incident-messages');
    if (!panel || M.dirty) return;
    const get = (path) => care().request('GET', path, undefined, fetcher);
    const saved = await get(MESSAGES);
    if (!saved.ok || !Array.isArray(saved.data.rules)) {
      if (gone(saved)) panel.classList.add('hidden');
      return;
    }
    const [settings, hooks] = await Promise.all([get('/api/notifications'), get('/api/webhooks')]);
    // without both lists a save would drop what is stored; ticks made meanwhile are kept
    if (M.dirty || !settings.ok || !(hooks.ok || hooks.status === 404)) return;
    M.rules = settings.data.settings?.rules || [];
    M.webhooks = hooks.data?.webhooks || [];
    panel.classList.remove('hidden');
    fill($('incident-messages-lists'), messagesHtml(saved.data, M.rules, M.webhooks));
  }
  async function saveMessages(event) {
    event.preventDefault();
    const out = $('incident-messages-status'),
      button = event.target.querySelector('button.primary');
    button.disabled = true;
    const r = await care().request('PUT', MESSAGES, messagesBody(chosen(), M.rules, M.webhooks));
    button.disabled = false;
    out.textContent = r.ok ? 'Saved.' : care().problem(r, 'Not saved');
    if (!r.ok) return;
    M.dirty = false;
    $('incident-messages-lists').siHtml = null;
    await loadMessages();
  }

  function init(hooks) {
    app = { ...app, ...hooks };
    if (!root.document || !$('incidents')) return;
    $('incidents').addEventListener('click', click);
    $('incidents').addEventListener('submit', (e) => {
      if (e.target.dataset.own === undefined) return;
      e.preventDefault();
      const name = e.target.elements.name.value.trim();
      if (name) own(name);
    });
    $('incident-note').addEventListener('submit', addNote);
    const form = $('incident-messages-form');
    form.onsubmit = saveMessages;
    form.onchange = () => {
      M.dirty = true;
      $('incident-messages-status').textContent = 'Not saved yet.';
    };
  }

  root.siViews = root.siViews || {};
  root.siViews.incidents = { show };
  root.siIncidents = {
    state: I, init, tick, load, open, paint, loadMessages,
    relatedText, ownerText, listHtml, factsHtml, ownerHtml, channelsHtml, notesHtml, answerText, messagesHtml, messagesBody,
  };
})(typeof window === 'undefined' ? globalThis : window);
