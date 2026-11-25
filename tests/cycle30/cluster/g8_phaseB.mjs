// G8 phase B: start a 2-stream group from the dialog, Stop all in the strip, toast action, TS Analyzer grouping, Inspector/Alignment/PQ pickers, delete-group dialog.
import { launch, Page, sleep } from './cdp.mjs';
const [S, W] = [process.argv[2], +process.argv[3]];
const mode = process.argv[4] || 'full';   // full | delete-only
const { proc, ws } = await launch(9360 + (W % 100), `${S}/profileB${W}`);
const pg = new Page(ws); await pg.init(W, W < 600 ? 800 : 900, W < 600);
const out = {}; const step = async (n, f) => { try { out[n] = await f(); } catch (e) { out[n] = 'ERROR ' + String(e).slice(0, 300); } };
await pg.goto('http://streaminsight.example.org/', 800);
await pg.waitFor(`document.querySelector('.stream-card[data-id="la"] [data-act=capture]')`);
await step('open dialog and add companion (keyboard)', async () => {
  await pg.ev(`document.querySelector('.stream-card[data-id="la"] [data-act=capture]').click()`);
  await pg.waitFor(`document.querySelector('#capture-dialog').open`); await sleep(1200);
  await pg.ev(`document.querySelector('#cs-add').click()`); await sleep(300);
  await pg.type('euronews'); await sleep(300);
  await pg.key('ArrowDown', 'ArrowDown', 40); await pg.key('Enter', 'Enter', 13); await sleep(500);
  await pg.ev(`const l=document.querySelectorAll('#cs-chips input');l[0].value='Source';l[0].dispatchEvent(new Event('input',{bubbles:true}));l[1].value='Output';l[1].dispatchEvent(new Event('input',{bubbles:true}));document.querySelector('input[name=mode][value=manual]').click();const t=document.querySelector('[name=m_title]');t.value='c30t g8';t.dispatchEvent(new Event('input',{bubbles:true}));const r=document.querySelector('[name=m_reference]');r.value='c30t';`); await sleep(400);
  return pg.ev(`return {chips:[...document.querySelectorAll('#cs-chips li')].map(c=>c.innerText.replace(/\\s+/g,' ')),summary:document.querySelector('#cs-summary').innerText,submit:document.querySelector('#capture-submit').innerText,onstopVisible:!document.querySelector('#cs-onstop').classList.contains('hidden')}`);
});
await pg.shot(`${S}/ui-B-dialog-${W}.png`);
await step('start', async () => {
  await pg.ev(`document.querySelector('#capture-submit').click()`);
  const ok = await pg.waitFor(`document.querySelector('#group-captures .gc-group')`, 15000);
  await sleep(1500);
  return pg.ev(`return {strip:${'`'}${'`'}+document.querySelector('#group-captures').innerText.replace(/\\s+/g,' ').slice(0,300),dialogOpen:document.querySelector('#capture-dialog').open,toast:document.querySelector('#toast').innerText}`).then((r) => ({ ok, ...r }));
});
await pg.shot(`${S}/ui-B-strip-${W}.png`);
await sleep(20000);
await step('stop all', async () => {
  const btn = await pg.ev(`const b=[...document.querySelectorAll('#group-captures button')].find(b=>/Stop all/.test(b.innerText));if(b)b.click();return !!b`);
  await pg.waitFor(`/Group saved/.test(document.querySelector('#toast').innerText)`, 15000);
  return pg.ev(`return {clicked:${'true'},toast:document.querySelector('#toast').innerText.replace(/\\s+/g,' '),stripVisible:getComputedStyle(document.querySelector('#group-captures')).display!=='none'}`).then((r)=>({btn,...r}));
});
await pg.shot(`${S}/ui-B-saved-${W}.png`);
await step('toast action Open both', async () => {
  await pg.ev(`const b=document.querySelector('#toast button');if(b)b.click();`); await sleep(5000);
  return pg.ev(`return {view:document.querySelector('.tab.active').dataset.view,inspName:document.body.innerText.match(/c30t[^\\n]*/g)?.slice(0,4),toast:document.querySelector('#toast').innerText}`);
});
await step('inspector open', async () => pg.ev(`document.querySelector('.tab[data-view=inspector]').click();await new Promise(r=>setTimeout(r,2500));const v=document.querySelector('#inspector')||document.body;return {txt:v.innerText.replace(/\\s+/g,' ').slice(0,500)}`));
await pg.shot(`${S}/ui-B-inspector-${W}.png`);
await step('ts analyzer grouping', async () => {
  await pg.ev(`document.querySelector('.tab[data-view=analysis]').click()`); await sleep(2500);
  const opts = await pg.ev(`return [...document.querySelectorAll('#analyze-file option')].filter(o=>/c30t|Group/.test(o.text)).map(o=>(o.disabled?'[hdr] ':'')+o.text.replace(/\\s+/g,' '))`);
  await pg.ev(`const s=document.querySelector('#analyze-file');const o=[...s.options].find(o=>!o.disabled&&/c30t g8/.test(o.text));if(o){s.value=o.value;s.dispatchEvent(new Event('change',{bubbles:true}))}`); await sleep(3000);
  const bar = await pg.ev(`const b=document.querySelector('#analyze-group');return {hidden:b.classList.contains('hidden'),text:b.innerText.replace(/\\s+/g,' '),buttons:[...b.querySelectorAll('button')].map(x=>x.innerText+(x.disabled?' (disabled)':''))}`);
  const rep = await pg.ev(`return document.querySelector('#analysis')?.innerText.match(/Part of group[^\\n]*/)?.[0]||document.body.innerText.match(/Part of group[^\\n]*/)?.[0]||null`);
  return { opts, bar, reportLine: rep, sw: await pg.ev('return [document.documentElement.scrollWidth,innerWidth]') };
});
await pg.shot(`${S}/ui-B-analyzer-${W}.png`);
await step('picker texts (inspector/alignment/pq)', async () => {
  const sel = await pg.ev(`const out={};for(const s of document.querySelectorAll('select')){const m=[...s.options].filter(o=>/c30t g8/.test(o.text));if(m.length)out[s.id||s.name]=m.map(o=>o.text.replace(/\\s+/g,' ')).slice(0,2)}return out`);
  return sel;
});
await step('delete dialog (cancel then one then all)', async () => {
  await pg.ev(`const b=document.querySelector('#analyze-group [data-group-delete]');b.click()`); await sleep(800);
  const d1 = await pg.ev(`const d=document.querySelector('#group-delete-dialog');return {open:d.open,title:document.querySelector('#gd-title').innerText,text:document.querySelector('#gd-text').innerText,note:document.querySelector('#gd-note').innerText,buttons:[...d.querySelectorAll('button')].map(b=>b.innerText+(b.hidden||b.classList.contains('hidden')?' (hidden)':''))}`);
  await pg.shot(`${S}/ui-B-delete-${W}.png`);
  await pg.ev(`document.querySelector('#gd-cancel').click()`); await sleep(500);
  const afterCancel = await pg.ev(`return {open:document.querySelector('#group-delete-dialog').open}`);
  return { d1, afterCancel };
});
if (W < 600) {
  await step('delete one then all (375)', async () => {
    const sel = await pg.ev(`const s=document.querySelector('#analyze-file');const o=[...s.options].find(o=>!o.disabled&&/c30t g8 · Output/.test(o.text));s.value=o.value;s.dispatchEvent(new Event('change',{bubbles:true}));return o.text`); await sleep(3500);
    const hdr = await pg.ev(`return document.querySelector('#analysis').innerText.match(/Part of group[^\\n]*/)?.[0]||null`);
    await pg.ev(`document.querySelector('#delete-capture').click()`); await sleep(800);
    const d = await pg.ev(`const d=document.querySelector('#group-delete-dialog');return {open:d.open,text:document.querySelector('#gd-text').innerText,buttons:[...d.querySelectorAll('button')].filter(b=>!b.hidden&&!b.classList.contains('hidden')).map(b=>b.innerText),sw:[d.scrollWidth,d.clientWidth]}`);
    await pg.shot(`${S}/ui-B-delete1-${W}.png`);
    await pg.ev(`document.querySelector('#gd-one').click()`); await sleep(3000);
    const bar = await pg.ev(`const b=document.querySelector('#analyze-group');return {hidden:b.classList.contains('hidden'),text:b.innerText.replace(/\\s+/g,' '),buttons:[...b.querySelectorAll('button')].map(x=>x.innerText+(x.disabled?' (disabled)':'')),toast:document.querySelector('#toast').innerText}`);
    return { sel, hdr, d, bar };
  });
}
out.consoleErrors = pg.logs.filter((l) => /error|EXC/i.test(l)).slice(0, 8); out.failed = pg.failed.slice(0, 8);
console.log(JSON.stringify(out, null, 1));
pg.close(); proc.kill();
