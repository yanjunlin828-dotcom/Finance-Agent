/* Fixed offline replay. Times are positions on the case clock, in milliseconds. */
(() => {
  'use strict';
  const question = '北方华创 2024 年营收为何增长？';
  const blocked = new URLSearchParams(window.location.search).get('scenario') === 'blocked';
  const duration = blocked ? 15000 : 30000;
  const nodes = [
    { id: 'root', born: 0, kind: 'root', title: question },
    { id: 'growth', parent: 'root', born: 600, kind: 'question', words: ['营收', '增长了', '多少？'] },
    { id: 'reason', parent: 'root', born: 3400, kind: 'question', words: ['公司', '如何解释', '增长？'] },
    { id: 'fy23', parent: 'growth', born: 6500, kind: 'evidence', title: '2023 年合并营收' },
    { id: 'fy24', parent: 'growth', born: 7550, kind: 'evidence', title: '2024 年合并营收' },
    { id: 'management', parent: 'reason', born: 8600, kind: 'evidence', title: '管理层解释' }
  ];
  const byId = new Map();
  for (const node of nodes) {
    node.title ??= node.words.join('');
    node.words ??= [node.title];
    node.depth = node.parent ? byId.get(node.parent).depth + 1 : 1;
    node.reveals = node.words.map((_, i) => node.born + (node.kind === 'root' ? 0 : 200 + 235 * i));
    byId.set(node.id, node);
  }

  // Each event states what a reader can know at that instant.
  const status = {
    root: [[0, 'active', '正在拆题'], [6500, 'formed', '已拆为 2 项'],
      [9500, 'formed', '取材中'], [26000, 'active', '正在汇总'], [27600, 'ready', '回答已就绪']],
    growth: [[600, 'writing', '生成中'], [1740, 'formed', '已生成'],
      [6500, 'formed', '待取材'], [11600, 'formed', '已核验 1/2 项'],
      [19000, 'active', '计算同比'], [20500, 'ready', '同比增长 35.14%']],
    reason: [[3400, 'writing', '生成中'], [4540, 'formed', '已生成'],
      [8600, 'formed', '待取材'], [22000, 'formed', '核对原文'], [26000, 'ready', '已找到公司解释']],
    fy23: [[6500, 'queued', '待取材'], [9500, 'active', '读取本地记录'],
      [10800, 'active', '正在核对'], [11600, 'verified', '本地已核验']],
    fy24: [[7550, 'queued', '待取材'], [12000, 'active', '补取年报'],
      [15000, 'active', '年报已取得'], [17000, 'active', '正在核对'], [19000, 'verified', '已核验']],
    management: [[8600, 'queued', '待取材'], [22000, 'active', '定位原文'],
      [23500, 'active', '核对摘录'], [25500, 'verified', '摘录已核验']]
  };
  let turns = [[0, 'root'], [600, 'growth'], [3400, 'reason'], [6500, 'fy23'],
    [7550, 'fy24'], [8600, 'management'], [9500, 'fy23'], [12000, 'fy24'], [19600, 'growth'],
    [22000, 'management'], [26000, 'reason'], [26700, 'root']];
  let phases = [[0, '拆解问题'], [6500, '整理资料需求'], [9500, '查取资料'],
    [19000, '核对证据'], [26000, '汇总回答'], [30000, '已完成']];
  const answers = blocked ? [] : [
    { time: 26700, id: 'growth', text: '2024 年合并营收 298.38 亿元，较上年的 220.79 亿元', link: '增长 35.14%', page: 95 },
    { time: 27600, id: 'management', text: '公司在年报中将增长归于装备新品突破、工艺覆盖面扩大和产品销量增加。', link: '公司解释', page: 10 }
  ];
  const revenue = [
    { year: '2023', yuan: 22079458092.37 },
    { year: '2024', yuan: 29838069162.26 }
  ];
  if (blocked) {
    turns = turns.filter(([time]) => time < duration);
    phases = [...phases.filter(([time]) => time < duration), [duration, '待补资料']];
    for (const id of ['root', 'growth', 'reason', 'fy24', 'management']) {
      status[id] = [...status[id].filter(([time]) => time < duration),
        [duration, 'blocked', id === 'fy24' ? '缺少年报' : '待补资料']];
    }
  }
  function at(entries, time) {
    let i = entries.length - 1;
    while (i > 0 && entries[i][0] > time) i--;
    return entries[i];
  }
  const moments = new Set([...turns, ...phases, ...Object.values(status).flat()].map(event => event[0]));
  nodes.forEach(node => node.reveals.forEach(t => moments.add(t)));
  answers.forEach(answer => moments.add(answer.time));
  window.DemoTree = { question, duration, blocked, nodes, byId, status, turns, phases, answers, revenue, at,
    moments: [...moments].sort((a, b) => a - b) };
})();
