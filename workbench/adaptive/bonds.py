"""Convertible quotes and annual coupons. Neither proves the investor's cash return."""
from datetime import date
from decimal import Decimal
import re

from . import web_material
from .actions import remember
from .market import INDEX
from .scope import convertible


def identify(book,node,requested):
    text=book.study['question'].upper()
    codes=set(re.findall(r'(?<!\d)1[12]\d{4}(?:\.SH|\.SZ)?(?!\d)',text))
    code=next(iter(codes),'')
    if len(codes)>1:
        if not requested or requested not in codes:
            raise ValueError('NO_BOND')
        code=requested
    params={'ts_code':code} if '.' in code else {}
    data=book.read('cb_basic',params,'ts_code,bond_short_name,stk_code,stk_short_name,value_date,maturity_date,list_date,delist_date',node)
    if data['status']!='OK':
        raise ValueError(data['status'])
    matches=[r for r in data['rows'] if (code in (r['ts_code'],r['ts_code'][:6]) if code
             else r.get('bond_short_name') and r['bond_short_name'].upper() in text)]
    if len(matches)!=1:
        raise ValueError('NO_BOND')
    row=matches[0]
    if requested and requested not in (row['ts_code'],row['ts_code'][:6]):
        raise ValueError('WRONG_SCOPE')
    if not row.get('list_date') or row['list_date']>book.study['asOf'].replace('-',''):
        raise ValueError('LATE')
    return row


def disclosed_rate(reader,node,bond,day):
    """Read an issuer's interest notice and require this bond and this accrual period."""
    study=reader.book.study
    issuer=dict(code=bond['stk_code'],name=bond['stk_short_name'])
    year=int(day[:4])
    request=dict(channel='cninfo',keywords=['付息'],start=f'{year-1}-01-01',end=f'{year}-12-31',limit=6)
    ids=web_material.find(reader,node,issuer,request)
    reader.matches=[k for k in ids if bond['bond_short_name'] in reader.state['candidates'][k]['title']]
    for key in reader.matches[:2]:
        candidate=reader.state['candidates'][key]
        if candidate['revised'] or candidate['dateHint']>study['asOf']:
            continue
        try:
            texts=web_material.open_result(reader,node,dict(id=key,keywords=['票面利率','计息','付息方案']))
        except (ValueError,OSError):
            continue
        for p in texts:
            cover=reader.pages[p['sha256']].get(1,'')
            cover=re.sub(r'\s+','',cover)
            if (bond['bond_short_name'] not in cover or
                    not re.search(r'(?:转债|债券)代码[:：]?'+bond['ts_code'][:6]+r'(?!\d)',cover)):
                continue
            text=re.sub(r'\s+','',p['value'])
            day_pattern=r'(\d{4})年(\d{1,2})月(\d{1,2})日'
            m=re.search(r'计息期(?:间)?(?:为|自|[:：])?'+day_pattern+'至'+day_pattern+
                        r'.{0,38}?票面利率(?:为|[:：])?(\d+(?:\.\d+)?)%',text)
            if not m:
                continue
            first,last=(date(*map(int,m.groups()[i:i+3])).strftime('%Y%m%d') for i in (0,3))
            if first<=day<=last:
                return dict(api='filing_cell',document=p['document'],sha256=p['sha256'],publisher=p['publisher'],
                    url=p['url'],versionDate=p['versionDate'],obtained=p['obtained'],period=first+'–'+last,
                    cell=dict(row=p['page'],line=p['lines'][0],lastLine=p['lines'][1],excerpt=p['value'],amount=m[7],unit='%'),
                    value=m[7])


def rate(book,reader,node,bond,day):
    params=dict(ts_code=bond['ts_code'])
    if not book.study['historical']:
        raw=book.read('cb_rate',params,'ts_code,rate_freq,rate_start_date,rate_end_date,coupon_rate',node)
        matching=[(i,r) for i,r in enumerate(raw['rows']) if r.get('ts_code')==bond['ts_code']
                  and (r.get('rate_start_date') or '9')<=day<=(r.get('rate_end_date') or '')
                  and isinstance(r.get('coupon_rate'),(int,float))]
        if len(matching)==1:
            i,r=matching[0]
            return dict(api='cb_rate',params=params,row=i,rowKey=r,obtained=raw['obtained'],sha256=raw['sha256'],
                        period=r['rate_start_date']+'–'+r['rate_end_date'],value=str(r['coupon_rate']),version=INDEX)
    if 'cninfo' in book.study['discovery']['publicSources'] and bond.get('stk_short_name'):
        return disclosed_rate(reader,node,bond,day)


def collect(book,node,action,reader):
    study=book.study
    if study['sourceMode']!='public':
        raise ValueError('LOCAL')
    if not convertible(study):
        raise ValueError('WRONG_SCOPE')
    bond=identify(book,node,action.get('ts_code'))
    code=bond['ts_code']
    base=dict(company=bond['bond_short_name'],bondCode=code)
    low,high=(study['time'][k].replace('-','') for k in ('start','end'))
    question=study['question']
    refs,issues=[],[]
    if low>high:
        raise ValueError('WRONG_SCOPE')
    def add(**fields):
        refs.append(remember(book.state,node,dict(base,**fields)))
    if action['api']!='cb_rate':
        params=dict(ts_code=code,start_date=low,end_date=high)
        raw=book.read('cb_daily',params,'ts_code,trade_date,close',node)
        rows={}
        for i,row in enumerate(raw['rows']):
            when=row.get('trade_date') or ''
            value=row.get('close')
            if (row.get('ts_code')==code and low<=when<=high and isinstance(value,(int,float)) and value>0
                    and bond['list_date']<=when and when<(bond.get('delist_date') or '99999999')):
                if when in rows and rows[when][1]!=value:
                    issues.append('CONFLICT')
                    rows[when]=(i,None)
                else:
                    rows[when]=(i,value)
        if len(raw['rows'])>=2000:
            issues.append('LIMIT')
        if raw['status']!='OK':
            issues.append(raw['status'])
        dates=sorted(rows)
        for day in dict.fromkeys(dates[:1]+dates[-1:]):
            i,price=rows[day]
            if price is not None:
                add(api='cb_daily',params=params,period=day,versionDate=day,row=i,rowKey=raw['rows'][i],
                    value=str(price),field='close',label='转债收盘价',unit='元',version=INDEX,
                    obtained=raw['obtained'],sha256=raw['sha256'])
        if low<bond['list_date'] or high>=(bond.get('delist_date') or '99999999'):
            issues.append('NO_BOND_PAIR')
        if len(refs)==2 and not issues:
            a,b=(Decimal(book.state['proofs'][r]['value']) for r in refs)
            add(api='formula',field='quote_return',label='转债收盘价涨跌幅',period=dates[0]+'–'+dates[-1],
                inputs=dict(before=refs[0],after=refs[1]),formula='(after - before) / before * 100',
                value=str((b-a)/a*100),unit='%')
        elif low!=high or not refs:
            issues.append('NO_BOND_PAIR')
    if action['api']=='cb_rate' or re.search('票面|票息|利息|付息|收息',question):
        try:
            proof=rate(book,reader,node,bond,high)
        except (ValueError,KeyError,OSError,TypeError):
            proof=None
        if proof:
            add(**proof,label='计息期票面年利率',field='coupon_rate',unit='%')
        else:
            issues.append('NO_COUPON')
    if re.search('持有|含息|总回报|亏|赚',question):
        issues.append('NO_CASHFLOWS')
    if re.search('偿付|还债|偿债|违约',question):
        issues.append('NO_SETTLEMENT')
    return refs,list(dict.fromkeys(issues))
