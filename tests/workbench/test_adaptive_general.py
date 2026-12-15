"""Replay public questions with fixed provider responses. Never contact a real service."""
from collections import Counter
from time import monotonic
import json
import pytest

from test_adaptive_research import setup, step, Q, replies, publication_view

RATE = '过去一个月利率走势如何，你可以从各方面分析一下之后大概率是会上升还是下降吗'
EMPTY_PLAN = dict(nodes=[dict(id='past',title='过去一个月利率如何变化？'),
                         dict(id='future',title='后续利率更可能上升还是下降？')],
                  unresolved=['缺少市场、利率品种和预测期限'],
                  actions=[dict(op='conclude',node=n,refs=[],text='没有取得对应资料') for n in ('past','future')],
                  next='write')
CONVERSION = '这个月网站整体转化率为什么下降？'
TOTALS = '期间,访客人数,下单人数,转化率(%)\n基期,1000,60,6\n本期,1000,40,4'
CHANNELS = '期间,渠道,访客人数,下单人数\n基期,甲,500,50\n基期,乙,500,10\n'
DETAILS = {'A':'本期,甲,250,25\n本期,乙,750,15','B':'本期,甲,500,30\n本期,乙,500,10','missing':''}


def replay(desk,body,task=None):
    start = monotonic()
    task = task or desk.create(body)
    choice_ms=round((monotonic()-start)*1000) if task.get('choice') else None
    branches = []
    while task['state'].get('pending'):
        assert len(branches)<8 and not task['subscription']['stop']
        task = step(desk,task)
        plan = task['state']['planning_tree'] or {}
        branches.append([n['id'] for tree in plan.get('proposal',{}).get('question_trees',[]) for n in tree['nodes']])
    diag = task['diagnostics']
    calls = [c for c in diag['calls'] if not c['cached']]
    keys = Counter((c['api'],c.get('sourceKey') or json.dumps(c.get('params'),sort_keys=True),
                    c.get('fields')) for c in calls)
    report = publication_view(desk.root,task['id']) if task.get('resultKind') else {}
    timing = diag['timing']
    print(json.dumps(dict(question=body['question'],tools=[c['api'] for c in calls],
        materials=[i['evidence']['label'] for i in report.get('citations',[])],branches=branches,
        paragraphs=[b['text'] for b in report.get('blocks',[])],rounds=len(diag['history']),
        repeated=sum(n-1 for n in keys.values()),firstMs=next((timing[k] for k in
        ('firstPreviewMs','firstPlanMs','firstProofMs','totalMs') if k in timing),choice_ms)),ensure_ascii=False))
    assert all(n==1 for n in keys.values())
    return task,report


def test_original_rate_failure(tmp_path):
    desk,body=setup(tmp_path,RATE,[EMPTY_PLAN])
    task,report=replay(desk,body)
    assert task['state']['status']=='WAITING_INPUT' and task['choice']['type']=='instrument'
    assert not task['diagnostics']['calls'] and task['subscription']['calls']==0 and not report
    assert task['study']['time']['start']<task['asOf']
    params=dict(code='curve',expectedRevision=task['revision'])
    with pytest.raises(ValueError,match='UNSUPPORTED'):
        desk.action(task['id'],'reply',dict(params,code='other',detail='随便'))
    answered=desk.action(task['id'],'reply',params)
    assert answered['question']==RATE and answered['study']==task['study']
    assert answered['resolution']['rate']==dict(terms=[1,10],market='中国国债',forecast=True,horizon='未来一个月')
    assert answered['state']['pending']['identity']['role']=='PLANNER'
    with pytest.raises(ValueError,match='STALE'):
        desk.action(task['id'],'reply',params)
    fixed=step(desk,answered)
    assert fixed['state']['pending']['identity']['role']=='ANALYSIS'
    assert [a['issues'] for a in fixed['diagnostics']['actions']]==[['BAD_REF'],['BAD_REF']]
    assert '缺少市场' in fixed['scopeNote']


def financial_packets():
    # The shared replay's second sentence says "当年" but S5 is the comparison year.
    first,second,writer=replies()
    writer['paragraphs'][1]=dict(node='b',text='2024年经营现金流为{S6}。',refs=['S6'])
    return [first,second,writer]


@pytest.mark.parametrize('question,packets,expected',[
    (Q,financial_packets(),['stock_basic','income','income','cashflow','cashflow']),
    ('盛美上海2024年股价走势如何？',[
        dict(nodes=[dict(id='p',title='股价')],actions=[dict(op='query',node='p',api='daily',ts_code='688082.SH',fields='close')]),
        dict(actions=[dict(op='conclude',node='p',text='股价回落',refs=['S1','S2'])],next='write'),
        dict(paragraphs=[dict(node='p',text='股价从{S1}降至{S2}。')])],['stock_basic','daily']),
    ('盛美上海2024年分产品收入如何？',[
        dict(nodes=[dict(id='p',title='产品')],actions=[dict(op='query',node='p',api='fina_mainbz',ts_code='688082.SH',
             fields='bz_sales',period='20241231',type='P')]),
        dict(actions=[dict(op='conclude',node='p',text='收入有明细',refs=['S1'])],next='write'),
        dict(paragraphs=[dict(node='p',text='产品营业收入为{S1}。')])],['stock_basic','fina_mainbz'])
],ids=['statements','quote','products'])
def test_preserved_routes(tmp_path,question,packets,expected):
    desk,body=setup(tmp_path,question,packets)
    task,report=replay(desk,body)
    assert [c['api'] for c in task['diagnostics']['calls']]==expected
    assert report['writerParagraphs'] and task['subscription']['calls']==3
    if question==Q:
        assert '20.00 %' in report['markdown'] and '2024年经营现金流为115.00 元' in report['markdown']


def test_no_infinite_repair_or_fabrication(tmp_path):
    desk,body=setup(tmp_path,'过去一个月中国10年期国债利率走势如何？',[EMPTY_PLAN,EMPTY_PLAN])
    task,report=replay(desk,body)
    assert report['resultKind']=='NO_MATERIAL' and task['subscription']['calls']==2
    assert not report['citations'] and '缺少市场' in report['markdown']


def test_general_does_not_load_stocks(tmp_path):
    desk,body=setup(tmp_path,CONVERSION,sender=lambda *_:pytest.fail('unrelated API'))
    task=desk.create(body)
    assert task['resolution']['kind']=='GENERAL' and not task.get('choice')
    assert task['years']==[] and not task['diagnostics']['calls']


CURVE_QUESTION='站在2025-04-30，过去一个月中国1年期与10年期国债走势和通胀如何？'
CURVE_PLAN=dict(nodes=[dict(id='trend',title='国债走势'),dict(id='macro',title='宏观数据')],
    actions=[dict(op='series',node='trend',api='yc_cb',term=i) for i in (1,10)]+[
        dict(op='series',node='macro',api='cn_cpi',start='2025-03',end='2025-03'),
        dict(op='series',node='macro',api='yc_cb',term=1)])


def curve_source(api,p,fields):
    if api=='yc_cb':
        assert p['curve_term'] in (1,10)
        return 'OK',[dict(ts_code='1001.CB',trade_date=d,curve_type='0',curve_term=p['curve_term'],
                        **{'yield':v}) for d,v in [(p['start_date'],1.2),(p['end_date'],1.4)]]
    assert api=='cn_cpi' and p['start_m']==p['end_m']=='202503'
    return 'OK',[dict(month='202503',published_on='2025-04-10',nt_yoy=-0.2),
                 dict(month='202503',published_on='2025-05-01',nt_yoy=99)]


@pytest.mark.parametrize('prefix',['假如现在是2025年4月30日','假设今天为2025-04-30'])
def test_hypothetical_cutoff_and_unnamed_curve_terms(tmp_path,prefix):
    question=prefix+'，只用当时已公开的信息，过去一个月中国国债收益率如何，接下来的一个月1年期和10年期利差如何变化？'
    packet=dict(nodes=[dict(id='curve',title='期限利差如何变化？')],
                actions=[dict(op='series',node='curve',api='yc_cb')])
    requested=[]
    def market(api,params,fields):
        requested.append((params['curve_term'],params['start_date'],params['end_date']))
        return curve_source(api,params,fields)
    desk,body=setup(tmp_path,question,[packet],sender=market)
    task=desk.create(body)
    assert task['study']['asOf']=='2025-04-30' and task['study']['historical']
    assert task['study']['time']['start']=='2025-03-30'
    task=step(desk,task)
    assert requested==[(1,'20250330','20250430'),(10,'20250330','20250430')]
    assert task['subscription']['calls']==1
    assert task['state']['pending']['identity']['role']=='ANALYSIS'
    assert all(a['refs'] and not a['issues'] for a in task['diagnostics']['actions'])


def test_same_study_maturities_macro_dates_and_reuse(tmp_path):
    desk,body=setup(tmp_path,CURVE_QUESTION,[CURVE_PLAN,dict(next='write'),
        dict(paragraphs=[dict(node='trend',text='1年期和10年期国债收益率分别上行{S3}和{S6}。'),
                         dict(node='macro',text='居民消费价格同比为{S7}。')])],sender=curve_source)
    task,report=replay(desk,body)
    assert task['study']['time']['start']=='2025-03-30' and task['resolution']['rate']['terms']==[1,10]
    calls=task['diagnostics']['calls']
    assert [c['api'] for c in calls if not c['cached']]==['yc_cb','yc_cb','cn_cpi']
    assert calls[-1]['cached'] and task['diagnostics']['actions'][-1]['refs']==['S1','S2','S3']
    assert report['writerParagraphs']==2 and '-0.20 %' in report['markdown'] and '99.00' not in report['markdown']


def test_partial_results_survive_out_of_scope_actions(tmp_path):
    bad=[dict(op='series',node='macro',api=api,**kw) for api,kw in [
        ('yc_cb',dict(term=30)),('yc_cb',dict(term=1,end='2025-05-01')),
        ('cn_cpi',dict(start='2020-01')),('sge_daily',{})]]
    desk,body=setup(tmp_path,CURVE_QUESTION,[dict(CURVE_PLAN,actions=bad+CURVE_PLAN['actions'][:1]),
        dict(next='write'),dict(paragraphs=[dict(node='trend',text='收益率上行{S3}。')])],sender=curve_source)
    task,report=replay(desk,body)
    assert len(task['diagnostics']['calls'])==1 and report['resultKind']=='LIMITED'
    assert all(a['issues']==['WRONG_SCOPE'] for a in task['diagnostics']['actions'][:4])
    assert '0.20 个百分点' in report['markdown'] and report['limitations'][0]['title']=='宏观数据'


def test_ask_horizon_after_collecting_once(tmp_path):
    desk,body=setup(tmp_path,'中国1年期国债过去一个月走势如何，未来会下降吗？',[
        dict(nodes=CURVE_PLAN['nodes'][:1],actions=CURVE_PLAN['actions'][:1]),dict(next='write'),
        dict(paragraphs=[dict(node='trend',text='收益率上行{S3}。')])],sender=curve_source)
    task=step(desk,desk.create(body))
    assert task['choice']['type']=='horizon' and len(task['diagnostics']['calls'])==1
    task=desk.action(task['id'],'reply',dict(code='other',detail='未来两周',expectedRevision=task['revision']))
    task,report=replay(desk,body,task)
    assert task['resolution']['rate']['horizon']=='未来两周'
    assert report['writerParagraphs']==1 and len(task['diagnostics']['calls'])==1


def with_files(tmp_path,files,packets,question=CONVERSION):
    from workbench.adaptive.materials import digest
    desk,body=setup(tmp_path,question,packets,source='local',sender=lambda *_:pytest.fail('unexpected network'))
    desk.public_transport=lambda *_a,**_kw:pytest.fail('unexpected public read')
    meta=[dict(name=name,sha256=digest(content),publishedOn=stamp) for name,content,stamp in files]
    body.update(materials=meta,shareMaterials=True,contents=[content for _,content,_ in files])
    body['grant']['scope'].update(materials=meta,shareMaterials=True)
    return desk,body


@pytest.mark.parametrize('case',['A','B','missing'])
def test_selected_tables_locators_and_partial_report(tmp_path,case):
    files=[('总表.csv',TOTALS,'')]
    if DETAILS[case]:
        files.append(('渠道.csv',CHANNELS+DETAILS[case],''))
    first=dict(nodes=[dict(id='rate',title='总转化率变化'),dict(id='mix',title='渠道变化')],
               actions=[dict(op='material',id='M1',node='rate',columns=['转化率(%)']),
                        dict(op='material',id='M2',node='mix')])
    second=dict(actions=[dict(op='conclude',node='rate',text='转化率下降',refs=['S1','S2'])],next='write')
    final=dict(paragraphs=[dict(node='rate',text='整体转化率从{S1}降至{S2}。')])
    if DETAILS[case]:
        for start in (3,7):
            second['actions'].append(dict(op='compute',node='mix',label='甲渠道转化率',unit='%',
                code='def ratio(buyers, visitors): return buyers / visitors * 100',
                inputs=dict(buyers='S'+str(start+1),visitors='S'+str(start))))
        final['paragraphs'].append(dict(node='mix',text='甲渠道访客从{S3}变为{S7}，转化率从{S11}变为{S12}。'))
    else:
        second['actions'].append(dict(op='gap',node='mix',text='缺少渠道访客和下单人数，无法区分客群变化与渠道内下滑。'))
    desk,body=with_files(tmp_path,files,[first,second,final])
    task,report=replay(desk,body)
    assert not task['diagnostics']['calls'] and not task['companies']
    assert '6.00 %' in report['markdown'] and '4.00 %' in report['markdown']
    sources=[r['evidence'] for r in report['citations'] if r['evidence'].get('materialId')]
    assert sources[0]['document']=='总表.csv' and sources[0]['row']==2 and sources[0]['column']==4
    if DETAILS[case]:
        assert {p['document'] for p in sources}=={'总表.csv','渠道.csv'}
        assert report['writerParagraphs']==2
        assert ('变为10.00 %' if case=='A' else '变为6.00 %') in report['markdown']
        assert any(p.get('row')==4 and p['field']=='访客人数' and p['item']=='渠道 甲' for p in sources)
    else:
        assert report['resultKind']=='LIMITED' and '缺少渠道访客' in report['markdown']


def test_document_versions_bound_to_grant(tmp_path):
    files=[('旧版.txt','办事规则\n申请对象为在校生。','2024-01-01'),
           ('新版.md','办事规则\n申请对象扩展至应届毕业生。','2025-01-01'),
           ('未来.txt','申请对象已再次扩大。','2026-01-01')]
    first=dict(nodes=[dict(id='people',title='适用对象')],actions=[
        dict(op='material',id='M'+str(i),node='people',keywords=['申请对象']) for i in (1,2,3)])
    packets=[first,dict(next='write'),dict(paragraphs=[
        dict(node='people',text='申请对象从在校生扩展至应届毕业生。',refs=['S1','S2'])])]
    desk,body=with_files(tmp_path,files,packets,'截至2025年4月30日，两版办事指南的适用对象如何变化？')
    for changes in [dict(contents=['改写','替换','内容']),dict(shareMaterials=False)]:
        with pytest.raises(ValueError,match='INVALID_RESEARCH_MATERIAL'):
            desk.create(dict(body,**changes))
    task=desk.create(body)
    assert '申请对象扩展' not in json.dumps(task,ensure_ascii=False)
    task,r=replay(desk,body,task)
    assert task['diagnostics']['actions'][-1]['issues']==['LATE']
    assert r['writerParagraphs']==1
    assert [(c['evidence']['versionDate'],c['evidence']['row']) for c in r['citations']]==[('2024-01-01',2),('2025-01-01',2)]
    assert '再次扩大' not in r['markdown']


@pytest.mark.parametrize('failure,expected',[
    ('disabled','SEARCH_DISABLED'),('denied','DENIED'),('empty','NO_RESULTS'),('unreadable','NO_ORIGINAL'),
    ('ok','PUBLISHED'),('local','LOCAL')])
def test_topic_search_without_ticker(tmp_path,monkeypatch,failure,expected):
    from workbench.adaptive.public_read import SEARCH
    monkeypatch.delenv('TAVILY_API_KEY',raising=False)
    if failure!='disabled':
        monkeypatch.setenv('TAVILY_API_KEY','offline')
    packets=[dict(nodes=[dict(id='p',title='适用对象')],
        actions=[dict(op='search',channel='web',node='p',keywords=['办事指南'])],next='write'),
        dict(actions=[dict(op='open',node='p',id='R1')],next='write'),
        dict(paragraphs=[dict(node='p',text='指南适用于在校生。',refs=['S1'])])]
    desk,body=setup(tmp_path,'办事指南适用于哪些人？',packets,source='local' if failure=='local' else 'public',
                    sender=lambda *_:pytest.fail('should not query stocks'))
    def transport(url,data,**kwargs):
        if url==SEARCH:
            assert data['query']=='办事指南'
            if failure=='denied':
                raise ValueError('DENIED')
            return url,json.dumps(dict(results=[] if failure=='empty' else [
                dict(title='指南',content='搜索摘要不能引用',url='https://sample.example/rule')])).encode()
        if failure=='unreadable':
            raise ValueError('NO_ORIGINAL')
        return url,'<p>本次公布的办事指南适用于符合条件的在校生。</p>'.encode()
    desk.public_transport=transport
    task,report=replay(desk,body)
    if failure=='ok':
        assert report['resultKind']==expected and report['citations'][0]['evidence']['row']==1
    else:
        assert task['diagnostics']['actions'][-1]['issues']==[expected]
        assert not report['citations']
    assert '搜索摘要不能引用' not in report['markdown']
    if failure in ('local','disabled'):
        assert not task['diagnostics']['calls']


def test_official_topic_search_needs_original(tmp_path):
    from workbench.adaptive.releases import HOME
    def source(url,*args,**kwargs):
        if url==HOME+'index.html':
            return url,'<a href="./202503/t20250302_1.html">服务业调查</a>'.encode()
        return url,'<meta name="PubDate" content="2025/03/02"><p>本次服务业调查范围包含交通运输和邮政服务。</p>'.encode()
    packets=[dict(nodes=[dict(id='n',title='调查范围')],actions=[
        dict(op='search',channel='nbs',keywords=['服务业'],node='n')],next='write'),
        dict(actions=[dict(op='open',node='n',id='R1')],next='write'),
        dict(paragraphs=[dict(node='n',text='服务业调查覆盖邮政服务。',refs=['S1'])])]
    desk,body=setup(tmp_path,'截至2025年4月30日，服务业调查覆盖范围？',packets)
    desk.public_transport=source
    task,report=replay(desk,body)
    assert report['writerParagraphs']==1 and report['citations'][0]['evidence']['publisher']=='国家统计局'
    assert not task['diagnostics']['actions'][0]['refs']


def test_correct_oversized_request_before_publishing(tmp_path):
    rows='期间,访客人数\n'+'\n'.join(f'时期{i},{i}' for i in range(100))
    read=dict(op='material',id='M1',node='n')
    desk,body=with_files(tmp_path,[('访客.csv',rows,'')],[
        dict(nodes=[dict(id='n',title='访客')],actions=[read],next='write'),
        dict(actions=[dict(read,startRow=2,endRow=3)],next='write'),
        dict(paragraphs=[dict(node='n',text='访客量从{S1}升至{S2}。')])])
    task,r=replay(desk,body)
    assert r['writerParagraphs']==1 and task['subscription']['calls']==3
    assert task['diagnostics']['actions'][0]['issues']==['TOO_MANY_CELLS']
    assert not r['limitations']


@pytest.mark.parametrize('q',[
    '美国10年期国债收益率与美国CPI走势如何？','美国政策利率近期有变化吗？','日本CPI最近怎么走？'])
def test_foreign_questions_cannot_substitute_domestic_series(tmp_path,q):
    from workbench.adaptive.series import capabilities
    desk,body=setup(tmp_path,q)
    task=desk.create(body)
    assert not capabilities(task['study'],task['resolution']) and not task['diagnostics']['calls']


def test_empty_receipt_corrects_once_then_real_evidence_flows_to_writer(tmp_path):
    packets=[EMPTY_PLAN,CURVE_PLAN,dict(next='write'),
             dict(paragraphs=[dict(node='trend',text='1年期国债收益率从{S1}升至{S2}。')])]
    desk,body=setup(tmp_path,CURVE_QUESTION,packets,sender=curve_source)
    task,report=replay(desk,body)
    assert report['writerParagraphs']==1 and len(task['diagnostics']['history'])==4
    assert [a['issues'] for a in task['diagnostics']['actions'][:2]]==[['BAD_REF'],['BAD_REF']]
    assert all(c['api']!='stock_basic' for c in task['diagnostics']['calls'])


def test_user_clarifies_after_unrelated_macro_query(tmp_path):
    plan=dict(CURVE_PLAN,actions=CURVE_PLAN['actions'][2:3])
    desk,body=setup(tmp_path,'截至2025年4月30日，过去一个月利率走势和CPI如何？',[
        plan,dict(actions=CURVE_PLAN['actions'][:1],next='write'),
        dict(paragraphs=[dict(node='macro',text='居民消费价格同比为{S1}。'),
                         dict(node='trend',text='收益率变化为{S4}。')])],sender=curve_source)
    task=step(desk,desk.create(body))
    assert task['choice']['type']=='instrument' and [c['api'] for c in task['diagnostics']['calls']]==['cn_cpi']
    task=desk.action(task['id'],'reply',dict(code='other',detail='中国1年期国债',expectedRevision=task['revision']))
    task,r=replay(desk,body,task)
    assert [c['api'] for c in task['diagnostics']['calls']]==['cn_cpi','yc_cb']
    assert r['writerParagraphs']==2


def test_unresolved_explanation_survives_partial_write(tmp_path):
    first=dict(CURVE_PLAN,actions=CURVE_PLAN['actions'][:1],unresolved=['缺少通胀数据，无法核实实际利率走势'])
    desk,body=setup(tmp_path,CURVE_QUESTION,[first,dict(next='write'),
        dict(paragraphs=[dict(node='trend',text='收益率上行{S3}。')])],sender=curve_source)
    task,r=replay(desk,body)
    assert r['writerParagraphs']==1 and r['resultKind']=='LIMITED'
    assert '缺少通胀数据' in task['scopeNote']
    assert any(item['title']=='宏观数据' and '缺少通胀数据' in item['text'] for item in r['limitations'])


def test_explicit_locality_and_country(tmp_path):
    from workbench.adaptive.series import capabilities
    for question in ('中国1年期和10年期国债过去一月如何变化，未来两周呢？','中国十年期国债，展望未来一周'):
        desk,body=setup(tmp_path,question)
        task=desk.create(body)
        assert not task.get('choice') and not task['diagnostics']['calls']
        assert 'yc_cb' in capabilities(task['study'],task['resolution'])
    desk,body=setup(tmp_path,CURVE_QUESTION,source='local')
    task=desk.create(body)
    assert not capabilities(task['study'],task['resolution']) and not task['diagnostics']['calls']
