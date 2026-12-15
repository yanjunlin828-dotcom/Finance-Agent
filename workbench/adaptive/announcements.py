"""Issuer-scoped disclosure discovery and page-level original text."""
from datetime import date, datetime
import json
import re
from finresearch.ingestion.cninfo_filings import CN_TIME, SEARCH_URL

from .documents import REGISTRY, canonical, issuer_id


def directory(reader):
    """CNINFO identifies issuers. It does not certify current listing status or industry."""
    blob,_=reader.get('cninfo_issuers','scope',REGISTRY)
    rows=[]
    for r in json.loads(blob)['stockList']:
        code=r['code']
        if r['category']!='A股' or not re.fullmatch(r'\d{6}',code):
            continue
        exchange={'0':'SZ','3':'SZ','6':'SH','4':'BJ','8':'BJ','9':'BJ'}.get(code[0])
        if exchange:
            rows.append(dict(ts_code=code+'.'+exchange,name=r['zwjc']))
    return rows


def search(reader,node,company,action,words):
    study=reader.book.study
    cutoff=date.fromisoformat(study['asOf'])
    first=min(study['time']['fiscalYears'] or [cutoff.year-1])
    start=date.fromisoformat(action['start']) if action.get('start') else date(first,1,1)
    end=min(cutoff,date.fromisoformat(action.get('end',study['asOf'])))
    if start>end:
        raise ValueError('WRONG_SCOPE')
    term=words[0]
    topics={'业绩预告','更正','业绩快报','第一季度报告','第三季度报告','半年度报告','年度报告',
            '投资者关系活动记录','回购','权益分派','利润分配','重大合同','发行','募集说明书','兑付','付息',
            '问询函','回复','重组','收购','风险提示','募集资金','股份变动','关联交易','对外担保'}
    topic=re.sub(r'^20\d\d\s*年\s*','',term)
    if term not in topics and topic not in topics and term not in study['question']:
        raise ValueError('BAD_QUERY')
    org=issuer_id(reader,node,company)
    code=company['code'][:6]
    params=dict(stock=code+','+org,column='szse',tabName='fulltext',searchkey=term,
                seDate=f'{start}~{end}',pageNum=1,pageSize=30,isHLtitle='false')
    blob,info=reader.get('cninfo_search',node,SEARCH_URL,params)
    packet=json.loads(blob)
    matches={}
    for r in packet.get('announcements') or ():
        if r.get('secCode')!=code or r.get('orgId')!=org:
            continue
        aid=str(r.get('announcementId',''))
        path=r.get('adjunctUrl') or ''
        if (not aid.isdigit() or str(r.get('adjunctType','')).upper().lstrip('.')!='PDF'
                or not re.fullmatch(r'finalpage/\d{4}-\d\d-\d\d/'+aid+r'\.(?:PDF|pdf)',path)):
            continue
        published=datetime.fromtimestamp(r['announcementTime']/1000,CN_TIME).date()
        title=r['announcementTitle'].strip()
        if start<=published<=end and canonical(term) in canonical(title):
            matches[aid]=dict(title=title,published_date=published.isoformat(),
                url='https://static.cninfo.com.cn/'+path,searchHash=info['sha256'],issuer=company['name'],
                kind='业绩预告' if '预告' in title else '业绩快报' if '快报' in title else '公告',
                partial=bool(packet.get('hasMore')))
    # Do not present the old forecast alone when the same issuer has corrected it.
    corrections=[v for v in matches.values() if re.search('修正|更正|撤销|取消|撤回|修订',v['title'])]
    for v in matches.values():
        v['revised']=any(v is not c and canonical(v['title']).removesuffix('公告') in canonical(c['title'])
                         and c['published_date']>=v['published_date'] for c in corrections)
    return sorted(matches.values(),key=lambda v:(not v['revised'],v['published_date']),reverse=True)


def verify(result,pages):
    cover=canonical(''.join(pages.get(i,'') for i in (1,2))[:1200])
    if result['company'][:6] not in cover and canonical(result['issuer']) not in cover:
        raise ValueError('UNVERIFIED')
    if result['kind']!='公告' and result['kind'] not in cover:
        raise ValueError('UNVERIFIED')


def paragraphs(pages):
    """PDF hard wraps are not sentence breaks. Preserve 1-based line coordinates."""
    for page,raw in pages.items():
        lines=raw.splitlines()
        start=1
        part=''
        for i,line in enumerate(lines,1):
            text=line.strip()
            if not text:
                continue
            if part and (len(part)+len(text)>720 or re.match('^[一二三四五六七八九十]+、',text)):
                yield page,start,i-1,part
                part=''
            if not part:
                start=i
            part+=text
            if text.endswith(('。','！','？','；')):
                yield page,start,i,part
                part=''
        if part:
            yield page,start,len(lines),part
