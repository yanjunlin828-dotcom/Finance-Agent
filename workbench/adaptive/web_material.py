"""Find candidates first. A search result is never itself admissible as evidence."""
from datetime import date
from hashlib import sha256
from html.parser import HTMLParser
import json
import os
import re
from urllib.parse import urljoin, urlsplit

from .public_read import PDF_LIMIT, SEARCH, public_url
from .documents import archive_pages
from . import announcements

class Content(HTMLParser):
    """Visible headings, paragraphs, table rows and link labels, with no script execution."""
    BLOCKS={'div','p','article','section','br','li','tr','main','h1','h2','h3','h4','h5','h6','dt','dd','blockquote'}
    SKIP={'script','style','svg','noscript','template','form','footer','nav','header','iframe'}
    def __init__(self,blob):
        super().__init__()
        self.skipped=[]
        self.links=[]
        self.parts=[]
        self.lines=[]
        self.href=None
        self.title=''
        self.date=''
        self.in_title=False
        self.in_paragraph=False
        encoding='gb18030' if re.search(br'charset\s*=\s*["\x27]?gb',blob[:1000],re.I) else 'utf-8'
        self.feed(blob.decode(encoding,errors='replace'))
        self.close()
        self.flush()

    def flush(self):
        text=' '.join(''.join(self.parts).split())
        if len(text)>6 and text not in self.lines:
            self.lines.append(text)
        self.parts=[]

    def handle_starttag(self,tag,attrs):
        a=dict(attrs)
        if tag in self.SKIP:
            self.skipped.append(tag)
        if tag=='a':
            self.href=a.get('href')
            self.anchor=[]
        if self.skipped:
            return
        if tag=='title':
            self.in_title=True
        if tag=='p':
            self.in_paragraph=True
        if tag=='meta' and (a.get('property') or a.get('name') or '').lower() in (
                'article:published_time','publishdate','pubdate','datepublished'):
            self.date=(a.get('content') or '')[:10]
        if tag=='time' and not self.date:
            self.date=(a.get('datetime') or '')[:10]
        if tag in self.BLOCKS:
            self.flush()
        if tag in ('td','th'):
            self.parts.append(' ')

    def handle_endtag(self,tag):
        if tag=='a' and self.href:
            title=' '.join(''.join(self.anchor).split())
            if title:
                self.links.append((self.href,title[:140]))
            self.href=None
        if self.skipped:
            if tag==self.skipped[-1]:
                self.skipped.pop()
            return
        if tag=='title':
            self.in_title=False
        if tag=='p':
            self.in_paragraph=False
        if tag in self.BLOCKS:
            self.flush()

    def handle_data(self,text):
        if self.href:
            self.anchor.append(text)
        if not self.skipped:
            if self.in_title:
                self.title+=text.strip()
            elif not self.href or self.in_paragraph:
                self.parts.append(text)


def keywords(action):
    words=action.get('keywords')
    if action.get('channel')=='nbs' and isinstance(words,list):
        words=[re.sub('[—–－]','-',w) if isinstance(w,str) else w for w in words]
    if not isinstance(words,list) or not 1<=len(words)<=6 or not all(
            isinstance(x,str) and re.fullmatch(r'[\u4e00-\u9fffA-Za-z0-9 ·-]{1,24}',x) and x.strip() for x in words):
        raise ValueError('BAD_QUERY')
    return words


def rank(words,text):
    return sum(2+len(w) for w in words if w.lower() in text.lower())


def company_links(reader,node,company,words):
    code=company['code']
    result=reader.book.read('stock_company',dict(ts_code=code),'ts_code,website,com_name',node)
    if result['status']!='OK':
        raise ValueError(result['status'])
    site=next((r.get('website') for r in result['rows'] if r.get('ts_code')==code),None)
    if not site:
        raise ValueError('NO_SITE')
    home='https://'+re.sub('^https?://','',site.strip(),flags=re.I).split('/')[0]+'/'
    blob,info=reader.get('issuer_site',node,home)
    origin=info['source']
    site_domain=urlsplit(home).hostname.removeprefix('www.')
    if urlsplit(origin).hostname.removeprefix('www.')!=site_domain:
        raise ValueError('UNVERIFIED')
    pages=[(origin,Content(blob))]
    found={}
    for base,page in pages:
        if urlsplit(base).hostname!=urlsplit(origin).hostname:
            raise ValueError('UNVERIFIED')
        navigation=[]
        for href,label in page.links:
            try:
                url=public_url(urljoin(base,href))
            except ValueError:
                continue
            if urlsplit(url).hostname!=urlsplit(origin).hostname or url==base or len(url)>600:
                continue
            if re.search('产品|设备|技术|业务|公司简介|关于我们',label):
                navigation.append(url)
            score=rank(words,label)
            if score:
                score += 6 if len(label)<50 else 0
                score += 6 if words[0] in label else 0
                if score>found.get(url,{}).get('score',0):
                    found[url]=dict(url=url,title=label,score=score)
        # An issuer may describe the business on the landing page. A footer link
        # matching just one secondary word should not displace the actual description.
        lines=[line for line in page.lines if len(line)>=16]
        best=max(lines,key=lambda line:rank(words,line),default='')
        score=rank(words,best)
        if score and not any(rank(words,c['title'])>=score for c in found.values()):
            found[base]=dict(url=base,title=page.title or company['name']+'官网',score=score+12,
                             content=best,sitePage=True)
        if found or len(pages)>1:
            break
        if navigation:
            next_url=navigation[0]
            body,detail=reader.get('issuer_site',node,next_url)
            pages.append((detail['source'],Content(body)))
    return sorted(found.values(),key=lambda x:-x['score'])


def bulletin_matches(reader,node,words,cutoff,match='any'):
    """Use the same dated archive as the series reader, including pages already in memory."""
    from .releases import index
    limit=date.fromisoformat(cutoff)
    first=index(reader,node,0)
    def normal(text):
        return re.sub('[—–－]','-',text).replace(' ','')
    if match not in ('any','all'):
        raise ValueError('BAD_QUERY')
    topics={normal(w).lower() for w in words}
    def matches():
        hits=[]
        for links in reader.nbs_pages.values():
            for url,(day,title) in links.items():
                stamp=date.fromisoformat(day)
                if stamp>limit:
                    continue
                label=normal(title)
                if not re.match(r'20\d\d年',label):
                    label=str(stamp.year)+'年'+label
                covered={w for w in topics if w in label.lower()}
                if covered and (match=='any' or covered==topics):
                    hits.append(dict(url=url,title=title,published_date=stamp.isoformat(),topics=covered))
        # Reserve a place for each independent topic before adding older editions.
        hits.sort(key=lambda h:(len(h['topics']),h['published_date']),reverse=True)
        firsts,rest,seen=[],[],set()
        for hit in hits:
            (firsts if hit['topics']-seen else rest).append(hit)
            seen.update(hit['topics'])
        return firsts+rest,seen==topics
    found,complete=matches()
    if complete:
        return found
    latest=max(date.fromisoformat(day) for day,_ in first.values())
    age=max(0,(latest.year-limit.year)*12+latest.month-limit.month)
    size=getattr(reader,'nbs_size',3)
    cursor=min(size-1,round(age*1.04))
    for page in dict.fromkeys([cursor,cursor-1,cursor+1] if cursor else [1,2]):
        if page in reader.nbs_pages or not 0<=page<size:
            continue
        try:
            index(reader,node,page)
        except ValueError as exc:
            if found and str(exc) in ('LIMIT','RATE_LIMIT','TIMEOUT','NETWORK'):
                return found
            if str(exc) not in ('NO_VINTAGE','NO_ORIGINAL'):
                raise
            continue
        found,complete=matches()
        if complete:
            return found
    return found


def search_channels(study,state,*,issuer=None):
    """The exact search channels in this mandate, shared by prompt and executor."""
    if study['sourceMode']!='public':
        return {}
    allowed=study['discovery'].get('publicSources',[])
    channels={}
    if 'nbs' in allowed:
        channels['nbs']='国家统计局发布目录，统计主题短词，无需股票代码'
    if 'tavily' in allowed and os.getenv('TAVILY_API_KEY'):
        channels['web']='通用网页，只用原问公开短词或许可主题词，不能发送文件内容'
    if issuer or state['resolution']['companies'] or state.get('peers'):
        if 'cninfo' in allowed:
            channels['cninfo']='公告标题，必须提供已确认的 ts_code'
        if 'issuer_sites' in allowed:
            channels['issuer_sites']='公司官网，必须提供已确认的 ts_code'
    return channels


def check_channel(study,state,channel,*,issuer=None):
    if study['sourceMode']!='public':
        raise ValueError('LOCAL')
    if channel not in search_channels(study,state,issuer=issuer):
        raise ValueError('SEARCH_DISABLED' if channel=='web' else 'UNSUPPORTED_SEARCH')


def find(reader,node,company,action):
    study=reader.book.study
    words=keywords(action)
    channel=action.get('channel','issuer_sites')
    # A convertible can resolve its issuer from cb_basic inside the verified bond path.
    check_channel(study,reader.state,channel,issuer=company['code']!='公共主题')
    if channel=='issuer_sites':
        matches=company_links(reader,node,company,words)
    elif channel=='cninfo':
        matches=announcements.search(reader,node,company,action,words)
    elif channel=='nbs':
        matches=bulletin_matches(reader,node,words,study['asOf'],action.get('match','any'))
    elif channel=='web':
        # Only explicit public terms, never free-form text from fetched documents.
        public_terms={'产品','营收','主营业务','竞争对手','同业','行业','公告','年报','业绩','市场份额',
                      '半导体设备','薄膜沉积','刻蚀','刻蚀设备','清洗设备','技术','竞争格局','现金流','投资者关系'}
        public_terms.update({'通胀','居民消费价格','制造业','中国国债','收益率','货币政策','国债收益率','利率','央行','CPI','PMI'})
        if not all(word in study['question'] or word in public_terms for word in words):
            raise ValueError('BAD_QUERY')
        request=dict(query=' '.join(filter(None,[company['name'],*words])),max_results=6,search_depth='basic',
                     include_answer=False,include_raw_content=False,include_published_date=True,end_date=study['asOf'])
        if 'start' in action:
            request['start_date']=date.fromisoformat(action['start']).isoformat()
        if 'domains' in action:
            domains=action['domains']
            if not isinstance(domains,list) or len(domains)>6 or not all(re.fullmatch(r'[\w.-]+\.[a-z]{2,12}',d) for d in domains):
                raise ValueError('BAD_QUERY')
            if study.get('materials') and any(d not in study['question'] for d in domains):
                raise ValueError('BAD_QUERY')
            request['include_domains']=domains
        blob,_=reader.get('web_search',node,SEARCH,request)
        response=json.loads(blob)
        if not isinstance(response,dict) or not isinstance(response.get('results'),list):
            raise ValueError('INVALID')
        matches=response['results']
    else:
        raise ValueError('UNSUPPORTED')
    results=reader.state.setdefault('candidates',{})
    ids=[]
    for candidate in matches:
        try:
            url=public_url(candidate['url'])
        except (ValueError,KeyError):
            continue
        key=next((i for i,v in results.items() if v['channel']==channel and v['url']==url and v['company']==company['code']
                  and v['node']==node and v['keywords']==words),None)
        if key is None:
            key='R'+str(len(results)+1)
            results[key]=dict(url=url,company=company['code'],node=node,channel=channel,publisher=urlsplit(url).hostname,
                title=(candidate.get('title') or '')[:140],dateHint=candidate.get('published_date') or '',
                excerpt=(candidate.get('content') or '')[:160],keywords=words)
            if channel=='issuer_sites' and candidate.get('sitePage'):
                results[key]['sitePage']=True
            if channel=='cninfo':
                results[key].update({k:candidate[k] for k in ('kind','searchHash','issuer','partial','revised')})
        if key not in ids:
            ids.append(key)
        if len(ids)>=min(6,int(action.get('limit',4))):
            break
    return ids


def open_result(reader,node,action):
    result=reader.state.get('candidates',{}).get(action.get('id'))
    if not result or result['node']!=node:
        raise ValueError('BAD_REF')
    if result.get('revised'):
        raise ValueError('AMBIGUOUS_VERSION')
    words=keywords(action) if 'keywords' in action else result['keywords']
    channel='issuer_site' if result.get('sitePage') else 'original'
    blob,info=reader.get(channel,node,result['url'],limit=PDF_LIMIT if result['url'].lower().endswith('.pdf') else 3*1024*1024)
    host=urlsplit(info['source']).hostname
    if host!=urlsplit(result['url']).hostname and result['channel']=='issuer_sites':
        raise ValueError('UNVERIFIED')
    base=dict(api='web',company=result['company'],url=info['source'],publisher=host,obtained=info['obtained'],
              sha256=info['sha256'],unit='',field='paragraph',document='web-'+info['sha256'][:20],channel=result['channel'])
    candidates=[]
    announcement=result['channel']=='cninfo'
    if announcement and (not blob.startswith(b'%PDF-') or info['source']!=result['url']):
        raise ValueError('UNVERIFIED')
    if blob.startswith(b'%PDF-'):
        if base['sha256'] not in reader.pages:
            reader.pages[base['sha256']]=archive_pages(reader,base,blob)
        pages=reader.pages[base['sha256']]
        base.update(label=result['title'],field='pdf_page')
        published=''
        if announcement:
            announcements.verify(result,pages)
            published=result['dateHint']
            base.update(kind=result['kind'],searchHash=result['searchHash'],publisher='巨潮资讯 · '+result['issuer'])
        items=announcements.paragraphs(pages)
    else:
        doc=Content(blob)
        stamp=doc.date.replace('/','-')
        published=stamp if re.fullmatch(r'\d{4}-\d{2}-\d{2}',stamp) else ''
        if result['channel']=='nbs':
            if info['source']!=result['url'] or not published or published!=result['dateHint']:
                raise ValueError('UNVERIFIED')
            base.update(publisher='国家统计局')
        base.update(label=doc.title[:140] or result['title'])
        items=[(None,i+1,i+1,p) for i,p in enumerate(doc.lines)]
    if published and published>reader.book.study['asOf']:
        raise ValueError('LATE')
    if not published and reader.book.study['historical']:
        raise ValueError('UNDATED')
    official=result['channel']=='nbs'
    if official:
        words=[re.sub(r'^20\d\d年','',re.sub('[—–－]','-',w)) or w for w in words]
    for page,index,last,text in items:
        searchable=re.sub('[—–－]','-',text) if official else text
        score=rank(words,searchable)
        if not score or len(text)<16:
            continue
        if len(text)>960:
            start=max(0,min(searchable.lower().find(w.lower()) for w in words if w.lower() in searchable.lower())-240)
            text=text[start:start+960]
        identity=result['company']+'|'+(result['url'] if announcement else '')+'|'+''.join(text.split())
        candidates.append((score,dict(base,period=published or '未标日期',versionDate=published,row=index,page=page,
            lines=[index,last],value=text,dedup=sha256(identity.encode()).hexdigest())))
    proofs=[]
    for score,proof in sorted(candidates,key=lambda x:-x[0]):
        if proof['dedup'] not in [p['dedup'] for p in proofs]:
            proofs.append(proof)
        if len(proofs)==3:
            break
    if not proofs:
        raise ValueError('SUMMARY_ONLY' if result.get('excerpt') else 'NO_MATCH')
    return proofs
