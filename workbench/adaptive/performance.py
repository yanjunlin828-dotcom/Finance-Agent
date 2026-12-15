"""Stock returns: separate quote change, corporate actions and adjusted prices."""
from concurrent.futures import ThreadPoolExecutor
from decimal import Decimal
import re

from .actions import remember
from .market import INDEX, REASONS

COLUMNS={
    'dividend':'ts_code,end_date,div_proc,imp_ann_date,record_date,ex_date,pay_date,div_listdate,cash_div_tax,stk_div,stk_bo_rate,stk_co_rate',
    'adj_factor':'ts_code,trade_date,adj_factor',
    'daily_basic':'ts_code,trade_date,pe_ttm,pb',
    'index_daily':'ts_code,trade_date,close',
}
REASONS.update(SHORT_SPAN='区间不足两个交易日，无法计算涨跌幅',INCOMPLETE_EVENT='分红送转信息不完整，未计算含分红回报',
               OTHER_EVENT='复权因子存在未核对的变化，不能只按已知分红送转计算持有回报',
               DIFFERENT_DATES='没有对齐个股首尾交易日，仅保留日期匹配的资料')


def collect(book,node,action):
    code=action['ts_code']
    if book.study['sourceMode']!='public':
        raise ValueError('LOCAL')
    question=book.study['question']
    request=book.prepare('daily',code,'close')
    params=request[1]
    requested=action.get('include') or []
    if not isinstance(requested,list) or set(requested)-COLUMNS.keys():
        raise ValueError('BAD_QUERY')
    apis=set(requested)
    if re.search('送股|除权|分红|派息|持有|回报|收益率|送转',question):
        apis.add('dividend')
    if 'dividend' in apis or '复权' in question and '未复权' not in question:
        apis.add('adj_factor')
    if re.search('估值|市盈率|市净率|PE|PB',question,re.I):
        apis.add('daily_basic')
    if re.search(r'沪深\s*300|基准|跑赢大盘',question):
        apis.add('index_daily')
    quotes,issues=book.execute(request,node)
    quotes=sorted(quotes,key=lambda p:p['period'])
    if not quotes:
        return [],issues or ['EMPTY']
    opening=remember(book.state,node,quotes[0])
    if len(quotes)<2:
        return [opening],issues+['SHORT_SPAN']
    closing=remember(book.state,node,quotes[-1])
    first,last=quotes[0]['period'],quotes[-1]['period']
    a,b=Decimal(quotes[0]['value']),Decimal(quotes[-1]['value'])
    if a<=0 or b<=0:
        return [opening,closing],issues+['BASE']
    refs=[opening,closing]
    def result(field,label,value,expression,inputs,unit='%'):
        rid=remember(book.state,node,dict(api='formula',company=code,period=first+'–'+last,field=field,label=label,
                     value=str(value),formula=expression,inputs=inputs,unit=unit,version=INDEX,performance=True))
        refs.append(rid)
        return rid
    prices=dict(期初收盘=opening,期末收盘=closing)
    result('quote_return','未复权报价涨跌幅',(b/a-1)*100,'(期末收盘 / 期初收盘 − 1) × 100',prices)
    def read(api):
        query=(dict(ts_code=code) if api=='dividend' else
               dict(params,ts_code='000300.SH' if api=='index_daily' else code))
        return api,query,book.read(api,query,COLUMNS[api],node)
    with ThreadPoolExecutor(max_workers=4) as pool:
        data={k:(q,d) for k,q,d in pool.map(read,sorted(apis))}
    def source(api,pos,row,field,label,unit,day):
        query,d=data[api]
        keys=('ts_code','trade_date') if api!='dividend' else ('ts_code','end_date','imp_ann_date','record_date','ex_date','pay_date','div_listdate')
        rid=remember(book.state,node,dict(api=api,company=query['ts_code'],field=field,label=label,unit=unit,
              period=day,row=pos,rowKey={k:row.get(k) for k in keys},params=query,value=str(row[field]),
              sha256=d['sha256'],version=INDEX,versionDate=row.get('imp_ann_date') or day,obtained=d['obtained'],
              sampleInput=api!='daily_basic'))
        refs.append(rid)
        return rid
    def series(api,field,label,unit):
        query,d=data[api]
        if d['status']!='OK':
            issues.append(d['status'])
            return {}
        result={}
        for pos,row in sorted(enumerate(d['rows']),key=lambda pair:pair[1].get('trade_date') or ''):
            when=row.get('trade_date')
            if (row.get('ts_code')!=query['ts_code'] or not when or not first<=when<=last
                    or not isinstance(row.get(field),(int,float))):
                continue
            if when in result and result[when][0]!=Decimal(str(row[field])):
                issues.append('CONFLICT')
                return {}
            rid=source(api,pos,row,field,label,unit,when) if when in (first,last) else None
            result[when]=Decimal(str(row[field])),rid
        if first not in result or last not in result:
            issues.append('DIFFERENT_DATES' if result else 'EMPTY')
            return {}
        return result
    if 'daily_basic' in data:
        for field,label in [('pe_ttm','滚动市盈率'),('pb','市净率')]:
            series('daily_basic',field,label,'倍')
    if 'index_daily' in data:
        idx=series('index_daily','close','沪深300收盘点位','点')
        if idx and idx[first][0]>0:
            result('benchmark','沪深300价格指数涨跌幅',(idx[last][0]/idx[first][0]-1)*100,
                   '(期末指数 / 期初指数 − 1) × 100',dict(期初指数=idx[first][1],期末指数=idx[last][1]))
    if 'adj_factor' in data:
        factors=series('adj_factor','adj_factor','复权因子','')
        if factors and factors[first][0]>0 and factors[last][0]>0:
            result('adjusted_return','复权价格涨跌幅',(b*factors[last][0]/(a*factors[first][0])-1)*100,
                '(期末收盘 × 期末因子 / (期初收盘 × 期初因子) − 1) × 100',
                dict(prices,期初因子=factors[first][1],期末因子=factors[last][1]))
        if 'dividend' in data:
            div=data['dividend'][1]
            if div['status']!='OK':
                issues.extend([div['status'],'INCOMPLETE_EVENT'])
            elif factors:
                try:
                    shares,cash,inputs=events(div['rows'],code,first,last,factors,source)
                    result('price_return','计入送转的价格回报',(b*shares/a-1)*100,
                           '(期末收盘 × 期末股数 / 期初收盘 − 1) × 100，起始持有一股，按除权日依次送转',
                           dict(prices,**{k:v for k,v in inputs.items() if '送转' in k}))
                    result('holding_return','含现金分红的税前持有回报（不复投）',((b*shares+cash)/a-1)*100,
                           '((期末收盘 × 期末股数 + 累计现金) / 期初收盘 − 1) × 100，起始一股，每次先按原股数计税前现金，再增加送转股',
                           dict(prices,**inputs))
                except ValueError as exc:
                    issues.append(str(exc))
    return refs,list(dict.fromkeys(issues))


def events(rows,code,first,last,factors,source):
    selected={}
    for pos,row in enumerate(rows):
        day=row.get('ex_date')
        if row.get('ts_code')!=code or row.get('div_proc')!='实施' or not day or not first<day<=last:
            continue
        if (not row.get('imp_ann_date') or not row.get('record_date') or
                not row['imp_ann_date']<=row['record_date']<day or row['record_date']<first):
            raise ValueError('INCOMPLETE_EVENT')
        if day in selected and row!=selected[day][1]:
            raise ValueError('CONFLICT')
        selected[day]=pos,row
    days=sorted(factors)
    if any(factors[x][0]!=factors[y][0] and y not in selected for x,y in zip(days,days[1:])):
        raise ValueError('OTHER_EVENT')
    shares,cash,inputs=Decimal(1),Decimal(0),{}
    for day,(pos,row) in sorted(selected.items()):
        if day not in factors or not (row.get('cash_div_tax') or row.get('stk_div')):
            raise ValueError('INCOMPLETE_EVENT')
        dividend,bonus=row.get('cash_div_tax'),row.get('stk_div')
        if not all(isinstance(v,(int,float)) and v>=0 for v in (dividend,bonus)):
            raise ValueError('INCOMPLETE_EVENT')
        if ((dividend and not day<=(row.get('pay_date') or '')<=last)
                or (bonus and not day<=(row.get('div_listdate') or '')<=last)):
            raise ValueError('INCOMPLETE_EVENT')
        for field,label,unit in [('cash_div_tax','每股税前现金','元'),('stk_div','每股送转','股')]:
            inputs[day+' '+label]=source('dividend',pos,row,field,label,unit,day)
        cash+=shares*Decimal(str(dividend))
        shares*=1+Decimal(str(bonus))
    return shares,cash,inputs
