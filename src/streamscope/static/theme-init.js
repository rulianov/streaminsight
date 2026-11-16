/* StreamInsight theme bootstrap. Loaded synchronously in <head> (before first paint) by every page.
   Preference key: localStorage "si-theme" = system | light | dark (default system).
   - dark/light: sets <html data-theme="..."> so the CSS palette is forced.
   - system: leaves data-theme unset so the CSS prefers-color-scheme media query decides.
   Exposes window.siTheme {get, set, effective}; fires a "si-themechange" event on window whenever the
   effective theme may have changed (user choice, OS change, or another tab). */
(function () {
  'use strict';
  var KEY = 'si-theme';
  var root = document.documentElement;
  var query = window.matchMedia ? window.matchMedia('(prefers-color-scheme: dark)') : null;
  function read() {
    try {
      var v = window.localStorage.getItem(KEY);
      if (v === 'light' || v === 'dark') return v;
    } catch (e) { /* storage blocked: fall back to system */ }
    return 'system';
  }
  var pref = read();
  function effective() { return pref === 'system' ? (query && query.matches ? 'dark' : 'light') : pref; }
  function apply() {
    if (pref === 'system') delete root.dataset.theme; else root.dataset.theme = pref;
    var metas = document.querySelectorAll('meta[name="theme-color"]');
    for (var i = 0; i < metas.length; i++) {
      if (pref === 'system') {
        if (metas[i].dataset.si) metas[i].content = metas[i].dataset.si;
      } else {
        if (!metas[i].dataset.si) metas[i].dataset.si = metas[i].content;
        metas[i].content = pref === 'dark' ? '#111315' : '#181818';
      }
    }
  }
  function notify() { try { window.dispatchEvent(new Event('si-themechange')); } catch (e) { /* old browser */ } }
  apply();
  window.siTheme = {
    get: function () { return pref; },
    effective: effective,
    set: function (value) {
      pref = value === 'light' || value === 'dark' ? value : 'system';
      try {
        if (pref === 'system') window.localStorage.removeItem(KEY); else window.localStorage.setItem(KEY, pref);
      } catch (e) { /* not persisted */ }
      apply(); notify();
    }
  };
  if (query) {
    var onOs = function () { if (pref === 'system') { apply(); notify(); } };
    if (query.addEventListener) query.addEventListener('change', onOs); else if (query.addListener) query.addListener(onOs);
  }
  window.addEventListener('storage', function (event) {
    if (event.key === KEY || event.key === null) {
      pref = read(); apply(); notify();
      var s = document.getElementById('theme-select'); if (s) s.value = pref;
    }
  });
  // Metas are only present after the head is parsed; re-apply once the document is ready.
  document.addEventListener('DOMContentLoaded', apply);
})();
