/* Offline evidence reader for the fixed 北方华创 case. Times follow the demo clock. */
(() => {
  'use strict';

  const titles = {
    root: '研究进程', growth: '营收增长了多少？', reason: '公司如何解释增长？',
    fy23: '2023 年合并营收', fy24: '2024 年合并营收', management: '管理层解释',
  };
  const revenue = {fy23: '22,079,458,092.37', fy24: '29,838,069,162.26'};
  const quote = '公司营业收入持续稳定增长，主要原因为：公司集成电路装备领域多款新产品取得突破，工艺覆盖度及市场占有率显著增长，产品销量同比大幅度增加。';
  const tracks = {
    root: [
      [0, '已收到研究问题', '北方华创 · 2024 年度'],
      [3400, '拆分研究问题', '分别核对营收变化和公司的解释。'],
      [9500, '开始核对资料', '两年合并营收及公司年报原文。'],
      [26700, '两条分支已汇总', '数据和公司解释均已定位到出处。'],
    ],
    growth: [
      [600, '拆出数值问题', '比较相同口径的两年营业收入。'],
      [6500, '列出两年数据需求'],
      [11600, '2023 年合并营收已核验'],
      [19000, '2024 年合并营收已核验'],
      [20500, '计算同比增幅', '使用精确到元的金额计算。'],
    ],
    reason: [
      [3400, '拆出披露问题', '查找公司对经营表现的原文解释。'],
      [8600, '列出原文需求'],
      [22000, '复用已取得的年报'],
      [26000, '已找到公司解释', '北方华创 2024 年年度报告，第 10 页。'],
    ],
    fy23: [
      [6500, '列入取材清单', '需要 2023 年度合并营业收入。'],
      [9500, '找到本地记录', '年报合并利润表 · 上期列'],
      [11600, '金额与口径已核验', '2023 年度，合并口径，人民币元。'],
    ],
    fy24: [
      [7550, '列入取材清单', '需要 2024 年度合并营业收入。'],
      [12000, '本地未命中', '开始检索年度报告。'],
      [15000, '已取得年度报告', '巨潮资讯 · 北方华创 2024 年年度报告'],
      [17000, '核对合并利润表', '第 95 页 · 营业收入 · 本期列'],
      [19000, '金额与口径已核验', '2024 年度，合并口径，人民币元。'],
    ],
    management: [
      [8600, '列入取材清单', '需要公司对营业收入增长的解释。'],
      [22000, '复用年报', '使用已取得的 2024 年年度报告。'],
      [23500, '定位原文', '第 10 页 · 主要会计数据和财务指标'],
      [25500, '摘录已核验', '引述保留公司的陈述口径。'],
    ],
  };

  function el(tag, className, content) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    if (content != null) element.textContent = content;
    return element;
  }

  const paths = {
    file: 'M6 3h8l4 4v13H6z M14 3v5h4 M9 12h6 M9 15h5',
    next: 'M5 12h14 M14 7l5 5-5 5',
    back: 'M19 12H5 M10 7l-5 5 5 5',
    check: 'm5 12 4 4 9-9',
  };

  function icon(name) {
    const svg = document.createElementNS('http://www.w3.org/2000/svg', 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('aria-hidden', 'true');
    svg.setAttribute('class', 'dr-icon');
    const path = document.createElementNS(svg.namespaceURI, 'path');
    path.setAttribute('d', paths[name]);
    svg.append(path);
    return svg;
  }

  function button(label, className, action) {
    const control = el('button', className, label);
    control.type = 'button';
    control.addEventListener('click', action);
    return control;
  }

  function stamp(time) {
    return '00:' + String(Math.floor(time / 1000)).padStart(2, '0');
  }

  // Each state change has its own timestamp. A downloaded document is distinct
  // from a verified observation, even when both belong to the same evidence item.
  const states = {
    fy23: [[0, '待取材'], [9500, '正在核对'], [11600, '已核验']],
    fy24: [[0, '待取材'], [12000, '正在检索'], [15000, '已取得年报'], [17000, '正在核对'], [19000, '已核验']],
    management: [[0, '待取材'], [22000, '正在定位'], [23500, '正在核对'], [25500, '已核验']],
    growth: [[0, '拆问中'], [9500, '取材中'], [19000, '正在计算'], [20500, '已完成']],
    reason: [[0, '待取材'], [22000, '核对中'], [26000, '已完成']],
    root: [[0, '拆问中'], [9500, '取材中'], [26700, '已汇总']],
  };
  const availableAt = {fy23: 11600, fy24: 17000, growth: 20500, management: 23500, reason: 26000};
  const firstFeedbackAt = 26700;
  const secondFeedbackAt = 27600;
  const blockedAt = 15000;
  const missingReport = {
    root: ['资料待补', '缺少 2024 年年度报告，仍需核对本期营收和公司的解释。'],
    growth: ['待补本期营收', '2023 年金额已核验，取得 2024 年金额后才能计算同比。'],
    reason: ['待补披露原文', '缺少公司对营业收入变化的原文。'],
    fy24: ['未取得年度报告', '演示资料缺少年报全文，待补后可继续核对。'],
    management: ['待补年报全文', '取得年度报告后可定位管理层解释。'],
  };
  const blockedTracks = Object.fromEntries(Object.entries(tracks).map(([id, track]) => [
    id, missingReport[id]
      ? [...track.filter(([at]) => at < blockedAt), [blockedAt, ...missingReport[id]]]
      : track,
  ]));
  const achievedEvents = new Set(['已取得年度报告', '金额与口径已核验', '摘录已核验', '已找到公司解释',
    '2023 年合并营收已核验', '2024 年合并营收已核验', '两条分支已汇总']);

  function status(id, time) {
    return states[id].findLast(([start]) => start <= time)[1];
  }

  function sourceReady(id, time, blocked) {
    return time >= availableAt[id] && !(blocked && missingReport[id]);
  }

  const checked = new Set(['已完成', '已核验', '已汇总']);
  const positions = new Map();
  let active, config, lastTime = 0, returnFocus = false;

  function scroller(host) {
    for (let area = host; area && area !== document.body; area = area.parentElement) {
      if (/^(auto|scroll)$/.test(getComputedStyle(area).overflowY)) return area;
    }
    return null;
  }

  function sourceButton(id, page) {
    const link = button('', 'dr-source', () => config.onSource(id));
    link.dataset.drSource = id;
    const copy = el('span', 'dr-source-copy');
    copy.append(el('strong', '', '查看第 ' + page + ' 页摘录'),
      el('small', '', '北方华创 2024 年年度报告'));
    const doc = el('span', 'dr-doc-icon');
    doc.append(icon('file'));
    link.append(doc, copy, icon('next'));
    return link;
  }

  // The replay clock owns these animations. Historical rows open at rest and
  // scrubbing can therefore reconstruct a frame without replaying past arrivals.
  function reveal(item, start, length, rise) {
    if (!config.motion || config.time < start || config.time >= start + length) return;
    config.motion(item, [
      {opacity: .1, transform: 'translateY(' + rise + 'px)'},
      {opacity: .56, offset: .55},
      {opacity: 1, transform: 'translateY(0)'},
    ], start, length, null, 'cubic-bezier(.42,.035,.45,1)');
  }

  function addTimelineRow(list, entry) {
    const [time, title, description] = entry;
    const row = el('li', 'dr-event');
    const timestamp = el('time', 'dr-event-time', stamp(time));
    timestamp.dateTime = 'PT' + (time / 1000) + 'S';
    const detail = el('div', 'dr-event-copy');
    if (achievedEvents.has(title)) {
      row.dataset.achieved = '';
      const mark = icon('check');
      mark.classList.add('dr-event-check');
      detail.append(mark);
    } else {
      const rail = el('span', 'dr-scan-rail');
      rail.setAttribute('aria-hidden', 'true');
      rail.append(el('i', 'dr-scan-ink'));
      detail.append(rail);
    }
    detail.append(el('strong', '', title));
    if (description) detail.append(el('p', '', description));
    row.append(timestamp, detail);
    list.append(row);
    reveal(row, time, 780, 10);
  }

  function scanLatest(view, events) {
    const latestRow = view.list.lastElementChild;
    const scanning = Boolean(config.live && view.status.dataset.state === 'active'
      && latestRow && !latestRow.hasAttribute('data-achieved'));
    if (view.scanning !== scanning) {
      view.scanning = scanning;
      view.list.toggleAttribute('data-scanning', scanning);
      view.scanAt = null;
    }
    if (!scanning || !config.motion) return;
    const start = events[view.count - 1][0];
    if (view.scanAt === start) return;
    view.scanAt = start;
    // One pass when a step arrives. The rail remains as a quiet static tick
    // during the reading interval, including when reduced motion is enabled.
    const ink = latestRow.querySelector('.dr-scan-ink');
    config.motion(ink, [
      {opacity: 0, transform: 'translateY(-4px)'},
      {opacity: .9, offset: .28},
      {opacity: .7, offset: .72},
      {opacity: 0, transform: 'translateY(14px)'},
    ], start, 2050, null, 'cubic-bezier(.37,0,.54,1)');
  }

  function metric(value, unit, context) {
    const block = el('div', 'dr-value');
    block.append(el('span', 'dr-value-context', context));
    const amount = el('p', 'dr-amount');
    amount.append(el('b', '', value), el('span', '', unit));
    block.append(amount);
    return block;
  }

  function returnToRecords() {
    const back = button('', 'dr-back', () => {
      returnFocus = true;
      config.onBack();
    });
    back.append(icon('back'), document.createTextNode('返回运行记录'));
    return back;
  }

  function financialTable(id) {
    const periods = id === 'fy23' ? ['2023 年度'] : ['2024 年度', '2023 年度'];
    const items = [
      ['营业总收入', revenue.fy24, revenue.fy23],
      ['其中：营业收入', revenue.fy24, revenue.fy23],
      ['营业总成本', '24,154,315,813.06', '18,465,531,116.08'],
    ];
    const table = el('table', 'dr-table');
    table.append(el('caption', '', '合并利润表摘录 · 单位为人民币元'));
    const head = table.createTHead().insertRow();
    for (const title of ['项目', ...periods]) {
      const th = el('th', '', title);
      th.scope = 'col';
      head.append(th);
    }
    const tbody = table.createTBody();
    for (const [name, current, previous] of items) {
      const row = tbody.insertRow();
      row.classList.toggle('dr-mark', name === '其中：营业收入');
      const th = el('th', '', name);
      th.scope = 'row';
      row.append(th);
      for (const value of id === 'fy23' ? [previous] : [current, previous]) {
        row.append(el('td', '', value));
      }
    }
    return table;
  }

  function sourcePage(id) {
    const isText = id === 'management' || id === 'reason';
    const page = isText ? 10 : 95;
    const article = el('article', 'dr-paper');
    article.setAttribute('aria-label', '北方华创 2024 年年度报告，第 ' + page + ' 页摘录');
    const header = el('header', 'dr-paper-head');
    header.append(el('span', '', '北方华创'), el('span', '', '2024 年年度报告'));
    const locator = el('div', 'dr-paper-locator');
    locator.append(el('span', '', '年报摘录'), el('span', 'dr-page-no', '第 ' + page + ' 页'));
    article.append(header, locator, el('h4', 'dr-paper-title', isText ? '主要会计数据和财务指标' : '合并利润表'));
    if (isText) {
      const excerpt = el('blockquote', 'dr-quote', quote);
      article.append(el('p', 'dr-paper-unit', '公司对营业收入增长的说明'), excerpt);
    } else {
      article.append(el('p', 'dr-paper-unit', id === 'fy23' ? '上期列 · 单位：人民币元' : '单位：人民币元'),
        financialTable(id));
    }
    if (id === 'growth') {
      const calculation = el('div', 'dr-calculation');
      calculation.append(el('strong', '', '同比增幅'), el('p', '', '（2024 年营业收入 ÷ 2023 年营业收入 − 1）× 100%'),
        el('b', '', '35.14%'));
      article.append(calculation);
    }
    return article;
  }

  function openView(host, id, showSource) {
    const wrap = el('div', 'dr-view');
    if (config.user) wrap.classList.add('dr-enter');
    const view = {id, source: showSource, key: id + (showSource ? '/source' : '/records'), wrap, count: 0, extraKey: ''};
    if (showSource) {
      wrap.append(returnToRecords(), sourcePage(id));
    } else {
      const header = el('div', 'dr-heading');
      view.status = el('span', 'dr-state');
      view.title = el('h3', 'dr-heading-title', titles[id]);
      header.append(view.title, view.status);
      view.list = el('ol', 'dr-events');
      view.list.setAttribute('aria-label', titles[id] + '的进度');
      view.extra = el('div', 'dr-extra');
      wrap.append(header, view.list, view.extra);
    }
    host.replaceChildren(wrap);
    return view;
  }

  function updateSupplement(view, time, label, blocked) {
    const {id, extra} = view;
    const ready = sourceReady(id, time, blocked);
    const key = [ready, checked.has(label), id === 'root' && time >= secondFeedbackAt].join('/');
    if (key === view.extraKey) return;
    view.extraKey = key;
    const pieces = [];
    if (checked.has(label)) {
      if (id === 'fy23' || id === 'fy24') pieces.push(metric(revenue[id], '元', '合并营业收入'));
      if (id === 'growth') pieces.push(metric('35.14', '%', '营业收入同比增幅'));
    }
    if (id === 'root' && !blocked && time >= firstFeedbackAt) {
      pieces.push(sourceButton('growth', 95));
      if (time >= secondFeedbackAt) pieces.push(sourceButton('management', 10));
    }
    if (ready) pieces.push(sourceButton(id, id === 'reason' || id === 'management' ? 10 : 95));
    // Keep the source control in place across late verification events so it keeps
    // keyboard focus. Prepend the newly verified amount without rebuilding it.
    for (const piece of pieces) {
      if (piece.dataset.drSource) {
        const previous = extra.querySelector('[data-dr-source="' + piece.dataset.drSource + '"]');
        if (!previous) {
          extra.append(piece);
          const start = id === 'root'
            ? (piece.dataset.drSource === 'growth' ? firstFeedbackAt : secondFeedbackAt)
            : availableAt[id];
          reveal(piece, start, 680, 5);
        }
      } else if (!extra.querySelector('.dr-value')) {
        extra.prepend(piece);
        const [start] = states[id].find(([at, state]) => at <= time && checked.has(state));
        reveal(piece, start, 740, 6);
      }
    }
  }

  function render(next) {
    const {id, time, blocked = false} = next;
    const host = document.getElementById('detail');
    if (!host || !Object.hasOwn(titles, id)) return;
    if (time < lastTime || (config && Boolean(config.blocked) !== blocked)) reset();
    config = next;
    lastTime = time;
    const showSource = Boolean(next.source && sourceReady(id, time, blocked));
    const previous = active;
    const changed = !active || active.id !== id || active.source !== showSource;
    let area;
    if (changed) {
      area = scroller(host);
      if (previous && area) positions.set(previous.key, area.scrollTop);
      active = openView(host, id, showSource);
    }
    if (!showSource) {
      const isMissing = blocked && time >= blockedAt && Object.hasOwn(missingReport, id);
      const label = isMissing ? (id === 'fy24' ? '缺少年报' : '待补资料') : status(id, time);
      if (active.status.textContent !== label) {
        active.status.textContent = label;
        active.status.dataset.state = checked.has(label) ? 'done' : label === '待取材' ? 'waiting' : 'active';
        if (isMissing) active.status.dataset.state = 'blocked';
        active.list.classList.toggle('dr-blocked', isMissing);
        active.list.dataset.done = String(checked.has(label));
      }
      const events = blocked ? blockedTracks[id] : tracks[id];
      while (events[active.count] && events[active.count][0] <= time) {
        addTimelineRow(active.list, events[active.count]);
        active.count++;
      }
      scanLatest(active, events);
      updateSupplement(active, time, label, blocked);
    }
    if (changed && area) area.scrollTop = positions.get(active.key) || 0;
    if (changed && previous && showSource) {
      active.wrap.querySelector('.dr-back').focus({preventScroll: true});
    } else if (changed && previous?.source && !showSource && returnFocus) {
      // Return to the previously read source link if it is present in this pane.
      active.wrap.querySelector('[data-dr-source="' + previous.id + '"]')?.focus({preventScroll: true});
      returnFocus = false;
    }
  }

  function reset() {
    active = null;
    positions.clear();
    lastTime = 0;
    returnFocus = false;
  }

  window.DemoDetail = {render, reset};
})();
