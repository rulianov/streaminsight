# Changelog

## 1.0.0
- First extraction (migration cycle 1): the monolith's `src/streamscope/static/*` (baseline `1eab3b9`,
  v0.14.0) served byte-identically by an unprivileged nginx (port 8080). `app.js` is unchanged.
- `Cache-Control: no-cache` on `index.html`, `app.js` and `styles.css` (not fingerprinted); one hour for
  `notifications-guide.html`; gzip for text assets; `/healthz`; no directory listing; GET/HEAD only.
