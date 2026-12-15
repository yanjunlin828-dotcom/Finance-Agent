"""Comparable annual figures from the key accounting data table, including restatements."""
from decimal import Decimal
import re

from finresearch.contracts.derived_amounts import standardize_cny
from . import filings

FIELDS={
    'revenue':('营业收入','营业收入','营收|营业收入'),
    'n_income_attr_p':('归属于上市公司股东的净利润','归母净利润','归母|净利润|盈利'),
    'n_cashflow_act':('经营活动产生的现金流量净额','经营活动现金流量净额','现金流|经营净现金'),
}
MONEY=re.compile(r'-?(?:\d{1,3}(?:,\d{3})+|\d+)\.\d{2}')


def table(doc,pages,fields):
    """Read only anchored rows and an explicit current/prior heading. Ignore quarterly tables."""
    year=int(doc['reporting_period'])
    for page in sorted(pages)[:30]:
        text=pages[page]
        if '主要会计数据' not in text or '营业收入' not in text:
            continue
        header=text[text.index('主要会计数据'):text.index('营业收入')]
        head=re.sub(r'\s+','',header)
        if (f'{year}年{year-1}年' not in head or '比上年' not in head or
                '调整前' in head and '调整前调整后' not in head):
            continue
        revised='调整前调整后' in head
        unit=re.search(r'单位[:：](万元|元)',head)
        result={}
        for row in (page,page+1):
            raw=pages.get(row,'')
            lines=raw.splitlines()
            start=raw.index('营业收入') if row==page else 0
            end=re.search('基本每股收益|分季度主要|主要财务指标|季度报告',raw[start:])
            section=raw[start:start+end.start()] if end else raw[start:]
            compact=re.sub(r'\s+','',section)
            positions=[m.start()+start for m in re.finditer(r'\S',section)]
            for field in fields:
                title,label,_=FIELDS[field]
                match=re.search(re.escape(title)+r'(?:\((万元|元)\))?',compact)
                if not match or field in result:
                    continue
                scale=match[1] or (unit[1] if unit else None)
                if not scale:
                    continue
                cells=[]
                pos=match.end()
                for _ in range(3 if revised else 2):
                    token=MONEY.match(compact,pos)
                    if not token:
                        break
                    cells.append(token[0])
                    pos=token.end()
                if len(cells)!=(3 if revised else 2):
                    continue
                values=[standardize_cny(Decimal(t.replace(',','')),scale) for t in cells]
                if values[-1]>0:
                    change=(values[0]-values[-1])/values[-1]*100
                    rate=re.match(r'(-?\d+\.\d{2})',compact[pos:])
                    if not rate or abs(Decimal(rate[1])-change)>Decimal('0.011'):
                        continue
                first=raw.count('\n',0,positions[match.start()])+1
                last=raw.count('\n',0,positions[pos-1])+1
                first_header=text.count('\n',0,text.index('主要会计数据'))+1
                end_header=text.count('\n',0,text.index('营业收入'))+1
                pair=[]
                for i,t in ((0,year),(-1,year-1)):
                    adjusted=revised and i==-1
                    cell=dict(row=row,line=first,amount=cells[i],unit=scale,headerPage=page,
                              heading=header.strip(),headerLines=[first_header,end_header],
                              excerpt='\n'.join(lines[first-1:last]),lastLine=last)
                    if adjusted:
                        cell['original']=cells[1]
                    pair.append(dict(api='filing_cell',company=doc['ts_code'],field=field,
                         label=label+('（追溯调整后）' if adjusted else ''),period=str(t)+'1231',
                         value=format(values[i],'f'),unit='元',publisher='年报主要会计数据',
                         document=doc['document_id'],sha256=doc['sha256'],url=doc.get('source_url',''),
                         obtained=doc.get('obtained'),versionDate=doc['published_on'][:10],cell=cell))
                result[field]=pair
            if end:
                break
        if result:
            return result
    return {}


def requested(doc,pages,keywords):
    fields=[f for f,(_,_,pattern) in FIELDS.items() if re.search(pattern,' '.join(keywords))]
    if not fields:
        return []
    return [p for pair in table(doc,pages,fields).values() for p in pair]


def checked_cells(reader,company,period,fields,observations=()):
    """Reuse a checked report's current or comparative column. Never initiate a download."""
    from .documents import pdf_pages
    book=reader.book
    fields=set(fields).intersection(FIELDS)
    if (not fields or not book.study['time']['fiscalYears'] or book.path.parent.name!='workbench_adaptive' or book.study['time'].get('statements')
            or not period.endswith('1231') or book.stopped()):
        return []
    root=book.path.parents[2]
    if not hasattr(reader,'library'):
        reader.library=list(filings.available(root,book.study['asOf']))
    years=book.study['time']['fiscalYears']
    entries=[e for e in reader.library if e['id']==company and e['checkedThrough']==book.study['asOf']
             and e['year'] in {int(period[:4]),int(period[:4])+1} and e['year']<=max(years)]
    result=[]
    for entry in sorted(entries,key=lambda e:(e['year'],e['manifest']['published_on']),reverse=True):
        doc=entry['manifest']
        key=doc['sha256']
        try:
            if key not in reader.pages:
                reader.pages[key]=filings.read(root,entry,pdf_pages)
            rows=table(doc,reader.pages[key],sorted(fields))
        except (OSError,ValueError):
            continue
        for field,pair in rows.items():
            fields.remove(field)
            other=next(p for p in pair if p['period']!=period)
            # Never splice a base from a different version into the observed series.
            if any(Decimal(p['value'])!=Decimal(other['value']) for p in observations
                   if p['company']==company and p['field']==field and p['period']==other['period']
                   and p['api'] in ('income','cashflow') and not p.get('basis') and not p.get('disputed')):
                continue
            result.extend(p for p in pair if p['period']==period)
        if not fields:
            break
    return result


def adjusted(reader,after,before):
    """Use an already available same-version filing. Never make extra network calls here."""
    if (after['field'] not in FIELDS or after['api'] not in ('income','cashflow')
            or not after['period'].endswith('1231') or after.get('basis')):
        return None
    from .documents import pdf_pages
    book=reader.book
    if book.path.parent.name!='workbench_adaptive':
        return None
    root=book.path.parents[2]
    if not hasattr(reader,'library'):
        reader.library=list(filings.available(root,book.study['asOf']))
    for e in reader.library:
        if not e.get('restated',True) or e['id']!=after['company'] or str(e['year'])!=after['period'][:4]:
            continue
        doc=e['manifest']
        if doc['published_on'][:10].replace('-','')!=after.get('versionDate'):
            continue
        key=doc['sha256']
        try:
            if key not in reader.pages:
                reader.pages[key]=filings.read(root,e,pdf_pages)
            pair=table(doc,reader.pages[key],[after['field']]).get(after['field'])
        except (ValueError,OSError):
            continue
        if not pair or 'original' not in pair[1]['cell']:
            continue
        prior=pair[1]
        old=standardize_cny(Decimal(prior['cell']['original'].replace(',','')),prior['cell']['unit'])
        if (Decimal(pair[0]['value'])==Decimal(after['value']) and old==Decimal(before['value'])
                and old!=Decimal(prior['value'])):
            return prior
    return None
