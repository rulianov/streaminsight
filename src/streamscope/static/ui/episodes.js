// A duration in words. The list of problems of the Alarms page moved to ui/alarm-list.js (2.9.0); incidents.js still uses this.
(function (root) {
  'use strict';
  const DAY = 86400;
  function span(seconds) {
    const s = Math.max(0, Math.round(seconds || 0));
    if (s >= DAY) return `${Math.floor(s / DAY)} day${s >= 2 * DAY ? 's' : ''}`;
    if (s >= 3600) return `${Math.floor(s / 3600)} h ${Math.floor((s % 3600) / 60)} min`;
    if (s >= 120) return `${Math.floor(s / 60)} min`;
    return `${s} s`;
  }
  root.siEpisodes = { span };
})(typeof window === 'undefined' ? globalThis : window);
