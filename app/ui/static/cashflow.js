// Calendar API supplies kopecks; principal is not coupon income.
function cashPlan(months, tax, goal, rate) {
  let balance = 0, extra = 0;
  return months.map(m => {
    const net = m.coupon - Math.round(m.coupon * tax / 100);
    const interest = Math.round(balance * rate / 1200);
    balance += interest + net;
    extra += interest;
    return {...m, net, extra, gap: Math.max(0, Math.round(goal * 100) - net)};
  });
}

function showCashCalendar(data) {
  const panel = document.getElementById('cash-plan');
  if (!panel) return;
  const output = panel.querySelector('tbody');
  const summary = panel.querySelector('output');
  output.replaceChildren();
  summary.textContent = '';
  panel.oninput = null;
  panel.style.display = data ? 'block' : 'none';
  if (!data) return;
  function refresh() {
    output.replaceChildren();
    const controls = Array.from(panel.querySelectorAll('select,input'));
    if (!controls.every(el => el.checkValidity())) {
      summary.textContent = 'Проверьте значения цели и ставки.';
      return;
    }
    const [n, tax, target, rate] = controls.map(el => Number(el.value));
    const rows = cashPlan(data.months.slice(0, n), tax, target, rate);
    const money = x => (x / 100).toLocaleString('ru-RU', {maximumFractionDigits:2}) + ' ₽';
    const mean = rows.reduce((s,r) => s + r.net, 0) / n;
    summary.textContent = 'С ' + data.start + ' · Купоны после налога в среднем: ' + money(mean)
      + '/мес. · Ниже цели: ' + rows.filter(r => r.gap > 0).length + ' из ' + n
      + ' · Дополнительно при реинвестировании: ' + money(rows[n-1].extra)
      + (data.missing_dates ? ' · Позиций без даты купона: ' + data.missing_dates : '');
    for (const r of rows) {
      const row = output.insertRow();
      const notes = [...r.offers];
      if (r.unknown) notes.push('Нет суммы: ' + r.unknown);
      for (const value of [r.month, money(r.coupon), money(r.net), money(r.maturity),
        r.gap ? money(r.gap) : '—', notes.join('; ') || '—']) {
        row.insertCell().textContent = value;
      }
    }
  }
  panel.oninput = refresh;
  refresh();
}
