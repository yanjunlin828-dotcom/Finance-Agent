const test = require('node:test');
const assert = require('node:assert/strict');
global.window = {};
require('../../docs/designs/context_pipeline/workflow-board/research-start.js');
const {prepare} = window.ResearchStart;

const fastTerms = {model:'gpt-6.1-terra', serviceTier:'priority', maximumCalls:14, totalSeconds:3600, automaticRetry:false};
const settings = {
  candidateSubscription:{fastTerms, terms:{model:'gpt-6.2-sol'}},
  companies:[
    {id:'002371.SZ', name:'北方华创', aliases:['NAURA'], localYears:[2024]},
    {id:'688072.SH', name:'拓荆科技', localYears:[2024]},
    {id:'688082.SH', name:'盛美上海', aliases:['ACMR Shanghai'], localYears:[2024]},
    {id:'000001.SZ', name:'平安银行', publicOnly:true, localYears:[]}
  ],
  years:[2023,2024], asOf:'2025-04-30'
};

test('an overnight tab refreshes the date without duplicating a pending submission', () => {
  const {needsRefresh,pendingId}=window.ResearchStart;
  const discovery={version:3,createdOn:'2026-12-13'};
  const initial={...settings,discovery};
  const next={...settings,discovery:{...discovery,createdOn:'2026-12-14'}};
  const now=new Date(2026,11,14,0,1);
  assert.equal(needsRefresh(initial,now),true);
  assert.equal(needsRefresh(next,now),false);
  assert.equal(needsRefresh(settings,now),false);
  const q='公司去年业绩如何？';
  const prev={id:'x',bodyKey:JSON.stringify(prepare(initial,q).payload)};
  assert.equal(pendingId(prev,prepare(next,q).payload),'x');
  assert.equal(pendingId(prev,prepare(next,q,true).payload),undefined);
  assert.equal(pendingId(prev,prepare(next,q+' 再看前年').payload),undefined);
});

test('v3 keeps discovery open and binds the original question, date and boundaries', () => {
  const discovery = {version:3, createdOn:'2026-12-13', market:'CN', maximumRequests:32};
  for (const question of ['比亚迪去年盈利如何', '比较北方华创与比亚迪', '002594.SZ', '银行股表现如何', '黄金最近如何', '宏观走势']) {
    const {payload} = prepare({...settings, discovery}, question);
    assert.equal(payload?.mode, 'adaptive');
    assert.deepEqual(payload.grant.scope, {question, sourceMode:'public', discovery});
    assert.equal(payload.grant.scopeVersion, 3);
    assert.equal(payload.companies, undefined);
  }
  assert.equal(prepare({...settings, discovery},'比亚迪去年盈利如何',true).payload.grant.scope.sourceMode,'local');
  assert.ok(prepare({...settings, discovery}, '  ').error);
});

test('v2 baseline explicitly reproduces the lost comparison and catalog barrier', () => {
  assert.ok(prepare(settings, '比亚迪去年盈利如何').error);
  assert.deepEqual(prepare(settings, '比较北方华创与比亚迪').payload.companies,['002371.SZ']);
});

test('a single question searches the catalog and binds only the named issuers to this Fast grant', () => {
  const question = '比较 naura 和 688082.SH 的盈利，北方华创的增长如何？';
  const {payload} = prepare(settings, '  '+question+'  ', false);
  const scope = {question, companies:['002371.SZ','688082.SH'], years:[2023,2024], asOf:'2025-04-30', sourceMode:'public'};
  assert.deepEqual(payload, {mode:'candidate-subscription', ...scope, grant:{...fastTerms, scope, confirmed:true}});
  assert.deepEqual(prepare(settings, '000001 的净利润').payload.companies, ['000001.SZ']);
  assert.deepEqual(prepare(settings, '盛美上海做什么？', true).payload.companies, ['688082.SH']);
  assert.equal(prepare(settings, '盛美上海做什么？', true).payload.sourceMode, 'local');
});

test('unknown subjects, excess companies or unavailable Fast cannot silently spend against another scope', () => {
  for (const text of ['谁的利润更高？', '600519.SH 与盛美上海比较', '北方华创、盛美上海、拓荆科技和平安银行情况如何？']) {
    assert.ok(prepare(settings, text).error);
    assert.ok(!prepare(settings, text).payload);
  }
  assert.ok(prepare(settings, '平安银行做什么？', true).error);
  assert.ok(prepare({...settings, candidateSubscription:null}, '北方华创做什么？').error);
  assert.ok(prepare({...settings, candidateSubscription:{terms:settings.candidateSubscription.terms}}, '北方华创做什么？').error);
});

test('an industry question uses the registered sample, while a named issuer takes precedence', () => {
  const catalog = {...settings, groups:[{terms:['半导体设备'], companies:['002371.SZ','688072.SH','688082.SH']}]};
  assert.deepEqual(prepare(catalog,'半导体设备行业盈利表现如何？').payload.companies, ['002371.SZ','688072.SH','688082.SH']);
  assert.deepEqual(prepare(catalog,'北方华创的半导体设备有哪些？').payload.companies, ['002371.SZ']);
});


test('task attachments require consent, store only their digest in the grant and isolate resubmissions', async () => {
  const api=window.ResearchStart;
  const makeFile=text=>({name:'渠道.csv',size:40,arrayBuffer:async()=>new TextEncoder().encode(text).buffer});
  const select=(text,authorized)=>api.readFiles([makeFile(text)],['2025-01-01'],authorized);
  await assert.rejects(select('渠道,人数',false), /确认/);
  await assert.rejects(api.readFiles([{size:300000}],[],true), /256/);
  const a=await select('渠道,人数\n用户样例,42',true);
  const b=await select('渠道,人数\n用户样例,99',true);
  const request=data=>prepare({...settings,discovery:{version:3}},'转化率如何？',true,data.materials).payload;
  const pending={id:'assigned',bodyKey:JSON.stringify(request(a))};
  assert.ok(request(a).grant.scope.shareMaterials);
  assert.equal(request(a).grant.scope.materials[0].publishedOn,'2025-01-01');
  assert.doesNotMatch(pending.bodyKey,/用户样例/);
  assert.equal(api.pendingId(pending,request(a)),'assigned');
  assert.equal(api.pendingId(pending,request(b)),undefined);
  assert.equal(api.pendingId(pending,request({})),undefined);
});