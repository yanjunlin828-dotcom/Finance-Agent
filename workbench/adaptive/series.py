"""Market and macro series share the same proof ledger as company reports."""
from datetime import date
from decimal import Decimal
import json
import re
from .actions import remember
from .market import INDEX

SERIES={
    'sge_daily':('GOLD','上金所 Au99.99',{'close':('收盘价','元/克')}),
    'cn_pmi':('MACRO','中国制造业',{'pmi010000':('制造业采购经理指数','点'),'pmi010500':('新订单指数','点')}),
    'cn_cpi':('MACRO','全国居民消费价格',{'nt_yoy':('全国居民消费价格同比','%')}),
    'yc_cb':('BOND','中债国债到期收益率',{'yield':('到期收益率','%')}),
}


def observations(rows,period_key,cutoff,historical):
    """Select each publication as known at cutoff. Observation month is not a release date."""
    chosen={}
    for pos,row in enumerate(rows):
        period=row.get(period_key)
        released=(row.get('published_on') or '').replace('-','')
        if not period or released>cutoff or (historical and period_key=='month' and not released):
            continue
        if period not in chosen or released>chosen[period][0]:
            chosen[period]=(released,pos,row)
    return sorted(chosen.items())


def capabilities(study,resolution):
    """Each request has its own permitted subject and window, independent of the root label."""
    from .scope import MACRO
    from .rates import FOREIGN
    if study['sourceMode']!='public':
        return {}
    sources=study['discovery']['publicSources']
    timing=study['time']
    if not timing.get('start'):
        return {}
    q=study['question']
    rate=resolution.get('rate',{})
    days=dict(start=timing['start'],end=timing['end'])
    result={}
    if rate.get('terms') and ('tushare' in sources or 'chinabond' in sources):
        result['yc_cb']=dict(**days,terms=rate['terms'])
    if 'tushare' in sources and (study['kind']=='GOLD' or re.search('金价|黄金价格|Au99',q,re.I)):
        result['sge_daily']=days
    foreign_only=(rate.get('market')=='境外利率' or FOREIGN.search(q)) and not re.search('中国|我国|国内|全国',q)
    if not foreign_only and (MACRO.search(q) or rate.get('market')) and (
            'tushare' in sources or 'nbs' in sources and study['historical']):
        for api in ('cn_cpi','cn_pmi'):
            result[api]=dict(start=timing.get('macroStart',days['start'])[:7],end=days['end'][:7])
    return result


def window(action,bounds,monthly):
    low,high=(bounds[k].replace('-','') for k in ('start','end'))
    result=[]
    for key,default in [('start',low),('end',high)]:
        explicit=str(action.get(key,action.get(key+('_m' if monthly else '_date'),default))).replace('-','')
        if not explicit.isdigit() or len(explicit)!=(6 if monthly else 8):
            raise ValueError('BAD_QUERY')
        date.fromisoformat(explicit+'01' if monthly else explicit)
        result.append(explicit)
    if not low<=result[0]<=result[1]<=high:
        raise ValueError('WRONG_SCOPE')
    return result


def ministry_curve(reader,node,params):
    term=params['curve_term']
    field={1:'oneYear',2:'twoYear',3:'threeYear',5:'fiveYear',7:'sevenYear',10:'tenYear',30:'thirtyYear'}.get(term)
    if not field:
        raise ValueError('UNSUPPORTED')
    time={k:date.fromisoformat(params[k+'_date']).isoformat() for k in ('start','end')}
    if (date.fromisoformat(time['end'])-date.fromisoformat(time['start'])).days>=365:
        raise ValueError('LIMIT')
    url=('https://yield.chinabond.com.cn/cbweb-czb-web/czb/historyQuery?startDate='+time['start']
         +'&endDate='+time['end']+'&gjqx='+str(term)+'&locale=cn_ZH&qxmc=1')
    blob,info=reader.get('chinabond',node,url)
    if info['source']!=url:
        raise ValueError('UNVERIFIED')
    rows=[dict(trade_date=r['workTime'].replace('-',''),ts_code='1001.CB',curve_type='0',curve_term=term,
               **{'yield':float(r[field]) if r.get(field) else None}) for r in json.loads(blob)['heList']]
    return dict(info,status='OK' if rows else 'EMPTY',rows=rows,field=field)


def collect(book,node,action,reader):
    study=book.study
    question=study['question']
    api=action.get('api')
    if api not in SERIES:
        raise ValueError('UNSUPPORTED')
    kind,name,metrics=SERIES[api]
    if study['sourceMode']!='public':
        raise ValueError('LOCAL')
    bounds=capabilities(study,book.state['resolution']).get(api)
    if not bounds:
        raise ValueError('WRONG_SCOPE')
    low,high=window(action,bounds,kind=='MACRO')
    period='month' if kind=='MACRO' else 'trade_date'
    keys=[period]
    issues=[]
    if period=='month':
        low,high=low[:6],high[:6]
        params=dict(start_m=low,end_m=high)
    else:
        params=dict(start_date=low,end_date=high)
        keys.append('ts_code')
        if kind=='GOLD':
            params['ts_code']='Au99.99'
        else:
            terms=bounds['terms']
            term=action.get('term',action.get('curve_term',terms[0] if len(terms)==1 else None))
            if (not str(term).isdigit() or int(term) not in terms or str(action.get('curve_type',0))!='0'
                    or str(action.get('curve_term',term))!=str(term)):
                raise ValueError('WRONG_SCOPE')
            years=int(term)
            keys+=['curve_type','curve_term']
            name+=f'（{years} 年期）'
            params.update(ts_code='1001.CB',curve_type='0',curve_term=years)
    if high<low or action.get('ts_code',params.get('ts_code'))!=params.get('ts_code'):
        raise ValueError('WRONG_SCOPE')
    fields=','.join(keys+list(metrics))
    sources=study['discovery']['publicSources']
    data=book.read(api,params,fields,node) if 'tushare' in sources else dict(status='DENIED',rows=[])
    if api=='yc_cb' and 'chinabond' in sources and data['status'] in ('DENIED','EMPTY','NO_KEY','NETWORK','TIMEOUT','RATE_LIMIT'):
        data=ministry_curve(reader,node,params)
        name=f'财政部中国国债收益率曲线（{years} 年期）'
    international=kind=='GOLD' and re.search('国际|汇率|海外|美元|伦敦|盎司|境外|外盘',question)
    published_history=(period=='month' and study['historical'] and 'nbs' in study['discovery']['publicSources'])
    if data['status']!='OK' and not international and not published_history:
        return [],issues+[data['status']]
    cutoff=study['asOf'].replace('-','')
    rows=[row for row in data['rows'] if low<=str(row.get(period,''))<=high
          and ('ts_code' not in params or row.get('ts_code')==params['ts_code'])
          and (api!='yc_cb' or str(row.get('curve_type'))=='0' and row.get('curve_term')==years)]
    entries=observations(rows,period,cutoff,study['historical'])
    # Only shorten the optional macro backdrop for a short rate question.
    # Keep the full permitted interval available for an explicit follow-up.
    timing=study['time']
    recent=(2 if published_history and timing.get('macroStart') and timing.get('implicit')
            and not {'start','end','start_m','end_m'}.intersection(action)
            and (date.fromisoformat(timing['end'])-date.fromisoformat(timing['start'])).days<=32
            and not re.search('长期|逐月|连续|半年|季度|全年|各月|历史区间',question) else None)
    if recent and entries:
        entries=entries[-recent:]
    if published_history and not entries:
        from .releases import available
        releases,issues=available(reader,node,api,low,high,cutoff,recent=recent)
        if not releases:
            return [],issues
    else:
        releases=[]
    if not entries and not international and not releases:
        return [],issues+['NO_VINTAGE' if period=='month' else 'EMPTY']
    refs=[]
    domestic=[]
    for field,(label,unit) in metrics.items():
        usable=[dict(p,company=name,unit=unit,label=label,version=INDEX) for p in releases if p['field']==field]
        for when,(released,pos,row) in entries:
            if not low<=when<=high or not isinstance(row.get(field),(int,float)):
                continue

            usable.append(dict(api=api,company=name,field=field,period=when,unit=unit,label=label,row=pos,
                     value=str(row[field]),params=params,rowKey={k:row.get(k) for k in keys},
                     versionDate=released or (when if period=='trade_date' else ''),version=INDEX,
                     obtained=data['obtained'],sha256=data['sha256']))
            if data.get('source'):
                usable[-1].update(api='chinabond',field=data['field'],url=data['source'],
                    publisher='中债信息网 · 财政部专栏',params={'期限':str(years)+'年'},
                    rowKey={'workTime':when,'column':data['field']})
        if not usable:
            issues.append('INCOMPLETE_RELEASE' if releases else data['status'] if data['status']!='OK' else 'EMPTY')
            continue
        if international:
            domestic=usable
        if period=='trade_date' and len(usable)>2:
            usable=[usable[0],usable[-1]]
        ids=[remember(book.state,node,p) for p in usable]
        refs+=ids
        if len(ids)>1:
            first,last=usable[0],usable[-1]
            a,b=Decimal(first['value']),Decimal(last['value'])
            base=dict(api='formula',company=name,field=field,period=first['period']+'–'+last['period'],
                      inputs=dict(before=ids[0],after=ids[-1]))
            refs.append(remember(book.state,node,dict(base,formula='after - before',value=str(b-a),
                       unit='个百分点' if unit=='%' else unit,label=label+'变化')))
            if kind=='GOLD' and a>0:
                refs.append(remember(book.state,node,dict(base,formula='(after - before) / before * 100',
                                   unit='%',value=str((b-a)/a*100),label='区间价格涨跌幅')))
    if international:
        from .gold import compare
        extra,gaps=compare(book,node,domestic,low,high)
        refs.extend(extra)
        issues.extend(gaps)
    return refs,list(dict.fromkeys(issues))


def scenario(state,node,question):
    """For explicit hypotheticals, bind every input to a verbatim substring of the question."""
    def number(pattern,label,unit):
        match=re.search(pattern,question)
        if not match:
            return None
        return remember(state,node,dict(api='assumption',company='用户给定情景',field=label,label=label,
                        period='题设',unit=unit,value=match[1],excerpt=match[0]))
    def compute(label,value,unit,formula,**refs):
        return remember(state,node,dict(api='formula',company='用户给定情景',field=label,label=label,
                         period='题设',unit=unit,value=str(value),formula=formula,inputs=refs))
    def val(ref):
        return Decimal(state['proofs'][ref]['value'])
    amount=r'\s*([0-9]+(?:\.[0-9]+)?)(?![\d.万亿千百%])'
    refs,issues=[],[]
    if re.search('黄金|金价',question):
        gold=number(r'(?:美元金价|黄金美元价|国际金价)(?:回报|涨跌幅|上涨|涨|变动)?\s*([+-]?\d+(?:\.\d+)?)\s*[%％]','美元金价变动','%')
        fx=number(r'(?:美元兑人民币|USD/CNY)(?:汇率)?(?:涨跌幅|变动)?\s*([+-]?\d+(?:\.\d+)?)\s*[%％]','人民币每美元变动','%')
        refs.extend(r for r in (gold,fx) if r)
        if gold and fx:
            value=val(gold)+val(fx)+val(gold)*val(fx)/100
            refs.append(compute('人民币计价回报',value,'%','(1 + 金价 / 100) × (1 + 汇率 / 100) × 100 − 100',金价=gold,汇率=fx))
        else:
            issues.append('NO_FX')
    if re.search('全价|股价|收息|价格|持有回报',question) and not re.search('黄金|金价',question):
        first=number(r'(?:全价|股价|价格)(?:从|由)?'+amount,'期初价格','元')
        last=number(r'(?:→|降至|跌至|升至|涨至|变为|期末全价)'+amount,'期末价格','元')
        payout=number(r'(?:收息|票息收入|现金分红|每股分红)'+amount,'期间现金收入','元')
        refs.extend(r for r in (first,last,payout) if r)
        if first and last and val(first)>0:
            gain=val(last)-val(first)
            refs.append(compute('价格回报',gain/val(first)*100,'%','(期末 − 期初) / 期初 × 100',期初=first,期末=last))
            if payout and not re.search('总回报指数|已含分红|含息再投资|(?<!未)复权价',question):
                refs.append(compute('持有回报',(gain+val(payout))/val(first)*100,'%',
                                   '(期末 − 期初 + 收入) / 期初 × 100',期初=first,期末=last,收入=payout))
            elif not payout:
                issues.append('NO_CASHFLOWS')
        else:
            issues.append('NO_CASHFLOWS')
    if re.search('到期|受限|偿付|偿债|还债',question):
        total=number(r'(?:账面现金|货币资金|现金)'+amount,'账面现金','元')
        locked=number(r'受限(?:资金|现金)?'+amount,'受限资金','元')
        due=number(r'到期(?:债务|本金)?'+amount,'到期债务','元')
        refs.extend(r for r in (total,locked,due) if r)
        if total and locked and due and val(locked)<=val(total):
            refs.append(compute('静态资金缺口',max(0,val(due)-val(total)+val(locked)),'元',
                         'max(0, 到期 − 现金 + 受限)',到期=due,现金=total,受限=locked))
        else:
            issues.append('NO_SETTLEMENT')
    return refs,issues or ([] if refs else ['BAD_QUERY'])
