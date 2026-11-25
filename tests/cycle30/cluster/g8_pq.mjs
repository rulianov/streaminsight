import { launch, Page, sleep } from './cdp.mjs';
const S = process.argv[2];
const { proc, ws } = await launch(9390, `${S}/profileP`);
const pg = new Page(ws); await pg.init(1280, 900, false);
await pg.goto('http://streaminsight.example.org/', 800);
await pg.waitFor(`document.querySelector('.stream-card')`);
await pg.ev(`document.querySelector('.tab[data-view=quality]').click()`); await sleep(4000);
console.log(await pg.ev(`const out={};for(const s of document.querySelectorAll('#quality select')){const m=[...s.options].filter(o=>/c30t/.test(o.text));if(m.length)out[s.id||s.name]=m.slice(0,3).map(o=>o.text.replace(/\\s+/g,' '))}
 const rows=[...document.querySelectorAll('#quality .lib-table tbody tr')].filter(r=>/c30t|-g[0-9a-f]{6}/.test(r.innerText)).slice(0,3).map(r=>r.innerText.replace(/\\s+/g,' ').slice(0,200));return JSON.stringify({out,rows})`));
// library in Admin
await pg.ev(`document.querySelector('.tab[data-view=admin]').click()`); await sleep(3000);
console.log('admin', await pg.ev(`const r=[...document.querySelectorAll('#admin tr, #admin li')].filter(r=>/c30t g8|g6dfa38|gefc336/.test(r.innerText)).slice(0,3).map(r=>r.innerText.replace(/\\s+/g,' ').slice(0,200));return JSON.stringify(r)`));
pg.close(); proc.kill();
