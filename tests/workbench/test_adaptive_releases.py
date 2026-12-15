"""Published NBS releases and observation months are two different dates."""
import pytest
from test_adaptive_research import setup,run,publication_view
from workbench.adaptive.releases import HOME


def replay(tmp_path,when,altered=False):
    question=f'站在2025-04-{when}，2025年3月制造业PMI、新订单与CPI表现如何？'
    def undated(api,p,f):
        assert api in ('cn_cpi','cn_pmi')
        return 'OK',[dict(month='202503',nt_yoy=9,pmi010000=10,pmi010500=11)]
    def source(url,*args,**kwargs):
        if url==HOME+'index.html':
            return url,('<a href="./202504/t20250410_1.html">2025年3月份居民消费价格同比下降</a>'
                        '<a href="./202503/t20250331_2.html">2025年3月中国采购经理指数运行情况</a>').encode()
        if '202504' in url:
            assert when=='10'
            day='2025/05/10' if altered else '2025/04/10'
            return url,(f'<title>2025年3月份居民消费价格同比下降</title><meta name="PubDate" content="{day} 09:30">'
                        '<p>3月份，全国居民消费价格同比下降0.3%。</p>').encode()
        return url,('<title>2025年3月中国采购经理指数运行情况</title><meta name="PubDate" content="2025/03/31 09:30">'
                    '<p>制造业采购经理指数（PMI）为51.0%，较上月回升。</p>'
                    '<p>新订单指数为51.2%，较上月回升。</p>'
                    '<p>二、非制造业情况。新订单指数为45.0%。</p>').encode()
    packets=[dict(nodes=[dict(id='p',title='制造业'),dict(id='c',title='物价')],
        actions=[dict(op='series',api='cn_pmi',node='p'),dict(op='series',api='cn_cpi',node='c')]),
        dict(next='write'),dict(paragraphs=[dict(node='p',text='制造业PMI为{S1}，新订单指数为{S2}。'),
                                         dict(node='c',text='全国居民消费价格同比为{S3}。')])]
    desk,body=setup(tmp_path,question,packets,sender=undated)
    desk.public_transport=source
    t=run(desk,body)
    return t,publication_view(tmp_path,t['id'])


@pytest.mark.parametrize('day,altered',[('09',False),('10',True),('10',False)])
def test_release_on_cutoff_only(tmp_path,day,altered):
    task,r=replay(tmp_path,day,altered)
    calls=task['diagnostics']['calls']
    assert sum(c['api']=='nbs_index' for c in calls)==1
    assert not task['companies'] and '51.20 点' in r['markdown']
    assert '45.00 点' not in r['markdown'] and '9.00 %' not in r['markdown']
    if day=='10' and not altered:
        assert r['resultKind']=='PUBLISHED' and '-0.30 %' in r['markdown']
        proof=r['citations'][-1]['evidence']
        assert proof['versionDate']=='20250410' and proof['period']=='202503'
        assert proof['api']=='nbs' and '下降0.3%' in proof['excerpt']
    else:
        assert r['resultKind']=='LIMITED' and '-0.30 %' not in r['markdown']
        if day=='09':
            assert sum(c['api']=='nbs_release' for c in calls)==1
