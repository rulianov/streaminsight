// First start (2.3.0): the checklist on the Channels page and the recommended notification rule. Nothing here sends a
// message by itself: "Send a test message" is a button. Loaded before app.js.
(function (root) {
  'use strict';
  const HIDE_KEY = 'si-setup-hidden',
    TESTED_KEY = 'si-input-tested';
  const esc = (v) => root.siStatus.esc(v);
  const RULE_TEXT = 'It tells every destination when a channel stops, when a serious (P1) alarm starts and when the server itself has a problem, and when each is over. The same message is not repeated for 15 minutes.';
  const recommendedRule = (destinations) => ({
    name: 'Critical alarms', enabled: true, channels: destinations, inputs: [], alarms: true, priorities: [1], codes: [], input_state: true,
    health: true, health_min_severity: 'warning', resolved: true, repeat_window_s: 900, repeat_digest: true,
  });
  // The notification settings to save: messages on, and the recommended rule unless a rule already works. null: no destination yet.
  function withRecommendedRule(settings) {
    const next = JSON.parse(JSON.stringify(settings));
    const destinations = next.channels.filter((c) => c.enabled).map((c) => c.id);
    if (!destinations.length) return null;
    if (!next.rules.some((r) => r.enabled && r.channels.some((id) => destinations.includes(id)))) next.rules.push(recommendedRule(destinations));
    next.enabled = true;
    return next;
  }
  // model: {channels, tested, notifications: {settings, stats} | null, reports: [definition] | null}
  // done: true, false, or null when this server cannot tell.
  function steps(model) {
    const n = model.notifications,
      cfg = n?.settings;
    const destinations = cfg ? cfg.channels.filter((c) => c.enabled) : [];
    const ids = destinations.map((c) => c.id);
    const told = cfg ? !!cfg.enabled && cfg.rules.some((r) => r.enabled && r.channels.some((id) => ids.includes(id))) : null;
    return [
      {
        key: 'add', title: 'Add a channel', done: model.channels > 0,
        text: 'Give it a name and the address of the stream.', actions: [['add', '+ Add channel']],
      },
      {
        key: 'test', title: 'Test it', done: !!model.tested,
        text: 'Open the channel and press Test: it shows whether picture and sound arrive.',
        actions: model.channels ? [['test', 'Test a channel']] : [],
      },
      {
        key: 'who', title: 'Choose who is told', done: told,
        text: !destinations.length
          ? 'Nobody is told about a fault yet. First add where messages go: Teams, Slack, Telegram or email.'
          : `Messages can go to ${destinations.map((c) => c.name).join(', ')}. Add the recommended rule. ${RULE_TEXT}`,
        actions: !cfg ? [] : destinations.length ? [['rule', 'Use the recommended rule']] : [['destination', 'Add a destination']],
      },
      {
        key: 'send', title: 'Send a test message', done: cfg ? Object.values(n.stats || {}).some((s) => s.last_ok) : null,
        text: destinations.length ? `Sends one test message now to: ${destinations.map((c) => c.name).join(', ')}.` : 'Possible once there is a destination.',
        actions: destinations.length ? [['send', 'Send a test message']] : [],
      },
      {
        key: 'report', title: 'Schedule a weekly report', done: model.reports ? model.reports.some((d) => d.schedule?.enabled) : null,
        text: 'A report by email shows how long each channel worked. In Reports, turn on "Send this report by email on a schedule".',
        actions: model.reports ? [['report', 'Open Reports']] : [],
      },
    ];
  }
  const complete = (list) => list.every((s) => s.done !== false);
  function html(list) {
    const known = list.filter((s) => s.done !== null),
      done = known.filter((s) => s.done).length;
    return `<div class="setup-head"><h2 id="setup-title">First steps</h2><span class="muted-text">${done} of ${known.length} done</span><button type="button" class="link" data-setup="hide">Hide this list</button></div>
<ol>${list
      .map(
        (s) => `<li class="${s.done ? 'setup-done' : ''}"><i aria-hidden="true">${s.done ? '✓' : s.done === null ? '?' : '○'}</i><div><b>${esc(s.title)}</b><span class="sr-only">${s.done ? ' (done)' : s.done === null ? ' (unknown)' : ' (to do)'}</span>${
          s.done
            ? ''
            : `<p>${esc(s.done === null ? 'This server could not say whether this is done.' : s.text)}</p>${s.actions.map(([act, label]) => `<button type="button" data-setup="${act}">${esc(label)}</button>`).join(' ')}`
        }</div></li>`,
      )
      .join('')}</ol>`;
  }

  const stored = (key) => {
    try {
      return root.localStorage.getItem(key) === '1';
    } catch {
      return false;
    }
  };
  const store = (key, on) => {
    try {
      if (on) root.localStorage.setItem(key, '1');
      else root.localStorage.removeItem(key);
    } catch {
      /* storage blocked: the list comes back after a reload */
    }
  };
  // Draws the list, or the small button that brings a hidden one back. Nothing when all is done.
  function render(box, again, model) {
    const list = steps(model),
      finished = complete(list),
      hidden = stored(HIDE_KEY);
    box.classList.toggle('hidden', finished || hidden);
    again.classList.toggle('hidden', finished || !hidden);
    const out = finished || hidden ? '' : html(list);
    if (box.siHtml !== out) {
      const focus = box.contains(root.document.activeElement) && root.document.activeElement.dataset.setup;
      box.innerHTML = box.siHtml = out;
      if (focus) box.querySelector(`[data-setup="${focus}"]`)?.focus({ preventScroll: true });
    }
  }

  root.siSetup = {
    RULE_TEXT, recommendedRule, withRecommendedRule, steps, complete, html, render,
    hide: (on) => store(HIDE_KEY, on),
    tested: () => stored(TESTED_KEY),
    markTested: () => store(TESTED_KEY, true),
  };
})(typeof window === 'undefined' ? globalThis : window);
