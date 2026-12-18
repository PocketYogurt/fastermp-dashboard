// Measure a rendered admin page in a real browser (Playwright, Chromium).
//
//   node check_page.js [file ...]        default: served.html old.html
//
// The page is opened from disk, so its API calls fail by design ("Fetch API
// cannot load file://...") and those are not reported as page errors.
//
// One-time setup in the directory holding the pages (the playwright module is
// not inside the browser image):
//   docker run --rm -v /tmp/agent-check:/work -w /work node:22-slim \
//       sh -c "npm i playwright@1.44 --silent"
//   cp tools/agent-checks/check_page.js /tmp/agent-check/
// Then:
//   docker run --rm -v /tmp/agent-check:/work -w /work \
//       -e PLAYWRIGHT_BROWSERS_PATH=/ms-playwright \
//       mcr.microsoft.com/playwright:v1.44.0-jammy sh -c "node /work/check_page.js"
//
// It answers what a screenshot cannot: which controls are actually visible,
// is a card left standing with nothing in it, did the page throw, does it
// scroll sideways at 375 px.
const { chromium } = require('playwright');
const path = require('path');

const IDS = (process.env.AGENT_IDS ||
  'b195Cops,b195MaxWanted,b195Nameplates,b195Anticheat,b195PartCash,b195PartDoors,' +
  'b194Empty,flWanted,cfgName').split(',');
const TABS = ['world', 'settings', 'admins'];

// loading from file:// makes every API call fail; that is not the page's fault
function noise(msg) {
  return msg.indexOf('Fetch API cannot load file://') >= 0;
}

async function run(file) {
  const browser = await chromium.launch();
  const page = await browser.newPage({ viewport: { width: 1280, height: 1000 } });
  const errors = [];
  page.on('pageerror', e => errors.push('pageerror: ' + e.message));
  page.on('console', m => {
    if (m.type() === 'error' && !noise(m.text())) errors.push('console: ' + m.text());
  });

  await page.goto('file://' + path.resolve(file));
  await page.waitForTimeout(200);

  const visible = {};
  const panes = {};
  for (const tab of TABS) {
    await page.evaluate(t => showTab(t), tab);
    await page.waitForTimeout(200);
    const r = await page.evaluate(({ tab, ids }) => {
      const by = {};
      for (const id of ids) {
        const el = document.getElementById(id);
        if (el && el.offsetParent !== null) by[id] = true;
      }
      const pane = document.querySelector('.pane[data-pane="' + tab + '"]');
      const cards = [...pane.querySelectorAll('.card')].filter(c => c.offsetParent !== null);
      const empty = cards.filter(c =>
        c.querySelectorAll('input,select').length > 0 &&
        [...c.querySelectorAll('input,select')].filter(e => e.offsetParent !== null).length === 0)
        .map(c => ((c.querySelector('h2') || {}).textContent || '?')
          .replace(/\s+/g, ' ').trim().slice(0, 30));
      return {
        visible: by,
        cards: cards.length,
        titles: cards.map(c => ((c.querySelector('h2') || {}).textContent || '?')
          .replace(/\s+/g, ' ').trim().slice(0, 26)),
        emptyCards: empty,
      };
    }, { tab, ids: IDS });
    Object.assign(visible, r.visible);
    panes[tab] = { cards: r.cards, titles: r.titles, emptyCards: r.emptyCards };
  }

  await page.setViewportSize({ width: 375, height: 900 });
  await page.evaluate(() => showTab('world'));
  await page.waitForTimeout(200);
  const mobile = await page.evaluate(() => ({
    scrollW: document.documentElement.scrollWidth,
    clientW: document.documentElement.clientWidth,
  }));

  console.log('=== ' + file);
  console.log('VISIBLE ' + JSON.stringify(visible));
  for (const k of Object.keys(panes)) console.log(' ' + k + ': ' + JSON.stringify(panes[k]));
  console.log('MOBILE  scrollW=' + mobile.scrollW + ' clientW=' + mobile.clientW +
              (mobile.scrollW > mobile.clientW ? '  <-- SIDEWAYS SCROLL' : ''));
  console.log('ERRORS  ' + JSON.stringify(errors));
  await browser.close();
}

(async () => {
  const files = process.argv.slice(2);
  if (!files.length) files.push('served.html', 'old.html');
  for (const f of files) await run(f);
})();
