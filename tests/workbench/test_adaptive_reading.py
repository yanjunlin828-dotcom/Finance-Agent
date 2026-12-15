"""Fixed provider receipts for the research-to-article path. No live calls."""
import pytest
from workbench.adaptive import engine
from test_adaptive_research import setup,step,publication_view
from test_adaptive_general import RATE,curve_source,EMPTY_PLAN,TOTALS,with_files,replay


def review_packets():
    return [
        dict(shortTitle='国债长短端与需求变化',nodes=[
             dict(id='outlook',title='利率近期怎样变化，未来方向能否判断？'),
             dict(id='curve',title='长期和短期国债的走势一致吗？',parent='outlook',
                  impact='判断本轮变化是否集中在某个期限。',weakens='两端同步变化会削弱期限分化的解释。'),
             dict(id='drivers',title='物价和需求支持同一方向吗？',parent='outlook',
                  impact='判断近期的变化能否延续。')],
             actions=[dict(op='series',api='yc_cb',node='curve',term=t) for t in [1,10]],next='review'),
        dict(nodes=[dict(id='orders',title='新订单变化能否解释长短端分化？',parent='drivers',
                  basedOn=['S3','S6'],reason='短端上行了{S3}，长端却在下降。需求变化能解释这种分化吗？',
                  impact='影响对长期利率方向的判断。',weakens='新订单没有回升会削弱需求改善的解释。')],
             actions=[dict(op='conclude',node='curve',refs=['S1','S2','S3','S4','S5','S6'],
                           text='短端上行，长端下行。两者变化分别为{S3}和{S6}。'),
                      dict(op='series',node='orders',api='cn_pmi')],next='review'),
        dict(actions=[dict(op='conclude',node='orders',refs=['S8'],text='新订单指数为{S8}，单期读数无法确认需求趋势。'),
                      dict(op='conclude',node='drivers',refs=['S8'],text='需求的持续性仍不确定。'),
                      dict(op='gap',node='drivers',text='缺少连续的物价数据，无法判断价格压力能否持续。')],next='write'),
        dict(actions=[dict(op='conclude',node='outlook',refs=['S1','S2','S4','S5','S8'],
                           text='短端上行、长端下行。现有证据不足以判断下月方向。')],next='write'),
        dict(paragraphs=[
            dict(node='outlook',text='短端上行，长端下行。现在还不能判断下个月两者会不会同向变化。',refs=['S1','S2','S4','S5']),
            dict(node='curve',text='1年期国债收益率从{S1}升到{S2}，10年期从{S4}降到{S5}。'),
            dict(node='orders',text='新订单指数为{S8}。一个月的读数还不足以说明需求持续回升。',refs=['S8']),
            dict(node='drivers',text='缺少连续的物价数据，暂时无法判断价格压力能否持续。',refs=[])])]


def market(api,params,fields):
    if api=='yc_cb':
        status,rows=curve_source(api,params,fields)
        if params['curve_term']==10:
            rows[0]['yield']=2.6
            rows[1]['yield']=2.5
        return status,rows
    if api=='cn_pmi':
        return 'OK',[dict(month=params['end_m'],pmi010000=50.2,pmi010500=51.3,published_on=params['end_m']+'01')]
    raise AssertionError(api)


def test_followup_history_and_bidirectional_links(tmp_path,monkeypatch):
    desk,body=setup(tmp_path,RATE,review_packets(),sender=market)
    initial=desk.create(body)
    assert initial['choice']['type']=='instrument' and not initial['subscription']['calls']
    task=desk.action(initial['id'],'reply',dict(code='curve',expectedRevision=initial['revision']))
    task=step(desk,task)
    assert not any(e['kind']=='follow' for e in task['nodeBoard']['events'])
    task=step(desk,task)
    tree,=task['state']['planning_tree']['proposal']['question_trees']
    nodes={n['id']:n for n in tree['nodes']}
    assert nodes['drivers']['child_ids']==['orders']
    assert nodes['orders']['introduced']==2 and nodes['orders']['basedOn']==['S3','S6']
    event,=[e for e in task['nodeBoard']['events'] if e['kind']=='follow']
    assert event['text']==nodes['orders']['reason'] and event['round']==2
    for _ in range(3):
        task=step(desk,task)
    report=publication_view(tmp_path,task['id'])
    assert report['writerParagraphs']==4 and report['resultKind']=='LIMITED'
    assert len(report['blocks'])==4 and '制造业采购经理指数' not in report['markdown']
    assert report['judgments']['orders']['itemId']=='outlook'
    assert report['judgments']['orders']['parent']=='drivers'
    assert '0.20 个百分点' in event['text']==report['judgments']['orders']['reason']
    assert report['limitations'][0]['node']=='drivers'
    assert '2.50 %' in report['markdown'] and '51.30 点' in report['markdown']
    assert task['nodeBoard']['events'][-1]['kind']=='decision'
    assert task['nodeBoard']['events'][-1]['node']=='outlook'
    before=task['subscription']['calls']
    monkeypatch.setattr(engine,'RUNTIME','later-version')
    assert publication_view(tmp_path,task['id'])==report
    assert desk.snapshot(task['id'])['subscription']['calls']==before==5


def test_previous_unfinished_task_is_read_only(tmp_path,monkeypatch):
    desk,body=setup(tmp_path,RATE)
    task=desk.create(body)
    path=engine.folder(tmp_path,task['id'])/'state.json'
    original=path.read_bytes()
    monkeypatch.setattr(engine,'RUNTIME','later-version')
    old=desk.snapshot(task['id'])
    assert old['readOnlyReason'] and not old['subscription']['enabled']
    assert 'choice' not in old and old['subscription']['calls']==0
    with pytest.raises(ValueError,match='RESEARCH_RUNTIME_CHANGED'):
        desk.action(task['id'],'reply',dict(code='curve',expectedRevision=task['revision']))
    assert path.read_bytes()==original


def test_no_material_explains_what_to_supply(tmp_path):
    desk,body=setup(tmp_path,'过去一个月中国10年期国债利率走势如何？',[EMPTY_PLAN,EMPTY_PLAN])
    _,report=replay(desk,body)
    assert report['resultKind']=='NO_MATERIAL' and not report['citations']
    assert '缺少市场' in report['markdown'] and '请在新研究中' in report['markdown']


def test_broken_clause_keeps_only_checked_fact(tmp_path):
    packets=[
        dict(nodes=[dict(id='n',title='总体变化')],actions=[dict(op='material',node='n',id='M1')]),
        dict(actions=[dict(op='conclude',node='n',refs=['S3','S6'],text='转化率下降。')],next='write'),
        dict(paragraphs=[dict(node='n',text='转化率从{S3}降至{S6}；无法核实{S999}。'),
                         dict(node='ghost',text='不应公布{S3}。')])]
    desk,body=with_files(tmp_path,[('总表.csv',TOTALS,'')],packets)
    _,report=replay(desk,body)
    assert report['writerParagraphs']==1 and '降至' in report['blocks'][0]['text']
    assert report['blocks'][0]['spans'][0]['citation_numbers']==[1,2]
    assert all(t not in report['markdown'] for t in ['无法核实','不应公布','S999'])
