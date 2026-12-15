"""Compare competing explanations using verified observations. Hints are not citations."""
from collections import defaultdict
from fractions import Fraction
from decimal import Decimal
from itertools import permutations
import re


def _period_order(a,b):
    if a in ('上期','基期','上月','去年','上年','调整前') and b in ('当期','本期','本月','今年','本年','调整后'):
        return True
    return bool(re.fullmatch(r'20\d\d(?:[-/.年]?\d{2}){0,2}月?',a) and len(a)==len(b) and a<b)


def _matches(total,detail,periods):
    """Accept only a unique ratio whose numerator AND denominator add back in both periods."""
    fields=set.intersection(*(set(row) for row in total.values()))
    if len(fields)>16:
        return
    for num,den in permutations(sorted(fields),2):
        rows=[row for groups in detail.values() for row in groups.values()]
        if any(num not in row or den not in row or row[den][1]<=0 or row[num][1]<0 for row in rows):
            continue
        if any(total[t][den][1]<=0 or any(sum(row[f][1] for row in detail[t].values())!=total[t][f][1]
               for f in (num,den)) for t in periods):
            continue
        for field in sorted(fields-{num,den}):
            if all(total[t][field][2]=='%' and total[t][field][1]*total[t][den][1]==100*total[t][num][1]
                   for t in periods):
                yield num,den,field


def mix(facts):
    # A two-period, mutually exclusive panel. Never infer categories, dates or missing cells.
    tables=defaultdict(lambda:defaultdict(dict))
    invalid=set()
    for rid,p in facts.items():
        if p['api']!='material_cell':
            continue
        key=p['materialId']
        row=tables[key][p['period']].setdefault(p.get('item',''),{})
        if p['field'] in row or len(p['value'])>40:
            invalid.add(key)
            continue
        row[p['field']]=(rid,Fraction(p['value']),p['unit'])
    seen=set()
    for key,groups in tables.items():
        if key in invalid or len(groups)!=2 or not all(set(rows)=={''} for rows in groups.values()):
            continue
        first,last=groups
        if _period_order(last,first):
            first,last=last,first
        if not _period_order(first,last):
            continue
        totals={t:groups[t][''] for t in groups}
        for other,detail in tables.items():
            if other in invalid or set(detail)!=set(groups) or not 2<=len(detail[first])<=24:
                continue
            keys=set(detail[first])
            if '' in keys or keys!=set(detail[last]):
                continue
            pairs=list(_matches(totals,detail,groups))
            if len(pairs)!=1:
                continue
            num,den,field=pairs[0]
            if any(row[f][2]!=totals[first][f][2] for t in groups for row in [totals[t],*detail[t].values()] for f in (num,den)):
                continue
            # Symmetric shift-share identity, in unrounded fractions.
            parts={}
            refs=[totals[t][f][0] for t in (first,last) for f in (field,num,den)]
            for item in sorted(keys):
                rows=[detail[t][item] for t in (first,last)]
                refs.extend(row[f][0] for row in rows for f in (num,den))
                a,b=(row[num][1]/row[den][1] for row in rows)
                x,y=(detail[t][item][den][1]/totals[t][den][1] for t in (first,last))
                parts[item]=((y-x)*(a+b)/2,(b-a)*(x+y)/2)
            net=(totals[last][field][1]-totals[first][field][1])/100
            if not net or sum(sum(v) for v in parts.values())!=net:
                continue
            structure,within=(sum(v[i] for v in parts.values()) for i in range(2))
            if not any(v[1] for v in parts.values()):
                driver='composition'
                prompt=f'各组内部比率未变，哪些组的{den}占比变化拉动了总体？查流入来源或构成变化，不推断未记录的外因。'
            elif not any(v[0] for v in parts.values()):
                driver='within'
                item=max(parts,key=lambda k:abs(parts[k][1]))
                prompt=f'构成效应为零。重点核查{item}内部的{field}变化，{num}在哪一环节发生变化？'
            else:
                driver='mixed'
                prompt='组间权重和组内表现均有作用。分别核对两项贡献及可能的抵消。'
            signature=tuple((facts[r].get('item',''),facts[r]['field'],facts[r]['period'],facts[r]['value']) for r in refs)
            if signature in seen:
                continue
            seen.add(signature)
            yield dict(type='ratio',driver=driver,question=prompt,refs=refs,periods=[first,last],
                       rule='以两期平均组内比率乘权重变化，以平均权重乘组内比率变化。已复算，两项贡献之和等于总体变化。引用 results 中的编号。',
                       contributions=dict(composition=str(structure*100),within=str(within*100)),unit='个百分点')


def curve(facts):
    windows=defaultdict(dict)
    for rid,p in facts.items():
        if p['api']!='formula' or p['field']!='yield' or p['unit']!='个百分点':
            continue
        if term:=re.search(r'(\d+)\s*年期',p['company']):
            windows[p['period']][int(term[1])]=(rid,Fraction(p['value']))
    for period,terms in windows.items():
        if len(terms)<2:
            continue
        short,a=terms[min(terms)]
        long,b=terms[max(terms)]
        if a==b:
            continue
        yield dict(type='curve',period=period,refs=[short,long],driver='opposite' if a*b<0 else 'unequal',
                   question='长短端反向变化，哪些因素对不同期限作用不同？' if a*b<0 else
                            '长短端变动幅度不同，期限利差扩大还是缩小？再核对可用的物价或需求信号。')


def record_mix(state,previous_count):
    """Create citable arithmetic once. Each calculation points back to all matched cells."""
    from .actions import remember
    facts={rid:p for rid,p in state['proofs'].items() if not p.get('disputed')}
    fresh={r for r,p in facts.items() if int(r[1:])>previous_count and p['api']=='material_cell'}
    state['ratioSignals']=[]
    if not fresh:
        return
    for signal in mix(facts):
        refs=signal['refs']
        if not fresh.intersection(refs):
            continue
        source=facts[refs[6]]
        owner=next((n for n in source['nodes'] if n in state['nodes'] and not state['nodes'][n]['adopted']),None)
        if not owner:
            continue
        signal['results']={}
        for key,label,formula in [('composition','分组构成变化的贡献','Σ(组内比率两期均值 × 该组分母占比变化) × 100'),
                                  ('within','组内比率变化的贡献','Σ(该组分母占比两期均值 × 组内比率变化) × 100')]:
            amount=Fraction(signal['contributions'][key])
            proof=dict(api='formula',field=key,label=label,formula=formula,attribution=True,
                       period=' / '.join(signal['periods']),company=source['company'],unit=signal['unit'],
                       value=str(Decimal(amount.numerator)/Decimal(amount.denominator)),
                       inputs={f'cell{i+1}':ref for i,ref in enumerate(refs)})
            signal['results'][key]=remember(state,owner,proof)
        state['ratioSignals'].append(signal)
        if len(state['ratioSignals'])>=4:
            break


def detect(state,methods):
    fresh={rid for refs in state.get('agenda',{}).get('newEvidence',{}).values() for rid in refs}
    if not fresh or 'explain' not in methods:
        return []
    facts={rid:p for rid,p in state['proofs'].items() if not p.get('disputed')}
    checks=[]
    if 'mix' in methods:
        checks.extend(s for s in state.get('ratioSignals',[]) if set(s['refs'])<=facts.keys())
    if 'curve' in methods:
        checks.extend(curve(facts))
    return [s for s in checks if fresh.intersection(s['refs'])][:4]
