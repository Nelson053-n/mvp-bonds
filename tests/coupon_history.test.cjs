const {test} = require('node:test');
const assert = require('node:assert/strict');
const vm = require('node:vm');
const src = require('node:fs').readFileSync('app/ui/static/app.js', 'utf8');
const block = src.slice(src.indexOf('const historyBox ='), src.indexOf('          _pendingRemovalTickers = [];', src.indexOf('const historyBox =')));
const flush = () => new Promise(resolve => setImmediate(resolve));
function setup() {
  const events = {}, nodes = {}, requests = [], pages = [];
  const node = () => ({
    style: {}, children: [], scrollTop: 0,
    get scrollHeight() { return this.children.length * 100; },
    append(...items) { this.children.push(...items); },
    prepend(...items) { this.children.unshift(...items); },
    replaceChildren() { this.children = []; },
    getClientRects() { return [1]; },
    addEventListener(k, f) { events[k] = f; }
  });
  const ctx = {
    document: {...node(), getElementById: id => nodes[id] ??= node(), createElement: node},
    portfolioId: 1, _currentSyncPortfolioId: null, URLSearchParams, AbortSignal,
    setInterval(fn, ms) { assert.equal(ms, 15000); events.tick = fn; return 1; },
    clearInterval() { delete events.tick; },
    async apiFetch(url) {
      requests.push(url);
      const page = await pages.shift();
      return {ok: !!page, json: async () => page};
    }
  };
  vm.runInNewContext(block + '\n} this.select=loadTbankSyncStatus;', ctx);
  const box = nodes['coupon-history'], runs = nodes['coupon-runs'];
  const select = id => ctx.select(ctx.portfolioId = id);
  select(1);
  const toggle = async open => { box.open = open; events.toggle(); await flush(); };
  return {events, nodes, pages, requests, ctx, select, toggle, runs, box, older:nodes['older-checks']};
}
const page = (ids, more=false) => ({items:ids.map(id => ({id, checked_at:id*1000, status:'ok', source:id===2?'manual':'auto'})), more});

test('live refresh keeps previous pages, labels, scroll and pagination cursor', async () => {
  const {events, pages, requests, toggle, runs, older} = setup();
  pages.push(page([2],true),page([1],true),page([3,2]),page([3,2]),page([]));
  await toggle(true);
  await older.onclick();
  runs.scrollTop = 25;
  await events.tick();
  await events.tick();
  assert.equal(runs.children.length,3);
  assert.match(runs.children[0].children[0].textContent,/Автоматически/);
  assert.match(runs.children[1].children[0].textContent,/Вручную/);
  assert.equal(runs.scrollTop,125);
  await older.onclick();
  assert.match(requests.at(-1),/before=1/);
  await toggle(false);
  assert.equal(events.tick,undefined);
});
test('empty history, hidden tabs, recovery and multi-page catch-up', async () => {
  const {events,pages,requests,ctx,toggle,runs,box} = setup();
  pages.push(page([]),page([1]),null,page([4,3],true),page([2,1]));
  await toggle(true);
  ctx.document.hidden=true;
  await events.tick();
  assert.equal(requests.length,1);
  ctx.document.hidden=false;
  await events.visibilitychange();
  await events.tick();
  assert.equal(runs.children.length,1);
  await events.tick();
  assert.equal(runs.children.length,4);
  assert.equal(runs.scrollTop,0);
  box.getClientRects=()=>[];
  await events.tick();
  assert.equal(requests.length,5);
});
test('no overlap or stale data on portfolio change', async () => {
  const {events,pages,requests,select,toggle,runs} = setup();
  let resolve;
  pages.push(new Promise(r=>{resolve=r;}),page([2]));
  await toggle(true);
  await events.tick();
  assert.equal(requests.length,1);
  await select(2);
  resolve(page([1]));
  await flush();
  assert.equal(runs.children.length,1);
  assert.match(runs.children[0].children[0].textContent,/Вручную/);
});
