"""Issuer comparisons through the task, evidence and publication interfaces."""
import pytest

from test_adaptive_research import BYD, setup, step, run, publication_view
from test_adaptive_reasoning import pending

QUESTION='假设现在是2025年4月30日，只使用当时已经公开的信息。北方华创和盛美上海这两家公司过去一年的经营表现怎么样？'


@pytest.mark.parametrize('question,expected,unresolved',[
    (QUESTION,['002371.SZ','688082.SH'],[]),
    ('比较北方华创、盛美上海与比亚迪这三家企业的增长质量',['002371.SZ','688082.SH',BYD],[]),
    ('北方华创和比亚迪电子这两家公司过去一年的业绩',['002371.SZ'],['比亚迪电子']),
])
def test_issuer_boundary_in_natural_comparisons(tmp_path,question,expected,unresolved):
    desk,body=setup(tmp_path,question)
    task=desk.create(body)
    assert task['companies']==expected
    assert task['resolution']['unresolved']==unresolved
    assert not task['subscription']['calls']


def financial_plan():
    return dict(nodes=[dict(id='r',title='增长是否有支撑？'),
                       dict(id='profit',title='利润增速？',parent='r'),
                       dict(id='quality',title='增长质量如何？',parent='r'),
                       dict(id='cash',title='经营现金流跟上了吗？',parent='quality')],
                actions=[dict(node='profit',op='query',ts_code=BYD,api='income',periods=[2023,2024],fields='n_income_attr_p'),
                         dict(node='cash',op='query',ts_code=BYD,api='cashflow',periods=[2023,2024],fields='n_cashflow_act')])


def decision(key,*refs):
    return dict(node=key,op='conclude',refs=list(refs),text='利润增长快于经营现金流。')


def test_financial_observations_cross_branches_before_bottom_up_summary(tmp_path):
    packets=[financial_plan(),dict(actions=[decision('profit','S4'),decision('cash','S2','S4','S8'),
        decision('quality','S2','S4','S8'),decision('r','S4','S8')],next='write'),
        dict(paragraphs=[dict(node='r',claims=[
            dict(kind='inference',text='归母净利润增长{S4}，快于经营现金流的{S8}。',refs=['S4','S8'])])])]
    desk,body=setup(tmp_path,packets=packets)
    task=step(desk,step(desk,desk.create(body)))
    assert not any(a['issues'] for a in task['diagnostics']['actions'])
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert set(pending(desk,task)['nodes']['r']['adopted'])=={'S4','S8'}
    task=step(desk,task)
    assert task['subscription']['calls']==3 and len(task['diagnostics']['calls'])==5
    assert '快于经营现金流' in publication_view(tmp_path,task['id'])['markdown']


@pytest.mark.parametrize('fix',[True,False])
def test_late_bad_reference_gets_one_local_correction_without_repeating_reads(tmp_path,fix):
    initial=financial_plan()
    initial['actions']=initial['actions'][:1]
    failed=dict(actions=[decision('cash','S999'),decision('quality','S8'),decision('r','S8')],next='write')
    correction=dict(actions=[decision('cash','S8'),decision('quality','S8'),decision('r','S4','S8')],next='write')
    packets=[initial,dict(actions=[decision('profit','S4'),financial_plan()['actions'][1]]),
        failed,correction if fix else failed,
        dict(paragraphs=[dict(node='profit',text='归母净利润增长{S4}。',refs=['S4'])])]
    desk,body=setup(tmp_path,packets=packets)
    task=desk.create(body)
    for _ in range(3):
        task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='ANALYSIS'
    info=pending(desk,task)
    assert list(info['agenda']['repairRefs'])==['cash']
    assert 'S8' in info['agenda']['repairRefs']['cash']
    assert 'S999' not in info['facts']
    task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert bool(pending(desk,task)['nodes']['r'].get('adopted')) is fix
    task=step(desk,task)
    report=publication_view(tmp_path,task['id'])
    assert task['subscription']['calls']==5 and len(task['diagnostics']['calls'])==5
    assert '20.00 %' in report['markdown']
    assert report['resultKind']==('PUBLISHED' if fix else 'LIMITED')
    if not fix:
        rows={n['nodeId']:n for n in task['nodeBoard']['versions']}
        assert rows['cash']['statusLabel']=='引用未核准'
        assert rows['quality']['statusLabel']=='子结论待核实'
        assert '引用' in rows['cash']['conclusion']


def test_article_keeps_scope_limit_and_still_checks_positive_causal_claims(tmp_path):
    limit='由于缺少已核准的盈利能力、利润经常性和经营现金流判断，尚不能据此确认增长质量有多高。'
    packets=[financial_plan(),dict(actions=[decision('profit','S4'),decision('cash','S8'),
        decision('quality','S8'),decision('r','S4','S8')],next='write'),
        dict(paragraphs=[dict(node='r',claims=[
            dict(kind='fact',text='归母净利润增长{S4}。',refs=['S4']),
            dict(kind='limit',text=limit,refs=[]),
            dict(kind='limit',text='由于缺少订单，利润下降。',refs=[])])])]
    desk,body=setup(tmp_path,packets=packets)
    task=desk.create(body)
    for _ in packets.copy():
        task=step(desk,task)
    text=publication_view(tmp_path,task['id'])['markdown']
    assert limit in text and '利润下降' not in text


@pytest.mark.parametrize('fields',['bz_sales','bz_sales,bz_cost','bz_sales,bz_cost,bz_profit'])
def test_dated_product_tables_cover_periods_without_undated_api_or_mixed_groups(tmp_path,fields):
    import json
    from test_adaptive_reasoning import state_of
    def fixture(year):
        pages=[f"""营业收入构成
单位:元
{year}年 {year-1}年
同比增减
金额 占营业收入比重 金额 占营业收入比重
分行业
设备 995.00 100% 900.00 100% 10.56%
分产品
设备 {year-1904}.00 100% {year-1905}.00 100% 0.84%
分地区
华北 120.00 100% 119.00 100% 0.84%
单位:元
16""",f"""企业{year}年年度报告全文
营业收入比上 营业成本比上 毛利率比上年
营业收入 营业成本 毛利率
年同期增减 年同期增减 同期增减
分行业
设备 995.00 500.00 49.75% 10.56% 10% 1%
分产品
设备 {year-1904}.00 {year-1964}.00 50% 0.84% 1.69% 0%
分地区"""]
        if year==2023:
            pages[0]=pages[0].replace('2023年 2022年','2023 年 2022 年')
            pages[1]=pages[1].replace('营业成本 毛利率','营业成本 毛利率 营业收入比上')
        file=tmp_path/f'{year}.jsonl'
        file.write_text('\n'.join(json.dumps(dict(pdf_page=i,normalized_text=p)) for i,p in enumerate(pages,16)),encoding='utf8')
        doc=dict(ts_code=BYD,document_id=f'annual-{year}',reporting_period=year,
                 published_on=f'{year+1}-03-01',sha256=str(year)*16)
        return dict(status='READY',manifest=doc,snapshot=dict(pages_path=file.name))
    plan=dict(nodes=[dict(id='p',title='分产品收入与成本？')],actions=[dict(
        node='p',op='fetch',code="def f(query, code, periods):\n    return [query('fina_mainbz', ts_code=code, period=p, type='P', fields='"+fields+"') for p in periods]",
        args=dict(code=BYD,periods=['20231231','20241231']))])
    desk,body=setup(tmp_path,'截至2025年4月30日，比亚迪2023年和2024年分产品收入如何？',[plan])
    desk._filings=lambda:[fixture(2024),fixture(2023)]
    task=step(desk,desk.create(body))
    state=state_of(desk,task)
    assert not [c for c in state['calls'] if c['api']=='fina_mainbz']
    assert not state['nodes']['p']['issues'] and not state['nodes']['p'].get('missing')
    cells=[p for p in state['proofs'].values() if p['api']=='filing_cell']
    assert {p['item'] for p in cells}=={'设备'}
    assert {(p['period'],int(float(p['value']))) for p in cells if p['field']=='bz_sales'}=={('20231231',119),('20241231',120)}
    assert all(p['cell']['regions'] and p['versionDate']<='2025-04-30' for p in cells)
    if fields=='bz_sales':
        assert {p['document'] for p in cells}=={'annual-2024'}
    else:
        assert {(p['period'],int(float(p['value']))) for p in cells if p['field']=='bz_cost'}=={('20231231',59),('20241231',60)}
        if 'bz_profit' in fields:
            profit=[p for p in state['proofs'].values() if p['field']=='bz_profit']
            assert len(profit)==2
            for p in profit:
                assert p['api']=='formula' and '毛利' in p['label'] and float(p['value'])==60
                operands=[state['proofs'][r] for r in p['inputs'].values()]
                assert len({q['sha256'] for q in operands})==1
                assert {q['field'] for q in operands}=={'bz_sales','bz_cost'}


def test_verified_published_filing_covers_earlier_cutoff_without_requery(tmp_path):
    from test_adaptive_continuation import archive
    archive(tmp_path,'2025-05-30')
    plan=dict(nodes=[dict(id='n',title='归母净利润？')],actions=[
        dict(op='document',node='n',ts_code=BYD,year=2024,keywords=['归母净利润'])])
    desk,body=setup(tmp_path,'截至2025年4月30日，比亚迪2024年利润如何？',[plan])
    desk.public_transport=lambda *args,**kw: pytest.fail('already verified through the cutoff')
    task=step(desk,desk.create(body))
    assert not task['diagnostics']['actions'][0]['issues']
    assert [c['api'] for c in task['diagnostics']['calls']]==['stock_basic']


def test_statement_divergence_shows_both_sides_when_new_cash_arrives_later(tmp_path):
    from test_adaptive_research import fixture
    def opposite(api,params,fields):
        status,rows=fixture(api,params,fields)
        if api=='cashflow' and params['period']=='20241231':
            rows[0]['n_cashflow_act']=95
        return status,rows
    plan=financial_plan()
    cash=plan['actions'].pop()
    packets=[plan,dict(actions=[decision('profit','S4'),cash])]
    desk,body=setup(tmp_path,'截至2025年4月30日，比亚迪经营增长的质量如何，能否持续？',packets,sender=opposite)
    task=desk.create(body)
    first=pending(desk,task)
    task=step(desk,step(desk,task))
    info=pending(desk,task)
    signal,=info['signals']
    assert signal['type']=='statements'
    assert all(r in info['facts'] for r in signal['refs'])
    assert signal['company']==BYD and signal['refs']==['S3','S7']
    assert 'S1' not in info['facts']
    assert {'income','cashflow','balancesheet'}<=first['catalog'].keys()


def test_fetch_accepts_the_same_periods_as_direct_query_and_rejects_overflow(tmp_path):
    def fetch(periods):
        return dict(node='p',op='fetch',args=dict(codes=[BYD,'002371.SZ'],periods=periods),
                    code="def fetch(query, codes, periods):\n    return [query('income', ts_code=c, periods=periods, fields='n_income_attr_p') for c in codes]")
    plan=dict(nodes=[dict(id='p',title='两家公司利润？')],actions=[
        fetch(['20231231','20241231']),fetch([2024]*13),fetch([2030])])
    desk,body=setup(tmp_path,'北方华创和比亚迪2023、2024年利润如何？',[plan])
    task=step(desk,desk.create(body))
    a,b,c=task['diagnostics']['actions']
    assert not a['issues'] and len(a['reads'])==4
    assert b['issues']==['LIMIT'] and not b['reads']
    assert c['issues']==['WRONG_SCOPE'] and not c['reads']


def test_announcement_accepts_dated_report_topic_and_filters_year_and_cutoff(tmp_path):
    import json
    from test_adaptive_announcements import CODE, NAME, REGISTRY, SEARCH_URL, SEARCH, event
    def transport(url,data,**kw):
        if url==REGISTRY:
            return url,json.dumps(dict(stockList=[dict(code=CODE[:6],category='A股',orgId='abc',zwjc=NAME)])).encode()
        assert url==SEARCH_URL
        return url,json.dumps(dict(announcements=[
            event('2025-04-09','1','2025年第一季度报告'),
            event('2025-04-19','2','2024年第一季度报告'),
            event('2025-05-09','3','2025年第一季度报告')])).encode()
    plan=dict(nodes=[dict(id='cause',title='盈利变化？')],actions=[
        dict(SEARCH,keywords=[term],start='2025-01-01',end='2025-04-30')
        for term in ('2025年第一季度报告','2025年任意词')])
    desk,body=setup(tmp_path,'截至2025年4月30日，样本科技经营表现怎么样？',[plan],sender=lambda *a:('DENIED',[]))
    desk.public_transport=transport
    task=step(desk,desk.create(body))
    a,b=task['diagnostics']['actions']
    assert not a['issues'] and b['issues']==['BAD_QUERY']
    assert list(pending(desk,task)['linksOnly'])==['R1']


def test_prior_sibling_summary_is_citable_without_reopening_its_detail(tmp_path):
    packets=[financial_plan(),dict(actions=[decision('profit','S4'),decision('cash','S8')]),
        dict(actions=[decision('quality','S4','S8'),decision('r','S4','S8')],next='write')]
    desk,body=setup(tmp_path,packets=packets)
    task=step(desk,step(desk,desk.create(body)))
    info=pending(desk,task)
    assert info['childResults']['r'][0]['adopted']==['S4'] and 'S1' not in info['facts']
    task=step(desk,task)
    assert task['state']['pending']['identity']['role']=='WRITER'
    assert not any(a['issues'] for a in task['diagnostics']['actions'])


def test_parent_article_does_not_append_child_companion_columns(tmp_path):
    plan=financial_plan()
    plan['actions'][0]['fields']='n_income_attr_p,n_income'
    from test_adaptive_research import fixture
    def provider(api,params,fields):
        status,rows=fixture(api,params,fields)
        if api=='income':
            rows[0]['n_income']=500
        return status,rows
    desk,body=setup(tmp_path,packets=[plan],sender=provider)
    task=step(desk,desk.create(body))
    facts=pending(desk,task)['facts']
    p,c=[next(k for k,v in facts.items() if v['field']==metric and v['unit']=='%')
         for metric in ('n_income_attr_p','n_cashflow_act')]
    assert any(v['field']=='n_income' for v in facts.values())
    packets=[plan,dict(actions=[decision('profit',p),decision('cash',c),decision('quality',c),decision('r',p,c)],next='write'),
        dict(paragraphs=[dict(node='r',text='归母净利润增长{'+p+'}，经营现金流增长{'+c+'}。',refs=[p,c])])]
    desk,body=setup(tmp_path,packets=packets,sender=provider)
    result=run(desk,body)
    report=publication_view(tmp_path,result['id'])
    assert report['writerParagraphs']==len(report['blocks'])==1
