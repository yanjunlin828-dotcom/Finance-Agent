"""Read explicit product columns in annual reports with separate industry and region groups."""
import re
from decimal import Decimal


_UNIT=re.compile(r'单位\s*[:：]\s*(万元|元)(?:\s*币种\s*[:：]\s*人民币)?')
_AMOUNT=r'([+-]?[\d,]+\.\d{2})'
_SHARE=r'[+-]?\d+(?:\.\d+)?%'
_SALES=re.compile(r'(\S+)\s+'+_AMOUNT+r'\s+'+_SHARE+r'\s+'+_AMOUNT+r'\s+'+_SHARE+r'(?:\s+'+_SHARE+r')?')
_COST=re.compile(r'(\S+)\s+'+_AMOUNT+r'\s+'+_AMOUNT+r'(?:\s+'+_SHARE+r'){4}')


def group_windows(pages,year):
    """Retain unit, headings and product rows. The unit can be on the preceding page."""
    for page,raw in pages.items():
        lines=raw.splitlines()
        for i,line in enumerate(lines):
            if line.strip()!='分产品':
                continue
            end=next((j for j in range(i+1,len(lines)) if lines[j].strip() in ('分地区','分销售模式')),None)
            if end is None:
                continue
            prior=pages.get(page-1,'').splitlines()
            before=([(page-1,j,l) for j,l in enumerate(prior)]+[(page,j,l) for j,l in enumerate(lines[:i])])[-28:]
            start=next((j for j in reversed(range(len(before))) if _UNIT.fullmatch(before[j][2].strip())),None)
            if start is None:
                continue
            heading=before[start:]
            header='\n'.join(l for _,_,l in heading)
            if re.search(r'口径调整|不可比|分类发生变化|分产品\s*\n',header):
                continue
            if re.search(rf'{year}\s*年\s+{year-1}\s*年\s+(?:同比增减\s+)?金额\s+占营业收入比重\s+金额\s+占营业收入比重',header):
                kind='分产品收入对照表'
            elif re.search(r'(?m)^营业收入\s+营业成本\s+毛利率(?:[ \t]+营业收入比上)?[ \t]*$',header):
                kind='分产品成本表'
            else:
                continue
            spans={}
            for n,j,l in heading:
                if l.strip()=='分行业':
                    break
                spans.setdefault(n,[j+1,j+1])[1]=j+1
            for n,(first,last) in spans.items():
                yield n,first,last,kind
            yield page,i+1,end,kind


def columns(parts,year,kind,standard):
    """Keep the same source offsets for all parsed columns, including multi-line headers."""
    text='\n'.join(parts)
    if kind=='分产品收入表':
        cells=standard(parts,year)
        if not cells:
            return
        unit,table=cells
        adjacent=re.search(r'分产品\s+营业收入\s+营业成本\s+毛利率|分产品\s+营业收入\s+营业成本\s+\(%\)',text)
        for (label,period),(i,offset,amount) in table.items():
            yield label,period,'bz_sales',unit,i,offset,amount
            if adjacent and period==year:
                pos=offset+len(amount)
                match=re.match(r'[ \t]+'+_AMOUNT+r'(?=\s|$)',parts[i][pos:])
                if match:
                    yield label,period,'bz_cost',unit,i,pos+match.start(1),match[1]
        return
    units=[m[1] for line in text.splitlines() if (m:=_UNIT.fullmatch(line.strip()))]
    if len(units)!=1 or text.splitlines().count('分产品')!=1:
        return
    sales=kind=='分产品收入对照表'
    pattern=_SALES if sales else _COST
    for i,part in enumerate(parts):
        if not part.startswith('分产品\n'):
            continue
        for m in re.finditer(r'[^\n]+',part):
            row=pattern.fullmatch(m[0])
            if not row:
                continue
            if sales:
                yield row[1],year,'bz_sales',units[0],i,m.start()+row.start(2),row[2]
                yield row[1],year-1,'bz_sales',units[0],i,m.start()+row.start(3),row[3]
            else:
                yield row[1],year,'bz_cost',units[0],i,m.start()+row.start(3),row[3]


def gross_profit(proofs,cells):
    """Compute only on matching gross revenue/cost rows, never infer operating or net income."""
    pairs={}
    for rid in cells:
        p=proofs[rid]
        key=p['company'],p['period'],p['item'],p['sha256'],p['unit']
        pairs.setdefault(key,{})[p['field']]=rid
    for (company,period,item,_,unit),pair in pairs.items():
        if not {'bz_sales','bz_cost'}<=pair.keys():
            continue
        sales,cost=pair['bz_sales'],pair['bz_cost']
        value=Decimal(proofs[sales]['value'])-Decimal(proofs[cost]['value'])
        yield dict(api='formula',field='bz_profit',label='分产品毛利（收入减成本）',category='P',group='明细',
                   company=company,period=period,item=item,unit=unit,value=str(value),
                   formula='sales - cost',inputs=dict(sales=sales,cost=cost))
