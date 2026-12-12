(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const {el, render, isReduced} = window.ResearchTree;
  const request = workbenchRequester();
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
    NODE_COMPANY_COMMIT_REQUIRED:'公司汇总未通过，等待处理', CONTEXT_INSUFFICIENT:'证据不足',
    UNKNOWN_USAGE:'使用量未知，任务已停止', API_REFERENCE_THRESHOLD_REACHED:'达到参考费用停止线'
  };
  let config, active = '', revision = '', reading, busy = false, refreshTimer, openNumber = 0;
  const publishedStatus = new Set(['PUBLISHED','PARTIAL_PUBLISHED']);
  const stoppedStatus = new Set(['UNKNOWN','MODEL_OUTPUT_INVALID','NODE_COMPANY_COMMIT_REQUIRED','CONTEXT_INSUFFICIENT',
    'UNKNOWN_USAGE','API_REFERENCE_THRESHOLD_REACHED','RESOURCE_STOPPED','CANCELLED','USER_CANCELLED','INVALID','REJECTED',
    'PLANNING_MATERIAL_MAPPING_REQUIRED','PLANNING_LEAF_REVIEW_REQUIRED','REQUIRED_PUBLIC_FILING_UNAVAILABLE']);
  const pollable = new Set(['SUBSCRIPTION_INITIALIZATION_REQUIRED','CREATED','AWAITING_RESPONSE',
    'PARENT_TEMPLATE_REVIEW_REQUIRED','EVIDENCE_REQUIREMENTS_REQUIRED','PRE_INPUT','POST_INPUT','WAITING_INPUT']);
  let currentEnvelope, feedback, treeOptions, archiveRevision, reportRevision, refreshing;
  let disconnected = false, failures = 0, continuous;
  const storagePrefix = 'finresearch-board-reading/';
  const readState = id => {
    let saved = {};
    try { saved = JSON.parse(sessionStorage.getItem(storagePrefix + id)) || {}; } catch {}
    return {seen:new Set(), seenRecords:new Set(), open:new Map(saved.open), details:new Map(saved.details),
      selected:saved.selected || null, follow:saved.follow !== false, interaction:0, scroll:saved.scroll || [0, 0, 0]};
  };
  let rememberTimer;
  function rememberReading() {
    if (!active || !reading || $('run-board').hidden) return;
    reading.scroll = [$('tree-scroll').scrollTop, $('detail').scrollTop, scrollY];
    try {
      sessionStorage.setItem(storagePrefix + active, JSON.stringify({
        open:[...reading.open], details:[...reading.details], selected:reading.selected, follow:reading.follow, scroll:reading.scroll
      }));
    } catch {}
  }
  function queueReading() {
    clearTimeout(rememberTimer);
    rememberTimer = setTimeout(rememberReading, 90);
  }
  function restoreReading() {
    const [tree, detail, page] = reading.scroll;
    $('tree-scroll').scrollTop = tree;
    $('detail').scrollTop = detail;
    if (page) scrollTo(0, page);
  }

  function notice(text = '', error = false) {
    $('notice').textContent = text;
    $('notice').classList.toggle('error', error);
  }
  function problem(error) {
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
  function setBusy(value) {
    busy = value;
    picker.disabled = value || !config;
    $('new-task').disabled = value || !config;
    $('create-button').disabled = value;
    for (const node of action.querySelectorAll('button')) node.disabled = value && node.id !== 'stop-continuous';
    $('run-board').setAttribute('aria-busy', String(value));
  }
  function addRun(id, title) {
    const exists = Array.from(picker.options).some(option => option.value === id);
    if (exists) return;
    const option = el('option', title || id);
    option.value = id;
    picker.append(option);
  }
  function choices(id, records) {
    const area = $(id);
    area.replaceChildren();
    for (const record of records) {
      const input = el('input');
      input.type = 'checkbox';
      input.value = record.id;
      input.dataset.publicOnly = String(Boolean(record.publicOnly));
      const label = el('label', null, 'choice');
      label.append(input, document.createTextNode(record.name));
      area.append(label);
    }
  }
  function checked(id) {
    return Array.from($(id).querySelectorAll('input:checked'), input => input.value);
  }
  function sourceControls() {
    const presetMode = $('mode').value !== 'exchange';
    for (const input of $('companies').querySelectorAll('input')) {
      const needsPublic = input.dataset.publicOnly === 'true' && $('source-mode').value === 'local';
      input.disabled = presetMode || needsPublic;
      if (needsPublic) input.checked = false;
    }
  }
  function modeControls() {
    const example = $('mode').value === 'example';
    const subscribed = $('mode').value === 'candidate-subscription';
    const fixed = example || subscribed;
    const preset = subscribed ? config.candidateSubscription.scope : config.example;
    $('subscription-grant').hidden = !subscribed;
    $('confirm-subscription').checked = false;
    $('question-text').readOnly = fixed;
    if (fixed) {
      $('question-text').value = preset.question;
      $('source-mode').value = preset.sourceMode || 'local';
      for (const input of $('companies').querySelectorAll('input')) input.checked = preset.companies.includes(input.value);
      for (const input of $('years').querySelectorAll('input')) input.checked = preset.years.includes(Number(input.value));
    }
    $('source-mode').disabled = fixed;
    for (const input of $('years').querySelectorAll('input')) input.disabled = fixed;
    $('mode-hint').textContent = example
      ? '使用已有规划回包，经逐步确认后，由程序实际取材。'
      : '按本任务的当前待办提交规划、分析和写作回包，并确认取材要求。';
    if (subscribed) $('mode-hint').textContent = subscriptionTerms(config.candidateSubscription.terms);
    sourceControls();
  }
  function subscriptionTerms(t) {
    return [t.executionMode === 'SUBSCRIPTION_FIXTURE' ? '本地订阅替身' : 'ChatGPT 订阅，仅限已确认的计划额度',
      t.model + ' / ' + t.reasoningEffort, '最多 ' + t.maximumCalls + ' 次，写作预留 ' + t.writerReserved + ' 次',
      '单次 ' + t.singleCallSeconds + ' 秒，总计 ' + t.totalSeconds + ' 秒',
      '请求上限 ' + t.maximumWireBytes + ' 字节，回复上限 ' + t.maximumResponseBytes + ' 字节', '失败后不自动重试'].join(' · ');
  }
  function compose() {
    continuous = null;
    clearTimeout(refreshTimer);
    rememberReading();
    resetReads();
    active = ''; revision = ''; currentEnvelope = null;
    picker.value = ''; changeUrl(''); $('confirm-subscription').checked = false;
    $('compose').hidden = false; $('run-board').hidden = true;
    $('retry').hidden = true; notice();
    $('question-text').focus({preventScroll:true});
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
    const bound = envelope?.subscription;
    const state = envelope?.state;
    const pending = state?.pending;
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
    apply('subscription-step', {request_id:target});
  }
  async function apply(suffix, body) {
    if (busy || !active) return;
    const run = active;
    ++openNumber;
    refreshing?.abort();
    clearTimeout(refreshTimer);
    setBusy(true);
    const board = $('run-board');
    const activeNode = currentEnvelope?.nodeBoard?.pending;
    const analyzing = activeNode && (suffix === 'response' || suffix === 'subscription-step' && !currentEnvelope.subscription?.recovery);
    board.toggleAttribute('data-active-analysis', Boolean(analyzing));
    board.dataset.activity = suffix === 'subscription-step' ? stateAction() : analyzing ? '正在核对分析回包' : '正在提交当前操作';
    notice($('run-board').dataset.activity + '…');
    let next;
    try {
      const result = await post('/api/research/' + encodeURIComponent(run) + '/' + suffix, body);
      if (active !== run) return;
      disconnected = false; failures = 0;
      if (continuous && !subscriptionTarget(result) &&
          !['PARENT_TEMPLATE_REVIEW_REQUIRED','EVIDENCE_REQUIREMENTS_REQUIRED','PRE_INPUT','POST_INPUT'].includes(result.state.status)) {
        continuous = null;
      }
      showResearch(result);
      notice('本次操作已保存。');
      next = result;
    } catch (error) {
      if (active === run) {
        stopContinuous();
        problem(error);
      }
    } finally {
      delete board.dataset.activity;
      board.removeAttribute('data-active-analysis');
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
  function actions(envelope) {
    action.replaceChildren(); action.hidden = false;
    const state = envelope.state;
    const role = state.pending?.identity?.role;
    const bound = envelope.subscription;
    action.append(el('h3', bound && role ? '订阅待办 · ' + role : nextGate(state)));
    if (state.status === 'SUBSCRIPTION_INITIALIZATION_REQUIRED') {
      if (envelope.canRecoverInitialization) action.append(button('恢复已登记任务的初始化',
        () => apply('recover-subscription', {expectedRevision:envelope.revision}), 'recover-subscription'));
      else action.append(el('p', '请从原授权模式打开此任务。'));
      return;
    }
    if (bound) {
      action.append(el('p', subscriptionTerms(bound.terms)), el('p', '已使用 ' + bound.calls + ' 次 · 当前写作预留 ' + bound.writerReserved + ' 次'));
      if (bound.stop && !publishedStatus.has(bound.stop)) action.append(el('p', '订阅停点 · ' + bound.stop, 'status-blocked'));
      if (continuous?.run === envelope.id) {
        const stop = el('button', '停止连续推进', 'quiet');
        stop.type = 'button'; stop.id = 'stop-continuous'; stop.onclick = stopContinuous;
        const note = el('p', '连续推进已开启。遇到审阅或澄清时等待你的提交。停止后，已发出的请求仍会保存。', 'action-note');
        note.id = 'continuous-note';
        action.append(stop, note);
      }
      const target = bound.recovery?.id || state.pending?.request_id;
      if (target && !bound.stop) {
        action.append(el('p', target + (bound.recovery ? ' · ' + bound.recovery.state : '')));
        if (bound.enabled && !continuous) {
          action.append(button(bound.recovery ? '核对本次发送记录' : '执行本次订阅待办',
            () => apply('subscription-step', {request_id:target}), 'subscription-step'));
          if (subscriptionTarget(envelope)) action.append(button('连续推进此任务', () => {
            if (busy || disconnected || document.hidden || active !== envelope.id) return;
            continuous = {run:envelope.id, sent:new Set()};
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
      action.append(el('p', [role, envelope.analysisNode, state.pending.request_id].filter(Boolean).join(' · '), 'action-note'));
      jsonDetails(action, '查看本次待办的身份和模型请求', {identity:state.pending.identity, messages:state.pending.messages});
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
    } else if (envelope.replyContext) {
      clarification(envelope);
    } else {
      const missing = state.need_ids?.join('、') || state.planning_tree?.source_mapping?.blocked_evidence_ids?.join('、');
      const rejection = state.status === 'REJECTED' ? state.planning?.questions?.join(' · ') : '';
      action.append(el('p', [rejection || state.reason || state.planning?.reason, missing && '涉及证据 ' + missing].filter(Boolean).join(' · ') || '请查看已有问项与执行记录。', 'action-note'));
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
    render(plan, {...options, ...feedback, reading, onReading:takeOver});
    syncFollow();
  }
  function resetReads() {
    ++openNumber;
    refreshing?.abort();
    refreshing = null;
    feedback = null;
    treeOptions = null;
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
      records.set(key, {key, title:kind === 'analysis' ? captions[kind] : row.label || captions[kind], summary:row.summary,
        number:kind === 'analysis' ? index + 1 : null});
      if (kind !== 'analysis') continue;
      for (const item of row.items || []) {
        if (!['done', 'limited'].includes(item.status) || !item.summary) continue;
        const record = {...item, key:key + '/' + item.id, number:index + 1};
        const versions = conclusions.get(item.id) || new Map();
        versions.set(record.key, record);
        conclusions.set(item.id, versions);
      }
    }
    return {records:[...records.values()], conclusions};
  }
  function outcome(envelope) {
    const {state, subscription} = envelope;
    const stop = subscription?.stop;
    if (stop && !publishedStatus.has(stop)) return ['blocked', statusNames[stop] || '订阅已暂停'];
    if (stoppedStatus.has(state.status)) return ['blocked', nextGate(state)];
    return ['waiting', nextGate(state)];
  }
  function scheduleFeedback(envelope) {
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
  function showReportLink(id, view, canFollow) {
    const link = el('a', view.status === '有限发布' ? '阅读报告 · 有限发布' : '阅读报告');
    link.id = 'open-report';
    link.href = '/reports/' + encodeURIComponent(id);
    $('report-state').replaceChildren(link);
    $('report-state').hidden = false;
    $('board-phase').textContent = view.status;
    if (!canFollow || !reading.follow || disconnected || document.hidden || busy) return;
    const key = 'finresearch-board-report-opened/' + id;
    if (sessionStorage.getItem(key)) return;
    rememberReading();
    sessionStorage.setItem(key, '1');
    location.assign(link.href);
  }
  function checkReport(envelope) {
    if (!publishedStatus.has(envelope.state.status) || reportRevision === envelope.revision) return;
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
        showReportLink(id, view, followsAtRequest && reading.interaction === interaction);
      })
      .catch(() => {
        if (active !== id || seq !== openNumber || reportRevision !== version) return;
        const retry = el('button', '重新读取报告', 'quiet');
        retry.type = 'button';
        retry.onclick = () => { reportRevision = ''; checkReport(envelope); };
        panel.replaceChildren(el('span', '发布状态已保存，报告当前不可读取。'), retry);
      });
  }

  function requestedQuestion(rect) {
    const target = $('tree-content').querySelector('.tree-title');
    if (!target || !rect?.width || isReduced() || !target.animate) return;
    const here = target.getBoundingClientRect();
    const moving = el('div', target.textContent, 'question-transfer');
    moving.setAttribute('aria-hidden', 'true');
    Object.assign(moving.style, {left:here.x + 'px', top:here.y + 'px', width:here.width + 'px'});
    document.body.append(moving);
    const duration = 460;
    target.animate([{opacity:0}, {opacity:0}, {opacity:1}], {duration});
    const animation = moving.animate([
      {transform:'translate(' + (rect.x - here.x) + 'px,' + (rect.y - here.y) + 'px)', opacity:.5},
      {transform:'translate(0,0)', opacity:1, offset:.8}, {opacity:0}
    ], {duration, easing:'cubic-bezier(.22,.55,.25,1)'});
    animation.onfinish = animation.oncancel = () => moving.remove();
  }
  function snapshotChanged(previous, next) {
    return previous.revision !== next.revision || previous.nodeBoard?.revision !== next.nodeBoard?.revision;
  }
  function showResearch(envelope, {entered, animate = true} = {}) {
    const previous = currentEnvelope;
    currentEnvelope = envelope;
    revision = envelope.revision;
    const state = envelope.state;
    const [tone, phase] = outcome(envelope);
    $('board-phase').textContent = phase;
    $('board-phase').dataset.tone = tone;
    $('run-kind').textContent = envelope.mode === 'example' ? '已保存规划 · 实际取材' : '研究委托';
    if (envelope.localRevenue) $('run-kind').textContent = '本地年报直查';
    const source = envelope.sourceMode === 'public' ? '本地优先，缺项可查公开来源' : '仅本地资料';
    const meta = [envelope.companies?.join('、'), envelope.years?.join(' / '), envelope.asOf && '截至 ' + envelope.asOf,
      source, '取材外部请求上限 ' + envelope.maximumSourceRequests + ' 次',
      envelope.exchangeCallLimit != null && '离线模型回合上限 ' + envelope.exchangeCallLimit + ' 次'].filter(Boolean).join('　·　');
    $('run-meta').textContent = meta;
    $('compose').hidden = true; $('run-board').hidden = false; $('retry').hidden = true;
    const samePending = state.pending?.request_id && previous?.state.pending?.request_id === state.pending.request_id;
    const currentEditor = samePending && $('action-input');
    const draft = currentEditor?.value;
    const restoreFocus = currentEditor && document.activeElement === currentEditor;
    if (previous?.revision !== envelope.revision) {
      actions(envelope);
      if (draft != null && $('action-input')) {
        $('action-input').value = draft;
        if (restoreFocus) $('action-input').focus({preventScroll:true});
      }
    }
    const changed = animate && previous?.id === envelope.id && snapshotChanged(previous, envelope);
    let emptyText = '已保存原问，形成规划后将在这里显示问项。';
    if (envelope.localRevenue) {
      emptyText = publishedStatus.has(state.status) ? '原表已核验，报告中可查看金额和出处。'
        : '原表定位或金额未通过核验，本次未给出确定数值。';
    }
    showTree(state.planning_tree, {question:envelope.question, phase, meta, nodeBoard:envelope.nodeBoard,
      animate:changed, localOnly:envelope.sourceMode === 'local', emptyText});
    if (!previous) restoreReading();
    scheduleFeedback(envelope);
    if (publishedStatus.has(state.status)) checkReport(envelope);
    else {
      reportRevision = '';
      $('report-state').hidden = true;
      $('report-state').replaceChildren();
    }
    if (entered) {
      $('tree-content').querySelector('.tree-copy')?.focus({preventScroll:true});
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
    showTree(plan, {question:run.question || run.title, phase:run.status, meta,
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
    $('compose').hidden = true; $('run-board').hidden = false; $('retry').hidden = true;
    restoreReading();
    checkReport({id:active, revision:active, state:{status:run.statusCode}});
  }
  function scheduleRead() {
    clearTimeout(refreshTimer);
    if (!active || busy || !currentEnvelope || document.hidden) return;
    if (!disconnected && !pollable.has(currentEnvelope.state.status)) return;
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
    addRun(id); picker.value = id; changeUrl(id); notice('正在读取任务…');
    $('compose').hidden = true; $('run-board').hidden = true; $('retry').hidden = true;
    try {
      let packet;
      if (/^research-[0-9a-f]{32}$/.test(id)) {
        try { packet = await get('/api/research/' + encodeURIComponent(id)); }
        catch (error) { if (error.status !== 404) throw error; }
      }
      if (!packet) packet = await get('/api/runs/' + encodeURIComponent(id));
      if (seq !== openNumber) return;
      if (packet.state) showResearch(packet); else showArchive(packet.run);
      notice(); scheduleRead();
    } catch (error) { if (seq === openNumber) problem(error); }
  }
  form.onsubmit = async event => {
    event.preventDefault();
    if (busy || !config) return;
    const payload = {mode:$('mode').value, question:$('question-text').value.trim(), companies:checked('companies'),
      years:checked('years').map(Number), asOf:config.asOf, sourceMode:$('source-mode').value};
    if (payload.question.length < 2 || !payload.companies.length || payload.companies.length > 3 || !payload.years.length) {
      notice('请填写问题，选择 1 至 3 家公司及至少一个财年。', true);
      return;
    }
    if (payload.mode === 'candidate-subscription') {
      if (!$('confirm-subscription').checked) return notice('请确认本次任务、订阅额度及限额。', true);
      payload.grant = {...config.candidateSubscription.terms, confirmed:true};
    }
    const bodyKey = JSON.stringify(payload);
    let stored;
    try { stored = JSON.parse(sessionStorage.getItem('finresearch-pending-submission')); } catch {}
    const submissionId = stored?.bodyKey === bodyKey ? stored.id : crypto.randomUUID().replaceAll('-', '');
    sessionStorage.setItem('finresearch-pending-submission', JSON.stringify({bodyKey, id:submissionId}));
    const entered = $('question-text').getBoundingClientRect();
    setBusy(true); notice('正在创建研究任务…');
    try {
      const envelope = await post('/api/research', {...payload, submissionId});
      sessionStorage.removeItem('finresearch-pending-submission');
      resetReads(); active = envelope.id; reading = readState(active);
      addRun(active, envelope.question || payload.question); picker.value = active; changeUrl(active);
      showResearch(envelope, {entered}); notice();
    } catch (error) { problem(error); }
    finally { setBusy(false); scheduleRead(); }
  };
  async function initialize() {
    $('retry').hidden = true;
    try {
      const [settings, catalog] = await Promise.all([get('/api/research'), get('/api/runs')]);
      config = settings;
      if (config.candidateSubscription) {
        const option = el('option', '北方华创双问 · 单次订阅授权');
        option.value = 'candidate-subscription';
        $('mode').append(option);
      }
      choices('companies', settings.companies.map(company => ({...company, name:company.name + ' · ' + company.id})));
      choices('years', settings.years.map(year => ({id:year, name:String(year)})));
      for (const box of $('years').querySelectorAll('input')) box.checked = true;
      $('companies').querySelector('input')?.click();
      $('cutoff').textContent = settings.asOf;
      modeControls();
      for (const run of [...catalog.runs, ...(settings.localRuns || [])]) addRun(run.id, run.title);
      setBusy(false);
      const selected = new URLSearchParams(location.search).get('run');
      if (selected) await openRun(selected); else compose();
    } catch (error) { problem(error); }
  }
  $('mode').onchange = modeControls;
  $('source-mode').onchange = sourceControls;
  picker.onchange = () => { if (picker.value) openRun(picker.value); else compose(); };
  $('new-task').onclick = compose;
  $('follow').onclick = () => {
    if (reading.follow) { takeOver(); return; }
    reading.follow = true; reading.selected = null;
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
    if (document.hidden) stopContinuous();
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
  initialize();
})();
