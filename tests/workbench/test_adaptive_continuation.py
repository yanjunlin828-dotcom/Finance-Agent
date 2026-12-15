"""Source discovery, follow-through and partial writing across subscription steps. No network."""
from test_adaptive_research import BYD, fixture, publication_view, run, setup
from test_adaptive_sources import SITE, download


def company(api, params, fields):
    if api=='stock_company':
        return 'OK',[dict(ts_code=BYD,website=SITE)]
    return fixture(api,params,fields)


def test_new_lead_during_analysis_is_read_before_writing(tmp_path):
    packets=[
        dict(nodes=[dict(id='profit',title='盈利'),dict(id='product',title='产品')],
             actions=[dict(op='query',node='profit',api='income',ts_code=BYD,period=2024,fields='n_income_attr_p')]),
        dict(actions=[dict(op='search',node='product',ts_code=BYD,keywords=['刻蚀'])],next='write'),
        dict(actions=[dict(op='open',node='product',id='R1')],next='write'),
        dict(paragraphs=[dict(node='profit',text='归母净利润为{S1}。'),
                         dict(node='product',text='设备用于介质层处理。',refs=['S2'])])]
    desk,body=setup(tmp_path,'比亚迪2024年盈利和产品如何？',packets,sender=company)
    desk.public_transport=download
    t=run(desk,body)
    report=publication_view(tmp_path,t['id'])
    assert [r['role'] for r in t['diagnostics']['history']]==['PLANNER','ANALYSIS','ANALYSIS','WRITER']
    assert report['writerParagraphs']==2 and report['citations'][-1]['evidence']['url']==SITE+'etch'
    assert sum(c['api']=='income' for c in t['diagnostics']['calls'])==1


def test_failed_open_can_use_a_different_candidate_and_never_retries_same_page(tmp_path):
    def get(url,data,**kwargs):
        if url==SITE:
            return url,'<a href="/404">刻蚀方案</a><a href="/etch">刻蚀设备</a>'.encode()
        return download(url,data)
    packets=[
        dict(nodes=[dict(id='product',title='产品')],
             actions=[dict(op='search',node='product',ts_code=BYD,keywords=['刻蚀'])]),
        dict(actions=[dict(op='open',node='product',id='R1')],next='review'),
        dict(actions=[dict(op='open',node='product',id='R2')],next='write'),
        dict(paragraphs=[dict(node='product',text='设备用于介质层处理。',refs=['S1'])])]
    desk,body=setup(tmp_path,'比亚迪的产品有哪些？',packets,sender=company)
    desk.public_transport=get
    t=run(desk,body)
    report=publication_view(tmp_path,t['id'])
    assert report['resultKind']=='PUBLISHED' and '介质层' in report['markdown']
    assert t['diagnostics']['actions'][1]['issues']==['NO_ORIGINAL']
    assert sum(c.get('url')==SITE+'404' for c in t['diagnostics']['calls'])==1


def test_repeated_search_does_not_force_another_round(tmp_path):
    search=dict(op='search',node='p',ts_code=BYD,keywords=['刻蚀'])
    packets=[dict(nodes=[dict(id='p',title='产品')],actions=[search]),dict(actions=[search],next='write')]
    desk,body=setup(tmp_path,'比亚迪的产品有哪些？',packets,sender=company)
    desk.public_transport=download
    task=run(desk,body)
    assert task['subscription']['calls']==2
    assert publication_view(tmp_path,task['id'])['resultKind']=='NO_MATERIAL'


def archive(root,checked,year=2024):
    from hashlib import sha256
    from workbench.adaptive import filings
    blob=b'%PDF-annual'
    doc=dict(document_id='cninfo-annual',ts_code=BYD,reporting_period=year,published_on='2025-03-01',
             announcement_id='123',sha256=sha256(blob).hexdigest(),source_url='https://static.cninfo.com.cn/finalpage/2025-03-01/123.PDF')
    company=dict(name='比亚迪',code=BYD,issuer='比亚迪股份有限公司')
    pages={10:'主要会计数据和财务指标\n2024 年 2023 年 本年比上年增减 2022 年\n'
           '营业收入(元) 500.00 400.00 25.00% 210.00\n'
           '归属于上市公司股东的净利润(元) 120.00 100.00 20.00% 80.00\n基本每股收益'}
    filings.register(root,company,doc,blob,pages,checked)
    return doc,company,pages


def test_denied_financial_endpoint_recovers_only_matching_annual_cells(tmp_path):
    from workbench.adaptive import scope
    archive(tmp_path,scope.offer()['createdOn'])
    def provider(api,params,fields):
        return ('DENIED',[]) if api=='income' else fixture(api,params,fields)
    packets=[dict(nodes=[dict(id='a',title='归母和合并净利润')],
                  actions=[dict(op='query',node='a',api='income',ts_code=BYD,
                                periods=[2023,2024],fields='n_income_attr_p,n_income')]),
             dict(next='write'),dict(paragraphs=[dict(node='a',text='归母净利润由{S1}升至{S2}。')])]
    desk,body=setup(tmp_path,'比亚迪2024年归母和合并净利润如何？',packets,sender=provider)
    desk.public_transport=lambda *args,**kw: (_ for _ in ()).throw(AssertionError('unexpected network'))
    t=run(desk,body)
    report=publication_view(tmp_path,t['id'])
    assert '100.00 元' in report['markdown'] and '120.00 元' in report['markdown']
    assert report['resultKind']=='LIMITED'
    gap=report['limitations'][0]['text']
    assert '合并净利润' in gap and '归母' not in gap
    assert all(c['evidence']['api']=='filing_cell' for c in report['citations'])
    assert sum(c['api']=='income' for c in t['diagnostics']['calls'])==1


def test_already_filled_gap_does_not_reappear_and_no_new_search(tmp_path):
    from workbench.adaptive import scope
    archive(tmp_path,scope.offer()['createdOn'])
    def provider(api,params,fields):
        return ('EMPTY',[]) if api=='income' else fixture(api,params,fields)
    packets=[dict(nodes=[dict(id='a',title='归母净利润')],
                  actions=[dict(op='query',node='a',api='income',ts_code=BYD,period=2024,fields='n_income_attr_p')]),
             dict(next='write'),dict(paragraphs=[dict(node='a',text='归母净利润为{S1}。')])]
    desk,body=setup(tmp_path,'比亚迪2024年归母净利润如何？',packets,sender=provider)
    t=run(desk,body)
    report=publication_view(tmp_path,t['id'])
    assert report['resultKind']=='PUBLISHED' and report['limitations']==[]
    assert '120.00 元' in report['markdown'] and len(report['citations'])==1
    assert t['diagnostics']['calls'][-1]['status']=='EMPTY'


def test_same_disclosure_on_a_later_day_needs_only_the_directory_and_version(tmp_path):
    from datetime import datetime
    import json
    from workbench.adaptive import documents
    doc,company,_=archive(tmp_path,'2025-04-01')
    def get(url,data,**kw):
        if url==documents.REGISTRY:
            return url,json.dumps(dict(stockList=[dict(code=BYD[:6],category='A股',orgId='org',zwjc=company['name'])])).encode()
        assert url==documents.SEARCH_URL, 'the checked PDF should not be downloaded again'
        row=dict(announcementTime=int(datetime(2025,3,1,tzinfo=documents.CN_TIME).timestamp()*1000),
                 secCode=BYD[:6],orgId='org',announcementTitle='2024年年度报告',announcementId='123',
                 adjunctType='PDF',adjunctUrl=doc['source_url'].split('.cn/')[1])
        return url,json.dumps(dict(announcements=[row],totalAnnouncement=1,hasMore=False)).encode()
    packets=[dict(nodes=[dict(id='a',title='归母净利润')],
                  actions=[dict(op='document',node='a',ts_code=BYD,year=2024,keywords=['归母净利润'])]),
             dict(next='write'),dict(paragraphs=[dict(node='a',text='归母净利润为{S1}。')])]
    desk,body=setup(tmp_path,'比亚迪2024年归母净利润如何？',packets)
    desk.public_transport=get
    t=run(desk,body)
    report=publication_view(tmp_path,t['id'])
    assert report['resultKind']=='PUBLISHED' and '120.00 元' in report['markdown']
    assert [c['api'] for c in t['diagnostics']['calls']]==['stock_basic','cninfo_issuers','cninfo_search']
    assert report['citations'][0]['evidence']['sha256']==doc['sha256']


def test_later_annual_table_clears_only_matching_gaps(tmp_path,monkeypatch):
    from workbench.adaptive import scope,annual
    # No same-day candidate during the first query. A later original supplies the answer.
    monkeypatch.setattr(annual,'checked_cells',lambda *args:[])
    archive(tmp_path,scope.offer()['createdOn'])
    packets=[dict(nodes=[dict(id='a',title='两项利润')],
                  actions=[dict(op='query',node='a',api='income',ts_code=BYD,period=2024,fields='n_income_attr_p,n_income')]),
             dict(actions=[dict(op='document',node='a',ts_code=BYD,year=2024,keywords=['归母净利润'])],next='write'),
             dict(paragraphs=[dict(node='a',text='归母净利润为{S1}。')])]
    def provider(api,p,fields):
        return ('EMPTY',[]) if api=='income' else fixture(api,p,fields)
    desk,body=setup(tmp_path,'比亚迪2024年归母和合并净利润如何？',packets,sender=provider)
    desk.public_transport=lambda *args,**kw: (_ for _ in ()).throw(AssertionError('unexpected network'))
    t=run(desk,body)
    report=publication_view(tmp_path,t['id'])
    assert '归母' not in report['limitations'][0]['text'] and '合并净利润' in report['limitations'][0]['text']
    assert report['writerParagraphs']==1


def test_official_site_reads_home_text_before_a_weak_navigation_match(tmp_path):
    calls=[]
    def get(url,data,**kw):
        calls.append(url)
        assert url==SITE
        return url,('<title>企业介绍</title><nav><a href="/recycle">电池回收点</a></nav>'
                   '<p>主要产品为乘用车和<a href="/battery">动力电池</a>，向国内外市场供货。</p>').encode()
    packets=[
        dict(nodes=[dict(id='p',title='主营产品')],actions=[
            dict(op='search',node='p',ts_code=BYD,keywords=['乘用车','电池'])]),
        dict(actions=[dict(op='open',node='p',id='R1')],next='write'),
        dict(paragraphs=[dict(node='p',text='主要产品包括乘用车和动力电池。',refs=['S1'])])]
    desk,body=setup(tmp_path,'比亚迪主要产品是什么？',packets,sender=company)
    desk.public_transport=get
    task=run(desk,body)
    report=publication_view(tmp_path,task['id'])
    assert calls==[SITE] and report['resultKind']=='PUBLISHED'
    proof=report['citations'][0]['evidence']
    assert proof['url']==SITE and '乘用车和动力电池' in proof['value'] and '回收点' not in proof['value']
    activity=task['state']['planning_tree']['proposal']['question_trees'][0]['nodes'][0]['activities'][0]
    assert activity['candidates'][0]['publisher']=='sample.example'


def test_verified_product_conclusion_survives_a_broken_writer_sentence(tmp_path):
    packets=[
        dict(nodes=[dict(id='profit',title='利润'),dict(id='product',title='产品'),dict(id='rival',title='直接竞争对手')],
             actions=[dict(op='query',node='profit',api='income',ts_code=BYD,period=2024,fields='n_income_attr_p'),
                      dict(op='search',node='product',ts_code=BYD,keywords=['刻蚀'])]),
        dict(actions=[dict(op='open',node='product',id='R1')]),
        dict(actions=[dict(op='conclude',node='product',text='等离子体刻蚀设备用于介质层处理。',refs=['S2'])],next='write'),
        dict(paragraphs=[dict(node='profit',text='归母净利润为{S1}。'),
                         dict(node='product',text='刻蚀设备卖出了900万台。',refs=['S2']),
                         dict(node='rival',text='尚未取得直接竞争的证据。',refs=[])])]
    desk,body=setup(tmp_path,'比亚迪2024年利润、产品和竞争对手情况？',packets,sender=company)
    desk.public_transport=download
    t=run(desk,body)
    r=publication_view(tmp_path,t['id'])
    assert r['resultKind']=='LIMITED' and t['subscription']['calls']==4
    article=''.join(b['text'] for b in r['blocks'])
    assert '介质层处理' in article and '900万台' not in article and '120.00 元' in article
    assert '尚未取得直接竞争的证据' in article
    recovered=next(b for b in r['blocks'] if b['node']=='product')
    assert recovered['spans'][0]['citation_numbers']==[2]
    assert r['citations'][1]['evidence']['url']==SITE+'etch'


def test_correct_number_does_not_make_a_wrong_measure_or_issuer_valid(tmp_path):
    packets=[
        dict(nodes=[dict(id='both',title='两家公司盈利')],
             actions=[dict(op='query',node='both',api='income',ts_code=code,period=2024,fields='n_income_attr_p')
                      for code in [BYD,'002371.SZ']]),
        dict(next='write'),
        dict(paragraphs=[dict(node='both',text='比亚迪归母净利润为{S1}。北方华创归母净利润为{S1}。经营现金流为{S1}。')])]
    desk,body=setup(tmp_path,'比亚迪和北方华创2024年利润如何？',packets)
    task=run(desk,body)
    r=publication_view(tmp_path,task['id'])
    assert r['resultKind']=='LIMITED' and r['writerParagraphs']==1
    assert r['blocks'][0]['text']=='比亚迪归母净利润为120.00 元。'
    assert {e['evidence']['company'] for e in r['citations']}=={BYD,'002371.SZ'}


def test_old_and_new_period_subtotals_do_not_switch_metrics_across_nodes(tmp_path):
    from test_adaptive_research import replies
    packets=list(replies())
    packets[2]['paragraphs'][0]['text']='利润增长了{S4}。利润由{S1}变为{S5}。'
    desk,b=setup(tmp_path,packets=packets)
    t=run(desk,b)
    report=publication_view(tmp_path,t['id'])
    assert report['blocks'][0]['text']=='利润增长了20.00 %。'
    assert report['resultKind']=='LIMITED' and '110.00 元' in report['markdown']


def test_missing_baseline_is_not_borrowed_from_an_incompatible_annual_table(tmp_path):
    from workbench.adaptive import scope
    archive(tmp_path,scope.offer()['createdOn'])
    def provider(api,p,fields):
        if api=='income' and p['period']=='20231231':
            return 'EMPTY',[]
        status,rows=fixture(api,p,fields)
        if api=='income':
            rows[0]['n_income_attr_p']=999
        return status,rows
    packets=[dict(nodes=[dict(id='a',title='利润变化')],
                  actions=[dict(op='query',node='a',api='income',ts_code=BYD,periods=[2023,2024],fields='n_income_attr_p')]),
             dict(next='write'),dict(paragraphs=[dict(node='a',text='归母净利润为{S1}。')])]
    desk,body=setup(tmp_path,'比亚迪2024年归母净利润如何？',packets,sender=provider)
    t=run(desk,body)
    r=publication_view(tmp_path,t['id'])
    assert r['resultKind']=='LIMITED' and '999.00 元' in r['markdown']
    assert '100.00 元' not in r['markdown'] and len(r['citations'])==1
