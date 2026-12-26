// The short "Add channel" form (2.3.0): the ID is made from the name, and the address can be tested before saving
// (POST /api/inputs/test, then GET /api/inputs/test/{id}). Loaded before app.js.
(function (root) {
  'use strict';
  const URL_RE = /^(udp|rtp|srt|rist):\/\/.+/i;
  const WAIT_MS = 1000,
    LIMIT_MS = 60000;
  const esc = (v) => root.siStatus.esc(v);

  // "News HD (backup)" -> "news-hd-backup"; a name without Latin letters or digits gives "channel".
  function slug(name) {
    const out = String(name || '')
      .normalize('NFKD')
      .replace(/[\u0300-\u036f]/g, '')
      .toLowerCase()
      .replace(/[^a-z0-9]+/g, '-')
      .replace(/^-+|-+$/g, '')
      .slice(0, 40)
      .replace(/-+$/, '');
    return out || 'channel';
  }
  function uniqueId(name, taken) {
    const base = slug(name);
    let id = base;
    for (let n = 2; taken.includes(id); n += 1) id = `${base}-${n}`;
    return id;
  }
  // `v` holds the form's values by field name. Only what the address type uses is sent.
  function testRequest(v) {
    const url = String(v.url || '').trim(),
      proto = /^rist:/i.test(url) ? 'rist' : /^srt:/i.test(url) ? 'srt' : '';
    const secret = !!proto && v.encryption_bits !== 'off';
    return {
      url,
      interface: v.interface || '',
      link_mode: proto ? v.link_mode || 'caller' : 'caller',
      srt_latency_ms: proto === 'srt' ? Math.round(+v.srt_latency_ms || 0) : 0,
      passphrase: secret ? v.passphrase || '' : '',
      encryption_bits: secret ? +v.encryption_bits || 0 : 0,
      rist_buffer_ms: proto === 'rist' ? Math.round(+v.rist_buffer_ms || 0) : 0,
    };
  }
  const mbps = (bps) => `${(bps / 1e6).toFixed(bps >= 1e7 ? 1 : 2).replace(/\.?0+$/, '')} Mb/s`;
  const RULES = { dvb: 'European (DVB) rules', atsc: 'US (ATSC) rules' };
  const line = (ok, text) => `<li class="${ok ? 'test-ok' : 'test-bad'}"><i aria-hidden="true">${ok ? '✓' : '✕'}</i> ${esc(text)}</li>`;
  // What a finished test found.
  function resultHtml(r) {
    if (r.state === 'failed') return `<ul class="test-result">${line(false, r.error || 'The test failed.')}</ul>`;
    if (!r.receiving)
      return `<ul class="test-result">${line(false, r.error || 'Nothing arrived.')}</ul><p class="muted-text">Check the address and the port, that the sender is running, and the network interface.</p>`;
    const video = (r.video || []).map((v) => [v.codec, v.width && v.height ? `${v.width}×${v.height}` : ''].filter(Boolean).join(' '));
    const audio = (r.audio || []).map((a) =>
      [a.codec, a.language, a.channels ? `${a.channels} channel${a.channels > 1 ? 's' : ''}` : ''].filter(Boolean).join(' '),
    );
    const lines = [
      line(true, `Receiving ${mbps(r.bitrate_bps || 0)}`),
      line(video.length > 0, video.length ? `Picture: ${video.join('; ')}` : 'No picture found'),
      line(audio.length > 0, audio.length ? `Sound: ${audio.length} track${audio.length > 1 ? 's' : ''} (${audio.join('; ')})` : 'No sound found'),
    ];
    if (r.error) lines.push(line(false, r.error));
    const s = r.suggested,
      hints = [
        s?.expected_bitrate_bps ? `expected bitrate ${mbps(s.expected_bitrate_bps)}` : '',
        RULES[s?.psi_profile] || '',
      ].filter(Boolean);
    return `<ul class="test-result">${lines.join('')}</ul>${
      hints.length ? `<p class="test-suggest">Suggested: ${esc(hints.join(', '))} <button type="button" data-use-suggestion>Use these</button></p>` : ''
    }`;
  }
  // Runs one test to its end: {result} or {message}; null when `alive` says nobody is waiting any more.
  async function runTest(body, { fetcher, alive = () => true, sleep = (ms) => new Promise((done) => setTimeout(done, ms)), limit = LIMIT_MS } = {}) {
    const { request, problem } = root.siCare;
    const started = await request('POST', '/api/inputs/test', body, fetcher);
    if (!alive()) return null;
    if (!started.ok || !started.data.id) {
      if ((started.status === 404 || started.status === 405 || started.status === 501) && !/unknown/.test(started.data?.error || ''))
        return { message: 'Testing is not available on this server yet. You can still save the channel.' };
      return { message: problem(started, 'The test could not start') };
    }
    const path = '/api/inputs/test/' + encodeURIComponent(started.data.id);
    for (let waited = 0; waited < limit; waited += WAIT_MS) {
      await sleep(WAIT_MS);
      if (!alive()) return null;
      const r = await request('GET', path, undefined, fetcher);
      if (!alive()) return null;
      if (r.ok && (r.data.state === 'done' || r.data.state === 'failed')) return { result: r.data };
      if (r.status === 404) return { message: 'The result of the test was lost. Press Test again.' };
    }
    return { message: 'The test did not finish in time. Press Test again.' };
  }

  /* ---- wiring of #stream-form ---- */
  let run = 0;
  let result = null;
  function attach(streams, onTested) {
    const doc = root.document,
      form = doc.getElementById('stream-form');
    if (!form) return;
    const f = form.elements,
      box = doc.getElementById('test-result'),
      button = doc.getElementById('test-input'),
      advanced = doc.getElementById('stream-advanced');
    const clear = () => {
      run += 1;
      result = null;
      box.innerHTML = '';
      button.disabled = false;
    };
    const fillId = () => {
      if (form.dataset.mode !== 'add' || f.id.dataset.typed) return;
      f.id.value = f.name.value.trim() ? uniqueId(f.name.value, streams().map((s) => s.id)) : '';
    };
    f.name.addEventListener('input', fillId);
    f.id.addEventListener('input', () => (f.id.dataset.typed = f.id.value ? '1' : ''));
    for (const name of ['url', 'interface', 'link_mode', 'passphrase', 'encryption_bits'])
      f[name].addEventListener('input', clear);
    // a wrong value inside the closed "Advanced" part must be shown, not silently refused
    form.addEventListener('invalid', (e) => advanced.contains(e.target) && (advanced.open = true), true);
    doc.getElementById('stream-dialog').addEventListener('close', clear);
    button.onclick = async () => {
      const values = Object.fromEntries(new FormData(form));
      values.interface = f.interface.value;
      const body = testRequest(values);
      clear();
      const mine = run;
      if (!URL_RE.test(body.url)) return (box.innerHTML = '<p class="nt-bad">Enter an address that starts with udp://, rtp://, srt:// or rist://.</p>');
      if (values.encryption_bits && values.encryption_bits !== 'off' && /^(srt|rist):/i.test(body.url) && !body.passphrase)
        return (box.innerHTML = `<p class="nt-bad">${form.dataset.passphraseSet === '1' ? 'Type the passphrase to test: the saved one is never sent to this page.' : 'Enter the passphrase first, or choose Encryption: None.'}</p>`);
      button.disabled = true;
      box.innerHTML = `<p class="muted-text">Listening for a few seconds…${/^(srt|rist):/i.test(body.url) ? ' The test uses one connection to the sender.' : ''}</p>`;
      const out = await runTest(body, { alive: () => mine === run });
      if (!out) return;
      button.disabled = false;
      result = out.result || null;
      box.innerHTML = out.result ? resultHtml(out.result) : `<p class="nt-bad">${esc(out.message)}</p>`;
      if (result?.receiving) onTested?.();
    };
    box.addEventListener('click', (e) => {
      const use = e.target.closest('[data-use-suggestion]');
      if (!use || !result?.suggested) return;
      const s = result.suggested;
      if (s.expected_bitrate_bps) f.expected_mbps.value = +(s.expected_bitrate_bps / 1e6).toFixed(6);
      if (RULES[s.psi_profile]) f.psi_profile.value = s.psi_profile;
      use.disabled = true;
      use.textContent = 'Filled in under Advanced';
    });
  }
  // Called each time the dialog opens: the short form for a new channel, everything visible when editing.
  function opened(editing) {
    const doc = root.document,
      f = doc.getElementById('stream-form').elements;
    f.id.dataset.typed = editing ? '1' : '';
    doc.getElementById('stream-advanced').open = editing;
    doc.getElementById('test-result').innerHTML = '';
  }

  root.siForm = { slug, uniqueId, testRequest, resultHtml, runTest, attach, opened };
})(typeof window === 'undefined' ? globalThis : window);
