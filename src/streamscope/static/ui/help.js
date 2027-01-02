// Help inside the page (2.2.0): "?" beside technical words, the alarm explanation window and "How to read this page".
// Words and alarm texts come from alarm-catalog.json (through ui/status.js).
(function (root) {
  'use strict';
  const PAGES = {
    overview: [
      'Each box is one channel. The label says OK, Degraded (worse than normal), Down (viewers cannot watch) or Not monitored (nobody is checking).',
      'Read the sentence under the name. It says what is wrong and since when, then what viewers notice, what to do first and whom to tell.',
      'Numbers for engineers are under "Technical details". "+3 technical" means timing or table alarms that do not change the status.',
      'The Simple view shows what you need when something is wrong; "Technical details" are under "Details" there. "Expert", at the top, shows everything on each box. This browser remembers the choice.',
      'OK means the stream is delivered correctly. Black, frozen or silent content is not checked.',
      'The small label after a name says how the channel arrives: SRT, RIST, RTP or UDP.',
      'Active shows the channels that are switched on. A channel without signal stays there, because it is a fault. Switched-off channels are under Inactive.',
      'In the timeline, point at a time to see a small card. Click it and the panel beside the graph shows that moment; it does not change until the next click. "Back to latest" or Esc returns.',
      'The marks under the SRT or RIST track say where errors came from: L lost on the link, S already in the stream, M both, I after an interruption, N network, R this monitor, ? not known. "S" means before the sender\'s output: we cannot see where exactly.',
    ],
    incidents: [
      'An incident is one channel that is Down or has been Degraded for a minute, or several that failed within a minute and share a network interface, a sender or a link.',
      '"Possibly related" says what they share. It is a hint, not a proven cause.',
      '"I am on it" tells colleagues who is working on it. There is no sign-in, so the name is shown as typed.',
      'An incident closes by itself when all its channels have been OK for 5 minutes. Planned work opens none.',
    ],
    alarms: [
      'The list shows every alarm in the chosen time range. A line is one kind of problem of one channel: open it to see each time it happened.',
      'The filters above work on the graph, the list, the records and the CSV together. What is left out is always shown as a chip; "Clear filters" removes all.',
      'Point at the graph to see a small card about that time. Click to list only the alarms of that moment. The list changes only on a click, never when the pointer moves.',
      'P1, P2 and P3 are the alarms of the standard TR 101 290, with their number. Everything else is "Other". "Viewers may notice" marks what can be seen or heard.',
      'The search takes a number (1.4), a name (continuity), a short word (cc), a PID, a channel or the text of a message. Every word must match.',
      'An alarm type you do not want to see can be hidden ("Hide this type"): it is hidden in this browser only. Nothing is deleted.',
    ],
    scte35: [
      'SCTE-35 markers say where an advertisement break starts and ends. This page lists the markers that arrived; it does not warn when they are missing.',
    ],
    analysis: ['Checks a recorded file and lists what it contains and what is wrong. Start with the findings at the top of a report.'],
    inspector: ['Shows a recorded file picture by picture. It is meant for engineers.'],
    quality: ['Compares a processed video file with its original and scores how close they are. It does not measure live channels.'],
    health: ['Shows whether the computer that runs StreamInsight is coping. A problem here is a problem of the monitor, not of a channel.'],
    reports: [
      'Shows how long each channel worked in a period and lists the interruptions. Figures without data are not counted as good.',
      'Under "Report for", choose all channels or tick the ones you want. The "Report" button of a channel makes its report for the last 24 hours.',
    ],
    notifications: ['Choose where messages go (destinations) and what is sent (rules). Without a rule nobody is told about a fault.'],
    admin: ['Settings for this browser and for the server. Changes marked "Server-wide" affect everyone.'],
  };
  const PAGE_WORDS = {
    overview: ['Transport stream', 'Packet loss', 'Bitrate', 'PID'],
    alarms: ['P1', 'PID', 'TR 101 290'],
    scte35: ['SCTE-35'],
    analysis: ['Transport stream', 'PID', 'PCR', 'PTS'],
    quality: ['VMAF'],
  };
  const st = () => root.siStatus;
  const esc = (v) => st().esc(v);
  const q = (term) =>
    `<button type="button" class="word-help" data-word="${esc(term)}" title="What is ${esc(term)}?" aria-label="What is ${esc(term)}?">?</button>`;

  function show(title, html) {
    const doc = root.document,
      dialog = doc.getElementById('help-dialog');
    if (!dialog) return;
    doc.getElementById('help-title').textContent = title;
    doc.getElementById('help-body').innerHTML = html;
    if (!dialog.open) dialog.showModal();
  }
  function openWord(term) {
    st().loadCatalog().then(() => show(term, `<p>${esc(st().word(term) || 'No explanation is available yet.')}</p>`));
  }
  // The full explanation of one alarm.
  function explanation(code, variant) {
    const e = st().entry(code, variant);
    if (!e) return '<p>No explanation is available for this alarm yet. Give the code and the message to an engineer.</p>';
    const rows = [
      ['What it is', e.plain],
      ['Viewers notice', e.viewers],
      ['Likely cause', String(e.cause || '').replace(/^Likely:\s*(\w?)/i, (_, c) => c.toUpperCase())],
      ['First step', e.first_step],
      ['Tell', st().role(e.tell)],
    ];
    return `${st().draft() ? '<p class="draft-tag">Draft text: an engineer has not yet approved it.</p>' : ''}<dl class="ch-advice">${rows
      .filter(([, value]) => value)
      .map(([k, value]) => `<dt>${k}</dt><dd>${esc(value)}</dd>`)
      .join('')}</dl><p class="code">Code ${esc(code)}${e.standard ? ' · ' + esc(e.standard) : ''}</p>`;
  }
  function explain(code, variant) {
    st().loadCatalog().then(() => show(st().alarmName(code, variant), explanation(code, variant)));
  }
  function pageHtml(view) {
    const key = view.startsWith('admin') ? 'admin' : view,
      text = PAGES[key];
    if (!text) return '';
    const words = (PAGE_WORDS[key] || []).map((w) => `<span class="help-word">${esc(w)} ${q(w)}</span>`).join('');
    return `<ul>${text.map((t) => `<li>${esc(t)}</li>`).join('')}</ul>${words ? `<p class="help-words"><b>Words:</b> ${words}</p>` : ''}`;
  }
  // One box above the current page; it closes when the page changes.
  function page(view) {
    const box = root.document.getElementById('page-help');
    if (!box) return;
    const html = pageHtml(view);
    box.classList.toggle('hidden', !html);
    if (box.dataset.view === view) return;
    box.dataset.view = view;
    box.open = false;
    root.document.getElementById('page-help-body').innerHTML = html;
  }
  function init() {
    const doc = root.document;
    doc.addEventListener('click', (ev) => {
      const t = ev.target.closest?.('[data-word], [data-explain]');
      if (!t) return;
      ev.preventDefault();
      ev.stopPropagation();
      if (t.dataset.word) openWord(t.dataset.word);
      else explain(t.dataset.explain, t.dataset.variant);
    }, true);
    const close = doc.getElementById('help-close');
    if (close) close.onclick = () => doc.getElementById('help-dialog').close();
    page('overview');
  }
  root.siHelp = { PAGES, q, explain, explanation, openWord, page, pageHtml };
  if (root.document) init();
})(typeof window === 'undefined' ? globalThis : window);
