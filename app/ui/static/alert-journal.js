const alertJournal = (() => {
  const el = id => document.getElementById(id);
  let session;
  function clear() {
    session = null;
    el('alert-tools').hidden = true;
    el('alert-log').open = false;
    el('alert-history').replaceChildren();
    el('anomalies-list').replaceChildren();
    el('alert-feedback').textContent = '';
    el('anomalies-banner').style.display = 'none';
    el('alert-close-all').onclick = null;
  }
  function start(scope, archive, request, current) {
    session = {scope, archive, request, current, alerts:[]};
    el('alert-tools').hidden = false;
    if (!archive) el('alert-feedback').textContent = 'Не удалось загрузить журнал. Обновите страницу.';
    draw();
  }
  async function dismiss(batch) {
    const s = session;
    if (!s || !s.current() || s.busy || !batch.length) return;
    s.busy = true;
    el('alert-feedback').textContent = 'Сохранение…';
    try {
      const response = await s.request('/portfolios/' + s.scope + '/alert-journal', {
        method:'POST', headers:{'Content-Type':'application/json'},
        body:JSON.stringify(batch.map(({key,text}) => ({key,text})))
      });
      if (!response.ok) throw Error();
      const history = await response.json();
      if (session !== s || !s.current()) return;
      s.archive = history;
      el('alert-feedback').textContent = '';
      draw();
    } catch (_) {
      if (session === s && s.current()) el('alert-feedback').textContent = 'Закрытие не сохранено. Повторите попытку.';
    } finally {s.busy = false;}
  }
  function draw() {
    const s = session;
    if (!s || !s.current()) return;
    const closed = new Set(), levels = new Map();
    for (const a of s.archive || []) {
      closed.add(a.key);
      try {
        const [kind, members] = JSON.parse(a.key);
        if (kind === 'yield-group') for (const [id,level] of members) levels.set(id, Math.max(level, levels.get(id) ?? -1));
      } catch (_) {}
    }
    const order = {high:0, medium:1, low:2};
    const active = s.alerts.map(a => ({...a, key:JSON.stringify(a.members ? ['yield-group',a.members] :
      [a.type,a.ticker,a.event || '',a.severity])})).filter(a => !closed.has(a.key) &&
      (!a.members || a.members.some(([id,level]) => (levels.get(id) ?? -1) < level)))
      .sort((a,b) => order[a.severity]-order[b.severity]);
    const history = el('alert-history'), list = el('anomalies-list');
    history.replaceChildren(); list.replaceChildren();
    el('alert-count').textContent = '· новых: ' + active.length;
    el('anomalies-banner').style.display = active.length ? '' : 'none';
    el('alert-close-all').onclick = () => dismiss(active);
    function line(target, text, color, item) {
      const row = document.createElement('div');
      row.style.cssText = 'display:flex;align-items:flex-start;gap:10px;padding:8px 0;font-size:13px;line-height:1.55;white-space:pre-line;overflow-wrap:anywhere';
      const body = document.createElement('span'); body.textContent = text;
      body.style.cssText = 'flex:1;min-width:0;padding-left:10px;border-left:3px solid ' + color;
      row.append(body);
      if (item) {
        const btn = document.createElement('button'); btn.type = 'button'; btn.className = 'btn btn-secondary';
        btn.textContent = 'Закрыть'; btn.onclick = () => dismiss([item]); row.append(btn);
      }
      target.append(row);
    }
    const more = document.createElement('details');
    const title = document.createElement('summary'); title.textContent = 'Ещё уведомлений: ' + (active.length - 5); more.append(title);
    for (const [i,a] of active.entries()) {
      const color = a.color || ({high:'#dc2626',medium:'#f59e0b',low:'#64748b'})[a.severity];
      line(i < 5 ? list : more, a.text, color, a);
      line(history, 'Новое · ' + a.text, color);
    }
    if (active.length > 5) list.append(more);
    if (active.some(a => a.members)) {
      const note = document.createElement('small');
      note.textContent = 'На ' + s.date.split('-').reverse().join('.') + '. Доходность не гарантирована. Стоимость позиции — не прогноз потерь.';
      list.append(note);
    }
    for (const a of s.archive || []) line(history, 'Закрыто · ' + new Date(a.closed).toLocaleString('ru-RU') + '\n' + a.text, '#64748b');
    if (!history.childElementCount) history.textContent = s.archive ? 'Уведомлений пока нет' : 'Журнал недоступен';
  }
  function render(alerts, date) {
    if (!session) return;
    Object.assign(session, {alerts,date}); draw();
  }
  return {clear, start, render};
})();
