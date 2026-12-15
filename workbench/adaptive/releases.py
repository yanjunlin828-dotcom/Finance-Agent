"""Dated NBS bulletins. Locate by archive date, then verify title, timestamp and text."""
from datetime import date
import re
from urllib.parse import urljoin

from .web_material import Content

HOME='https://www.stats.gov.cn/sj/zxfb/'


def index(reader,node,n):
    pages=getattr(reader,'nbs_pages',{})
    if n not in pages:
        url=HOME+('index_'+str(n)+'.html' if n else 'index.html')
        raw,meta=reader.get('nbs_index',node,url)
        if meta['source']!=url:
            raise ValueError('UNVERIFIED')
        size=re.search(rb'createPageHTML\(\s*(\d+)\s*,',raw)
        if size:
            reader.nbs_size=int(size[1])
        links={}
        for href,title in Content(raw).links:
            m=re.fullmatch(r'\./(\d{6})/t(\d{8})_\d+\.html',href)
            if m and m[2][:6]==m[1] and title:
                links[urljoin(url,href)]=m[2],title
        if not links:
            raise ValueError('NO_VINTAGE')
        pages[n]=links
        reader.nbs_pages=pages
    return pages[n]


def lookup(reader,node,api,month,cutoff):
    year,num=int(month[:4]),int(month[4:])
    # CPI for a month is released after month-end. Do not fetch a later bulletin.
    if api=='cn_cpi' and cutoff[:6]<=month:
        raise ValueError('UNRELEASED')
    topic='居民消费价格' if api=='cn_cpi' else '中国采购经理指数运行情况'
    prefix=f'{year}年{num}月'
    first=index(reader,node,0)
    latest=max(day for day,_ in first.values())
    age=(int(latest[:4])-year)*12+int(latest[4:6])-num
    cursor=max(0,round(age*1.04))
    size=getattr(reader,'nbs_size',1)
    target=date(year,num,1)
    if api=='cn_cpi':
        target=date(year+(num==12),num%12+1,1)
    def match():
        matches=sorted((day,url) for page in reader.nbs_pages.values() for url,(day,title) in page.items()
                       if title.startswith(prefix) and topic in title and '解读' not in title)
        if matches and matches[0][0]>cutoff:
            raise ValueError('UNRELEASED')
        return matches
    for _ in range(6):
        hits=match()
        if hits:
            return hits[0]
        if not 0<=cursor<size:
            break
        page=index(reader,node,cursor)
        dates=[date.fromisoformat(day) for day,_ in page.values()]
        if max(dates)<target:
            cursor-=max(1,(target-max(dates)).days//28)
        elif min(dates).strftime('%Y%m')>target.strftime('%Y%m'):
            cursor+=max(1,(min(dates)-target).days//28)
        else:
            # The release month can straddle two pages.
            hits=match()
            if hits:
                return hits[0]
            other=next((i for i in [cursor-1,cursor+1] if 0<=i<size and i not in reader.nbs_pages),None)
            if other is None:
                break
            index(reader,node,other)
            break
    hits=match()
    return hits[0] if hits else None


def bulletin(reader,node,api,month,cutoff):
    found=lookup(reader,node,api,month,cutoff)
    if not found:
        return []
    day,url=found
    raw,meta=reader.get('nbs_release',node,url)
    article=Content(raw)
    published=article.date.replace('/','').replace('-','')
    period=f'{int(month[:4])}年{int(month[4:])}月'
    if meta['source']!=url or published!=day or not article.title.startswith(period):
        raise ValueError('NO_VINTAGE')
    rows=[]
    for i,text in enumerate(article.lines,1):
        clean=re.sub(r'\s+','',text)
        if api=='cn_cpi':
            m=re.search(r'全国居民消费价格同比(上涨|下降|持平)(\d+(?:\.\d+)?)?',clean)
            if not m or (m[1]!='持平' and not m[2]):
                continue
            value=0 if m[1]=='持平' else float(m[2])*(-1 if m[1]=='下降' else 1)
            field='nt_yoy'
        elif '非制造业' in clean:
            break
        elif m:=re.search(r'制造业采购经理指数(?:（PMI）|\(PMI\))?为(\d+(?:\.\d+)?)%',clean):
            field,value='pmi010000',float(m[1])
        elif rows and (m:=re.search(r'新订单指数为(\d+(?:\.\d+)?)%',clean)):
            field,value='pmi010500',float(m[1])
        else:
            continue
        rows.append(dict(field=field,value=str(value),row=i,excerpt=text[:900],versionDate=published,period=month,
                         sha256=meta['sha256'],url=url,obtained=meta['obtained'],publisher='国家统计局',
                         rowKey=dict(month=month,paragraph=i),params=dict(month=month),api='nbs'))
        if field!='pmi010000':
            break
    return rows


def available(reader,node,api,low,high,cutoff,*,recent=None):
    result={}
    year,m=int(low[:4]),int(low[4:])
    while (period:=f'{year}{m:02d}')<=high:
        result[period]=[]
        year,m=year+(m==12),m%12+1
    issues=[]
    not_due=set()
    for period in reversed(list(result)):
        try:
            result[period]=bulletin(reader,node,api,period,cutoff)
            if recent and sum(bool(rows) for rows in result.values())>=recent:
                result={m:rows for m,rows in result.items() if m>=period}
                break
        except (ValueError,OSError) as exc:
            if str(exc)=='UNRELEASED':
                not_due.add(period)
            if str(exc) in ('DENIED','RATE_LIMIT','LIMIT','STOP','TIMEOUT','NO_ORIGINAL'):
                issues.append(str(exc))
                if str(exc)!='NO_ORIGINAL':
                    break
    known=[m for m,rows in result.items() if rows]
    missing=[m for m,rows in result.items() if not rows and m not in not_due]
    reader.state.setdefault('releaseStatus',{}).setdefault(node,{})[api]=dict(
        latest=max(known,default=None),notReleased=sorted(not_due),missing=missing)
    if not known:
        if not_due and not missing:
            return [],['UNRELEASED']
        return [],issues or ['NO_VINTAGE']
    if missing:
        issues.append('INCOMPLETE_RELEASE')
    return [p for group in result.values() for p in group],issues
