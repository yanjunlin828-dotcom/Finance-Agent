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
  const calculations = new Map(), citations = new Map();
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
    trigger.setAttribute('aria-label', '查看引用 ' + number);
    return trigger;
  }

  function proseWithNumbers(text, numbers) {
    const result = document.createDocumentFragment();
    const bound = new Map();
    for (const number of numbers) {
      const item = calculations.get(citations.get(number)?.calculation);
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
      result.append(button(value, e => setSelection(e, match.number), 'numeric-cite'));
      offset = match.start + value.length;
    }
    result.append(document.createTextNode(text.slice(offset)));
    return result;
  }

  function renderArticle(blocks) {
    for (const block of blocks) {
      const section = make('section', undefined, 'article-section');
      section.id = 'section-' + block.id;
      if (block.title) section.append(make('h2', block.title));
      const copy = make('p', undefined, 'article-copy');
      const characters = [...block.text];
      let cursor = 0;
      for (const span of block.spans) {
        if (!Number.isInteger(span.display_start) || span.display_start < cursor ||
          span.display_end < span.display_start || span.display_end > characters.length) continue;
        copy.append(document.createTextNode(characters.slice(cursor, span.display_start).join('')));
        const text = characters.slice(span.display_start, span.display_end).join('');
        const numbers = span.citation_numbers ?? [];
        const table = numbers.find(number => citations.get(number)?.quotation);
        if (span.unit_type === 'TABLE_REGION' && table !== undefined) {
          copy.append(button('查看完整表格原文', e => setSelection(e, table), 'quote-link'));
        } else {
          copy.append(proseWithNumbers(text, numbers));
        }
        for (const n of span.display_citation_numbers ?? numbers) {
          if (!citations.has(n)) continue;
          const superscript = make('sup');
          superscript.append(citationButton(n));
          copy.append(superscript);
        }
        cursor = span.display_end;
      }
      copy.append(document.createTextNode(characters.slice(cursor).join('')));
      section.append(copy);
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
      }
    }
    return result;
  }

  function showOverview() {
    if (selectedButton) selectedButton.removeAttribute('aria-current');
    $('overview').hidden = true;
    $('evidence-context').textContent = '研究总览';
    rail.replaceChildren();
    chart('营业收入与经营现金流的同比变化', [
      ['revenue_growth','营业收入'],
      ['operating_cash_flow_net_growth','经营现金流净额'],
    ]);
    chart('经营现金流净额与收入比率', [
      ['ocf_revenue_ratio_2023','2023 年'],
      ['ocf_revenue_ratio_2024','2024 年'],
    ]);
    if (calculations.size) {
      rail.append(make('h3','登记计算'),table(['指标','结果'], [...calculations.values()].map(item=>[
        button(item.title,e=>setSelection(e,item.citation),'data-link'),item.display,
      ])));
    }
    const quotations = [...citations.values()].filter(entry=>entry.quotation);
    if (quotations.length) {
      rail.append(make('h4','原文表格'));
      for (const q of quotations) rail.append(button('查看引用 '+q.number+' 的完整原文',e=>setSelection(e,q.number),'quote-link'));
    }
    if (!calculations.size && !quotations.length) rail.append(make('p','可通过正文中的引用查看本次归档依据。'));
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
    $('evidence-context').textContent='归档引用 '+number;
    rail.replaceChildren();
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
    }else if(entry.kind === 'STRUCTURED_FIELD'){
      const field = entry.statement;
      rail.append(make('h3','东方财富合并利润表'),table(['字段','归档内容'],[
        ['证券代码',field.company_id],['报告期间',field.period_start+' 至 '+field.period_end],
        ['营业收入（元）',field.value],['首次披露日',field.notice_date],['数据版本日',field.version_date],
        ['接口',field.endpoint],['查询参数',new URLSearchParams(field.parameters).toString()],
        ['响应位置',field.json_pointer],['响应 SHA-256',field.response_sha256],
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
        const location=source.document+' · PDF 第 '+source.page+' 页 · 第 '+source.firstLine+'–'+source.lastLine+' 行';
        const quote=make('div',undefined,'quote');
        quote.append(make('p',location));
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
    $('return-board').href='/?run='+encodeURIComponent(id);
    try {
      report=await (await workbenchRequester()('/api/runs/'+encodeURIComponent(id)+'/report')).json();
      if (report.localRevenue) $('return-board').href='/research?run='+encodeURIComponent(id);
      for (const calc of report.calculations) calculations.set(calc.ref,calc);
      for (const cite of report.citations) citations.set(cite.number,cite);
      document.title=report.title+' · FinResearch';
      $('report-title').textContent=report.title;
      $('report-status').textContent=report.status;
      $('report-status').classList.toggle('is-limited',report.status==='有限发布');
      $('report-meta').textContent=[report.scope.companies.join(' / '),report.scope.years.join('–'),
        report.scope.asOf?'资料截至 '+report.scope.asOf:'',report.runTitle].filter(Boolean).join('  ·  ');
      if(report.limitations.length){
        const area=$('limitations');
        area.hidden=false;
        area.append(make('h2','发布范围限制'));
        for(const limit of report.limitations){
          const row=make('p');row.append(make('strong',limit.title),document.createTextNode(' '+limit.text));area.append(row);
        }
      }
      $('original-content').textContent=report.markdown;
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
      $('mobile-evidence').hidden=false;
      $('mobile-evidence').onclick=()=>{$('evidence').dataset.open='true';$('evidence-title').focus({preventScroll:true});};
      $('close-evidence').onclick=closeEvidence;
      document.addEventListener('keydown',e=>{if(e.key==='Escape'&&mobile.matches&&$('evidence').dataset.open==='true')closeEvidence();});
      $('overview').onclick=showOverview;
      showOverview();
      $('report').hidden=false;
      $('load-state').hidden=true;
    }catch(error){
      $('load-state').textContent=error.message;
    }
  }
  start();
})();
