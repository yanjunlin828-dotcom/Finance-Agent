'use strict';

(() => {
  const $ = id => document.getElementById(id);
  const make = (tag, text, className) => {
    const node = document.createElement(tag);
    if (text !== undefined) node.textContent = text;
    if (className) node.className = className;
    return node;
  };
  const rail = $('evidence-body');
  const mobile = matchMedia('(max-width: 940px)');
  const calculations = new Map(), citations = new Map(), citedBy = new Map();
  let selectedButton, report;

  function button(text, handler, className) {
    const node = make('button', text, className);
    node.type = 'button';
    node.addEventListener('click', handler);
    return node;
  }

  function setSelection(event, number) {
    if (selectedButton) selectedButton.removeAttribute('aria-current');
    selectedButton = event.currentTarget;
    selectedButton.setAttribute('aria-current', 'true');
    showCitation(number);
  }

  function citationButton(number) {
    const trigger = button('[' + number + ']', e => setSelection(e, number), 'cite');
    trigger.dataset.number = number;
    trigger.setAttribute('aria-label', '查看引用 ' + number);
    return trigger;
  }

  function proseWithNumbers(text, numbers, linked) {
    const result = document.createDocumentFragment();
    const bound = new Map();
    for (const number of numbers) {
      const entry = citations.get(number);
      const item = entry?.evidence ? {status:'VALID', display:entry.evidence.display} : calculations.get(entry?.calculation);
      if (!item || item.status !== 'VALID') continue;
      const forms = [item.display, item.display.replace(' 个百分点', '个百分点')];
      const form = forms.find(value => text.includes(value));
      if (!form) continue;
      const start = text.indexOf(form);
      if (/[\d.,+\-]/.test(text[start-1] || '') || text.indexOf(form, start+form.length) !== -1) continue;
      bound.set(form, bound.has(form)?null:{start,number});
    }
    let offset = 0;
    for (const [value, match] of [...bound].filter(([,target])=>target).sort((a,b)=>a[1].start-b[1].start)) {
      if (match.start < offset) continue;
      result.append(document.createTextNode(text.slice(offset, match.start)));
      const trigger=button(value, e => setSelection(e, match.number), 'numeric-cite');
      trigger.dataset.number=match.number;
      result.append(trigger);
      if(citations.get(match.number)?.kind==='RESEARCH_DATA') linked.add(match.number);
      offset = match.start + value.length;
    }
    result.append(document.createTextNode(text.slice(offset)));
    return result;
  }

  function boardLink(id, title) {
    const node=report.judgments?.[id];
    if (!node?.itemId) return;
    const link=make('a',title || node.title+' ↗','question-link');
    link.href='/research?'+new URLSearchParams({run:report.runId,item:node.itemId,node:id});
    link.title=node.title;
    return link;
  }

  function passageSources(block,numbers,trigger,sentence) {
    const selected=sentence ?? -1;
    if (selectedButton) selectedButton.removeAttribute('aria-current');
    selectedButton=trigger;
    trigger.setAttribute('aria-current','true');
    $('evidence').dataset.open='true';
    $('overview').hidden=false;
    $('evidence-context').textContent=selected<0 ? '本段依据' : '本句依据';
    rail.replaceChildren();
    const link=boardLink(block.node);
    if (link) rail.append(link);
    const node=report.judgments?.[block.node];
    if (node?.reason) rail.append(make('p',node.reason,'source-reason'));
    for (const gap of report.limitations.filter(l=>l.node && l.node===block.node)) {
      rail.append(make('p',gap.text,'source-limit'));
    }
    const bySentence=block.spans.map(span=>[...new Set(span.citation_numbers || [])].filter(n=>citations.has(n)));
    if (bySentence.some(ids=>ids.length && ids.length<numbers.length)) {
      const filters=make('div',undefined,'sentence-sources');
      filters.setAttribute('role','group');
      filters.setAttribute('aria-label','按句查看依据');
      const characters=[...block.text];
      function option(index,label,quote) {
        const control=button(label,()=>passageSources(block,numbers,trigger,index));
        control.setAttribute('aria-pressed',String(index===selected));
        if (quote) control.title=quote;
        filters.append(control);
      }
      option(-1,'整段');
      rail.append(filters);
      bySentence.forEach((ids,i)=>{
        if (!ids.length) return;
        const span=block.spans[i];
        const quote=characters.slice(span.display_start,span.display_end).join('');
        option(i,'第 '+(i+1)+' 句',quote);
        if (selected===i) rail.append(make('p',quote,'source-reason'));
      });
    }
    listSources(selected<0 ? numbers : bySentence[selected],true);
    rail.scrollTop=0;
    if (sentence!==undefined) rail.querySelector('[aria-pressed="true"]')?.focus({preventScroll:true});
    else if (mobile.matches) $('evidence-title').focus({preventScroll:true});
    else trigger.focus({preventScroll:true});
  }

  function renderArticle(blocks) {
    for (const block of blocks) {
      const section = make('section', undefined, 'article-section');
      section.id = 'section-' + block.id;
      if (block.title) section.append(make('h2', block.title));
      const copy = make('p', undefined, 'article-copy');
      const characters = [...block.text];
      const sources=[...new Set(block.spans.flatMap(s=>[...(s.citation_numbers || []),...(s.display_citation_numbers || [])]))]
        .filter(n=>citations.has(n));
      const grouped=sources.length && sources.every(n=>citations.get(n).kind==='RESEARCH_DATA');
      let cursor = 0;
      for (const span of block.spans) {
        if (!Number.isInteger(span.display_start) || span.display_start < cursor ||
          span.display_end < span.display_start || span.display_end > characters.length) continue;
        copy.append(document.createTextNode(characters.slice(cursor, span.display_start).join('')));
        const text = characters.slice(span.display_start, span.display_end).join('');
        const numbers = span.citation_numbers ?? [];
        for (const n of new Set([...numbers, ...(span.display_citation_numbers || [])])) {
          if (!citedBy.has(n)) citedBy.set(n, new Map());
          citedBy.get(n).set(section, block.title || block.text);
        }
        const table = numbers.find(number => citations.get(number)?.quotation);
        const linked=new Set();
        if (span.unit_type === 'TABLE_REGION' && table !== undefined) {
          copy.append(button('查看完整表格原文', e => setSelection(e, table), 'quote-link'));
        } else {
          copy.append(proseWithNumbers(text, numbers, linked));
        }
        if (grouped) { cursor=span.display_end; continue; }
        const remaining=(span.display_citation_numbers ?? numbers).filter(n=>citations.has(n)&&!linked.has(n));
        if(remaining.length>1 && remaining.every(n=>citations.get(n).kind==='RESEARCH_DATA')) {
          const sup=make('sup');
          const open=button('依据 '+remaining.length,()=>{
            $('evidence').dataset.open='true';
            $('overview').hidden=false;
            $('evidence-context').textContent='本句引用';
            rail.replaceChildren(make('p',text,'passage'));
            listSources(remaining);
            if(mobile.matches)$('evidence-title').focus({preventScroll:true});
          },'cite');
          sup.append(open);
          copy.append(sup);
        } else for (const n of remaining) {
          const superscript = make('sup');
          superscript.append(citationButton(n));
          copy.append(superscript);
        }
        cursor = span.display_end;
      }
      copy.append(document.createTextNode(characters.slice(cursor).join('')));
      section.append(copy);
      const origin=boardLink(block.node,'查看推导 ↗');
      if (origin || grouped) {
        const tools=make('nav',undefined,'passage-tools');
        tools.setAttribute('aria-label','段落 '+block.id);
        section.tabIndex=-1;
        if (grouped) {
          const trigger=button('本段依据 · '+sources.length,e=>passageSources(block,sources,e.currentTarget),'passage-sources');
          trigger.setAttribute('aria-controls','evidence');
          tools.append(trigger);
        }
        if (origin) tools.append(origin);
        section.append(tools);
      }
      $('article-body').append(section);
    }
  }

  function chart(title, slots) {
    const resolved = slots.map(([slot])=>[...calculations.values()].find(item => item.slot===slot && item.status==='VALID'))
      .map((item,i)=>({item,label:slots[i][1],value:Number(item?.value)}));
    if (resolved.some(point=>!point.item||point.item.unit!=='RATIO'||!Number.isFinite(point.value))) return;
    const values = resolved.map(point => point.value);
    const lower = Math.min(0, ...values), upper = Math.max(0, ...values);
    const percent = value => (value-lower)/(upper-lower || 1)*100;
    const zero = percent(0);
    const figure = make('figure');
    figure.append(make('figcaption', title),make('small','单位 % · 以零为基准','plot-unit'));
    for (const point of resolved) {
      const row = make('div',undefined,'plot-row');
      const track = make('div',undefined,'plot-track');
      track.setAttribute('aria-hidden','true');
      track.style.setProperty('--zero', zero+'%');
      const bar = make('span',undefined,'plot-bar'+(point.value<0?' negative':''));
      const endpoint = percent(point.value);
      bar.style.setProperty('--start', Math.min(zero,endpoint)+'%');
      bar.style.setProperty('--extent', Math.abs(zero-endpoint)+'%');
      track.append(bar, make('span',undefined,'plot-zero'));
      row.append(button(point.label,e=>setSelection(e,point.item.citation),'data-link'), track,
        make('strong',point.item.display));
      figure.append(row);
    }
    rail.append(figure);
  }

  function table(columns, rows) {
    const result = make('table',undefined,'data-table');
    const head = result.createTHead().insertRow();
    for (const column of columns) {
      const label=make('th',column);
      label.scope='col';head.append(label);
    }
    const body = result.createTBody();
    for (const row of rows) {
      const tr = body.insertRow();
      for (const value of row) {
        const cell=tr.insertCell();
        if (value instanceof Node) cell.append(value); else cell.textContent=value ?? '';
        if (/^\d{4}-\d{2}-\d{2}$/.test(value)) cell.className='calendar-date';
      }
    }
    return result;
  }

  function renderSample(sample) {
    const group=make('details',undefined,'article-section');
    group.append(make('summary','核对样本 · '+sample.note),
      make('p',[sample.source,sample.classification,sample.obtained?.slice(0,10)].filter(Boolean).join(' · ')));
    const rows=sample.candidates.map(row=>[row.name+' '+row.code,row.status,row.reason,row.profile || '待核']);
    group.append(table(['公司','范围','理由','主营摘录'],rows));
    for (const [field,metric] of Object.entries(sample.metrics || {})) {
      const cells=sample.candidates.filter(r=>r.status==='纳入').map(row=>[row.name,...sample.periods.map(d=>{
        const rid=row.cells?.[field]?.[d];
        if(!rid)return Object.values(row.errors || {}).flat().join('、') || '缺资料';
        const n=sample.links[rid];
        const cell=make('span',citations.get(n).evidence.display);
        cell.append(citationButton(n));
        return cell;
      })]);
      group.append(make('h3',metric.label+' · 两期可比 '+metric.matched+' 家'),
        table(['公司',...sample.periods.map(d=>d.slice(0,4)+' 年')],cells));
    }
    $('article-body').append(group);
  }

  function showOverview() {
    if (selectedButton) selectedButton.removeAttribute('aria-current');
    $('overview').hidden = true;
    $('evidence-context').textContent = '研究总览';
    rail.replaceChildren();
    rail.scrollTop=0;
    chart('营业收入与经营现金流的同比变化', [
      ['revenue_growth','营业收入'],
      ['operating_cash_flow_net_growth','经营现金流净额'],
    ]);
    chart('经营现金流净额与收入比率', [
      ['ocf_revenue_ratio_2023','2023 年'],
      ['ocf_revenue_ratio_2024','2024 年'],
    ]);
    if (calculations.size) {
      rail.append(make('h3','相关计算'),table(['指标','结果'], [...calculations.values()].map(item=>[
        button(item.title,e=>setSelection(e,item.citation),'data-link'),item.display,
      ])));
    }
    listSources([...citations.keys()]);
  }

  function period(value) {
    return String(value).replace(/(\d{4})1231–(\d{4})1231/,'$1–$2').replace(/(\d{4})(\d{2})(\d{2})/g,'$1-$2-$3')
      .replace(/\b(20\d\d)(0[1-9]|1[0-2])\b/g,'$1年$2月');
  }

  function readerSources(numbers,passage) {
    const data = numbers.map(n => citations.get(n)).filter(e => e?.evidence);
    const amounts = [], excerpts = [], used = new Set();
    for (const {evidence:p,ref,number} of data) {
      if (['web','filing','material_text'].includes(p.api)) excerpts.push({p,number});
      else amounts.push({...p,number,id:ref,product:p.item,category:p.api});
    }
    const value = (f,text) => {
      const link = button(text,e => setSelection(e,f.number),'data-link');
      link.title = [f.company,f.item,f.label,f.period].filter(Boolean).join(' · ');
      return link;
    };
    for (const {company,dates,rows} of window.productRows(amounts)) {
      const growth = rows.some(r=>r.values[2]);
      const headers = ['产品',...dates.map(d=>d.endsWith('1231') ? d.slice(0,4) : d)];
      if (growth) headers.push('同比');
      const grid = table(headers,rows.map(row => {
        const name = make('span',row.name === '产品' ? '产品合计' : row.name.replace(/[(（].*$/,''));
        name.title = row.name;
        return [name,...row.values.slice(0,headers.length-1).map(f => {
          if (!f) return '—';
          used.add(f);
          return value(f,f.unit === '元' ? (Number(f.value)/1e8).toFixed(2) : f.display.replace(' %','%'));
        })];
      }));
      grid.classList.add('product-summary');
      rail.append(make('h3','分产品收入 · 亿元'),make('p',company),grid);
    }
    const extra = amounts.filter(f=>!used.has(f));
    if (extra.length) {
      const multi = new Set(extra.map(f=>f.company)).size > 1;
      const grid = table(['指标','期间','数值'],extra.map(f=>[
        [multi && f.company,f.item,f.label,f.basis].filter(Boolean).join(' · '),
        period(f.period),
        value(f,f.display)
      ]));
      if (!passage && (used.size || extra.length>10)) {
        const details = make('details');
        details.append(make('summary',used.size ? '增减金额和其他数据' : '查看全部数据'),grid);
        rail.append(details);
      } else rail.append(grid);
    }
    for (const {p,number} of excerpts) {
      const link = button('', e=>setSelection(e,number),'source-link source-excerpt');
      link.append(make('strong',[p.label,p.api==='filing' ? p.display : p.publisher].filter(Boolean).join(' · ')),
        make('small',String(p.value).slice(0,170)));
      rail.append(link);
    }
  }

  function listSources(numbers,passage=false) {
    readerSources(numbers,passage);
    numbers = numbers.filter(n=>!citations.get(n)?.evidence);
    if (numbers.length) rail.append(make('h3','正文出处'));
    for (const number of numbers) {
      const entry=citations.get(number);
      const source = entry.regions?.[0];
      const title = calculations.get(entry.calculation)?.title || entry.series?.label || (entry.kind === 'STRUCTURED_FIELD'
        ? '结构化数据' : entry.quotation ? '表格原文' : '原文依据');
      const link = button('', e => setSelection(e, entry.number), 'source-link');
      link.append(make('span','[' + entry.number + ']'), make('strong', title));
      if (entry.series) link.append(make('small', entry.series.period + ' · 本地固定样例'));
      if (source) link.append(make('span','PDF 第 ' + source.page + ' 页'));
      if (source) link.append(make('small', source.title || source.document));
      const passages = citedBy.get(entry.number);
      if (passages?.size) link.append(make('small', passages.values().next().value, 'passage'));
      rail.append(link);
    }
    if (!citations.size) rail.append(make('p','当前归档未附可定位的引用。'));
    rail.scrollTop=0;
  }

  function formula(item) {
    const ns='http://www.w3.org/1998/Math/MathML';
    function math(tag, ...children) {
      const node=document.createElementNS(ns,tag);
      for (const child of children) node.append(child);
      return node;
    }
    const op=text=>math('mo',text), label=text=>math('mtext',text);
    const first=item.inputs[0]?.label||'第一项',second=item.inputs[1]?.label||'第二项';
    const lhs = label(item.formulaTitle);
    let rhs;
    if (item.formula==='period_growth_v1') {
      rhs=math('mfrac',math('mrow',label('本期'),op('−'),label('上期')),math('mrow',op('|'),label('上期'),op('|')));
    } else if (item.formula==='growth_gap_pp_v1') {
      rhs=math('mrow',op('('),label(first),op('−'),label(second),op(')'),op('×'),math('mn','100'));
    } else if (['flow_to_flow_ratio_v1','stock_to_flow_ratio_v1'].includes(item.formula)) {
      rhs=math('mfrac',label(first),label(second));
    }
    const box=make('div',undefined,'formula');
    if (rhs) box.append(math('math',math('mrow',lhs,op('='),rhs)));
    else box.textContent=item.expression;
    return box;
  }

  function archivedAgeTable(text) {
    const lines=text.split('\n');
    const index=lines.indexOf('金额 比例 金额 比例');
    if(index<0||!lines.slice(0,index).includes('期末余额 期初余额'))return null;
    const age=/^(\S+) ([\d,.]+) ([\d.]+%) ([\d,.]+) ([\d.]+%)$/;
    const total=/^合计 ([\d,.]+) ([\d,.]+)$/;
    const rows=[];
    for(const line of lines.slice(index+1)){
      const row=line.match(age);
      if(row){rows.push(row.slice(1));continue;}
      const end=line.match(total);
      if(end&&rows.length){
        rows.push(['合计',end[1],'',end[2],'']);
        const source=table(['账龄','金额','比例','金额','比例'],rows);
        const headings=source.tHead.rows[0];
        headings.cells[0].rowSpan=2;
        const periods=source.tHead.insertRow(0);
        periods.append(headings.cells[0]);
        for(const period of ['期末余额（元）','期初余额（元）']){
          const heading=make('th',period);
          heading.colSpan=2;heading.scope='colgroup';periods.append(heading);
        }
        const frame=make('div',undefined,'source-table');
        frame.tabIndex=0;
        frame.setAttribute('role','region');
        frame.setAttribute('aria-label','预付款项账龄表，可横向滚动');
        frame.append(source);
        return frame;
      }
      return null;
    }
    return null;
  }

  function showCitation(number) {
    const entry=citations.get(number);
    if(!entry)return;
    $('evidence').dataset.open='true';
    $('overview').hidden=false;
    $('evidence-context').textContent='正文引用 '+number;
    rail.replaceChildren();
    for (const [section, text] of citedBy.get(number) || []) {
      const passage = button(text, () => {
        if (mobile.matches) closeEvidence();
        section.scrollIntoView({block:'center'});
        (section.querySelector('[data-number="' + number + '"]') || section.querySelector('.passage-sources'))?.focus({preventScroll:true});
      }, 'passage');
      passage.title = '定位正文段落';
      rail.append(passage);
    }
    for (const [index,node] of (entry.nodes || []).entries()) {
      const query = new URLSearchParams({run:report.runId, item:node.itemId, node:node.nodeId, company:node.companyId});
      const question=report.judgments?.[node.nodeId]?.title;
      const jump = make('a', (question || '回到对应问题' + (entry.nodes.length>1 ? ' '+(index+1) : '')) + ' ↗', 'node-link');
      jump.href = '/research?' + query;
      rail.append(jump);
    }
    const item=calculations.get(entry.calculation);
    if(item){
      rail.append(make('h3',item.title),make('div',item.display,'calculation-value'),formula(item));
      if (item.inputs.length) rail.append(table(['代入项','期间','登记值'],item.inputs.map(row=>[
        row.label,Array.isArray(row.period)?row.period.join('–'):row.period,row.display,
      ])));
      for (const reason of item.reasons) rail.append(make('p',reason));
      if(entry.inputs.length){
        rail.append(make('h4','计算输入来源'));
        for (const input of entry.inputs) rail.append(citationButton(input));
      }
    }else if(entry.kind === 'RESEARCH_DATA'){
      const p = entry.evidence;
      rail.append(make('h3', [p.item,p.label].filter(Boolean).join(' · ')),make('div',p.display,'calculation-value'));
      const rows = [[p.materialId?'文件':'研究对象',p.company],['期间',period(p.period)]];
      if (p.bondCode) rows.push(['转债代码',p.bondCode]);
      if (p.basis) rows.push(['口径',p.basis]);
      if (p.api === 'formula') {
        rows.push(['公式',p.formula?.replace(/\bbefore\b/g,'基期').replace(/\bafter\b/g,'本期')],['计算值',p.display]);
        for (const [key,n] of Object.entries(entry.inputs || {})) {
          const source=citations.get(n)?.evidence;
          const name=source ? [source.item,source.label,period(source.period)].filter(Boolean).join(' · ') : ({before:'基期',after:'本期'})[key] || '计算依据';
          rows.push([name,source ? button(source.display,e=>setSelection(e,n),'data-link') : citationButton(n)]);
        }
      } else if (p.api === 'assumption') {
        rows.push(['来源','用户给定情景'],['问题原文',p.excerpt]);
      } else if (p.materialId) {
        rows.push(['位置','第 '+p.row+' 行'+(p.column?'，第 '+p.column+' 列':'')],['资料日期',p.versionDate || '未标日期']);
        rail.append(make('blockquote',p.excerpt || p.value));
      } else if (p.api === 'web') {
        const position=p.page && p.lines ? '第 '+p.page+' 页第 '+p.lines.join('–')+' 行' :
          (p.page?'第 '+p.page+' 页 · ':'')+'第 '+p.row+' 段';
        if(p.kind) rows.push(['披露类型',p.kind]);
        rows.push(['发布方',p.publisher],['原文位置',position],
          ['发布日期',p.versionDate || '网页未标注']);
        rail.append(make('blockquote',p.value));
        if (p.page) window.addSourcePage?.(rail,report.runId,p.sha256,p.page,p.channel==='cninfo'?'公告':'文件');
      } else if (p.api === 'filing') {
        rows.push(['年报',p.document],['原文位置','第 '+p.row+' 页，第 '+p.lines.join('–')+' 行']);
        rail.append(make('blockquote',p.value));
        window.addSourcePage?.(rail, report.runId, p.sha256,p.row);
      } else if (p.api === 'filing_cell') {
        rows.push([p.bondCode?'付息公告':'年报',p.bondCode?p.publisher:p.document],['披露日期',p.versionDate],[p.bondCode?'票面利率':'原表金额',p.cell.amount+' '+p.cell.unit],
          ['原文位置','第 '+p.cell.row+' 页第 '+p.cell.line+' 行']);
        if (p.cell.original) rows.push(['调整前',p.cell.original+' '+p.cell.unit]);
        if (p.cell.excerpt) rail.append(make('blockquote',p.cell.excerpt));
        if (p.cell.headerPage && p.cell.headerPage !== p.cell.row) {
          rows.push(['表头位置','第 '+p.cell.headerPage+' 页']);
          window.addSourcePage?.(rail, report.runId, p.sha256,p.cell.headerPage);
        }
        for (const [ref,num] of Object.entries(entry.verification || {})) {
          rows.push([ref===p.cell.ref?'原表所在行':'表头与附注',citationButton(num)]);
        }
        window.addSourcePage?.(rail, report.runId, p.sha256,p.cell.row,p.bondCode?'公告':'年报');
      } else {
        if(p.api==='nbs' && p.excerpt)rail.append(make('blockquote',p.excerpt));
        rows.push(['原始值',p.value+' '+p.unit],['来源',p.publisher || 'Tushare'],
          ['披露日期',p.versionDate || '未提供']);
      }
      if (/^https:\/\//i.test(p.url || '')) {
        const link=make('a','打开原始出处 ↗','node-link');
        link.href=p.url; link.target='_blank'; link.rel='noopener noreferrer';
        rail.append(link);
      }
      if (p.crosscheck?.match && entry.verification) {
        const check=p.crosscheck;
        rows.push(['年报核对','第 '+check.row+' 页第 '+check.line+' 行，'+check.amount+' '+check.unit]);
        for (const [ref,num] of Object.entries(entry.verification)) {
          rows.push([ref===check.ref?'原表所在行':'表头与附注',citationButton(num)]);
        }
      }
      rail.append(table(['项目','数据与来源'],rows));
    }else if(entry.kind === 'SERIES'){
      const data = entry.series;
      rail.append(make('h3',data.label),table(['字段','本地固定样例'],[
        [data.period.includes('T') ? '报价时点' : '指标所属期',data.period],
        ['发布日期',data.published],['原始数值',data.value+' '+data.unit],['序列',data.id],['记录版本',data.version],
      ]));
    }else if(entry.kind === 'STRUCTURED_FIELD'){
      const field = entry.statement;
      rail.append(make('h3','东方财富合并利润表'),table(['项目','数据与来源'],[
        ['证券代码',field.company_id],['报告期间',field.period_start+' 至 '+field.period_end],
        ['营业收入（元）',field.value],['首次披露日',field.notice_date],['数据版本日',field.version_date],
      ]));
    }else{
      rail.append(make('h3',entry.quotation?'完整表格原文':'来源原文'));
      if(entry.quotation){
        const data=archivedAgeTable(entry.quotation);
        if(data)rail.append(data);
        const original=make('details');
        original.open=!data;
        original.append(make('summary','完整归档引文'),make('pre',entry.quotation));
        rail.append(original);
      }
      for(const source of entry.regions??[]){
        const location=(source.title || source.document)+' · PDF 第 '+source.page+' 页 · 第 '+source.firstLine+'–'+source.lastLine+' 行';
        const quote=make('div',undefined,'quote');
        quote.append(make('p',location));
        if (source.title) quote.title = source.document;
        window.addSourcePage?.(quote, report.runId, source.documentSha256, source.page);
        if(source.text&&!entry.quotation)quote.append(make('pre',source.text));
        rail.append(quote);
      }
    }
    rail.scrollTop=0;
    if(mobile.matches)$('evidence-title').focus({preventScroll:true});
  }

  function closeEvidence(){
    $('evidence').dataset.open='false';
    if(selectedButton?.isConnected)selectedButton.focus({preventScroll:true});
    else $('mobile-evidence').focus({preventScroll:true});
  }

  async function start() {
    const id=location.pathname.split('/').at(-1);
    const board = /^research-[0-9a-f]{32}$/.test(id) ? '/research' : '/';
    $('return-board').href = board + '?run=' + encodeURIComponent(id);
    try {
      report=await (await workbenchRequester()('/api/runs/'+encodeURIComponent(id)+'/report')).json();
      if (report.runId !== id) throw new Error('报告与当前任务不匹配。');
      if (board === '/research') sessionStorage.setItem('finresearch-board-report-opened/' + id, '1');
      for (const calc of report.calculations) calculations.set(calc.ref,calc);
      for (const cite of report.citations) citations.set(cite.number,cite);
      const title = report.displayTitle || (report.subject && report.subject.length < report.title.length ? report.subject : report.title);
      document.title=title+' · FinResearch';
      $('report-title').textContent=title;
      if (report.question && report.question !== title) {
        $('original-question').hidden = false;
        $('original-question').querySelector('p').textContent = report.question;
      }
      const label=report.executionMode === 'SUBSCRIPTION_FIXTURE' ? '固定回放 · '+report.status : report.localRevenue ? '原表直查' : report.status;
      $('report-status').textContent=label;
      $('report-status').classList.toggle('is-limited',!report.localRevenue && report.resultKind!=='PUBLISHED');
      const period = report.scope.time;
      $('report-meta').textContent=[report.sample?.note || report.scope.companies?.join(' / '),report.scope.years?.join('–'),
        period && (period.at || [period.start,period.end].join(' 至 ')), report.scope.currency,
        report.scope.asOf?'资料截至 '+report.scope.asOf:'',board === '/' ? report.runTitle : ''].filter(Boolean).join('  ·  ');
      if(report.limitations.length){
        const area=$('limitations');
        area.hidden=false;
        area.append(make('h2','核查范围与限制'));
        for(const limit of report.limitations){
          const row=make('p');
          if (limit.title && limit.title.replace(/[。？]$/, '') !== title.replace(/[。？]$/, '')) row.append(make('strong',limit.title + '　'));
          row.append(document.createTextNode(limit.text));
          const back=boardLink(limit.node,'查看对应问题 ↗');
          if (back) row.append(' ',back);
          area.append(row);
        }
      }
      $('original-content').textContent=report.markdown;
      $('export').hidden=false;
      $('export').onclick=()=>{
        const link=make('a');
        link.download=label+'-'+id+'.md';
        link.href=URL.createObjectURL(new Blob(['> '+label+'\n\n',report.markdown],{type:'text/markdown;charset=utf-8'}));
        link.click();
        setTimeout(()=>URL.revokeObjectURL(link.href),1000);
      };
      $('original').hidden=false;
      $('original').onclick=()=>{
        $('original-block').hidden=false;$('original-block').open=true;
        $('original-block').querySelector('summary').focus();
      };
      if(report.blocks.length)renderArticle(report.blocks);
      else{
        for(const [i,part] of report.markdown.trim().split(/\n\s*\n/).entries()){
          const heading=part.match(/^#{1,3} (.+)$/);
          renderArticle([{id:i,title:heading?.[1]||'',text:heading?'':part,spans:[]}]);
        }
      }
      if(report.sample)renderSample(report.sample);
      $('mobile-evidence').hidden=false;
      $('mobile-evidence').onclick=()=>{$('evidence').dataset.open='true';$('evidence-title').focus({preventScroll:true});};
      $('close-evidence').onclick=closeEvidence;
      document.addEventListener('keydown',e=>{if(e.key==='Escape'&&!document.querySelector('dialog[open]')&&mobile.matches&&$('evidence').dataset.open==='true')closeEvidence();});
      $('overview').onclick=showOverview;
      showOverview();
      await presentResearchView(() => {
        $('report').hidden=false;
        $('load-state').hidden=true;
      });
      if (/^#section-\d+$/.test(location.hash)) {
        const target=$(location.hash.slice(1));
        if (target) {
          target.scrollIntoView({block:'center'});
          if (!mobile.matches) target.querySelector('.passage-sources')?.click();
        }
      }
    }catch(error){
      $('load-state').textContent=error.message;
    }
  }
  start();
})();
