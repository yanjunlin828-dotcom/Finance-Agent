// The map never advances a task. It renders the same verified snapshot as the outline.
(() => {
  'use strict';
  const {el, isReduced} = window.ResearchTree;
  const $ = id => document.getElementById(id);
  const pane = $('tree-scroll'), board = $('tree-content'), run = $('run-board');
  const scene = el('div', undefined, 'map-scene');
  const svg = name => document.createElementNS('http://www.w3.org/2000/svg', name);
  const lines = svg('svg');
  lines.id = 'map-links';
  lines.setAttribute('aria-hidden', 'true');
  scene.append(lines);
  const modes = document.querySelector('.map-modes'), zoomBar = document.querySelector('.map-zoom');
  const zoomControl = action => zoomBar.querySelector('[data-zoom="' + action + '"]');
  const narrow = matchMedia('(max-width: 960px)');
  let graph, opts, select, state, current, focus, geometry, dragging;
  let expanded = new Set(), positions = new Map();
  const parents = key => {
    const path = [];
    while (key && graph.views.has(key)) {
      path.unshift(key);
      key = graph.views.get(key).parent;
    }
    return path;
  };
  const children = key => graph.views.get(key).children;
  const selected = () => parents(current).reverse().find(key => positions.has(key)) || 'root';
  const icon = name => {
    const s = svg('svg'), use = svg('use');
    use.setAttribute('href', '#i-' + name);
    s.append(use);
    s.setAttribute('aria-hidden','true');
    return s;
  };
  const stages = {
    plan:'拆解问题中', collect:'数据收集中', calculate:'计算中', reason:'推理中',
    summarize:'汇总中', write:'撰写中', verify:'核对中',
    collected:'已取材', checked:'已核对', queued:'待核对', gap:'资料待核实',
    waiting:'待汇总', planned:'待取材', organize:'整理中'
  };
  const working = new Set(['plan','collect','calculate','reason','summarize','write','verify','organize']);
  const marks = {ready:'ok', verified:'ok', limited:'gap', blocked:'gap', found:'paper'};
  function rootLabel() {
    if (opts.resultKind === 'NO_MATERIAL') return '资料不足';
    if (['SOURCES_ONLY','DATA_SUMMARY'].includes(opts.resultKind)) return '已整理资料';
    if (opts.resultKind === 'LIMITED' || opts.state === 'PARTIAL_PUBLISHED') return '有限结论';
    if (opts.state === 'PUBLISHED') return '已完成';
    return '研究问题';
  }
  function updateStatus(n, phase) {
    const active = working.has(phase);
    const {el:wrap,info} = n;
    const label = stages[phase] || (n.parent ? info.label : rootLabel());
    const mark = active ? 'spin' : phase==='gap' ? 'gap' : phase==='collected' ? 'paper'
      : phase==='checked' || label==='已完成' ? 'ok' : marks[info.tone] || 'clock';
    const tag = wrap.querySelector('.map-meta');
    const entry=graph.views.get(n.id)?.entry;
    const follow=entry?.introduced>1 && Boolean(entry.reason || entry.basedOn?.length) && Boolean(graph.views.get(n.parent)?.entry);
    const stamp = mark + label + follow;
    wrap.querySelector('.node').setAttribute('aria-label',info.title+'，'+label+'，查看详情');
    if (tag.dataset.status===stamp) return;
    tag.dataset.status = stamp;
    wrap.toggleAttribute('data-working',active);
    const row = el('span',null,'phase-row');
    row.append(mark==='spin' ? el('i',null,'phase-spinner') : icon(mark),el('span',label));
    // Several tool callbacks can land in the same frame. Roll from the
    // last visible line, skipping labels that never reached the screen.
    const last = tag.firstElementChild?.classList.contains('phase-out') &&
      performance.now()-Number(tag.dataset.changed)<60 ? tag.firstElementChild : tag.lastElementChild;
    tag.dataset.changed = performance.now();
    tag.replaceChildren(row);
    if (follow) row.append(el('small','追问','branch-origin'));
    if (last && !isReduced() && !document.hidden) {
      last.classList.add('phase-out');
      last.setAttribute('aria-hidden','true');
      tag.prepend(last);
      last.onanimationend = e => { if (e.target===last) last.remove(); };
    }
  }
  function syncActivity(liveWork = opts?.liveWork) {
    if (!graph) return;
    opts.liveWork = liveWork;
    const phases = window.ResearchTree.activeStages(graph,opts);
    // A closed subtree delegates its live indicator to its nearest visible parent.
    const visible = new Map();
    for (const [key,phase] of phases) {
      const host = positions.has(key) ? key : parents(key).reverse().find(k=>positions.has(k));
      if (host && (working.has(phase) || !visible.has(host))) visible.set(host,phase);
    }
    for (const n of positions.values()) updateStatus(n,visible.get(n.id));
    for (const button of $('map-timeline').querySelectorAll('[data-target]')) {
      const key=button.dataset.target;
      if (key==='root' || button.hasAttribute('data-past')) continue;
      const caption=button.lastElementChild;
      const text=stages[phases.get(key)] || caption.dataset.rest;
      if (caption.textContent!==text) caption.textContent=text;
    }
  }

  function action(label, fn, css) {
    const b = el('button',label,css);
    b.type = 'button';
    b.onclick = fn;
    return b;
  }

  // Do not infer a conclusion from a material receipt or a past revision.
  function content(data) {
    if (data.type === 'root') {
      const scope = [opts.companies?.length > 3 ? opts.companies.length+' 家公司' : opts.companies?.join('、'), opts.years?.join(' / ')].filter(Boolean).join(' · ');
      const answer=data.latest?.find(v=>v.hasConclusion)?.conclusion;
      return {title:data.title, label:scope || '研究问题', tone:'subject', answer};
    }
    const [status, label] = data.status || ['idle','待分析'];
    const card = {title:data.shortTitle || data.title, label, tone:status};
    if (data.entry?.introduced>1 && data.entry?.reason && !data.latest.length) card.answer=data.entry.reason;
    {
      const last = data.latest[0];
      if (data.pending) {
        card.tone = 'active';
        card.answer = data.pending.companyId;
      } else if (data.latest.length > 1 || label === '分公司查看') {
        card.answer = data.latest.map(r => r.companyId + ' ' +
          ({ANSWERED:'有结论', LIMITED:'有限', OPEN:'缺证'})[r.status]).join(' · ');
      } else if (last?.status === 'OPEN') {
        card.tone = 'blocked';
        card.answer = last.limitations?.[0] || last.conclusion;
      } else {
        card.answer = last?.conclusion || data.savedSummaries.at(-1)?.summary || data.findings[0]?.detail || card.answer;
        if (!opts.preview && !card.answer && data.entry.child_ids?.length) {
          card.label = '待汇总';
          card.answer = data.entry.child_ids.length + ' 个子问题';
        }
      }
      if (!last && !data.pending && !data.savedSummaries.length && data.missing.length) {
        const required = data.missing.filter(item => item.status[0] === 'blocked');
        if (required.length) {
          card.tone = 'blocked';
          card.label = '缺少必要材料';
          card.answer = required[0].shortTitle + (required.length > 1 ? ' 等 ' + required.length + ' 项' : '');
        } else if (!data.children.length) {
          card.tone = 'limited';
          card.label = '部分受限';
          const gap = data.missing[0];
          card.answer = gap.shortTitle + ' · ' + gap.status[1];
        }
      }
    }
    return card;
  }

  function box(key, depth, open, info) {
    const data = graph.views.get(key);
    const wrap = el('div', undefined, 'box ' + info.tone);
    wrap.dataset.mapKey = key;
    wrap.dataset.mapKind = data.type;
    wrap.dataset.level = depth;
    const b = action(null, () => select(key,true), 'node');
    b.dataset.control = key + '/pick';
    b.setAttribute('aria-controls','inspector');
    b.title = [data.title, info.answer].filter(Boolean).join('\n');
    const tag = el('span',null,'map-meta');
    if (!depth) {
      const detail = el('span', info.answer ? '查看判断与依据' : '查看完整问题', 'whole');
      detail.append(icon('exit'));
      const head = el('span',null,'root-head');
      head.append(tag);
      if (info.label !== '研究问题') head.append(el('span',info.label,'stock'));
      b.append(head,el('strong', info.title, 'subject'));
      if (info.answer) b.append(el('span',info.answer,'rootResult'));
      b.append(detail);
    } else {
      b.append(tag, el('strong', info.title));
      if (info.answer) b.append(el('span', info.answer, 'answer'));
    }
    wrap.append(b);
    if (depth && data.children.length) {
      const fold = action(null, () => toggle(key), 'fold');
      const label = (open ? '收起' : '展开') + data.title + '的下级问题';
      fold.title = label;
      fold.dataset.control = key + '/fold';
      fold.setAttribute('aria-label', label);
      fold.setAttribute('aria-expanded', String(open));
      fold.append(icon(open ? 'minus' : 'plus'));
      wrap.append(fold);
    }
    return wrap;
  }

  // With many independent questions, keep just the actual working branch open.
  function openPath(key) {
    for (const parent of parents(key).slice(0,-1)) expanded.add(parent);
  }
  function expandCurrent() {
    expanded.clear();
    let anchor = 'root';
    while (children(anchor).length === 1 && children(children(anchor)[0]).length) {
      anchor = children(anchor)[0];
      expanded.add(anchor);
    }
    if (pane.clientWidth < 700) {
      openPath(focus);
      return;
    }
    // Keep the reasoning visible when focus returns to the root for writing or review.
    // On larger maps show the immediate premises, plus the active path.
    if (opts.adaptive) {
      const branches=children(anchor).filter(key=>children(key).length);
      if (graph.questions<=12) {
        for (const [key,row] of graph.views) if (row.children.length) expanded.add(key);
        return;
      }
      if (branches.length && branches.reduce((n,k)=>n+children(k).length,0)<=10) {
        for (const key of branches) expanded.add(key);
      } else if (focus===anchor && branches.length) {
        expanded.add(branches[0]);
      }
    }
    const branch = parents(focus)[parents(anchor).length];
    if (branch) {
      let limit = 12;
      const add = key => {
        if (!children(key).length || children(key).length > limit) return;
        limit -= children(key).length;
        expanded.add(key);
        children(key).forEach(add);
      };
      add(branch);
    }
    openPath(focus);
  }
  function exposure() {
    if (state.mode === 'brief') expanded.clear();
    if (state.mode === 'current') {
      if (opts.preview) expanded = new Set(graph.views.keys());
      else expandCurrent();
    }
    if (state.mode === 'all') expanded = new Set(graph.views.keys());
  }
  let nextBirth = 0;
  function build(animate) {
    const old = positions;
    const motion = animate && !isReduced() && !document.hidden;
    const now = performance.now();
    const previousGeometry = geometry;
    let order = 0;
    positions = new Map();
    const visit = (key, depth) => {
      const data = graph.views.get(key);
      const open = !depth || state.overview || expanded.has(key);
      const info = content(data);
      const stamp = JSON.stringify([info,open,depth,Boolean(data.children.length),data.title]);
      const prior = old.get(key) || (depth===1 && old.get(JSON.stringify([data.itemId,'@preview'])));
      let element = prior?.el;
      if (prior?.stamp !== stamp || prior.id !== key) {
        const fresh = box(key,depth,open,info);
        if (prior && prior.id===key) {
          const focused = element.contains(document.activeElement) && document.activeElement.dataset.control;
          fresh.querySelector('.map-meta').replaceWith(element.querySelector('.map-meta'));
          element.className = fresh.className;
          element.replaceChildren(...fresh.children);
          if (focused) [...element.querySelectorAll('button')].find(b=>b.dataset.control===focused)?.focus({preventScroll:true});
        } else {
          element = fresh;
          scene.append(element);
        }
      }
      const arrived = motion && depth && !prior;
      const afterParent = (positions.get(data.parent)?.born || 0) + 325;
      const delay = arrived ? Math.min(1850,Math.max(nextBirth-now,afterParent-now,0)) : 0;
      if (arrived) nextBirth = now+delay+Math.max(45,100-graph.questions*2);
      const receipt = depth && (data.latest.length || data.savedSummaries.length) && info.tone!=='found'
        && (data.latest.some(v=>v.hasConclusion!==false && v.status!=='OPEN') || data.savedSummaries.length || info.tone==='ready')
        ? JSON.stringify([info.tone,info.answer,data.latest.map(v=>[v.companyId,v.conclusion,v.sources])]) : null;
      const returning = motion && prior && receipt && receipt!==prior.receipt;
      const node = {id:key,level:depth,el:element,stamp,info,parent:data.parent,receipt,returning,
        edge:prior?.edge, arrived, delay, born:arrived ? now+delay : prior?.born, kids:[]};
      positions.set(key,node);
      if (open) node.kids = data.children.map(child => visit(child,depth+1));
      if (returning) {
        const afterChildren = Math.max(0,...node.kids.filter(k=>k.returning).map(k=>k.returnAt+510));
        node.returnAt = Math.max(afterChildren,Math.min(order++*110,440));
        element.style.setProperty('--roll-delay',node.returnAt+'ms');
      } else element.style.removeProperty('--roll-delay');
      return node;
    };
    visit('root',0);
    const kept = new Set([...positions.values()].map(node=>node.edge));
    for (const [key,node] of old) if (!positions.has(key)) {
      node.el.remove();
      if (node.edge && !kept.has(node.edge)) node.edge.remove();
    }
    for (const b of modes.children) {
      b.setAttribute('aria-pressed',String(!state.overview && b.dataset.mode === state.mode));
      b.disabled = !children('root').length;
    }
    syncActivity();
    place();
    if (!motion || !geometry) return;
    const shifts = new Map();
    const move = {duration:260,easing:'ease-out'};
    for (const n of positions.values()) {
      if (n.arrived) {
        n.el.animate([
          {opacity:0,clipPath:'inset(-12px 100% -12px -12px round 12px)',transform:'translateX(-12px)'},
          {opacity:1,clipPath:'inset(-12px -16px -12px -12px round 12px)',transform:'translateX(0)'}
        ],{duration:390,delay:n.delay+105,fill:'backwards',easing:'cubic-bezier(.2,.7,.2,1)'});
      }
      const prev = old.get(n.id);
      if (prev && previousGeometry && !state.overview) {
        const dx = (previousGeometry.ox+prev.x*previousGeometry.zoom-geometry.ox)/geometry.zoom-n.x;
        const dy = (previousGeometry.oy+prev.y*previousGeometry.zoom-geometry.oy)/geometry.zoom-n.y;
        if (Math.abs(dx)+Math.abs(dy)>1) {
          const origin = getComputedStyle(n.el).translate;
          const [x,y] = origin==='none' ? [0,0] : origin.split(' ').map(parseFloat);
          const from = {x:n.x+dx+x,y:n.y+dy+(y||0),w:n.w};
          shifts.set(n.id,from);
          n.el.animate([{translate:(from.x-n.x)+'px '+(from.y-n.y)+'px'},{translate:'0px 0px'}],move);
        }
      }
      if (n.returning && n.edge) sendResult(n);
      if (n.edge && (shifts.has(n.id) || shifts.has(n.parent)) && CSS.supports('d','path("M0 0")')) {
        const before = pathFor(shifts.get(n.parent) || positions.get(n.parent),shifts.get(n.id) || n);
        for (const line of n.edge.children) {
          line.animate([{d:'path("'+before+'")'},{d:'path("'+line.getAttribute('d')+'")'}],move);
        }
      }
      n.arrived = false;
    }
  }

  // Merge the vertical outlines of adjacent subtrees. Only shared columns
  // reserve space, so opening a deep branch need not move all its siblings.
  function outline(node, gaps) {
    const bands = [];
    node.dy = 0;
    for (const child of node.kids) {
      const part = outline(child, gaps);
      for (const [j, band] of part.entries()) {
        if (bands[j]) child.dy = Math.max(child.dy, bands[j].high + gaps[child.level+j] - band.low);
      }
      for (const [j, band] of part.entries()) {
        const low = child.dy + band.low, high = child.dy + band.high;
        bands[j] = {low:bands[j]?.low ?? low, high};
      }
    }
    const mid = (node.kids.at(-1)?.dy || 0) / 2;
    for (const child of node.kids) child.dy -= mid;
    return [{low:-node.h/2, high:node.h/2}, ...bands.map(v => ({low:v.low-mid, high:v.high-mid}))];
  }
  function place() {
    // Reserve the vertical gutter in CSS. A horizontal scrollbar from the old
    // scene must not decide the density or fit of the new one.
    const w = pane.clientWidth, h = pane.offsetHeight;
    if (!w || !h || !positions.size) return;
    const nodes = [...positions.values()];
    const columns = Math.max(...nodes.map(n => n.level)) + 1;
    const compact = w < 1135 || h < 545, phone = w < 600;
    const overview = state.overview;
    scene.classList.toggle('dense',compact);
    scene.classList.toggle('spacious', w > 1470 && h >= 655);
    scene.classList.toggle('solo',columns === 1);
    scene.classList.toggle('schematic',overview);
    const padding = phone ? 13 : w < 1100 ? 18 : Math.min(w*.038, 65);
    const space = phone ? 35 : w < 1100 ? 36 : 48;
    const available = (w-padding*2-space*(columns-1))/columns;
    const min = phone ? 138 : compact ? 153 : 175;
    const max = columns === 1 ? 325 : columns <= 3 ? 243 : w > 1470 ? 215 : 195;
    const width = Math.max(min, Math.min(available,max));
    const between = columns > 1 ? Math.max(space,Math.min(178,(w-2*padding-width*columns)/(columns-1))) : 0;
    const stats = Array.from({length:columns}, () => ({count:0,height:0}));
    for (const n of nodes) {
      n.x = padding + n.level*(width+between);
      n.w = width;
      n.el.style.width = width+'px';
    }
    for (const n of nodes) {
      n.h = n.el.offsetHeight;
      stats[n.level].height += n.h;
      stats[n.level].count++;
    }
    const gaps = stats.map(({count,height},i) => {
      const free = (h-height-(i === 1 || overview ? 44 : 85)) / Math.max(1,count-1);
      return Math.max(overview ? 6 : 13, Math.min(i === 1 ? 43 : 60, free));
    });
    const limits = outline(nodes[0],gaps);
    const families = nodes[0].kids.filter(n => n.kids.length);
    if (families.length === 1) {
      const bands = limits.slice(2), span = (h-34)/2;
      const low = Math.min(...bands.map(v=>v.low)), high = Math.max(...bands.map(v=>v.high));
      if (high-low <= span*2) {
        const offset = Math.min(span-high,Math.max(-span-low,0));
        for (const n of families[0].kids) n.dy += offset;
        for (const band of bands) { band.low += offset; band.high += offset; }
      }
    }
    const minY = Math.min(...limits.map(v=>v.low)), maxY = Math.max(...limits.map(v=>v.high));
    for (const n of nodes) {
      n.y = (n.parent ? positions.get(n.parent).y : 16-minY) + n.dy;
      n.el.style.left = n.x+'px';
      n.el.style.top = (n.y-n.h/2)+'px';
    }
    const sw = columns*width+(columns-1)*between+2*padding, sh = maxY-minY+32;
    scene.style.width = sw+'px';
    scene.style.height = sh+'px';
    geometry = {w,h,sw,sh};
    paint();
    scale();
  }
  function sendResult(n) {
    // The wire is drawn parent to child. Decreasing the dash's distance along
    // that same curve sends the accepted answer in the opposite direction.
    const delay = n.returnAt+90;
    const limited = n.info.tone==='limited' || n.info.tone==='blocked';
    const pulse = svg('path');
    pulse.setAttribute('d',n.edge.firstChild.getAttribute('d'));
    pulse.setAttribute('pathLength','1');
    pulse.setAttribute('class','return-pulse'+(limited?' partial':''));
    n.edge.append(pulse);
    const trip = pulse.animate([{strokeDashoffset:'-1',opacity:0},{opacity:1,offset:.18},
      {opacity:1,offset:.78},{strokeDashoffset:'.13',opacity:0}],
      {duration:520, delay, easing:'ease-in-out', fill:'both'});
    trip.onfinish = trip.oncancel = () => pulse.remove();
    const parent=positions.get(n.parent).el.querySelector('.node');
    parent.animate([{filter:'brightness(1)'},{filter:'brightness(1.075)'},{filter:'brightness(1)'}],
      {duration:340,delay:delay+390});
  }
  function pathFor(parent,n) {
    const start=parent.x+parent.w, dx=(n.x-start)*.55;
    return 'M'+start+' '+parent.y+' C'+(start+dx)+' '+parent.y+' '+(n.x-dx)+' '+n.y+' '+n.x+' '+n.y;
  }
  function paint() {
    const path = parents(selected());
    for (const n of positions.values()) {
      const hot = path.includes(n.id);
      n.el.classList.toggle('trail',hot);
      n.el.classList.toggle('chosen',n.id === current);
      n.el.firstElementChild.setAttribute('aria-pressed',String(n.id === current));
      if (!n.parent) continue;
      if (!n.edge) {
        n.edge=svg('g');
        const line=svg('path');
        line.setAttribute('pathLength','1');
        n.edge.append(line);
        lines.append(n.edge);
        if (n.arrived) {
          line.animate([{strokeDasharray:'1',strokeDashoffset:'1'},{strokeDasharray:'1',strokeDashoffset:'0'}],
            {duration:255,delay:n.delay,fill:'backwards',easing:'ease-out'});
        }
      }
      const d=pathFor(positions.get(n.parent),n);
      for (const curve of n.edge.children) curve.setAttribute('d',d);
      const blocked = n.el.matches('.limited,.blocked');
      n.edge.firstChild.setAttribute('class','wire '+(hot ? 'lit' : blocked ? 'amber' : ''));
    }
    for (const item of $('map-timeline').querySelectorAll('[data-target]'))
      item.setAttribute('aria-pressed',String(item.dataset.target === current && !item.hasAttribute('data-past')));
  }
  function scale() {
    if (!geometry) return;
    const {w,h,sw,sh} = geometry;
    const fit = Math.min(1,w/sw,h/sh);
    const auto = state.mode === 'current' && fit >= .86 ? fit : w/sw;
    const zoom = state.overview ? fit : state.zoom || (w >= 850 && auto >= .86 ? Math.min(1,auto) : 1);
    const width = Math.max(w,sw*zoom);
    board.style.width = width+'px';
    const height = Math.max(pane.clientHeight,sh*zoom);
    const ox = (width-sw*zoom)/2, oy = (height-sh*zoom)/2;
    board.style.height = height+'px';
    Object.assign(geometry,{zoom,ox,oy});
    scene.style.transform = 'translate('+ox+'px,'+oy+'px) scale('+zoom+')';
    zoomControl('reset').textContent = Math.round(zoom*100)+'%';
    zoomControl('fit').setAttribute('aria-pressed',String(state.overview));
    zoomControl('fit').querySelector('span').textContent = state.overview ? '返回' : '全图';
    zoomControl('fit').disabled = !children('root').length;
  }
  function locate(key, center=false) {
    if (!geometry) return;
    const n = positions.get(key);
    if (!n) return;
    const {w,zoom,ox,oy} = geometry;
    const h = pane.clientHeight;
    const x = n.x*zoom + ox, y = n.y*zoom + oy, right = x + n.w*zoom;
    if (center || right > pane.scrollLeft + w || x < pane.scrollLeft)
      pane.scrollLeft = w < 650 && n.parent ? right-w+20 : (x+right-w)/2;
    if (center || y-n.h*zoom/2 < pane.scrollTop || y+n.h*zoom/2 > pane.scrollTop+h)
      pane.scrollTop = y-h/2;
    locator();
  }
  function locator() {
    if (!graph || !geometry) return;
    const node = positions.get(selected());
    if (!node) return;
    const a = node.el.getBoundingClientRect(), p = pane.getBoundingClientRect();
    $('locate-node').hidden = a.left >= p.left-2 && a.right <= p.right+2 && a.top >= p.top-2 && a.bottom <= p.bottom+2;
  }
  function remember() {
    if (!graph) return;
    state.left = pane.scrollLeft;
    state.top = pane.scrollTop;
    state.detail = $('detail').scrollTop;
    state.expanded = [...expanded];
  }
  function sidebar(open, expand = false) {
    const wasOpen = state.side;
    const wasExpanded = run.classList.contains('side-expanded');
    run.classList.toggle('side-expanded',open && expand);
    $('mobile-progress').setAttribute('aria-expanded',String(open && expand));
    state.side = open;
    run.classList.toggle('side-open',open);
    $('open-inspector').setAttribute('aria-expanded',String(open));
    $('inspector').inert = !open;
    if (open && !isReduced() && (wasOpen === false || expand && narrow.matches && !wasExpanded))
      $('inspector').animate([{opacity:0,transform:narrow.matches?'translateY(12px)':'translateX(12px)'},{opacity:1,transform:'none'}],{duration:190,easing:'ease-out'});
    opts.onSave();
  }
  function choose(key,user) {
    current = key;
    if (user) {
      if (state.overview && geometry?.zoom < .65) state.overview = false;
      if (!positions.has(key) || scene.classList.contains('schematic') !== state.overview) {
        openPath(key);
        state.mode = 'manual';
        build(true);
      }
      sidebar(true,true);
      place();
      locate(key);
    }
    paint();
  }
  function toggle(key) {
    const y = positions.get(key).el.getBoundingClientRect().top;
    if (state.overview) expanded = new Set(graph.views.keys());
    state.overview = false;
    state.mode = 'manual';
    const wasOpen = expanded.has(key);
    if (wasOpen) expanded.delete(key);
    else expanded.add(key);
    opts.onReading(current);
    build(true);
    const box = positions.get(key).el;
    pane.scrollTop += box.getBoundingClientRect().top-y;
    if (!wasOpen) {
      const child = positions.get(children(key)[0]);
      const dx = child.el.getBoundingClientRect().right - pane.getBoundingClientRect().right;
      if (dx > -15) pane.scrollLeft += dx+17;
    }
    box.querySelector('.fold').focus({preventScroll:true});
    remember();
    locator();
  }

  // Receipt order comes from the archive, not the order the cards happen to be painted.
  function timeline() {
    const panel = $('map-timeline'), list = el('ol');
    const latest=new Map();
    function step(key,title,body,label) {
      const li = el('li');
      const button = action(null,()=>select(key,true));
      button.dataset.target = key;
      latest.get(key)?.setAttribute('data-past','');
      latest.set(key,button);
      if (label) button.append(el('small',label,'event-label'));
      button.append(el('strong',title));
      const caption=el('span',body);
      caption.dataset.rest=body;
      button.append(caption);
      li.append(button); list.append(li);
    }
    const phase = opts.phase || opts.emptyText;
    $('mobile-progress').textContent = '研究进程　'+phase+'　⌃';
    const events=opts.nodeBoard?.events || [];
    const nodes=new Map([...graph.views].filter(([,data])=>data.entry).map(([key,data])=>[data.entry.id,key]));
    const additions=events.filter(e=>['follow','added'].includes(e.kind) && nodes.has(e.node)).length;
    const initial=[...graph.views.values()].filter(v=>v.entry?.introduced===1).length;
    const count=opts.preview && initial ? initial : graph.questions-additions;
    step('root',count ? (additions?'起初拆解为 ':'已拆解为 ')+count+' 个问题' : '研究问题',opts.question);
    const recorded=new Set();
    for (const event of events) {
      const key=nodes.get(event.node);
      if (!key) continue;
      const data=graph.views.get(key);
      const label={follow:'新增追问',added:'新增判断',read:'已取材',decision:data.children.length?'汇总判断':'形成判断',gap:'证据缺口'}[event.kind];
      const note=event.kind==='read' ? event.sources.join(' · ') :
        event.kind==='decision' ? data.latest[0]?.conclusion : event.text;
      if (!label || !note) continue;
      step(key,data.entry.question,note,'第 '+event.round+' 轮　'+label);
      recorded.add(key);
    }
    for (const [key,data] of graph.views) {
      if (data.type !== 'question' || recorded.has(key)) continue;
      const card = content(data);
      step(key,card.title,card.answer || card.label);
    }
    const status = el('p',phase,'progress-phase');
    status.id = 'map-stage';
    const active = panel.contains(document.activeElement) && document.activeElement.dataset.target;
    panel.replaceChildren(status,list);
    if (active) panel.querySelector('[data-target="'+CSS.escape(active)+'"]')?.focus({preventScroll:true});
  }
  function render(next, options, inspect) {
    const initial = !graph || opts.reading !== options.reading;
    const completingPlan = !initial && opts.preview && !options.preview && next.questions;
    const anchor = !initial && (!options.reading.follow || opts.preview && options.preview)
      && (positions.get(selected()) || positions.get('root'));
    const previous = anchor?.el?.getBoundingClientRect();
    graph = next;
    opts = options;
    select = inspect;
    state = opts.reading.map;
    if (initial) {
      board.replaceChildren(scene);
      expanded = new Set(state.expanded || []);
      state.mode ||= 'current';
      state.overview = Boolean(state.overview);
      sidebar(state.side !== false,Boolean(state.showDetail));
    }
    const candidates = opts.analysisNode ? [...graph.views].filter(([,d]) => d.entry?.id === opts.analysisNode) : [];
    const batch = new Set(opts.nodeBoard?.analysisNodes);
    focus = [...graph.views].find(([,d]) => d.pending || batch.has(d.entry?.id))?.[0]
      || (candidates.length === 1 && candidates[0][0])
      || [...graph.views].find(([,d]) => d.type === 'question' && d.latest.some(v => v.status === 'OPEN'))?.[0]
      || [...graph.views].find(([,d]) => d.status?.[0] === 'blocked')?.[0]
      || 'root';
    const following = opts.reading.follow;
    current = !following && graph.views.has(opts.reading.selected) ? opts.reading.selected : focus;
    if (completingPlan && state.mode === 'current') expanded = new Set(graph.views.keys());
    else if (initial || following || state.mode === 'all' || options.preview && state.mode === 'current') exposure();
    const jump = opts.reading.jump;
    const target = jump && [...graph.views].find(([,d]) => d.itemId === jump.itemId && d.entry?.id === jump.nodeId
      && (d.company ? d.company === jump.companyId : !d.item?.company_ids?.length || d.item.company_ids.includes(jump.companyId)));
    if (target) {
      current = target[0];
      openPath(current);
      opts.reading.selected = current;
      opts.reading.jump = null;
      state.mode = 'manual';
      state.overview = false;
      state.detail = 0;
      state.showDetail = true;
      state.figure = null;
      sidebar(true,true);
    }
    $('live-phase').textContent = opts.phase || opts.emptyText;
    $('run-board').classList.toggle('is-blocked',$('board-phase').dataset.tone === 'blocked');
    $('tree-count').textContent = children('root').length ? children('root').length+' 个分支 · '+graph.questions+' 个问题' : '原始问题';
    timeline();
    build(options.animate);
    if (initial && state.left != null && !following && !opts.reading.fromReport) {
      pane.scrollLeft = state.left;
      pane.scrollTop = state.top;
    } else if (previous && positions.has(anchor.id)) {
      const now = positions.get(anchor.id).el.getBoundingClientRect();
      pane.scrollBy({left:now.left-previous.left,top:now.top-previous.top,behavior:'instant'});
    } else locate(selected(),true);
    if (initial) requestAnimationFrame(() => {
      if (opts === options) $('detail').scrollTop = state.detail || 0;
    });
    opts.reading.fromReport = false;
    return current;
  }
  function clear() {
    if (!graph) return;
    run.classList.remove('side-open','side-expanded');
    $('inspector').inert = false;
    $('open-inspector').setAttribute('aria-expanded','false');
    $('map-timeline').replaceChildren();
    board.style.removeProperty('width');
    board.style.removeProperty('height');
    scene.replaceChildren(lines);
    lines.replaceChildren();
    nextBirth=0;
    positions.clear();
    geometry = graph = state = opts = select = null;
  }
  function zoom(factor, x, y) {
    const {ox,oy,w,h,zoom:before} = geometry;
    const mx = x ?? w/2, my = y ?? h/2;
    const cx = (pane.scrollLeft+mx-ox)/before, cy = (pane.scrollTop+my-oy)/before;
    opts.onReading(current);
    if (state.overview) {
      state.overview = false;
      openPath(current);
      build(false);
    }
    state.zoom = factor === 0 ? 1 : Math.min(1.8,Math.max(.35,before*factor));
    scale();
    if (factor === 0) locate(selected(),true);
    else {
      pane.scrollLeft = cx*state.zoom+geometry.ox-mx;
      pane.scrollTop = cy*state.zoom+geometry.oy-my;
    }
  }
  zoomBar.onclick = event => {
    const control = event.target.closest('[data-zoom]')?.dataset.zoom;
    if (!graph || !control) return;
    if (control !== 'fit') return zoom({less:1/1.12,more:1.12,reset:0}[control]);
    opts.onReading(current);
    state.overview = !state.overview;
    if (!state.overview && current !== 'root') openPath(current);
    build(false);
    locate(selected(),true);
  };
  modes.onclick = event => {
    const mode = event.target.closest('[data-mode]')?.dataset.mode;
    if (!graph || !mode) return;
    state.mode = mode;
    state.overview = false;
    state.zoom = null;
    opts.onReading(mode === 'current' ? focus : current);
    if (mode === 'current') select(focus);
    exposure();
    build(true);
    locate(selected(),true);
  };
  $('locate-node').onclick = () => locate(selected(),true);
  $('open-inspector').onclick = () => {
    if (!graph) return;
    if (state.side && (!narrow.matches || run.classList.contains('side-expanded'))) sidebar(false);
    else {
      state.showDetail = false;
      sidebar(true,true);
      select(current);
      $('detail').scrollTop = state.listTop || 0;
    }
  };
  $('mobile-progress').onclick = () => $('open-inspector').click();
  $('close-inspector').onclick = () => {
    sidebar(false);
    $('open-inspector').focus({preventScroll:true});
  };
  document.addEventListener('keydown', e => {
    if (!graph || e.key !== 'Escape' || document.querySelector('dialog[open]')) return;
    if ($('task-toggle').getAttribute('aria-expanded') === 'true') $('task-toggle').click();
    else if (state.side) $('close-inspector').click();
  });
  pane.addEventListener('wheel',e => {
    if (!graph || (!e.ctrlKey && !e.metaKey)) return;
    e.preventDefault();
    const bounds = pane.getBoundingClientRect();
    zoom(e.deltaY > 0 ? 1/1.12 : 1.12,e.clientX-bounds.left,e.clientY-bounds.top);
  }, {passive:false});
  pane.addEventListener('pointerdown',e => {
    if (!graph || e.target.closest('button') || e.button !== 0) return;
    opts.onReading(current);
    if (e.pointerType === 'touch') return;
    dragging = {x:e.clientX,y:e.clientY,left:pane.scrollLeft,top:pane.scrollTop};
    pane.setPointerCapture(e.pointerId);
    pane.classList.add('moving');
  });
  pane.addEventListener('pointermove',e => {
    if (!dragging || !graph) return;
    pane.scrollLeft = dragging.left+dragging.x-e.clientX;
    pane.scrollTop = dragging.top+dragging.y-e.clientY;
  });
  pane.addEventListener('lostpointercapture',() => { dragging = null; pane.classList.remove('moving'); });
  pane.addEventListener('scroll', locator, {passive:true});
  new ResizeObserver(() => {
    if (!graph || !pane.clientWidth || !pane.offsetHeight) return;
    if (geometry?.w === pane.clientWidth && geometry.h === pane.offsetHeight) return;
    place();
    locate(selected());
  }).observe(pane, {box:'border-box'});
  window.ResearchMap = {clear,render,choose,remember,syncActivity};
})();
