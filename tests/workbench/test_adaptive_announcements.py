"""Exercise the actual task, source and citation paths using only local fixtures."""
import json
from datetime import date,datetime

from test_adaptive_research import setup,run,publication_view
from workbench.adaptive import documents
from workbench.adaptive.announcements import CN_TIME, SEARCH_URL
from workbench.adaptive.documents import REGISTRY

CODE='600123.SH'
NAME='样本科技'
Q='截至2025-05-31，样本科技一季度的业绩预告如何解释增长？'
SEARCH=dict(node='cause',op='search',ts_code=CODE,keywords=['业绩预告'],channel='cninfo')


def event(day,aid,title='第一季度业绩预告',code='600123'):
    return dict(secCode=code,secName=NAME,orgId='abc',announcementId=aid,
                announcementTitle=title,adjunctType='.PDF',adjunctUrl=f'finalpage/{day}/{aid}.pdf',
                announcementTime=datetime.fromisoformat(day).replace(tzinfo=CN_TIME).timestamp()*1000)


def replies():
    yield dict(nodes=[dict(id='cause',title='公司怎么解释增长')],actions=[SEARCH],next='write')
    yield dict(actions=[dict(op='open',node='cause',id='R1',keywords=['规模效应'])],next='write')
    yield dict(paragraphs=[dict(node='cause',refs=['S1'],text='规模效应降低了成本费用率。经审计确认收入增长。')])


def task(tmp_path,monkeypatch,rows,pdf_issuer=NAME):
    def transport(url,data,**kw):
        if url==REGISTRY:
            return url,json.dumps(dict(stockList=[dict(code=CODE[:6],category='A股',orgId='abc',zwjc=NAME)])).encode()
        if url==SEARCH_URL:
            assert data['stock']=='600123,abc' and data['searchkey']=='业绩预告'
            assert data['seDate']=='2025-01-01~2025-05-31'
            return url,json.dumps(dict(announcements=rows,hasMore=True)).encode()
        assert url.endswith('2.pdf')
        return url,b'%PDF-fake'
    def parse(blob):
        return {1:pdf_issuer+'\n第一季度业绩预告\n三、业绩变动原因说明\n受益于生产规模扩大，规模效\n应降低了本期成本费用率。'}
    monkeypatch.setattr(documents,'pdf_pages',parse)
    desk,body=setup(tmp_path,Q,replies(),sender=lambda *a:('DENIED',[]))
    desk.public_transport=transport
    t=run(desk,body)
    return t,publication_view(tmp_path,t['id'])


def test_directory_denied_cninfo_still_discovers_and_cites_the_correct_version(tmp_path,monkeypatch):
    rows=[event('2025-04-04','1'),event('2025-04-09','2','第一季度业绩预告修正公告'),
          event('2025-06-30','3'),event('2025-04-10','4',code='600234')]
    t,r=task(tmp_path,monkeypatch,rows)
    assert t['companies']==[CODE] and t['resolution']['directorySource']=='巨潮发行人名录'
    assert t['subscription']['calls']==3 and r['writerParagraphs']==1
    assert '据公司业绩预告' in r['markdown'] and '经审计确认' not in r['markdown']
    proof=r['citations'][0]['evidence']
    assert proof['versionDate']=='2025-04-09' and proof['lines']==[3,5] and '规模效应' in proof['value']
    activity=t['state']['planning_tree']['proposal']['question_trees'][0]['nodes'][0]['activities'][0]
    assert not activity['refs'] and len(activity['candidates'])==2
    assert activity['candidates'][1]['revised'] and activity['candidates'][0]['partial']
    calls=t['diagnostics']['calls']
    assert sum(c['api']=='cninfo_issuers' and not c['cached'] for c in calls)==1


def test_annual_extension_preserves_the_download_path():
    row=event('2025-04-01','42','2024年年度报告')
    raw=json.dumps(dict(announcements=[row],totalAnnouncement=1,hasMore=False)).encode()
    chosen=documents.select_version(raw,CODE,'abc',2024,date(2025,4,30))
    assert chosen['source_url']=='https://static.cninfo.com.cn/finalpage/2025-04-01/42.pdf'


def test_wrong_issuer_cannot_be_cited(tmp_path,monkeypatch):
    t,r=task(tmp_path,monkeypatch,[event('2025-04-09','2')],'其他公司')
    assert not r['citations'] and r['resultKind']=='NO_MATERIAL'
    assert t['subscription']['calls']==2 and '主体' in r['markdown']


def test_search_summary_without_candidates_cannot_trigger_empty_writer(tmp_path,monkeypatch):
    t,r=task(tmp_path,monkeypatch,[])
    assert t['subscription']['calls']==1 and r['resultKind']=='NO_MATERIAL'
