// Cause of CC errors and packet loss (2.8.0): the texts of GET /api/link-loss, in one place, and the request itself.
// Used by the Timeline and by the SRT/RIST dialog. No other script is needed to use (or test) it.
(function (root) {
  'use strict';
  const LETTERS = { link: 'L', source: 'S', mixed: 'M', interrupted: 'I', network: 'N', monitor: 'R', unknown: '?' };
  const LINK_CODES = new Set(['SRT_DROPPED', 'RIST_LOST']);
  const CAUSE_CODES = new Set(['CC_ERROR', 'PACKET_LOSS', ...LINK_CODES]);
  // How far an event may lie from an alarm and still explain it, in seconds.
  const NEAR = 3;
  // The server gives causes for windows up to 7 days.
  const OVER_RANGE = 'Causes are not shown for windows over 7 days.';

  const overLink = (protocol) => protocol === 'srt' || protocol === 'rist';
  const linkName = (protocol) => (protocol === 'rist' ? 'RIST' : 'SRT');

  function text(event, protocol) {
    const name = linkName(protocol),
      cause = event?.cause;
    if (cause === 'monitor') return 'This monitor dropped packets. The stream may be fine.';
    if (cause === 'interrupted') return 'The stream had just come back after an interruption.';
    if (cause === 'link') {
      const n = event.link_dropped;
      if (!n) return `Lost on the ${name} link: packets were not recovered in time.`;
      return `Lost on the ${name} link: ${n} packet${n === 1 ? ' was' : 's were'} not recovered in time.`;
    }
    if (cause === 'mixed') return `Loss on the ${name} link, and more loss than it explains.`;
    if (cause === 'network') return 'Lost between the RTP sender and this monitor.';
    if (cause === 'source') {
      if (!overLink(protocol)) return 'Already in the stream when it was sent: RTP numbers have no gap.';
      return `Already in the stream before the ${name} link. The link delivered every packet.${
        event.rtp_gap ? ` Lost before the ${name} sender: the RTP numbers inside have gaps.` : ''}`;
    }
    const reasons = {
      waiting: `Not known yet: waiting for the next ${name} report.`,
      minute_only: `Not known: there is only one ${name} value per minute for this time, and the link dropped packets in that minute.`,
      no_statistics: overLink(protocol) ? `Not known: there are no ${name} statistics for this time.` : 'Not known: there are no link statistics for this time.',
      plain_udp: 'Plain UDP cannot show where packets were lost. Check other channels on the same network.',
      no_channel_info: 'Not known: the settings of this channel could not be read.',
    };
    return reasons[event?.reason] || 'The cause could not be determined.';
  }

  function short(cause, protocol) {
    return {
      link: 'on the link',
      source: overLink(protocol) ? 'before the link' : 'in the stream as sent',
      mixed: 'on the link and elsewhere',
      interrupted: 'after an interruption',
      network: 'between the RTP sender and this monitor',
      monitor: 'in this monitor',
      unknown: 'of unknown cause',
    }[cause] || cause;
  }

  // The cause of one alarm: {cause, text, seconds, total}, or null when nothing was recorded for it.
  function forAlarm(events, span, protocol) {
    const end = span.end ?? span.start,
      near = (events || []).filter((e) => e.start <= end + NEAR && e.end >= span.start - NEAR),
      sum = (list, key) => list.reduce((n, e) => n + (e[key] || 0), 0);
    if (LINK_CODES.has(span.code)) {
      const kind = protocol || (span.code === 'RIST_LOST' ? 'rist' : 'srt'),
        seconds = sum(near, 'seconds');
      return { cause: 'link', text: text({ cause: 'link', link_dropped: sum(near, 'link_dropped') }, kind), seconds, total: seconds };
    }
    if (!near.length) return null;
    const per = new Map();
    for (const e of near) per.set(e.cause, (per.get(e.cause) || 0) + (e.seconds || 1));
    const [cause, seconds] = [...per].sort((a, b) => b[1] - a[1])[0],
      total = [...per.values()].reduce((a, b) => a + b, 0),
      mine = near.filter((e) => e.cause === cause);
    if (per.size > 1) return { cause, seconds, total, text: `Mostly ${short(cause, protocol)} (${seconds} of ${total} s)` };
    const merged = { cause, reason: mine[0].reason, link_dropped: sum(mine, 'link_dropped'), rtp_gap: mine.some((e) => e.rtp_gap) };
    return { cause, seconds, total, text: text(merged, protocol) };
  }

  // One line for a whole window (the SRT/RIST dialog). '' when there is nothing to say.
  function summary(causes, protocol) {
    if (!causes) return '';
    if (causes.available === false) return causes.reason === 'range' ? OVER_RANGE : '';
    const t = causes.totals || {},
      name = linkName(protocol),
      parts = [];
    if (!Object.values(t).some((n) => n > 0)) return 'Errors in this window: none';
    if (overLink(protocol)) parts.push(`${t.link || 0} s from the ${name} link`, `${t.source || 0} s already in the stream`);
    else if (t.source) parts.push(`${t.source} s already in the stream`);
    const more = {
      mixed: `on the ${name} link and elsewhere`,
      network: 'between the RTP sender and this monitor',
      interrupted: 'after an interruption',
      monitor: 'dropped by this monitor',
      unknown: 'of unknown cause',
    };
    for (const [key, words] of Object.entries(more)) if (t[key]) parts.push(`${t[key]} s ${words}`);
    return `Errors in this window: ${parts.join(', ')}`;
  }

  // An older metrics service does not know the address: after one 404 it is not asked again during this visit.
  let missing = false;
  async function load(url, get) {
    if (missing) return null;
    try {
      return await get(url);
    } catch (e) {
      if (e.status !== 404) throw e;
      missing = true;
      return null;
    }
  }

  root.siLinkLoss = {
    LETTERS, CAUSE_CODES, OVER_RANGE, linkName, text, short, forAlarm, summary, load, available: () => !missing,
  };
})(typeof window === 'undefined' ? globalThis : window);
