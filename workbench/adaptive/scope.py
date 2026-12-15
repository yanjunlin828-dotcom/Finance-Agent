"""Separate the user's immutable mandate from discoveries made within it."""
from datetime import date, timedelta
from calendar import monthrange
import os
import re
from unicodedata import normalize

from finresearch.contracts.study import study_scope
from . import rates

ISSUER = re.compile(r'(?<!\d)\d{6}(?:\.[A-Z]{2})?(?!\d)|股票|股价|个股|股息|股东|财报|年报|营收|利润|盈利|现金流|归母|上市公司|收盘价|主营|分产品|分红|毛利率|净利率|股份|可比企业|市盈率|市净率|复权|股本|季报|中报|收入构成|营业收入|季度收入|年度收入|业绩|主要产品|竞争对手')
MACRO = re.compile(r'宏观|PMI|CPI|GDP|通胀|物价|社融|制造业需求|采购经理',re.I)
COMPANY_GROUP = re.compile(r'(?:这|那|上述|以上)?(?:[一二两三四五六七八九十几多\d]+家(?:上市)?|些)(?:公司|企业)')


def needs_directory(study,registered):
    if study['sourceMode']!='public' or convertible(study):
        return False
    text=study['question']
    return (study['kind']=='DISCOVERY' or bool(ISSUER.search(text)) or
            bool(COMPANY_GROUP.search(text) and re.search('、|以及|和|与|跟|比较|对比',text)) or
            any(r['name'] in text for r in registered))


QUARTERS=('0331','0630','0930','1231')
COUNTS=dict(zip('一二三四五六七八九十',range(1,11)),两=2)


def count(text):
    return int(text) if text.isdigit() else COUNTS[text]


def shift_months(day,offset):
    year,m=divmod(day.year*12+day.month-1+offset,12)
    return date(year,m+1,min(day.day,monthrange(year,m+1)[1]))


def reporting_window(text,years,cutoff):
    """Keep single-quarter and year-to-date statements distinct, including Q4."""
    if re.search(r'前三季度|前[9九]个月|三季报|第三季度累计',text):
        q,basis=3,'累计'
    elif re.search(r'上半年|半年报|半年度|中报|前[6六]个月|前两季度|第二季度累计|H1',text,re.I):
        q,basis=2,'累计'
    elif m:=re.search(r'(?:第?([一二三四1234])季度|([一二三四1234])季报|Q([1-4]))',text,re.I):
        q,basis=count(next(v for v in m.groups() if v)),'单季'
    else:
        return None
    if not years:
        years.add(cutoff.year-int(cutoff.strftime('%m%d')<QUARTERS[q-1]))
    periods={str(y)+QUARTERS[q-1] for y in years}
    comparables={str(y-1)+QUARTERS[q-1] for y in years}
    if basis=='单季' and re.search('环比|上一?季',text):
        comparables.update(str(y-int(q==1))+QUARTERS[q-2] for y in years)
    return dict(basis=basis,periods=sorted(periods),comparables=sorted(comparables-periods))


def offer():
    return dict(version=3, createdOn=date.today().isoformat(), market='CN',
                publicSources=['tushare','cninfo','issuer_sites','nbs','chinabond']+(['tavily'] if os.getenv('TAVILY_API_KEY') else []),
                rule='NAMED_ISSUERS_OR_REQUESTED_SW_SECTOR', maximumRequests=32, maximumRows=6000)


def mandate(body):
    text = normalize('NFKC', body['question']).strip()
    created = date.fromisoformat(body['discovery']['createdOn'])
    dates_text = re.sub(r'\s+', '', text)
    match = re.search(r'(?:截至|截止到?|站在|以|按|(?:现在|今天|当前)(?:是|为))(20\d\d)[年./-](\d{1,2})[月./-](\d{1,2})日?', dates_text)
    cutoff = min(created, date(*map(int, match.groups()))) if match else created
    remaining = dates_text.replace(match[0], '') if match else dates_text
    years = set(map(int, re.findall(r'(?<!\d)(20\d\d)(?!\d)', remaining)))
    year_text=re.sub(r'(20\d\d)[./-]\d{1,2}[./-]\d{1,2}',r'\1年',remaining)
    for start, end in re.findall(r'(?<!\d)(?:20)?(\d\d)\s*年?\s*[-—–~至到]\s*(?:20)?(\d\d)年?(?!\d)', year_text):
        if int(end) >= int(start):
            years.update(range(2000 + int(start), 2001 + int(end)))
    years.update(2000+int(y) for y in re.findall(r'(?<!\d)(\d\d)年(?!期|限)', remaining))
    for name, offset in [('去年', 1), ('上年', 1), ('前年', 2), ('今年', 0)]:
        if name in remaining and (name != '上年' or not years):
            years.add(cutoff.year - offset)
    rate=rates.parse(remaining)
    if re.search('转债|债券|债市',text) or rate:
        kind='BOND'
    elif re.search('黄金|金价|Au99',text,re.I):
        kind='GOLD'
    elif re.search('行业|银行股|板块|产业链|企业整体|企业(?:这|近|过去|最近|表现|情况)|设备企业',text):
        kind='INDUSTRY'
    elif ISSUER.search(text) or re.search('公司|同行|公告|.{2,12}的产品|做什么的|经营(?:表现|情况|增长|质量)',text):
        kind='DISCOVERY'
    elif re.search('对比.{2,8}[和与].{2,8}$',text) and not re.search('指南|条款|文件|版本|政策|渠道|网页|网站|表格',text):
        kind='DISCOVERY'
    elif MACRO.search(text):
        kind='MACRO'
    else:
        kind='GENERAL'
    prices = bool(re.search('股价|行情|收盘|涨跌|走势|回报|涨幅|涨了|跌了|复权|分红|送转|市盈率|市净率|估值|跑赢|持有收益', text))
    implicit = not years
    recent=re.search(r'(?:最近|过去|近|这)([一二两三四五六七八九十]|\d{1,3})个?(月|周|天|日|年)',remaining)
    statements=bool(re.search('盈利|利润|收入|营收|财报|现金流|负债|资产|应收|存货',text))
    if kind=='GOLD' and re.search('股份|公司|股票|股价|公告|年报|盈利|营收|利润|业绩|现金流',text):
        kind='DISCOVERY'
    window=reporting_window(remaining,years,cutoff) if kind in ('DISCOVERY','INDUSTRY') else None
    if implicit and not window and recent and recent[2]=='年' and kind in ('DISCOVERY','INDUSTRY') and (not prices or statements):
        years.update(range(cutoff.year-min(10,count(recent[1])),cutoff.year))
    if not years and kind in ('DISCOVERY', 'INDUSTRY') and (not prices or statements):
        years.add(cutoff.year - 1)
    if kind=='INDUSTRY' and len(years)==1:
        years.add(min(years)-1)
    time = dict(fiscalYears=sorted(years), referenceDate=cutoff.isoformat(),implicit=implicit)
    if window:
        time['statements']=window
    if prices or kind not in ('DISCOVERY', 'INDUSTRY') or MACRO.search(text) or rate:
        if years and not implicit:
            start, end = date(min(years), 1, 1), min(cutoff, date(max(years), 12, 31))
        else:
            start, end = cutoff - timedelta(days=30), cutoff
        dates = [date(*map(int, d)) for d in re.findall(r'(20\d\d)[年./-](\d{1,2})[月./-](\d{1,2})', remaining)]
        if dates:
            short=re.search(r'日?(?:至|到|[-—–~])(?:(\d{1,2})月)?(\d{1,2})日',remaining)
            if len(dates)==1 and short:
                dates.append(date(dates[0].year,int(short[1] or dates[0].month),int(short[2])))
            start, end = min(dates), min(max(dates), cutoff)
        elif months:=re.findall(r'(20\d\d)年(\d{1,2})月',remaining):
            periods=[(int(y),int(m)) for y,m in months]
            if short:=re.search(r'月(?:至|到|[-—–~])(\d{1,2})月',remaining):
                periods.append((periods[0][0],int(short[1])))
            start=date(*min(periods),1)
            end=min(cutoff,date(*max(periods),monthrange(*max(periods))[1]))
        elif implicit and re.search('这个月|本月',remaining):
            start=cutoff.replace(day=1)
        elif recent and implicit:
            n=count(recent[1])
            unit=recent[2]
            start=(shift_months(cutoff,-n*(12 if unit=='年' else 1)) if unit in ('月','年')
                   else cutoff-timedelta(days=n*(7 if unit=='周' else 1)))
        elif window:
            q=QUARTERS.index(window['periods'][0][4:])
            start=date(min(years),q*3+1 if window['basis']=='单季' else 1,1)
            end=min(cutoff,date.fromisoformat(window['periods'][-1]))
        elif kind=='MACRO' and implicit:
            start=cutoff-timedelta(days=183)
        time.update(start=start.isoformat(), end=end.isoformat())
        if rate:
            # Monthly context for short market windows. Never extend the user's as-of date.
            time['macroStart']=min(start,shift_months(end,-5)).isoformat()
    terms = body['grant']
    result = study_scope(dict(body, asOf=cutoff.isoformat()), kind=kind, subjects=[text],
                         time=time, maximum_calls=terms['maximumCalls'], total_seconds=terms['totalSeconds'])
    if rate:
        result['rate']=rate
    return dict(result, version=3, discovery=body['discovery'], historical=cutoff < created)


def unmatched_companions(text,mentions):
    """Retain explicit comparison partners that have no match in the directory."""
    if not mentions or not re.search(r'、|以及|和|与|跟|对比|比较|VS',text):
        return []
    unknown=[]
    # Longest names take priority over conjunctions within them (e.g. 新和成).
    split=re.compile('|'.join(map(re.escape,sorted(mentions,key=len,reverse=True)))+r'|(?P<sep>、|以及|与|和|跟|VS)')
    for clause in re.split(r'[；;。！？!?]',text):
        clause=re.sub(r'[,，](?=以及|和|与)','',clause)
        separators=[m for m in split.finditer(clause) if m.lastgroup=='sep']
        if not separators:
            continue
        parts=[clause[start:end] for start,end in zip([0]+[m.end() for m in separators],
                                                       [m.start() for m in separators]+[len(clause)])]
        candidates=[]
        for part in parts:
            name=re.sub(r'^(?:请|帮我|比较|对比|分析|一下|未上市的|上市的|看看|\s)+','',part)
            # Bound an issuer before a collective description or time window. A longer
            # unmatched name (e.g. 比亚迪电子) must still block a partial ticker match.
            name=COMPANY_GROUP.split(name,1)[0]
            name=re.split(r'(?:过去|近)[一二两三四五六七八九十几\d]+(?:个)?(?:年|月|季度)',name)[0]
            name=re.split(r'[,，的在（(]|20\d{2}年?|去年|今年|最近|谁|哪家|相比|表现|营收|股价|(?:合并|归母|扣非)?净?利润|现金流|各自|最新|近两|分别|之间|哪个|有什么|有何|业绩',name)[0].strip()
            candidates.append(name)
        if not any(name in mentions for name in candidates):
            continue
        for name in candidates:
            if (name in mentions or re.match('沪深300|上证指数|中证[0-9]|基准|大盘|估值|市净率|送转|复权',name)
                    or not re.fullmatch(r'[\u4e00-\u9fffA-Z0-9·]{2,22}',name)
                    or re.search(r'^(?:收入|经营|产品|财报|财务|行业|同行|盈利|销售|净利|负债|资产|毛利|市值|增长|回款|市盈率|估值|现金|主要|竞争|股东|其他|两家|市场|[0-9]+$)',name)):
                continue
            if name not in unknown:
                unknown.append(name)
    return unknown


def convertible(study):
    return study['kind']=='BOND' and '转债' in study['question']


def discover(study, directory, registered=()):
    """Match all complete mentions, including stock codes. Do not turn a sector into one ticker."""
    text = normalize('NFKC', study['question']).upper()
    if convertible(study):
        # The bond directory, not the A-share symbol list, resolves the named security.
        return dict(version=1,kind='BOND',companies=[],unresolved=[],choices=[],original=study['question'],sample='')
    codes = re.findall(r'(?<![\d.])\d{6}(?:\.(?:SZ|SH|BJ))?(?!\d|\.\d|\s*(?:[元万亿%]|股(?!价|票|份|息)))', text)
    rows = {r['ts_code']: r for r in directory}
    aliases = {r['id']: [r['name'], *r.get('aliases', [])] for r in registered}
    for row in registered:
        rows.setdefault(row['id'], dict(ts_code=row['id'], name=row['name']))
    mentions, found, unresolved, choices = {}, [], [], []
    for code, row in rows.items():
        for name in [row.get('name'), row.get('fullname'), *aliases.get(code, ())]:
            if name and len(name) > 1 and name.upper() in text:
                mentions.setdefault(name.upper(), set()).add(code)
        for symbol in codes:
            if symbol in (code, code.split('.')[0]):
                mentions.setdefault(symbol, set()).add(code)
    unmatched=unmatched_companions(text,mentions)
    for name in sorted(mentions, key=text.index):
        if any(name in item and name not in text.replace(item,'') for item in unmatched):
            continue
        candidates = mentions[name]
        if any(name != longer and name in longer and name not in codes and
               name not in text.replace(longer, '') for longer in mentions):
            continue
        if len(candidates) > 1:
            explicit = [c for c in candidates if c in codes or c.split('.')[0] in codes]
            if not explicit:
                options = [dict(code=c, name=rows[c]['name'], issuer=rows[c].get('fullname') or rows[c]['name'],
                                industry=rows[c].get('industry'),match=name,reason='用户从同名候选中指定')
                           for c in sorted(candidates) if (rows[c].get('list_date') or '') <= study['asOf'].replace('-','')]
                if options:
                    choices.append(dict(name=name, options=options))
            continue
        code, = candidates
        if any(f['code'] == code for f in found):
            continue
        row = rows[code]
        if row.get('list_date') and row['list_date'] > study['asOf'].replace('-', ''):
            unresolved.append(name + ' 在截止日尚未上市')
            continue
        found.append(dict(code=code, name=row['name'], issuer=row.get('fullname') or row['name'],
                          industry=row.get('industry'), match=name, reason='原问点名或代码匹配'))
    unresolved.extend(c for c in codes if c not in mentions)
    unresolved.extend(unmatched)
    kind = study['kind']
    if found:
        kind = 'COMPANY'
    resolution=dict(version=1, kind=kind, companies=found, unresolved=unresolved, choices=choices,
                    original=study['question'], sample='行业待选样' if kind == 'INDUSTRY' else '')
    if rate:=study.get('rate'):
        resolution['rate']=dict(rate)
        if choice:=rates.choice(rate):
            resolution['choices'].append(choice)
    return resolution
