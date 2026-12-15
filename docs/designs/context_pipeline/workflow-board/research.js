(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const {el, render, isReduced} = window.ResearchTree;
  const request = workbenchRequester();
  document.body.classList.add('map-view');
  const entry = new URL(location.href);
  if (entry.searchParams.has('view') || entry.searchParams.has('history')) {
    const clean = new URL(entry);
    clean.searchParams.delete('view');
    clean.searchParams.delete('history');
    history.replaceState(null,'',clean.pathname + clean.search);
  }
  const picker = $('archive-picker');
  const form = $('create-task');
  const action = $('task-action');
  const statusNames = {
    SUBSCRIPTION_INITIALIZATION_REQUIRED:'订阅任务初始化待恢复', CREATED:'任务已创建', PARENT_TEMPLATE_REVIEW_REQUIRED:'待确认问项模板', EVIDENCE_REQUIREMENTS_REQUIRED:'待登记证据要求',
    PLANNING_MATERIAL_MAPPING_REQUIRED:'必需证据缺少来源', PLANNING_LEAF_REVIEW_REQUIRED:'子问题需复核',
    REQUIRED_PUBLIC_FILING_UNAVAILABLE:'必需资料未取得', PRE_INPUT:'待补充范围', POST_INPUT:'待确认规划', WAITING_INPUT:'等待流程输入', INVALID:'规划校验失败',
    REJECTED:'规划未通过', REPLAN_REQUIRED:'需要重新规划', RESOURCE_STOPPED:'资源限制已停止',
    CANCELLED:'已取消', USER_CANCELLED:'已取消', PARTIAL_PUBLISHED:'有限发布', PUBLISHED:'已发布',
    UNKNOWN:'发送结果待核对', MODEL_OUTPUT_INVALID:'校验未通过，任务已停止',
    NODE_COMPANY_COMMIT_REQUIRED:'公司汇总未通过，等待处理', CONTEXT_INSUFFICIENT:'本次材料超出可处理范围',
    RESEARCH_PENDING:'研究尚未完成', NODE_GAP_UNRESOLVED:'节点仍缺依据', AUTHOR_HANDOFF_INCOMPLETE:'写作材料未齐',
    REQUIRES_NEW_SNAPSHOT:'需要更新资料版本',
    UNKNOWN_USAGE:'使用量未知，任务已停止', API_REFERENCE_THRESHOLD_REACHED:'达到参考费用停止线'
  };
  let config, active = '', revision = '', reading, busy = false, refreshTimer, openNumber = 0;
  const publishedStatus = new Set(['PUBLISHED','PARTIAL_PUBLISHED']);
  const canRead = e => publishedStatus.has(e.state.status) || e.sourceOnlyReport ||
    ['SOURCES_ONLY','NO_MATERIAL'].includes(e.resultKind);
  const stoppedStatus = new Set(['UNKNOWN','MODEL_OUTPUT_INVALID','NODE_COMPANY_COMMIT_REQUIRED','CONTEXT_INSUFFICIENT',
    'UNKNOWN_USAGE','API_REFERENCE_THRESHOLD_REACHED','RESOURCE_STOPPED','CANCELLED','USER_CANCELLED','INVALID','REJECTED',
    'RESEARCH_PENDING','NODE_GAP_UNRESOLVED','AUTHOR_HANDOFF_INCOMPLETE','REQUIRES_NEW_SNAPSHOT',
    'PLANNING_MATERIAL_MAPPING_REQUIRED','PLANNING_LEAF_REVIEW_REQUIRED','REQUIRED_PUBLIC_FILING_UNAVAILABLE']);
  const pollable = new Set(['SUBSCRIPTION_INITIALIZATION_REQUIRED','CREATED','AWAITING_RESPONSE',
    'PARENT_TEMPLATE_REVIEW_REQUIRED','EVIDENCE_REQUIREMENTS_REQUIRED','PRE_INPUT','POST_INPUT','WAITING_INPUT']);
  let currentEnvelope, feedback, treeOptions, archiveRevision, reportRevision, refreshing;
  let disconnected = false, failures = 0, continuous;
  const storagePrefix = 'finresearch-board-reading/';
  const readState = id => {
    let saved = {};
    try { saved = JSON.parse(sessionStorage.getItem(storagePrefix + id)) || {}; } catch {}
    const url = new URL(location.href);
    const params = url.searchParams;
    let jump;
    if (id === params.get('run') && params.has('node') && params.has('item')) {
      jump = {itemId:params.get('item'), nodeId:params.get('node'), companyId:params.get('company')};
      for (const key of ['node','item','company']) params.delete(key);
      history.replaceState(null, '', url.pathname + url.search);
    }
    return {jump, fromReport:Boolean(jump), seen:new Set(), seenRecords:new Set(), open:new Map(saved.open), details:new Map(saved.details),
      selected:saved.selected || null, follow:!jump && saved.follow !== false, interaction:0, scroll:saved.scroll || [0, 0, 0],
      map:saved.map || {}};
  };
  let rememberTimer;
  function rememberReading() {
    if (!active || !reading || $('run-board').hidden) return;
    window.ResearchMap.remember();
    try {
      sessionStorage.setItem(storagePrefix + active, JSON.stringify({
        open:[...reading.open], details:[...reading.details], selected:reading.selected, follow:reading.follow, scroll:reading.scroll, map:reading.map
      }));
    } catch {}
  }
  function queueReading() {
    clearTimeout(rememberTimer);
    rememberTimer = setTimeout(rememberReading, 90);
  }
  function notice(text = '', error = false) {
    $('notice').textContent = text;
    $('notice').classList.toggle('error', error);
  }
  function problem(error) {
    if (error.code === 'UNSUPPORTED_SERIES_SOURCE' || error.code === 'SERIES_NOT_AVAILABLE_AT_CUTOFF') {
      notice('该样例仅支持本地固定序列，所选来源或截止日暂无可用数据。', true);
      return;
    }
    if (error.code==='INVALID_RESEARCH_MATERIAL' || error.code==='UNSUPPORTED_RESEARCH_SCOPE' && currentEnvelope?.choice?.type) {
      notice(error.code==='INVALID_RESEARCH_MATERIAL' ? '请检查文件大小、格式与日期后重试。' : '请补充明确的利率品种、市场或时间，例如中国5年期国债、未来两周。',true);
      return;
    }
    if (error.code === 'NO_LOCAL_FILING') {
      notice('所选范围没有可用的本地年报。请更换公司或切换到公开来源。未发送模型请求。', true);
      return;
    }
    const reason = error.code ? '（' + error.code + '）' : '';
    const detail = error.name === 'TypeError' ? '无法连接本机研究服务，请检查启动器后再读取。' : error.message;
    notice(detail + reason, true);
    $('retry').hidden = false;
  }
  async function get(path, options) { return (await request(path, options)).json(); }
  async function post(path, data) {
    return (await request(path, {method:'POST', headers:{'Content-Type':'application/json'}, body:JSON.stringify(data)})).json();
  }
  function changeUrl(id) {
    const url = new URL(location.href);
    if (id) url.searchParams.set('run', id);
    else url.searchParams.delete('run');
    history.replaceState(null, '', url.pathname + url.search);
  }
  function syncTask(open = $('task-toggle').getAttribute('aria-expanded') === 'true') {
    const toggle = $('task-toggle');
    toggle.setAttribute('aria-expanded', String(open));
    toggle.textContent = open ? '收起待办' : continuous ? '推进详情' :
      $('board-phase').dataset.tone === 'blocked' ? '查看停点' : '处理待办';
    $('pause-run').hidden = !continuous || open;
  }
  function setBusy(value) {
    syncTask();
    busy = value;
    picker.disabled = value || !config;
    $('new-task').disabled = value || !config;
    $('create-button').disabled = value || !window.ResearchStart || !config?.candidateSubscription?.fastTerms;
    question.readOnly = value;
    localOnly.disabled = value;
    for (const input of $('materials-panel').querySelectorAll('input,button')) input.disabled=value;
    form.setAttribute('aria-busy', String(value));
    for (const node of action.querySelectorAll('button')) node.disabled = value && node.id !== 'stop-continuous';
    $('run-board').setAttribute('aria-busy', String(value));
  }
  const runs = new Map();
  function addRun(id, title, question, created) {
    if (!id || !title || id === 'test-public-demo') return;
    const previous = runs.get(id);
    runs.set(id,{id,title,question:question || previous?.question,
      created:created ?? previous?.created ?? Date.now()/1000});
  }
  function showHistory(all = false) {
    const dialog = $('history-dialog'), list = $('history-items');
    const ordered = [...runs.values()].sort((a,b)=>b.created-a.created || a.id.localeCompare(b.id));
    $('history-title').textContent = all ? '全部归档' : '最近研究';
    $('history-all').hidden = all || ordered.length <= 6;
    list.replaceChildren();
    if (!ordered.length) list.append(el('p','完成第一次提问后，可以从这里继续阅读。','hint'));
    const seen = new Map();
    for (const row of all ? ordered : ordered.slice(0,6)) {
      const item = el('button',null,'history-entry');
      item.type = 'button';
      const date = row.created ? new Date(row.created*1000).toLocaleString('zh-CN',{
        year:'numeric',month:'2-digit',day:'2-digit',hour:'2-digit',minute:'2-digit',hour12:false}) : '';
      const key = row.title+' '+date, count = (seen.get(key) || 0) + 1;
      seen.set(key,count);
      item.title = row.question || row.title;
      item.dataset.run = row.id;
      if (row.id === active) item.setAttribute('aria-current','true');
      item.append(el('span',row.title),el('time',date+(count>1 ? ' · '+count : '')));
      item.onclick = () => {
        dialog.close();
        if (row.id !== active) openRun(row.id);
      };
      list.append(item);
    }
    if (!dialog.open) dialog.showModal();
    else list.querySelector('button')?.focus({preventScroll:true});
    list.scrollTop = 0;
  }
  picker.onclick = () => showHistory();
  $('history-all').onclick = () => showHistory(true);
  $('history-dialog').onclick = e => {
    const box = e.currentTarget.getBoundingClientRect();
    if (e.clientX < box.left || e.clientX > box.right || e.clientY < box.top || e.clientY > box.bottom)
      e.currentTarget.close();
  };
  const question = $('question-text');
  const localOnly = $('local-only');
  const settlePaper = setupPaper();
  function setupPaper() {
    const canvas = $('paper-dots');
    const ctx = canvas?.getContext('2d');
    if (!ctx || !window.ResizeObserver) return () => {};
    const motion = matchMedia('(any-hover: hover) and (prefers-reduced-motion: no-preference)');
    const pitch = parseFloat(getComputedStyle(canvas).getPropertyValue('--pitch')) || 27;
    const radius = 140; // CSS pixels, independent of grid density
    const moving = new Map();
    let bounds, pointer, frame, last, changed, dimTimer;

    function dot(x, y, light = 0) {
      ctx.globalAlpha = .075 + .62 * light;
      ctx.beginPath();
      ctx.arc(x, y, .95 + .85 * light, 0, Math.PI * 2);
      ctx.fill();
    }
    function resize() {
      cancelAnimationFrame(frame);
      clearTimeout(dimTimer);
      frame = pointer = null;
      moving.clear();
      bounds = canvas.getBoundingClientRect();
      const scale = motion.matches ? Math.min(devicePixelRatio, 2) : 0;
      canvas.width = Math.round(bounds.width * scale);
      canvas.height = Math.round(bounds.height * scale);
      if (!canvas.width || !canvas.height) return;
      ctx.scale(scale, scale);
      ctx.fillStyle = '#3272c9';
      for (let y = pitch / 2; y < bounds.height; y += pitch) {
        for (let x = pitch / 2; x < bounds.width; x += pitch) dot(x, y);
      }
    }
    // Keep only dots in reach or on their way back. Each stays inside its own cell.
    function updateTargets() {
      for (const p of moving.values()) p.tx = p.ty = p.targetLight = 0;
      if (!pointer) return;
      const start = pos => (Math.ceil((pos-radius)/pitch-.5)+.5)*pitch;
      const left = start(pointer.x);
      const top = start(pointer.y);
      for (let y = Math.max(pitch / 2, top); y < bounds.height && y < pointer.y + radius; y += pitch) {
        for (let x = Math.max(pitch / 2, left); x < bounds.width && x < pointer.x + radius; x += pitch) {
          const dx = pointer.x - x, dy = pointer.y - y;
          const distance = Math.hypot(dx, dy);
          if (distance >= radius) continue;
          const key = y * bounds.width + x;
          const p = moving.get(key) || {x, y, dx:0, dy:0, vx:0, vy:0, light:0};
          const influence = (1 - distance / radius) ** 2;
          // Taper the pull near the cursor so neighbouring dots never collapse onto it.
          const pull = 7.8 * influence / Math.max(12, distance);
          p.tx = dx * pull;
          p.ty = dy * pull;
          p.targetLight = pointer.lit ? influence : 0;
          moving.set(key, p);
        }
      }
    }
    function tick(now) {
      const dt = last == null ? 1 / 60 : Math.min(1 / 30, (now - last) / 1000);
      last = now;
      if (changed) updateTargets();
      changed = false;
      let animating = false;
      for (const [key, p] of moving) {
        const pulled = p.tx !== 0 || p.ty !== 0 || p.targetLight > 0;
        const spring = pulled ? 1000 : 430;
        const damping = Math.exp(-(pulled ? 32 : 23) * dt);
        p.vx = (p.vx + spring * (p.tx - p.dx) * dt) * damping;
        p.vy = (p.vy + spring * (p.ty - p.dy) * dt) * damping;
        p.dx += p.vx * dt;
        p.dy += p.vy * dt;
        const rate = p.targetLight > p.light ? 22 : 6;
        p.light += (p.targetLight - p.light) * (1 - Math.exp(-rate * dt));
        if (Math.abs(p.targetLight - p.light) < .003 &&
            Math.hypot(p.dx - p.tx, p.dy - p.ty) < .025 && Math.hypot(p.vx, p.vy) < .5) {
          p.dx = p.tx; p.dy = p.ty; p.vx = p.vy = 0;
          p.light = p.targetLight;
          if (!pulled) moving.delete(key);
        } else animating = true;
        ctx.clearRect(p.x - pitch / 2, p.y - pitch / 2, pitch, pitch);
        dot(p.x + p.dx, p.y + p.dy, p.light);
      }
      frame = animating ? requestAnimationFrame(tick) : null;
    }
    function target(next) {
      // Fade the light after a pause without releasing the attraction.
      clearTimeout(dimTimer);
      if (next?.lit) dimTimer = setTimeout(() => target({...next, lit:false}), 900);
      pointer = next;
      changed = true;
      if (frame == null) {
        last = null;
        frame = requestAnimationFrame(tick);
      }
    }
    function release() {
      if (pointer) target(null);
    }
    new ResizeObserver(resize).observe(canvas);
    motion.addEventListener('change', resize);
    document.addEventListener('pointermove', event => {
      if (!canvas.width || $('compose').hidden) return;
      if (event.pointerType === 'touch' || question.value ||
          event.target.closest('.mast, #create-task, .question-lead > *, #change-prompts')) return release();
      target({x:event.clientX - bounds.left, y:event.clientY - bounds.top, lit:true});
    }, {passive:true});
    document.documentElement.addEventListener('pointerleave', release);
    window.addEventListener('blur', release);
    return release;
  }

  const prompts = [
    [
      ['盈利质量', '比亚迪 2024 年归母净利润增长了吗，经营现金流有没有跟上？'],
      ['业务拆解', '盛美上海靠哪些产品赚钱？2024 年哪类产品的收入增长最快？'],
      ['同行对比', '拓荆科技和北方华创，谁的营收增长更快？']
    ],
    [
      ['股价变化', '盛美上海 2024 年 12 月 2 日至 2024 年 12 月 31 日的股价表现如何？'],
      ['利润变化', '盛美上海的收入和净利润，哪一项增长得更快？'],
      ['公司研究', '拓荆科技主要做什么？它的核心产品用在哪些环节？']
    ]
  ];
  let promptIndex = 0;
  function displayPrompts() {
    const rows = prompts[promptIndex].map(([group, text]) => {
      const row = el('button');
      row.type = 'button';
      row.append(el('span', group, 'prompt-angle'), el('span', text, 'prompt-text'));
      const arrow = el('span', '↖', 'insert-arrow');
      arrow.setAttribute('aria-hidden', 'true');
      row.append(arrow);
      row.onclick = () => {
        if (busy) return;
        question.value = text;
        question.focus({preventScroll:true});
        question.setSelectionRange(text.length, text.length);
        updateScope();
      };
      return row;
    });
    $('question-prompts').replaceChildren(...rows);
  }
  function updateScope() {
    if (question.value) settlePaper();
    if (!config) return;
    if (!window.ResearchStart) {
      $('question-notice').textContent = '当前窗口连接的是旧版服务，请从新版工作台打开研究页。';
      return;
    }
    const {companies, error} = window.ResearchStart.discover(config, question.value, localOnly.checked);
    const library = localOnly.checked ? config.companies.filter(c => !c.publicOnly && c.localYears.length) : config.companies;
    const names = companies.length ? companies.map(c => c.name).join('、') : library.length + ' 家公司';
    $('library-label').textContent = localOnly.checked ? '仅本地' : '资料库';
    $('coverage').textContent = question.value.trim() && error && !companies.length ?
      '暂未匹配公司' : names + ' · ' + config.years.join('–');
    if (config.discovery) {
      $('coverage').textContent = localOnly.checked ? '仅查本地资料' : '自动识别研究对象和时间';
      if ($('study-files').files.length) $('library-label').textContent += ' · '+$('study-files').files.length+' 份文件';
    }
    $('coverage').title = $('coverage').textContent;
    $('question-notice').textContent = config.candidateSubscription?.fastTerms ? '' :
      config.candidateSubscription ? '当前订阅目录中没有 GPT-6.1 Terra Fast，请更新本机模型目录。' :
      '本机尚未启用 ChatGPT 订阅。请用订阅启动命令打开研究页。';
  }
  function setupLibrary() {
    $('materials-panel').hidden=config.discovery?.version!==3;
    const library = new Map(config.companies.map(c => [c.id, c]));
    for (const c of config.cachedFilings || []) {
      const known = library.get(c.id) || c;
      const localYears = [...new Set([...(known.localYears || []), ...c.localYears])].sort();
      library.set(c.id, {...known, localYears});
    }
    $('library-list').replaceChildren(...Array.from(library.values(), company => {
      const entry = el('li');
      entry.append(el('span', company.name), el('span', company.id + (company.localYears?.length ? ' · 本地 ' + company.localYears.join('、') : ' · 公开')));
      return entry;
    }));
    $('library-note').textContent = config.years.join('–') + ' 财年，资料截至 ' + config.asOf +
      '。优先查本地年报，缺项再查已登记的公开来源。每题最多研究三家公司。';
    if (config.discovery) {
      const sources=config.discovery.publicSources || [];
      $('library-note').textContent = '已登记年报以外，还可查 A 股公司、财报指标和行情。' +
        (sources.includes('cninfo') ? '可检索巨潮年报、公告和公司官网。' : '') +
        (sources.includes('nbs') ? '历史宏观数据可查国家统计局。' : '') +
        (sources.includes('tavily') ? '通用网页检索使用 Tavily。' : '通用网页搜索未启用。') + '仅用本地时不联网取材。';
    }
    const t = config.candidateSubscription?.fastTerms;
    $('grant-hint').textContent = t ? '使用 GPT-6.1 Terra 请求 Fast，实际速度以回执为准。每题最多 ' +
      t.maximumCalls + ' 次调用，最长 ' + t.totalSeconds / 60 +
      ' 分钟。仅用订阅额度，失败不自动重发。问题与相关资料片段会发给模型。' : '订阅暂不可用。';
  }
  function closeDetails(except) {
    for (const panel of form.querySelectorAll('details[open]')) {
      if (panel !== except) panel.open = false;
    }
  }
  document.addEventListener('click', e => closeDetails(e.target.closest('.ask-details')));
  form.addEventListener('keydown', e => {
    const panel = e.target.closest('details[open]');
    if (panel && e.key === 'Escape') {
      panel.open = false;
      panel.querySelector('summary').focus();
    }
  });
  $('change-prompts').onclick = () => {
    promptIndex = (promptIndex + 1) % prompts.length;
    displayPrompts();
  };
  question.oninput = updateScope;
  localOnly.onchange = updateScope;
  function selectMaterials() {
    const files=Array.from($('study-files').files);
    $('file-grant').hidden=!files.length;
    $('share-files').checked=false;
    $('material-dates').replaceChildren(...files.map(file=>{
      const label=el('label',file.name);
      const date=el('input');
      date.type='date';
      date.setAttribute('aria-label',file.name+' 发布日期');
      date.value=file.name.match(/20\d\d-\d\d-\d\d/)?.[0] || '';
      label.append(date);
      return label;
    }));
    updateScope();
  }
  $('study-files').onchange=selectMaterials;
  $('clear-files').onclick=()=>{ $('study-files').value=''; selectMaterials(); };
  function tierLabel(bound) {
    if (['priority','fast'].includes(bound.lastResponseTier)) return '最近一次回执确认使用 Fast';
    if (['standard','default'].includes(bound.lastResponseTier)) return '最近一次回执为标准速度';
    return bound.calls ? '回执未确认速度档位' : '已选择 Fast，等待回执';
  }
  function subscriptionTerms(t) {
    return [t.executionMode === 'SUBSCRIPTION_FIXTURE' ? '本地订阅替身' : 'ChatGPT 订阅，仅限已确认的计划额度',
      t.model + ' / ' + t.reasoningEffort + (t.serviceTier ? ' · 尝试 Fast，可能消耗更多额度。若服务端按标准档执行，白板会显示实际档位' : ''),
      '最多 ' + t.maximumCalls + ' 次，写作预留 ' + t.writerReserved + ' 次',
      '单次最多 ' + t.singleCallSeconds / 60 + ' 分钟，整题 ' + t.totalSeconds / 60 + ' 分钟', '失败不自动重发'].join(' · ');
  }
  function compose(initial = false) {
    continuous = null;
    clearTimeout(refreshTimer);
    rememberReading();
    resetReads();
    active = ''; revision = ''; currentEnvelope = null;
    changeUrl('');
    if (initial !== true) closeDetails();
    updateScope();
    $('compose').hidden = false; $('run-board').hidden = true;
    $('retry').hidden = true; notice();
    if (!form.querySelector('details[open]') && matchMedia('(pointer: fine)').matches) question.focus({preventScroll:true});
  }
  function nextGate(s) {
    const role = s.pending?.identity?.role;
    if (s.status === 'AWAITING_RESPONSE' && role === 'PLANNER') return '等待规划回包';
    if (s.status === 'AWAITING_RESPONSE' && role === 'ANALYSIS') return s.pending?.messages ? '待分析回包' : '证据已交付，待分析';
    if (s.status === 'AWAITING_RESPONSE' && role === 'WRITER') return '待写作回包';
    return statusNames[s.status] || s.status || '等待下一步';
  }
  function jsonDetails(parent, title, data) {
    const details = el('details');
    details.append(el('summary', title));
    details.ontoggle = () => {
      if (details.open && !details.querySelector('pre')) details.append(el('pre', JSON.stringify(data, null, 2)));
    };
    parent.append(details);
  }
  function button(label, fn, id) {
    const b = el('button', label, 'primary');
    b.type = 'button';
    if (id) b.id = id;
    b.onclick = fn;
    return b;
  }
  function subscriptionTarget(envelope) {
    if (envelope?.previewRequest) return;
    const bound = envelope?.subscription;
    const state = envelope?.state;
    const pending = state?.pending;
    if (bound?.enabled && bound.terms.confirmed && !bound.stop && !bound.recovery && bound.canReview) {
      return 'review/' + envelope.revision;
    }
    if (bound?.enabled && bound.terms.confirmed && !bound.stop && !bound.recovery &&
        state.status === 'AWAITING_RESPONSE' && ['PLANNER','ANALYSIS','WRITER'].includes(pending?.identity?.role)) {
      return pending.request_id;
    }
  }
  function stopContinuous() {
    if (!continuous) return;
    continuous = null;
    if (subscriptionTarget(currentEnvelope)) actions(currentEnvelope);
    else {
      $('stop-continuous')?.remove();
      $('continuous-note')?.remove();
    }
    setBusy(busy);
  }
  function continueSubscription(envelope) {
    if (busy || !continuous || continuous.run !== active || envelope.id !== active) return;
    const target = subscriptionTarget(envelope);
    if (!target) return;
    if (continuous.sent.has(target)) {
      stopContinuous();
      notice('当前待办未改变。连续推进已暂停，请核对回执。', true);
      return;
    }
    continuous.sent.add(target);
    if (envelope.subscription.canReview) apply('protocol-review', {expectedRevision:envelope.revision});
    else apply('subscription-step', {request_id:target});
  }
  let liveWork = null;
  function syncActivity() {
    window.ResearchMap.syncActivity(liveWork);
    const activeStep = $('run-board').dataset.activity;
    const phase = activeStep || $('board-phase').textContent;
    $('live-phase').textContent = activeStep ? phase + '…' : phase;
    const stage = $('map-stage');
    if (stage) stage.textContent = phase;
    $('mobile-progress').textContent = '研究进程　'+phase+'　⌃';
  }
  let preview;
  function endPreview() {
    preview?.abort();
    preview = null;
    $('run-board').removeAttribute('data-previewing');
  }
  async function watchPlan(run, id, posting=false) {
    endPreview();
    const controller = preview = new AbortController();
    const {signal} = controller;
    const current = () => !signal.aborted && run === active && currentEnvelope?.state.pending?.request_id === id;
    const path = '/api/research/' + encodeURIComponent(run) + '/preview/' + encodeURIComponent(id);
    let version = 0, draft = '';
    const role = currentEnvelope.state.pending.identity.role;
    try {
      while (current()) {
        // Subscribe only to the read-only stream. The action may still be taking the task lock.
        const response = await request(path, {signal});
        if (response.status === 204) {
          if (!posting) break;
          await new Promise(resolve => setTimeout(resolve, 300));
          continue;
        }
        if (!current()) return;
        liveWork = {role};
        if (!posting) $('run-board').dataset.activity = role==='PLANNER' ? '正在规划' : '正在分析';
        $('run-board').setAttribute('data-previewing','');
        syncActivity();
        const stream = response.body.pipeThrough(new TextDecoderStream()).getReader();
        let buffer = '';
        while (current()) {
          const {done, value} = await stream.read();
          if (done || !current()) break;
          const frames = (buffer + value).split('\n\n');
          buffer = frames.pop();
          for (const frame of frames) {
            const payload = frame.split('\n').find(line => line.startsWith('data: '));
            if (!payload) continue;
            const update = JSON.parse(payload.slice(6));
            if (update.requestId !== id || update.finished) return;
            if (update.seq <= version || !treeOptions) continue;
            version = update.seq;
            liveWork = {role, stages:update.activity};
            const step = Object.values(update.activity || {}).find(s=>['collect','verify','calculate'].includes(s));
            const phase = {collect:'正在收集数据',verify:'正在核对结论',calculate:'正在计算'}[step];
            if (phase || Object.keys(update.activity || {}).length) $('run-board').dataset.activity = phase || '正在核对资料';
            const shape = update.proposal.answer_items.length && JSON.stringify(update.proposal);
            if (!shape || draft === shape) {
              syncActivity();
              continue;
            }
            draft = shape;
            const plan = role==='ANALYSIS' ? window.ResearchTree.extendPlan(treeOptions.plan,update.proposal)
              : {proposal:update.proposal,preview:true};
            showTree(plan, {...treeOptions.options,animate:true,preview:true,
              phase:role==='ANALYSIS' ? '正在补查' : '正在拆解问题 · 规划草稿'});
          }
        }
        if (!posting) break;
        await new Promise(resolve => setTimeout(resolve, 500));
      }
    } catch (error) {
      if (current()) notice('实时预览已断开，正在等待本次任务回执。不会重复发送。');
    } finally {
      if (preview === controller) {
        endPreview();
        if (!posting) {
          liveWork = null;
          delete $('run-board').dataset.activity;
        }
        syncActivity();
        if (!posting && !busy && run === active) refresh();
      }
    }
  }
  async function apply(suffix, body) {
    if (busy || !active) return;
    const run = active;
    ++openNumber;
    refreshing?.abort();
    clearTimeout(refreshTimer);
    setBusy(true);
    const board = $('run-board');
    if ((suffix === 'subscription-step' || suffix === 'protocol-review')) syncTask(false);
    const role = currentEnvelope.state.pending?.identity?.role;
    const sending = suffix === 'subscription-step' && !currentEnvelope.subscription?.recovery;
    const analyzing = role === 'ANALYSIS' && (suffix === 'response' || sending);
    liveWork = {role:suffix==='protocol-review' ? 'COLLECT' : sending || analyzing ? role : 'CHECK'};
    board.dataset.activity = suffix === 'protocol-review' ? '正在按问题树取材并核验来源' : suffix === 'subscription-step' ? stateAction() : analyzing ? '正在核对分析回包' : '正在提交当前操作';
    syncActivity();
    notice();
    let next;
    const watching = sending && (role === 'PLANNER' || role === 'ANALYSIS' && currentEnvelope.mode==='adaptive');
    if (watching) watchPlan(run,body.request_id,true);
    function finishWork() {
      if (watching) endPreview();
      liveWork = null;
      delete board.dataset.activity;
    }
    try {
      const result = await post('/api/research/' + encodeURIComponent(run) + '/' + suffix, body);
      if (active !== run) return;
      finishWork();
      disconnected = false; failures = 0;
      if (continuous && !subscriptionTarget(result) && !['PRE_INPUT','POST_INPUT'].includes(result.state.status)) {
        continuous = null;
      }
      showResearch(result);
      notice();
      next = result;
    } catch (error) {
      if (active === run) {
        stopContinuous();
        finishWork();
        if (watching && treeOptions?.options.preview) showResearch(currentEnvelope, {animate:false});
        problem(error);
      }
    } finally {
      finishWork();
      syncActivity();
      setBusy(false);
      if (next) continueSubscription(next);
      scheduleRead();
    }
  }
  function stateAction() {
    if (currentEnvelope?.subscription?.recovery) return '正在核对本次发送';
    const role = currentEnvelope?.state.pending?.identity?.role;
    return {PLANNER:'正在规划', ANALYSIS:'正在分析', WRITER:'正在撰写'}[role] || '正在处理本次待办';
  }
  function editor(labelText, submitLabel, suffix, makeBody) {
    const label = el('label', labelText);
    label.htmlFor = 'action-input';
    const input = el('textarea');
    input.id = 'action-input'; input.spellcheck = false; input.rows = 4;
    const send = button(submitLabel, () => {
      try {
        if (!input.value.trim()) throw new Error('请填入本步骤需要的 JSON。');
        const value = JSON.parse(input.value);
        apply(suffix, makeBody(value, input.value));
      } catch (error) { notice(error instanceof SyntaxError ? 'JSON 格式有误，请检查后重新提交。' : error.message, true); }
    }, 'submit-action');
    action.append(label, input, send);
  }
  function reviewSummary(step, envelope) {
    const company = id => config.companies.find(row => row.id === id)?.name || id;
    if (step.action === 'review-templates') {
      for (const profile of step.body.profiles) {
        const title = profile.template === 'SINGLE_VALUE' ? '单期单值' : profile.template;
        action.append(el('p', [company(profile.company_id), envelope.years.join(' / ') + ' 财年', title + '模板'].join(' · ')),
          el('p', profile.explanation, 'action-note'));
      }
    } else if (step.action === 'requirements') {
      for (const row of step.body.declarations) {
        action.append(el('p', [company(step.body.company_id), row.item_id, row.assertion_ceiling].filter(Boolean).join(' · ')));
      }
    } else if (step.action === 'response') {
      action.append(el('p', '提交已保存的规划原文，随后可核对问题树并审阅取材条件。','action-note'));
    }
  }
  function clarification(envelope) {
    const planning = envelope.state.planning;
    const context = envelope.replyContext;
    const questions = planning?.questions || planning?.proposal?.clarification_questions || [];
    for (const text of questions) action.append(el('p', typeof text === 'string' ? text : JSON.stringify(text)));
    jsonDetails(action, '查看规划与已确认范围', planning);
    const label = el('label', '补充说明');
    label.htmlFor = 'clarification-answer';
    const input = el('textarea');
    input.id = label.htmlFor; input.rows = 3;
    const send = button(context.confirm_proposal_sha256 ? '确认当前规划并提交说明' : '提交范围澄清', () => {
      if (!input.value.trim()) return notice('请填写本次澄清的内容。', true);
      const reply = {...context, reply_id:'web-' + crypto.randomUUID(), answers:[input.value.trim()]};
      if (envelope.state.status === 'PRE_INPUT') {
        reply.scope = {companies:envelope.companies, fiscal_years:envelope.years, as_of:envelope.asOf};
      }
      apply('reply', {reply});
    }, 'submit-clarification');
    action.append(label, input, send);
  }
  function stopDetail(state) {
    const missing = state.need_ids?.join('、') || state.planning_tree?.source_mapping?.blocked_evidence_ids?.join('、');
    const rejection = state.status === 'REJECTED' ? state.planning?.questions?.join(' · ') : '';
    const reason = rejection || state.reason || state.planning?.reason;
    const fallback = {
      NODE_COMPANY_COMMIT_REQUIRED:'本次公司汇总尚未通过。可在问题树查看已保存的子结论和补查记录。',
      MODEL_OUTPUT_INVALID:'本次回包没有通过校验。已保存的节点仍可阅读。',
      CONTEXT_INSUFFICIENT:'材料或问题规模超过本次处理上限。可缩小研究范围后重试。',
      NODE_GAP_UNRESOLVED:'节点还缺少直接依据，请展开相关分支查看受影响的结论。',
      REQUIRED_PUBLIC_FILING_UNAVAILABLE:'未取得足够的已核验资料。请在对应分支检查缺失年份、取材记录与可用来源。',
      AUTHOR_HANDOFF_INCOMPLETE:'写作材料未齐，已保存的节点仍可查看。',
      UNKNOWN:'本次请求是否已完成尚不确定，未再次发送。请先核对回执。'
    };
    action.append(el('p', [reason || fallback[state.status], missing && '涉及证据 ' + missing].filter(Boolean).join(' · ')
      || '请查看已有问项与执行记录。', 'action-note'));
    for (const message of state.validation?.errors || []) {
      if (typeof message === 'string') action.append(el('p', message, 'hint'));
    }
  }
  function actions(envelope) {
    action.replaceChildren(); action.hidden = false;
    const state = envelope.state;
    const role = state.pending?.identity?.role;
    const bound = envelope.subscription;
    const label = {PLANNER:'问题规划', ANALYSIS:'节点分析', WRITER:'报告写作'}[role];
    action.append(el('h3', bound && label && !bound.stop ? '订阅待办 · ' + label : outcome(envelope)[1]));
    if (envelope.readOnlyReason) {
      action.append(el('p',envelope.readOnlyReason));
      return;
    }
    if (envelope.choice) {
      const choice = envelope.choice;
      action.append(el('p',choice.prompt || '“'+choice.name+'”对应多家公司，你指的是哪一家？'));
      const reply = (code,detail) => {
        continuous={run:active,sent:new Set()};
        apply('reply',{expectedRevision:envelope.revision,code,detail});
      };
      for (const c of choice.options) action.append(button(c.label || c.issuer+' · '+c.code, () => reply(c.code)));
      if (choice.type) {
        const field = el('input');
        field.placeholder = choice.type==='horizon' ? '例如，未来两周' : '例如，中国5年期国债';
        field.maxLength = 80;
        field.setAttribute('aria-label',choice.name);
        const confirm = button('按补充范围继续', () => field.value.trim() ? reply('other',field.value.trim()) : field.focus());
        field.onkeydown = e => { if (e.key==='Enter' && !e.isComposing) confirm.click(); };
        action.append(field,confirm);
      }
      return;
    }
    if (state.status === 'SUBSCRIPTION_INITIALIZATION_REQUIRED') {
      if (envelope.canRecoverInitialization) action.append(button('恢复已登记任务的初始化',
        () => apply('recover-subscription', {expectedRevision:envelope.revision}), 'recover-subscription'));
      else action.append(el('p', '请从原授权模式打开此任务。'));
      return;
    }
    if (bound) {
      const terms = el('details');
      terms.append(el('summary', '本次授权与限额'), el('p', subscriptionTerms(bound.terms)));
      action.append(el('p', '已使用 ' + bound.calls + ' / ' + bound.terms.maximumCalls + ' 次 · 当前写作预留 ' + bound.writerReserved + ' 次'), terms);
      if (bound.terms.serviceTier) {
        action.append(el('p', 'GPT-6.1 Terra · ' + tierLabel(bound), 'hint'));
      }
      if (envelope.previewRequest) {
        action.append(el('p', '正在接收本次规划。可以查看新生成的问题，无需再次提交。', 'action-note'));
        return;
      }
      if (bound.stop && !publishedStatus.has(bound.stop)) {
        const unknown = bound.recovery?.state === 'UNKNOWN' || bound.stop === 'UNKNOWN';
        const detail = unknown ? '连接中断，服务商是否已完成这次请求暂时无法确认。本次已计入额度，系统不会重发。'
          : '订阅已停止 · ' + (statusNames[bound.stop] || bound.stop);
        action.append(el('p', detail, 'status-blocked'));
        if (!unknown) stopDetail(state);
        return;
      }
      if (!bound.enabled && !publishedStatus.has(state.status))
        action.append(el('p', '当前启动模式可查看记录。继续执行需要用本次任务的订阅模式打开。', 'action-note'));
      if (continuous?.run === envelope.id) {
        const stop = el('button', '停止连续推进', 'quiet');
        stop.type = 'button'; stop.id = 'stop-continuous'; stop.onclick = stopContinuous;
        const note = el('p', '连续推进已开启。遇到审阅或澄清时等待你的提交。停止后，已发出的请求仍会保存。', 'action-note');
        note.id = 'continuous-note';
        action.append(stop, note);
      }
      if (bound.canReview && !bound.recovery && bound.enabled) {
        action.append(el('p', '问题树已就绪。按各问项登记证据要求，再取材核验。此步不消耗模型次数。'));
        if (!continuous) action.append(button('继续取材与分析', () => {
          if (busy || disconnected || active !== envelope.id) return;
          continuous = {run:envelope.id, sent:new Set()};
          syncTask(false);
          actions(envelope);
          continueSubscription(envelope);
        }, 'resume-review'));
        return;
      }
      if (bound.canReview === false) {
        action.append(el('p', '已暂停连续推进。以下资料需确认后才能继续。', 'action-note'));
        const tree = state.planning_tree;
        const pending = (tree?.evidence_status || []).filter(b => b.mandatory && b.status === 'AWAITING_C2');
        for (const b of pending) {
          const need = tree.proposal.evidence_needs.find(n => n.id === b.evidence_id);
          action.append(el('p', [b.company_id, need?.purpose || b.evidence_id, b.reason].filter(Boolean).join(' · '), 'hint'));
        }
        if (!pending.length) stopDetail(state);
      }
      const target = bound.recovery?.id || state.pending?.request_id;
      if (target && !bound.stop) {
        jsonDetails(action, bound.recovery ? '核对回执 · ' + bound.recovery.state : '查看待办编号', {request_id:target});
        if (bound.enabled && !continuous) {
          action.append(button(bound.recovery ? '核对本次发送记录' : '执行本次订阅待办',
            () => apply('subscription-step', {request_id:target}), 'subscription-step'));
          if (subscriptionTarget(envelope)) action.append(button('连续推进此任务', () => {
            if (busy || disconnected || document.hidden || active !== envelope.id) return;
            continuous = {run:envelope.id, sent:new Set()};
            syncTask(false);
            actions(envelope);
            continueSubscription(envelope);
          }, 'start-continuous'));
        }
        return;
      }
      if ((!bound.enabled || bound.stop) && !publishedStatus.has(state.status)) return;
    }
    if (state.status === 'AWAITING_RESPONSE' && role === 'ANALYSIS' && !envelope.acceptsResponse) {
      action.append(el('p', '本次取材结果已送入分析请求。点击叶节点的证据编号可核对金额、来源及回执。', 'action-note'));
      return;
    }
    if (publishedStatus.has(state.status)) { action.hidden = true; return; }
    if (envelope.acceptsResponse) {
      if (envelope.analysisNode) action.append(el('p', '本次分析 · ' + envelope.analysisNode, 'action-note'));
      jsonDetails(action, '查看待办编号和模型请求', {request_id:state.pending.request_id,
        identity:state.pending.identity, messages:state.pending.messages});
    }
    if (envelope.responseStored || state.status === 'CREATED') {
      action.append(el('p', envelope.responseStored ? '本次回包已保存，可从原回执继续。' : '从本次委托进入问题规划。', 'action-note'),
        button('继续处理', () => apply('advance', {}), 'advance'));
      return;
    }
    if (envelope.exampleAction) {
      const step = envelope.exampleAction;
      reviewSummary(step, envelope);
      const descriptions = {
        response:['已保存的规划回包','使用已保存规划'],
        'review-templates':['待确认的父模板','确认问项模板'],
        requirements:['本次公司的证据要求','确认证据要求并继续']
      };
      const [title, caption] = descriptions[step.action] || ['待提交内容','确认当前步骤'];
      jsonDetails(action, '查看' + title, step.action === 'response' ? JSON.parse(step.body.raw_text) : step.body);
      action.append(button(caption, () => apply('example-step', {expectedRevision:envelope.revision}), 'example-step'));
      return;
    }
    if (envelope.acceptsResponse) {
      const label = {PLANNER:'规划', ANALYSIS:'分析', WRITER:'写作'}[role];
      editor(label + '模型返回的原始 JSON', '提交' + label + '回包', 'response', (_value, raw) => ({request_id:state.pending.request_id, raw_text:raw}));
    } else if (state.status === 'PARENT_TEMPLATE_REVIEW_REQUIRED') {
      jsonDetails(action, '查看候选规划和待审阅版本', {candidate_spec:state.candidate_spec, candidate_spec_sha256:state.candidate_spec_sha256});
      editor('已审阅的父模板列表（profiles 数组）', '提交模板审阅', 'review-templates', value => {
        if (!Array.isArray(value)) throw new Error('父模板应为 JSON 数组。');
        return {profiles:value, expected_state_sha256:state.expected_state_sha256};
      });
    } else if (state.status === 'EVIDENCE_REQUIREMENTS_REQUIRED') {
      const company = el('select');
      company.setAttribute('aria-label','待登记公司');
      for (const id of state.companies || []) { const option = el('option', id); option.value = id; company.append(option); }
      action.append(company);
      jsonDetails(action, '查看已确认范围与问项', state.spec);
      editor('该公司的证据要求（declarations 数组）', '登记证据要求并取材', 'requirements', value => {
        if (!Array.isArray(value) || !company.value) throw new Error('请选择公司并填入证据要求数组。');
        return {company_id:company.value, declarations:value};
      });
    } else if (envelope.researchReply) {
      for (const need of state.research.waiting.request?.original_needs || []) {
        if (['CLARIFICATION','HUMAN_REVIEW'].includes(need.kind))
          action.append(el('p', need.purpose || need.priority_reason || '请确认是否继续研究。'));
      }
      const reply = (disposition, text) => apply('reply', {reply:{...envelope.researchReply,
        disposition, reply_id:'web-' + crypto.randomUUID(), answers:[text]}});
      action.append(button('按原范围继续', () => reply('CONTINUE_REGISTERED_READS','确认原研究范围，继续已登记的取材。')),
        button('按已有材料收尾', () => reply('STOP_LIMITED','停止补查，仅根据已有证据作答。')));
    } else if (envelope.replyContext) {
      clarification(envelope);
    } else {
      stopDetail(state);
    }
  }
  function syncFollow() {
    $('follow').textContent = reading.follow ? '暂停跟随' : '跟随最新';
    $('follow').setAttribute('aria-pressed', String(!reading.follow));
  }
  function takeOver(key = reading.current) {
    reading.selected = key || reading.selected;
    reading.follow = false;
    reading.interaction++;
    syncFollow();
    queueReading();
  }
  function showTree(plan, options) {
    treeOptions = {plan, options};
    render(plan, {...options, ...feedback, liveWork, runId:active, reading, onReading:takeOver, onSave:queueReading});
    if ($('run-board').dataset.activity) syncActivity();
    syncFollow();
  }
  function resetReads() {
    transfer?.cancel();
    settlePaper();
    endPreview();
    liveWork = null;
    delete $('run-board').dataset.activity;
    ++openNumber;
    refreshing?.abort();
    refreshing = null;
    window.ResearchMap?.clear();
    feedback = null;
    treeOptions = null;
    syncTask(false);
    archiveRevision = ''; reportRevision = '';
    disconnected = false; failures = 0;
    $('report-state').hidden = true;
    $('report-state').replaceChildren();
  }
  function savedFeedback(run) {
    const captions = {analysis:'分析校验', loop:'补查', route:'整理结论', handoff:'写作交接'};
    const records = new Map();
    const conclusions = new Map();
    const indexes = new Map();
    for (const kind of run?.path || []) {
      if (!Object.hasOwn(captions, kind)) continue;
      const index = indexes.get(kind) || 0;
      indexes.set(kind, index + 1);
      const row = run.node?.[kind]?.[index];
      if (!row) continue;
      const key = kind + '/' + (row.workItem || index);
      records.set(key, {key, workItem:row.workItem, title:kind === 'analysis' ? captions[kind] : row.label || captions[kind], summary:row.summary,
        number:kind === 'analysis' ? index + 1 : null});
      if (kind !== 'analysis') continue;
      for (const item of row.items || []) {
        if (!['done', 'limited'].includes(item.status) || !item.summary) continue;
        const record = {...item, workItem:row.workItem, key:key + '/' + item.id, number:index + 1};
        const versions = conclusions.get(item.id) || new Map();
        versions.set(record.key, record);
        conclusions.set(item.id, versions);
      }
    }
    return {records:[...records.values()], conclusions};
  }
  function outcome(envelope) {
    const {state, subscription} = envelope;
    if (envelope.readOnlyReason) return ['blocked', '旧版任务 · 只读'];
    if (envelope.choice) return ['blocked',envelope.choice.type ? '请确认'+envelope.choice.name : '需要确认同名公司'];
    if (envelope.previewRequest) return ['waiting', '正在拆解问题'];
    const stop = subscription?.stop;
    if (subscription?.recovery?.state === 'UNKNOWN') return ['blocked', '请求结果未知，已停止发送'];
    if (envelope.resultLabel) return ['limited', envelope.resultLabel];
    if (envelope.sourceOnlyReport) return ['limited', '资料整理'];
    if (envelope.sourceOnlyReport === false && state.status === 'CONTEXT_INSUFFICIENT')
      return ['blocked','现有材料不足以得出结论'];
    if (stop && !publishedStatus.has(stop)) return ['blocked', statusNames[stop] || '订阅已暂停'];
    if (subscription?.canReview === false) return ['blocked', '等待确认取材范围'];
    if (continuous && subscription?.canReview) return ['waiting', '正在取材与核验'];
    if (continuous && state.pending) return ['waiting', stateAction()];
    if (stoppedStatus.has(state.status)) return ['blocked', nextGate(state)];
    return ['waiting', nextGate(state)];
  }
  function scheduleFeedback(envelope) {
    if (envelope.mode === 'adaptive') return;
    if (!envelope.state.planning_tree?.reviewed_execution?.length || archiveRevision === envelope.revision) return;
    const {id, revision:version} = envelope;
    const seq = openNumber;
    archiveRevision = version;
    get('/api/runs/' + encodeURIComponent(id), {signal:AbortSignal.timeout(18000)})
      .then(({run}) => {
        if (active !== id || seq !== openNumber || revision !== version) return;
        feedback = savedFeedback(run);
        if (treeOptions) showTree(treeOptions.plan, {...treeOptions.options, animate:false, animateRecords:treeOptions.options.animate && !disconnected});
      })
      .catch(() => {
        if (active === id && seq === openNumber && revision === version) archiveRevision = '';
      });
  }
  function showReportLink(envelope, view, canFollow) {
    const {id} = envelope;
    const link = el('a', view.resultKind === 'NO_MATERIAL' ? '查看缺项说明' :
      view.sourceOnly ? '查看资料整理' : view.localRevenue ? '查看原表数据' : '阅读' + view.status);
    link.id = 'open-report';
    link.href = '/reports/' + encodeURIComponent(id);
    link.addEventListener('click', () => {
      rememberReading();
      sessionStorage.setItem('finresearch-board-report-opened/' + id, '1');
    });
    $('report-state').replaceChildren(link);
    $('report-state').hidden = false;
    $('board-phase').textContent = view.localRevenue ? '原表直查' : view.status;
    syncActivity();
    if (treeOptions) treeOptions.options.phase = view.status;
    const key = 'finresearch-board-report-opened/' + id;
    // Only load the full node archive if the reader stays on this board.
    if (!canFollow || !reading.follow || disconnected || document.hidden || busy || sessionStorage.getItem(key)) {
      // When a decision was written directly into the article, use the already
      // fetched published passage for that exact node only. No new retrieval.
      if (treeOptions && envelope.mode === 'adaptive' && ['PUBLISHED','LIMITED','DATA_SUMMARY'].includes(view.resultKind)) {
        const passages = new Map();
        for (const block of view.blocks || []) {
          if (block.text && block.node && !passages.has(block.node)) passages.set(block.node,block.text);
        }
        const sections = new Map();
        for (const block of view.blocks || []) {
          if (block.node && !sections.has(block.node)) sections.set(block.node,link.href+'#section-'+encodeURIComponent(block.id));
        }
        showTree(treeOptions.plan,{...treeOptions.options,passages,sections,animate:false});
      }
      scheduleFeedback(envelope);
      return;
    }
    rememberReading();
    sessionStorage.setItem(key, '1');
    leaveResearchPage(link);
  }
  function checkReport(envelope) {
    if (!canRead(envelope) || reportRevision === envelope.revision) return;
    const {id, revision:version} = envelope;
    const seq = openNumber;
    const interaction = reading.interaction;
    const followsAtRequest = reading.follow;
    reportRevision = version;
    const panel = $('report-state');
    panel.textContent = '正在核对发布归档…';
    panel.hidden = false;
    get('/api/runs/' + encodeURIComponent(id) + '/report', {signal:AbortSignal.timeout(14000)})
      .then(view => {
        if (active !== id || seq !== openNumber || reportRevision !== version) return;
        if (view.runId !== id || !view.markdown?.trim()) throw new Error('REPORT_NOT_READABLE');
        showReportLink(envelope, view, followsAtRequest && reading.interaction === interaction);
      })
      .catch(() => {
        if (active !== id || seq !== openNumber || reportRevision !== version) return;
        scheduleFeedback(envelope);
        const retry = el('button', '重新读取报告', 'quiet');
        retry.type = 'button';
        retry.onclick = () => { reportRevision = ''; checkReport(envelope); };
        panel.replaceChildren(el('span', '发布状态已保存，报告当前不可读取。'), retry);
      });
  }

  // A single in-flight handoff. It is visual only and never delays the next request.
  let transfer;
  function requestedQuestion(rect) {
    const target = $('tree-content').querySelector('[data-map-kind=root] .node');
    if (!target || !rect?.width || isReduced() || !target.animate) return;
    const box = target.getBoundingClientRect();
    if (!box.width || !box.height) return;
    const subject = target.querySelector('.subject');
    const caption = subject.getBoundingClientRect();
    const moving = el('div', null, 'question-transfer');
    moving.setAttribute('aria-hidden','true');
    moving.append(el('span',subject.textContent));
    const destination = {left:box.left+'px', top:box.top+'px', width:box.width+'px', height:box.height+'px',
      paddingTop:caption.top-box.top+'px',paddingLeft:caption.left-box.left+'px',paddingRight:box.right-caption.right+'px'};
    const style = getComputedStyle(subject);
    Object.assign(moving.style,destination,{fontFamily:style.fontFamily,fontWeight:style.fontWeight,
      fontSize:style.fontSize,lineHeight:style.lineHeight,letterSpacing:style.letterSpacing,textWrap:style.textWrap});
    document.body.append(moving);
    const timing = {duration:380,easing:'cubic-bezier(.22,.68,.23,1)'};
    const fade = target.animate([{opacity:0},{opacity:0}],timing);
    const motion = moving.animate([
      {left:rect.left+'px',top:rect.top+'px',width:rect.width+'px',height:rect.height+'px',
        paddingTop:'24px',paddingLeft:'23px',paddingRight:'23px',background:'#fff',color:'#143965',fontWeight:400},
      {...destination,background:'#174482',color:'#fff'}
    ],timing);
    transfer = motion;
    motion.onfinish = motion.oncancel = () => {
      moving.remove();
      fade.cancel();
      if (transfer === motion) transfer = null;
    };
  }
  function snapshotChanged(previous, next) {
    return previous.revision !== next.revision || previous.previewRequest !== next.previewRequest
      || previous.nodeBoard?.revision !== next.nodeBoard?.revision;
  }
  function showResearch(envelope, {entered, animate = true} = {}) {
    if (preview && !envelope.previewRequest) endPreview();
    const previous = currentEnvelope;
    currentEnvelope = envelope;
    revision = envelope.revision;
    const state = envelope.state;
    if (envelope.title && (runs.has(envelope.id) || envelope.subscription?.terms.executionMode === 'CHATGPT_SUBSCRIPTION_LIVE' || envelope.subscription?.terms.executionMode === 'SUBSCRIPTION_FIXTURE'))
      addRun(envelope.id,envelope.title,envelope.question);
    const [tone, phase] = outcome(envelope);
    $('board-phase').textContent = phase;
    $('board-phase').dataset.tone = tone;
    $('run-kind').textContent = envelope.mode === 'example' ? '已保存规划 · 实际取材' : '研究委托';
    if (envelope.localRevenue) $('run-kind').textContent = '本地年报直查';
    if (envelope.mode === 'series') $('run-kind').textContent = '本地固定样例';
    if (envelope.subscription?.terms.executionMode === 'SUBSCRIPTION_FIXTURE') {
      $('run-kind').textContent = '离线回放 · 固定模型回复';
    } else if (envelope.subscription?.terms.serviceTier) {
      $('run-kind').textContent = 'Terra · ' + tierLabel(envelope.subscription);
    }
    const source = envelope.sourceMode === 'public' ? (envelope.mode === 'adaptive' ? '本地年报与公开来源' : '本地优先，缺项可查公开来源') : '仅本地资料';
    const meta = [envelope.resolution?.kind==='INDUSTRY'?'':envelope.companies?.join('、'), envelope.years?.join(' / '), envelope.asOf && '截至 ' + envelope.asOf,
      source, '取材外部请求上限 ' + envelope.maximumSourceRequests + ' 次',
      envelope.exchangeCallLimit != null && '离线模型回合上限 ' + envelope.exchangeCallLimit + ' 次'].filter(Boolean).join('　·　');
    $('run-meta').textContent = [meta, envelope.scopeNote].filter(Boolean).join('　·　');
    $('compose').hidden = true; $('run-board').hidden = false; $('retry').hidden = true;
    const samePending = state.pending?.request_id && previous?.state.pending?.request_id === state.pending.request_id;
    const currentEditor = samePending && $('action-input');
    const draft = currentEditor?.value;
    const restoreFocus = currentEditor && document.activeElement === currentEditor;
    if (previous?.revision !== envelope.revision || previous?.previewRequest !== envelope.previewRequest) {
      actions(envelope);
      syncTask(envelope.choice || envelope.readOnlyReason ? true : action.hidden ? false : undefined);
      if (draft != null && $('action-input')) {
        $('action-input').value = draft;
        if (restoreFocus) $('action-input').focus({preventScroll:true});
      }
    }
    const changed = animate && previous?.id === envelope.id && snapshotChanged(previous, envelope);
    let emptyText = '已保存原问，形成规划后将在这里显示问项。';
    if (envelope.scopeNote) emptyText = envelope.scopeNote;
    if (envelope.mode === 'series') emptyText = '已按资料截止日核对本地序列。报告中可查看计算和输入来源。';
    if (envelope.localRevenue) {
      emptyText = publishedStatus.has(state.status) ? '原表已核验，报告中可查看金额和出处。'
        : '原表定位或金额未通过核验，本次未给出确定数值。';
    }
    showTree(state.planning_tree, {question:envelope.question, adaptive:envelope.mode==='adaptive', phase, meta, nodeBoard:envelope.nodeBoard, scopeNote:envelope.scopeNote,
      animate:changed, localOnly:envelope.sourceMode === 'local', emptyText, state:state.status,
      companies:envelope.companies, years:envelope.years, localRevenue:envelope.localRevenue,
      role:state.pending?.identity?.role, analysisNode:envelope.analysisNode, resultKind:envelope.resultKind});
    if (canRead(envelope)) checkReport(envelope);
    else {
      // An immediate next step would invalidate this archive read before it returns.
      const next = continuous && subscriptionTarget(envelope);
      if (!next || continuous.sent.has(next)) scheduleFeedback(envelope);
      reportRevision = '';
      $('report-state').hidden = true;
      $('report-state').replaceChildren();
    }
    if (!envelope.readOnlyReason && envelope.previewRequest && !busy && !preview) watchPlan(envelope.id,envelope.previewRequest);
    if (entered) {
      $('tree-content').querySelector('[data-map-kind=root] .node')?.focus({preventScroll:true});
      requestedQuestion(entered);
    }
  }
  function showArchive(run) {
    currentEnvelope = null; action.hidden = true;
    const plan = (run.node?.plan || []).findLast(row => row.treePlan)?.treePlan;
    $('run-kind').textContent = '归档白板';
    const meta = [run.origin, run.status].filter(Boolean).join('　·　');
    $('run-meta').textContent = meta;
    $('board-phase').textContent = run.status;
    $('board-phase').dataset.tone = run.failed ? 'blocked' : 'waiting';
    feedback = savedFeedback(run);
    $('compose').hidden = true; $('run-board').hidden = false; $('retry').hidden = true;
    showTree(plan, {question:run.question || run.title, phase:run.status, meta, state:run.statusCode,
      emptyText:'此归档没有保存结构化问题树。',
      onOverview(area) {
        if (plan) return;
        const items = run.node?.plan?.[0]?.items || [];
        if (items.length) {
          const list = el('ul');
          for (const item of items) list.append(el('li', item.title));
          area.append(el('h3', '已归档的规划问项'), list);
        }
        const link = el('a', '查看完整归档');
        link.href = '/?run=' + encodeURIComponent(run.id || active);
        area.append(link);
      }});
    checkReport({id:active, revision:active, resultKind:run.statusCode, state:{status:run.statusCode}});
  }
  function scheduleRead() {
    clearTimeout(refreshTimer);
    if (!active || busy || !currentEnvelope || currentEnvelope.readOnlyReason || document.hidden) return;
    if (!disconnected && (!pollable.has(currentEnvelope.state.status) || currentEnvelope.subscription?.stop ||
        currentEnvelope.subscription?.canReview === false)) return;
    refreshTimer = setTimeout(refresh, disconnected ? Math.min(24000, 3000 * failures) : 7000);
  }
  async function refresh() {
    clearTimeout(refreshTimer);
    if (!active || busy || !currentEnvelope || refreshing) return;
    const id = active, seq = openNumber;
    const controller = new AbortController();
    refreshing = controller;
    try {
      const result = await get('/api/research/' + encodeURIComponent(id), {
        signal:AbortSignal.any([controller.signal, AbortSignal.timeout(16000)])
      });
      if (seq !== openNumber || busy || active !== id) return;
      const reconnected = disconnected;
      disconnected = false; failures = 0;
      if (snapshotChanged(currentEnvelope, result)) {
        stopContinuous();
        showResearch(result, {animate:!reconnected});
        notice(reconnected ? '已重新连接，任务状态已同步。' : '已同步最新任务状态。');
      } else {
        if (reconnected) notice('已重新连接，已同步任务状态。');
        scheduleFeedback(result);
        checkReport(result);
        if (reconnected) $('retry').hidden = true;
      }
    } catch (error) {
      if (active !== id || seq !== openNumber || controller.signal.aborted) return;
      stopContinuous();
      disconnected = true; failures++;
      const reason = error.status === 403 ? error.message : '连接中断，以下是最后一次同步。';
      notice(reason, true);
      $('retry').hidden = false;
    } finally {
      if (refreshing === controller) {
        refreshing = null;
        scheduleRead();
      }
    }
  }
  async function openRun(id) {
    continuous = null;
    clearTimeout(refreshTimer);
    rememberReading();
    resetReads();
    const seq = openNumber;
    reading = readState(id);
    active = id; currentEnvelope = null; revision = '';
    changeUrl(id); notice('正在读取任务…');
    $('compose').hidden = true; $('run-board').hidden = true; $('retry').hidden = true;
    try {
      let packet;
      if (/^research-[0-9a-f]{32}$/.test(id)) {
        try { packet = await get('/api/research/' + encodeURIComponent(id)); }
        catch (error) { if (error.status !== 404) throw error; }
      }
      if (!packet) packet = await get('/api/runs/' + encodeURIComponent(id));
      if (seq !== openNumber) return;
      await presentResearchView(() => {
        if (seq !== openNumber) return;
        if (packet.state) showResearch(packet); else showArchive(packet.run);
      });
      if (seq !== openNumber) return;
      notice(); scheduleRead();
    } catch (error) { if (seq === openNumber) problem(error); }
  }
  form.onsubmit = async event => {
    event.preventDefault();
    if (busy || !config || !window.ResearchStart) return;
    if (window.ResearchStart.needsRefresh?.(config)) {
      setBusy(true);
      try {
        config=await get('/api/research');
        setupLibrary();
      } catch (error) {
        problem(error);
        return;
      } finally {
        setBusy(false);
      }
    }
    let selected={};
    if ($('study-files').files.length) {
      setBusy(true);
      try {
        selected=await window.ResearchStart.readFiles(Array.from($('study-files').files),
          Array.from($('material-dates').querySelectorAll('input'),input=>input.value),$('share-files').checked);
      } catch (error) {
        $('library').open=true;
        $('question-notice').textContent=error.name==='TypeError'?'文件编码无法读取，请另存为 UTF-8。':error.message;
        $('file-grant').scrollIntoView({block:'nearest'});
        return;
      } finally { setBusy(false); }
    }
    const {payload, error} = window.ResearchStart.prepare(config, question.value, localOnly.checked, selected.materials);
    if (error) {
      $('question-notice').textContent = error;
      question.focus({preventScroll:true});
      return;
    }
    closeDetails();
    const bodyKey = JSON.stringify(payload);
    let stored;
    try { stored = JSON.parse(sessionStorage.getItem('finresearch-pending-submission')); } catch {}
    const submissionId = window.ResearchStart.pendingId(stored,payload) || crypto.randomUUID().replaceAll('-', '');
    payload.grant.submissionId = submissionId;
    let start;
    form.classList.add('submitting');
    setBusy(true); notice();
    $('question-notice').textContent = '正在创建研究任务…';
    try {
      let prior;
      if (stored?.id===submissionId && stored.bodyKey!==bodyKey) {
        try {
          prior=await get('/api/research/research-'+encodeURIComponent(submissionId));
        } catch (error) {
          if (error.status!==404) throw error;
        }
      }
      if (!prior) sessionStorage.setItem('finresearch-pending-submission', JSON.stringify({bodyKey, id:submissionId}));
      const envelope = prior || await post('/api/research', {...payload, submissionId, contents:selected.contents});
      sessionStorage.removeItem('finresearch-pending-submission');
      if (selected.contents) $('clear-files').onclick();
      const entered = form.getBoundingClientRect();
      resetReads(); active = envelope.id; reading = readState(active);
      changeUrl(active);
      if (!prior && subscriptionTarget(envelope)) {
        continuous = {run:active, sent:new Set()};
        start = envelope;
        syncTask(false);
      }
      showResearch(envelope, {entered});
      notice(prior?'已找回原任务，没有重新提交。':'');
      question.value = '';
    } catch (error) {
      $('question-notice').textContent = '';
      problem(error);
      question.focus({preventScroll:true});
    }
    finally {
      form.classList.remove('submitting');
      setBusy(false);
      if (start) continueSubscription(start);
      scheduleRead();
    }
  };
  async function initialize() {
    $('retry').hidden = true;
    try {
      const [settings, catalog] = await Promise.all([get('/api/research'), get('/api/runs')]);
      config = settings;
      setupLibrary();
      for (const run of [...catalog.runs, ...(settings.localRuns || [])]) {
        if (!run.example) addRun(run.id,run.title,run.question,run.created || 0);
      }
      setBusy(false);
      const selected = new URLSearchParams(location.search).get('run');
      if (selected) await openRun(selected); else compose(true);
      if (entry.searchParams.get('history') === 'all') showHistory(true);
    } catch (error) {
      $('question-notice').textContent = '';
      problem(error);
    }
  }
  $('task-toggle').onclick = () => {
    const open = $('task-toggle').getAttribute('aria-expanded') !== 'true';
    syncTask(open);
    if (open) action.scrollTop = 0;
  };
  $('pause-run').onclick = stopContinuous;
  $('new-task').onclick = compose;
  $('follow').onclick = () => {
    if (reading.follow) { takeOver(); return; }
    reading.follow = true; reading.selected = null;
    reading.map.showDetail = false;
    reading.map.mode = 'current'; reading.map.overview = false;
    if (treeOptions) showTree(treeOptions.plan, {...treeOptions.options, animate:false, animateRecords:false});
    $('detail').scrollTop = 0;
    queueReading();
  };
  $('retry').onclick = () => {
    if (!config) initialize();
    else if (currentEnvelope) refresh();
    else if (active) openRun(active);
    else { notice(); $('retry').hidden = true; }
  };
  document.addEventListener('visibilitychange', () => {
    scheduleRead();
  });
  window.addEventListener('online', () => { if (disconnected) refresh(); });
  window.addEventListener('pagehide', rememberReading);
  window.addEventListener('scroll', queueReading, {passive:true});
  for (const id of ['tree-scroll','detail']) {
    $(id).addEventListener('scroll', queueReading, {passive:true});
    $(id).addEventListener('wheel', () => takeOver(), {passive:true});
  }
  $('detail').addEventListener('pointerup', () => {
    const selection = window.getSelection();
    if (selection?.toString() && $('detail').contains(selection.anchorNode)) takeOver();
  });
  displayPrompts();
  if (!new URLSearchParams(location.search).get('run')) {
    $('compose').hidden = false;
    notice();
    $('question-notice').textContent = '正在连接本机研究服务…';
  }
  initialize();
})();
