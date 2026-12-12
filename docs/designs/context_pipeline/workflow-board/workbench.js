'use strict';

function workbenchRequester() {
  const query = new URLSearchParams(location.hash.slice(1));
  const launchToken = query.get('token');
  if (launchToken) {
    sessionStorage.setItem('finresearch-workbench-token', launchToken);
    history.replaceState(null, '', location.pathname + location.search);
  }
  const token = sessionStorage.getItem('finresearch-workbench-token') || '';
  const headers = {'X-FinResearch-Token': token};
  async function request(path, options = {}) {
    const response = await fetch(path, {...options, headers: {...options.headers, ...headers}});
    if (response.status === 403) {
      const failure = new Error('请通过启动器显示的本机地址打开工作台。');
      failure.status = 403;
      throw failure;
    }
    if (!response.ok) {
      const {error, message} = await response.json();
      const messages = {
        WORKBENCH_BUSY: '已有研究正在运行。请从运行记录回到该任务。',
        NO_ACTIVE_WORKBENCH_JOB: '本任务已停止或结束。',
        SUBMISSION_ID_ALREADY_USED: '该提交已用于另一项研究。',
        SUBSCRIPTION_NOT_ENABLED: '本次启动尚未启用订阅渠道。',
        SUBSCRIPTION_PRESET_CHANGED: '订阅模型设置已变更，请重新打开工作台并确认。',
        FRESH_SUBSCRIPTION_AUTHORIZATION_REQUIRED: '请确认本次订阅授权。',
        NO_SAVED_SUBSCRIPTION_RECEIPT: '这项任务没有可恢复的完整回执。',
        NO_INTERRUPTED_SUBSCRIPTION_JOB: '这项订阅任务当前不需要恢复。',
        REPORT_NOT_PUBLISHED: '这次研究没有可供阅读的发布归档。',
        STALE_RESEARCH_STATE: '这一步已发生变化。请重新读取当前任务。',
        UNSUPPORTED_RESEARCH_SCOPE: '公司、财年或截止日超出本次开放的范围。',
        EXAMPLE_SCOPE_MISMATCH: '示例范围与已保存的规划不一致，请重新读取。',
        RESEARCH_RESUME_REFUSED: '任务的已锁定输入或回执校验失败，已停止推进。',
        RESEARCH_STAGE_MISMATCH: '任务已进入其他阶段，请重新读取当前状态。',
      };
      const failure = new Error(messages[error] || (error === 'INVALID_RESEARCH_INPUT' && message) || '本机服务暂时无法处理此请求。');
      failure.status = response.status;
      failure.code = error;
      throw failure;
    }
    return response;
  }
  return request;
}

async function openWorkbench() {
  const request = workbenchRequester();
  const model = {
    request,
    catalog: [],
    selected: null,
    async list() {
      const value = await (await request('/api/runs')).json();
      model.catalog = value.runs;
      model.activeRun = value.activeRun;
      model.subscriptionPreset = value.subscriptionPreset;
    },
    async read(id) {
      return (await (await request('/api/runs/' + encodeURIComponent(id))).json()).run;
    },
    async events(id, signal, receive) {
      while (!signal.aborted) {
        try {
          const response = await request('/api/runs/' + encodeURIComponent(id) + '/events', {signal});
          const reader = response.body.pipeThrough(new TextDecoderStream()).getReader();
          let buffer = '', initial = true;
          try {
            while (true) {
              const {value, done} = await reader.read();
              if (done) break;
              buffer += value;
              let end;
              while ((end = buffer.indexOf('\n\n')) !== -1) {
                const frame = buffer.slice(0, end);
                buffer = buffer.slice(end + 2);
                const line = frame.split('\n').find(text => text.startsWith('data: '));
                if (!line) continue;
                const data = JSON.parse(line.slice(6));
                receive(data, !initial);
                if (data.finished) return;
                initial = false;
              }
            }
          } finally {
            await reader.cancel().catch(() => {});
          }
        } catch (error) {
          if (signal.aborted || [403,404].includes(error.status)) return;
        }
        if (!signal.aborted) await new Promise(resolve => setTimeout(resolve, 1500));
      }
    },
    async post(path, data) {
      return (await request(path, {method: 'POST', headers: {'Content-Type':'application/json'},
        body: JSON.stringify(data)})).json();
    },
    async openArtifact(label, path) {
      const dialog = document.getElementById('artifact');
      const body = document.getElementById('artifact-content');
      document.getElementById('artifact-title').textContent = label;
      body.textContent = '正在读取…';
      dialog.showModal();
      try {
        const response = await request(path);
        const content = await response.text();
        if (label !== '阅读完整报告') {
          body.textContent = content;
          return;
        }
        body.replaceChildren();
        for (const block of content.trim().split(/\n\s*\n/)) {
          const heading = block.match(/^#{1,3} (.+)$/);
          const element = document.createElement(heading ? 'h3' : 'p');
          const reference = block.match(/^\[\^ref-(\d+)\]: (.+)$/);
          if (reference) {
            element.id = 'workbench-ref-' + reference[1];
            element.textContent = '[' + reference[1] + '] ' + reference[2].replace(/\\([^\w\s])/g, '$1');
          } else {
            const text = heading ? heading[1] : block;
            for (const piece of text.split(/(\[\^ref-\d+\])/)) {
              const note = piece.match(/^\[\^ref-(\d+)\]$/);
              if (note) {
                const link = document.createElement('a');
                link.href = '#workbench-ref-' + note[1];
                link.textContent = '[' + note[1] + ']';
                link.addEventListener('click', event => {
                  event.preventDefault();
                  document.getElementById('workbench-ref-' + note[1])?.scrollIntoView({block:'center'});
                });
                const marker = document.createElement('sup');
                marker.append(link);element.append(marker);
              } else {
                element.append(document.createTextNode(piece.replace(/\\([^\w\s])/g, '$1')));
              }
            }
          }
          body.append(element);
        }
      } catch (error) {
        body.textContent = error.message;
      }
    },
  };
  await model.list();
  const previous = new URLSearchParams(location.search).get('run') ||
    localStorage.getItem('finresearch-last-run') || sessionStorage.getItem('finresearch-last-run');
  model.selected = model.catalog.find(row => row.id === previous)?.id || model.activeRun || model.catalog[0]?.id;
  window.researchWorkbench = model;
  window.ARCHIVE = Object.create(null);
  if (model.selected) window.ARCHIVE[model.selected] = await model.read(model.selected);
}
