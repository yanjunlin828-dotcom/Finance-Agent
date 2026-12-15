'use strict';

// Each preview is fetched with the normal workbench token, never via an image URL containing credentials.
function addSourcePage(parent, run, digest, page, kind = '年报') {
  if (!run || !/^[a-f0-9]{64}$/.test(digest) || !Number.isInteger(page) || page < 1) return;
  const preview = document.createElement('button');
  preview.type = 'button';
  preview.className = 'source-page-link';
  preview.textContent = '查看' + kind + '原页 · P.' + page;
  preview.onclick = async () => {
    const dialog = document.createElement('dialog');
    dialog.className = 'source-page';
    dialog.setAttribute('aria-label', preview.textContent);
    const close = document.createElement('button');
    close.type = 'button';
    close.textContent = '关闭';
    close.onclick = () => dialog.close();
    const bar = document.createElement('div');
    bar.append(kind + '原件　/　第 ' + page + ' 页', close);
    const body = document.createElement('section');
    body.textContent = '正在核对本机原件…';
    dialog.append(bar, body);
    document.body.append(dialog);
    const controller = new AbortController();
    let url;
    dialog.onclose = () => {
      controller.abort();
      if (url) URL.revokeObjectURL(url);
      dialog.remove();
    };
    dialog.showModal();
    try {
      const path = '/api/runs/' + encodeURIComponent(run) + '/pages/' + digest + '/' + page;
      const response = await workbenchRequester()(path, {signal:controller.signal});
      const blob = await response.blob();
      if (!dialog.open || blob.type !== 'image/png') throw new Error();
      const img = new Image();
      img.alt = kind + '原件第 ' + page + ' 页';
      url = URL.createObjectURL(blob);
      img.src = url;
      await img.decode();
      const zoom = document.createElement('button');
      zoom.type = 'button';
      zoom.textContent = '放大';
      zoom.onclick = img.onclick = () => {
        zoom.textContent = img.classList.toggle('full') ? '适应宽度' : '放大';
      };
      bar.insertBefore(zoom, close);
      body.replaceChildren(img);
    } catch {
      body.textContent = '本机未能核验或打开这一页。可关闭预览，继续查看已归档的原文和行号。';
    }
  };
  parent.append(preview);
}

// Only put genuinely comparable product amounts in the same columns.
window.productRows = function productRows(facts) {
  const groups = new Map();
  for (const f of facts) {
    if (!f.product || f.field !== 'bz_sales' || f.unit !== '元' || f.category === 'formula' || !f.period) continue;
    const key = JSON.stringify([f.company,f.basis,f.field,f.unit]);
    if (!groups.has(key)) groups.set(key,{company:f.company,basis:f.basis,periods:new Set(),products:new Map()});
    const g = groups.get(key);
    g.periods.add(f.period);
    if (!g.products.has(f.product)) g.products.set(f.product,new Map());
    if (g.products.get(f.product).has(f.period)) g.ambiguous = true;
    g.products.get(f.product).set(f.period,f);
  }
  const tables = [];
  for (const g of groups.values()) {
    if (g.ambiguous || g.periods.size !== 2) continue;
    const dates = [...g.periods].sort();
    const rows = [];
    for (const [name, amounts] of g.products) {
      const [a,b] = dates.map(d => amounts.get(d));
      const change = a && b && facts.find(f => f.category === 'formula' && f.unit === '%' &&
        f.product === name && f.company === g.company && f.field === 'bz_sales' && f.label.includes('同比')
        && f.inputs?.before === a.id && f.inputs?.after === b.id);
      rows.push({name, values:[a,b,change]});
    }
    const rank = r => r.name === '产品' ? 2 : r.name === '其他业务' ? 1 : 0;
    rows.sort((a,b) => rank(a)-rank(b) || Number(b.values[1]?.value || 0)-Number(a.values[1]?.value || 0));
    tables.push({dates,company:g.company,basis:g.basis,rows});
  }
  return tables;
};
