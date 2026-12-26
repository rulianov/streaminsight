'use strict';
// The read-only page. The token is the part of the link after "#": it is sent only in a request header.
// All text goes in through textContent.
(() => {
  const $ = (id) => document.getElementById(id);
  const token = location.hash.slice(1);
  const STATES = { ok: 'OK', degraded: 'Degraded', down: 'Down', not_monitored: 'Not monitored' };
  const cards = new Map();
  let gone = false, pictures = false;

  const el = (tag, text, cls) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (cls) node.className = cls;
    return node;
  };

  function duration(seconds) {
    const s = Math.max(0, Math.round(seconds));
    if (s < 120) return `${s} s`;
    if (s < 7200) return `${Math.floor(s / 60)} min`;
    if (s < 172800) return `${Math.floor(s / 3600)} h`;
    return `${Math.floor(s / 86400)} days`;
  }

  function stop(text) {
    gone = true;
    $('channels').replaceChildren();
    $('reports').hidden = true;
    $('updated').textContent = '';
    $('message').textContent = text;
    $('message').hidden = false;
  }

  async function get(path) {
    const response = await fetch(path, { headers: { Authorization: `Bearer ${token}` }, cache: 'no-store' });
    if (response.status === 404 && !path.includes('/channels/') && !path.includes('/reports/')) {
      stop('This link does not work. It may have expired or been withdrawn.');
    }
    if (!response.ok) throw new Error(`HTTP ${response.status}`);
    return response;
  }

  function card(channel) {
    let c = cards.get(channel.key);
    if (c) return c;
    const item = el('li');
    const name = el('h3');
    const image = el('img');
    const state = el('p', '', 'state');
    const sentence = el('p');
    const bar = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    bar.setAttribute('class', 'history');
    bar.setAttribute('viewBox', '0 0 1000 10');
    bar.setAttribute('preserveAspectRatio', 'none');
    bar.setAttribute('role', 'img');
    item.append(name, image, state, sentence, bar);
    c = { item, name, image, state, sentence, bar, url: '' };
    cards.set(channel.key, c);
    return c;
  }

  async function overview() {
    const data = await (await get('api/share')).json();
    pictures = data.pictures;
    $('title').textContent = data.name;
    document.title = data.name;
    const list = data.channels.map((channel) => {
      const c = card(channel);
      c.item.className = `channel ${channel.state}`;
      c.name.textContent = channel.name;
      c.state.textContent = STATES[channel.state] || STATES.not_monitored;
      // the time the trouble started, in the viewer's own time zone
      c.sentence.textContent = channel.since && channel.state !== 'ok'
        ? `${channel.sentence} (since ${new Date(channel.since * 1000).toLocaleString()})` : channel.sentence;
      c.image.alt = `Picture of ${channel.name}`;
      return c.item;
    });
    const same = list.length === $('channels').children.length && list.every((n, i) => $('channels').children[i] === n);
    if (!same) $('channels').replaceChildren(...list);
    reports(data.reports);
    $('message').hidden = true;
    $('updated').textContent = `Updated ${new Date().toLocaleTimeString()}. Link valid until `
      + `${new Date(data.expires * 1000).toLocaleDateString()}.`;
  }

  // the history bar in words: trouble of every kind, not only Down
  const TIMES = [['down', 'down'], ['degraded', 'degraded'], ['unknown', 'no data']];

  async function history() {
    const data = await (await get(`api/share/history?hours=${$('hours').value}`)).json();
    const span = data.until - data.since;
    for (const [key, c] of cards) {
      const pieces = data.channels[key] || [];
      const total = {};
      c.bar.replaceChildren(...pieces.map(([start, end, state]) => {
        total[state] = (total[state] || 0) + end - start;
        const rect = document.createElementNS('http://www.w3.org/2000/svg', 'rect');
        rect.setAttribute('class', state);
        rect.setAttribute('x', ((start - data.since) / span) * 1000);
        rect.setAttribute('width', ((end - start) / span) * 1000);
        rect.setAttribute('height', 10);
        return rect;
      }));
      c.bar.setAttribute('aria-label', pieces.length
        ? `History of ${data.hours} hours: ${TIMES.map(([state, word]) => `${word} for ${duration(total[state] || 0)}`).join(', ')}`
        : 'No history');
    }
  }

  async function picture() {
    if (!pictures) return;
    for (const [key, c] of cards) {
      if (gone || !c.item.isConnected) continue;
      try {
        const response = await get(`api/share/channels/${key}/picture`);
        if (response.status !== 200) continue;
        const url = URL.createObjectURL(await response.blob());
        c.image.src = url;
        if (c.url) URL.revokeObjectURL(c.url);
        c.url = url;
      } catch { /* the next round tries again */ }
    }
  }

  function reports(items) {
    $('reports').hidden = !items.length;
    const key = JSON.stringify(items);
    if ($('report-list').dataset.key === key) return;
    $('report-list').dataset.key = key;
    $('report').replaceChildren();
    $('report-list').replaceChildren(...items.map((item) => {
      const li = el('li');
      const button = el('button', `${item.name}: ${item.period}`);
      button.type = 'button';
      button.addEventListener('click', () => report(item.id).catch(() => {
        $('report').replaceChildren(el('p', 'This report cannot be shown now.'));
      }));
      li.append(button);
      return li;
    }));
  }

  async function report(id) {
    const page = await (await get(`api/share/reports/${id}`)).json();
    const when = (t) => (t ? new Date(t * 1000).toLocaleString([], { timeZone: page.zone }) : '–');
    const pct = (v) => (v === null ? '–' : `${v.toFixed(3)} %`);
    const table = el('table');
    const head = el('tr');
    for (const text of ['Channel', 'Availability', `Target ${page.target_pct} %`, 'Interruptions', 'Down time',
      'Longest', 'Longest began', 'Cause']) {
      const th = el('th', text);
      th.scope = 'col';
      head.append(th);
    }
    table.append(head);
    for (const row of page.rows) {
      const tr = el('tr');
      const met = row.target_met === null ? 'no data' : (row.target_met ? 'met' : 'missed');
      for (const text of [row.name, pct(row.availability_pct), met, row.interruptions, duration(row.down_s),
        row.longest_s === null ? '–' : duration(row.longest_s), when(row.longest_start), row.longest_cause]) {
        tr.append(el('td', String(text)));
      }
      table.append(tr);
    }
    const wrap = el('div', undefined, 'table');
    wrap.append(table);
    const notes = page.more ? [`${page.more} more channels are not listed.`, ...page.notes] : page.notes;
    $('report').replaceChildren(el('h3', `${page.name}: ${page.period} (${page.zone})`), el('p', page.headline), wrap,
      ...notes.map((note) => el('p', note)));
    $('report').focus();
  }

  function every(seconds, task) {
    const run = async () => {
      if (gone) return;
      if (!document.hidden) {
        try { await task(); } catch {
          if (!gone) $('updated').textContent = 'Cannot read the status now. Trying again.';
        }
      }
      setTimeout(run, seconds * 1000);
    };
    setTimeout(run, seconds * 1000);
  }

  async function first() {
    if (!token) return stop('This link is not complete.');
    try {
      await overview();
      await history();
      await picture();
    } catch {
      if (!gone) $('updated').textContent = 'Cannot read the status now. Trying again.';
    }
    every(10, overview);
    every(60, history);
    every(30, picture);
  }

  $('hours').addEventListener('change', () => history().catch(() => {}));
  window.addEventListener('hashchange', () => location.reload());
  first();
})();
