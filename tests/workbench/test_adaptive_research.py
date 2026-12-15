"""Replay v3 through the actual desk and subscription journal without sending network requests."""
from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
from uuid import uuid4

import pytest

from workbench.adaptive import functions, market, scope
from workbench.candidate_subscription import CandidateSubscription, FAST_CONFIG
from workbench.research import ResearchDesk
from workbench.report import publication_view

Q = '比亚迪 2024 年归母净利润增长了吗，经营现金流有没有跟上？'
BYD = '002594.SZ'
DIRECTORY = [dict(ts_code=BYD,name='比亚迪'),dict(ts_code='002371.SZ',name='北方华创'),
             dict(ts_code='688082.SH',name='盛美上海'),dict(ts_code='600519.SH',name='贵州茅台')]
PERIODS = ['20231231','20241231']


def fixture(api,p,fields):
    if api=='stock_basic':
        return 'OK',DIRECTORY
    if api=='daily':
        return 'OK',[dict(ts_code=p['ts_code'],trade_date=d,close=c) for d,c in [('20240102',23.5),('20241231',22)]]
    row = dict(ts_code=p['ts_code'],end_date=p['period'],report_type='1',ann_date='20250301',f_ann_date='20250302')
    pos=PERIODS.index(p['period'])
    if api=='fina_mainbz':
        return 'OK',[dict(row,bz_item=n,bz_code='P',curr_type='CNY',bz_sales=a) for n,a in [('产品',300),('设备',200),('配件',100)]]
    return 'OK',[dict(row,n_income_attr_p=[100,120][pos],n_cashflow_act=[110,115][pos],total_assets=500)]


def result(packet):
    raw=json.dumps(packet,ensure_ascii=False)
    usage=dict(input_tokens=10,output_tokens=10,total_tokens=20)
    message=dict(type='message',role='assistant',status='completed',content=[dict(type='output_text',text=raw)])
    return dict(raw_text=raw,usage=usage,response=dict(status='completed',model=FAST_CONFIG.model,service_tier='priority',
                                                        usage=usage,output=[message]))


def replies():
    yield dict(nodes=[dict(id='a',title='归母净利润如何变化？'),dict(id='b',title='经营现金流如何变化？')],
        actions=[dict(op='query',node=n,api=api,ts_code=BYD,periods=PERIODS,fields=f) for n,api,f in
                 [('a','income','n_income_attr_p'),('b','cashflow','n_cashflow_act')]],next='review')
    yield dict(actions=[dict(node='a',op='conclude',refs=['S4'],text='利润上升。')],next='write')
    yield dict(paragraphs=[dict(node='a',text='比亚迪的归母净利润增长了{S4}。',refs=['S4']),
                            dict(node='b',text='当年经营活动现金流量净额为{S5}。',refs=['S5'])])


def subscription(sender):
    return CandidateSubscription(fixture_catalog={'registration_sha256':'1'*64,'models':[dict(slug=FAST_CONFIG.model)]},
                                 fixture_sender=sender)


def setup(tmp_path, question=Q, packets=None, source='public', sender=fixture):
    stream=iter(packets or replies())
    sub=subscription(lambda _:result(next(stream)))
    desk=ResearchDesk(tmp_path,subscription=sub,market_sender=sender)
    desk.options=lambda:dict(companies=[])
    desk._filings=lambda:[]
    sid=uuid4().hex
    spec=dict(question=question,sourceMode=source,discovery=scope.offer())
    grant=dict(sub.offer()['fastTerms'],scope=spec,scopeVersion=3,submissionId=sid,confirmed=True)
    return desk,dict(mode='adaptive',**spec,submissionId=sid,grant=grant)


def step(desk,task):
    return desk.action(task['id'],'subscription-step',dict(request_id=task['state']['pending']['request_id']))


def run(desk,body):
    task=desk.create(body)
    for _ in range(6):
        if task['subscription']['stop']:
            break
        task=step(desk,task)
    return task


@pytest.mark.parametrize('q,kind,codes',[
    ('比亚迪去年净利润','COMPANY',[BYD]),('002594.SZ 财报','COMPANY',[BYD]),
    ('对比北方华创和比亚迪','COMPANY',['002371.SZ',BYD]),('银行股表现','INDUSTRY',[]),
    ('黄金走势','GOLD',[]),('宏观走势如何','MACRO',[]),('国债利率','BOND',[])])
def test_scope(tmp_path,q,kind,codes):
    desk,b=setup(tmp_path,q)
    t=desk.create(b)
    assert t['companies']==codes and t['resolution']['kind']==kind
    assert t['subscription']['calls']==0 and t==desk.create(b)
    if '去年' in q:
        assert t['years']==[int(scope.offer()['createdOn'][:4])-1]
    if not codes:
        assert not t['diagnostics']['calls']


def test_boundaries(tmp_path):
    desk,b=setup(tmp_path,'站在2025-04-30，比亚迪去年利润如何？')
    with pytest.raises(ValueError,match='AUTHORIZATION'):
        desk.create(dict(b,question='另一个任务'))
    t=desk.create(b)
    assert t['years']==[2024] and t['asOf']=='2025-04-30'
    assert t['study']['historical']
    desk,b=setup(tmp_path,source='local',sender=lambda *_:pytest.fail('local mode requested remote data'))
    t=run(desk,b)
    assert t['diagnostics']['calls']==[] and not t['companies']


@pytest.mark.parametrize('title', ['比亚迪 2024 盈利与现金流', {'invalid': True}])
def test_optional_history_title_does_not_change_question_or_calls(tmp_path, title):
    from workbench.adaptive.engine import catalog
    packets = list(replies())
    packets[0]['shortTitle'] = title
    desk, body = setup(tmp_path, packets=packets)
    initial = desk.create(body)
    assert initial['title'] != Q and '比亚迪' in initial['title']
    assert initial['subscription']['calls'] == 0
    task = run(desk, body)
    assert task['state']['status'] == 'PUBLISHED'
    reopened = desk.snapshot(task['id'])
    assert reopened['question'] == reopened['study']['question'] == Q
    assert reopened['title'] == (title if isinstance(title,str) else initial['title'])
    report = publication_view(tmp_path, task['id'])
    assert report['displayTitle'] == reopened['title'] and report['question'] == Q
    assert catalog(tmp_path) == []  # a replay never enters the live history
    assert [x['role'] for x in task['diagnostics']['history']] == ['PLANNER','ANALYSIS','WRITER']


def test_replay_partial_and_reopen(tmp_path):
    def partial(api,p,fields):
        if api=='cashflow' and p['period']==PERIODS[0]:
            return 'EMPTY',[]
        return fixture(api,p,fields)
    desk,b=setup(tmp_path,sender=partial)
    task=run(desk,b)
    assert task['state']['status']=='PUBLISHED'
    assert task['resultKind']=='LIMITED'
    assert [x['role'] for x in task['diagnostics']['history']]==['PLANNER','ANALYSIS','WRITER']
    report=publication_view(tmp_path,task['id'])
    assert '20.00 %' in report['markdown'] and '115.00 元' in report['markdown']
    assert '002594.SZ 2023 经营活动现金流量净额' in report['limitations'][0]['text']
    assert report['writerParagraphs']==2
    original = {k:report['citations'][n-1]['evidence']['value'] for k,n in report['citations'][0]['inputs'].items()}
    assert original==dict(before='100',after='120')
    assert task==desk.create(b)==desk.snapshot(task['id'])
    assert len(task['diagnostics']['calls'])==5
    with pytest.raises(ValueError,match='STALE'):
        desk.action(task['id'],'subscription-step',dict(request_id=task['diagnostics']['history'][0]['id']))


def test_outcome_unknown_is_never_resent(tmp_path):
    desk,b=setup(tmp_path)
    def unknown(_):
        raise TimeoutError()
    desk.subscription.sender=unknown
    task=run(desk,b)
    assert task['subscription']['recovery']['state']=='UNKNOWN'
    with pytest.raises(ValueError,match='STALE'):
        step(desk,task)
    assert desk.create(b)['subscription']['calls']==1


def test_material_without_writer_receipt_does_not_count_as_written(tmp_path):
    desk,b=setup(tmp_path,packets=list(replies())[:2])
    task=run(desk,b)
    assert task['subscription']['calls']==3 and len(task['diagnostics']['history'])==2
    assert task['subscription']['recovery']['state']=='UNKNOWN'
    assert not (tmp_path/'storage/workbench_adaptive'/task['id']/'report.json').exists()


FETCH="""def fetch_products(query, code, periods):
    return [query("fina_mainbz", ts_code=code, period=p, type="P",
              fields="ts_code,end_date,bz_code,bz_item,bz_sales,curr_type") for p in periods]"""


def test_fetch_compute_replay_and_repair(tmp_path):
    args=dict(code='688082.SH',periods=PERIODS)
    action=dict(op='fetch',node='products',code=FETCH,args=args)
    packets=[dict(nodes=[dict(id='products',title='分产品')],actions=[dict(action,code=FETCH.replace('bz_sales','bad'))]),
        dict(actions=[action,action]),dict(actions=[
            dict(op='compute',node='products',code='def total(a,b): return a+b',inputs=dict(a='S2',b='S3'),label='合计')],next='write'),
        dict(paragraphs=[dict(text='两类产品合计{S13}。',refs=['S13'])])]
    desk,b=setup(tmp_path,'盛美上海2023–2024年分产品收入',packets)
    t=run(desk,b)
    d=t['diagnostics']
    assert d['actions'][0]['issues']==['BAD_QUERY']
    assert sum(not x['cached'] for x in d['calls'] if x['api']=='fina_mainbz')==2
    assert sum(x['cached'] for x in d['calls'])==2
    assert d['actions'][-1]['refs']==['S13']
    report=publication_view(tmp_path,t['id'])
    proof=report['citations'][0]['evidence']
    assert proof['value']=='300' and proof['formula']=='a + b'
    inputs={c['ref']:c['evidence'] for c in report['citations']}
    assert functions.calculate(proof['code'],proof['inputs'],inputs)['value']==proof['value']
    assert len(functions.queries(FETCH,args))==2


@pytest.mark.parametrize('code',[
    'def f(query,x):\n while True: pass',
    'def f(query,x): return open(x)',
    "def f(query,x): return [query('income',ts_code=p) for p in x]",
    'def f(query,x): return query.__globals__'])
def test_block_bad_function(code):
    with pytest.raises(ValueError):
        functions.queries(code,dict(x=['x']*100))


def test_same_request_is_shared_wrong_or_late_are_not_adopted(tmp_path):
    desk,b=setup(tmp_path)
    def wrong(api,p,fields):
        return 'OK',[dict(ts_code=c,ann_date=d,end_date=p['period'],report_type='1',n_income_attr_p=9)
                    for c,d in [('000001.SZ','20250301'),(BYD,'20991231')]]
    state={'resolution':{'companies':[dict(code=BYD)]}}
    book=market.Market(tmp_path,scope.mandate(b),state,sender=wrong)
    q=book.prepare('income',BYD,'n_income_attr_p',period=2024)
    with ThreadPoolExecutor(2) as pool:
        results=list(pool.map(lambda node:book.execute(q,node),['a','b']))
    assert results==[([],['WRONG_SCOPE','LATE'])]*2
    assert sum(not x['cached'] for x in book.calls)==1
    with pytest.raises(ValueError,match='WRONG_SCOPE'):
        book.prepare('income','000001.SZ','n_income_attr_p',period=2024)


def test_preview_shows_one_complete_node_before_next_is_finished():
    from workbench.adaptive.engine import PlanningPreview
    preview=PlanningPreview('x'*64)
    preview.observe('response.output_text.delta','{"nodes":[{"id":"a","title":"收入增长吗？"},{"id":"b",',lambda x:True)
    assert [q['item_id'] for q in preview.snapshot()['proposal']['answer_items']]==['a']
    preview.observe('response.output_text.delta','"title":"利润呢？"}]}',lambda x:True)
    assert len(preview.snapshot()['proposal']['answer_items'])==2


def test_stream_keeps_parentage_and_does_not_expose_action_payloads():
    from workbench.adaptive.engine import PlanningPreview
    preview=PlanningPreview('p')
    preview.observe('response.output_text.delta','{"nodes":[{"id":"b","parent":"a","title":"子问"},',lambda x:True)
    assert not preview.snapshot()['proposal']['answer_items']
    preview.observe('response.output_text.delta','{"id":"a","title":"母问"}]}',lambda x:True)
    frame=preview.snapshot()
    assert [q['item_id'] for q in frame['proposal']['answer_items']]==['a']
    nodes=frame['proposal']['question_trees'][0]['nodes']
    assert next(n for n in nodes if n['id']=='a')['child_ids']==['b']
    assert 'actions' not in frame


def test_batch_progress_tracks_each_source_then_ready_siblings_and_parent(tmp_path):
    packets=list(replies())
    for row in packets[0]['nodes']:
        row['parent']='group'
    packets[0]['nodes'].append(dict(id='group',title='是否同步增长？'))
    packets[1]['actions'].append(dict(op='conclude',node='b',text='现金流增加。',refs=['S5']))
    packets[1]['next']='review'
    observed=[]
    def source(api,p,fields):
        if api!='stock_basic':
            stream=next(iter(desk.live_plans.values()))
            frame=stream.snapshot()
            assert 'request' not in frame and 'ts_code' not in str(frame)
            observed.append((api,frame['activity'].copy()))
        return fixture(api,p,fields)
    desk,b=setup(tmp_path,packets=packets,sender=source)
    t=step(desk,desk.create(b))
    assert ('income',{'a':'collect'}) in observed
    assert ('cashflow',{'a':'collected','b':'collect'}) in observed
    assert set(t['nodeBoard']['analysisNodes'])=={'a','b'}
    assert not desk.live_plans
    t=step(desk,t)
    assert t['nodeBoard']['analysisNodes']==['group']
    assert t['subscription']['calls']==2 and not desk.live_plans


def test_followup_collection_stream_includes_new_branch_before_tool_returns(tmp_path):
    packets=list(replies())
    packets[0]['actions']=packets[0]['actions'][:1]
    packets[1]=dict(nodes=[dict(id='extra',parent='a',title='现金流如何变化？')],
                    actions=[dict(op='query',node='extra',api='cashflow',ts_code=BYD,
                                  periods=PERIODS,fields='n_cashflow_act')],next='review')
    previews=[]
    def source(api,p,fields):
        if api=='cashflow':
            previews.append(next(iter(desk.live_plans.values())).snapshot())
        return fixture(api,p,fields)
    desk,b=setup(tmp_path,packets=packets,sender=source)
    t=step(desk,step(desk,desk.create(b)))
    assert previews[0]['activity']=={'extra':'collect'}
    tree=next(r for r in previews[0]['proposal']['question_trees'] if r['root_id']=='a')
    assert tree['nodes'][0]['child_ids']==['extra']
    assert 'extra' in t['nodeBoard']['analysisNodes'] and 'a' not in t['nodeBoard']['analysisNodes']


@pytest.mark.parametrize('base',[0,-10])
def test_new_company_nonpositive_baseline_retains_difference(tmp_path,base):
    def source(api,p,fields):
        if api=='stock_basic':
            return fixture(api,p,fields)
        return 'OK',[dict(ts_code=p['ts_code'],end_date=p['period'],report_type='1',ann_date='20250301',
                          n_income_attr_p=base if p['period']==PERIODS[0] else 50)]
    packets=[dict(nodes=[dict(id='a',title='归母利润')],actions=[
        dict(op='query',node='a',api='income',ts_code='600519.SH',periods=PERIODS,fields='n_income_attr_p')]),
        dict(next='write'),dict(paragraphs=[dict(node='a',text='归母净利润从{S1}变为{S2}，增加{S3}。')])]
    desk,b=setup(tmp_path,'贵州茅台2024年盈利变化',packets,sender=source)
    t=run(desk,b)
    report=publication_view(tmp_path,t['id'])
    assert t['companies']==['600519.SH']
    assert len(t['state']['planning_tree']['reviewed_execution'])==3
    assert '%' not in report['markdown'] and report['citations'][2]['evidence']['value']==str(50-base)


def test_denied_endpoint_suppressed_and_sibling_continues(tmp_path):
    def source(api,p,fields):
        return ('DENIED',[]) if api=='cashflow' else fixture(api,p,fields)
    packets=list(replies())
    packets[1]['actions'].append(packets[0]['actions'][1])
    desk,b=setup(tmp_path,packets=packets,sender=source)
    t=run(desk,b)
    assert len([a for a in t['diagnostics']['calls'] if a['api']=='cashflow'])==1
    report=publication_view(tmp_path,t['id'])
    assert report['writerParagraphs']==1 and '接口未获授权' in report['markdown'] and '20.00 %' in report['markdown']


def test_daily_span_compact_dates_and_real_calculation(tmp_path):
    q='盛美上海 2024 年 1 月 2 日至 2024 年 12 月 31 日股价走势如何？'
    packets=[dict(nodes=[dict(id='a',title='区间股价')],actions=[
        dict(op='query',node='a',api='daily',ts_code='688082.SH',fields='close')]),
        dict(actions=[dict(op='compute',node='a',inputs=dict(first='S1',last='S2'),label='首尾复算',unit='%',
                           code='def change(first,last): return (last-first)/first*100')],next='write'),
        dict(paragraphs=[dict(node='a',text='2024年1月2日至12月31日的区间内，股价从{S1}降至{S2}，涨跌幅为{S5}。')])]
    desk,b=setup(tmp_path,q,packets)
    task=run(desk,b)
    assert task['study']['time']['start']=='2024-01-02'
    report=publication_view(tmp_path,task['id'])
    assert report['writerParagraphs']==1 and report['functions'][0]['kind']=='compute'
    assert report['resultKind']=='PUBLISHED' and '-6.38 %' in report['markdown']


def test_scope_failure_and_bad_code_do_not_discard_profit(tmp_path):
    packets=list(replies())
    packets[0]['actions'] += [
        dict(op='fetch',node='b',args={'code':'600519.SH','periods':PERIODS},code=FETCH),
        dict(op='fetch',node='b',args={},code='def f(query):\n while True: pass')]
    packets[2]['paragraphs'][1]['text']='2024年经营现金流为{S5}。'
    desk,b=setup(tmp_path,packets=packets)
    task=run(desk,b)
    assert [a['issues'] for a in task['diagnostics']['actions'][2:4]]==[['WRONG_SCOPE'],['BAD_FUNCTION']]
    report=publication_view(tmp_path,task['id'])
    assert '20.00 %' in report['markdown'] and '2024年经营现金流为110.00' not in report['markdown']
    assert '115.00 元' in report['markdown']
    assert not [c for c in task['diagnostics']['calls'] if c['api']=='fina_mainbz']


def test_catalog_and_recovery_without_a_live_account(tmp_path):
    from workbench.adaptive.engine import catalog
    desk,b=setup(tmp_path)
    t=run(desk,b)
    assert catalog(tmp_path)==[]
    assert ResearchDesk(tmp_path).snapshot(t['id'])['resultKind']==t['resultKind']
    assert publication_view(tmp_path,t['id'])['executionMode']=='SUBSCRIPTION_FIXTURE'


def test_yesterday_cutoff_cannot_use_undated_product_table(tmp_path):
    desk,b=setup(tmp_path,'截至2025-04-30，盛美上海2024年的收入构成')
    book=market.Market(tmp_path,scope.mandate(b),dict(resolution=dict(companies=[dict(code='688082.SH')])),sender=fixture)
    assert book.execute(book.prepare('fina_mainbz','688082.SH','bz_sales',period=2024),'a')==([],['UNDATED'])


def test_ahead_of_deadline_no_network_after_stop(tmp_path):
    desk,b=setup(tmp_path)
    book=market.Market(tmp_path,scope.mandate(b),{},sender=lambda *_:pytest.fail('unexpected network'),stopped=lambda:True)
    assert book.directory()['status']=='STOP' and book.calls==[]


def test_local_report_excerpt_no_external_request(tmp_path):
    pages=tmp_path/'fixture.jsonl'
    pages.write_text(json.dumps(dict(pdf_page=3,normalized_text='主要产品\n设备甲与设备乙。')),encoding='utf8')
    packets=[dict(nodes=[dict(id='a',title='主要产品')],actions=[
        dict(op='document',node='a',ts_code='688082.SH',keywords=['主要产品'])]),
        dict(next='write'),dict(paragraphs=[dict(node='a',text='主要产品为设备甲与设备乙。',refs=['S1'])])]
    desk,b=setup(tmp_path,'盛美上海主要产品有哪些？',packets,source='local',sender=lambda *_:pytest.fail('network'))
    desk.options=lambda:dict(companies=[dict(id='688082.SH',name='盛美上海',localYears=[2024])])
    desk._filings=lambda:[dict(status='READY',manifest=dict(ts_code='688082.SH',document_id='report',sha256='a'*64,
                    published_on='2025-04-01',reporting_period='2024'),snapshot=dict(pages_path='fixture.jsonl'))]
    t=run(desk,b)
    assert t['years']==[2024] and t['diagnostics']['calls']==[]
    r=publication_view(tmp_path,t['id'])
    assert r['citations'][0]['evidence']['row']==3 and '设备甲' in r['markdown']


def test_ambiguous_subject_is_confirmed_once_before_any_model_call(tmp_path):
    def sender(api,p,fields):
        assert api=='stock_basic'
        return 'OK',[dict(ts_code=c,name='同名样本') for c in ('600123.SH','000123.SZ')]
    desk,b=setup(tmp_path,'同名样本的营收',sender=sender)
    t=desk.create(b)
    assert t['choice']['name']=='同名样本' and t['subscription']['calls']==0 and t['state']['status']=='WAITING_INPUT'
    reply=dict(code='600123.SH',expectedRevision=t['revision'])
    with pytest.raises(ValueError,match='UNSUPPORTED'):
        desk.action(t['id'],'reply',dict(reply,code=BYD))
    t=desk.action(t['id'],'reply',reply)
    assert t['companies']==['600123.SH'] and t['resolution']['version']==2
    assert t['state']['pending']['identity']['role']=='PLANNER'
    with pytest.raises(ValueError,match='STALE'):
        desk.action(t['id'],'reply',reply)


def test_parent_gets_turn_after_child_decision_without_new_reads(tmp_path):
    packets=list(replies())
    packets[0]['nodes'][0]['parent']='root'
    packets[0]['nodes'].append(dict(id='root',title='公司盈利变化'))
    packets[1]['next']='review'
    packets.insert(2,dict(actions=[dict(op='conclude',node='root',text='盈利上升。',refs=['S4'])],next='write'))
    desk,b=setup(tmp_path,packets=packets)
    task=run(desk,b)
    history=task['diagnostics']['history']
    assert [r['role'] for r in history]==['PLANNER','ANALYSIS','ANALYSIS','WRITER']
    assert len(task['diagnostics']['calls'])==5
    timing=task['diagnostics']['timing']
    assert [r['phase'] for r in history]==['PLANNER','ANALYSIS','SUMMARY','WRITER']
    assert set(timing['modelByPhaseMs'])=={'PLANNER','ANALYSIS','SUMMARY','WRITER'}
    assert timing['sourceCalls']==5 and not timing['reuseCalls']
    assert timing['totalMs']>=timing['firstProofMs']>=timing['firstPlanMs']
    assert timing['modelMs']==sum(x['milliseconds'] for x in history)
    assert task['diagnostics']['actions'][-1]['refs']==['S4']
    assert not task['diagnostics']['actions'][-1]['issues']


def test_failure_is_per_request_and_wrong_node_sentence_does_not_replace_answer(tmp_path):
    packets=list(replies())
    packets[1]['actions'].append(packets[0]['actions'][1])
    packets[2]['paragraphs']=[dict(node='a',text='比亚迪利润增长{S4}。错误的利润金额为{S5}。')]
    def source(api,p,fields):
        if api=='cashflow' and p['period']==PERIODS[0]:
            raise TimeoutError()
        return fixture(api,p,fields)
    desk,b=setup(tmp_path,packets=packets,sender=source)
    task=run(desk,b)
    report=publication_view(tmp_path,task['id'])
    assert len([c for c in task['diagnostics']['calls'] if not c['cached'] and c['api']=='cashflow'])==2
    assert '错误的利润' not in report['markdown'] and '20.00 %' in report['markdown']
    assert '115.00 元' in report['markdown'] and report['resultKind']=='LIMITED'


def test_authorized_local_report_cache_by_date_integrity_and_page(tmp_path,monkeypatch):
    from hashlib import sha256
    from workbench.adaptive import filings,documents
    blob=b'%PDF-fake'
    digest=sha256(blob).hexdigest()
    doc=dict(document_id='cninfo-demo',ts_code=BYD,reporting_period=2024,published_on='2025-04-01',
             sha256=digest,source_url='https://static.cninfo.com.cn/finalpage/2025-04-01/123.PDF')
    company=dict(name='比亚迪',code=BYD,issuer='比亚迪股份有限公司')
    pages={2:'主要产品\n主要产品包括汽车及电池等。'}
    filings.register(tmp_path,company,doc,blob,pages,'2025-04-30')
    assert not list(filings.available(tmp_path,'2025-03-31'))
    entry,=filings.available(tmp_path,'2025-04-01')
    broken=filings.directory(tmp_path)/(digest+'.pages.json')
    broken.write_bytes(b'{}')
    def restore(pdf):
        assert pdf==blob
        return pages
    monkeypatch.setattr(documents,'pdf_pages',restore)
    packets=[dict(nodes=[dict(id='a',title='主要产品')],actions=[
        dict(op='document',node='a',year=2024,ts_code=BYD,keywords=['主要产品'])]),dict(next='write'),
        dict(paragraphs=[dict(node='a',text='比亚迪的主要产品有汽车和电池。',refs=['S1'])])]
    desk,b=setup(tmp_path,'比亚迪主要产品有哪些？',packets,source='local',sender=lambda *_:pytest.fail('network'))
    t=run(desk,b)
    assert t['companies']==[BYD] and t['years']==[2024] and not t['diagnostics']['calls']
    report=publication_view(tmp_path,t['id'])
    assert report['citations'][0]['evidence']['row']==2
    assert filings.read(tmp_path,entry,lambda *_:pytest.fail('parsed twice'))==pages
    (filings.directory(tmp_path)/(digest+'.pdf')).write_bytes(b'replaced')
    with pytest.raises(ValueError,match='UNVERIFIED'):
        filings.read(tmp_path,entry,restore)
