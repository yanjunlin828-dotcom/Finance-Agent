(() => {
  'use strict';
  const metricNames = {revenue:'营业收入', operating_cash_flow_net:'经营活动现金流净额', accounts_receivable:'应收账款'};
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
  function titleFor(item) {
    if (item.kind === 'METRIC') return [item.fiscal_year && item.fiscal_year + ' 年', metricNames[item.metric_id] || item.metric_id].filter(Boolean).join(' ');
    return item.purpose || item.id;
  }
  function evidenceData(plan) {
    const descriptors = new Map((plan?.proposal?.evidence_needs || []).map(item => [item.id, {item, rows:[]}]));
    for (const row of plan?.reviewed_execution || []) {
      const id = row.trace?.evidence_id || 'extra/' + row.need?.company_id + '/' + (row.trace?.need_id || descriptors.size);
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
    if (data.rows.some(row => row.actual_reads?.length)) return data.item.mandatory ? ['limited', '本次未取得'] : ['waiting', '可选 · 未取得'];
    return ['waiting', data.item.mandatory ? '待取材' : '可选'];
  }
  const isReduced = () => matchMedia('(prefers-reduced-motion: reduce)').matches;
  const nodeStatus = {OPEN:['waiting','证据缺口'], ANSWERED:['ready','已完成'], LIMITED:['limited','有限结论']};
  const supplementKey = row => JSON.stringify(['supplement', row.companyId, row.itemId, row.actionId]);
  function latestRevisions(rows) {
    const latest = new Map();
    for (const row of rows) {
      const last = latest.get(row.companyId);
      if (last == null || last < row.inputRevision) latest.set(row.companyId, row.inputRevision);
    }
    return latest;
  }
  function describe(plan, options) {
    const descriptors = evidenceData(plan);
    const titles = new Map((plan?.source_catalog?.documents || []).map(doc => [doc.document_id, doc.title]));
    const statuses = new Map((plan?.evidence_status || []).map(s => [s.evidence_id, s]));
    const gaps = new Map((plan?.blocking || []).map(gap => [gap.evidence_id, gap]));
    const views = new Map([['root', {title:options.question, type:'root', children:[]}]]);
    const attached = new Set();
    let questions = 0;
    function add(parent, key, data) {
      views.set(key, {...data, parent, children:[]});
      views.get(parent).children.push(key);
    }
    function evidence(parent, id, prefix) {
      const data = descriptors.get(id);
      if (!data) return;
      attached.add(id);
      const key = JSON.stringify([prefix, id]);
      const title = titleFor(data.item);
      const label = data.extra ? (data.item.local_id || data.rows[0].trace?.need_id) : id;
      const affected = [];
      const deferred = statuses.get(id)?.status === 'AWAITING_C2' && data.item.kind === 'REPORTED_AMOUNT'
        && !data.rows.some(actual) && plan.reviewed_execution?.length;
      const unmapped = !gaps.has(id) && statuses.get(id)?.status === 'UNMAPPED' && !data.rows.some(actual);
      const failed = data.rows.flatMap(r => r.actual_reads || []).find(r => r.status !== 'FOUND');
      const reasons = {NEGATIVE_BASE:'上年为负，不列增速',ZERO_BASE:'上年为零，不列增速',
        ZERO_DENOMINATOR:'分母为零，无法计算',INCOMPARABLE:'数据口径不可比',
        TRANSIENT_FAILURE:'取材暂时失败',AMBIGUOUS:'来源有歧义',NO_HIT:'检索未命中'};
      const reason = reasons[failed?.failure_type] || data.rows.find(r => r.outcome?.detail)?.outcome.detail || reasons[failed?.status];
      if (unmapped || deferred || gaps.has(id) || (data.rows.some(r => r.actual_reads?.length) && !data.rows.some(actual))) {
        for (let p = parent; p && p !== 'root'; p = views.get(p).parent) {
          affected.push(p);
          views.get(p).missing.push(key);
        }
      }
      add(parent, key, {type:'evidence', id, shortTitle:title, title:(label && label !== title ? label + ' · ' : '') + title,
        affected, status:plan.preview ? ['waiting','规划中'] : unmapped
          ? ['limited',data.item.kind === 'CALCULATION' ? '缺少计算输入' : '未匹配来源']
          : deferred ? ['limited','未核定金额'] : reason && !data.rows.some(actual)
            ? ['limited',reason] : evidenceState(data, gaps.get(id))});
    }
    function question(parent, treeData, entry, parentIds = new Set(), company = null) {
      if (!entry || parentIds.has(entry.id)) return;
      const {id} = entry;
      const itemId = treeData.answer_item_id;
      const key = JSON.stringify(company ? [itemId, id, company] : [itemId, id]);
      if (views.has(key)) return;
      questions++;
      const item = plan.proposal.answer_items?.find(row => row.item_id === itemId);
      const findings = (plan.semantic_findings || []).filter(row => row.leaf_id === id);
      const companies = company ? [company] : item?.company_ids || [];
      const matches = row => row.itemId === itemId && (!companies.length || companies.includes(row.companyId));
      const nodeVersions = (options.nodeBoard?.versions || []).filter(row => matches(row) && row.nodeId === id);
      const savedSummaries = !nodeVersions.length && id === treeData.root_id && item?.company_ids?.length === 1
        ? [...(options.conclusions?.get(itemId)?.values() || [])] : [];
      const supplements = (options.nodeBoard?.supplements || []).filter(matches);
      const owned = supplements.filter(row => row.nodeId === id);
      const latestByCompany = latestRevisions(nodeVersions);
      // A failed search creates a new decision without changing the material revision.
      const replaced = new Set(owned.filter(s => s.noNewEvidence && nodeVersions.some(row =>
        row.companyId === s.companyId && row.status !== 'OPEN' && row.inputRevision === latestByCompany.get(row.companyId)))
        .map(s => s.previousProofId));
      const latest = nodeVersions.filter(row => row.inputRevision === latestByCompany.get(row.companyId)
        && !replaced.has(row.proofId));
      const states = new Set(latest.map(row => row.status));
      const mixed = latest.length && (latestByCompany.size < companies.length || states.size > 1);
      const status = mixed ? ['limited','分公司查看']
        : latest[0]?.status === 'LIMITED' && latest[0].statusLabel ? ['limited', latest[0].statusLabel]
        : nodeStatus[latest[0]?.status]
        || (savedSummaries.at(-1)?.status === 'limited' ? nodeStatus.LIMITED : savedSummaries.length ? nodeStatus.ANSWERED : null);
      const request = options.nodeBoard?.pending;
      const pending = request && matches(request) && request.nodeId === id ? request : null;
      const sourced = supplements.filter(row => row.sourceNodeId === id);
      const related = supplements.filter(row => row.ancestorIds.includes(id));
      add(parent, key, {type:'question', itemId, missing:[], title:entry.question, entry, item, findings, company,
        nodeVersions, latest, savedSummaries, owned, related, status:plan.preview ? ['waiting','规划中']
          : pending ? ['waiting', '待分析'] : status, pending});
      const lineage = new Set([...parentIds, id]);
      for (const child of entry.child_ids || []) {
        question(key, treeData, treeData.nodes.find(row => row.id === child), lineage, company);
      }
      for (const addition of owned) {
        for (const child of addition.children) {
          question(key, treeData, {id:child.nodeId, question:child.question, check:child.check}, lineage, addition.companyId);
        }
      }
      for (const followup of sourced) {
        const id = supplementKey(followup);
        add(key, id, {type:'supplement', followup, title:'补查来源 · ' + followup.purpose,
          status:followup.noNewEvidence || ['NO_HIT','UNAVAILABLE'].includes(followup.status)
            ? ['limited','未取得新证据'] : ['found','已取得']});
      }
      const additions = [...descriptors].filter(([,data]) => data.extra && data.rows.some(row =>
        row.trace?.leaf_ids?.includes(id) || (id === treeData.root_id && !row.trace?.leaf_ids?.length &&
          row.trace?.answer_item_ids?.includes(itemId)))).map(([id]) => id);
      for (const eid of new Set([...(entry.evidence_ids || []), ...additions])) evidence(key, eid, key);
    }
    const shapes = plan?.proposal?.question_trees || [];
    if (plan?.preview) {
      for (const item of plan.proposal.answer_items) {
        const shape = shapes.find(t => t.answer_item_id === item.item_id);
        const root = shape?.nodes.find(n => n.id === shape.root_id);
        if (root) question('root',shape,root);
        else question('root',{answer_item_id:item.item_id, nodes:[]},{id:'@preview',question:item.question});
      }
    } else {
      for (const shape of shapes) question('root', shape, shape.nodes.find(row => row.id === shape.root_id));
      for (const id of descriptors.keys()) if (!attached.has(id)) evidence('root', id, 'root');
    }
    return {views, descriptors, titles, gaps, statuses, questions};
  }
  function readerText(text) {
    return (text || '').replace(/```[\s\S]*?```/g,'')
      .split(/(?<=[。！？\n])/).filter(line => !/(?:\bdef\s+\w+\s*\(|\breturn\s+\[|取数函数|计算函数|复算函数)/.test(line)).join('').trim();
  }
  // Keep the audit graph intact. Layout, navigation and counting all use this smaller tree.
  function questionsOnly(graph, passages, adaptive = false) {
    const views = new Map();
    for (const [key, row] of graph.views) {
      if (!['root','question'].includes(row.type)) continue;
      const children = [], materials = [], additions = [];
      for (const child of row.children) {
        const data = graph.views.get(child);
        if (data.type === 'question') children.push(child);
        else if (data.type === 'evidence') materials.push(data);
        else additions.push(data.followup);
      }
      const passage = passages?.get(row.entry?.id);
      const materialOnly = row.latest?.length && !passage && row.latest.every(v=>v.hasConclusion === false);
      views.set(key,{...row, children, materials, additions,
        status:materialOnly && row.status?.[0]==='ready' ? ['found','已整理资料'] : row.status,
        latest:row.latest?.map(v=>({...v,conclusion:readerText(!v.hasConclusion && !v.statusLabel && passage || v.conclusion)})),
        missing:(row.missing || []).map(k => graph.views.get(k))});
    }
    // One primary judgment belongs on the question card, not in a duplicate column.
    const root=views.get('root');
    if (adaptive && root?.children.length===1) {
      const key=root.children[0], main=views.get(key);
      if (main?.children.length) {
        views.set('root',{...main,title:root.title,type:'root',parent:null});
        for (const child of main.children) views.get(child).parent='root';
        views.delete(key);
      }
    }
    return {...graph, views};
  }

  function factsFor(data, graph) {
    const facts = [];
    for (const material of data.materials) {
      const {item,rows} = graph.descriptors.get(material.id);
      for (const row of rows) {
        for (const read of row.actual_reads || []) {
          if (read.status !== 'FOUND') continue;
          const source = read.source_verification || {};
          const fact = {...source, id:material.id, company:item.company_id || row.need?.company_id,
            label:source.label || material.shortTitle, period:source.period || item.fiscal_year || '',
            unit:source.unit === 'CNY_YUAN' ? '元' : source.unit, row:source.row || source.locator};
          if (fact.value == null && row.adopted_amount?.standard_value != null) {
            fact.value = row.adopted_amount.standard_value;
            fact.unit = '元';
          }
          if (fact.value != null || fact.row?.text || fact.row?.pdf_page) facts.push(fact);
          for (const hit of read.actual_sources || []) {
            if (!hit.text && !hit.pdf_page || hit.pdf_page === fact.row?.pdf_page && hit.document_sha256 === fact.row?.document_sha256) continue;
            facts.push({...fact,value:null,row:hit});
          }
          for (const result of read.calculated_values || []) {
            if (result.value == null) continue;
            const ratio = result.unit === 'RATIO';
            facts.push({...fact,value:ratio ? Number(result.value)*100 : result.value,
              unit:ratio ? '%' : result.unit === 'PERCENTAGE_POINT' ? '个百分点' : result.unit});
          }
        }
      }
    }
    return facts;
  }
  function period(value) {
    if (/^\d{4}1231–\d{4}1231$/.test(value)) return value.slice(0,4)+'–'+value.slice(9,13);
    return String(value).replace(/(\d{4})(\d{2})(\d{2})/g,'$1-$2-$3')
      .replace(/\b(20\d\d)(0[1-9]|1[0-2])\b/g,'$1年$2月');
  }
  function valueOf(f) {
    if (f.display && f.category !== 'filing_cell') return f.display.replace(' %','%');
    const number = Number(f.value);
    if (f.unit === '元' && Math.abs(number) >= 1e8) return (number/1e8).toFixed(2)+' 亿元';
    return (Number.isFinite(number) ? number.toLocaleString('zh-CN',{maximumFractionDigits:4}) : f.value) + (f.unit || '');
  }
  function linkButton(text, fn) {
    const button = el('button',text,'material-link');
    button.type = 'button';
    button.onclick = fn;
    return button;
  }
  function sourceText(parent, fact, runId, titles) {
    const loc = fact.row;
    const file=fact.category?.startsWith('material_');
    const caption = [fact.provider, titles.get(loc?.document_id) || (file && loc?.document_id),
      file && loc?.line_start && '第 '+loc.line_start+' 行', file && loc?.column && '第 '+loc.column+' 列', loc?.pdf_page && '第 '+loc.pdf_page+' 页',
      fact.paragraph && '第 '+fact.paragraph+' 段', fact.version_date].filter(Boolean);
    if (caption.length) parent.append(el('p',caption.join(' · '),'source-caption'));
    if (loc?.text) parent.append(el('blockquote',loc.text));
    window.addSourcePage?.(parent,runId,loc?.document_sha256,loc?.pdf_page,
      loc?.document_id?.startsWith('web-') ? '文件' : '年报');
    if (/^https:\/\//i.test(fact.url || '')) {
      const a = el('a','打开原文 ↗','material-link');
      a.href = fact.url; a.target = '_blank'; a.rel = 'noopener noreferrer';
      parent.append(a);
    }
  }

  function renderMaterials(card,data,graph,options,plan,key) {
    const facts = factsFor(data,graph);
    const {reading,runId} = options;
    const state = reading.map;
    const figures = facts.filter(f => f.value != null);
    const related=new Set([...(data.entry?.basedOn || []),...figures.flatMap(f=>Object.values(f.inputs || {}))]);
    for (const id of related) {
      for (const input of graph.descriptors.get(id)?.item?.input_ids || []) related.add(input);
    }
    const additional=factsFor({materials:[...related].filter(id=>graph.descriptors.has(id)).map(id=>({id}))},graph);
    const byId = new Map([...additional,...facts].map(f => [f.id,f]));
    const used = new Set();
    const detail = el('section',null,'figure-detail');
    detail.hidden = true;
    function showValue(f, user) {
      state.figure = [key,f.id];
      detail.hidden = false;
      detail.replaceChildren(el('h4',[f.product,f.label].filter(Boolean).join(' · ')),
        el('p',[f.company,period(f.period),f.basis].filter(Boolean).join(' · '),'hint'),
        el('strong',f.value==null ? '' : f.category === 'formula' ? valueOf(f) : numeric(f.value)+' '+(f.unit||'')));
      if (f.formula) {
        detail.append(el('p',f.formula.replace(/\bbefore\b/g,'基期').replace(/\bafter\b/g,'本期')));
        for (const [label,id] of Object.entries(f.inputs || {})) {
          const input = byId.get(id);
          if (!input || input === f) continue;
          const name = ({before:'基期',after:'本期'})[label] || [input.product,input.label].filter(Boolean).join(' · ');
          detail.append(linkButton([name,period(input.period),valueOf(input)].join(' · '),()=>showValue(input,true)));
        }
      } else sourceText(detail,f,runId,graph.titles);
      detail.append(linkButton('收起出处',() => {
        detail.hidden = true; state.figure = null; options.onSave();
        card.querySelector('[data-fact="'+CSS.escape(f.id)+'"]')?.focus({preventScroll:true});
      }));
      if (user) {
        options.onReading(key);
        detail.tabIndex = -1;
        detail.focus({preventScroll:true});
        const pane = document.getElementById('detail');
        pane.scrollBy({top:detail.getBoundingClientRect().top-pane.getBoundingClientRect().top-8,
          behavior:isReduced() ? 'instant' : 'smooth'});
      }
    }
    const triggers=(data.entry?.basedOn || []).map(id=>byId.get(id)).filter(Boolean);
    if (triggers.length) {
      const group=fold('触发追问的资料 · '+triggers.length+' 项','triggers');
      group.classList.add('reason-sources');
      for (const fact of triggers) {
        const link=linkButton([fact.company,fact.product,fact.label,period(fact.period),fact.value!=null && valueOf(fact)].filter(Boolean).join(' · '),
          ()=>showValue(fact,true));
        link.dataset.fact=fact.id;
        group.append(link);
      }
    }
    function figure(f, compact=false) {
      if (!f) return el('span','—');
      const label = compact && f.unit === '元' ? (Number(f.value)/1e8).toFixed(2) :
        (compact && f.unit === '%' && Number(f.value)>0 ? '+' : '') + valueOf(f);
      const button = linkButton(label,()=>showValue(f,true));
      button.dataset.fact = f.id;
      button.title = [f.company,period(f.period),f.product,f.label,'查看出处'].filter(Boolean).join(' · ');
      button.setAttribute('aria-label',button.title+' '+label);
      return button;
    }
    function table(parent, headers, rows) {
      const wrap = el('div',null,'data-scroll'), grid = el('table');
      const head = grid.createTHead().insertRow();
      for (const text of headers) head.append(el('th',text));
      const body = grid.createTBody();
      for (const values of rows) {
        const row = body.insertRow();
        for (const value of values) {
          const cell=row.insertCell();
          if (/^\d{4}-\d{2}-\d{2}$/.test(value)) cell.className='calendar-date';
          cell.append(value ?? '—');
        }
      }
      wrap.append(grid); parent.append(wrap);
    }
    function fold(label,id) {
      const group = el('details',null,'material-more');
      group.append(el('summary',label)); group.dataset.reading = id;
      card.append(group);
      return group;
    }
    for (const group of window.productRows(figures)) {
      card.append(el('h4','分产品收入 · 亿元'),el('small',[group.company,group.basis].filter(Boolean).join(' · ')));
      const hasGrowth = group.rows.some(r => r.values[2]);
      table(card,['产品',...group.dates.map(d => d.endsWith('1231') ? d.slice(0,4) : period(d)),...(hasGrowth?['同比']:[])],
        group.rows.map(({name,values}) => {
          const label = el('span',name === '产品' ? '产品合计' : name.replace(/[(（].*$/,''));
          label.title = name;
          return [label,...values.slice(0,hasGrowth?3:2).map(f => {if(f) used.add(f); return figure(f,true);})];
        }));
    }
    card.append(detail);
    const adopted = new Set(data.latest?.flatMap(r => r.sources?.map(s=>s.recordId) || []));
    const rest = figures.filter(f => !used.has(f));
    const main = rest.filter(f => !adopted.size || adopted.has(f.id));
    const visible = main.length ? main : rest;
    const multi = new Set(rest.map(f=>f.company)).size > 1;
    function valuesTable(parent, entries) {
      table(parent,['指标','期间','数值'],entries.map(f => [
        [multi && (!data.entry?.sample || f.category !== 'formula') && f.company, f.product,f.label,f.basis].filter(Boolean).join(' · '),period(f.period),figure(f)]));
    }
    const primary = used.size ? [] : visible.slice(0,8);
    if (primary.length) {
      card.append(el('h4',data.entry?.sample ? '样本汇总' : '关键数据'));
      valuesTable(card,primary);
    }
    const extra = rest.filter(f=>!primary.includes(f));
    if (extra.length) valuesTable(fold(data.entry?.sample ? '统计与分公司数据' : used.size ? '查看增减金额和其他数据' : '更多数据','more'),extra);
    if (data.entry?.sample) {
      const sample = data.entry.sample;
      table(fold('样本范围 · '+sample.length+' 家','sample'),['公司','范围','原因'],
        sample.map(r=>[r.name,r.status,r.reason]));
    }
    if (state.figure?.[0] === key && byId.has(state.figure[1])) showValue(byId.get(state.figure[1]),false);
    const excerpts = facts.filter(f => f.value == null);
    if (excerpts.length) {
      const parent = figures.length ? fold('查看原文片段','original') : card;
      for (const f of excerpts) sourceText(parent,f,runId,graph.titles);
    }
    for (const row of data.additions) {
      card.append(el('h4',row.purpose || '补查结果'));
      if (row.noNewEvidence || ['NO_HIT','UNAVAILABLE'].includes(row.status))
        card.append(el('p','补查未找到足够资料，相关判断仍受限制。','limit-copy'));
      for (const range of row.sourceRanges || []) {
        const doc = plan?.source_catalog?.documents?.find(d => d.document_id === range.documentId);
        const remote = plan?.public_filing_retrieval?.find(r => r.document_id === range.documentId && r.source_confirmed);
        window.addSourcePage?.(card,runId,doc?.document_sha256 || remote?.receipt?.sha256,range.page);
      }
    }
  }

  // A follow-up can add a child while its original branch is still on screen.
  // Until a new receipt arrives, preserve the saved evidence of existing nodes.
  function extendPlan(plan, proposal) {
    const previous = plan.proposal.question_trees.flatMap(t=>t.nodes);
    const byId = new Map(previous.map(n=>[n.id,n]));
    const trees = proposal.question_trees.map(t=>({...t,nodes:t.nodes.map(n=>({...byId.get(n.id),...n}))}));
    const present = new Set(trees.flatMap(t=>t.nodes.map(n=>n.id)));
    if (previous.some(n=>!present.has(n.id))) return plan;
    return {...plan,proposal:{...plan.proposal,answer_items:proposal.answer_items,question_trees:trees}};
  }

  // Eligibility describes a shared model turn, never a separate request per card.
  // Once tool execution starts, only the named tool target is actually busy.
  function activeStages(graph, {liveWork, nodeBoard}) {
    const stages = new Map();
    if (!liveWork) return stages;
    const {role,stages:actions} = liveWork;
    const applying = actions && Object.keys(actions).length;
    const batch = new Set(nodeBoard?.analysisNodes);
    for (const [key,row] of graph.views) {
      if (!row.entry) continue;
      const id = row.entry.id;
      if (applying && Object.hasOwn(actions,id)) stages.set(key,actions[id]);
      else if (applying && role==='PLANNER') stages.set(key,row.children.length ? 'waiting' : 'planned');
      else if (role==='WRITER' && !row.latest.length && row.materials.some(m=>['found','verified'].includes(m.status[0]))) {
        stages.set(key,'organize');
      }
      else if (role==='ANALYSIS' && (batch.has(id) || row.pending)) {
        stages.set(key,applying ? 'queued' : row.children.length ? 'summarize' : 'reason');
      }
    }
    if (role==='WRITER' || !stages.size || applying && ![...stages.values()].some(s=>['collect','verify','calculate'].includes(s))) {
      const unseen = applying && Object.values(actions).find(s=>['collect','verify','calculate'].includes(s));
      stages.set('root',unseen || (applying ? 'verify' :
        ({PLANNER:'plan',ANALYSIS:'reason',WRITER:'write',COLLECT:'collect'})[role] || 'verify'));
    }
    return stages;
  }

  function render(plan, options) {
    const graph = questionsOnly(describe(plan, options),options.passages,options.adaptive);
    const {reading} = options;
    const proof = document.getElementById('proof-content');
    const panel = document.getElementById('map-timeline');
    const state = reading.map;
    const detail = proof.parentElement;
    const count = [...graph.views.values()].filter(d => d.latest?.some(v => v.status !== 'OPEN') || d.savedSummaries?.length).length;
    document.getElementById('proof-count').textContent = graph.questions ? count+' / '+graph.questions+' 问' : '';
    function select(key, user = false) {
      const data = graph.views.get(key);
      if (!data) return;
      reading.current = key;
      if (user) {
        state.listTop = panel.hidden ? state.listTop : detail.scrollTop;
        state.showDetail = true;
        if (state.figure?.[0] !== key) state.figure = null;
        options.onReading(key);
      }
      window.ResearchMap.choose(key,user);
      panel.hidden = Boolean(state.showDetail);
      proof.hidden = !panel.hidden;
      if (!state.showDetail) { proof.replaceChildren(); return; }
      const active = proof.contains(document.activeElement) ? document.activeElement : null;
      const y = detail.scrollTop;
      const card = el('div',null,'evidence-card');
      const back = linkButton('‹  返回研究进程',() => {
        state.showDetail = false;
        select(key);
        detail.scrollTop = state.listTop || 0;
        panel.querySelector('[aria-pressed=true]')?.focus({preventScroll:true});
        options.onSave();
      });
      card.append(back,el('h3',data.title));
      if (!data.entry) {
        card.append(el('p',options.scopeNote || options.phase || options.emptyText,'hint'));
        options.onOverview?.(card);
      } else {
        const entry=data.entry;
        const parent=graph.views.get(data.parent);
        const context=(label,text) => {
          if (!text) return;
          const note=el('div',null,'judgment-note');
          note.append(el('h4',label),el('p',readerText(text)));
          card.append(note);
        };
        context('为什么追问',entry.reason);
        const limits = new Set();
        for (const row of data.latest) {
          if (data.latest.length>1) card.append(el('h4',row.companyId));
          if (row.conclusion && !(row.limitations || []).includes(row.conclusion)) {
            if (options.adaptive && row.hasConclusion) card.append(el('h4','当前判断'));
            card.append(el('p',row.conclusion));
          }
          for (const limit of row.limitations || []) limits.add(limit);
        }
        for (const row of data.savedSummaries) card.append(el('p',row.summary));
        if (data.pending) card.append(el('p',options.liveWork ? '推理中' : '待分析','hint'));
        for (const missing of data.missing) limits.add(missing.shortTitle+' · '+missing.status[1]);
        if (limits.size) card.append(el('h4','仍缺什么'));
        for (const limit of limits) card.append(el('p',limit,'limit-copy'));
        if (options.adaptive) {
          if (!data.latest.length && !entry.reason) context('核对重点',entry.check);
          context('什么会削弱这个解释',entry.weakens);
          if (parent?.entry) {
            context(entry.effect?'追问原本要核实什么':'与上一级的关系',entry.impact);
            context('上一级如何使用了结果',entry.effect);
            const summary=parent.latest.find(row=>row.hasConclusion && row.conclusion);
            if (summary) {
              const result=el('details',null,'material-more');
              result.dataset.reading='parent-result';
              result.append(el('summary','上一级的判断'),el('p',summary.conclusion));
              card.append(result);
            }
            const up=linkButton('↖ '+parent.title,()=>select(data.parent,true));
            up.classList.add('parent-question');
            up.title='查看上一级判断';
            card.append(up);
          }
          const section=options.sections?.get(entry.id);
          if (section) {
            const a=el('a','阅读对应段落 ↗','passage-link');
            a.href=section;
            card.append(a);
          }
        }
      }
      renderMaterials(card,data,graph,options,plan,key);
      for (const group of card.querySelectorAll('details')) {
        const id = JSON.stringify([key,group.dataset.reading]);
        group.open = reading.details.get(id) || false;
        group.querySelector('summary').onclick = () => {
          reading.details.set(id,!group.open);
          options.onReading(key);
        };
      }
      if (!user && proof.firstElementChild?.isEqualNode(card)) return;
      proof.replaceChildren(card);
      detail.scrollTop = user ? 0 : y;
      if (user) back.focus({preventScroll:true});
      else if (active?.dataset.fact) card.querySelector('[data-fact="'+CSS.escape(active.dataset.fact)+'"]')?.focus({preventScroll:true});
    }
    select(window.ResearchMap.render(graph,options,select));
  }
  window.ResearchTree = {render, describe, questionsOnly, activeStages, extendPlan, el, isReduced};
})();
