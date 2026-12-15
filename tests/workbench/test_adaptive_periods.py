"""Natural-language scope through the public research task contract. No live model calls."""
import pytest

from test_adaptive_research import BYD, DIRECTORY, setup, run, publication_view
from workbench.adaptive import market,scope


def mandate(question):
    return scope.mandate(dict(question=question,grant=dict(maximumCalls=14,totalSeconds=3600),
                               sourceMode='public',discovery=dict(scope.offer(),createdOn='2026-12-13')))


@pytest.mark.parametrize('q,names,missing',[
    ('002594股价如何？',['比亚迪'],[]),
    ('比亚迪2024年归母和合并净利润如何？',['比亚迪'],[]),
    ('比亚迪2025年7月的持有回报、估值和沪深300同期如何？',['比亚迪'],[]),
    ('比较北方华创和比亚迪，以及未上市的星际样本公司，2024年谁更赚钱？',['北方华创','比亚迪'],['星际样本公司']),
    ('比亚迪和比亚迪电子在收入结构上有什么区别？',['比亚迪'],['比亚迪电子']),
    ('比亚迪电子与北方华创的收入对比',['北方华创'],['比亚迪电子']),
    ('新和成与比亚迪各自的收入如何？',['新和成','比亚迪'],[]),
    ('比亚迪的营收、毛利和现金流如何？',['比亚迪'],[]),
    ('账户持有002594股，市值是多少？',[],[])])
def test_multiple_subjects(q,names,missing):
    r=scope.discover(mandate(q),DIRECTORY+[dict(ts_code='002001.SZ',name='新和成')])
    assert [c['name'] for c in r['companies']]==names
    assert r['unresolved']==missing


@pytest.mark.parametrize('q,dates,years',[
    ('黄金2025年2月24日至28日表现',('2025-02-24','2025-02-28'),[2025]),
    ('比亚迪最近三个月股价和盈利表现',('2026-09-13','2026-12-13'),[2025]),
    ('比亚迪近3年利润',(),[2023,2024,2025]),
    ('站在2025-04-30看比亚迪近两年营收',(),[2023,2024]),
    ('比亚迪2025年第三季度股价',('2025-07-01','2025-09-30'),[2025])])
def test_explicit_or_relative_dates(q,dates,years):
    t=mandate(q)['time']
    assert t['fiscalYears']==years
    assert tuple(t[k] for k in ('start','end') if k in t)==dates


def test_single_quarter_and_ytd_are_not_interchangeable(tmp_path):
    for question,expected,period in [('上半年','1','20250630'),('第三季度','2','20250930'),('前三季度','1','20250930'),
                                      ('Q3','2','20250930'),('四季度','2','20251231')]:
        spec=mandate('比亚迪2025年'+question+'净利润')
        book=market.Market(tmp_path,spec,dict(resolution=scope.discover(spec,DIRECTORY)))
        prepared=book.prepare('income',BYD,'n_income_attr_p')
        assert prepared[1]==dict(ts_code=BYD,period=period,report_type=expected)
        assert book.prepare('balancesheet',BYD,'total_assets')[1]['report_type']=='1'
        with pytest.raises(ValueError,match='WRONG_SCOPE'):
            book.prepare('income',BYD,'revenue',report_type='1' if expected=='2' else '2')


def test_quarter_yoy_and_qoq_with_mixed_generated_batch(tmp_path):
    def sender(api,p,fields):
        if api=='stock_basic':
            return 'OK',DIRECTORY
        assert api=='income' and p['ts_code']==BYD and p['report_type']=='2'
        value={'20240930':200,'20250630':220,'20250930':264}[p['period']]
        return 'OK',[dict(ts_code=BYD,end_date=p['period'],ann_date='20251031',report_type='2',revenue=value)]
    code='def read(query, codes, ends): return [query("income", ts_code=c, period=e, fields="revenue") for c in codes for e in ends]'
    packets=[dict(nodes=[dict(id='a',title='单季度营收')],actions=[dict(node='a',op='fetch',code=code,
        args=dict(codes=[BYD,'999999.SZ'],ends=['20240930','20250630','20250930']))]),
        dict(next='write'),dict(paragraphs=[dict(node='a',text='比亚迪第三季度收入为{S3}，同比增长{S5}，环比增长{S7}。')])]
    desk,b=setup(tmp_path,'比亚迪2025年第三季度收入的同比和环比',packets,sender=sender)
    task=run(desk,b)
    assert task['diagnostics']['actions'][0]['issues']==['WRONG_SCOPE']
    assert len(task['diagnostics']['calls'])==4
    answer=publication_view(tmp_path,task['id'])
    assert answer['resultKind']=='LIMITED'
    assert answer['blocks'][0]['text']=='比亚迪第三季度收入为264.00 元，同比增长32.00 %，环比增长20.00 %。'
    assert '单季营业收入环比' in answer['markdown']
    assert '单季营业收入同比' in answer['markdown']


def test_share_and_contribution_can_use_total_without_double_counting(tmp_path):
    from workbench.adaptive.functions import calculate
    base=dict(company=BYD,category='P',field='bz_sales',unit='元',period='20241231')
    facts={'S1':dict(base,group='合计',value='500',item='产品'),
           'S2':dict(base,group='明细',value='200',item='设备')}
    facts['S3']=dict(facts['S1'],period='20231231',value='400')
    facts['S4']=dict(facts['S2'],period='20231231',value='150')
    args=dict(item='S2',total='S1')
    share='def share(item,total): return item/total*100'
    assert float(calculate(share,args,facts)['value'])==40
    contribution='def change(item,total,prev,base): return (item-prev)/(total-base)*100'
    assert float(calculate(contribution,dict(args,prev='S4',base='S3'),facts)['value'])==50
    with pytest.raises(ValueError,match='UNITS'):
        calculate(share,dict(args,item='S4'),facts)
    with pytest.raises(ValueError,match='UNITS'):
        calculate('def wrong(item,total): return item+total',args,facts)
    facts['S2']['category']='D'
    with pytest.raises(ValueError,match='UNITS'):
        calculate(share,args,facts)


def test_narrower_query_reuses_archived_record_without_changing_provenance(tmp_path):
    requests=[]
    def sender(api,p,fields):
        requests.append(fields)
        return 'OK',[dict(ts_code=BYD,end_date='20241231',ann_date='20250301',report_type='1',
                          revenue=800,n_income=500)]
    spec=mandate('比亚迪2024年营业收入与合并利润')
    state=dict(resolution=scope.discover(spec,DIRECTORY))
    def query(fields,node):
        book=market.Market(tmp_path,spec,state,sender=sender)
        result,errors=book.execute(book.prepare('income',BYD,fields,period=2024),node)
        assert not errors
        return result
    full=query('n_income,revenue','a')
    narrow=query('revenue','b')
    assert len(requests)==1 and state['calls'][1]['cached']
    assert narrow==[p for p in full if p['field']=='revenue']


def test_same_filing_restated_comparison_and_original_stay_separate(tmp_path):
    from hashlib import sha256
    from workbench.adaptive import filings,annual
    blob=b'%PDF-abc'
    doc=dict(document_id='cninfo-annual',ts_code=BYD,reporting_period=2024,published_on='2025-03-01',
             sha256=sha256(blob).hexdigest(),source_url='https://static.cninfo.com.cn/finalpage/2025-03-01/123.PDF')
    company=dict(name='比亚迪',code=BYD,issuer='比亚迪股份有限公司')
    pages={10:'主要会计数据和财务指标\n2024 年 2023 年 本年比上年增减 2022 年\n调整前 调整后 调整后 调整前 调整后\n'
              '营业收入(元) 500.00 350.00 400.00 25.00% 210.00 200.00',
           11:'归属于上市公\n司股东的净利\n润(元)\n120. 00100. 00125. 00\n-4.00%\n80.00 80.00\n基本每股收益'}
    filings.register(tmp_path,company,doc,blob,pages,scope.offer()['createdOn'])
    def sender(api,p,fields):
        if api=='stock_basic':
            return 'OK',DIRECTORY
        y=int(p['period'][:4])
        return 'OK',[dict(ts_code=BYD,end_date=p['period'],report_type='1',ann_date=str(y+1)+'0301',
                          n_income_attr_p=120 if y==2024 else 100)]
    packets=[dict(nodes=[dict(id='n',title='可比盈利')],actions=[dict(op='query',node='n',api='income',
             fields='n_income_attr_p',periods=[2023,2024],ts_code=BYD)]),dict(next='write'),
             dict(paragraphs=[dict(node='n',text='按年报调整后口径，同比为{S5}。')])]
    desk,b=setup(tmp_path,'比亚迪 2024 年盈利同比如何？',packets,sender=sender)
    task=run(desk,b)
    report=publication_view(tmp_path,task['id'])
    assert '-4.00 %' in report['markdown']
    base=report['citations'][report['citations'][0]['inputs']['before']-1]['evidence']
    assert base['cell']['original']=='100.00' and base['value']=='125.00'
    assert base['cell']['headerPage']==10 and base['cell']['row']==11
    assert len(task['diagnostics']['calls'])==3
    assert not annual.table(doc,{10:pages[10].replace('25.00%','85.00%')},['revenue'])
    assert not annual.table(doc,{10:pages[10].replace('2024 年 2023 年','2023 年 2024 年')},['revenue'])
    assert not annual.table(doc,{10:pages[10].replace('调整前 调整后 调整后 调整前 调整后','调整后 调整前')},['revenue'])
