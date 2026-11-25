// Minimal Chrome DevTools Protocol driver (node >= 22, no dependencies). Headless Edge/Brave against the lab app host.
import { spawn, execSync } from 'node:child_process';
import fs from 'node:fs';
const BIN = process.env.BROWSER || '/Applications/Brave Browser.app/Contents/MacOS/Brave Browser';
export async function launch(port, profile) {
  const p = spawn(BIN, ['--headless=new', `--remote-debugging-port=${port}`, `--user-data-dir=${profile}`, '--no-first-run', '--disable-gpu', 'about:blank'], { stdio: 'ignore' });
  process.on('exit', () => { try { execSync(`pkill -f "remote-debugging-port=${port}"`); } catch {} });
  for (let i = 0; i < 50; i++) {
    try { const r = await fetch(`http://127.0.0.1:${port}/json`); const l = await r.json(); const t = l.find((x) => x.type === 'page'); if (t) return { proc: p, ws: t.webSocketDebuggerUrl }; } catch {}
    await new Promise((r) => setTimeout(r, 200));
  }
  throw new Error('browser did not start');
}
export class Page {
  constructor(wsUrl) { this.ws = new WebSocket(wsUrl); this.id = 0; this.cb = new Map(); this.logs = []; this.failed = [];
    this.ready = new Promise((res) => (this.ws.onopen = res));
    this.ws.onmessage = (m) => { const d = JSON.parse(m.data);
      if (d.id && this.cb.has(d.id)) { this.cb.get(d.id)(d); this.cb.delete(d.id); }
      else if (d.method === 'Runtime.consoleAPICalled') this.logs.push(d.params.type + ': ' + d.params.args.map((a) => a.value ?? a.description).join(' '));
      else if (d.method === 'Runtime.exceptionThrown') this.logs.push('EXC: ' + (d.params.exceptionDetails.exception?.description || d.params.exceptionDetails.text));
      else if (d.method === 'Network.loadingFailed') this.failed.push(d.params.errorText + ' ' + (d.params.blockedReason || ''));
      else if (d.method === 'Network.responseReceived' && d.params.response.status >= 400) this.failed.push(d.params.response.status + ' ' + d.params.response.url);
    }; }
  send(method, params = {}) { return new Promise((res) => { const id = ++this.id; this.cb.set(id, res); this.ws.send(JSON.stringify({ id, method, params })); }); }
  async init(w, h, mobile) { await this.ready; await this.send('Runtime.enable'); await this.send('Network.enable'); await this.send('Page.enable');
    await this.send('Emulation.setDeviceMetricsOverride', { width: w, height: h, deviceScaleFactor: 1, mobile: !!mobile }); }
  async goto(url, wait = 2500) { await this.send('Page.navigate', { url }); await new Promise((r) => setTimeout(r, wait)); }
  async ev(expr) { const r = await this.send('Runtime.evaluate', { expression: `(async()=>{${expr}})()`, awaitPromise: true, returnByValue: true });
    if (r.result.exceptionDetails) throw new Error(JSON.stringify(r.result.exceptionDetails.exception?.description || r.result.exceptionDetails.text)); return r.result.result.value; }
  async waitFor(expr, ms = 30000) { const t = Date.now(); while (Date.now() - t < ms) { try { if (await this.ev(`return !!(${expr})`)) return true; } catch {} await new Promise((r) => setTimeout(r, 300)); } return false; }
  async shot(file) { const r = await this.send('Page.captureScreenshot', { format: 'png' }); fs.writeFileSync(file, Buffer.from(r.result.data, 'base64')); }
  async key(key, code, vk) { for (const type of ['keyDown', 'keyUp']) await this.send('Input.dispatchKeyEvent', { type, key, code: code || key, windowsVirtualKeyCode: vk }); }
  async type(text) { await this.send('Input.insertText', { text }); }
  close() { this.ws.close(); }
}
export const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
