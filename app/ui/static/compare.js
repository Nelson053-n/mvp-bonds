// Selected quotes stay in this tab. Keep dates visible when comparing pages.
(() => {
  const table = document.getElementById('cat-table');
  if (!table) return;
  const key = 'bond-compare-v1';
  const labels = ['Тикер','Название','Лет до погашения','Дюрация, лет','Доходность, % и горизонт',
    'Купон, %','Выплат в год','Закрытие, % и дата','Цена при +2 п.п., Δ %','Уровень листинга','Погашение','Оферта'];
  const comparisonLabels = [...labels, 'Закрытие + текущий НКД, ₽ (оценка)', 'Сделок за сессию · время MOEX', 'Спред к ОФЗ 262 по дюрации (±0,5 г.)'];
  const preferences = document.createElement('details');
  preferences.id = 'catalog-presets';
  preferences.innerHTML = '<summary>Мои фильтры и столбцы</summary><div class="cat-toolbar"></div><div class="cat-toolbar"><input maxlength="40" placeholder="Название набора" aria-label="Название набора"><button type="button">Сохранить текущий вид</button><output aria-live="polite"></output></div><ul></ul>';
  (document.getElementById('cat-filter') || table.closest('.table-scroll')).before(preferences);
  const store = 'bond-catalog-presets-v1';
  const columns = preferences.querySelector('div');
  const message = preferences.querySelector('output');
  const fields = ['q','ymin','ymax','board','strat','sort','dir'];
  function normalized(query) {
    const result = new URLSearchParams();
    const source = new URLSearchParams(query);
    for (const name of fields) if (source.get(name)) result.set(name,source.get(name).slice(0,64));
    return result.toString();
  }
  const current = normalized(location.search);
  let presets = [];
  try {
    const stored = JSON.parse(localStorage.getItem(store) || '[]');
    if (Array.isArray(stored)) presets = stored.filter(x => x && typeof x.name === 'string' &&
      typeof x.query === 'string' && Array.isArray(x.hidden)).slice(0,10);
  } catch (_) {}
  const active = presets.find(x => x.query === current);
  labels.forEach((name,i) => {
    if (i < 2) return;
    const label = document.createElement('label');
    const checkbox = document.createElement('input');
    checkbox.type = 'checkbox'; checkbox.value = i;
    checkbox.checked = !active?.hidden.includes(i);
    checkbox.onchange = () => {
      for (const row of table.rows) if (row.cells[i]) row.cells[i].style.display = checkbox.checked ? '' : 'none';
    };
    checkbox.onchange(); label.append(checkbox,name); columns.append(label);
  });
  function save(next) {
    try { localStorage.setItem(store,JSON.stringify(next)); }
    catch (_) { message.textContent = 'Хранилище браузера недоступно'; return; }
    presets = next; message.textContent = 'Сохранено в этом браузере'; draw();
  }
  function draw() {
    const list = preferences.querySelector('ul'); list.replaceChildren();
    for (const item of presets) {
      const row = document.createElement('li');
      const link = document.createElement('a'); link.textContent = item.name;
      link.href = '/bond?' + normalized(item.query);
      const remove = document.createElement('button'); remove.type = 'button';
      remove.textContent = 'Удалить'; remove.setAttribute('aria-label','Удалить ' + item.name);
      remove.onclick = () => save(presets.filter(x => x !== item));
      row.append(link,' ',remove); list.append(row);
    }
  }
  preferences.querySelector('button').onclick = () => {
    const name = preferences.querySelector('input[maxlength]').value.trim();
    if (!name) { message.textContent = 'Введите название'; return; }
    const hidden = Array.from(columns.querySelectorAll('input:not(:checked)'), x => Number(x.value));
    const rest = presets.filter(x => x.query !== current && x.name !== name);
    if (rest.length >= 10) { message.textContent = 'Удалите один из десяти наборов'; return; }
    save([{name,query:current,hidden},...rest]);
  };
  draw();
  const selected = new Map();
  try {
    const saved = JSON.parse(sessionStorage.getItem(key) || '[]');
    for (const item of saved.slice(0, 4)) {
      if (Array.isArray(item) && item.length === comparisonLabels.length && item.every(x => typeof x === 'string'))
        selected.set(item[0], item);
    }
  } catch (_) { /* private browsing: memory only */ }
  const panel = document.createElement('section');
  panel.className = 'cat-compare';
  panel.innerHTML = '<h3>Сравнить облигации</h3><p aria-live="polite"></p><div class="table-scroll" tabindex="0"><table class="cat-table"></table></div>';
  table.closest('.table-scroll').before(panel);
  const output = panel.querySelector('table');
  const boxes = new Map();
  function render() {
    for (const [id, input] of boxes) {
      input.checked = selected.has(id);
      input.disabled = selected.size >= 4 && !input.checked;
    }
    panel.querySelector('p').textContent = 'Выбрано: ' + selected.size + ' из 4. Отметьте выпуски в таблице. Сверяйте даты цен и сроки доходности.';
    output.replaceChildren();
    if (selected.size) comparisonLabels.forEach((label, i) => {
      const row = output.insertRow();
      const th = document.createElement('th');
      th.scope = 'row'; th.textContent = label; row.append(th);
      for (const [id, item] of selected) {
        const cell = row.insertCell();
        cell.textContent = item[i];
        if (i === 0) {
          const button = document.createElement('button');
          button.type = 'button'; button.textContent = 'Убрать';
          button.setAttribute('aria-label','Убрать ' + id);
          button.onclick = () => { selected.delete(id); render(); };
          cell.append(' ', button);
        }
      }
    });
    try { sessionStorage.setItem(key, JSON.stringify([...selected.values()])); } catch (_) {}
  }
  for (const row of table.tBodies[0].rows) {
    const link = row.querySelector('.nm a');
    if (!link || row.cells.length !== labels.length) continue;
    const id = link.pathname.split('/').pop();
    const item = [id,...Array.from(row.cells).slice(1).map(c => {
      const copy = c.cloneNode(true);
      copy.querySelectorAll('br').forEach(b => b.replaceWith(' '));
      return copy.textContent.trim();
    })];
    item.push(...JSON.parse(row.dataset.compare || '["—","—","—"]'));
    if (selected.has(id)) selected.set(id,item);
    const box = document.createElement('input');
    box.type = 'checkbox'; box.setAttribute('aria-label','Сравнить ' + item[1]);
    box.onchange = () => {
      if (!box.checked) selected.delete(id);
      else if (selected.size < 4) selected.set(id,item);
      render();
    };
    box.style.cssText = 'width:18px;height:18px;margin:0 8px 0 0;vertical-align:middle;cursor:pointer';
    boxes.set(id,box); link.before(box);
  }
  render();
})();
