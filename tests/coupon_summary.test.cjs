const {test} = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const src = fs.readFileSync('app/ui/static/app.js','utf8');
const fn = name => {
  const start = src.indexOf('function '+name+'(');
  assert.notEqual(start, -1);
  return src.slice(start, src.indexOf('\n      }',start)+8);
};
function render(rows, closed, mode, redeemed = 0, salesProfit = 0) {
  const nodes = {};
  const ctx = {
    tableRows:rows, salesProfit, closedCoupons:closed, redemptionProfit:redeemed, window:{_profitMode:mode}, isAllMode:false,
    document:{getElementById:id=>id.startsWith('stat-risk') ? null : (nodes[id]??={style:{}})},
    portfolios:[], t:x=>x, fmt:String, roundTo2:v=>Math.round(v*100)/100, _applyRfTax:v=>v,
    animateCounter:(el,val)=>{el.value=val;}
  };
  vm.runInNewContext(['portfolioSupportsFull','calculateSummary','updateStatCards'].map(fn).join('\n')+
    '\nsummary=calculateSummary(tableRows); full=portfolioSupportsFull(); updateStatCards(summary);',ctx);
  return {profit:nodes['stat-profit'].value, text:nodes['stat-profit-sub'].innerHTML, ...ctx.summary, full:ctx.full};
}
const row={type:'bond',current_value:1010,quantity:1,purchase_price:950,profit:50,
  aci:10,day_profit:9,prev_close_value:1001,realized_coupons:600,full_profit:660,coupon:20,coupon_period:182};
test('include closed coupons once in full mode only',()=>{
  const r=render([row],400,'full');
  assert.equal(r.profit,1060);
  assert.equal(r.totalRealizedCoupons,1000);
  assert.match(r.text,/1\s?000/);
  assert.equal(r.totalAssets,1010);
  assert.equal(r.totalInvested,950);
  assert.equal(r.annualIncome,40);
  assert.equal(render([row],400,'day').profit,9);
  assert.equal(render([row],400,'total').profit,50);
});
test('re-entry contributes only the active aggregate',()=>{
  const r=render([{...row,realized_coupons:1000,full_profit:1060}],0,'full');
  assert.equal(r.totalRealizedCoupons,1000);
  assert.equal(r.profit,1060);
});
test('closed-only portfolio retains kopecks and full mode',()=>{
  const r=render([],400.62,'full');
  assert.equal(r.profit,400.62);
  assert.equal(r.full,true);
  assert.match(r.text,/400,62/);
  assert.equal(r.totalAssets,0);
  assert.equal(r.annualIncome,0);
});

test('coupon warning follows the selected portfolio and clears on recovery', () => {
  const el = {dataset:{}};
  const ctx = {portfolioId:1,isAllMode:false,document:{getElementById:()=>el}};
  vm.runInNewContext(fn('showCouponWarning'),ctx);
  ctx.showCouponWarning(1,'duplicate');
  assert.equal(el.hidden,false);
  assert.match(el.textContent,/duplicate/);
  ctx.showCouponWarning(2,'stale');
  assert.match(el.textContent,/duplicate/);
  ctx.showCouponWarning(1,null);
  assert.equal(el.hidden,true);
  ctx.isAllMode=true;
  ctx.showCouponWarning(1,'stale');
  assert.equal(el.hidden,true);
});
test('redemption adds only net capital result to full profit',()=>{
  const r=render([],60,'full',896);
  assert.equal(r.profit,956);
  assert.equal(r.totalRealizedCoupons,60);
  assert.equal(r.totalAssets,0);
  assert.equal(render([],0,'full',-7).profit,-7);
  assert.equal(render([row],60,'total',896).profit,50);
});

test('sales affect full profit once, independently of redemptions and coupons',()=>{
  assert.equal(render([row],400,'full',100,-50).profit,1110);
  assert.equal(render([row],400,'day',100,-50).profit,9);
  assert.equal(render([],0,'full',0,-50).profit,-50);
});
