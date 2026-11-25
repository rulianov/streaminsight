// G8 phase A: Group captures strip of a RUNNING group + Add companion flow (keyboard only), desktop and 375 px. Read-only on server state.
import { launch, Page, sleep } from './cdp.mjs';
const [S, W] = [process.argv[2], +process.argv[3]];
const { proc, ws } = await launch(9340 + (W % 100), `${S}/profileA${W}`);
const pg = new Page(ws); await pg.init(W, W < 600 ? 800 : 900, W < 600);
await pg.goto('http://streaminsight.example.org/', 1000);
console.error('cards ready', await pg.waitFor(`document.querySelector('.stream-card[data-id="la"] [data-act]')`));
const out = {};
out.strip = await pg.ev(`const s=document.querySelector('#group-captures');return {visible:getComputedStyle(s).display!=='none',text:s.innerText.replace(/\\s+/g,' ').slice(0,700),members:s.querySelectorAll('.gc-members li').length,stopAll:[...s.querySelectorAll('button')].map(b=>b.innerText)}`);
out.card = await pg.ev(`const c=document.querySelector('.stream-card[data-id="la"]');return {text:c.innerText.replace(/\\s+/g,' ').slice(0,400),buttons:[...c.querySelectorAll('button')].map(b=>b.innerText)}`);
out.overflowMain = await pg.ev(`return {sw:document.documentElement.scrollWidth,iw:innerWidth}`);
await pg.shot(`${S}/ui-A-strip-${W}.png`);
// dialog on a stream that is not recording
await pg.waitFor(`document.querySelector('.stream-card[data-id="hallmark"] [data-act=capture]')`); await pg.ev(`document.querySelector('.stream-card[data-id="hallmark"] [data-act=capture]').click()`); console.error('dialog open', await pg.waitFor(`document.querySelector('#capture-dialog').open`)); await sleep(1500);
out.dialog = await pg.ev(`const d=document.querySelector('#capture-dialog');return {open:d.open,streamsHidden:document.querySelector('#capture-streams').classList.contains('hidden'),addText:document.querySelector('#cs-add').innerText,submit:document.querySelector('#capture-submit').innerText,summaryHidden:document.querySelector('#cs-summary').classList.contains('hidden')}`);
await pg.ev(`document.querySelector('#cs-add').focus(); document.querySelector('#cs-add').click()`); await sleep(500);
out.picker = await pg.ev(`const l=[...document.querySelectorAll('#cs-list [role=option]')];return {active:document.activeElement.id,expanded:document.querySelector('#cs-search').getAttribute('aria-expanded'),n:l.length,
  disabled:l.filter(o=>o.getAttribute('aria-disabled')==='true').map(o=>o.getAttribute('aria-label')||o.innerText).map(t=>t.replace(/\\s+/g,' ').slice(0,160))}`);
await pg.type('tsn'); await sleep(300);
out.filtered = await pg.ev(`return [...document.querySelectorAll('#cs-list [role=option]')].map(o=>o.innerText.replace(/\\s+/g,' ').slice(0,100))`);
await pg.key('ArrowDown', 'ArrowDown', 40); await pg.key('Enter', 'Enter', 13); await sleep(500);
out.afterAdd = await pg.ev(`return {chips:[...document.querySelectorAll('#cs-chips li')].map(c=>c.innerText.replace(/\\s+/g,' ')),summary:document.querySelector('#cs-summary').innerText,submit:document.querySelector('#capture-submit').innerText,note:!document.querySelector('#cs-note').classList.contains('hidden'),onstop:!document.querySelector('#cs-onstop').classList.contains('hidden'),focus:document.activeElement.id,
   aria:[...document.querySelectorAll('#cs-chips [aria-label]')].map(x=>x.getAttribute('aria-label'))}`);
await pg.shot(`${S}/ui-A-dialog-${W}.png`);
// Escape closes the picker only
await pg.key('Escape', 'Escape', 27); await sleep(300);
out.escape = await pg.ev(`return {dialogOpen:document.querySelector('#capture-dialog').open}`);
// re-open picker, Backspace on empty search removes the last chip
await pg.ev(`document.querySelector('#cs-add').click()`); await sleep(300);
await pg.key('Backspace', 'Backspace', 8); await sleep(300);
out.afterBackspace = await pg.ev(`return {chips:document.querySelectorAll('#cs-chips li').length,submit:document.querySelector('#capture-submit').innerText}`);
out.overflowDialog = await pg.ev(`const d=document.querySelector('#capture-dialog');return {sw:d.scrollWidth,cw:d.clientWidth,docsw:document.documentElement.scrollWidth,iw:innerWidth}`);
await pg.ev(`document.querySelector('#cancel-capture').click()`);
out.consoleErrors = pg.logs.filter(l=>/error|EXC/i.test(l)); out.failed = pg.failed;
console.log(JSON.stringify(out, null, 1));
pg.close(); proc.kill();
