"""Small task-bound UTF-8 tables and texts. Actions contain handles, never paths."""
import csv
from datetime import date
from hashlib import sha256
from io import StringIO
import re
from .market import REASONS

REASONS.update(NO_ROW='没有匹配的记录，请检查文件、行范围和关键词',
               EMPTY_TABLE='所附表格只有表头，没有可供核对的数据行',
               BAD_TABLE='表头重复、列数不一致或表格格式无法识别',
               TOO_MANY_CELLS='选中的数据过多，请缩小行范围或指定列')
LIMIT=256*1024


def digest(text):
    return sha256(text.encode('utf-8')).hexdigest()


def validate(body):
    files=body.get('materials')
    contents=body.get('contents')
    if (not isinstance(files,list) or not 1<=len(files)<=6 or not isinstance(contents,list)
            or len(files)!=len(contents) or body.get('shareMaterials') is not True):
        raise ValueError('INVALID_RESEARCH_MATERIAL')
    size=0
    for meta,text in zip(files,contents):
        if not isinstance(meta,dict) or not isinstance(text,str) or not text.strip() or '\0' in text:
            raise ValueError('INVALID_RESEARCH_MATERIAL')
        name=meta.get('name')
        size+=len(text.encode('utf-8'))
        if (size>LIMIT or not isinstance(name,str) or not re.fullmatch(r'[^/\\:\x00-\x1f]{1,120}\.(csv|tsv|txt|md)',name,re.I)
                or set(meta)!={'name','sha256','publishedOn'} or digest(text)!=meta['sha256']):
            raise ValueError('INVALID_RESEARCH_MATERIAL')
        stamp=meta['publishedOn']
        if not isinstance(stamp,str) or stamp and date.fromisoformat(stamp).isoformat()!=stamp:
            raise ValueError('INVALID_RESEARCH_MATERIAL')
    return [dict(m,id='M'+str(i+1)) for i,m in enumerate(files)]


def source(book,action):
    files=book.study.get('materials',[])
    index=next((i for i,m in enumerate(files) if m['id']==action.get('id')),None)
    if index is None or index>=len(book.contents):
        raise ValueError('WRONG_SCOPE')
    meta=files[index]
    text=book.contents[index]
    if digest(text)!=meta['sha256']:
        raise ValueError('INVALID')
    stamp=meta['publishedOn']
    if not stamp and book.study['historical']:
        raise ValueError('UNDATED')
    if stamp and stamp>book.study['asOf']:
        raise ValueError('LATE')
    if book.stopped():
        raise ValueError('STOP')
    words=action.get('keywords',[])
    if not isinstance(words,list) or len(words)>6 or any(not isinstance(w,str) or not w or len(w)>48 for w in words):
        raise ValueError('BAD_QUERY')
    start,end=action.get('startRow',1),action.get('endRow',len(text)+1)
    if not isinstance(start,int) or not isinstance(end,int) or not 1<=start<=end:
        raise ValueError('BAD_QUERY')
    base=dict(document=meta['name'],company=meta['name'],publisher='用户选定资料',sha256=meta['sha256'],
              materialId=meta['id'],versionDate=stamp,period=stamp or '未标日期',unit='',channel='attachment')
    def matches(line,n):
        return start<=n<=end and (not words or any(w.casefold() in line.casefold() for w in words))
    text=text.lstrip('\ufeff')
    ext=meta['name'].rsplit('.',1)[1].lower()
    proofs=[]
    if ext in ('csv','tsv'):
        try:
            records=csv.reader(StringIO(text,newline=''),delimiter=',' if ext=='csv' else '\t',strict=True)
            headers=[h.strip() for h in next(records,[])]
            if not headers or not all(headers) or len(headers)!=len(set(headers)) or len(headers)>64:
                raise ValueError('BAD_TABLE')
            columns=action.get('columns',headers)
            if not isinstance(columns,list) or not columns or any(c not in headers for c in columns):
                raise ValueError('BAD_QUERY')
            has_data=False
            for row in records:
                if any(v.strip() for v in row):
                    has_data=True
                if not row or not matches(' '.join(row),records.line_num):
                    continue
                if len(row)!=len(headers):
                    raise ValueError('BAD_TABLE')
                proofs.extend(cells(base,headers,row,records.line_num,columns))
                if len(proofs)>80:
                    raise ValueError('TOO_MANY_CELLS')
            if not has_data:
                raise ValueError('EMPTY_TABLE')
        except csv.Error:
            raise ValueError('BAD_TABLE') from None
    else:
        for i,line in enumerate(text.splitlines(),1):
            if not line.strip() or not matches(line,i):
                continue
            pos=min((line.casefold().find(w.casefold()) for w in words if w.casefold() in line.casefold()),default=0)
            start_char=max(0,pos-180)
            proofs.append(dict(base,api='material_text',field='line',label='原文',value=line[start_char:start_char+960],
                               row=i,column=start_char+1,lines=[i,i]))
            if len(proofs)>=8:
                break
    if not proofs:
        raise ValueError('NO_ROW')
    return proofs


def cells(base,headers,row,n,columns):
    values=dict(zip(headers,(v.strip() for v in row)))
    period=next((v for k,v in values.items() if v and k in ('期间','年月','年份','日期','年度','月份','时间','period','date')),None)
    dimensions=[]
    numeric=[]
    for col,(h,v) in enumerate(values.items(),1):
        if not v:
            continue
        if (not re.fullmatch(r'[+-]?(?:\d{1,3}(?:,\d{3})+|\d+)(?:\.\d+)?[%％]?',v)
                or h in ('编号','代码','ID','id') or v==period):
            if v!=period:
                dimensions.append(h+' '+v)
            continue
        if h in columns:
            match=re.search(r'[(（]([^()（）]{1,12})[)）]$',h)
            unit='%' if v.endswith(('%','％')) else match[1] if match else ''
            numeric.append((col,h,v.rstrip('%％').replace(',',''),unit))
    if len(''.join(row))>2400:
        raise ValueError('TOO_MANY_CELLS')
    excerpt=' · '.join(k+' '+v for k,v in values.items() if v)
    common=dict(base,row=n,lines=[n,n],period=period or base['period'],excerpt=excerpt,item=' / '.join(dimensions))
    if not numeric and not any(values[h] for h in columns):
        return
    if not numeric:
        yield dict(common,api='material_text',field='row',label='表格原文',value=excerpt)
    for col,h,v,unit in numeric:
        yield dict(common,api='material_cell',field=h,label=h,value=v,column=col,unit=unit)
