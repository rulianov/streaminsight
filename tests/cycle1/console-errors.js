// Optional helper for 02-tabs-load.sh (CHROME_CHECK=1): opens the UI, clicks every tab, fails on console errors.
// Usage: node console-errors.js <base-url> "<space separated data-view names>"
const puppeteer = require('puppeteer');
(async () => {
  const [base, viewList] = [process.argv[2], process.argv[3].split(/\s+/).filter(Boolean)];
  const browser = await puppeteer.launch({ args: ['--no-sandbox'] });
  const page = await browser.newPage();
  const errors = [];
  page.on('console', (m) => { if (m.type() === 'error') errors.push(m.text()); });
  page.on('pageerror', (e) => errors.push(String(e)));
  await page.goto(base + '/', { waitUntil: 'networkidle2' });
  for (const v of viewList) {
    await page.click(`button.tab[data-view="${v}"]`);
    await new Promise((r) => setTimeout(r, 1500));
  }
  await browser.close();
  if (errors.length) { console.error(errors.join('\n')); process.exit(1); }
})();
