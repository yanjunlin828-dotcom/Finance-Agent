"""A two-period panel. Membership, pair coverage and the denominator are kept distinct."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import re
from statistics import median

from .actions import attach,remember
from .market import METRICS, META, REASONS

REASONS.update(NO_SECTOR='未匹配到唯一的申万行业，请给出更具体的行业名称',
               NO_HISTORY='缺少当时的成分和主营快照，不能用今天的名单代替',
               INCOMPLETE_SAMPLE='部分公司缺少两期可比数据，详见样本表',
               SAMPLE_LIMIT='取材预算有限，样本表列出未取数的公司')
EXCHANGES={'SH':'SSE','SZ':'SZSE','BJ':'BSE'}


def classify(sector,text):
    if not text:
        return '待核','无主营介绍'
    if sector=='半导体设备':
        if re.search('零部件|零件|结构件|探针卡|配件',text) and not re.search('生产线|整机',text):
            return '排除','零部件或配套硬件'
        if not (re.search('半导体|集成电路|晶圆',text) and re.search('设备|装备|测试系统|仪器',text)):
            return '待核','未能从主营确认半导体整机业务'
        return '纳入','主营含半导体设备，按公司合并口径'
    return '纳入','申万行业成分，按公司合并口径'


def members(book,node):
    study=book.study
    if study['sourceMode']!='public':
        raise ValueError('LOCAL')
    if study['historical']:
        raise ValueError('NO_HISTORY')
    if (study['kind']!='INDUSTRY' or study['discovery']['rule']!='NAMED_ISSUERS_OR_REQUESTED_SW_SECTOR'
            or book.state['resolution']['kind']!='INDUSTRY'):
        raise ValueError('WRONG_SCOPE')
    def read(api,p,fields):
        data=book.read(api,p,fields,node)
        if data['status']!='OK':
            raise ValueError(data['status'])
        return data
    question=study['question']
    classified=None
    for level in ('L3','L2','L1'):
        result=read('index_classify',dict(level=level,src='SW2021'),'index_code,industry_name,level,src')
        matches=[r for r in result['rows'] if r['industry_name'] and r['industry_name'] in question
                 and r['level']==level and r['src']=='SW2021']
        if matches:
            if len(matches)==1:
                classified=matches[0]
            break
    if not classified:
        raise ValueError('NO_SECTOR')
    key=level.lower()+'_code'
    name=classified['industry_name']
    code=classified['index_code']
    cutoff=study['asOf'].replace('-','')
    listing=read('index_member_all',{key:code,'is_new':'Y'},f'ts_code,name,{key},{level.lower()}_name,in_date,out_date')
    rows={}
    for row in listing['rows']:
        c=row['ts_code']
        if (row.get(key)!=code or row.get('out_date') or not row.get('in_date') or row['in_date']>cutoff
                or not re.fullmatch(r'\d{6}\.(?:SH|SZ|BJ)',c)):
            continue
        if c not in rows or row['in_date']<rows[c]['in_date']:
            rows[c]=row
    profiles={}
    for exchange in sorted({EXCHANGES[c[-2:]] for c in rows}):
        data=book.read('stock_company',dict(exchange=exchange),'ts_code,main_business',node)
        for row in data['rows']:
            if row['ts_code'] in rows:
                profiles[row['ts_code']]=row.get('main_business') or ''
    candidates=[]
    for c,r in sorted(rows.items(),key=lambda pair:(pair[1]['in_date'],pair[0])):
        text=profiles.get(c,'')
        status,reason=classify(name,text)
        candidates.append(dict(code=c,name=r['name'],joined=r['in_date'],profile=text[:260],
                               status=status,reason=reason))
    return dict(name=name,classification=code,level=level,source='申万 2021 · 当前成分与 Tushare 上市公司主营',
                sha256=listing['sha256'],obtained=listing['obtained'],candidates=candidates)


def stats(pairs):
    """A metric uses its own matched pairs. Growth rates require a positive base."""
    first=sum(a for a,b in pairs.values())
    last=sum(b for a,b in pairs.values())
    delta=last-first
    leader=min(pairs,key=lambda c:(pairs[c][0]-pairs[c][1],c))
    a,b=pairs[leader]
    growth=[(y-x)/x*100 for x,y in pairs.values() if x>0]
    result=dict(before=first,after=last,delta=delta,count=len(pairs),up=sum(y>x for x,y in pairs.values()),
                rateCount=len(growth),leadDelta=b-a)
    if first>0:
        result['growth']=delta/first*100
    if growth:
        result['median']=median(growth)
    if delta>0:
        result['share']=(b-a)/delta*100
    if first-a>0:
        result['excluding']=(delta-(b-a))/(first-a)*100
    return leader,result


MEASURES={
    'before':('上年合计','元','Σ上年'), 'after':('本年合计','元','Σ本年'),
    'delta':('变化额','元','Σ本年 − Σ上年'), 'count':('可比家数','家','两期都有值的公司数'),
    'up':('增长家数','家','本年 > 上年的公司数'), 'rateCount':('增速有效家数','家','上年为正的公司数'),
    'leadDelta':('最大增量','元','最大单家增量'), 'growth':('合计增速','%','合计变化额 / 上年合计 × 100'),
    'median':('增速中位数','%','基数为正的公司增速中位数'), 'share':('最大增量贡献','%','最大单家增量 / 合计增量 × 100'),
    'excluding':('剔除最大贡献者后增速','%','剔除该公司后，合计变化额 / 上年合计 × 100')
}


def panel(book,node,action,reader=None):
    from .annual import adjusted
    state=book.state
    years=book.study['time']['fiscalYears']
    if book.study['time'].get('statements'):
        raise ValueError('UNSUPPORTED')
    if len(years)!=2 or years[1]-years[0]!=1:
        raise ValueError('BAD_QUERY')
    periods=[str(y)+'1231' for y in years]
    if 'sector' not in state:
        state['sector']=members(book,node)
    sector=state['sector']
    default=['revenue','n_income_attr_p','n_cashflow_act']
    prior=sector.get('metrics',{})
    fields=action.get('fields') or list(prior) or default
    if isinstance(fields,str):
        fields=fields.replace(' ','').split(',')
    if not fields or not set(fields)<=set(default+['total_revenue']):
        raise ValueError('BAD_QUERY')
    if '银行' in sector['name']:
        fields=['total_revenue','n_income_attr_p']
    fresh=set(fields)-prior.keys()
    apis={api:sorted(fresh&METRICS[api].keys()) for api in ('income','cashflow')}
    apis={a:f for a,f in apis.items() if f}
    admissible=[r for r in sector['candidates'] if r['status']=='纳入']
    # Keep the same sample boundary on a cold start and on replay of a partial batch.
    if not prior:
        remaining=book.study['discovery']['maximumRequests']-len(book.calls)
        cost=len(apis)
        if '银行' not in sector['name'] and re.search('现金|表现|资金|回款',book.study['question']):
            cost=2
        size=min(len(admissible),max(0,remaining//cost))
        for r in admissible[size:]:
            r.update(status='未取数',reason='按纳入日期、代码排序后超出预算')
        admissible=admissible[:size]
        scope=state['resolution']
        scope.update(sample=f"申万{sector['name']} · 当前成分 {len(sector['candidates'])} 家，分析 {size} 家，合并报表口径",
                     companies=[dict(code=r['code'],name=r['name'],industry=sector['name'],issuer=r['name'],reason=r['reason'])
                                for r in admissible],version=scope['version']+1)
        sector.update(periods=periods,metrics={})
    size=len(admissible)
    issues=['SAMPLE_LIMIT'] if any(r['status']=='未取数' for r in sector['candidates']) else []
    if not size:
        raise ValueError('SAMPLE_LIMIT' if issues else 'NO_MATCH')
    refs=[]
    for field in sorted(set(fields)&prior.keys()):
        for row in admissible:
            for rid in row.get('cells',{}).get(field,{}).values():
                attach(state,node,rid)
        refs.extend(attach(state,node,rid) for rid in prior[field]['refs'].values())
        if prior[field]['matched']<size and 'INCOMPLETE_SAMPLE' not in issues:
            issues.append('INCOMPLETE_SAMPLE')
    if not fresh:
        return refs,issues
    def collect(job):
        row,api=job
        metrics=apis[api]
        params=dict(ts_code=row['code'],report_type='1',start_date=str(years[0])+'0101',end_date=book.study['asOf'].replace('-',''))
        columns=sorted(set(metrics)|{'revenue','n_income_attr_p'}) if api=='income' and '银行' not in sector['name'] else metrics
        q=(api,params,META+','+','.join(columns),metrics)
        return row,api,book.execute(q,node,annual_periods=periods)
    jobs=[(r,a) for a in apis for r in admissible]
    with ThreadPoolExecutor(max_workers=4) as pool:
        for row,api,(proofs,errors) in pool.map(collect,jobs):
            current={p['field']:p for p in proofs if p['period']==periods[1]}
            for p in proofs:
                if reader and p['period']==periods[0] and p['field'] in current:
                    replacement=adjusted(reader,current[p['field']],p)
                    if replacement:
                        p=replacement
                        row.setdefault('restated',[]).append(p['field'])
                p['sampleInput']=True
                row.setdefault('cells',{}).setdefault(p['field'],{})[p['period']]=remember(state,node,p)
            if errors:
                row.setdefault('errors',{})[api]=[REASONS.get(e,e) for e in errors]
    revised=[r['name'] for r in admissible if r.get('restated')]
    if revised:
        summary=state['resolution']['sample'].split('。已按')[0]
        state['resolution']['sample']=summary+'。已按本期年报调整比较列的公司包括'+'、'.join(revised)
    for api,metrics in apis.items():
        for field in metrics:
            pairs={}
            inputs={}
            for row in admissible:
                cells=row.get('cells',{}).get(field,{})
                if all(d in cells for d in periods):
                    pairs[row['code']]=tuple(Decimal(state['proofs'][cells[d]]['value']) for d in periods)
                    inputs.update({row['name']+' '+d[:4]:cells[d] for d in periods})
            if len(pairs)!=size and 'INCOMPLETE_SAMPLE' not in issues:
                issues.append('INCOMPLETE_SAMPLE')
            label=METRICS[api][field]
            record=sector['metrics'][field]=dict(label=label,matched=len(pairs),refs={})
            if not pairs:
                continue
            lead,values=stats(pairs)
            leader=next(r['name'] for r in admissible if r['code']==lead)
            record.update(leader=leader)
            for key,value in values.items():
                title,unit,formula=MEASURES[key]
                if key in ('excluding','share','leadDelta'):
                    title+='（'+leader+'）'
                proof=dict(api='formula',company=sector['name']+'已核样本',period='–'.join(periods),field=field,
                           label=label+title,unit=unit,value=str(value),inputs=inputs,formula=formula,stat=key)
                rid=remember(state,node,proof)
                record['refs'][key]=rid
                refs.append(rid)
    return refs,issues
