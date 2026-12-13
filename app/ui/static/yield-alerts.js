// Only thresholds are stored on this device, never positions or values.
function yieldAlerts(data, redraw) {
  const controls = document.getElementById('yield-limits');
  if (!controls) return [];
  controls.hidden = !data?.groups?.length;
  controls.onsubmit = null;
  if (controls.hidden) return [];
  const key = 'bondai-yield-limits-v1';
  const inputs = [...controls.querySelectorAll('input')];
  const message = controls.querySelector('output');
  const valid = v => Array.isArray(v) && v.length === 3 && v.every((n,i) =>
    Number.isFinite(n) && n > 0 && n <= 10000 && (!i || n > v[i-1]));
  let limits = [40,60,100];
  try {
    const saved = JSON.parse(localStorage.getItem(key));
    if (valid(saved)) limits = saved;
  } catch (_) {}
  inputs.forEach((input,i) => input.value = limits[i]);
  message.textContent = '';
  controls.onsubmit = event => {
    event.preventDefault();
    const next = inputs.map(input => input.valueAsNumber);
    if (!valid(next)) {message.textContent = 'Введите три возрастающих положительных порога.'; return;}
    try {localStorage.setItem(key, JSON.stringify(next));}
    catch (_) {message.textContent = 'Браузер не разрешил сохранить настройки.'; return;}
    redraw();
    message.textContent = 'Сохранено в этом браузере';
  };
  const date = d => d.split('-').reverse().join('.');
  const pct = v => v.toFixed(2).replace('.',',') + '%';
  const result = [];
  for (const g of data.groups) {
    const hits = g.issues.filter(i => i.yield_pct >= limits[0]).sort((a,b) => b.yield_pct-a.yield_pct);
    if (!hits.length) continue;
    const max = hits[0].yield_pct, min = hits[hits.length-1].yield_pct;
    const level = max > limits[2] ? 2 : max >= limits[1] ? 1 : 0;
    const label = ['Повышенная','Высокая','Экстремальная'][level];
    const range = min === max ? pct(max) : pct(min).slice(0,-1) + '–' + pct(max);
    const lines = [g.name + ' · ' + label + ' доходность MOEX: ' + range];
    if (data.total > 0 && g.value > 0) lines.push('Все позиции эмитента: ' + g.value.toLocaleString('ru-RU') +
      ' ₽ · ' + pct(100*g.value/data.total) + ' оценённых облигаций');
    const next = hits.flatMap(i => [i.coupon, i.maturity]).filter(Boolean).sort()[0];
    if (next) lines.push('Ближайший купон или погашение: ' + date(next));
    for (const i of hits) {
      const parts = [i.ticker, pct(i.yield_pct)];
      if (i.discount != null) parts.push(i.discount === 0 ? 'по номиналу' :
        (i.discount > 0 ? 'дисконт ' : 'премия ') + pct(Math.abs(i.discount)));
      if (i.maturity) parts.push('погашение ' + date(i.maturity));
      if (i.offer) parts.push('проверьте условия оферты ' + date(i.offer));
      lines.push(parts.join(' · '));
    }
    result.push({severity:['low','medium','high'][level],color:['#eab308','#f97316','#dc2626'][level],
      members:hits.map(i => [i.ticker, i.yield_pct > limits[2] ? 2 : i.yield_pct >= limits[1] ? 1 : 0])
        .sort((a,b) => a[0].localeCompare(b[0])), peak:max,text:lines.join('\n')});
  }
  return result.sort((a,b) => b.peak-a.peak);
}
