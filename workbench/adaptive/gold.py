"""Compare daily closes on shared dates without implying simultaneous spot prices."""
from decimal import Decimal
from .actions import remember
from .market import INDEX, REASONS

REASONS.update(FX_WINDOW='境外与国内报价的起止日期不同，跨市场比较仅采用共同日期',
               FX_DATES='共同日期不足两个，不能比较整段回报')
GRAMS=Decimal('31.1034768')


def compare(book,node,domestic,low,high):
    facts=book.state['proofs']
    refs,issues=[],[]
    def put(proof):
        rid=remember(book.state,node,proof)
        refs.append(rid)
        return rid
    def val(rid):
        return Decimal(facts[rid]['value'])
    def formula(company,day,field,label,unit,value,formula,**inputs):
        return put(dict(api='formula',company=company,period=day,field=field,label=label,unit=unit,
                        value=str(value),formula=formula,inputs=inputs,fxComparison=True,version=INDEX,
                        basis='共同交易日的日线收盘，非同一时刻'))
    def quotes(code):
        query=dict(ts_code=code,start_date=low,end_date=high)
        data=book.read('fx_daily',query,'ts_code,trade_date,bid_close,ask_close',node)
        if data['status']!='OK':
            issues.append(data['status'])
            return {}
        result={}
        for pos,row in enumerate(data['rows']):
            day=row.get('trade_date')
            if row.get('ts_code')!=code or not day or not low<=day<=high:
                continue
            bid,ask=row.get('bid_close'),row.get('ask_close')
            if not (isinstance(bid,(int,float)) and isinstance(ask,(int,float)) and 0<bid<=ask):
                continue
            if day in result and result[day][1]!=row:
                issues.append('CONFLICT')
                return {}
            result[day]=pos,row,data,query
        return result
    def mid(source,day,label,field,unit):
        pos,row,d,query=source[day]
        ids={}
        for key,name in [('bid_close','买入收盘价'),('ask_close','卖出收盘价')]:
            ids[name]=put(dict(api='fx_daily',company=label,field=key,period=day,unit=unit,
                    value=str(row[key]),label=name,row=pos,rowKey=dict(ts_code=row['ts_code'],trade_date=day),
                    params=query,versionDate=day,obtained=d['obtained'],sha256=d['sha256'],version=INDEX,sampleInput=True))
        return formula(label,day,field,'买卖收盘中点',unit,sum(map(val,ids.values()))/2,'(买入收盘价 + 卖出收盘价) / 2',**ids)
    def change(title,field,first,last):
        if val(first)>0:
            period=facts[first]['period']+'–'+facts[last]['period']
            formula(title,period,field,title+'涨跌幅','%',(val(last)/val(first)-1)*100,
                    '(期末 / 期初 − 1) × 100',期初=first,期末=last)
    gold=quotes('XAUUSD.FXCM')
    fx=quotes('USDCNH.FXCM') if gold else {}
    domestic_by_date={p['period']:p for p in domestic}
    days=set(gold)
    if fx:
        days.intersection_update(fx)
    if domestic and len(days.intersection(domestic_by_date))>=2:
        days.intersection_update(domestic_by_date)
    if not gold or not fx:
        issues.append('NO_FX')
    if len(days)<2:
        return refs,issues or ['FX_DATES']
    endpoints=[min(days),max(days)]
    use_local=all(d in domestic_by_date for d in endpoints)
    if domestic and not use_local:
        issues.append('FX_DATES')
    elif domestic and endpoints!=[domestic[0]['period'],domestic[-1]['period']]:
        issues.append('FX_WINDOW')
    overseas,converted,rates,local=[],[],[],[]
    for day in endpoints:
        price=mid(gold,day,'FXCM 美元黄金','gold_mid','美元/金衡盎司')
        overseas.append(price)
        if fx:
            rate=mid(fx,day,'FXCM 美元兑离岸人民币','cnh_mid','离岸人民币/美元')
            rates.append(rate)
            converted.append(formula('境外黄金',day,'cnh_gold','离岸人民币折算价','离岸人民币/克',
                 val(price)*val(rate)/GRAMS,'美元金价 × 离岸汇率 / 31.1034768（金衡盎司换克）',美元金价=price,离岸汇率=rate))
        if use_local:
            local.append(put(domestic_by_date[day]))
    change('美元金价','usd_change',*overseas)
    if rates:
        change('美元兑离岸人民币','fx_change',*rates)
        change('按离岸人民币折算的境外金价','converted_change',*converted)
    if local:
        change('同日期上金所黄金','domestic_change',*local)
    return refs,list(dict.fromkeys(issues))
