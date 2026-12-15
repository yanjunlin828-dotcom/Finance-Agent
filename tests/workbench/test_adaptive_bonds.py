"""A listed bond's quote, coupon and the investor's return have different sources."""
from datetime import datetime
import json
import pytest

from test_adaptive_research import setup, run, publication_view
from workbench.adaptive import documents

CODE='113050.SH'
Q='南银转债113050.SH在2025年2月24日至28日的收盘价和票面利率如何？'
COVER='南京银行股份有限公司 证券代码601009 可转债简称南银转债 可转债代码113050'
TEXT='计息期间为2024年6月15日至2025年6月14日。本计息年度票面利率为1.20%(含税)。'


def study(tmp_path,monkeypatch,question=Q,cover=COVER,rate='DENIED',dates=None):
    def data(api,p,fields):
        if api=='cb_basic':
            return 'OK',[dict(ts_code=CODE,bond_short_name='南银转债',stk_code='601009.SH',
                              stk_short_name='南京银行',list_date='20210701',delist_date='20250718')]
        assert p['ts_code']==CODE
        if api=='cb_daily':
            return 'OK',[dict(ts_code=CODE,trade_date=d,close=c) for d,c in
                         (dates or [('20250228',126.892),('20250224',126.936)])]
        assert api=='cb_rate'
        if rate=='OK':
            return 'OK',[dict(ts_code=CODE,rate_start_date='20240615',rate_end_date='20250614',coupon_rate=1.2)]
        return rate,[]
    def web(url,data=None,**kw):
        assert rate!='OK'
        if url==documents.REGISTRY:
            return url,json.dumps(dict(stockList=[dict(code='601009',category='A股',orgId='issuer',zwjc='南京银行')])).encode()
        if url==documents.SEARCH_URL:
            assert data['stock']=='601009,issuer' and data['searchkey']=='付息'
            row=dict(secCode='601009',orgId='issuer',announcementId='55',adjunctType='PDF',
                     adjunctUrl='finalpage/2025-06-10/55.PDF',announcementTitle='南京银行关于南银转债2025年付息的公告',
                     announcementTime=datetime(2025,6,10,tzinfo=documents.CN_TIME).timestamp()*1000)
            return url,json.dumps(dict(announcements=[row])).encode()
        assert url.endswith('55.PDF')
        return url,b'%PDF-mock'
    monkeypatch.setattr(documents,'pdf_pages',lambda _: {1:cover,3:TEXT})
    text=('首个交易日的收盘价为{S1}。缺少期末报价，无法比较。' if dates else
          '收盘价从{S1}变为{S2}，区间价格变动为{S3}。票面利率为{S4}。持有回报为{S3}。')
    packets=[dict(nodes=[dict(id='cb',title='可转债表现')],actions=[dict(op='series',node='cb',api='cb_daily')]),
             dict(next='write'),
             dict(paragraphs=[dict(node='cb',text=text)])]
    desk,body=setup(tmp_path,question,packets,sender=data)
    desk.public_transport=web
    t=run(desk,body)
    return t,publication_view(tmp_path,t['id'])


def test_coupon_verified_against_bond_identity_and_interval(tmp_path,monkeypatch):
    t,r=study(tmp_path,monkeypatch,Q+'持有回报呢？')
    assert not t['companies'] and not t['resolution']['unresolved']
    assert '126.936 元' in r['markdown'] and '126.892 元' in r['markdown']
    assert '1.20 %' in r['markdown'] and '持有回报为' not in r['markdown']
    assert '期间现金流' in r['markdown'] and r['resultKind']=='LIMITED'
    assert [c['api'] for c in t['diagnostics']['calls']]==['cb_basic','cb_daily','cb_rate','cninfo_issuers','cninfo_search','original']
    p=next(c['evidence'] for c in r['citations'] if c['evidence']['field']=='coupon_rate')
    assert p['cell']['row']==3 and p['period']=='20240615–20250614'
    assert p['versionDate']=='2025-06-10'


@pytest.mark.parametrize('question,cover',[
    (Q,COVER.replace('113050','113055')),
    ('截至2025年3月1日，'+Q,COVER),
])
def test_future_disclosure_or_another_bond_does_not_cancel_quotes(tmp_path,monkeypatch,question,cover):
    t,r=study(tmp_path,monkeypatch,question,cover)
    assert '126.936 元' in r['markdown'] and '1.20 %' not in r['markdown']
    assert r['resultKind']=='LIMITED' and '票面利率' in r['markdown']
    if question.startswith('截至'):
        assert not any(c['api']=='original' for c in t['diagnostics']['calls'])


def test_exact_name_and_a_rate_row_need_no_pdf(tmp_path,monkeypatch):
    t,r=study(tmp_path,monkeypatch,Q.replace('113050.SH',''),rate='OK')
    assert '1.20 %' in r['markdown'] and '126.892 元' in r['markdown']
    assert [c['api'] for c in t['diagnostics']['calls']]==['cb_basic','cb_daily','cb_rate']


def test_missing_end_quote_never_becomes_flat_return(tmp_path,monkeypatch):
    _,r=study(tmp_path,monkeypatch,rate='OK',dates=[('20250224',126.936)])
    assert r['resultKind']=='LIMITED' and '126.936 元' in r['markdown']
    assert all(c['evidence']['api']!='formula' for c in r['citations'])
