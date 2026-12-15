"""No network. Search candidates, readable originals, and changes of version are distinct."""
from datetime import date,datetime
import json
from types import SimpleNamespace

import pytest

from workbench.adaptive import scope
from workbench.adaptive.actions import apply_actions
from workbench.adaptive.documents import snippets,select_version
from workbench.adaptive.market import Market
from workbench.adaptive.public_read import PublicRead,public_url,SEARCH
from workbench.adaptive.web_material import find,open_result
from workbench.adaptive.publication import publish

ISSUER=dict(code='600123.SH',name='样本公司',issuer='样本公司股份有限公司')
SITE='https://sample.example/'
NODE='line'


def fixture(api,p,fields):
    if api=='stock_company':
        return 'OK',[dict(ts_code=ISSUER['code'],website='sample.example')]
    if api=='index_member_all':
        return 'OK',[dict(ts_code=c,name=n,l3_code='i1',l3_name='设备',in_date='20100701',out_date=None)
                     for c,n in [('600123.SH','样本公司'),('600125.SH','同行公司')] if p.get('ts_code',c)==c]
    return 'DENIED',[]


def build(tmp_path,source='public',historical=False):
    study=dict(question='样本公司的设备面临什么竞争？',sourceMode=source,historical=historical,asOf='2025-04-30',
               discovery=scope.offer(),time=dict(fiscalYears=[2024]))
    state=dict(round=1,proofs={},nodes={},actions=[],timing=dict(documentMs=0),
               resolution=dict(companies=[ISSUER],unresolved=[]))
    book=Market(tmp_path,study,state,sender=fixture)
    return book


def download(url,data,**kw):
    if url==SITE:
        return url,'<nav><a href="/etch">刻蚀设备</a><a href="/other">其他业务</a></nav>'.encode()
    if url.endswith('404'):
        raise OSError('unavailable')
    if url.endswith('empty'):
        return url,b'<title>summary only</title>'
    return url,('<title>技术介绍</title><script>生成错误的刻蚀设备信息</script>'
                '<meta name="article:published_time" content="2025-03-11T08:00">'
                '<p>自主研发的等离子体刻蚀设备，用于芯片制造中的介质层处理。</p>').encode()


def acts(book,actions,transport=download):
    packet=dict(nodes=[dict(id=NODE,title='刻蚀技术与竞争')],actions=[dict(node=NODE,**a) for a in actions])
    apply_actions(book,packet,SimpleNamespace(public_transport=transport))


def test_peers_and_search_are_only_leads_until_opened(tmp_path):
    book=build(tmp_path)
    acts(book,[dict(op='peers',ts_code=ISSUER['code']),
               dict(op='search',ts_code=ISSUER['code'],keywords=['刻蚀'])])
    assert not book.state['proofs'] and '600125.SH' in book.state['peers']
    assert book.state['candidates']['R1']['url']==SITE+'etch'
    book.state['round']+=1
    acts(book,[dict(op='open',id='R1'),dict(op='open',id='R1')])
    assert len(book.state['proofs'])==1
    p=book.state['proofs']['S1']
    assert p['versionDate']=='2025-03-11' and p['row']==1 and '错误' not in p['value']
    assert sum(c['api']=='original' and not c['cached'] for c in book.calls)==1
    assert 'R1' not in book.state['nodes'][NODE]['refs']
    with pytest.raises(ValueError,match='BAD_REF'):
        open_result(PublicRead(book,download),'other',dict(id='R1'))
    report=publish('sample',book.study,book.state,dict(paragraphs=[dict(node=NODE,text='该公司的设备用于介质层处理。',refs=['S1'])]))
    assert report['citations'][0]['evidence']['url']==SITE+'etch'


def test_missing_search_provider_does_not_mean_no_results(tmp_path,monkeypatch):
    monkeypatch.delenv('TAVILY_API_KEY',raising=False)
    book=build(tmp_path)
    acts(book,[dict(op='search',channel='web',ts_code=ISSUER['code'],keywords=['设备'])])
    assert not book.calls and book.state['actions'][0]['issues']==['SEARCH_DISABLED']
    report=publish('sample',book.study,book.state,{})
    assert '未能执行网页搜索' in report['markdown'] and '全网未发现' not in report['markdown']


def test_web_reprints_are_not_two_sources_and_summary_is_not_evidence(tmp_path,monkeypatch):
    monkeypatch.setenv('TAVILY_API_KEY','offline-fixture')
    def transport(url,data,**kw):
        if url==SEARCH:
            assert data['query']=='样本公司 刻蚀' and data['end_date']=='2025-04-30'
            return url,json.dumps(dict(results=[dict(title='转载',url=SITE+key,content='搜索摘要')
                  for key in ('first','copy','404','empty')])).encode()
        return download(url,data)
    book=build(tmp_path)
    acts(book,[dict(op='search',channel='web',ts_code=ISSUER['code'],keywords=['刻蚀']),
               *[dict(op='open',id='R'+str(i)) for i in range(1,5)]],transport)
    assert len(book.state['proofs'])==1
    assert book.state['actions'][3]['issues']==['NO_ORIGINAL']
    assert book.state['actions'][4]['issues']==['SUMMARY_ONLY']
    assert all('offline-fixture' not in json.dumps(c) for c in book.calls)


def test_local_does_not_discover_or_read_online(tmp_path):
    book=build(tmp_path,'local')
    acts(book,[dict(op='search',ts_code=ISSUER['code'],keywords=['刻蚀']),dict(op='open',id='R1'),
               dict(op='peers',ts_code=ISSUER['code'])],lambda *_:pytest.fail('network'))
    assert not book.calls
    assert all(r['issues']==['LOCAL'] for r in book.state['actions'])


def test_unverified_and_late_publication_date_do_not_support_historical_read(tmp_path):
    book=build(tmp_path,historical=True)
    reader=PublicRead(book,download)
    link,=find(reader,NODE,ISSUER,dict(keywords=['刻蚀']))
    book.study['asOf']='2024-04-30'
    with pytest.raises(ValueError,match='LATE'):
        open_result(reader,NODE,dict(id=link))
    with pytest.raises(ValueError,match='BAD_LINK'):
        public_url('file:///C:/arbitrary')


def test_revision_requires_an_actual_revised_pdf():
    def row(day,title,n):
        return dict(announcementTime=int(datetime(2025,3,day).timestamp()*1000),secCode='600123',orgId='sample',
                    announcementTitle=title,announcementId=str(n),secName='样本公司',adjunctType='PDF',
                    adjunctUrl=f'finalpage/2025-03-{day:02d}/{n}.PDF')
    rows=[row(11,'2024年年度报告',1),row(12,'2024年年度报告摘要',2),row(18,'2024年年度报告更正公告',3)]
    def select():
        blob=json.dumps(dict(announcements=rows,hasMore=False,totalAnnouncement=len(rows))).encode()
        return select_version(blob,'600123.SH','sample',2024,date(2025,4,30))
    with pytest.raises(ValueError,match='AMBIGUOUS_VERSION'):
        select()
    rows.append(row(19,'2024年年度报告（修订版）',4))
    assert select()['announcement_id']=='4'
    rows.append(row(20,'2024年年度报告更正公告',5))
    with pytest.raises(ValueError,match='AMBIGUOUS_VERSION'):
        select()


def test_cross_page_heading_and_units_retained():
    doc=dict(document_id='report',ts_code=ISSUER['code'],reporting_period=2024,sha256='a'*64,published_on='2025-03-11')
    pages={36:'单位:元 币种:人民币\n主营业务分产品情况\n分产品 营业收入 营业成本\n设备甲 400.00 300.00',
           37:'设备乙 120.00 90.00\n主营业务分地区情况\n境外 55.00 35.00'}
    proofs=snippets(doc,pages,['分产品'],products=True)
    assert [p['row'] for p in proofs]==[36,37]
    assert '单位' in proofs[0]['value'] and '营业收入' in proofs[0]['value']
    assert '设备乙' in proofs[1]['value'] and '境外' not in proofs[1]['value']


def test_local_table_is_a_numeric_source_even_without_market_data(tmp_path):
    from workbench.adaptive.actions import remember
    from workbench.adaptive.documents import reconcile
    book=build(tmp_path,'local')
    acts(book,[])
    state=book.state
    for year,sales in ((2023,300),(2024,450)):
        doc=dict(document_id=str(year),ts_code=ISSUER['code'],reporting_period=year,
                 sha256=str(year)*16,published_on=f'{year+1}-03-01')
        pages={8:f'单位:万元 币种:人民币\n主营业务分产品情况\n分产品 {year}年营业成本 {year}年营业收入\n设备甲 100.00 {sales}.00',
               9:'设备乙 90.00 120.00\n主营业务分地区情况\n境外 55.00 35.00'}
        for p in snippets(doc,pages,['分产品'],products=True):
            remember(state,NODE,p)
    reconcile(state)
    reconcile(state)
    facts=state['proofs']
    cells=[(r,p) for r,p in facts.items() if p['api']=='filing_cell']
    assert len(cells)==4 and not book.calls
    current=next(r for r,p in cells if p['item']=='设备甲' and p['period']=='20241231')
    assert facts[current]['value']=='4500000' and facts[current]['cell']['row']==8
    yoy=next(r for r,p in facts.items() if p.get('unit')=='%' and p['item']=='设备甲')
    text=f'2024年设备甲的收入为{{{current}}}，同比增加{{{yoy}}}。还有2024亿元。'
    report=publish('local',book.study,state,dict(paragraphs=[dict(node=NODE,text=text)]))
    assert '50.00 %' in report['markdown'] and '2024亿元' not in report['markdown']
    assert len(report['citations'][0]['verification'])==2
    # A conflicting later observation invalidates only the affected series.
    remember(state,NODE,dict(api='fina_mainbz',company=ISSUER['code'],period='20241231',
             category='P',group='明细',item='设备甲',field='bz_sales',value='1234',label='主营收入',unit='元'))
    reconcile(state)
    assert facts[current]['disputed'] and facts[yoy]['disputed']
    assert all(not p.get('disputed') for _,p in cells if p['item']=='设备乙')


def test_narrative_prefers_products_over_notes():
    doc=dict(document_id='report',ts_code=ISSUER['code'],reporting_period=2024,sha256='a'*64,published_on='2025-03-11')
    pages={192:'主营业务 1000.00 2000.00 3000.00 4000.00',14:'公司主要从事半导体设备研发，主要产品包括刻蚀设备。'}
    assert [p['row'] for p in snippets(doc,pages,['主营业务','刻蚀'])]==[14]


def test_supplement_reopens_only_its_ancestors(tmp_path):
    book=build(tmp_path)
    desk=SimpleNamespace(public_transport=download)
    def batch(nodes,actions):
        apply_actions(book,dict(nodes=nodes,actions=actions),desk)
    def conclusion(node,ref):
        return dict(node=node,op='conclude',text='原文提到等离子体刻蚀设备。',refs=[ref])
    batch([dict(id=k,title=k,parent='root' if k=='branch' else None) for k in ('root','branch','other')],
          [dict(op='search',node='branch',ts_code=ISSUER['code'],keywords=['刻蚀']),dict(op='open',node='branch',id='R1'),
           conclusion('root','S1'),conclusion('branch','S1')])
    nodes=book.state['nodes']
    assert nodes['root']['adopted']==['S1']
    nodes['other'].update(conclusion='独立判断')
    batch([dict(id='extra',title='确认设备用途',parent='branch')],[conclusion('root','S1')])
    assert not nodes['root']['conclusion'] and not nodes['branch']['adopted']
    assert 'AWAIT_CHILD' in nodes['root']['issues']
    batch([], [dict(op='search',node='extra',ts_code=ISSUER['code'],keywords=['刻蚀']),
               dict(op='open',node='extra',id='R2'),conclusion('root','S1'),conclusion('branch','S1'),conclusion('extra','S1')])
    assert nodes['root']['adopted']==['S1'] and not nodes['root']['issues']
    assert nodes['other']['conclusion']=='独立判断'
    assert len([c for c in book.calls if not c['cached']])==3


def test_written_sentences_survive_a_broken_ref_or_unsupported_reason(tmp_path):
    book=build(tmp_path)
    acts(book,[dict(op='search',ts_code=ISSUER['code'],keywords=['刻蚀']),dict(op='open',id='R1')])
    from workbench.adaptive.actions import remember
    remember(book.state,NODE,dict(api='income',field='revenue',company=ISSUER['code'],label='营业收入',
                                   value='300',unit='元',period='20241231'))
    packet=dict(paragraphs=[dict(node=NODE,text='公司收入为{S2}。收入增长主要由价格上涨带动。利润为{S87}。',refs=['S2']),
                            dict(node=NODE,text='公司研发刻蚀设备。',refs=['S1'])])
    report=publish('sample',book.study,book.state,packet)
    assert report['resultKind']=='LIMITED' and report['writerParagraphs']==2
    assert [r['text'] for r in report['blocks']]==['公司收入为300.00 元。','公司研发刻蚀设备。']


def test_statement_duplicates_ignore_only_update_flag(tmp_path):
    book=build(tmp_path)
    rec=dict(ts_code=ISSUER['code'],ann_date='20250301',report_type='1',end_date='20241231',revenue=70)
    def execute(path,other):
        sender=lambda *a:('OK',[dict(rec,update_flag='0'),dict(rec,update_flag='1',**other)])
        run=Market(path,book.study,book.state,sender=sender)
        return run.execute(run.prepare('income',ISSUER['code'],'revenue',period=2024),NODE)
    proofs,issues=execute(tmp_path/'same',{})
    assert not issues and len(proofs)==1 and proofs[0]['rowKey']['update_flag']=='1'
    assert execute(tmp_path/'different',dict(revenue=80))==([],['CONFLICT'])


def test_sector_sample_counts_and_partial_cash_are_invariant(tmp_path):
    from workbench.adaptive.industry import panel
    codes=['600001.SH','600002.SH','600003.SH','600004.SH']
    def feed(api,params,fields):
        if api=='index_classify':
            return 'OK',[dict(industry_name='半导体设备',index_code='i1',level='L3',src='SW2021')]
        if api=='index_member_all':
            return 'OK',[dict(ts_code=code,name='甲乙丙丁'[int(code[5])-1],l3_code='i1',in_date='20210101')
                         for code in codes+codes[:1]]
        if api=='stock_company':
            return 'OK',[dict(ts_code=code,main_business='半导体设备'+('零部件' if code=='600004.SH' else '研发')) for code in codes]
        i=int(params['ts_code'][5])-1
        result=[]
        for year in (2023,2024):
            if year==2024 and i==2 and api=='cashflow':
                continue
            result.append(dict(ts_code=params['ts_code'],report_type='1',end_date=str(year)+'1231',
                               ann_date=str(year+1)+'0301',revenue=([100,50,50] if year==2023 else [160,45,45])[i],
                               n_cashflow_act=([8,6,4] if year==2023 else [3,5,None])[i]))
        return 'OK',result
    for order in ('a','b'):
        book=build(tmp_path/order)
        book.study.update(kind='INDUSTRY',question='半导体设备企业这两年表现如何？',time=dict(fiscalYears=[2023,2024]))
        book.sender=feed
        book.state['resolution']=scope.discover(book.study,[])
        if order=='a':
            acts(book,[dict(op='panel',fields=['revenue','n_cashflow_act'])])
        else:
            acts(book,[dict(op='panel',fields=['revenue'])])
            assert set(book.state['sector']['metrics'])=={'revenue'}
            desk=SimpleNamespace(public_transport=download)
            apply_actions(book,dict(nodes=[dict(id='ocf',title='现金')],actions=[
                dict(node='ocf',op='panel',fields=['n_cashflow_act'])]),desk)
            assert not book.state['nodes'][NODE]['issues']
            assert all(book.state['proofs'][r]['field']=='n_cashflow_act' for r in book.state['nodes']['ocf']['refs'])
        st=book.state
        assert len(st['resolution']['companies'])==3 and len(st['sector']['candidates'])==4
        metrics=st['sector']['metrics']
        sales=metrics['revenue']
        def number(key):
            return float(st['proofs'][sales['refs'][key]]['value'])
        assert [number(k) for k in ('growth','count','up','median','excluding')]==[25,3,1,-10,-10]
        assert sales['leader']=='甲' and metrics['n_cashflow_act']['matched']==2
        assert st['nodes'][NODE if order=='a' else 'ocf']['issues']==['INCOMPLETE_SAMPLE']
        report=publish(order,book.study,st,dict(paragraphs=[dict(node=NODE,text='合计增速为{'+sales['refs']['growth']+'}。')]))
        assert report['resultKind']=='LIMITED' and '25.00 %' in report['blocks'][0]['text']
        assert len(report['sample']['links'])==11
        panel(book,NODE,{})
        assert len(book.calls)==9
        codes.reverse()


def test_no_current_sector_used_as_historical_sample(tmp_path):
    book=build(tmp_path,historical=True)
    book.study['time']['fiscalYears']=[2023,2024]
    acts(book,[dict(op='panel')])
    assert not book.calls and book.state['nodes'][NODE]['issues']==['NO_HISTORY']


@pytest.mark.parametrize('question,labels',[
    ('债券全价100→99，收息3，账面现金120，受限50，到期100，能判断违约吗？',{'持有回报':2,'静态资金缺口':30,'价格回报':-1}),
    ('股价100→98，现金分红4，持有回报如何？',{'价格回报':-2,'持有回报':2}),
    ('假设美元金价上涨10%，美元兑人民币汇率变动-5%，黄金表现如何？',{'人民币计价回报':4.5}),
    ('债券全价100，收息3，缺期末估值',{}),
    ('已含分红的股价100→98，现金分红4',{'价格回报':-2})])
def test_scenario_binds_to_verbatim_question_only(tmp_path,question,labels):
    book=build(tmp_path)
    book.study.update(question=question)
    acts(book,[dict(op='scenario',fake_price=9999)])
    assert not book.calls
    facts=book.state['proofs'].values()
    assert all(p['excerpt'] in question for p in facts if p['api']=='assumption')
    assert {p['label']:float(p['value']) for p in facts if p['api']=='formula'}==labels
    if not labels:
        assert 'NO_CASHFLOWS' in book.state['nodes'][NODE]['issues']


def series_book(path,q):
    study=scope.mandate(dict(question=q,grant=dict(maximumCalls=14,totalSeconds=3600),sourceMode='public',discovery=scope.offer()))
    book=build(path)
    book.study=study
    book.state['resolution']=scope.discover(study,[])
    return book


def test_vintage_and_missing_release_date(tmp_path):
    rows=[dict(month='202503',published_on='2025-04-10',nt_yoy=-1),
          dict(month='202503',published_on='2025-05-10',nt_yoy=1)]
    book=series_book(tmp_path,'站在2025-04-30，2025年3月CPI如何？')
    book.sender=lambda *a:('OK',rows)
    acts(book,[dict(op='series',api='cn_cpi')])
    assert book.state['proofs']['S1']['value']=='-1'
    other=series_book(tmp_path/'alt',book.study['question'])
    other.sender=lambda *a:('OK',[dict(month='202503',nt_yoy=1)])
    acts(other,[dict(op='series',api='cn_cpi')])
    assert not other.state['proofs'] and other.state['nodes'][NODE]['issues']==['NO_VINTAGE']


def test_no_fx_still_has_gold_prices(tmp_path):
    book=series_book(tmp_path,'2025-02-24至2025-02-28，国际金价和人民币黄金为何不同？')
    assert book.study['time']['fiscalYears']==[2025]
    book.sender=lambda *a:('OK',[dict(trade_date=d,close=c,ts_code='Au99.99') for d,c in
                                  [('20250224',10),('20250228',11),('20250303',12)]])
    acts(book,[dict(op='series',api='sge_daily')])
    assert book.state['nodes'][NODE]['issues']==['NO_FX']
    assert book.state['proofs']['S4']['display']=='10.00 %'
    answer=publish('gold',book.study,book.state,dict(paragraphs=[dict(node=NODE,text='国内金价涨幅为{S4}。')]))
    assert answer['resultKind']=='LIMITED' and '10.00 %' in answer['markdown']


def test_yield_falls_back_to_official_curve(tmp_path):
    book=series_book(tmp_path,'2025年2月24日至2月28日10年期国债收益率如何？')
    def fallback(url,data,**kw):
        assert 'startDate=2025-02-24&endDate=2025-02-28&gjqx=10' in url
        return url,json.dumps(dict(heList=[dict(workTime='2025-02-24',tenYear='2.00'),
                                             dict(workTime='2025-02-28',tenYear='2.02')])).encode()
    acts(book,[dict(op='series',api='yc_cb')],fallback)
    assert [c['status'] for c in book.calls]==['DENIED','OK']
    assert book.state['proofs']['S3']['display']=='0.02 个百分点'
    assert book.state['proofs']['S2']['api']=='chinabond'


def test_component_ranking_links_each_actual_delta_not_total(tmp_path):
    book=build(tmp_path)
    def source(api,params,fields):
        amounts=(120,80,40) if params['period']=='20241231' else (100,55,45)
        return 'OK',[dict(ts_code=ISSUER['code'],bz_item=n,bz_code='P',curr_type='CNY',end_date=params['period'],bz_sales=v)
                     for n,v in zip(('产品','清洗设备','封装设备'),amounts)]
    book.sender=source
    acts(book,[dict(op='query',api='fina_mainbz',fields='bz_sales',ts_code=ISSUER['code'],periods=[2023,2024])])
    facts=book.state['proofs']
    totals=[k for k,p in facts.items() if p.get('group')=='合计']
    text='清洗设备是最大产品，也是主要增长来源。封装设备是最大产品。'
    answer=publish('sample',book.study,book.state,dict(paragraphs=[dict(node=NODE,text=text,refs=totals)]))
    first=answer['blocks'][0]
    assert first['text']=='清洗设备是最大产品，也是主要增长来源。'
    proofs=[answer['citations'][n-1]['evidence'] for n in first['spans'][0]['citation_numbers']]
    assert [p['item'] for p in proofs]==['清洗设备','封装设备']*2
    assert [p['value'] for p in proofs]==['80','40','25','-5']
