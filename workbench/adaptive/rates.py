"""Resolve interest-rate instruments without changing the original question or its grant."""
import re
from unicodedata import normalize

SPECIFIC=re.compile('贷款|存款|房贷|拆借|回购利率|政策利率|LPR|SHIBOR|DR007|联邦基金',re.I)
FOREIGN=re.compile('美国|美债|美联储|欧洲|德国|日本|英国|海外|境外|美联邦')
TENORS={'一':1,'二':2,'三':3,'五':5,'七':7,'十':10,'三十':30}
DURATION=r'(?:[一二三四五六七八九十半两\d]+)?个?(?:季度|月|周|天|年)'


def maturities(text):
    values=[]
    for group in re.findall(r'(?<![\d.])((?:\d{1,2}[、和与及,])*\d{1,2}|三十|[一二三五七十])年期',text):
        for name in re.split('[、和与及,]',group):
            n=int(name) if name.isdigit() else TENORS[name]
            if n not in values and n>0:
                values.append(n)
    return values


def parse(text):
    interest=re.search(r'(?<![毛净盈获红])利率|国债|美债|LPR|SHIBOR|DR007',text,re.I)
    if not interest or '转债' in text or '票面利率' in text:
        return {}
    foreign=FOREIGN.search(text) and not re.search(r'(?:中国|国内|我国)(?:\d+年期)?国债',text)
    sovereign='国债' in text and not foreign
    terms=maturities(text) if sovereign else []
    horizon=re.search(r'(?:未来|接下来|今后|随后|往后|之后|下)的?'+DURATION,text)
    forecast=bool(horizon or re.search('预测|展望|后续|接下来|大概率|未来|之后会',text))
    specific=SPECIFIC.search(text)
    return dict(terms=terms,market='中国国债' if sovereign else '境外利率' if foreign else specific[0] if specific else '',
                horizon=horizon[0] if horizon else '',forecast=forecast)


def choice(rate):
    if not rate['market'] or rate['market']=='中国国债' and not rate['terms']:
        suffix='，展望未来一个月' if rate['forecast'] and not rate['horizon'] else ''
        options=[dict(code='curve',label='中国国债，比较1年期和10年期'+suffix),
                 dict(code='ten',label='中国10年期国债'+suffix)]
        if not rate['market']:
            options.append(dict(code='loan',label='贷款市场报价利率（LPR）'+suffix))
        return dict(type='instrument',name='利率品种',prompt='你想看哪种利率？请选择或补充市场、品种和期限。',options=options)
    if rate['forecast'] and not rate['horizon']:
        return dict(type='horizon',name='展望期',prompt='你想看多长时间之后的变化？',
                    options=[dict(code='month',label='未来一个月'),dict(code='quarter',label='未来三个月'),
                             dict(code='past',label='只看已发生的变化')])


def clarify(resolution,question,params):
    value=next((c['label'] for c in question['options'] if c['code']==params.get('code')),None)
    if params.get('code')=='other' and isinstance(params.get('detail'),str):
        value=normalize('NFKC',params['detail']).strip()
        if not 2<=len(value)<=80 or '\n' in value:
            raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
    if not value:
        raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
    old=resolution['rate']
    if question['type']=='instrument':
        rate=parse(value.replace(' ',''))
        if not rate or not rate['market'] or rate['market']=='中国国债' and not rate['terms']:
            raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
        rate.update(forecast=old['forecast'] or rate['forecast'],horizon=old['horizon'] or rate['horizon'])
        resolution['rate']=rate
        if followup:=choice(rate):
            resolution['choices'].append(followup)
    else:
        if params.get('code')=='other' and not re.fullmatch(r'(?:未来|下|接下来)?'+DURATION,value):
            raise ValueError('UNSUPPORTED_RESEARCH_SCOPE')
        old.update(horizon=value,forecast=params.get('code')!='past')
    resolution.setdefault('clarifications',[]).append(value)
    resolution['version']+=1
