// Screenshot helper for the cycle 20 W2 Picture quality shots: drives a headless Chromium over the DevTools protocol (node >= 22).
//   node tests/cycle20/ui/shoot.mjs <chrome-binary> <out.png> <light|dark> <width> <height> <url> <selector-to-scroll-to|-> [js-to-run-before] [fullpage]
// The page is the local monolith front of tests/cycle20/ui/run_local.py (http://127.0.0.1:18021/#quality).
// `js-to-run-before` runs in the page (async allowed) after it has loaded; the shot is taken 600 ms later.
import { spawn } from 'node:child_process';
import { writeFileSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const [chrome, out, scheme, width, height, url, selector, before = '', full = ''] = process.argv.slice(2);
const port = 19800 + Math.floor(Math.random() * 500);
const proc = spawn(chrome, [`--remote-debugging-port=${port}`, `--user-data-dir=${mkdtempSync(join(tmpdir(), 'c20-'))}`, '--headless=new', '--hide-scrollbars', '--no-first-run', '--no-default-browser-check', 'about:blank'], { stdio: 'ignore' });
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let target;
for (let i = 0; i < 50 && !target; i++) {
  await sleep(200);
  try { target = (await (await fetch(`http://127.0.0.1:${port}/json`)).json()).find((t) => t.type === 'page'); } catch {}
}
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((r) => (ws.onopen = r));
let id = 0;
const pending = new Map();
ws.onmessage = (m) => { const d = JSON.parse(m.data); if (pending.has(d.id)) { pending.get(d.id)(d); pending.delete(d.id); } };
const send = (method, params = {}) => new Promise((r) => { const n = ++id; pending.set(n, r); ws.send(JSON.stringify({ id: n, method, params })); });
const mobile = Number(width) < 600;
await send('Emulation.setDeviceMetricsOverride', { width: Number(width), height: Number(height), deviceScaleFactor: 1, mobile });
await send('Emulation.setEmulatedMedia', { features: [{ name: 'prefers-color-scheme', value: scheme }] });
await send('Page.navigate', { url });
await sleep(3500);
const js = `(async () => { ${before}; await new Promise(r => setTimeout(r, 600)); const el = ${JSON.stringify(selector)} === '-' ? null : document.querySelector(${JSON.stringify(selector)}); if (el) { el.scrollIntoView({block: 'start'}); window.scrollBy(0, -60); } await new Promise(r => setTimeout(r, 300)); return [document.documentElement.scrollWidth, document.documentElement.scrollHeight]; })()`;
const res = await send('Runtime.evaluate', { expression: js, awaitPromise: true, returnByValue: true });
const [sw, sh] = res.result?.result?.value || [Number(width), Number(height)];
const params = { format: 'png' };
if (full) params.clip = { x: 0, y: 0, width: Number(width), height: Math.min(sh, 6000), scale: 1 }, params.captureBeyondViewport = true;
const shot = await send('Page.captureScreenshot', params);
writeFileSync(out, Buffer.from(shot.result.data, 'base64'));
console.log(out, 'scrollWidth', sw, res.result?.exceptionDetails ? 'JS ERROR ' + JSON.stringify(res.result.exceptionDetails).slice(0, 300) : '');
ws.close();
proc.kill();
