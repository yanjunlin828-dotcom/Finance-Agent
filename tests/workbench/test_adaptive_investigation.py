"""Exercise branch-local investigation through the task and whiteboard interfaces."""
import pytest

from test_adaptive_general import with_files
from test_adaptive_reasoning import pending, state_of
from test_adaptive_research import step, publication_view


QUESTION = '两家门店本期的订单表现怎么样，为什么会有这样的变化？'
ORDERS = '期间,门店,订单数\n基期,甲,100\n本期,甲,120\n基期,乙,100\n本期,乙,80'
LOG = '乙店本期停业两天，甲店照常营业。'


def plan():
    return dict(nodes=[dict(id='root', title='整体表现如何？'),
                       dict(id='scope', parent='root', title='比较是否有效？'),
                       dict(id='basis', parent='scope', title='口径有无改变？'),
                       dict(id='stores', parent='root', title='两店是否同向变化？')],
                actions=[dict(op='material', node='stores', id='M1'),
                         dict(op='material', node='basis', id='M2')])


def start(tmp_path, stream, orders=ORDERS, log=True):
    files = [('订单.csv', orders, ''), ('范围.txt', '两期均按已交付订单统计。', '')]
    if log:
        files.append(('营业记录.txt', LOG, ''))
    desk, body = with_files(tmp_path, files, stream, QUESTION)
    return desk, step(desk, desk.create(body))


def test_deeper_sibling_does_not_hide_an_independent_difference(tmp_path):
    desk, task = start(tmp_path, [plan()])
    info = pending(desk, task)
    assert set(info['investigation']['inspect']) == {'stores', 'basis'}
    assert info['investigation']['unreadMaterials'] == ['M3']
    signal, = info['signals']
    assert signal['driver'] == 'diverging'
    assert signal['refs'] == ['S1', 'S2', 'S3', 'S4']
    assert 'question' not in signal and 'planAdvice' in info
    assert task['subscription']['calls'] == 1


@pytest.mark.parametrize('data', [
    ORDERS.replace('乙,80', '乙,110'),
    ORDERS.rsplit('\n', 1)[0],
    ORDERS + '\n本期,甲,121',
    ORDERS.replace('乙,80', '乙,80%'),
    ORDERS.replace('本期,乙', '下期,乙'),
])
def test_only_comparable_unambiguous_pairs_trigger_a_contrast(tmp_path, data):
    desk, task = start(tmp_path, [plan()], orders=data, log=False)
    info = pending(desk, task)
    assert not info.get('signals')
    assert not info['investigation']['unreadMaterials']
    assert '营业记录' not in str(info)


def decide(node, *refs, text='结论已核对。'):
    return dict(op='conclude', node=node, refs=list(refs), text=text)


def supports():
    return [decide('basis', 'S5'), decide('scope', 'S5')]


def test_early_write_can_recover_a_missed_side_once_without_reopening_peers(tmp_path):
    partial = dict(actions=supports() + [decide('stores', 'S1', 'S2'), decide('root', 'S2')], next='write')
    stream = [plan(), partial, partial, dict(paragraphs=[dict(node='stores', text='甲店订单增至{S2}。')])]
    desk, task = start(tmp_path, stream)
    task = step(desk, task)
    assert task['state']['pending']['identity']['role'] == 'ANALYSIS'
    check = pending(desk, task)
    assert check['investigation']['unresolved'] == {'stores': ['S1', 'S2', 'S3', 'S4']}
    assert 'S5' not in check['facts'] and 'S4' in check['facts']
    assert task['diagnostics']['history'][-1]['decision'] == 'review_contrast'
    task = step(desk, task)
    assert task['state']['pending']['identity']['role'] == 'WRITER'
    assert step(desk, task)['subscription']['calls'] == 4


def test_local_comparison_and_explicit_gap_can_finish_immediately(tmp_path):
    both = ['S1', 'S2', 'S3', 'S4']
    gap = dict(node='stores', op='gap', text='缺少营业记录，无法判断停业是否影响订单。')
    packet = dict(actions=supports() + [decide('stores', *both), gap, decide('root', *both)], next='write')
    desk, task = start(tmp_path, [plan(), packet, dict(paragraphs=[
        dict(node='stores', text='甲店从{S1}增至{S2}，乙店从{S3}降至{S4}。')])], log=False)
    task = step(desk, step(desk, task))
    assert task['subscription']['calls'] == 3
    report = publication_view(tmp_path, task['id'])
    assert report['writerParagraphs'] == 1
    assert {row['node'] for row in report['limitations']} == {'stores'}


def follow(key='hours', **changes):
    return dict(dict(id=key, parent='stores', title='营业时间能解释差异吗？',
                     reason='两店订单变化方向相反。', basedOn=['S2', 'S4'],
                     check='对照营业天数。', impact='区分营业时间与日均需求。',
                     weakens='若营业时间不变，则该解释不成立。',
                     needs=[dict(op='material', id='M3')]), **changes)


def test_relabelled_followup_does_not_displace_real_judgments(tmp_path):
    second = dict(nodes=[follow()], actions=supports())
    third = dict(nodes=[follow('copy', title='营业时间有变化吗？', basedOn=['S4', 'S2']),
                        follow('phantom', basedOn=['S999'], needs=[])],
                 actions=[decide('hours', 'S6'), decide('stores', 'S2', 'S4', 'S6'),
                          decide('root', 'S2', 'S4', 'S6')], next='write')
    desk, task = start(tmp_path, [plan(), second, third])
    task = step(desk, step(desk, task))
    assert task['state']['pending']['identity']['role'] == 'WRITER'
    state = state_of(desk, task)
    assert {k: n['position'] for k,n in state['nodes'].items()} == dict(root=0, scope=1, basis=2, stores=3, hours=4)
    assert state['nodes']['root']['adopted'] == ['S2', 'S4', 'S6']
    assert len([a for a in state['actions'] if a['request']['op']=='material']) == 3
    assert state['history'][-1]['skipped'] == {'copy':'duplicate', 'phantom':'invalid_trigger'}


def test_failed_path_not_retried_by_renaming_and_alternative_still_works(tmp_path):
    failed = dict(op='material', id='M3', keywords=['不存在的词'])
    packets = [plan(), dict(nodes=[follow(needs=[failed])], actions=supports()),
               dict(nodes=[follow('copy', title='能否查到停业？', needs=[dict(failed, purpose='新请求')])],
                    actions=[dict(op='material', node='hours', id='M3')], next='review')]
    desk, task = start(tmp_path, packets)
    task = step(desk, step(desk, task))
    state = state_of(desk, task)
    assert 'copy' not in state['nodes']
    assert state['nodes']['hours']['refs'] == ['S6']
    assert sum('NO_ROW' in a['issues'] for a in state['actions']) == 1
    assert pending(desk, task)['agenda']['ready'] == ['hours']


def test_new_premise_allows_a_real_second_check_on_the_same_branch(tmp_path):
    second = dict(nodes=[follow()], actions=supports())
    third = dict(nodes=[follow('alternative', title='停业影响了多少订单？', basedOn=['S6'],
                               needs=[dict(op='reuse', refs=['S2','S4','S6'])])],
                 actions=[decide('hours','S6')], next='review')
    desk, task = start(tmp_path, [plan(), second, third])
    task = step(desk, step(desk, task))
    state = state_of(desk, task)
    assert state['nodes']['alternative']['basedOn'] == ['S6']
    assert state['nodes']['hours']['position'] == 4
    assert state['nodes']['alternative']['position'] == 5


@pytest.mark.parametrize('taken', [True, False])
def test_followup_displays_actual_parent_usage_separately_from_intent(tmp_path, taken):
    summary = ['S2', 'S4'] + (['S6'] if taken else [])
    third = dict(actions=[decide('hours', 'S6'), decide('stores', *summary),
                          decide('root', *summary)], next='write')
    desk, task = start(tmp_path, [plan(), dict(nodes=[follow()], actions=supports()), third])
    task = step(desk, task)
    def node(task):
        tree, = task['state']['planning_tree']['proposal']['question_trees']
        return next(n for n in tree['nodes'] if n['id']=='hours')
    assert not node(task).get('effect')
    task = step(desk, task)
    assert node(task)['impact'] == follow()['impact']
    assert node(task)['reason'] == follow()['reason']
    assert node(task)['effect'] == ('上一级判断引用了这次追问核实的资料。' if taken
                                     else '上一级判断未直接引用这次追问的新资料。')


def test_final_turn_no_new_investigation_and_writer_keeps_verified_results(tmp_path):
    stream = [plan()] + [dict(actions=[dict(op='compute', node='stores', label=f'复算{i}',
                      code=f'def delta{i}(a,b): return a-b', inputs=dict(a='S2', b='S1'))])
                       for i in range(4)]
    stream.append(dict(nodes=[follow()], actions=supports()+[
        decide('stores', 'S2', 'S4'), decide('root', 'S2', 'S4')], next='write'))
    stream.append(dict(paragraphs=[dict(node='stores', text='甲店本期{S2}，乙店本期{S4}。')]))
    desk, task = start(tmp_path, stream)
    for _ in range(4):
        task = step(desk, task)
    assert not pending(desk, task)['investigation']['canRead']
    task = step(desk, task)
    state = state_of(desk, task)
    assert state['history'][-1]['skipped'] == {'hours': 'round_limit'}
    assert 'hours' not in state['nodes']
    assert '剩余轮次' in state['nodes']['stores']['gap']
    assert state['nodes']['root']['adopted'] == ['S2','S4']
    task = step(desk, task)
    assert task['subscription']['calls'] == 7
    assert publication_view(tmp_path, task['id'])['writerParagraphs'] == 1


def test_fully_read_table_triggers_one_closure_with_sibling_summaries(tmp_path):
    first = plan()
    first['nodes'].append(dict(id='detail', parent='scope', title='是否有分类数据？'))
    repeat = dict(op='material', node='detail', id='M1')
    second = dict(actions=[decide('basis', 'S5'), decide('stores', 'S2','S4'), repeat])
    third = dict(actions=[repeat], next='review')
    desk, task = start(tmp_path, [first, second, third, third], orders=ORDERS.replace('乙,80','乙,120'))
    assert pending(desk, task)['investigation']['completeTables'] == ['M1']
    task = step(desk, step(desk, task))
    assert task['state']['pending']['identity']['role'] == 'ANALYSIS'
    info = pending(desk, task)
    assert info['agenda']['finish'] == ['detail']
    assert info['childResults']['scope'][0]['node'] == 'basis'
    assert info['childResults']['root'][0]['node'] == 'stores'
    assert 'value' not in info['facts']['S5']
    assert step(desk, task)['state']['pending']['identity']['role'] == 'WRITER'


def test_filtered_material_is_not_marked_exhausted(tmp_path):
    first = plan()
    first['actions'][0]['keywords'] = ['甲']
    desk, task = start(tmp_path, [first])
    assert pending(desk, task)['investigation']['completeTables'] == []


def test_cross_unit_rate_requires_matched_dimensions_and_positive_denominator(tmp_path):
    files = [('订单.csv', ORDERS.replace('订单数','订单数(单)'), ''),
             ('记录.csv', '期间,门店,营业天数(天)\n基期,乙,30\n本期,乙,20\n本期,甲,0', '')]
    first = dict(nodes=[dict(id='n', title='日均数量变化？')],
                 actions=[dict(op='material', id=m, node='n') for m in ('M1','M2')])
    def per(a,b):
        return dict(op='compute', node='n', label='日均', code='def ratio(a,b): return a/b',
                    inputs=dict(a=a,b=b), unit='单/营业日')
    second = dict(actions=[per('S4','S6'),per('S2','S6'),per('S4','S5'),per('S2','S7')])
    desk, body = with_files(tmp_path, files, [first, second], QUESTION)
    task = step(desk, step(desk, desk.create(body)))
    state = state_of(desk, task)
    assert [a['issues'] for a in state['actions'][-4:]] == [[], ['UNITS'], ['UNITS'], ['BASE']]
    assert state['proofs']['S8']['display'] == '4.00 单/天'
    assert state['proofs']['S8']['inputs'] == {'a':'S4', 'b':'S6'}


def test_reused_followup_shows_shared_references_without_claiming_new_material(tmp_path):
    check = follow(basedOn=['S2','S4'], needs=[dict(op='reuse', refs=['S2','S4'])])
    third = dict(actions=[decide('hours','S2','S4'), decide('stores','S2','S4'),
                          decide('root','S2','S4')], next='write')
    desk, task = start(tmp_path, [plan(), dict(nodes=[check], actions=supports()), third])
    task = step(desk, step(desk, task))
    tree, = task['state']['planning_tree']['proposal']['question_trees']
    item = next(n for n in tree['nodes'] if n['id']=='hours')
    assert item['effect'] == '上一级判断也引用了这次追问复核的原有资料。'
    assert len([a for a in task['diagnostics']['actions'] if a['request']['op']=='material']) == 2


def test_table_failure_is_not_repeated_when_trying_an_alternative(tmp_path):
    failed = dict(op='material', id='M3', keywords=['不存在的词'])
    second = dict(nodes=[follow(needs=[failed])], actions=supports())
    third = dict(actions=[dict(failed,node='hours'),dict(op='material',node='hours',id='M3')])
    desk, task = start(tmp_path, [plan(),second,third])
    state = state_of(desk, step(desk, step(desk, task)))
    assert state['actions'][-2]['reused'] and state['actions'][-2]['issues']==['NO_ROW']
    assert state['nodes']['hours']['refs'] == ['S6'] and not state['nodes']['hours']['issues']


def test_opposing_earnings_and_cash_flow_are_compared_without_prescribing_a_question(tmp_path):
    from test_adaptive_research import setup, fixture, BYD, PERIODS
    def opposite(api, params, fields):
        status, rows = fixture(api,params,fields)
        if api == 'cashflow' and params['period'] == PERIODS[1]:
            rows[0]['n_cashflow_act'] = 95
        return status, rows
    first = dict(nodes=[dict(id='r', title='盈利变化是否可持续？')],actions=[
        dict(op='query',node='r',api=api,fields=field,ts_code=BYD,periods=PERIODS)
        for api,field in [('income','n_income_attr_p'),('cashflow','n_cashflow_act')]])
    desk, body = setup(tmp_path,'比亚迪2024年利润与现金流为何变化？',[first],sender=opposite)
    task = step(desk,desk.create(body))
    info = pending(desk,task)
    signal, = info['signals']
    assert signal['type']=='statements' and signal['driver']=='diverging'
    assert {info['facts'][r]['field'] for r in signal['refs']} == {'n_income_attr_p','n_cashflow_act'}
    assert len(info['investigation']['inspect'])==2 and 'question' not in signal
