// Drives the upload UI in headless Brave against tests/cycle32/ui/fake_backend.py (node >= 22, no dependencies).
//   python3 tests/cycle32/ui/fake_backend.py --rate 40 &
//   node tests/cycle32/ui/check_browser.mjs [http://127.0.0.1:18032/] [shots-dir]
// Prints one line per check (ok / FAIL) and writes screenshots at 1280 and 375 px.
import { launch, Page, sleep } from '../../cycle30/cluster/cdp.mjs';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const APP = process.argv[2] || 'http://127.0.0.1:18032/';
const SHOTS = process.argv[3] || path.join(path.dirname(new URL(import.meta.url).pathname), 'shots');
fs.mkdirSync(SHOTS, { recursive: true });
const profile = fs.mkdtempSync(path.join(os.tmpdir(), 'cycle32-'));
let bad = 0;
const check = (name, ok, extra = '') => {
  if (!ok) bad++;
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${name}${extra ? ' · ' + extra : ''}`);
};
const { ws } = await launch(9232, profile);
const page = new Page(ws);

// File builders run in the page: a TS file (4+ sync bytes at 188), a fake MP4, a text file.
const MAKE = `
  window.mk = (name, mib, kind) => {
    const n = Math.floor(mib * 1048576), u = new Uint8Array(Math.min(n, 1 << 20));
    if (kind === 'ts') for (let i = 0; i < u.length; i += 188) u[i] = 0x47;
    if (kind === 'mp4') { u.set([0,0,0,24,0x66,0x74,0x79,0x70,0x69,0x73,0x6f,0x6d]); }
    const parts = []; for (let left = n; left > 0; left -= u.length) parts.push(left >= u.length ? u : u.slice(0, left));
    return new File(parts, name, { lastModified: 1795625700000 });
  };`;

async function run(width, height, mobile) {
  await page.init(width, height, mobile);
  await page.goto(APP);
  await page.ev(MAKE);
  const tag = String(width);
  // 1. keyboard reachability: the upload buttons are focusable, the file inputs are not
  await page.ev(`document.querySelector('[data-view="analysis"]').click()`);
  await sleep(300);
  check(`${tag} TS Upload button is a focusable button`, await page.ev(`const b = document.querySelector('#ts-upload-btn'); b.focus(); return document.activeElement === b && b.tagName === 'BUTTON'`));
  check(`${tag} no native Choose File control visible`, await page.ev(`return [...document.querySelectorAll('input[type=file]')].every((i) => getComputedStyle(i).display === 'none' && i.tabIndex === -1)`));
  check(`${tag} help line names the limit`, await page.ev(`return /50 GiB/.test(document.querySelector('#ts-upload-help').textContent)`), await page.ev(`return document.querySelector('#ts-upload-help').textContent`));
  // 2. start on selection, progress, pause keeps focus, resume, finish with next action
  await page.ev(`TsUpload.add([mk('feed.ts', 120, 'ts')])`);
  check(`${tag} row appears and uploads`, await page.waitFor(`document.querySelector('#upq-list [data-state="uploading"]')`, 8000));
  await sleep(3800);
  await page.shot(path.join(SHOTS, `uploading-${tag}.png`));
  const rate = await page.ev(`return document.querySelector('.upload-item-progress').textContent`);
  check(`${tag} progress text has bytes, percent, speed and time left`, /MiB of 120\.0 MiB · \d+ % · .*\/s · .* left/.test(rate), rate);
  const bar = await page.ev(`const b = document.querySelector('.upload-item-bar'); return [b.getAttribute('aria-valuenow'), b.getAttribute('aria-valuetext')]`);
  check(`${tag} progressbar exposes value and text`, +bar[0] >= 0 && /percent/.test(bar[1]), bar.join(' | '));
  await page.ev(`const t = document.querySelector('.upload-item [data-act=toggle]'); t.focus(); window.__t = t; t.click()`);
  await sleep(600);
  check(`${tag} Pause keeps the same button and the focus`, await page.ev(`const t = document.querySelector('.upload-item [data-act=toggle]'); return t === window.__t && document.activeElement === t && /Resume/.test(t.textContent)`));
  check(`${tag} paused state shown`, await page.ev(`return /Paused/.test(document.querySelector('.upload-item-label').textContent)`));
  await page.ev(`window.__t.click()`);
  check(`${tag} resumes and finishes`, await page.waitFor(`document.querySelector('.upload-item[data-state="finished"]')`, 20000));
  const next = await page.ev(`return [...document.querySelectorAll('.upload-item-next button')].map((b) => b.textContent)`);
  check(`${tag} Open analysis link`, next.some((t) => /Open analysis #\d+/.test(t)), next.join(' | '));
  await page.shot(path.join(SHOTS, `finished-${tag}.png`));
  check(`${tag} queue has no aria-live, live region has role status`, await page.ev(`return !document.querySelector('#upload-queue').hasAttribute('aria-live') && document.querySelector('#upload-live').getAttribute('role') === 'status' && document.querySelector('#toast').getAttribute('role') === 'status'`));
  // 3. wrong content: MP4 named like a movie into TS Analyzer -> confirm line with the PQ alternative
  await page.ev(`TsUpload.add([mk('clip.mp4', 1, 'mp4')])`);
  check(`${tag} MP4 to TS Analyzer asks`, await page.waitFor(`document.querySelector('.upload-item[data-state="confirm"]')`, 4000));
  check(`${tag} confirm line takes focus on its first button`, await page.ev(`return document.activeElement?.dataset?.act === 'confirm-alt'`));
  await page.shot(path.join(SHOTS, `confirm-${tag}.png`));
  await page.key('Escape', 'Escape', 27);
  check(`${tag} Escape picks Skip`, await page.waitFor(`!document.querySelector('.upload-item[data-state="confirm"]')`, 3000));
  // 4. non-media file is blocked at once, no request
  await page.ev(`TsUpload.add([mk('notes.txt', 0.01, 'x')])`);
  check(`${tag} .txt blocked`, await page.waitFor(`document.querySelector('.upload-item[data-state="blocked"] .upload-item-msg')?.textContent.includes('not a video file')`, 3000));
  await page.ev(`document.querySelector('#upload-queue .upq-clear').click()`);
  await sleep(200);
  // 5. 507 pause with a reason, resume
  await page.ev(`TsUpload.add([mk('full-disk.ts', 200, 'ts')])`);
  check(`${tag} server pause shows the reason`, await page.waitFor(`/not enough free space/.test(document.querySelector('.upload-item[data-state="paused"] .upload-item-label')?.textContent || '')`, 25000));
  await page.ev(`document.querySelector('.upload-item[data-state="paused"] [data-act=toggle]').click()`);
  check(`${tag} resumed after 507 finishes`, await page.waitFor(`document.querySelector('.upload-item[data-state="finished"]')`, 25000));
  // 6. cancel with data on the server asks; keep uploading
  await page.ev(`document.querySelector('#upload-queue .upq-clear').click()`);
  await page.ev(`TsUpload.add([mk('cancel-me.ts', 200, 'ts')])`);
  await page.waitFor(`Uploads.items.some((i) => i.url && i.state === 'uploading')`, 10000);
  // pretend 1 GiB is already on the server (the rule is on bytes sent, not on the file size)
  await page.ev(`const i = Uploads.items.find((x) => x.state === 'uploading'); i.sent = 2 ** 30; document.querySelector('.upload-item [data-act=cancel]').click()`);
  await sleep(400);
  check(`${tag} Cancel above 1 GiB asks inline`, await page.ev(`return /Stop and delete/.test(document.querySelector('.upload-item-msg')?.textContent || '')`));
  await page.ev(`document.querySelector('[data-act=cancel-yes]')?.click()`);
  await sleep(300);
  check(`${tag} no horizontal scroll`, await page.ev(`return document.documentElement.scrollWidth <= window.innerWidth + 1`), await page.ev(`return document.documentElement.scrollWidth + ' vs ' + window.innerWidth`));
  // 7. PQ header and drop role line
  await page.ev(`document.querySelector('[data-view="quality"]').click()`);
  await sleep(500);
  check(`${tag} PQ has Upload masters and Upload encodes buttons`, await page.ev(`return /Upload masters/.test(document.querySelector('#pq-upload-masters-btn').textContent) && /Upload encodes/.test(document.querySelector('#pq-upload-encodes-btn').textContent)`));
  await page.ev(`pqAskRole([mk('a.mxf', 0.1, 'x'), mk('b.mxf', 0.1, 'x')])`);
  await page.shot(path.join(SHOTS, `pq-${tag}.png`));
  check(`${tag} drop role line`, await page.ev(`return /Add 2 files as:/.test(document.querySelector('#pq-drop-role').textContent)`));
  await page.key('Escape', 'Escape', 27);
  check(`${tag} Escape cancels the role line`, await page.ev(`return document.querySelector('#pq-drop-role').hidden`));
  // 8. large-file hint lists the enabled upload server
  await page.ev(`largeFileHint('test')`);
  check(`${tag} large-file hint lists SFTP endpoint`, await page.waitFor(`document.querySelector('#upload-hint').textContent.includes('sftp://lab.example:22/inbox')`, 3000));
  await page.shot(path.join(SHOTS, `hint-${tag}.png`));
  await page.ev(`document.querySelector('#upload-hint .icon').click()`);
  // 9. interrupted after reload
  await page.ev(`document.querySelector('[data-view="analysis"]').click()`);
  await page.ev(`TsUpload.add([mk('reload-me.ts', 200, 'ts')])`);
  await page.waitFor(`Uploads.items.some((i) => i.sent > 70 * 2 ** 20 && i.offset > 0)`, 20000);
  await page.ev(`document.querySelector('.upload-item [data-act=toggle]').click()`);
  await sleep(500);
  await page.goto(APP, 2500);
  await page.ev(MAKE);
  check(`${tag} interrupted row after reload`, await page.waitFor(`document.querySelector('.upload-item[data-state="interrupted"]')`, 6000));
  await page.shot(path.join(SHOTS, `interrupted-${tag}.png`));
  await page.ev(`document.querySelector('[data-act=discard]').click()`);
  check(`${tag} discard removes it`, await page.waitFor(`!document.querySelector('.upload-item')`, 3000));
  // 10. import flow has no Preview and no bare input
  await page.ev(`document.querySelector('[data-admin="inputs"]') ? 0 : 0; location.hash = '#admin/inputs'`);
  await sleep(500);
  await page.ev(`importOpen(new File([new Uint8Array(100)], 'inputs.xlsx'))`);
  check(`${tag} import preview runs at once`, await page.waitFor(`/1 additions/.test(document.querySelector('#import-message').textContent)`, 3000));
  check(`${tag} import dialog has Choose another file and no Preview button`, await page.ev(`const d = document.querySelector('#import-dialog'); return !!d.querySelector('#import-choose') && ![...d.querySelectorAll('button')].some((b) => /Preview/.test(b.textContent))`));
  await page.shot(path.join(SHOTS, `import-${tag}.png`));
  await page.ev(`document.querySelector('#import-dialog').close()`);
}

try {
  await run(1280, 900, false);
  await run(375, 812, true);
} finally {
  console.log('errors/console:', JSON.stringify(page.logs.filter((l) => /^(error|EXC)/.test(l)).slice(0, 8)), 'failed requests:', JSON.stringify(page.failed.slice(0, 6)));
  page.close();
  process.exit(bad ? 1 : 0);
}
