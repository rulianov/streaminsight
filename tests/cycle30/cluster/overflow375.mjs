import { launch, Page, sleep } from './cdp.mjs';
const S = process.argv[2];
const { proc, ws } = await launch(9370, `${S}/profileO`);
const pg = new Page(ws); await pg.init(375, 800, false);
await pg.goto('http://streaminsight.example.org/', 800);
await pg.waitFor(`document.querySelector('.stream-card')`);
for (const v of ['overview','analysis','inspector','quality']) {
  await pg.ev(`document.querySelector('.tab[data-view=${v}]').click()`); await sleep(2500);
  console.log(v, await pg.ev(`const iw=innerWidth;const bad=[...document.querySelectorAll('#${v} *')].filter(e=>{const r=e.getBoundingClientRect();return r.width>0&&r.right>iw+1}).map(e=>e.tagName+'#'+e.id+'.'+String(e.className).slice(0,30)+' w='+Math.round(e.getBoundingClientRect().width)).slice(0,6);return JSON.stringify({sw:document.documentElement.scrollWidth,iw,bad})`));
}
pg.close(); proc.kill();
