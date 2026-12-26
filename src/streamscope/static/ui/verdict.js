'use strict';
/* Picture quality in words (2.6.0, D6), above the numbers of the Results. Pure: app.js passes the rows.
   The words are a rule of thumb on the VMAF scale of the chosen viewing model; the numbers stay below. */
(() => {
  const h = (v) => String(v ?? '').replace(/[&<>"']/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' })[c]);
  /* [lowest score, words, tone], best first */
  const BANDS = [
    [93, 'Very close to the original', 'ok'],
    [80, 'Close to the original, with small differences', 'ok'],
    [60, 'Visible differences', 'warn'],
    [-Infinity, 'Clearly worse than the original', 'bad'],
  ];
  const band = (score) => BANDS.findIndex(([low]) => score >= low);

  /* `vmaf`: the summary of one comparison ({mean, p5, ...}). null without a mean score. */
  function verdict(vmaf) {
    const mean = vmaf?.mean;
    if (typeof mean !== 'number' || !Number.isFinite(mean)) return null;
    const overall = band(mean);
    const [, words, tone] = BANDS[overall];
    const p5 = vmaf.p5;
    // the worst 5 % of pictures fall in a lower class, by more than a rounding step
    const dips = typeof p5 === 'number' && band(p5) > overall && mean - p5 >= 5;
    return { words: dips ? `${words}, but weaker in some scenes` : words, tone: dips && tone === 'ok' ? 'warn' : tone, dips };
  }

  /* rows: [{name, model, vmaf}] */
  function html(rows) {
    const items = rows.map((row) => ({ ...row, v: verdict(row.vmaf) })).filter((row) => row.v);
    if (!items.length) return '';
    const n = (v) => (typeof v === 'number' ? v.toFixed(1) : '—');
    return `<h3 class="pq-verdict-title">In words</h3><ul class="pq-verdict-list">${items.map((row) => `<li class="pq-verdict-${row.v.tone}">
      <b>${h(row.v.words)}</b> <span class="pq-verdict-name">${h(row.name)}</span>
      <small class="muted-text">VMAF ${n(row.vmaf.mean)} on average, ${n(row.vmaf.p5)} or less in the worst 5 % of pictures. Viewing model: ${h(row.model || 'unknown')}</small></li>`).join('')}</ul>
      <p class="muted-text">This is a file comparison, not live: it compares an encoded file with its original and says nothing about what a channel is sending now.
      The words are a guide; to see the worst moments as pictures, use the “Worst” buttons under the chart.</p>`;
  }

  globalThis.siVerdict = { verdict, html };
})();
