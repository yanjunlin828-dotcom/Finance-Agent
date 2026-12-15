"""Public desk replay. Only market, document and model responses are synthetic."""
import json

from test_adaptive_general import curve_source
from test_adaptive_research import BYD, publication_view, result, run, setup, step
from workbench.adaptive.releases import HOME


def test_diagnostics_distinguish_post_analysis_edit_from_missing_evidence(tmp_path):
    packets = [
        dict(nodes=[dict(id='profit', title='利润如何？')],
             actions=[dict(node='profit', op='query', ts_code=BYD, api='income',
                           period=2024, fields='n_income_attr_p')]),
        dict(actions=[dict(node='profit', op='conclude', refs=['S1'], text='有盈利。')], next='write'),
        dict(paragraphs=[dict(node='profit', refs=['S1'],
                              text='归母净利润为{S1}。需求可能改善；另一种可能是出口推动了增长。')])]
    desk, body = setup(tmp_path, '比亚迪2024年利润如何？', packets)
    task = run(desk, body)
    history = task['diagnostics']['history']
    assert [h['decision'] for h in history] == ['review', 'ready_to_write', 'published']
    assert history[1]['visible']['profit']['facts'] == ['S1']
    assert history[1]['changes']['decided'] == ['profit']
    assert history[2]['edits'] == [dict(node='profit', sentence=2, rule='cause_without_source')]
    assert 'edits' not in publication_view(tmp_path, task['id'])


def test_diagnostics_identify_bad_amount_and_wrong_period_without_dropping_good_sentences(tmp_path):
    packets=[dict(nodes=[dict(id='p',title='盈利')],actions=[
        dict(op='query',node='p',api='income',ts_code=BYD,period=2024,fields='n_income_attr_p')]),
        dict(next='write'),dict(paragraphs=[dict(node='p',refs=['S1'],
             text='2024年归母净利润为{S1}。归母净利润为999元。2023年归母净利润为{S1}。')])]
    desk,body=setup(tmp_path,'比亚迪2024年利润如何？',packets)
    task=run(desk,body)
    assert [e['rule'] for e in task['diagnostics']['history'][-1]['edits']]==['literal_number','wrong_period']
    report=publication_view(tmp_path,task['id'])
    assert '120.00 元' in report['markdown'] and '999元' not in report['markdown']


def prices_source(url, *args, **kwargs):
    if url==HOME+'index.html':
        return url, '<a href="./202504/t20250410_1.html">2025年3月份工业品价格</a>'.encode()
    assert url.endswith('t20250410_1.html')
    return url, ('<meta name="PubDate" content="2025/04/10">'
                 '<p>该月工业品价格降幅扩大，消费品和生产端的方向不同。</p>').encode()


def recorded_task(tmp_path, question, packets, transport=prices_source, market=curve_source):
    desk, body=setup(tmp_path, question, packets, sender=market)
    desk.public_transport=transport
    inputs=[]
    stream=iter(packets)
    def respond(request):
        inputs.append(json.loads(request['input'][0]['content'][0]['text']))
        return result(next(stream))
    desk.subscription.sender=respond
    return desk,body,inputs


QUESTION='站在2025年4月30日，中国1年期国债过去一个月变化如何，物价能否解释？'


def price_plan():
    return dict(nodes=[dict(id='root',title='预期如何？'),
                       dict(id='curve',parent='root',title='利率走势？'),
                       dict(id='prices',parent='root',title='物价信号是否一致？')],
                actions=[dict(op='series',api='yc_cb',term=1,node='curve'),
                         dict(op='series',api='cn_cpi',start='202503',end='202503',node='prices'),
                         dict(op='search',channel='nbs',keywords=['工业品价格'],node='prices')])


def decide(node,text,*refs):
    return dict(op='conclude',node=node,text=text,refs=list(refs))


def test_new_original_must_reach_the_leaf_before_its_parent_can_write(tmp_path):
    packets=[price_plan(),
             dict(actions=[dict(op='open',node='prices',id='R1'),
                           decide('prices','消费端偏弱。','S4'),decide('curve','利率上升。','S3'),
                           decide('root','价格走弱。','S4','S3')],next='write'),
             dict(actions=[decide('prices','价格信号分化。','S4','S5')],next='write'),
             dict(actions=[decide('root','价格分化，利率上升。','S3','S4','S5')],next='write'),
             dict(paragraphs=[dict(node='root',refs=['S3','S4','S5'],text='价格分化，利率上升。')])]
    desk,body,inputs=recorded_task(tmp_path,QUESTION,packets)
    task=step(desk,step(desk,desk.create(body)))
    assert task['nodeBoard']['analysisNodes']==['prices']
    assert task['diagnostics']['agenda']['unreviewed']=={'prices':['S5']}
    assert task['diagnostics']['agenda']['decided']==['curve']
    task=step(desk,task)
    leaf=inputs[2]
    assert '降幅扩大' in leaf['facts']['S5']['value']
    assert leaf['nodes']['prices']['provisional']['text']=='消费端偏弱。'
    assert 'value' not in leaf['facts']['S4'] and 'S1' not in leaf['facts']
    task=step(desk,task)
    assert {v['node']:v['adopted'] for v in inputs[3]['childResults']['root']}=={
        'curve':['S3'],'prices':['S4','S5']}
    assert not any('value' in v for v in inputs[3]['facts'].values())
    task=step(desk,task)
    assert '价格分化' in publication_view(tmp_path,task['id'])['markdown']
    assert sum(c['api']=='yc_cb' for c in task['diagnostics']['calls'])==1


def test_supplement_preserves_accepted_parent_when_child_decision_is_unchanged(tmp_path):
    plan=price_plan()
    search=plan['actions'].pop()
    old=decide('prices','消费价格偏弱。','S4')
    packets=[plan,
             dict(actions=[old,decide('curve','利率上升。','S3'),
                           decide('root','利率上升，消费价格偏弱。','S3','S4'),search],next='review'),
             dict(actions=[dict(op='open',node='prices',id='R1')],next='write'),
             dict(actions=[dict(old,reviewReason='工业品价格不能替代消费价格。')],next='write'),
             dict(paragraphs=[dict(node='root',refs=['S3','S4'],text='利率上升，消费价格偏弱。')])]
    desk,body,inputs=recorded_task(tmp_path,QUESTION,packets)
    task=run(desk,body)
    assert [h['role'] for h in task['diagnostics']['history']]==['PLANNER']+['ANALYSIS']*3+['WRITER']
    assert inputs[3]['nodes']['prices']['provisional']['refs']==['S4']
    assert inputs[4]['nodes']['root']['adopted']==['S3','S4']
    check=task['diagnostics']['history'][3]['reviews']['prices']
    assert check['unused']==['S5'] and '不能替代' in check['reason']
    assert task['resultKind']=='PUBLISHED'


def test_last_round_does_not_pass_unreviewed_claims_to_writer(tmp_path):
    plan=price_plan()
    search=plan['actions'].pop()
    def source(url,*args,**kwargs):
        if url.endswith('index.html'):
            return url,''.join(f'<a href="./202504/t20250410_{i}.html">工业品价格样本{i}</a>'
                               for i in range(1,5)).encode()
        return prices_source(url)
    packets=[plan]+[dict(actions=[dict(search,keywords=[f'工业品价格样本{i}'])])
                    for i in [4,3,2,1]]
    packets.extend([
        dict(actions=[dict(op='open',node='prices',id='R4',keywords=['工业品价格']),
                      decide('prices','已经确认所有价格都走弱。','S4'),
                      decide('curve','收益率上升。','S3')],next='write'),
        dict(paragraphs=[dict(node='curve',text='区间内收益率上升。',refs=['S3']),
                         dict(node='prices',text='所有价格均走弱。',refs=['S5'])])])
    desk,body,inputs=recorded_task(tmp_path,QUESTION,packets,source)
    task=desk.create(body)
    for _ in packets:
        task=step(desk,task)
    assert task['diagnostics']['history'][-2]['decision']=='round_limit'
    assert 'S5' not in inputs[-1]['facts'] and 'S4' in inputs[-1]['facts']
    assert 'provisional' not in inputs[-1]['nodes']['prices']
    report=publication_view(tmp_path,task['id'])
    assert '区间内收益率上升' in report['markdown'] and '所有价格' not in report['markdown']
    assert '尚未核对' in report['markdown'] and task['resultKind']=='LIMITED'


def test_independent_topics_share_limited_results_without_breaking_series_or_intersections(tmp_path):
    def directory(url,*args,**kwargs):
        assert url==HOME+'index.html'
        return url,(''.join(f'<a href="./20250{i}/t20250{i}28_1.html">2025年{i}月采购经理指数</a>'
                            for i in range(1,6))+
                    '<a href="./202504/t20250416_2.html">一季度国民经济开局良好</a>').encode()
    def search(node,*words,**opts):
        return dict(op='search',channel='nbs',keywords=list(words),node=node,limit=2,**opts)
    plan=dict(nodes=[dict(id=k,title=k) for k in ('mixed','series','both')],actions=[
        search('mixed','采购经理指数','国民经济'),
        search('series','采购经理指数'),
        search('both','采购经理指数','3月',match='all')])
    desk,body,inputs=recorded_task(tmp_path,QUESTION,[plan,dict(next='write')],directory)
    task=step(desk,step(desk,desk.create(body)))
    def titles(node):
        return [c['title'] for c in inputs[1]['linksOnly'].values() if c['node']==node]
    assert titles('mixed')==['2025年4月采购经理指数','一季度国民经济开局良好']
    assert titles('series')==['2025年4月采购经理指数','2025年3月采购经理指数']
    assert titles('both')==['2025年3月采购经理指数']
    assert not inputs[1]['facts'] and task['diagnostics']['history'][0]['decision']=='read_original'


def bulletin_source(url,*args,**kwargs):
    if url==HOME+'index.html':
        return url,(''.join(f'<a href="./20250{m+1}/t20250{m+1}10_{m}.html">'
                            f'2025年{m}月份居民消费价格</a>' for m in (1,2,3,4))).encode()
    m=int(url[-6])
    assert m<=3, 'future publication must not be fetched'
    return url,(f'<title>2025年{m}月份居民消费价格</title>'
                f'<meta name="PubDate" content="2025/0{m+1}/10">'
                f'<p>{m}月份，全国居民消费价格同比下降0.{m}%。</p>').encode()


def undated(api,params,fields):
    assert api=='cn_cpi'
    return 'OK',[dict(month='202503',nt_yoy=99)]


def test_cutoff_separates_not_due_from_missing_published_original(tmp_path):
    plan=dict(nodes=[dict(id='p',title='物价')],actions=[
        dict(op='series',api='cn_cpi',node='p',start='202502',end='202504')])
    for missing in (False,True):
        def source(url,*args,**kwargs):
            if missing and url.endswith('_3.html'):
                raise ValueError('NO_ORIGINAL')
            return bulletin_source(url)
        desk,body,inputs=recorded_task(tmp_path/str(missing),QUESTION,[plan,dict(next='write')],source,undated)
        task=step(desk,step(desk,desk.create(body)))
        status=inputs[1]['releaseStatus']['p']['cn_cpi']
        assert status['notReleased']==['202504']
        assert status['missing']==(['202503'] if missing else [])
        assert ('INCOMPLETE_RELEASE' in task['diagnostics']['actions'][0]['issues'])==missing
        assert not any(p.get('period')=='202504' for p in inputs[1]['facts'].values())
        if not missing:
            assert 'gaps' not in inputs[1] and status['latest']=='202503'


def test_same_archive_bytes_back_both_cells_and_excerpts_without_redownloading(tmp_path):
    hits=[]
    def get(url,*args,**kwargs):
        hits.append(url)
        return bulletin_source(url)
    plan=dict(nodes=[dict(id='p',title='物价')],actions=[
        dict(op='series',api='cn_cpi',node='p',start='202503',end='202503'),
        dict(op='search',node='p',channel='nbs',keywords=['居民消费价格'])])
    packets=[plan,dict(actions=[dict(op='open',node='p',id='R1')],next='write'),
             dict(paragraphs=[dict(node='p',text='居民消费价格同比为{S1}。原文也显示价格回落。',refs=['S2'])])]
    desk,body,inputs=recorded_task(tmp_path,QUESTION,packets,get,undated)
    task=run(desk,body)
    assert hits==[HOME+'index.html',HOME+'202504/t20250410_3.html']
    proofs=[v['evidence'] for v in publication_view(tmp_path,task['id'])['citations']]
    assert {p['api'] for p in proofs}=={'nbs','web'} and proofs[0]['sha256']==proofs[1]['sha256']
    assert task['diagnostics']['calls'][-1]['cached']


def test_short_market_question_uses_two_published_months_and_allows_an_explicit_extension(tmp_path):
    plan=dict(nodes=[dict(id='p',title='物价')],
              actions=[dict(op='series',api='cn_cpi',node='p')])
    expand=dict(actions=[dict(op='series',api='cn_cpi',node='p',start='202501',end='202503')])
    desk,body,inputs=recorded_task(tmp_path,QUESTION,[plan,expand,dict(next='write')],bulletin_source,undated)
    task=step(desk,desk.create(body))
    def months(task):
        return [c['url'][-6] for c in task['diagnostics']['calls']
                if c['api']=='nbs_release' and not c['cached']]
    assert months(task)==['3','2']
    task=step(desk,task)
    assert months(task)==['3','2','1']
    task=step(desk,task)
    assert {p['period'] for p in inputs[2]['facts'].values() if p.get('value') and len(p['period'])==6}=={
        '202501','202502','202503'}


def test_wrong_search_channel_corrects_only_affected_node_after_other_branch_succeeds(tmp_path,monkeypatch):
    monkeypatch.delenv('TAVILY_API_KEY',raising=False)
    plan=price_plan()
    plan['actions']=plan['actions'][:1]
    search=price_plan()['actions'][-1]
    packets=[plan,
             dict(actions=[decide('curve','利率上升。','S3'),dict(search,channel='chinabond')],next='write'),
             dict(actions=[search],next='write'),
             dict(actions=[dict(op='open',node='prices',id='R1')],next='write'),
             dict(actions=[decide('prices','工业品价格回落。','S4'),
                           decide('root','工业品价格回落。','S4')],next='write'),
             dict(paragraphs=[dict(node='root',text='工业品价格回落。',refs=['S4'])])]
    desk,body,inputs=recorded_task(tmp_path,QUESTION,packets)
    task=step(desk,step(desk,desk.create(body)))
    attempt=next(a for a in task['diagnostics']['actions'] if a['request']['op']=='search')
    assert attempt['issues']==['UNSUPPORTED_SEARCH']
    assert attempt['reads']==[]
    assert task['nodeBoard']['analysisNodes']==['prices']
    assert set(inputs[0]['searchChannels'])=={'nbs'} and 'yc_cb' in inputs[0]['seriesLimits']
    for _ in range(4):
        task=step(desk,task)
    assert inputs[2]['corrections']['prices']['channels']==['nbs']
    assert not inputs[2]['facts']
    assert 'gaps' not in inputs[4]
    assert task['resultKind']=='PUBLISHED'
    assert [c['api'] for c in task['diagnostics']['calls']]==['yc_cb','nbs_index','original']


def test_timeout_offers_different_permitted_channel_without_reissuing_request(tmp_path,monkeypatch):
    monkeypatch.setenv('TAVILY_API_KEY','offline')
    plan=price_plan()
    plan['actions']=plan['actions'][:1]
    visits=[]
    def transport(url,*args,**kwargs):
        visits.append(url)
        if url==HOME+'index.html':
            raise TimeoutError()
        raise AssertionError(url)
    search=dict(op='search',node='prices',channel='nbs',keywords=['物价'])
    packets=[plan,dict(actions=[decide('curve','利率上升。','S3'),search],next='write'),
             dict(actions=[search,dict(op='gap',node='prices',text='没有可靠的价格原文。')],next='write'),
             dict(actions=[decide('root','利率上升，物价影响无法确认。','S3')],next='write'),
             dict(paragraphs=[dict(node='curve',text='利率上升。',refs=['S3'])])]
    desk,body,inputs=recorded_task(tmp_path,QUESTION,packets,transport)
    task=run(desk,body)
    assert inputs[2]['corrections']['prices']['channels']==['web']
    assert inputs[2]['corrections']['prices']['issue']=='TIMEOUT'
    assert visits==[HOME+'index.html'] and 'corrections' not in inputs[3]
    assert task['resultKind']=='LIMITED'


def test_calculation_can_be_used_directly_but_cannot_be_silently_ignored(tmp_path):
    plan=dict(nodes=[dict(id='curve',title='收益率变化')],
              actions=[dict(op='series',api='yc_cb',term=1,node='curve')])
    calc=dict(node='curve',op='compute',code='def relative(a,b): return (b/a-1)*100',
              inputs=dict(a='S1',b='S2'),label='相对变动',unit='%')
    for exact in (True,False):
        judgment=(decide('curve','相对变动为{S4}。','S4') if exact
                  else decide('curve','只能确认首日数值。','S1'))
        packets=[plan,dict(actions=[calc,judgment],next='write')]
        desk,body,inputs=recorded_task(tmp_path/str(exact),QUESTION,packets)
        task=step(desk,step(desk,desk.create(body)))
        assert task['diagnostics']['actions'][-2]['refs']==['S4']
        assert task['state']['pending']['identity']['role']==('WRITER' if exact else 'ANALYSIS')
        if not exact:
            assert task['diagnostics']['agenda']['unreviewed']=={'curve':['S4']}


def test_two_new_leaves_share_one_review_and_repeated_open_does_not_loop(tmp_path):
    plan=price_plan()
    plan['actions'].append(dict(op='search',channel='nbs',keywords=['工业品价格'],node='curve'))
    reads=[dict(op='open',node=node,id=rid) for node,rid in [('prices','R1'),('curve','R2')]]
    replies=[decide('curve','收益率上升。','S3'),decide('prices','消费价格偏弱。','S4')]
    packets=[plan,dict(actions=reads+replies,next='write'),
             dict(actions=reads+[replies[0],decide('prices','工业品价格回落。','S5'),
                                 decide('root','利率上升，工业品价格回落。','S3','S5')],next='write'),
             dict(paragraphs=[dict(node='root',text='工业品价格回落。',refs=['S5'])])]
    desk,body,inputs=recorded_task(tmp_path,QUESTION,packets)
    task=run(desk,body)
    assert inputs[2]['agenda']['unreviewed']=={'curve':['S5'],'prices':['S5']}
    assert task['subscription']['calls']==4 and task['resultKind']=='PUBLISHED'
    assert sum(not c['cached'] and c['api']=='original' for c in task['diagnostics']['calls'])==1
    assert task['diagnostics']['history'][2]['reviews']['prices']['reason']=='已采纳'
    assert not task['diagnostics']['agenda']['unreviewed']
