"""Resolve an approved issuer to an annual report, then read exact page/line windows."""
from datetime import date, datetime
from contextlib import closing
import json
import re
import time
from types import SimpleNamespace

from finresearch.ingestion.cninfo_filings import CN_TIME, SEARCH_URL, search_parameters, select_annual_filing
from finresearch.ingestion.pdf_pages import normalize_page_text
from finresearch.retrieval.disclosure import product_windows
from integrations.chatgpt_subscription.contracts import read_json, write_json
from ..sources import _pdf_lock
from . import annual, filings, market
from .public_read import PDF_LIMIT, retrieve

REGISTRY='https://www.cninfo.com.cn/new/data/szse_stock.json'


def canonical(text):
    return re.sub(r'[\W_]+','',text).upper()


def select_version(blob,code,org,year,as_of):
    # Normalize variants only for the legacy selector. Preserve the actual case-sensitive URL.
    packet=json.loads(blob)
    rows=packet['announcements']
    original={}
    for row in rows:
        if str(row.get('adjunctType','')).lstrip('.').upper()=='PDF':
            row['adjunctType']='PDF'
            path=row.get('adjunctUrl') or ''
            if path.lower().endswith('.pdf'):
                row['adjunctUrl']=path[:-4]+'.PDF'
                original[row['adjunctUrl']]=path
    result=select_annual_filing(json.dumps(packet).encode(),code,org,year,as_of)
    if result['selected']:
        selected=result['selected']
        prefix='https://static.cninfo.com.cn/'
        selected['source_url']=prefix+original[selected['source_url'].removeprefix(prefix)]
        return selected
    if result['status']=='NO_MATCH':
        raise ValueError('NO_MATCH')
    # A correction notice without a superseding full document is not a safe substitute.
    revised=[]
    for row in rows:
        if row.get('secCode')!=code[:6] or row.get('orgId')!=org:
            continue
        published=datetime.fromtimestamp(row['announcementTime']/1000,CN_TIME)
        if not date(year,12,31)<published.date()<=as_of:
            continue
        title=row['announcementTitle'].split('：')[-1].strip()
        if not re.fullmatch(str(year)+r'年年度报告(?:全文)?[（(](?:修订|更正|更新)(?:后|版|稿)?[)）]',title):
            continue
        aid=str(row['announcementId'])
        if (not aid.isdigit() or row.get('adjunctType')!='PDF' or not re.fullmatch(
                r'finalpage/\d{4}-\d{2}-\d{2}/'+aid+r'\.PDF',row.get('adjunctUrl',''))):
            continue
        revised.append(dict(ts_code=code,org_id=org,reporting_year=year,announcement_id=aid,title=title,
                            published_on=published.date().isoformat(),source_url='https://static.cninfo.com.cn/'+original[row['adjunctUrl']]))
    if not revised:
        raise ValueError('AMBIGUOUS_VERSION')
    revised.sort(key=lambda x:x['published_on'])
    chosen=revised[-1]
    later=[r for r in rows if r.get('announcementId') in result['amendments']
           and datetime.fromtimestamp(r['announcementTime']/1000,CN_TIME).date().isoformat()>chosen['published_on']]
    if (later or len({r['announcement_id'] for r in revised if r['published_on']==chosen['published_on']})!=1
            or any(r['published_on']>chosen['published_on'] for r in result['candidates'])):
        raise ValueError('AMBIGUOUS_VERSION')
    return chosen


def pdf_pages(blob):
    import pypdfium2 as pdfium
    if not blob.startswith(b'%PDF-'):
        raise ValueError('INVALID')
    try:
        with _pdf_lock,pdfium.PdfDocument(blob) as pdf:
            if not 0<len(pdf)<=900:
                raise ValueError('LIMIT')
            pages={}
            for i in range(len(pdf)):
                with closing(pdf[i]) as page, closing(page.get_textpage()) as text:
                    pages[i+1]=normalize_page_text(text.get_text_bounded())
            return pages
    except pdfium.PdfiumError:
        raise ValueError('INVALID') from None


def issuer_id(reader,node,company):
    code=company['code']
    blob,_=reader.get('cninfo_issuers',node,REGISTRY)
    orgs={r['orgId'] for r in json.loads(blob)['stockList'] if r['code']==code[:6]
          and canonical(r['zwjc'])==canonical(company['name']) and r.get('category')=='A股'}
    if len(orgs)!=1:
        raise ValueError('UNVERIFIED')
    return next(iter(orgs))


def fetch_report(reader,node,company,year):
    code=company['code']
    cutoff=date.fromisoformat(reader.book.study['asOf'])
    if cutoff<=date(year,12,31):
        raise ValueError('LATE')
    org=issuer_id(reader,node,company)
    blob,_=reader.get('cninfo_search',node,SEARCH_URL,search_parameters(code,org,year,cutoff))
    doc=select_version(blob,code,org,year,cutoff)
    # Check for corrections on the new cutoff, then reuse the verified bytes of the same disclosure.
    if reader.book.path.parent.name=='workbench_adaptive':
        root=reader.book.path.parents[2]
        for entry in filings.available(root,cutoff.isoformat()):
            old=entry['manifest']
            if (entry['id']!=code or entry['year']!=year or old.get('announcement_id')!=doc['announcement_id']
                    or old['published_on'][:10]!=doc['published_on'][:10] or old.get('source_url')!=doc['source_url']):
                continue
            try:
                pages=filings.read(root,entry,pdf_pages)
            except (OSError,ValueError):
                continue
            reader.pages[old['sha256']]=pages
            if reader.transport is retrieve and reader.book.sender is market.fetch and cutoff.isoformat()>entry['checkedThrough']:
                path=filings.directory(root)/(old['sha256']+'.meta.json')
                try:
                    write_json(path,dict(read_json(path),checkedThrough=cutoff.isoformat()))
                except (OSError,ValueError):
                    reader.state['timing']['filingCacheWriteFailed']=True
            return old,pages
    blob,info=reader.get('cninfo_pdf',node,doc['source_url'],limit=PDF_LIMIT)
    if info['source']!=doc['source_url']:
        raise ValueError('UNVERIFIED')
    doc.update(document_id='cninfo-'+code[:6]+'-'+str(year)+'-ar-'+doc['announcement_id'],
               sha256=info['sha256'],obtained=info['obtained'],reporting_period=year)
    pages=archive_pages(reader,doc,blob)
    cover=canonical(''.join(pages.get(i,'') for i in (1,2,3)))
    if (str(year)+'年年度报告' not in cover or '年度报告摘要' in cover[:160]
            or not any(canonical(x) in cover for x in (company['issuer'],company['name']) if x)):
        raise ValueError('UNVERIFIED')
    if (reader.transport is retrieve and reader.book.sender is market.fetch
            and reader.book.path.parent.name=='workbench_adaptive'):
        try:
            filings.register(reader.book.path.parents[2],company,doc,blob,pages,cutoff.isoformat())
        except OSError:
            # A failed optional cache write must not discard a verified source.
            reader.state['timing']['filingCacheWriteFailed']=True
    return doc,pages


def archive_pages(reader,doc,blob):
    path=reader.base/(doc['sha256']+'.pages.json')
    if path.exists():
        return {int(k):v for k,v in read_json(path).items()}
    start=time.monotonic()
    pages=pdf_pages(blob)
    timing=reader.state['timing']
    timing['pdfParseMs']=timing.get('pdfParseMs',0)+round((time.monotonic()-start)*1000)
    write_json(path,{str(k):v for k,v in pages.items()},immutable=True)
    return pages


def snippets(doc,pages,keywords,*,products=False):
    doc_id=doc['document_id']
    year=str(doc['reporting_period'])
    def proof(page,start,end,kind):
        selected='\n'.join(pages[page].splitlines()[start-1:end])
        return dict(api='filing',company=doc['ts_code'],document=doc_id,period=year+'1231',label=kind,
                    field='normalized_text',unit='',row=page,value=selected,versionDate=doc['published_on'][:10],
                    sha256=doc['sha256'],lines=[start,end],url=doc.get('source_url',''),obtained=doc.get('obtained'))
    if products:
        from .product_tables import group_windows
        records={(doc_id,p):SimpleNamespace(normalized_text=text) for p,text in pages.items()}
        windows=product_windows(records,doc_id)
        if windows:
            return [proof(w['pdf_page'],w['line_start'],w['line_end'],'分产品收入表') for w in windows]
        grouped=[proof(*w) for w in group_windows(pages,int(year))]
        if grouped:
            return grouped
    ranked=[]
    topic={'主营业务','主要产品','主营产品','主要业务','业务概况','经营范围','公司业务'}
    narrative=bool(topic.intersection(keywords)) and not products
    terms=set(keywords)
    if narrative:
        terms.update(('主要从事','从事的主要业务','主要产品','主营业务'))
    for page,raw in pages.items():
        lines=raw.splitlines()
        if any(s.strip()=='目录' for s in lines[:6]):
            continue
        for i,line in enumerate(lines):
            if not any(w in line for w in terms):
                continue
            start,end=max(0,i-2),min(len(lines),i+6)
            window=''.join(lines[start:end])
            score=sum(10 for w in terms if w in window)+min(len(line),90)/15
            if narrative:
                # “主营业务” often occurs in an accounting table with no product description.
                if len(re.findall(r'\d[\d,]*\.\d+',window))>=4:
                    continue
                score+=sum(14 for w in terms-topic if w in line)
                score+=sum(4 for w in ('公司','产品','制造','研发','应用','用于','生产','业务') if w in window)
            ranked.append((score,page,start+1,end))
    result={}
    for _,page,start,end in sorted(ranked,key=lambda x:(-x[0],x[1])):
        if page not in result:
            result[page]=proof(page,start,end,'年报原文')
        if len(result)>=3:
            break
    return list(result.values())


def document(reader,desk,node,action,company):
    study=reader.book.study
    keywords=action.get('keywords',[])
    if not isinstance(keywords,list) or not keywords or not all(isinstance(k,str) and k.strip() for k in keywords):
        raise ValueError('BAD_QUERY')
    years=study['time']['fiscalYears']
    if study['sourceMode']=='local' and study['time'].get('implicit'):
        years=reader.state['resolution'].get('localYears') or years
    year=action.get('year')
    if year and int(year) not in {y-d for y in years for d in (0,1)}:
        raise ValueError('WRONG_SCOPE')
    targets=[int(year)] if year else [max(years)] if years else []
    if not targets:
        raise ValueError('BAD_QUERY')
    code=company['code']
    if reader.filings is None:
        reader.filings=desk._filings()
    entries=reader.filings
    saved=[e for e in filings.available(desk.root,study['asOf']) if e['id']==code
           and (study['sourceMode']=='local' or e['checkedThrough']>=study['asOf'])]
    def eligible(e):
        doc=e['manifest']
        return (e['status']=='READY' and doc['ts_code']==code and doc.get('published_on')
                and doc['published_on'][:10]<=study['asOf'])
    if study['time'].get('implicit') and not year and study['sourceMode']=='local':
        local=[int(e['manifest']['reporting_period']) for e in entries if eligible(e)]
        targets=[max(local+[e['year'] for e in saved],default=targets[0])]
    target=targets[0]
    matches=[e for e in entries if eligible(e) and int(e['manifest']['reporting_period'])==target]
    shared=[e for e in saved if e['year']==target]
    if not shared and not matches and any(e['manifest']['ts_code']==code and int(e['manifest']['reporting_period'])==target
                           for e in entries):
        reader.filings=desk._filings(repair={(code,target)})
        matches=[e for e in reader.filings if eligible(e) and int(e['manifest']['reporting_period'])==target]
    products=any(re.search('分产品|产品收入|产品营收|营收构成|产品构成',k) for k in keywords)
    def results(doc,pages):
        if not products and not study['time'].get('statements'):
            values=annual.requested(doc,pages,keywords)
            if values and not any(re.search('原因|说明|主营|产品|业务|竞争',k) for k in keywords):
                return values
            if values:
                return values+snippets(doc,pages,keywords)
        return snippets(doc,pages,keywords,products=products)
    if shared:
        entry=max(shared,key=lambda e:e['manifest']['published_on'])
        doc=entry['manifest']
        key=doc['sha256']
        try:
            if key not in reader.pages:
                reader.pages[key]=filings.read(desk.root,entry,pdf_pages)
            return results(doc,reader.pages[key])
        except (OSError,ValueError):
            if not matches and study['sourceMode']=='local':
                raise ValueError('UNVERIFIED') from None
    if matches:
        entry=max(matches,key=lambda e:e['manifest']['published_on'])
        doc=entry['manifest']
        key=doc['sha256']
        if key not in reader.pages:
            with (desk.root/entry['snapshot']['pages_path']).open(encoding='utf8') as rows:
                reader.pages[key]={page['pdf_page']:page['normalized_text'] for page in map(json.loads,rows)}
        pages=reader.pages[key]
    elif study['sourceMode']=='public':
        doc,pages=fetch_report(reader,node,company,target)
    else:
        raise ValueError('NO_MATCH')
    return results(doc,pages)



def product_cells(parts,year):
    from finresearch.retrieval.disclosure import segment_cells
    if parsed:=segment_cells(parts,year):
        return parsed
    # Wrapped tables with the amount columns before the multi-line percentage headings.
    text='\n'.join(parts)
    header=re.search(r'主营业务分产品情况\s+分产品\s+营业收入\s+营业成本\s+毛利率\(%\)\s+'
                     r'营业收入比\s*上年增减\s*\(%\)\s+营业成本比\s*上年增减\s*\(%\)\s+毛利率比\s*上年增减\s*\(%\)',text)
    units=re.findall(r'(?m)^单位[:：]\s*(万元|元)\s*币种[:：]人民币\s*$',text)
    if not header or len(units)!=1 or re.search('口径调整|不可比|分类发生变化',text):
        return None
    body=text[header.end():].split('主营业务分产品变动说明')[0]
    labels={}
    start=0
    for match in re.finditer(r'([\d,]+\.\d{2})\s+[\d,]+\.\d{2}\s+-?[\d.]+\s+-?[\d.]+\s+-?[\d.]+[^\n]*',body):
        label=re.sub(r'个?百分点|\s+','',body[start:match.start()])
        if not label or len(label)>80 or (label,year) in labels:
            return None
        start=match.end()
        pos=header.end()+match.start()
        for i,part in enumerate(parts):
            if pos<len(part):
                labels[label,year]=i,pos,match[1]
                break
            pos-=len(part)+1
    return (units[0],labels) if labels else None


def reconcile(state,*,requested_periods=()):
    """Keep both independently dated inputs. Only an exact same-scope cell can corroborate a value."""
    from decimal import Decimal
    from finresearch.contracts.derived_amounts import parse_cny_cell, standardize_cny
    from .actions import remember, compare
    from .product_tables import columns
    proofs=state['proofs']
    regions={}
    for rid,p in proofs.items():
        if p['api']=='filing' and p['label'] in ('分产品收入表','分产品收入对照表','分产品成本表'):
            regions.setdefault((p['company'],p['period'],p['sha256'],p['label']),[]).append(rid)
    for (company,report,_,kind),refs in regions.items():
        refs.sort(key=lambda k:(proofs[k]['row'],proofs[k]['lines'][0]))
        parts=[proofs[k]['value'] for k in refs]
        updated=set()
        for label,year,field,unit,index,offset,number in columns(parts,int(report[:4]),kind,product_cells):
            period=str(year)+'1231'
            if ((period!=report and (company,period) not in requested_periods)
                    or label.endswith(('合计','小计','总计')) or label in ('产品','其他业务')
                    or parts[index][offset:offset+len(number)]!=number):
                continue
            matches=[p for p in proofs.values() if p['api'] in ('fina_mainbz','filing_cell') and p['field']==field
                     and p['company']==company and p['period']==period and p['category']=='P'
                     and p['group']=='明细' and canonical(label)==canonical(p['item'])]
            try:
                value=standardize_cny(parse_cny_cell(number),unit)
            except ValueError:
                continue
            loc=proofs[refs[index]]
            cell=dict(ref=refs[index],row=loc['row'],line=loc['lines'][0]+parts[index][:offset].count('\n'),
                      amount=number,unit=unit,regions=refs)
            if not matches or any(p['api']=='filing_cell' for p in matches):
                # A dated annual report can supply the number even without an API observation.
                proof=dict(api='filing_cell',field=field,company=company,period=period,item=label,
                           label='主营收入' if field=='bz_sales' else '主营成本',group='明细',category='P',value=format(value,'f'),unit='元',
                           publisher='年报分产品表',cell=cell,sha256=loc['sha256'],versionDate=loc['versionDate'],
                           url=loc.get('url',''),obtained=loc.get('obtained'),document=loc['document'])
                for node in loc['nodes']:
                    remember(state,node,proof)
                    updated.add(node)
            conflict=any(Decimal(p['value'])!=value for p in matches)
            for p in matches:
                if p['api']=='fina_mainbz' or conflict:
                    p['crosscheck']=dict(cell,match=not conflict)
                if conflict:
                    for node in p['nodes']:
                        target=state['nodes'][node]
                        if 'CONFLICT' not in target['issues']:
                            target['issues'].append('CONFLICT')
        for node in updated:
            compare(state,node)
    propagate_conflicts(state)


def propagate_conflicts(state):
    """A challenged input invalidates its derived facts and every consumer, not unrelated branches."""
    from .actions import invalidate
    proofs=state['proofs']
    rejected={r for r,p in proofs.items() if p.get('disputed') or p.get('crosscheck',{}).get('match') is False}
    if not rejected:
        return
    # Inputs are immutable and always exist before the derived record.
    for rid,p in sorted(proofs.items(),key=lambda pair:int(pair[0][1:])):
        if rejected.intersection(p.get('inputs',{}).values()):
            rejected.add(rid)
    fresh={r for r in rejected if not proofs[r].get('disputed')}
    for rid in fresh:
        proofs[rid]['disputed']=True
    for key,n in state['nodes'].items():
        if fresh.intersection(n['refs']+n.get('basedOn',[])) or rejected.intersection(n['adopted']):
            invalidate(state['nodes'],key)
            if 'CONFLICT' not in n['issues']:
                n['issues'].append('CONFLICT')
