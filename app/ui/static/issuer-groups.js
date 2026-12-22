// User-defined relationships, never infer a legal group from similar names.
function showIssuerGroups(data) {
  const panel = document.getElementById('issuer-groups');
  const editor = panel.querySelector('div');
  const status = panel.querySelector('output');
  const limit = panel.querySelector('input');
  editor.replaceChildren(); status.textContent = '';
  panel.oninput = null;
  panel.style.display = data?.total > 0 ? 'block' : 'none';
  if (!data?.total) return;
  const fields = data.issuers.map(issuer => {
    const label = document.createElement('label');
    const input = document.createElement('input');
    input.className = 'input';
    input.type = 'text'; input.maxLength = 60; input.placeholder = 'Название группы';
    label.append(issuer.name + ' · ' + issuer.tickers.join(', ') + ' ', input);
    editor.append(label);
    return {input, issuer};
  });
  function update() {
    if (!limit.checkValidity()) {status.textContent = 'Порог — от 1 до 100%'; return;}
    const groups = new Map();
    for (const {input,issuer} of fields) {
      const name = input.value.trim();
      const key = name ? 'group:' + name.toLocaleLowerCase('ru') : 'issuer:' + issuer.id;
      if (!groups.has(key)) groups.set(key, {name:name || issuer.name,value:0});
      groups.get(key).value += issuer.value;
    }
    status.replaceChildren();
    for (const group of [...groups.values()].sort((a,b) => b.value-a.value)) {
      const share = 100 * group.value / data.total;
      const line = document.createElement('div');
      line.textContent = group.name + ': ' + share.toFixed(2) + '%' + (share > limit.valueAsNumber ? ' — выше порога' : '');
      status.append(line);
    }
  }
  panel.oninput = update;
  update();
}
