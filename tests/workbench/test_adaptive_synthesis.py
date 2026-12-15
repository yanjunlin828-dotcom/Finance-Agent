"""Evidence selection and conditional outlooks via the actual workbench task loop."""
import pytest

from test_adaptive_general import with_files, curve_source
from test_adaptive_reasoning import pending, state_of
from test_adaptive_research import setup, step, publication_view


QUESTION = '为什么两条线路的客流变化不同，未来一个月差距可能怎样变化？'
FILES = [('记录.txt', '甲线客流增长，乙线客流下降。\n甲线新增长途班次。', ''),
         ('活动.txt', '临时活动仅覆盖甲线。', '')]


def claim(node, *refs, text='已有资料只覆盖调查范围。', **extra):
    return dict(op='conclude',node=node,text=text,refs=list(refs),**extra)


def plan():
    return dict(nodes=[
        dict(id='root',title='两条线路差距如何变化？'),
        dict(id='past',parent='root',title='各线客流如何变化？',impact='确定变化的方向。',
             weakens='统计口径改变会影响可比性。'),
        dict(id='why',parent='root',title='影响范围是否相同？')],
        actions=[dict(op='material',node='past',id='M1')])


def split_turn(tmp_path, stream):
    packets = [plan(), dict(actions=[
        claim('past','S1',text='甲增乙减。'), dict(op='material',node='why',id='M2')])] + stream
    desk,body=with_files(tmp_path,FILES,packets,QUESTION)
    return desk,step(desk,step(desk,desk.create(body)))


def test_parent_can_see_settled_sibling_before_the_final_child_concludes(tmp_path):
    desk,task=split_turn(tmp_path,[dict(actions=[
        claim('root','S1','S3'),claim('why','S3')],next='write')])
    info=pending(desk,task)
    assert info['agenda']['ready']==['why']
    summary,=info['childResults']['root']
    assert summary['node']=='past' and summary['adopted']==['S1']
    assert summary['conclusion']=='甲增乙减。'
    assert summary['weakens']=='统计口径改变会影响可比性。'
    assert info['synthesis']['root']['awaiting']==['why']
    assert info['synthesis']['root']['available']==['S1']
    assert set(info['facts'])=={'S3'}
    task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert state_of(desk,task)['nodes']['root']['adopted']==['S1','S3']


def test_failure_to_select_parent_refs_is_local_and_bounded(tmp_path):
    bad=dict(actions=[claim('root'),claim('why','S3')],next='write')
    desk,task=split_turn(tmp_path,[bad,dict(actions=[claim('root')],next='write'),
        dict(paragraphs=[dict(node='past',text='甲增乙减。',refs=['S1'])])])
    task=step(desk,task)
    assert not state_of(desk,task)['nodes']['root']['adopted']
    info=pending(desk,task)
    assert info['synthesis']['root']['selectAgain'] is True
    assert set(info['synthesis']['root']['available'])=={'S1','S3'}
    assert not any('value' in p for p in info['facts'].values())
    task=step(desk,task)
    assert not state_of(desk,task)['nodes']['root']['adopted']
    assert task['state']['pending']['identity']['role']=='WRITER'
    task=step(desk,task)
    assert task['subscription']['calls']==5
    report=publication_view(tmp_path,task['id'])
    assert report['writerParagraphs']==1 and '甲增乙减' in report['markdown']


BOND='截至2025年4月30日，中国1年期和10年期国债过去一个月有何变化？这种预期合理吗？未来一个月利差如何变化？'
CURVE='期间,期限,收益率(%)\n基期,1年期,1.54\n本期,1年期,1.46\n基期,10年期,1.81\n本期,10年期,1.62'


def history_plan():
    return dict(nodes=[dict(id='r',title='相对走势是否延续？'),
                       dict(id='h',parent='r',title='历史变化如何？')],
                actions=[dict(node='h',op='material',id='M1')])


def test_curve_baseline_persists_into_summary_without_resending_raw_series(tmp_path):
    def source(api,params,fields):
        status,rows=curve_source(api,params,fields)
        rows[-1]['yield']=1.12 if params['curve_term']==1 else 1.01
        return status,rows
    first=history_plan()
    first['actions']=[dict(node='h',op='series',api='yc_cb')]
    desk,body=setup(tmp_path,BOND,[first,dict(actions=[claim('h','S3','S6')],next='write')],sender=source)
    task=step(desk,desk.create(body))
    for _ in range(2):
        info=pending(desk,task)
        prior=info['curveHistory']
        assert prior['short']==dict(years=1,change='-0.08',refs=['S3'])
        assert prior['long']==dict(years=10,change='-0.19',refs=['S6'])
        assert prior['spreadChange']=='-0.11' and prior['unit']=='个百分点'
        assert 'forecast' not in prior
        if task['subscription']['calls']==1:
            task=step(desk,task)
    assert all('value' not in p for p in info['facts'].values())
    assert len(task['diagnostics']['calls'])==2


@pytest.mark.parametrize('data,comparable',[
    (CURVE,True),
    (CURVE.rsplit('\n',1)[0],False),
    (CURVE.replace('本期,10','下期,10'),False),
    (CURVE+'\n基期,1年期,1.61',False),
    (CURVE.replace('收益率(%)','收益率(基点)'),False)])
def test_local_curve_needs_matching_tenors_units_and_periods(tmp_path,data,comparable):
    desk,body=with_files(tmp_path,[('收益率.csv',data,'2025-04-30')],[history_plan()],BOND)
    task=step(desk,desk.create(body))
    info=pending(desk,task)
    assert ('curveHistory' in info)==comparable
    if comparable:
        assert info['curveHistory']['spreadChange']=='-0.11'
        assert info['curveHistory']['short']['refs']==['S1','S2']
    assert not task['diagnostics']['calls']


HIST='观察期长端下行更多，长短利差收窄。'
SCENARIO='若短端资金成本持续下降且长端不跟随，利差才有扩大条件。'
WIDER='短端资金条件单独改善，扩大倾向增强。'
NARROWER='资金趋紧与短端领跌相抵触，暂不支持反转。'


def rate_case(tmp_path, source, relative, selected=()):
    first=history_plan()
    first['nodes'].append(dict(id='condition',parent='r',title='资金条件有无独立变化？'))
    files=[('曲线.csv',CURVE,'2025-04-30')]
    if source:
        files.append(('资金.txt',source,'2025-04-30'))
        first['actions'].append(dict(node='condition',op='material',id='M2'))
        premise=claim('condition','S5',text=source)
    else:
        premise=dict(op='gap',node='condition',text='缺少资金市场观察。')
    history=claim('h','S1','S2','S3','S4',text=HIST)
    joint=dict(actions=[claim('r','S1','S2','S3','S4',*selected,text=HIST,relative=relative),
                        premise,history],next='write')
    desk,body=with_files(tmp_path,files,[first,joint],BOND)
    task=step(desk,step(desk,desk.create(body)))
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert any(e['node']=='r' and e['kind']=='decision' for e in task['nodeBoard']['events'])
    return state_of(desk,task),pending(desk,task)


def test_relative_view_changes_only_with_independent_accepted_evidence(tmp_path):
    cases=[(None,['S4'],WIDER,'conditional'),
           ('短期资金价格连续下行，长期资金报价平稳。',['S5'],WIDER,'supported'),
           ('短期资金价格连续上行，长期资金报价平稳。',['S5'],NARROWER,'supported')]
    past=[]
    for i,(source,basis,view,mode) in enumerate(cases):
        relative=dict(view=view,basis=basis,scenario=SCENARIO)
        state,writer=rate_case(tmp_path/str(i),source,relative,['S5'] if source else [])
        past.append(state['nodes']['h'])
        root=writer['nodes']['r']
        assert root['conclusion'].startswith(HIST)
        assert SCENARIO in root['conclusion']
        assert (view in root['conclusion']) == bool(source)
        assert state['history'][-1]['relative']['r']['mode']==mode
        assert not root['issues']
        assert len(state['history'])==2
    assert past[0]==past[1]==past[2]


@pytest.mark.parametrize('basis',[[],['S99'],['S5'],['S4','S999']])
def test_relative_clause_cannot_borrow_unselected_or_unknown_references(tmp_path,basis):
    state,writer=rate_case(tmp_path,'某个市场观察。',dict(view=WIDER,basis=basis,scenario=SCENARIO))
    text=writer['nodes']['r']['conclusion']
    assert HIST in text and SCENARIO in text and WIDER not in text
    assert 'S5' not in state['nodes']['r']['adopted']


def test_local_statements_do_not_require_an_issuer_directory_but_unknown_codes_stay_unresolved(tmp_path):
    files=[('虚构工厂数据.csv','年度,净利润(万元),经营活动现金流量净额(万元)\n2023,100,105\n2024,120,55','')]
    for code in ('','123456.SZ'):
        desk,body=with_files(tmp_path,files,[dict(nodes=[dict(id='a',title='变化能否相互印证？')],
                            actions=[dict(op='material',node='a',id='M1')])],
                            code+'仅根据所附数据，利润与现金流为何变化？')
        task=step(desk,desk.create(body))
        info=pending(desk,task)
        assert task['resolution']['unresolved']==([code] if code else [])
        assert not info['catalog'] and not info['sources']
        assert 'statements' in info['methods'] and len(info['facts'])==4
        assert not task['diagnostics']['calls']


def test_only_derived_spreads_do_not_establish_reversal(tmp_path):
    first=history_plan()
    first['actions']=[dict(node='h',op='series',api='yc_cb')]
    def source(api,params,fields):
        status,rows=curve_source(api,params,fields)
        rows[-1]['yield']=1.12 if params['curve_term']==1 else 1.01
        return status,rows
    second=dict(actions=[dict(op='compute',node='h',label='利差变化',code='def move(a,b): return a-b',
                              inputs=dict(a='S6',b='S3'))])
    last=dict(actions=[claim('h','S3','S6','S7',text=HIST),
                       claim('r','S3','S6','S7',text=HIST,
                             relative=dict(view=WIDER,basis=['S7'],scenario=SCENARIO))],next='write')
    desk,body=setup(tmp_path,BOND,[first,second,last],sender=source)
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert pending(desk,task)['nodes']['r']['conclusion']==HIST+SCENARIO
    assert state_of(desk,task)['history'][-1]['relative']['r']==dict(mode='conditional',basis=[])


def test_tenor_labels_and_unverified_figures_are_not_confused_in_outlook(tmp_path):
    first=history_plan()
    refs=['S1','S2','S3','S4']
    second=dict(actions=[claim('h',*refs,text=HIST),claim('r',*refs,text=HIST)],next='write')
    final=dict(paragraphs=[
        dict(node='h',text='1年期收益率从{S1}降至{S2}，10年期从{S3}降至{S4}。',refs=refs),
        dict(node='r',text='若融资条件改善，1 年期收益率可能比10年期降得更多。',refs=refs),
        dict(node='r',text='30年期也有变化。',refs=refs),
        dict(node='r',text='1年期收益率为99%。',refs=refs),
        dict(node='h',text='1年期收益率从{S3}降至{S4}。',refs=refs)])
    desk,body=with_files(tmp_path,[('曲线.csv',CURVE,'2025-04-30')],[first,second,final],BOND)
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    report=publication_view(tmp_path,task['id'])
    assert report['writerParagraphs']==2
    text=report['markdown']
    assert '1年期收益率从1.54' in text and '若融资条件改善' in text
    assert '30年期' not in text and '99%' not in text and '1年期收益率从1.81' not in text
    assert {e['ref'] for e in report['citations']}==set(refs)


def test_late_counterevidence_reopens_the_premise_and_summary_but_not_the_history(tmp_path):
    files=[('曲线.csv',CURVE,'2025-04-30'),('月初.txt','资金价格回落。','2025-04-01'),
           ('月底.txt','资金价格已转为上升。','2025-04-30')]
    first=history_plan()
    first['nodes'].append(dict(id='f',parent='r',title='短端资金条件有何变化？'))
    first['actions'].append(dict(op='material',node='f',id='M2'))
    history=['S1','S2','S3','S4']
    second=dict(actions=[claim('h',*history,text=HIST),claim('f','S5',text='月初回落。'),
                         claim('r',*history,'S5',text=HIST,
                               relative=dict(view=WIDER,basis=['S5'],scenario=SCENARIO)),
                         dict(op='material',node='f',id='M3')],next='write')
    third=dict(actions=[claim('f','S5','S6',text='月底回升，原有信号削弱。'),
                        claim('r',*history,'S6',text=HIST,
                              relative=dict(view=NARROWER,basis=['S6'],scenario=SCENARIO))],next='write')
    desk,body=with_files(tmp_path,files,[first,second,third],BOND)
    task=step(desk,step(desk,desk.create(body)))
    info=pending(desk,task)
    assert info['agenda']['unreviewed']=={'f':['S6']}
    assert not state_of(desk,task)['nodes']['r']['adopted']
    old=state_of(desk,task)['nodes']['h']
    assert info['synthesis']['r']['available']==history
    assert all('value' not in info['facts'].get(r,{}) for r in history)
    task=step(desk,task)
    state=state_of(desk,task)
    assert state['nodes']['h']==old
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert NARROWER in state['nodes']['r']['conclusion'] and WIDER not in state['nodes']['r']['conclusion']
    assert [a['request']['id'] for a in state['actions'] if a['request']['op']=='material']==['M1','M2','M3']
