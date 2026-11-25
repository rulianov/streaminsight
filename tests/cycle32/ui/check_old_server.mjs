// The new UI against a server without X-SI-Content-Check (WP2 not deployed): names are checked in the browser and block.
//   python3 tests/cycle32/ui/fake_backend.py --old-server --port 18033 --rate 40 &
//   node tests/cycle32/ui/check_old_server.mjs [http://127.0.0.1:18033/]
import { launch, Page, sleep } from '../../cycle30/cluster/cdp.mjs';
import fs from 'node:fs';
import os from 'node:os';
import path from 'node:path';

const APP = process.argv[2] || 'http://127.0.0.1:18033/';
const { ws } = await launch(9233, fs.mkdtempSync(path.join(os.tmpdir(), 'cycle32-old-')));
const page = new Page(ws);
let bad = 0;
const check = (name, ok, extra = '') => {
  if (!ok) bad++;
  console.log(`${ok ? 'ok  ' : 'FAIL'} ${name}${extra ? ' · ' + extra : ''}`);
};
await page.init(1280, 900, false);
await page.goto(APP);
await page.ev(`window.mk = (name, kb) => { const u = new Uint8Array(kb * 1024); for (let i = 0; i < u.length; i += 188) u[i] = 0x47; return new File([u], name); }`);
await page.ev(`document.querySelector('[data-view="analysis"]').click()`);
check('contentCheck flag is off', await page.ev(`await tusAvailable(); return Uploads.contentCheck === false && Uploads.tus === true`));
await page.ev(`TsUpload.add([mk('dump.tp', 64)])`);
check('.tp is blocked with the rename text', await page.waitFor(`document.querySelector('.upload-item[data-state="blocked"] .upload-item-msg')?.textContent.includes('rename the file or update StreamInsight')`, 3000));
await page.ev(`TsUpload.add([mk('feed.ts', 64)])`);
check('.ts uploads and finishes', await page.waitFor(`document.querySelector('.upload-item[data-state="finished"]')`, 8000));
await page.ev(`PQ.uploadMasters.add([mk('master.mxf', 64)])`);
check('PQ .mxf uploads and offers Compare against this master', await page.waitFor(`[...document.querySelectorAll('.upload-item-next button')].some((b) => /Compare against this master/.test(b.textContent))`, 8000));
console.log('errors:', JSON.stringify(page.logs.filter((l) => /^(error|EXC)/.test(l))));
page.close();
await sleep(100);
process.exit(bad ? 1 : 0);
