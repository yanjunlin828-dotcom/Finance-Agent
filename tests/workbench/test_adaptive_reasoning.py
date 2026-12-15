"""Exercise the real action loop with deterministic, evidence-dependent responses."""
import json
import pytest

from workbench.adaptive import engine, methods, review
from workbench.adaptive.documents import propagate_conflicts
from workbench.adaptive.signals import mix
from test_adaptive_general import TOTALS, CHANNELS, DETAILS, with_files, curve_source
from test_adaptive_research import setup, step, publication_view


def state_of(desk,task):
    return json.loads((engine.folder(desk.root,task['id'])/'state.json').read_text('utf-8'))


def pending(desk,task):
    return json.loads(state_of(desk,task)['pending']['messages'][1]['content'])


def test_direct_quote_does_not_expand(tmp_path):
    plan=dict(nodes=[dict(id='price',title='收盘价')],actions=[
        dict(node='price',op='query',api='daily',ts_code='688082.SH',fields='close',trade_date='20241231')])
    desk,body=setup(tmp_path,'盛美上海2024年12月31日的收盘价是多少？',[plan,
        dict(next='write',actions=[dict(op='conclude',node='price',text='收盘价为{S1}。',refs=['S1'])]),
        dict(paragraphs=[dict(node='price',text='收盘价为{S1}。')])])
    task=desk.create(body)
    info=pending(desk,task)
    assert set(info['methods'])=={'returns'} and list(info['catalog'])==['daily']
    for _ in range(3):
        task=step(desk,task)
    assert task['state']['status']=='PUBLISHED' and len(state_of(desk,task)['nodes'])==1
    assert task['subscription']['calls']==3 and len(task['diagnostics']['calls'])==2


@pytest.mark.parametrize('q,expected',[
    ('为什么比亚迪的利润和经营现金流背离？',{'compare','explain','statements'}),
    ('未来一个月中国1年期和10年期国债收益率怎么走？',{'compare','explain','outlook','curve','macro'}),
    ('同一份制度的两版条款为何变化？',{'compare','explain','versions'}),
    ('两个校区的到课率为什么有差距？',{'compare','explain','mix'}),
])
def test_guides_are_selected_by_purpose(tmp_path,q,expected):
    desk,body=with_files(tmp_path,[('登记.txt','公开样例','')],[],q)
    task=desk.create(body)
    info=pending(desk,task)
    assert set(info['methods'])==expected and not info['sources'] and not info.get('seriesLimits')
    assert info['methodVersion']==methods.VERSION
    assert task['subscription']['calls']==0


def test_curve_direction_reacts_only_to_comparable_terms(tmp_path):
    def source(api,p,fields):
        status,rows=curve_source(api,p,fields)
        if p['curve_term']==10:
            rows[1]['yield']=1.0
        return status,rows
    q='过去一个月中国1年期和10年期国债收益率为何变化？'
    first=dict(nodes=[dict(id='r',title='利率如何变化？'),dict(id='trend',title='期限间有分化吗？',
        parent='r',weakens='长短端同步',impact='检验共同因素',needs=[
            dict(op='series',api='yc_cb',term=term) for term in (1,10)])])
    for sender,driver in [(source,'opposite'),(curve_source,None)]:
        desk,body=setup(tmp_path,q,[first],sender=sender)
        task=step(desk,desk.create(body))
        info=pending(desk,task)
        assert info['nodes']['trend']['weakens']=='长短端同步'
        assert len(task['diagnostics']['calls'])==2 and info['agenda']['ready']==['trend']
        assert [v['driver'] for v in info.get('signals',[])]==([driver] if driver else [])


def grouped_plan():
    return dict(nodes=[dict(id='root',title='下降如何解释？'),
        dict(id='total',title='总体下降多少？',parent='root',needs=[dict(op='material',id='M1')]),
        dict(id='groups',title='是构成变化还是内部变化？',parent='root',
             weakens='权重稳定即可削弱构成解释',impact='区分两类可能',needs=[dict(op='material',id='M2')])])


@pytest.mark.parametrize('case,driver,follow',[
    ('A','composition','入口'),('B','within','漏斗')])
def test_same_plan_different_data_different_investigation(tmp_path,case,driver,follow):
    files=[('汇总.csv',TOTALS,''),('分组.csv',CHANNELS+DETAILS[case],''),
           ('入口.txt','流量入口构成发生变化。',''),('漏斗.txt','结算环节通过率发生变化。','')]
    stream=[grouped_plan()]
    desk,body=with_files(tmp_path,files,stream)
    task=step(desk,desk.create(body))
    info=pending(desk,task)
    assert 'planAdvice' in info  # root plus siblings is still shallow
    signal,=info['signals']
    assert signal['driver']==driver and set(signal['refs'])|set(signal['results'].values())==set(info['facts'])
    assert signal['contributions']==({'composition':'-2','within':'0'} if case=='A' else {'composition':'0','within':'-2'})
    selected='M3' if signal['driver']=='composition' else 'M4'
    stream.extend([
        dict(nodes=[dict(id='extra',parent='groups',title=signal['question'],basedOn=signal['refs'],reason='需要查证差异')],
             actions=[dict(op='conclude',node='total',text='整体下降。',refs=['S3','S6']),
                      dict(op='material',node='extra',id=selected)],next='write'),
        dict(actions=[dict(op='conclude',node='extra',text='已确认'+follow+'变化。',refs=['S17'])],next='write'),
        dict(actions=[dict(op='conclude',node='groups',text='与'+follow+'变化一致。',refs=['S17','S7'])],next='write'),
        dict(actions=[dict(op='conclude',node='root',text='重点核对'+follow+'。',refs=['S3','S6','S17'])],next='write'),
        dict(paragraphs=[dict(node='root',text='整体从{S3}降至{S6}。应继续排查'+follow+'。',refs=['S17'])])])
    task=step(desk,task)
    assert pending(desk,task)['agenda']['ready']==['extra']
    task=step(desk,task)
    info=pending(desk,task)
    assert info['agenda']['summarize']==['groups']
    assert info['childResults']['groups'][0]['adopted']==['S17']
    assert 'value' not in info['facts']['S17'] and 'S3' not in info['facts']
    task=step(desk,task)
    info=pending(desk,task)
    assert info['agenda']['summarize']==['root'] and set(info['facts'])=={'S3','S6','S7','S17'}
    assert all('value' not in f for f in info['facts'].values())
    task=step(desk,step(desk,task))
    report=publication_view(tmp_path,task['id'])
    assert follow in report['markdown'] and report['writerParagraphs']==1
    summary=state_of(desk,task)['history'][-2]
    assert not summary['rawFacts'] and set(summary['childResults']['root'])=={'total','groups'}
    assert not task['diagnostics']['calls']
    assert [a['request']['id'] for a in task['diagnostics']['actions'] if a['request']['op']=='material']==['M1','M2',selected]


def test_missing_breakdown_keeps_history_and_exposes_limit(tmp_path):
    plan=grouped_plan()
    plan['nodes'][2].pop('needs')
    stream=[plan,dict(actions=[dict(op='compute',node='total',label='降幅',inputs=dict(a='S3',b='S6'),
                                    code='def decline(a,b): return a-b'),
                              dict(op='gap',node='groups',text='缺少分组的分子和分母，无法判断原因。')],next='write'),
        dict(actions=[dict(op='conclude',node='total',refs=['S3','S6','S7'],text='下降。'),
                      dict(op='conclude',node='root',refs=['S3','S6','S7'],text='下降，缺少分组数据。')],next='write'),
        dict(paragraphs=[dict(node='root',text='转化率从{S3}降至{S6}，下降{S7}。缺少分组数据，无法确定原因。')])]
    desk,body=with_files(tmp_path,[('统计.csv',TOTALS,'')],stream)
    task=step(desk,desk.create(body))
    assert 'signals' not in pending(desk,task)
    task=step(desk,task)
    assert pending(desk,task)['gaps']['是构成变化还是内部变化？']
    assert pending(desk,task)['facts']['S7']['unit']=='个百分点'
    task=step(desk,step(desk,task))
    report=publication_view(tmp_path,task['id'])
    assert report['resultKind']=='LIMITED' and '4.00 %' in report['markdown']
    assert '缺少分组' in report['markdown'] and '下降2.00 个百分点' in report['markdown']


def decision(node,*refs):
    return dict(op='conclude',node=node,refs=list(refs),text='已核对。')


def test_changed_branch_reopens_only_its_path(tmp_path):
    files=[('甲.csv','期间,下单人数\n基期,50\n本期,30',''),
           ('乙.csv','期间,下单人数\n基期,10\n本期,10',''),
           ('甲漏斗.csv','期间,发起结算人数\n基期,100\n本期,60','')]
    plan=dict(nodes=[dict(id='root',title='哪里发生了变化？'),
                     dict(id='a',parent='root',title='甲的下单人数变化？'),
                     dict(id='b',parent='root',title='乙的下单人数变化？')],
              actions=[dict(op='material',node=k,id=m) for k,m in [('a','M1'),('b','M2')]])
    stream=[plan,dict(actions=[decision('a','S1','S2'),decision('b','S3','S4')],next='write'),
            dict(nodes=[dict(id='detail',title='下降集中在哪个环节？',parent='a',reason='甲下单减少',
                             basedOn=['S1','S2'],needs=[dict(op='material',id='M3')])],next='write'),
            dict(actions=[decision('root','S2','S4','S5','S6'),decision('a','S1','S2'),decision('detail','S5','S6')],next='write'),
            dict(paragraphs=[dict(node='root',text='甲发起结算的人数从{S5}降至{S6}。')])]
    desk,body=with_files(tmp_path,files,stream)
    task=step(desk,step(desk,desk.create(body)))
    assert pending(desk,task)['agenda']['summarize']==['root']
    prior=state_of(desk,task)['nodes']['b']
    task=step(desk,task)
    info=pending(desk,task)
    assert info['agenda']['reopened']==['a'] and info['agenda']['ready']==['detail']
    assert info['nodes']['detail']['basedOn']==['S1','S2']
    assert 'S3' not in info['facts'] and 'S4' not in info['facts']
    task=step(desk,step(desk,task))
    state=state_of(desk,task)
    assert state['nodes']['b']==prior
    assert 'S5' in state['nodes']['root']['inherited']
    assert [a['request'].get('id') for a in state['actions'] if a['request']['op']=='material']==['M1','M2','M3']
    assert publication_view(tmp_path,task['id'])['writerParagraphs']==1


def test_peer_total_and_trigger_share_cells_but_not_unrelated_or_pending_child(tmp_path,monkeypatch):
    from workbench.adaptive import materials
    original=materials.source
    reads=[]
    def spy(book,a):
        reads.append(a['id'])
        return original(book,a)
    monkeypatch.setattr(materials,'source',spy)
    files=[('总表.csv',TOTALS,''),('渠道.csv',CHANNELS+DETAILS['B'],'')]
    first=dict(nodes=[dict(id='r',title='总体'),dict(id='mix',title='构成',parent='r'),
                      dict(id='inside',title='内部',parent='r'),dict(id='x',title='另一项')],
               actions=[dict(op='material',node='r',id='M1'),dict(op='material',node='mix',id='M2')])
    second=dict(nodes=[dict(id='entry',title='入口',parent='inside',basedOn=['S7'])],
                actions=[decision('mix','S1','S7','S15'),decision('entry','S7'),
                         decision('inside','S7','S16'),decision('x','S7'),decision('r','S8')])
    third=dict(actions=[dict(op='material',id='M2',node='inside'),decision('inside','S8'),
                        decision('r','S1','S8'),dict(op='gap',node='x',text='缺少独立材料')],next='write')
    desk,body=with_files(tmp_path,files,[first,second,third])
    task=step(desk,step(desk,desk.create(body)))
    state=state_of(desk,task)
    assert all(state['nodes'][k]['adopted'] for k in ('mix','entry','inside'))
    assert all('BAD_REF' in state['nodes'][k]['issues'] for k in ('x','r'))
    assert pending(desk,task)['facts']['S3']['display']=='6.00 %'
    task=step(desk,task)
    assert reads==['M1','M2']
    assert [a['node'] for a in state_of(desk,task)['actions'] if a['reused']]==['inside']
    assert state_of(desk,task)['nodes']['r']['adopted']==['S1','S8']


def test_conflict_propagates_through_formula_and_trigger_without_touching_other_work(tmp_path):
    files=[('总表.csv',TOTALS,''),('分组.csv',CHANNELS+DETAILS['A'],'')]
    stream=[grouped_plan(),dict(nodes=[dict(id='extra',title='追问',basedOn=['S8'])],
        actions=[decision('groups','S15'),decision('total','S3'),decision('root','S15'),
                 dict(op='reuse',node='extra',refs=['S6']),decision('extra','S6')])]
    desk,body=with_files(tmp_path,files,stream)
    task=step(desk,step(desk,desk.create(body)))
    state=state_of(desk,task)
    assert all(n['adopted'] for n in state['nodes'].values())
    state['proofs']['S8']['crosscheck']=dict(match=False)
    propagate_conflicts(state)
    assert all(state['proofs'][r]['disputed'] for r in ['S8','S15','S16'])
    assert 'CONFLICT' in state['nodes']['extra']['issues']
    assert [k for k,n in state['nodes'].items() if n['adopted']]==['total']
    assert not state['nodes']['root']['inherited']


def test_only_a_complete_article_allows_single_extra_delimiter():
    from workbench.adaptive.publication import writer_packet
    article=dict(paragraphs=[dict(node='n',text='数据不足。',refs=[])])
    raw=json.dumps(article)
    assert writer_packet(raw+'}')==article
    for invalid in (raw[:-1],raw+'{}',raw+'abc',raw+'}}','{"actions":[]}}'):
        assert not writer_packet(invalid)


def test_reordered_unfamiliar_labels_and_unbalanced_groups(tmp_path):
    table=(CHANNELS+DETAILS['B']).replace('甲','北院').replace('乙','南院').splitlines()
    reordered='\n'.join([table[0],*reversed(table[1:])])
    files=[('合计.csv',TOTALS,''),('分组.csv',reordered,'')]
    desk,body=with_files(tmp_path,files,[grouped_plan()])
    task=step(desk,desk.create(body))
    signal,=pending(desk,task)['signals']
    assert signal['driver']=='within' and '北院' in signal['question']
    proofs=state_of(desk,task)['proofs']
    assert all(set(proofs[r]['inputs'].values())==set(signal['refs']) for r in signal['results'].values())
    proofs['S7']['value']='0'
    assert not list(mix(proofs))


def test_merge_siblings_keeps_sources_and_rejects_pending_grandchild(tmp_path):
    files=[('甲.csv',TOTALS,''),('乙.csv',TOTALS,''),('补充.csv',TOTALS,'')]
    plan=grouped_plan()
    plan['nodes'].append(dict(id='duplicate',parent='root',title='同口径另一表',
                              needs=[dict(op='material',id='M3',columns=['转化率(%)'])]))
    packets=[plan,dict(nodes=[dict(id='pending',parent='groups',title='仍需等待')],
                       actions=[{'op':'merge','node':'total','from':'duplicate'},
                                dict(op='gap',node='groups',text='本层有缺项'),
                                dict(op='reuse',node='root',refs=['S1']),
                                decision('total','S3','S13'),decision('root','S3')])]
    desk,body=with_files(tmp_path,files,packets)
    state=state_of(desk,step(desk,step(desk,desk.create(body))))
    assert 'duplicate' not in state['nodes'] and state['merged']['duplicate']['into']=='total'
    assert state['proofs']['S13']['nodes']==['total']
    assert state['nodes']['total']['adopted']==['S3','S13']
    assert 'BAD_REF' in state['nodes']['root']['issues'] and 'AWAIT_CHILD' in state['nodes']['root']['issues']
    assert review.frontier(state['nodes'])==['pending']


def test_historical_bulletin_search_uses_dated_directory_and_reads_original(tmp_path):
    from workbench.adaptive.releases import HOME
    def source(url,*args,**kwargs):
        if url==HOME+'index.html':
            return url,('createPageHTML(40,1)<a href="./202603/t20260320_0.html">最新公告</a>').encode()
        if url==HOME+'index_12.html':
            return url,('<a href="./202503/t20250317_1.html">1-2月份国民经济起步</a>'
                        '<a href="./202504/t20250401_2.html">1-2月份国民经济修订</a>').encode()
        assert url.endswith('t20250317_1.html')
        return url,('<meta name="PubDate" content="2025/03/17"><p>1—2月份国民经济运行情况包括社会消费品零售总额。</p>').encode()
    packets=[dict(nodes=[dict(id='n',title='经济情况')],actions=[
        dict(op='search',channel='nbs',keywords=['2025年1—2月份国民经济'],node='n')]),
        dict(actions=[dict(op='open',node='n',id='R1')],next='write'),
        dict(paragraphs=[dict(node='n',text='统计局发布了社会消费品零售总额。',refs=['S1'])])]
    desk,body=setup(tmp_path,'站在2025年3月31日，国家统计局发布了什么经济资料？',packets)
    desk.public_transport=source
    task=step(desk,desk.create(body))
    assert list(state_of(desk,task)['candidates'])==['R1'] and not state_of(desk,task)['proofs']
    task=step(desk,step(desk,task))
    report=publication_view(tmp_path,task['id'])
    assert report['writerParagraphs']==1 and '1—2月份' in report['citations'][0]['evidence']['value']


def test_writer_uses_accepted_outlook_and_checks_shortened_ranges(tmp_path):
    question='站在2025年3月31日，2025年3月中国1年期国债收益率走势及未来一个月如何？'
    packets=[dict(nodes=[dict(id='r',title='走势')],actions=[dict(op='series',api='yc_cb',node='r',term=1)]),
             dict(actions=[dict(op='conclude',node='r',refs=['S1','S2','S3'],
                                text='展望未来走势，方向仍有不确定性。若环境变化，需要重新评估。')],next='write'),
             dict(paragraphs=[dict(node='r',text='未来一定会翻倍。',refs=[]),
                              dict(node='r',text='3月1日至31日，收益率从{S1}升至{S2}。3月1日至28日，收益率变为{S2}。'),
                              dict(node='r',text='如果出现变化就会翻倍。',refs=[])])]
    desk,body=setup(tmp_path,question,packets,sender=curve_source)
    task=step(desk,step(desk,step(desk,desk.create(body))))
    report=publication_view(tmp_path,task['id'])
    assert '3月1日至31日' in report['markdown'] and '28日' not in report['markdown']
    assert '方向仍有不确定性' in report['markdown'] and '需要重新评估' in report['markdown']
    assert '翻倍' not in report['markdown'] and report['writerParagraphs']==1


def test_limits_on_confidence_do_not_require_a_business_cause():
    from workbench.adaptive.publication import sentence_refs
    facts={'S1':dict(api='cn_cpi')}
    assert sentence_refs('由于缺少补充证据，这一判断信心有限。',['S1'],facts)==['S1']
    assert sentence_refs('由于刺激政策，需求反弹。',['S1'],facts) is None
    assert sentence_refs('由于缺少证据，这一判断信心有限，但由于刺激政策，需求反弹。',['S1'],facts) is None


def test_sibling_can_cite_shared_series_while_leaving_unrelated_gap(tmp_path):
    from test_adaptive_general import CURVE_QUESTION,CURVE_PLAN
    packet=dict(nodes=[dict(id='r',title='总体'),dict(id='prices',parent='r',title='物价压力'),
                       dict(id='demand',parent='r',title='需求是否走弱？')],
                actions=[dict(CURVE_PLAN['actions'][2],node='prices')])
    desk,body=setup(tmp_path,CURVE_QUESTION,[packet,
        dict(actions=[dict(op='gap',node='demand',text='缺少消费原文'),
                      decision('prices','S1'),decision('demand','S1'),decision('r','S1')],next='write'),
        dict(paragraphs=[dict(node='demand',text='消费价格同比为{S1}，缺少消费原文。')])],sender=curve_source)
    task=step(desk,step(desk,step(desk,desk.create(body))))
    n=state_of(desk,task)['nodes']['demand']
    assert n['issues']==['GAP'] and n['adopted']==['S1']
    assert len(task['diagnostics']['calls'])==1 and publication_view(tmp_path,task['id'])['writerParagraphs']==1


def test_repeat_or_relabel_without_new_evidence_stops_and_reserves_writer(tmp_path):
    read=dict(op='material',node='a',id='M1')
    stream=[dict(nodes=[dict(id='a',title='总表')],actions=[read]),
            dict(nodes=[dict(id='a',title='总表换名')],actions=[read],next='review'),
            dict(paragraphs=[dict(node='a',text='总体从{S3}降至{S6}。')])]
    desk,body=with_files(tmp_path,[('总表.csv',TOTALS,'')],stream)
    task=step(desk,step(desk,desk.create(body)))
    assert task['state']['pending']['identity']['role']=='WRITER'
    state=state_of(desk,task)
    assert not state['agenda']['newEvidence'] and state['actions'][-1]['reused']
    task=step(desk,task)
    assert task['subscription']['calls']==3 and publication_view(tmp_path,task['id'])['writerParagraphs']==1


def test_joint_evidence_is_examined_before_parent_and_new_sibling(tmp_path):
    def source(api,p,fields):
        if api=='cn_pmi':
            return 'OK',[dict(month='202503',pmi010000=49,pmi010500=48,published_on='20250401')]
        return curve_source(api,p,fields)
    plan=dict(nodes=[dict(id='top',title='利率如何变化？'),
                     dict(id='market',parent='top',title='利率走势如何？'),
                     dict(id='macro',parent='top',title='需求和通胀是否同步走弱？')],
              actions=[dict(node='market',op='series',api='yc_cb',term=1)]+[
                  dict(node='macro',op='series',api=api,start='202503',end='202503')
                  for api in ['cn_cpi','cn_pmi']])
    second=dict(next='review',nodes=[dict(id='future',parent='top',title='下一步方向如何？')],actions=[])
    third=dict(next='write',actions=[
        dict(op='conclude',node='future',refs=['S3','S4'],text='已有证据不足以确认方向。'),
        dict(op='conclude',node='top',refs=['S3','S4'],text='利率上升，未来方向不确定。')])
    desk,body=setup(tmp_path,'站在2025年4月30日，中国1年期国债走势反映怎样的经济预期？未来一个月呢？',
                    [plan,second,third,dict(paragraphs=[dict(node='top',text='利率上升，未来方向不确定。',refs=['S3','S4'])])],
                    sender=source)
    task=step(desk,desk.create(body))
    state=state_of(desk,task)
    branches=review.children_of(state['nodes'])
    assert len(branches['macro'])==2 and 'market' not in branches
    assert set(pending(desk,task)['agenda']['ready'])=={'market',*branches['macro']}
    for k in branches['macro']:
        refs=state['nodes'][k]['refs']
        assert refs and state['nodes'][k]['impact']
        second['actions'].append(dict(op='conclude',node=k,refs=refs,text='核对结果为{'+refs[0]+'}。'))
    second['actions']+=[dict(op='conclude',node='macro',refs=['S4','S5'],text='两类信号各有局限。'),
                        dict(op='conclude',node='market',refs=['S3'],text='收益率上升。')]
    task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='ANALYSIS'
    assert any(e['kind']=='added' and e['node']=='future' for e in task['nodeBoard']['events'])
    info=pending(desk,task)
    assert info['agenda']['ready']==['future']
    assert {c['node'] for c in info['childResults']['top']}=={'market','macro'}
    assert 'value' not in info['facts']['S4']
    assert 'S4' not in state_of(desk,task)['nodes']['future']['refs']
    task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert len(task['diagnostics']['calls'])==3
    assert state_of(desk,task)['nodes']['top']['adopted']==['S3','S4']
    task=step(desk,task)
    assert publication_view(tmp_path,task['id'])['writerParagraphs']==1


def test_earnings_checks_share_each_period_and_preserve_existing_branches():
    nodes={'business':dict(parent=None),'funding':dict(parent=None)}
    actions=[dict(op='query',node='business',api=api,fields=field,period=period)
             for api,field in [('income','n_income_attr_p'),('cashflow','n_cashflow_act')]
             for period in ['20231231','20241231']]
    methods.separate_checks(nodes,actions)
    assert len(review.children_of(nodes)['business'])==2
    assert actions[0]['node']==actions[1]['node']!=actions[2]['node']==actions[3]['node']
    assert all(nodes[a['node']]['parent']=='business' for a in actions)
    assert 'funding' not in review.children_of(nodes)
    again=[dict(a,node='business') for a in actions]
    methods.separate_checks(nodes,again)
    assert len(nodes)==4 and all(a['node']=='business' for a in again)


def test_an_empty_sibling_cannot_keep_reopening_an_unchanged_explanation(tmp_path):
    first=dict(nodes=[dict(id='r',title='问题'),dict(id='a',parent='r',title='转化率变化？')],
               actions=[dict(op='material',id='M1',node='a')])
    second=dict(nodes=[dict(id='b',parent='r',title='是否足以解释？')],
                actions=[decision('a','S3','S6')],next='review')
    desk,body=with_files(tmp_path,[('总表.csv',TOTALS,'')],[first,second,second])
    task=step(desk,step(desk,desk.create(body)))
    assert pending(desk,task)['agenda']['integrate']=={'b':['a']}
    task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='WRITER'
