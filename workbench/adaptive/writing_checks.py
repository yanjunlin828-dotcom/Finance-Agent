"""Check individual assertions against evidence already selected for the report."""
from decimal import Decimal
import re

from .signals import _period_order, curve_history, tenor_years

SLOT = re.compile(r'\{\{?(S\d+)\}\}?')
CAUSE = re.compile('主要由|原因是|得益于|受益于|归因于|源于|导致|造成|引发|引起|使得|推动了?|带动了?|驱动了?|由于')
UNCERTAIN = re.compile('不能|无法|尚难|不足以|不代表|未能|并非|尚无|不意味着|未证实|不支持')
MOVE = re.compile(r'，(下降|下行|上升|上行)(\d+(?:\.\d+)?)个基点(?=[；。]|$)')
PROSE = ('web','filing','material_text')


def linked_in_passage(prefix,verb,after,phrase):
    """Require named drivers, direction and the effect on a coordinated attribution."""
    left=prefix[-4:]
    right=after.split('，')[0][:4]
    if verb=='由于':
        reason,separator,result=after.partition('，')
        return bool(separator and len(result)>=2 and verb+reason+separator+result[:6] in phrase)
    if verb not in ('导致','造成','引起','引发'):
        return len(left+right)>=4 and left+verb+right in phrase
    direction=re.search('增加|减少|上升|下降|增长|下滑|扩大|收窄',prefix[-2:])
    subject=prefix[:-2] if direction else prefix
    drivers=re.split('和|与|及|、',subject)
    if len(drivers)==1:
        drivers=[subject[-4:]]
    if not all(len(k)>=2 and k in phrase for k in drivers):
        return False
    effect=after.lstrip('的了')[:4]
    if len(effect)<2:
        return False
    for relation in re.finditer('导致|造成|引起|引发',phrase):
        before=phrase[:relation.start()]
        if direction and not before.endswith(direction[0]):
            continue
        if any(k in before for k in drivers) and phrase[relation.end():].lstrip('的了').startswith(effect):
            return True
    return False


def causal_sources(text,known,facts,adopted):
    """Each asserted link needs a matching passage. Scope qualifiers to the same clause."""
    used=[]
    for match in CAUSE.finditer(text):
        prefix=re.split('[；，。！？]',text[:match.start()])[-1]
        after=re.split('[；。！？]',text[match.end():])[0]
        if UNCERTAIN.search(prefix) or re.search('若|如果|假如|一旦|假设',prefix):
            continue
        if '是否' in prefix and re.search('不足以|无法|尚难|难以|未能',after):
            continue
        if match[0]=='由于' and re.match(
                r'(?:缺少|缺乏|未能?取得|没有)[^，,]{0,72}(?:[，,](?:以及|及|和)[^，,]{0,40})?'
                r'(?:数据|证据|资料|原文|明细|判断|结论|依据|信息|披露)'
                r'[，,][^，,]*(?:信心有限|难以|不宜|不能|无法|不足以|尚难)',after):
            continue
        if re.search('可能|假说|或许',prefix):
            basis=re.split('可能是|可能由|也可能|可能|或许',prefix)[-1]
            candidates=re.split('、|或',basis)
            if adopted and all(len(k)>=2 and k in adopted for k in candidates):
                continue
        # Compare both sides of a directional verb, within one source sentence.
        matches=[]
        for r in known:
            p=facts[r]
            if p['api'] not in PROSE or p['label']=='分产品收入表':
                continue
            for phrase in re.split('[；。！？]',re.sub(r'\s+','',p['value'])):
                if UNCERTAIN.search(phrase) or re.search('不排除|可能|假设|或许',phrase):
                    continue
                if linked_in_passage(prefix,match[0],after,phrase):
                    matches.append(r)
                    break
        if not matches:
            return None
        used.extend(matches)
    return used


RATE_WORDS=re.compile(r'百分之([零一二两三四五六七八九十百点]+)|([一二两三四五六七八九十])成(?!本|员|果)')


def checked_rates(text,refs,facts):
    """Do not let a spelled-out rate evade the number check. Use unrounded inputs."""
    for m in RATE_WORDS.finditer(text):
        digits=(m[1] or m[2]).translate(str.maketrans('零一二两三四五六七八九点','01223456789.'))
        digits=re.sub(r'^(\d?)十(\d?)$',lambda t:(t[1] or '1')+(t[2] or '0'),digits)
        if not re.fullmatch(r'\d+(?:\.\d+)?',digits):
            return False
        pct=Decimal(digits)*(10 if m[2] else 1)
        prefix=re.split('[；，。]',text[:m.start()])[-1]
        if move:=re.search('(增长|下降|减少|增加)$',prefix):
            cells=[facts[r] for r in SLOT.findall(text[:m.start()])]
            if not cells or len(cells)%2:
                return False
            delta=-pct if move[0] in ('下降','减少') else pct
            for a,b in zip(cells[::2],cells[1::2]):
                if (a['api'] in PROSE or b['api'] in PROSE or not _period_order(a['period'],b['period'])
                        or not all(re.fullmatch(r'[+-]?\d+(?:\.\d+)?',str(p['value'])) for p in (a,b))
                        or any(a.get(k)!=b.get(k) for k in ('field','company','item','unit'))
                        or Decimal(a['value'])<=0 or Decimal(b['value'])*100!=Decimal(a['value'])*(100+delta)):
                    return False
        elif not matching_group_rate(prefix,pct,refs,facts):
            return False
    return True


def matching_group_rate(prefix,pct,refs,facts):
    """The verified mix decomposition names the numerator and denominator of each group."""
    for p in facts.values():
        if not p.get('attribution'):
            continue
        inputs=p['inputs']
        # record_mix stores total rate, numerator, denominator for each period, then group pairs.
        pairs=[]
        for i in range(7,len(inputs),2):
            a,b=inputs.get(f'cell{i}'),inputs.get(f'cell{i+1}')
            if a not in refs or b not in refs:
                continue
            item=facts[a].get('item','')
            if item and all(k in prefix for k in item.split()):
                pairs.append((facts[a],facts[b]))
        if len(pairs)==2 and all(Decimal(a['value'])*100==pct*Decimal(b['value']) for a,b in pairs):
            return True
    return False


def check_attached_moves(text,state):
    """Check a trailing change against the two immediately preceding observations."""
    def verify(match):
        pair=SLOT.findall(text[:match.start()].split('；')[-1])
        if len(pair)!=2 or any(r not in state['proofs'] for r in pair):
            return match[0]
        start,end=(state['proofs'][r] for r in pair)
        term=tenor_years(start)
        if (not term or term!=tenor_years(end) or start['unit']!='%' or end['unit']!='%'
                or any(start.get(k)!=end.get(k) for k in ('api','company','materialId','field'))
                or start.get('disputed') or end.get('disputed')):
            return match[0]
        if not _period_order(start['period'],end['period']):
            return match[0]
        delta=(Decimal(end['value'])-Decimal(start['value']))*100
        return '' if delta==Decimal(match[2])*(-1 if match[1].startswith('下') else 1) else match[0]
    return MOVE.sub(verify,text)


def checked_curve(text,state,refs,prior):
    """Recognize only complete arithmetic statements on one matched yield curve."""
    history=curve_history(state,refs)
    if not history:
        return
    facts=state['proofs']
    short,long=history['short'],history['long']
    ordered=short['refs']+long['refs']
    a,b=(Decimal(t['change'])*100 for t in (short,long))
    spread=rf"{long['years']}年(?:期)?减{short['years']}年(?:期)?"
    change=b-a
    direction='收窄' if change<0 else '扩大'
    more=('长端' if change<0 else '短端')
    if change and max(a,b)<=0 and re.fullmatch(
            rf'由于{more}降得更多，(?:以{spread}计算的)?利差(?:随之)?{direction}。?',text):
        return ordered
    if len(short['refs'])!=2 or len(long['refs'])!=2:
        return
    before,after=[(Decimal(facts[y]['value'])-Decimal(facts[x]['value']))*100
                  for x,y in zip(short['refs'],long['refs'])]
    used=[]
    for clause in re.split('[；，]',text.rstrip('。')):
        level=re.fullmatch(spread+r'的?利差(?:从|由)(-?\d+(?:\.\d+)?)个基点(收窄|扩大|走阔)至(-?\d+(?:\.\d+)?)个基点',clause)
        if level and change and (Decimal(level[1]),Decimal(level[3]))==(before,after) and level[2].replace('走阔','扩大')==direction:
            used.extend(ordered)
            continue
        width=re.fullmatch(r'(收窄|扩大|走阔)(\d+(?:\.\d+)?)个基点',clause)
        if width and used==ordered and width[1].replace('走阔','扩大')==direction and Decimal(width[2])==abs(change):
            continue
        move=re.fullmatch(r'(前者|后者|短端|长端|\d+年期)(?:收益率)?(下降|下行|上升|上行)(\d+(?:\.\d+)?)个基点',clause)
        if not move or move[1] in ('前者','后者') and prior!=ordered:
            return
        terms={'前者':short,'后者':long,'短端':short,'长端':long,
               str(short['years'])+'年期':short,str(long['years'])+'年期':long}
        term=terms.get(move[1])
        if not term or Decimal(term['change'])*100!=Decimal(move[3])*(-1 if move[2].startswith('下') else 1):
            return
        used.extend(term['refs'])
    return list(dict.fromkeys(used))


def source_value(text,match,proof):
    """A legacy slot may complete an exact quotation, never display a line locator."""
    if proof['api'] not in PROSE:
        return proof['display']
    prefix=re.split('[，。；！？]',text[:match.start()])[-1].strip()
    if len(prefix)<6 or proof['value'].count(prefix)!=1:
        return
    suffix=re.split('[，。；！？]',proof['value'].split(prefix,1)[1])[0]
    if re.fullmatch(r'[-+]?\d+(?:\.\d+)?%?(?:(?:降至|升至|增至|至)[-+]?\d+(?:\.\d+)?%?)?',suffix):
        return suffix
