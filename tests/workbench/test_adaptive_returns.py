"""Known cash and stock actions, including omissions. No outside traffic."""
from decimal import Decimal
from types import SimpleNamespace

import pytest
from workbench.adaptive import market,scope
from workbench.adaptive.actions import apply_actions
from test_adaptive_research import BYD,DIRECTORY,setup,run,publication_view

Q='比亚迪2025年7月股价和含分红持有回报如何？'


def dividend(day='20250708',cash=4,shares=0):
    return dict(ts_code=BYD,imp_ann_date='20250701',record_date='20250707',ex_date=day,
                pay_date=day,div_listdate=day,div_proc='实施',cash_div_tax=cash,stk_div=shares)


def fixture(rows,last=98,adjustment=1.04):
    def sender(api,params,fields):
        if api=='stock_basic':
            return 'OK',DIRECTORY
        if api=='dividend':
            return ('OK',rows) if rows is not None else ('DENIED',[])
        key,values={'daily':('close',[100,last]),'adj_factor':('adj_factor',[1,adjustment]),
                    'index_daily':('close',[220,240]),'daily_basic':('pe_ttm',[10,11])}[api]
        dates=['20250701','20250708'] if api!='index_daily' else ['20250702','20250708']
        return 'OK',[dict(ts_code=params['ts_code'],trade_date=d,**{key:v}) for d,v in zip(dates,values)]
    return sender


def solve(tmp_path,sender,q=Q):
    spec=scope.mandate(dict(question=q,sourceMode='public',discovery=scope.offer(),grant=dict(maximumCalls=14,totalSeconds=3600)))
    state=dict(round=1,nodes={},proofs={},actions=[],resolution=scope.discover(spec,DIRECTORY))
    book=market.Market(tmp_path,spec,state,sender=sender)
    packet=dict(nodes=[dict(id='s',title='总回报')],actions=[dict(node='s',op='performance',ts_code=BYD)])
    for _ in range(2):
        apply_actions(book,packet,SimpleNamespace(public_transport=None))
    return state,{p['field']:Decimal(p['value']) for p in state['proofs'].values() if p['api']=='formula'}


def test_cash_reconciles_with_quote_without_readding_it_to_adjusted_return(tmp_path):
    row=dividend()
    s,v=solve(tmp_path,fixture([row,row,dict(row,div_proc='预案'),dividend('20250709'),dict(row,ts_code='000001.SZ')]))
    assert v['quote_return']==v['price_return']==-2 and v['holding_return']==2
    assert v['adjusted_return']==Decimal('1.92')
    assert len([r for r in s['calls'] if not r['cached']])==3


def test_stock_and_cash_apply_to_pre_event_holding_and_keep_actual_inputs(tmp_path):
    rows=[dividend(cash=4,shares=1)]
    packets=[dict(nodes=[dict(id='s',title='价格和持有回报')],actions=[dict(op='performance',ts_code=BYD,node='s')]),
             dict(next='write'),dict(paragraphs=[dict(node='s',text='含分红的税前持有回报为{S10}。')])]
    desk,b=setup(tmp_path,Q,packets,sender=fixture(rows,last=49,adjustment=2))
    task=run(desk,b)
    report=publication_view(tmp_path,task['id'])
    assert '2.00 %' in report['blocks'][0]['text'] and '价格回报为-2.00 %' in report['markdown']
    article=report['citations'][0]
    assert article['evidence']['field']=='holding_return'
    assert len(article['inputs'])==4
    assert all(report['citations'][n-1]['evidence']['api'] in ('daily','dividend') for n in article['inputs'].values())


@pytest.mark.parametrize('rows,issue',[(None,'DENIED'),([dict(dividend(),pay_date='20250801')],'INCOMPLETE_EVENT'),
           ([dividend('20250709')],'OTHER_EVENT'),([dividend(),dividend(cash=8)],'CONFLICT')])
def test_bad_cash_does_not_suppress_observed_return(tmp_path,rows,issue):
    state,v=solve(tmp_path,fixture(rows))
    assert issue in state['nodes']['s']['issues']
    assert 'holding_return' not in v and v['quote_return']==-2 and v['adjusted_return']==Decimal('1.92')


def test_wrong_benchmark_date_and_incomplete_valuation_are_local_gaps(tmp_path):
    s,v=solve(tmp_path,fixture([dividend()]),Q+' 对照沪深300和估值。')
    assert 'DIFFERENT_DATES' in s['nodes']['s']['issues'] and 'benchmark' not in v
    assert v['holding_return']==2 and any(p['field']=='pe_ttm' for p in s['proofs'].values())


def test_generated_query_on_full_interval_is_also_checked_for_dividends(tmp_path):
    packets=[dict(nodes=[dict(id='s',title='股价变化')],actions=[dict(op='query',ts_code=BYD,node='s',api='daily',fields='close')]),
             dict(next='write'),dict(paragraphs=[])]
    desk,b=setup(tmp_path,Q,packets,sender=fixture([dividend()]))
    task=run(desk,b)
    report=publication_view(tmp_path,task['id'])
    assert report['resultKind']=='DATA_SUMMARY'
    assert '税前持有回报（不复投）为2.00 %' in report['markdown']


def metals(api,p,fields):
    days=['20250102','20250103','20250106']
    if api=='sge_daily':
        return 'OK',[dict(ts_code=p['ts_code'],trade_date=d,close=v) for d,v in zip(days,[620,622,624])]
    assert api=='fx_daily'
    values=[3000,3300] if p['ts_code']=='XAUUSD.FXCM' else [7.5,6.75]
    return 'OK',[dict(ts_code=p['ts_code'],trade_date=d,bid_close=v-0.01,ask_close=v+0.01)
                 for d,v in zip(days,values)]


def gold_run(tmp_path,sender,extra=''):
    packets=[dict(nodes=[dict(id='g',title='金价比较')],actions=[dict(node='g',op='series',api='sge_daily')]),
             dict(next='write'),dict(paragraphs=[dict(node='g',text='国内黄金收盘价由{S1}变为{S2}。'+extra)])]
    desk,body=setup(tmp_path,'2025年1月2日至6日，国际金价和人民币黄金走势有何不同？',packets,sender=sender)
    t=run(desk,body)
    return t,publication_view(tmp_path,t['id'])


def test_gold_compares_actual_overlapping_dates_and_multiplies_returns(tmp_path):
    task,report=gold_run(tmp_path,metals)
    assert len(task['diagnostics']['calls'])==3 and not task['companies']
    assert report['resultKind']=='LIMITED'
    refs={c['evidence']['field']:c for c in report['citations']}
    p=refs['converted_change']['evidence']
    assert abs(Decimal(p['value'])+1)<Decimal('0.000001') and p['period']=='20250102–20250103'
    assert '2025-01-03' in report['markdown'] and '共同日期' in report['markdown']
    assert set(refs['cnh_gold']['inputs'])=={'美元金价','离岸汇率'}
    assert refs['domestic_change']['evidence']['period']==p['period']
    assert '624.00 元/克' in report['markdown']


@pytest.mark.parametrize('absent',['sge_daily','USDCNH.FXCM','XAUUSD.FXCM'])
def test_gold_one_source_missing_keeps_supported_intervals(tmp_path,absent):
    def limited(api,p,fields):
        if absent in (api,p.get('ts_code')):
            return 'EMPTY',[]
        return metals(api,p,fields)
    t,report=gold_run(tmp_path,limited)
    fields=[c['evidence']['field'] for c in report['citations']]
    assert t['subscription']['calls']==3
    if absent=='sge_daily':
        # The only proposed sentence was a false domestic attribution.
        assert report['resultKind']=='DATA_SUMMARY' and report['writerParagraphs']==0
        assert 'converted_change' in fields and 'domestic_change' not in fields
        assert '国内黄金收盘价由' not in report['markdown']
    else:
        assert report['resultKind']=='LIMITED'
        assert 'close' in fields and 'converted_change' not in fields
        assert ('usd_change' in fields)==(absent=='USDCNH.FXCM')


def test_mislabeled_gold_is_removed_without_losing_a_valid_sibling_sentence(tmp_path):
    def overseas_only(api,p,fields):
        return ('EMPTY',[]) if api=='sge_daily' else metals(api,p,fields)
    _,r=gold_run(tmp_path,overseas_only,'美元金价涨幅为{S15}。')
    assert r['resultKind']=='LIMITED' and r['writerParagraphs']==1
    assert '国内黄金收盘价由' not in r['markdown'] and '美元金价涨幅为10.00 %' in r['markdown']
