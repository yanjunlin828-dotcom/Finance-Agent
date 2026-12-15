// Full source graph and reader-facing question map. Run with node --test.
const test = require('node:test');
const assert = require('node:assert/strict');
global.window = {};
require('../../docs/designs/context_pipeline/workflow-board/source-page.js');
require('../../docs/designs/context_pipeline/workflow-board/research-tree.js');
const {describe} = window.ResearchTree;

const tree = {
  answer_item_id: 'sales', root_id: 'r',
  nodes: [{id:'r', question:'收入增长吗？', child_ids:['a','b']},
          {id:'a', question:'本年？', evidence_ids:['rev']},
          {id:'b', question:'上年？', evidence_ids:['base']}]
};
const plan = {
  proposal: {answer_items:[{item_id:'sales', company_ids:['X']}], question_trees:[tree],
    evidence_needs:[{id:'rev', company_id:'X', kind:'METRIC', metric_id:'revenue', mandatory:true},
                    {id:'base', company_id:'X', purpose:'上年口径'}]},
  reviewed_execution: [{trace:{evidence_id:'rev'}, need:{company_id:'X'},
    actual_reads:[{status:'FOUND', refs:[{kind:'SOURCE',record_id:'report',version:2}]}]}]
};
const key = (id, company) => JSON.stringify(company ? ['sales',id,company] : ['sales',id]);
const version = {itemId:'sales',companyId:'X',nodeId:'a',inputRevision:1,proofId:'v1',status:'OPEN'};

test('the whole analysis batch is visible only while running, and later tools have a single owner', () => {
  const graph=window.ResearchTree.questionsOnly(describe(plan,{question:'收入'}));
  const stages=liveWork=>window.ResearchTree.activeStages(graph,{liveWork,nodeBoard:{analysisNodes:['a','b']}});
  assert.equal(stages(null).size,0);
  assert.deepEqual([...stages({role:'ANALYSIS'})],[[key('a'),'reason'],[key('b'),'reason']]);
  assert.deepEqual([...stages({role:'ANALYSIS',stages:{b:'collect'}})],[[key('a'),'queued'],[key('b'),'collect']]);
  assert.deepEqual([...stages({role:'WRITER'})],[[key('a'),'organize'],['root','write']]);
  assert.deepEqual([...stages({role:'PLANNER'})],[['root','plan']]);
  const summary=window.ResearchTree.activeStages(graph,{liveWork:{role:'ANALYSIS'},nodeBoard:{analysisNodes:['r']}});
  assert.deepEqual([...summary],[[key('r'),'summarize']]);
});

test('only questions count in the visible tree, with data and gaps still attached', () => {
  const full = describe({...plan,blocking:[{evidence_id:'base'}]}, {question:'收入'});
  const shown = window.ResearchTree.questionsOnly(full);
  assert.equal(shown.views.size,4);
  assert.deepEqual(shown.views.get(key('r')).children,[key('a'),key('b')]);
  assert.deepEqual(shown.views.get(key('a')).children,[]);
  assert.equal(shown.views.get(key('a')).materials[0].id,'rev');
  assert.equal(shown.views.get(key('r')).missing[0].id,'base');
  assert.equal(full.views.size,6);
});

test('a supplemental question stays visible and a material check never becomes a question', () => {
  const nodeBoard = {supplements:[{itemId:'sales',companyId:'X',nodeId:'a',sourceNodeId:'a',ancestorIds:['r'],
    actionId:'check',purpose:'核对财报',children:[{nodeId:'verification',question:'变动的原因是什么？'}]}]};
  const graph = window.ResearchTree.questionsOnly(describe(plan,{question:'原题',nodeBoard}));
  assert.deepEqual(graph.views.get(key('a')).children,[key('verification','X')]);
  assert.equal(graph.views.get(key('a')).additions.length,1);
  assert.equal(graph.views.get(key('verification','X')).parent,key('a'));
});

test('a live follow-up preserves old evidence and never removes a branch on partial preview',()=>{
  const shape={...tree,nodes:[tree.nodes[0],{id:'a',question:'本年？',child_ids:['extra']},tree.nodes[2],
    {id:'extra',question:'收入来自哪里？'}]};
  const expanded=window.ResearchTree.extendPlan(plan,{answer_items:plan.proposal.answer_items,question_trees:[shape]});
  const shown=window.ResearchTree.questionsOnly(describe(expanded,{question:'收入'}));
  assert.equal(shown.views.get(key('extra')).parent,key('a'));
  assert.equal(shown.views.get(key('a')).materials[0].id,'rev');
  assert.equal(window.ResearchTree.extendPlan(plan,{question_trees:[]}),plan);
});

test('product tables pair periods by company and attach only the exact calculation', () => {
  const {productRows} = window;
  const base = {id:'a',product:'设备',company:'X',period:'20231231',field:'bz_sales',unit:'元',value:100};
  const now = {...base,id:'b',period:'20241231',value:120};
  const growth = {...now,category:'formula',unit:'%',label:'收入同比',inputs:{before:'a',after:'b'}};
  const rows = list=>productRows(list)[0]?.rows[0].values;
  assert.deepEqual(rows([now,base,growth]),[base,now,growth]);
  assert.equal(rows([base,{...now,company:'Y'}]),undefined);
  assert.equal(rows([base,{...now,unit:'美元'}]),undefined);
  assert.equal(rows([base,now,{...growth,inputs:{before:'other',after:'b'}}])[2],undefined);
  assert.equal(rows([base,now,{...now,id:'dup'}]),undefined);
});

test('source graph retains the question, receipt and limited single-item result', () => {
  const conclusions = new Map([['sales',new Map([['v1',{status:'limited', summary:'只核对到本年。'}]])]]);
  const {views} = describe(plan, {question:'研究原题', conclusions});
  assert.deepEqual(views.get('root').children,[key('r')]);
  assert.deepEqual(views.get(key('r')).children,[key('a'),key('b')]);
  assert.equal(views.get(key('r')).status[0],'limited');
  const evidence = views.get(views.get(key('a')).children[0]);
  assert.equal(evidence.id,'rev');
  assert.equal(evidence.status[0],'found');
  assert.equal(views.get(key('a')).status,null);
});


test('live cards stay in question order and wait for their parent', () => {
  const draft = {preview:true, proposal:{answer_items:[{item_id:'sales', question:'收入？'}, {item_id:'cash', question:'现金流？'}],
    question_trees:[], evidence_needs:plan.proposal.evidence_needs}};
  const first = describe(draft, {question:'测试'});
  assert.equal(first.views.size,3);
  assert.deepEqual(first.views.get('root').children.map(k=>first.views.get(k).title),['收入？','现金流？']);
  draft.proposal.question_trees = [{...tree, nodes:tree.nodes.slice(0,2)}];
  const second = describe(draft, {question:'测试'});
  assert.equal(second.questions,3);
  assert.equal([...second.views.values()].filter(x=>x.type==='evidence').length,1);
  assert.equal(second.views.get('root').children.length,2);
});

test('a missing mapping marks only the affected path and does not pause the tree', () => {
  const limited = {...plan, reviewed_execution:[], blocking:[], evidence_status:[{evidence_id:'rev',status:'UNMAPPED',mandatory:true}]};
  const graph = describe(limited,{question:'测试'});
  const affected = [...graph.views.values()].find(x=>x.id==='rev');
  assert.equal(affected.status[0],'limited');
  assert.equal(affected.affected.length,2);
});

test('a supplement belongs to its company, old or partial results do not mark other companies done', () => {
  const multi = {...plan, proposal:{...plan.proposal, answer_items:[{item_id:'sales',company_ids:['X','Y']}]}};
  const nodeBoard = {
    versions:[{...version,status:'ANSWERED',inputRevision:2,proofId:'v2'}, version],
    pending:{itemId:'sales',companyId:'X',nodeId:'more'},
    supplements:[{itemId:'sales',companyId:'X',nodeId:'a',actionId:'find',sourceNodeId:'more',
      purpose:'年度归属',ancestorIds:['r'],children:[{nodeId:'more',question:'按年度拆分了吗？'}]}]
  };
  const {views} = describe(multi,{question:'对照',nodeBoard});
  const a = views.get(key('a'));
  assert.notEqual(a.status?.[0],'ready');
  assert.equal(a.latest[0].proofId,'v2');
  assert.equal(views.get(key('more','X')).pending.companyId,'X');
  assert.equal(views.has(key('more','Y')),false);
  assert.equal(views.get(views.get(key('more','X')).children[0]).type,'supplement');
  assert.equal(views.get(key('r')).related.length,1);
});

test('missing evidence points only to the questions that depend on it', () => {
  const other = {answer_item_id:'other',root_id:'r',nodes:[{id:'r',question:'另一问'}]};
  const missing = {...plan, proposal:{...plan.proposal, question_trees:[tree,other]},
    blocking:[{evidence_id:'base',reason:'上年资料缺失'}]};
  const {views} = describe(missing, {question:'两个问题'});
  const parent = views.get(key('r'));
  const gap = views.get(key('b')).children[0];
  assert.deepEqual(views.get(gap).affected,[key('b'),key('r')]);
  assert.deepEqual(parent.missing,[gap]);
  assert.equal(views.get(key('a')).missing.length,0);
  assert.equal(views.get(JSON.stringify(['other','r'])).missing.length,0);
  assert.equal(views.get(gap).status[1],'可选来源缺失');
});

test('a spent follow-up without new evidence stays visible and limited', () => {
  const row = {itemId:'sales',companyId:'X',nodeId:'a',sourceNodeId:'a',actionId:'find',purpose:'核对',
    status:'NO_HIT',sourceCount:0,sourceRanges:[],ancestorIds:['r'],children:[]};
  const {views} = describe(plan,{question:'单问',nodeBoard:{supplements:[row],versions:[]}});
  const found = [...views.values()].find(data => data.type==='supplement');
  assert.deepEqual(found.status,['limited','未取得新证据']);
  assert.equal(views.get(key('b')).related.length,0);
});

test('limited branches show the local reason without changing legacy statuses',()=>{
  const v={...version,status:'LIMITED',statusLabel:'引用未核准',hasConclusion:false,conclusion:'引用不匹配'};
  const graph=describe(plan,{nodeBoard:{versions:[v],supplements:[]}});
  const shown=window.ResearchTree.questionsOnly(graph,new Map([['a','已找到原文。']]),true);
  assert.deepEqual(shown.views.get(key('a')).status,['limited','引用未核准']);
  assert.equal(shown.views.get(key('a')).latest[0].conclusion,'引用不匹配');
});

test('a no-hit receipt closes the earlier gap without requiring a new source version', () => {
  const row = {itemId:'sales',companyId:'X',nodeId:'a',sourceNodeId:'a',actionId:'find',purpose:'核对',
    status:'NO_HIT',noNewEvidence:true,previousProofId:version.proofId,ancestorIds:['r'],children:[]};
  const closed = {...version, proofId:'v2', status:'LIMITED'};
  const {views} = describe(plan,{nodeBoard:{supplements:[row],versions:[closed, version]}});
  assert.deepEqual(views.get(key('a')).latest,[closed]);
  assert.deepEqual(views.get(key('a')).status,['limited','有限结论']);
  assert.equal(views.get(key('a')).nodeVersions.length,2);
});

test('an unresolved amount stays limited without hiding a verified sibling', () => {
  const partial = structuredClone(plan);
  Object.assign(partial.proposal.evidence_needs[1], {kind:'REPORTED_AMOUNT', mandatory:true});
  partial.evidence_status = [{evidence_id:'base', status:'AWAITING_C2'}];
  const {views} = describe(partial, {state:'PUBLISHED'});
  const [gap] = views.get(key('b')).missing;
  assert.deepEqual(views.get(gap)?.status, ['limited','未核定金额']);
  assert.deepEqual(views.get(key('r')).missing, [gap]);
  assert.deepEqual(views.get(key('a')).missing, []);
});

test('a zero denominator limits growth without reporting a missing source', () => {
  const source = structuredClone(plan);
  source.reviewed_execution.push({trace:{evidence_id:'base'}, need:{company_id:'X'},
    actual_reads:[{status:'UNAVAILABLE',failure_type:'ZERO_DENOMINATOR'}]});
  const {views} = describe(source, {});
  const [gap] = views.get(key('b')).missing;
  assert.deepEqual(views.get(gap).status, ['limited','分母为零，无法计算']);
});


test('one adaptive judgment uses the original question as its root without changing the source tree',()=>{
  const full=describe(plan,{question:'原问'});
  const shown=window.ResearchTree.questionsOnly(full,null,true);
  const root=shown.views.get('root');
  assert.equal(root.entry.id,'r');
  assert.equal(root.title,'原问');
  assert.deepEqual(root.children,[key('a'),key('b')]);
  assert.equal(shown.views.get(key('a')).parent,'root');
  assert.equal(shown.views.has(key('r')),false);
  assert.equal(full.views.get(key('a')).parent,key('r'));
  assert.deepEqual(window.ResearchTree.questionsOnly(full).views.get('root').children,[key('r')]);
});
