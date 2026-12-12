(() => {
  'use strict';
  const sourceNames = {LOCAL:'本地资料', PUBLIC_FILING:'巨潮年报', STRUCTURED_API:'公开财报接口', CALCULATION:'登记计算'};
  const metricNames = {revenue:'营业收入', operating_cash_flow_net:'经营活动现金流净额', accounts_receivable:'应收账款'};
  const reasonNames = {NEGATIVE_BASE:'基期为负，普通同比不可计算', ZERO_DENOMINATOR:'分母为零', INCOMPARABLE:'输入不可比',
    READ_FAILED:'读取未取得所需材料', ADDITIONAL_BATCH_LIMIT:'追加取材已达批次上限', ADDITIONAL_ACTION_LIMIT:'追加取材已达动作上限'};

  function el(tag, text, klass) {
    const node = document.createElement(tag);
    if (text != null) node.textContent = text;
    if (klass) node.className = klass;
    return node;
  }
  function actual(row) {
    return (row.actual_reads ?? []).some(read => read.status === 'FOUND' && read.refs?.length);
  }
  function numeric(value) {
    return String(value).replace(/^(-?\d+)(\.\d+)?$/, (_, integer, fraction) =>
      integer.replace(/\B(?=(\d{3})+(?!\d))/g, ',') + (fraction || ''));
  }
  function locationText(location, titles) {
    if (!location) return '';
    return [titles.get(location.document_id) || location.document_id,
      location.pdf_page && 'PDF 第 ' + location.pdf_page + ' 页',
      location.line_start && ('第 ' + location.line_start + (location.line_end && location.line_end !== location.line_start ? '–' + location.line_end : '') + ' 行')
    ].filter(Boolean).join(' · ');
  }
  function detailList(parent, pairs) {
    const list = el('dl');
    for (const [label, value] of pairs) {
      if (value != null && value !== '') list.append(el('dt', label), el('dd', value));
    }
    if (list.children.length) parent.append(list);
  }
  function readDetail(parent, read, titles) {
    if (read.status !== 'FOUND' || !read.refs?.length) {
      parent.append(el('p', reasonNames[read.failure_type] || read.failure_type || '本次读取没有可交付的引用。', 'hint'));
      return;
    }
    const proof = read.source_verification || {};
    const location = proof.row || proof.locator;
    if (proof.value != null) parent.append(el('p', numeric(proof.value) + ' ' + (proof.unit === 'CNY_YUAN' ? '元' : proof.unit || ''), 'amount'));
    for (const result of read.calculated_values || []) {
      if (result.value == null) continue;
      const ratio = result.unit === 'RATIO' && Number.isFinite(Number(result.value));
      const label = ratio ? (Number(result.value) * 100).toLocaleString('zh-CN', {maximumFractionDigits:2}) + '%' :
        numeric(result.value) + ' ' + (result.unit === 'PERCENTAGE_POINT' ? '个百分点' : result.unit || '');
      parent.append(el('p', label, 'amount'));
    }
    detailList(parent, [
      ['报表位置', locationText(location, titles)],
      ['核验表项', [proof.location?.table, proof.location?.row_prefix].filter(Boolean).join(' · ')],
      ['数据提供方', proof.provider === 'EASTMONEY' ? '东方财富' : proof.provider],
      ['接口字段', proof.json_pointer], ['版本日期', proof.version_date], ['响应摘要', proof.response_sha256]
    ]);
    if (location?.text) parent.append(el('blockquote', location.text));
    for (const hit of read.actual_sources || []) {
      parent.append(el('p', locationText(hit, titles), 'hint'));
    }
    const refs = el('details');
    refs.dataset.reading = read.action_id || 'receipt';
    refs.append(el('summary', '查看取材凭据'));
    detailList(refs, [['动作编号', read.action_id], ['引用', read.refs.map(ref => ref.record_id + ' · v' + ref.version).join('、')],
      ['内容摘要', read.content_sha256], ['来源摘要', proof.source_sha256]]);
    parent.append(refs);
  }
  function renderRow(parent, row, titles, localOnly) {
    const record = el('section', null, 'proof-row');
    const fallback = row.need?.kind === 'CALCULATION' ? 'CALCULATION' : (localOnly ? 'LOCAL' : null);
    const selected = row.selected_material?.source || (actual(row) && fallback);
    record.append(el('h3', [row.need?.company_id, sourceNames[selected] || selected || '取材记录'].filter(Boolean).join(' · ')));
    const acquired = actual(row);
    record.append(el('span', acquired ? '✓ 已取得' : '待取得', 'record-state ' + (acquired ? 'found' : '')));
    for (const read of row.actual_reads || []) readDetail(record, read, titles);
    const remote = row.public_filing_retrieval;
    detailList(record, [
      ['对应问项', row.trace?.answer_item_ids?.join('、')],
      ['取材需求', row.trace?.need_id], ['精确来源', locationText(row.expected_source?.excerpt, titles)],
      ['外部请求', remote && (remote.total_requests ?? remote.attempts ?? 0) + ' 次'],
      ['公告检索', remote?.discovery?.selection?.status],
      ['来源核验', remote && (remote.failure_type || (remote.source_confirmed ? '已确认' : '待确认'))],
      ['取材状态', row.preparation_status && (reasonNames[row.preparation_status] || row.preparation_status)]
    ]);
    if (row.adopted_amount) record.append(el('p', '分析采用金额 ' + numeric(row.adopted_amount.standard_value) + ' 元', 'hint'));
    parent.append(record);
  }
  function titleFor(item) {
    if (item.kind === 'METRIC') return [item.fiscal_year && item.fiscal_year + ' 年', metricNames[item.metric_id] || item.metric_id].filter(Boolean).join(' ');
    return item.purpose || item.id;
  }
  function evidenceData(plan) {
    const descriptors = new Map((plan?.proposal?.evidence_needs || []).map(item => [item.id, {item, rows:[]}]));
    for (const row of plan?.reviewed_execution || []) {
      const id = row.trace.evidence_id || 'extra/' + row.need.company_id + '/' + row.trace.need_id;
      if (!descriptors.has(id)) descriptors.set(id, {item:row.need, rows:[], extra:true});
      descriptors.get(id).rows.push(row);
    }
    return descriptors;
  }
  function evidenceState(data, gap) {
    if (gap) return data.item.mandatory ? ['blocked', '必需来源缺失'] : ['waiting', '可选来源缺失'];
    const found = data.rows.flatMap(row => (row.actual_reads || []).filter(read => read.status === 'FOUND' && read.refs?.length));
    if (found.length) {
      const verified = found.some(read => read.source_verification?.value != null || read.source_verification?.row?.text);
      return verified ? ['verified', '已核对来源'] : ['found', '已取得'];
    }
    if (data.rows.some(row => row.actual_reads?.length)) return data.item.mandatory ? ['waiting', '本次未取得'] : ['waiting', '可选 · 未取得'];
    return ['waiting', data.item.mandatory ? '待取材' : '可选'];
  }
  const isReduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  const paths = {edge:'M1 0v19q0 5 6 5h17', toggle:'m6 4 4 4-4 4', verified:'m3 8 3 3 7-7', found:'M4 2h6l3 3v9H4zM7 8h3m-3 3h3',
    blocked:'M8 2 1.5 14h13zM8 6v3m0 2v1', active:'M8 2v3m4-1-2 2m4 2h-3m1 4-2-2m-2 4v-3m-4 1 2-2M2 8h3M4 4l2 2', waiting:'M5 8a3 3 0 1 0 6 0 3 3 0 1 0-6 0'};
  function symbol(kind, klass) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('class', klass);
    svg.setAttribute('viewBox', kind === 'edge' ? '0 0 24 26' : '0 0 16 16');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', paths[kind]);
    if (kind === 'edge') path.setAttribute('pathLength', '1');
    svg.append(path);
    return svg;
  }
  const nodeStatus = {OPEN:['waiting','证据缺口'], ANSWERED:['ready','已保存结论'], LIMITED:['limited','有限结论']};
  const supplementKey = row => JSON.stringify(['supplement', row.companyId, row.itemId, row.actionId]);
  const latestRevisions = rows => new Map(rows.map(row => [row.companyId, row.inputRevision]));
  function render(plan, options) {
    const {reading} = options;
    const tree = document.getElementById('tree-content');
    const proof = document.getElementById('proof-content');
    const descriptors = evidenceData(plan);
    const titles = new Map((plan?.source_catalog?.documents || []).map(doc => [doc.document_id, doc.title]));
    const statuses = new Map((plan?.evidence_status || []).map(s => [s.evidence_id, s]));
    const gaps = new Map((plan?.blocking || []).map(gap => [gap.evidence_id, gap]));
    const views = new Map([['root', {title:options.question, type:'root'}]]);
    const attached = new Set();
    const controls = new Map();
    const priorFocus = document.activeElement;
    const lastTreeScroll = tree.parentElement.scrollTop;
    const lastDetailScroll = proof.parentElement.scrollTop;
    const focusKey = tree.contains(priorFocus) && priorFocus.dataset.control;
    let stagger = 0;
    let questions = 0;
    const retrieved = [...descriptors.values()].filter(data => data.rows.some(actual)).length;

    function build(key, data, parent) {
      views.set(key, data);
      const node = el('li', null, 'tree-node');
      node.dataset.key = key;
      node.dataset.kind = data.type;
      if (data.pending) node.dataset.pending = 'true';
      const row = el('div', null, 'tree-row');
      const toggle = el('button', null, 'tree-toggle');
      toggle.type = 'button';
      toggle.dataset.control = key + '/toggle';
      toggle.append(symbol('toggle', 'fold-chevron'));
      const spacer = el('span', null, 'tree-leaf-icon');
      const pick = el('button', null, 'tree-copy');
      pick.type = 'button';
      pick.dataset.control = key + '/pick';
      pick.setAttribute('aria-controls', 'proof-content');
      pick.append(el('span', data.title, 'tree-title'));
      if (data.status) {
        const [tone, label] = data.status;
        node.dataset.status = tone;
        const mark = el('span', label, 'tree-status');
        mark.prepend(symbol(tone === 'ready' ? 'verified' : tone === 'limited' ? 'blocked' : tone, 'status-icon'));
        pick.append(mark);
      }
      const children = el('ul', null, 'tree-children');
      if (parent) node.append(symbol('edge', 'tree-edge'));
      row.append(toggle, spacer, pick);
      node.append(row, children);
      if (parent && options.animate && !reading.seen.has(key)) {
        node.classList.add('new-branch');
        node.style.setProperty('--arrival', Math.min(stagger++, 7) * 34 + 'ms');
      }
      reading.seen.add(key);
      controls.set(key, {node, pick, toggle, children, spacer});
      return children;
    }
    function evidence(parent, id, prefix) {
      const data = descriptors.get(id);
      if (!data) return;
      attached.add(id);
      const key = JSON.stringify([prefix, id]);
      const title = titleFor(data.item);
      const label = data.extra ? (data.item.local_id || data.rows[0].trace.need_id) : id;
      build(key, {type:'evidence', id, title:(label && label !== title ? label + ' · ' : '') + title,
        status:evidenceState(data, gaps.get(id))}, true);
      parent.append(controls.get(key).node);
    }
    function question(parent, treeData, entry, parentIds = new Set(), company = null) {
      if (!entry || parentIds.has(entry.id)) return;
      const {id} = entry;
      const itemId = treeData.answer_item_id;
      const key = JSON.stringify(company ? [itemId, id, company] : [itemId, id]);
      if (controls.has(key)) return;
      questions++;
      const item = plan.proposal.answer_items?.find(row => row.item_id === itemId);
      const findings = (plan.semantic_findings || []).filter(row => row.leaf_id === id);
      const matches = row => row.itemId === itemId && (!company || row.companyId === company);
      const nodeVersions = (options.nodeBoard?.versions || []).filter(row => matches(row) && row.nodeId === id);
      const savedSummaries = !nodeVersions.length && id === treeData.root_id && item?.company_ids?.length === 1
        ? [...(options.conclusions?.get(itemId)?.values() || [])] : [];
      const latestByCompany = latestRevisions(nodeVersions);
      const states = new Set(nodeVersions.filter(row => row.inputRevision === latestByCompany.get(row.companyId)).map(row => row.status));
      const status = nodeStatus[states.size === 1 ? states.values().next().value : null]
        || (savedSummaries.at(-1)?.status === 'limited' ? nodeStatus.LIMITED : savedSummaries.length ? nodeStatus.ANSWERED : null);
      const request = options.nodeBoard?.pending;
      const pending = request && matches(request) && request.nodeId === id ? request : null;
      const supplements = (options.nodeBoard?.supplements || []).filter(matches);
      const owned = supplements.filter(row => row.nodeId === id);
      const sourced = supplements.filter(row => row.sourceNodeId === id);
      const related = supplements.filter(row => row.ancestorIds.includes(id));
      const children = build(key, {type:'question', title:entry.question, entry, item, findings, company,
        nodeVersions, savedSummaries, owned, related, status:pending ? ['waiting', '待分析'] : status, pending}, true);
      const lineage = new Set([...parentIds, id]);
      for (const child of entry.child_ids || []) {
        question(children, treeData, treeData.nodes.find(row => row.id === child), lineage);
      }
      for (const addition of owned) {
        for (const child of addition.children) {
          question(children, treeData, {id:child.nodeId, question:child.question, check:child.check}, lineage, addition.companyId);
        }
      }
      for (const followup of sourced) {
        const id = supplementKey(followup);
        build(id, {type:'supplement', followup, title:'补查来源 · ' + followup.purpose,
          status:['found','已取得']}, true);
        children.append(controls.get(id).node);
      }
      const additions = [...descriptors].filter(([,data]) => data.extra && data.rows.some(row =>
        row.trace.leaf_ids?.includes(id) || (id === treeData.root_id && !row.trace.leaf_ids?.length &&
          row.trace.answer_item_ids?.includes(itemId)))).map(([id]) => id);
      for (const eid of new Set([...(entry.evidence_ids || []), ...additions])) evidence(children, eid, key);
      parent.append(controls.get(key).node);
    }
    const rootChildren = build('root', views.get('root'), false);
    for (const shape of plan?.proposal?.question_trees || []) question(rootChildren, shape, shape.nodes.find(row => row.id === shape.root_id));
    for (const id of descriptors.keys()) if (!attached.has(id)) evidence(rootChildren, id, 'root');
    const root = el('ul', null, 'tree-children research-root');
    root.append(controls.get('root').node);
    tree.replaceChildren(root);
    tree.parentElement.scrollTop = lastTreeScroll;
    document.getElementById('tree-count').textContent = questions ? questions + ' 个问项' : '';
    const acquisitionCount = descriptors.size ? '规划取材 ' + retrieved + ' / ' + descriptors.size : '';
    const supplementsCount = options.nodeBoard?.supplements?.length;
    document.getElementById('proof-count').textContent = [acquisitionCount, supplementsCount && '补查 ' + supplementsCount].filter(Boolean).join(' · ');

    function evidenceCard(parent, id) {
      const {item, rows, extra} = descriptors.get(id);
      const expected = statuses.get(id);
      const gap = gaps.get(id);
      const requirements = el('details', null, 'proof-row');
      requirements.dataset.reading = 'requirements';
      requirements.open = rows.length === 0;
      requirements.append(el('summary', '取材要求与计划来源'));
      const news = item.source_target?.kind === 'NEWS' ? item.source_target : null;
      const start = news?.published_from && news.published_from !== '0001-01-01' ? news.published_from : '未限定起日';
      detailList(requirements, [['公司', item.company_id], ['必要性', item.mandatory ? '必需' : '可选'],
        ['财年', item.fiscal_year], ['用途', item.purpose], ['公式', item.formula_id],
        ['证据用途', {DIRECT_OBSERVATION:'直接观察', INDIRECT_INDICATOR:'间接线索', COMPANY_STATEMENT:'公司陈述'}[item.evidence_role]],
        ['发布时间', news && start + ' 至 ' + news.published_through],
        ['计划定位', locationText(expected?.metric_location, titles)], ['检索范围', item.source_target?.query || item.query],
        ['依赖证据', item.input_ids?.join('、')], ['规划状态', expected?.reason]]);
      if (gap) parent.append(el('p', [gap.reason, gap.recovery].filter(Boolean).join(' · '), item.mandatory ? 'status-blocked' : 'hint'));
      if (extra && rows[0].trace.reason) parent.append(el('p', rows[0].trace.reason, 'hint'));
      for (const row of rows) renderRow(parent, row, titles, options.localOnly);
      for (const id of item.input_ids || []) {
        const related = [...views].find(([,row]) => row.type === 'evidence' && row.id === id);
        if (!related) continue;
        const link = el('button', '查看输入 ' + id, 'evidence-button');
        link.type = 'button';
        link.dataset.proofControl = id;
        link.onclick = () => select(related[0], true);
        parent.append(link);
      }
      parent.append(requirements);
      if (!rows.length && !gap) parent.append(el('p', '该需求尚无执行回执。', 'empty'));
    }
    function history(parent) {
      if (!options.records?.length) return;
      const heading = el('h3', '已保存的记录');
      const list = el('ol', null, 'board-records');
      for (const row of options.records) {
        const event = el('li');
        if (options.animateRecords && !reading.seenRecords.has(row.key)) event.classList.add('record-arrive');
        reading.seenRecords.add(row.key);
        event.append(el('strong', row.title + (row.number ? ' · ' + row.number : '')), el('p', row.summary, 'hint'));
        list.append(event);
      }
      parent.append(heading, list);
    }
    function conclusions(parent, versions) {
      for (const [index, row] of [...versions].reverse().entries()) {
        const entry = el('details', null, 'proof-row');
        entry.dataset.reading = row.key;
        entry.open = index === 0;
        const status = row.status === 'limited' ? '有限结论' : '已采纳结论';
        entry.append(el('summary', index === 0 ? status : '历史记录 · ' + row.number + ' · ' + status),
          el('p', row.summary));
        detailList(entry, (row.details || []).filter(([label]) => label === '证据采用'));
        parent.append(entry);
      }
    }
    function savedVersions(parent, rows) {
      const revisionByCompany = latestRevisions(rows);
      for (const row of [...rows].reverse()) {
        const details = el('details', null, 'proof-row node-version');
        details.dataset.reading = row.proofId;
        details.dataset.revision = row.inputRevision;
        details.open = revisionByCompany.get(row.companyId) === row.inputRevision;
        const label = [row.companyId, '输入版本 ' + row.inputRevision, nodeStatus[row.status][1]].join(' · ');
        details.append(el('summary', details.open ? label : '旧记录 · ' + label));
        if (row.conclusion) details.append(el('p', row.conclusion));
        for (const limit of row.limitations) details.append(el('p', limit, 'hint'));
        detailList(details, [['证据凭据', row.sources.map(ref => ref.recordId + ' · v' + ref.version).join('、')]]);
        parent.append(details);
      }
    }
    function supplementDetail(parent, row) {
      detailList(parent, [['所属问项', row.itemId], ['补查归属节点', row.nodeId], ['取材节点', row.sourceNodeId],
        ['公司', row.companyId], ['触发原因', row.reason], ['核查目的', row.purpose],
        ['取材动作', row.actionId], ['取得凭据', String(row.sourceCount) + ' 条']]);
      if (!row.sourceRanges.length) return;
      parent.append(el('h3', '进入本次分析的取材范围'));
      const list = el('ul', null, 'supplement-ranges');
      for (const range of row.sourceRanges) {
        list.append(el('li', locationText({document_id:range.documentId, pdf_page:range.page,
          line_start:range.firstLine, line_end:range.lastLine}, titles)));
      }
      parent.append(list);
    }
    function supplementLinks(parent, rows) {
      for (const row of rows) {
        const key = supplementKey(row);
        if (!views.has(key)) continue;
        const button = el('button', '查看补查来源 · ' + row.nodeId, 'evidence-button');
        button.type = 'button';
        button.dataset.proofControl = key;
        button.onclick = () => select(key, true);
        parent.append(button);
      }
    }
    function select(key, user = false) {
      const data = views.get(key);
      if (!data) return;
      reading.current = key;
      if (user) options.onReading?.(key);
      const detailFocus = proof.contains(document.activeElement) ? document.activeElement : null;
      const summaryKey = detailFocus?.closest('details[data-reading]')?.dataset.reading;
      const detailButton = detailFocus?.dataset.proofControl;
      for (const [id, ref] of controls) {
        ref.node.dataset.selected = String(id === key);
        ref.pick.setAttribute('aria-pressed', String(id === key));
      }
      const card = el('div', null, 'evidence-card');
      const label = data.type === 'root' ? '本次研究' : data.title;
      card.append(el('h3', label));
      if (data.type === 'root') {
        card.append(el('p', options.meta, 'hint'), el('p', options.phase || options.emptyText, 'action-note'));
        if (!questions && options.phase) card.append(el('p', options.emptyText, 'empty'));
        if (options.onOverview) options.onOverview(card);
        history(card);
      } else if (data.type === 'question') {
        const {entry, item, findings, nodeVersions, savedSummaries, owned, related, company, pending} = data;
        if (pending) card.append(el('p', '待分析 · ' + pending.companyId, 'hint'));
        if (nodeVersions.length) savedVersions(card, nodeVersions);
        else conclusions(card, savedSummaries);
        supplementLinks(card, [...owned, ...related]);
        detailList(card, [['对应问项', item?.item_id], ['判断依据', entry.reason],
          ['核查要求', entry.check || entry.combine?.check], ['缺项时的处理', entry.combine?.when_incomplete],
          ['公司', company || item?.company_ids?.join('、')]]);
        for (const finding of findings) card.append(el('p', finding.detail, 'status-blocked'));
        const duplicate = plan.duplicate_leaf_refs?.[entry.id];
        if (duplicate) card.append(el('p', '与 ' + duplicate + ' 的核查重复', 'hint'));
        const links = el('div', null, 'question-evidence');
        for (const child of controls.get(key).children.children) {
          const item = views.get(child.dataset.key);
          if (item.type !== 'evidence') continue;
          const link = el('button', item.id.startsWith('extra/') ? item.title : item.id, 'evidence-button');
          link.type = 'button';
          link.dataset.proofControl = item.id;
          link.onclick = () => select(child.dataset.key, true);
          links.append(link);
        }
        if (links.children.length) card.append(links);
        for (const [company, review] of Object.entries(plan.analysis_leaf_adoption || {})) {
          const used = (review.leaves?.[entry.id]?.evidence || []).filter(row => row.used_refs?.length).map(row => row.evidence_id);
          if (used.length) card.append(el('p', company + ' 分析已采用 ' + used.join('、'), 'hint'));
        }
      } else if (data.type === 'supplement') supplementDetail(card, data.followup);
      else evidenceCard(card, data.id);
      for (const details of card.querySelectorAll('details[data-reading]')) {
        const id = JSON.stringify([key, details.dataset.reading]);
        details.open = reading.details.get(id) ?? details.open;
        details.querySelector('summary').addEventListener('click', () => {
          reading.details.set(id, !details.open);
          options.onReading?.(key);
        });
      }
      proof.replaceChildren(card);
      proof.parentElement.scrollTop = user ? 0 : lastDetailScroll;
      if (!user && summaryKey) card.querySelector('details[data-reading="' + CSS.escape(summaryKey) + '"] > summary')?.focus({preventScroll:true});
      if (!user && detailButton) card.querySelector('[data-proof-control="' + CSS.escape(detailButton) + '"]')?.focus({preventScroll:true});
      if (user && matchMedia('(max-width:760px)').matches) {
        proof.closest('section').scrollIntoView({block:'start', behavior:isReduced() ? 'instant' : 'smooth'});
      }
    }
    for (const [key, ref] of controls) {
      const {toggle, spacer, children, pick} = ref;
      const data = views.get(key);
      toggle.hidden = !children.children.length;
      spacer.hidden = !toggle.hidden;
      function fold(open) {
        toggle.setAttribute('aria-label', (open ? '折叠 ' : '展开 ') + data.title);
        toggle.setAttribute('aria-expanded', String(open));
        children.hidden = !open;
      }
      fold(reading.open.get(key) ?? true);
      toggle.onclick = () => {
        reading.follow = false;
        reading.open.set(key, children.hidden);
        fold(children.hidden);
        options.onReading?.();
      };
      pick.onclick = () => select(key, true);
    }
    const latest = [...views].find(([,data]) => data.pending)?.[0];
    const selection = reading.follow ? latest || 'root' : views.has(reading.selected) ? reading.selected : 'root';
    select(selection);
    if (options.animate && reading.follow && latest) {
      controls.get(latest).node.scrollIntoView({block:'nearest', behavior:'instant'});
    }
    if (focusKey) tree.querySelector('[data-control="' + CSS.escape(focusKey) + '"]')?.focus({preventScroll:true});
  }
  window.ResearchTree = {render, el, isReduced};
})();
