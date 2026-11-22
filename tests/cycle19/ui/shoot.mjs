// Screenshot helper for the cycle 19 Health page shots: drives a headless Chromium over the DevTools protocol (node >= 22, global WebSocket).
//   node tests/cycle19/ui/shoot.mjs <chrome-binary> <out.png> <light|dark> <width> <height> <selector-to-scroll-to> [js-to-run-before]
// The page is http://127.0.0.1:18019/#health (tests/cycle19/ui/run_local.py).
import { spawn } from 'node:child_process';
import { writeFileSync, mkdtempSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';

const [chrome, out, scheme, width, height, selector, before = ''] = process.argv.slice(2);
const port = 19300 + Math.floor(Math.random() * 500);
const proc = spawn(chrome, [`--remote-debugging-port=${port}`, `--user-data-dir=${mkdtempSync(join(tmpdir(), 'c19-'))}`, '--hide-scrollbars', 'about:blank'], { stdio: 'ignore' });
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
await send('Page.navigate', { url: 'http://127.0.0.1:18019/#health' });
await sleep(3500);
const js = `(async () => { ${before}; const el = document.querySelector(${JSON.stringify(selector)}); if (el) el.scrollIntoView({block: 'start'}); window.scrollBy(0, -60); await new Promise(r => setTimeout(r, 300)); return document.body.scrollWidth; })()`;
const res = await send('Runtime.evaluate', { expression: js, awaitPromise: true, returnByValue: true });
const shot = await send('Page.captureScreenshot', { format: 'png' });
writeFileSync(out, Buffer.from(shot.result.data, 'base64'));
console.log(out, 'page scrollWidth', res.result?.result?.value);
ws.close();
proc.kill();
