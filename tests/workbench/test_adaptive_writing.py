"""End-to-end writing and attribution through the standard task loop."""
from test_adaptive_general import with_files
from test_adaptive_reasoning import pending
from test_adaptive_research import step, publication_view
from test_adaptive_synthesis import claim, BOND, CURVE, history_plan


def observed(tmp_path, paragraph):
    files=[('客流.txt','甲线客流增长，乙线客流下降。\n临时活动仅覆盖甲线。\n另有若干线路尚未调查。','')]
    packets=[dict(nodes=[dict(id='n',title='客流变化有何差异？',weakens='覆盖范围有限。')],
                  actions=[dict(node='n',op='material',id='M1')]),
             dict(actions=[claim('n','S1','S2',text='甲增乙减，活动只覆盖甲线。')],next='write'),
             dict(paragraphs=[dict(node='n',**paragraph)])]
    desk,body=with_files(tmp_path,files,packets,'甲线和乙线客流有何差异，活动能解释吗？')
    task=step(desk,step(desk,desk.create(body)))
    info=pending(desk,task)
    task=step(desk,task)
    return info,publication_view(tmp_path,task['id']),task['diagnostics']['history'][-1]


def test_author_receives_adopted_judgments_without_rereading_source(tmp_path):
    info,report,last=observed(tmp_path,dict(text='甲增乙减。',refs=['S1']))
    assert info['nodes']['n']['conclusion']=='甲增乙减，活动只覆盖甲线。'
    assert info['nodes']['n']['weakens']=='覆盖范围有限。'
    assert set(info['facts'])=={'S1','S2'}
    assert info['facts']['S1']['citeOnly'] and 'display' not in info['facts']['S1']
    assert not last['rawFacts']
    assert report['citations'][0]['evidence']['value']=='甲线客流增长，乙线客流下降。'


def test_independent_claims_in_one_paragraph_keep_their_own_sources(tmp_path):
    info,report,last=observed(tmp_path,dict(claims=[
        dict(kind='fact',text='甲增乙减。',refs=['S1']),
        dict(kind='fact',text='乙线增长了888人。',refs=['S1']),
        dict(kind='fact',text='活动只覆盖甲线。',refs=['S2']),
        dict(kind='inference',text='甲线因此会继续增长。',refs=['S3']),
        dict(kind='limit',text='尚无法判断节假日的影响。',refs=[])]))
    block,=report['blocks']
    assert block['text']=='甲增乙减。活动只覆盖甲线。尚无法判断节假日的影响。'
    assert [span['citation_numbers'] for span in block['spans']]==[[1],[2],[]]
    assert [c['ref'] for c in report['citations']]==['S1','S2']
    assert report['writerParagraphs']==1
    assert [e['rule'] for e in last['edits']]==['literal_number','unadopted_reference']


def test_unrelated_narrative_cannot_explain_a_cause_or_silence_a_valid_inference(tmp_path):
    _,report,last=observed(tmp_path,dict(refs=['S1','S2'],
        text='两线分化与活动覆盖差异相符；另一种可能是出口推动了增长。'
             '无法判断票价变化，但出口带动了客流增长。降价使得甲线客流增加。'))
    text=report['blocks'][0]['text']
    assert '两线分化与活动覆盖差异相符。' in text
    assert '出口' not in text and '降价' not in text
    assert [e['rule'] for e in last['edits']]==['cause_without_source']*3


def test_direct_causal_source_is_selected_and_condition_stays_conditional(tmp_path):
    files=[('调查.txt','线路调整带动了客流增长。\n调查同时记录了班次安排。','')]
    packets=[dict(nodes=[dict(id='n',title='增长与线路调整有关吗？')],
                  actions=[dict(node='n',op='material',id='M1')]),
             dict(actions=[claim('n','S1','S2',text='调查将增长归因于线路调整。')],next='write'),
             dict(paragraphs=[dict(node='n',claims=[
                 dict(kind='fact',text='调查显示，线路调整带动了客流增长。',refs=['S1','S2']),
                 dict(kind='scenario',text='若减班导致等待时间变长，增长可能放缓。',refs=['S2']),
                 dict(kind='scenario',text='降价导致客流增长。',refs=['S2'])])])]
    desk,body=with_files(tmp_path,files,packets,'甲线客流为何增长？')
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    block,=publication_view(tmp_path,task['id'])['blocks']
    assert block['text']=='调查显示，线路调整带动了客流增长。若减班导致等待时间变长，增长可能放缓。'
    assert [s['citation_numbers'] for s in block['spans']]==[[1],[2]]


def test_curve_arithmetic_must_match_cited_window_direction_and_units(tmp_path):
    initial=history_plan()
    initial['nodes']=initial['nodes'][1:]
    initial['nodes'][0].pop('parent')
    refs=['S1','S2','S3','S4']
    text=('1年期从{S1}降至{S2}，10年期从{S3}降至{S4}。'
          '前者下降8个基点，后者下降19个基点；10年减1年利差从27个基点收窄至16个基点。'
          '由于长端降得更多，以10年期减1年期计算的利差随之收窄。'
          '由于短端降得更多，利差扩大。10年减1年利差从27个基点收窄至15个基点。'
          '10年期上升19个基点。1年期收益率为{S1}万元。')
    packets=[initial,dict(actions=[claim('h',*refs,text='长端下行更多。')],next='write'),
             dict(paragraphs=[dict(node='h',refs=refs,text=text)])]
    desk,body=with_files(tmp_path,[('曲线.csv',CURVE,'2025-04-30')],packets,BOND)
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    block,=publication_view(tmp_path,task['id'])['blocks']
    assert '前者下降8个基点' in block['text'] and '收窄至16个基点' in block['text']
    assert '由于长端降得更多' in block['text']
    for wrong in ('15个基点','扩大','上升','万元'):
        assert wrong not in block['text']


def test_source_locator_cannot_be_written_as_a_measure(tmp_path):
    _,report,_=observed(tmp_path,dict(refs=['S1'],text='客流增长为{S1}。甲线增长。'))
    assert report['blocks'][0]['text']=='甲线增长。'
    assert '第 1 行' not in report['blocks'][0]['text']


def test_writer_and_publication_drop_late_or_disputed_dependencies_in_archived_order():
    from workbench.adaptive.review import writing_snapshot
    state=dict(proofs={'S4':dict(inputs={'n':'S3'}),'S3':dict(inputs={'m':'S2'}),
                       'S2':dict(versionDate='20250501'),'S1':dict(versionDate='2025-04-30'),
                       'S5':dict(disputed=True),'S6':dict(inputs={'d':'S5'})},
               nodes={'r':dict(conclusion='增长完全来自新项目。',refs=['S1','S2','S4','S6'],
                               adopted=['S1','S4'],issues=[])})
    clipped=writing_snapshot(state,'2025-04-30')
    assert list(clipped['proofs'])==['S1']
    assert clipped['nodes']['r']['refs']==['S1']
    assert not clipped['nodes']['r']['conclusion'] and not clipped['nodes']['r']['adopted']
    assert state['nodes']['r']['adopted']==['S1','S4'] and len(state['proofs'])==6


def test_without_adoption_give_direct_observations_but_no_unsupported_explanation(tmp_path):
    packets=[dict(nodes=[dict(id='n',title='客流如何？')],actions=[dict(node='n',op='material',id='M1')]),
             dict(next='write'),dict(paragraphs=[dict(node='n',claims=[
                 dict(kind='fact',text='本期客流为{S1}。',refs=['S1']),
                 dict(kind='inference',text='因此新线路可能受欢迎。',refs=['S1']),
                 dict(kind='limit',text='缺少同期对照。',refs=[]),
                 dict(kind='limit',text='缺少同期对照。',refs=[])])])]
    desk,body=with_files(tmp_path,[('数据.csv','期间,客流(人)\n本期,20','')],packets,'本期客流如何？')
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    info=publication_view(tmp_path,task['id'])
    text=info['blocks'][0]['text']
    assert '20' in text and '受欢迎' not in text and text.count('缺少同期对照')==1


def test_unresolved_driver_is_a_limit_and_cannot_license_an_adjacent_claim(tmp_path):
    _,report,last=observed(tmp_path,dict(refs=['S1'],
        text='是否由需求推动增长，现有资料不足以判断。'
             '由于缺少分组数据，以及对应的调查证据，无法判断票价的影响。'
             '未能核实票价，但降价推动客流增长。'))
    text=report['blocks'][0]['text']
    assert '是否由需求推动增长' in text and '无法判断票价的影响' in text
    assert '降价推动' not in text and len(last['edits'])==1


def test_verified_endpoints_survive_a_wrong_change_and_correct_bp_are_retained(tmp_path):
    initial=history_plan()
    initial['nodes']=[dict(id='h',title='收益率如何变化？')]
    refs=['S1','S2','S3','S4']
    packets=[initial,dict(actions=[claim('h',*refs,text='长端下行更多。')],next='write'),
             dict(paragraphs=[dict(node='h',claims=[
                 dict(kind='fact',refs=refs,text='两期比较，1年期从{S1}降至{S2}，下降8个基点；10年期从{S3}降至{S4}，下降19个基点。'),
                 dict(kind='fact',refs=refs,text='10年期减1年期的利差从27个基点收窄至16个基点，收窄11个基点。'),
                 dict(kind='fact',refs=refs,text='1年期从{S1}降至{S2}，下降50个基点。'),
                 dict(kind='limit',text='上述判断仅基于模拟资料，不代表对实际市场的验证。',refs=[])])])]
    desk,body=with_files(tmp_path,[('曲线.csv',CURVE,'2025-04-30')],packets,BOND)
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    block,=publication_view(tmp_path,task['id'])['blocks']
    assert all(t in block['text'] for t in ('下降8个基点','下降19个基点','收窄11个基点','不代表对实际市场的验证'))
    assert '50个基点' not in block['text']
    assert block['text'].count('1.54')==2


def test_explicit_uncertainty_and_refuted_causes_are_not_assertions(tmp_path):
    _,report,last=observed(tmp_path,dict(claims=[
        dict(kind='limit',text='由于缺少客流数据，不能把样本外推到所有车站。',refs=['S1']),
        dict(kind='inference',text='不支持将增长归因于票价调整。',refs=['S1']),
        dict(kind='hypothesis',text='线路调整不能排除，但缺少相应资料，无法验证这一解释。',refs=[]),
        dict(kind='hypothesis',text='可能有更多长途乘客。',refs=[])]))
    text=report['blocks'][0]['text']
    assert all(t in text for t in ('不能把样本','不支持将增长归因于','线路调整不能排除'))
    assert '长途乘客' not in text and len(last['edits'])==1


def test_followup_can_use_its_visible_parent_passage_without_a_reuse_round(tmp_path):
    files=[('调查.txt','新线高峰时段班次增加，平峰时段班次不变。','')]
    child=dict(id='peak',parent='r',title='高峰时段增班吗？',basedOn=['S1'],reason='两个时段变化不同。')
    packets=[dict(nodes=[dict(id='r',title='各时段班次有何变化？')],
                  actions=[dict(node='r',op='material',id='M1')]),
             dict(nodes=[child],actions=[claim('peak','S1',text='仅高峰时段增班。')]),
             dict(actions=[claim('r','S1',text='差别集中在高峰时段。')],next='write')]
    desk,body=with_files(tmp_path,files,packets,'这条线路的班次变化如何？')
    task=step(desk,step(desk,desk.create(body)))
    info=pending(desk,task)
    assert info['agenda']['ready']==['r']
    assert info['childResults']['r'][0]['adopted']==['S1']
    assert 'value' not in info['facts']['S1']
    task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert not task['diagnostics']['history'][-1]['rawFacts']


def test_attribution_needs_both_the_actual_driver_and_effect_in_the_same_passage(tmp_path):
    files=[('附注.txt','经营性应收项目增加导致的现金占用同比多60万元，存货占用同比多10万元。','')]
    packets=[dict(nodes=[dict(id='n',title='现金占用如何变化？')],actions=[dict(node='n',op='material',id='M1')]),
             dict(actions=[claim('n','S1',text='应收和存货导致的现金占用同比上升。')],next='write'),
             dict(paragraphs=[dict(node='n',claims=[
                 dict(kind='fact',text='应收项目和存货增加造成的现金占用均同比加大。',refs=['S1']),
                 dict(kind='fact',text='出口和存货增加造成的现金占用均同比加大。',refs=['S1']),
                 dict(kind='fact',text='应收项目和存货增加造成的利润下滑。',refs=['S1'])])])]
    desk,body=with_files(tmp_path,files,packets,'附注如何解释现金占用变化？')
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    block,=publication_view(tmp_path,task['id'])['blocks']
    assert block['text']=='应收项目和存货增加造成的现金占用均同比加大。'


def test_empty_attachment_finishes_without_a_repeated_read_but_filtered_miss_can_recover(tmp_path):
    first=dict(nodes=[dict(id='n',title='客流量是多少人？')],
               actions=[dict(node='n',op='material',id='M1')])
    desk,body=with_files(tmp_path/'empty',[('客流.csv','期间,客流(人)\n','')],[first],'本期客流量是多少？')
    task=step(desk,desk.create(body))
    assert task['state']['status']=='PUBLISHED' and task['subscription']['calls']==1
    report=publication_view(tmp_path/'empty',task['id'])
    assert report['resultKind']=='NO_MATERIAL' and '数据行' in report['markdown']
    filtered=dict(first,actions=[dict(node='n',op='material',id='M1',keywords=['未命中'])])
    desk,body=with_files(tmp_path/'filtered',[('客流.csv','期间,客流(人)\n本期,25','')],[filtered,first],'本期客流量是多少？')
    task=step(desk,desk.create(body))
    assert task['state']['pending']['identity']['role']=='ANALYSIS'
    assert step(desk,task)['diagnostics']['actions'][-1]['refs']==['S1']


def test_claim_can_need_both_periods_even_when_the_same_number_is_printed_once(tmp_path):
    files=[('客流.csv','期间,客流(人)\n基期,25\n本期,25','')]
    packets=[dict(nodes=[dict(id='n',title='客流如何？')],actions=[dict(node='n',op='material',id='M1')]),
             dict(actions=[claim('n','S1','S2',text='未变。')],next='write'),
             dict(paragraphs=[dict(node='n',claims=[
                 dict(kind='fact',text='两期客流均为{S1}。',refs=['S1','S2']),
                 dict(kind='fact',text='本期增长百分之九十。',refs=['S1','S2'])])])]
    desk,body=with_files(tmp_path,files,packets,'两期客流量有变化吗？')
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    report=publication_view(tmp_path,task['id'])
    block,=report['blocks']
    assert block['spans'][0]['citation_numbers']==[1,2]
    assert '百分之九十' not in block['text']
