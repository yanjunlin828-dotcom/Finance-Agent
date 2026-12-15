"""Build the standard report view, binding numbers to archived inputs at display time."""
from decimal import Decimal
import re
from .actions import limitations, peer_cells
from .signals import tenor_years
from .writing_checks import (
    MOVE, SLOT, causal_sources, check_attached_moves, checked_curve, checked_rates, source_value,
)

DIRECT_MEASURES = {
    'n_income_attr_p': '归母净利润|归属于上市公司股东的净利润',
    'n_income': '合并净利润',
    'n_cashflow_act': '经营现金流|经营活动(?:产生的)?现金流量净额',
    'revenue': '营业收入',
}


def matches_measure(text,facts,companies):
    """Check unambiguous attributions. Comparisons may legitimately name several issuers."""
    named={c['code'] for c in companies if c['name'] in text or c['code'] in text}
    for slot in SLOT.finditer(text):
        p=facts[slot[1]]
        if years:=tenor_years(p):
            prefix=re.split(r'[，；。]',text[:slot.start()])[-1]
            labels=re.findall(r'(?<!\d)(\d{1,2})\s*年期',prefix)
            if len(labels)==1 and int(labels[0])!=years:
                return False
        if p['field'] not in DIRECT_MEASURES:
            continue
        if len(named)==1 and p['company'] not in named and any(c['code']==p['company'] for c in companies):
            return False
        prefix=text[:slot.start()].rstrip()
        if any(field!=p['field'] and re.search('(?:'+pattern+')(?:为|是|达到|为约|约为|从|由)$',prefix)
               for field,pattern in DIRECT_MEASURES.items()):
            return False
    return True


def product_ranking(text,known,facts):
    """Claims about the largest product require the component rows, not the total."""
    companies={facts[r]['company'] for r in known if facts[r]['field']=='bz_sales'}
    if len(companies)!=1:
        return known
    detail={r:p for r,p in facts.items() if p['company'] in companies and p['field']=='bz_sales'
            and p.get('group')=='明细' and p['category']=='P' and not p.get('disputed')}
    if not detail:
        return known
    latest=max(p['period'] for p in detail.values())
    current={r:p for r,p in detail.items() if p['period']==latest}
    deltas={r:p for r,p in facts.items() if p.get('inputs',{}).get('after') in current
            and p.get('inputs',{}).get('before') in detail and p.get('formula')=='after - before' and not p.get('disputed')}
    result=[]
    for matches,values in ((re.search('最大产品|收入最高|收入最大',text),current),
                           (re.search('主要增长来源|贡献最大|增量最大',text),deltas)):
        if not matches:
            continue
        if len(values)!=len(current) or len(current)<2:
            return None
        ordered=sorted(values,key=lambda k:Decimal(values[k]['value']),reverse=True)
        if values[ordered[0]]['item'].split('(')[0] not in text:
            return None
        result.extend(ordered)
    return result or known


def sentence_refs(text,refs,facts,*,reject=lambda rule:None,adopted='',individual=False):
    """Attach the cited cells to their own sentence, keeping explanatory sources separate."""
    slots=SLOT.findall(text)
    if slots and re.search('国内金价|国内黄金|上金所',text) and not re.search('国际|境外|美元|离岸|外盘',text):
        if any(facts[r]['api']=='fx_daily' or facts[r].get('fxComparison') and facts[r]['field']!='domestic_change'
               for r in slots):
            return reject('wrong_gold_market')
    if slots and re.search('含息回报|持有回报|持有收益',text) and not re.search('报价|复权|送转前',text):
        if any(facts[r].get('bondCode') for r in slots):
            return reject('bond_quote_as_return')
        if all(facts[r]['field'] in ('price_return','adjusted_return','quote_return') for r in slots):
            return reject('price_as_total_return')
    known=[r for r in refs if isinstance(r,str) and r in facts and not facts[r].get('disputed')]
    if known and all(facts[r].get('kind') in ('业绩预告','业绩快报') for r in known):
        if re.search('最终确认|实绩为|实际实现|经审计确认',text):
            return reject('forecast_as_actual')
    narrative=causal_sources(text,known,facts,adopted)
    if narrative is None:
        return reject('cause_without_source')
    if narrative:
        return list(dict.fromkeys(slots+narrative))
    if not slots and re.search('最大产品|收入最高|收入最大|主要增长来源|贡献最大|增量最大',text):
        return product_ranking(text,known,facts)
    # A single new claim may mention a common value once but compare several rows.
    # Legacy paragraph references are shared across sentences, so prefer their slots.
    return list(dict.fromkeys(slots+known if individual else slots or known))


def executed_functions(state):
    return [dict(node=a['node'],kind=a['request']['op'],code=a['request']['code'],version=a['version'],
                 arguments=a['request'].get('args') or a['request'].get('inputs'),refs=a['refs'])
            for a in state['actions'] if a['request'].get('op') in ('fetch','compute') and a['refs'] and not a.get('reused')]


def writer_packet(raw):
    import json
    try:
        content=re.sub(r'^```(?:json)?\s*|\s*```$', '', raw.strip())
        packet,end=json.JSONDecoder().raw_decode(content)
        tail=content[end:].strip()
        # Only tolerate a redundant closing delimiter after one complete article.
        # Never salvage a truncated object, a second packet or an executable action.
        if tail and not (tail in ('}',']') and isinstance(packet,dict) and set(packet)=={'paragraphs'}):
            return {}
        if isinstance(packet,dict) and all(isinstance(packet.get(k,[]),list)
                                          for k in ('nodes','actions','paragraphs','unresolved')):
            return packet
    except (ValueError,RecursionError):
        pass
    return {}


def period_label(fact):
    d=fact['period']
    if fact.get('bondCode') and fact['field']=='coupon_rate':
        return '至'.join('-'.join((s[:4],s[4:6],s[6:])) for s in d.split('–'))
    if fact.get('basis')=='单季':
        return d[:4]+'年第'+'一二三四'[int(d[4:6])//3-1]+'季度'
    if fact.get('basis')=='累计':
        return d[:4]+'年'+{'0331':'一季度','0630':'上半年','0930':'前三季度','1231':'全年'}[d[4:]]
    if fact['api'] in ('cn_pmi','cn_cpi','nbs'):
        return d[:4]+'年'+d[4:6]+'月'
    if fact['api'] in ('daily','cb_daily','sge_daily','yc_cb','chinabond','daily_basic','dividend','index_daily','adj_factor') or fact.get('basis')=='期末':
        return '-'.join((d[:4],d[4:6],d[6:8]))
    return d[:4]+'年'


def display_text(text,facts):
    """Resolve saved references consistently on the board and in the source rail."""
    def value(match):
        fact=facts.get(match[1])
        return fact['display'] if fact and not fact.get('disputed') else '未核对'
    return SLOT.sub(value,text)


def next_step(study,nodes):
    issues={i for n in nodes.values() for i in n['issues']}
    if 'CONFLICT' in issues:
        return '请补充同一口径的原表、单位和发布日期，以便核对相互冲突的记录。'
    if issues.intersection({'LATE','NO_VINTAGE','UNDATED','UNRELEASED'}):
        return '请提供研究截止日前已经发布并标明日期的原文，或在新研究中调整截止日。'
    if study.get('sourceMode')=='local':
        return '请在新研究中附上相关原文或带有期间、单位和表头的数据表，再核对这个问题。'
    if 'DENIED' in issues or 'NO_KEY' in issues:
        return '本次数据接口不可用。可在新研究中提供对应的公开原表或披露文件。'
    return '请在新研究中写明研究对象、指标和时间范围，或附上可以核对的原文。'


def publish(name, study, state, packet):
    facts, nodes = state['proofs'], state['nodes']
    edits=[]
    if state.get('history'):
        state['history'][-1]['edits']=edits
    limits, blocks, citations, numbers = [], [], [], {}
    subjects = state['resolution']
    programs = executed_functions(state)
    missing_nodes=[n for n in nodes.values() if not (n['refs'] or n.get('inherited') or n.get('conclusion'))]
    if missing_nodes:
        scope='、'.join(n['title'] for n in missing_nodes)
        limits.extend(dict(title=scope,text=g) for g in state.get('pendingGaps',[]))
    for missing in subjects['unresolved']:
        limits.append(dict(title='研究对象待确认', text=str(missing)))
    judgments={}
    for key,n in nodes.items():
        judgments[key]=dict(itemId=root_for(nodes,key),title=n['title'],parent=n.get('parent'),
                            **{k:display_text(n[k],facts) for k in ('reason','impact','weakens') if n.get(k)})
        if n['issues'] or not n['refs'] and not n.get('inherited') and not n['conclusion']:
            details='。'.join(s.rstrip('。') for s in limitations(n) if s)
            limits.append(dict(node=key,title=n['title'], text=details or '未取得可以核对的材料。'))
    def cite(rid):
        if rid in numbers:
            return numbers[rid]
        proof = facts[rid]
        number = numbers[rid] = len(numbers)+1
        entry = dict(number=number, kind='RESEARCH_DATA', evidence=proof, ref=rid,
                     nodes=[dict(itemId=root_for(nodes,n), nodeId=n, companyId=proof['company']) for n in proof['nodes']])
        citations.append(entry)
        entry['inputs'] = {label:cite(ref) for label,ref in proof.get('inputs',{}).items()}
        if (check:=proof.get('cell') or proof.get('crosscheck')) and check.get('regions'):
            entry['verification']={k:cite(k) for k in check['regions'] if k in facts}
        return number

    def sentence(text, refs, node, reject=lambda rule:None, kind=None, prior=None):
        raw = SLOT.sub('',check_attached_moves(text,state) if '基点' in text else text)
        # Reject made-up amounts locally. Keep other paragraphs and the original writer receipt.
        allowed = re.sub(r'(?<!\d)20\d{2}\s*[-/.]\s*\d{1,2}\s*[-/.]\s*\d{1,2}(?!\d)', '', raw)
        def month_range(match):
            year,start,end=map(int,match.groups())
            months={m for ref in refs+SLOT.findall(text) if isinstance(ref,str) and ref in facts
                    and not facts[ref].get('disputed') for m in re.findall(r'(?<!\d)20\d{4}',facts[ref]['period'])}
            if 1<=start<=end<=12 and {f'{year}{m:02}' for m in (start,end)}<=months:
                return ''
            return match[0]
        allowed=re.sub(r'(?<!\d)(20\d{2})年(\d{1,2})(?:至|到|—|–|-)(\d{1,2})月',month_range,allowed)
        allowed = re.sub(r'(?<!\d)20\d{2}(?=\s*(?:年|[-—–至]\s*20\d{2}\s*年))', '', allowed)
        # A shortened end date (3月3日至31日) must match a day on the cited series.
        def short_range(match):
            month,start,end=map(int,match.groups())
            dates={day[-4:] for ref in SLOT.findall(text) if ref in facts
                   for day in re.findall(r'(?<!\d)20\d{6}(?!\d)',facts[ref]['period'])}
            if start<=end and {f'{month:02}{d:02}' for d in (start,end)}<=dates:
                return ''
            return match[0]
        allowed=re.sub(r'(?<!\d)(\d{1,2})月(\d{1,2})日?(?:至|到|—|–|-)(\d{1,2})日',short_range,allowed)
        allowed = re.sub(r'(?<!\d)(?:1[0-2]|0?[1-9])\s*月(?:\s*(?:[12]\d|3[01]|0?[1-9])\s*日)?', '', allowed)
        for c in subjects['companies']:
            symbol=c['code'].split('.')[0]
            allowed = re.sub(r'(?<!\d)'+re.escape(symbol)+r'(?!\d|\s*(?:万元|亿元|元|%))','',allowed)
        for code in {p['bondCode'] for p in facts.values() if p.get('bondCode')}:
            allowed=allowed.replace(code,'')
        if any('au99.99' in p['company'].lower() for p in facts.values()):
            allowed=re.sub(r'Au99\.99','',allowed,flags=re.I)
        if '年期' in allowed:
            tenors={tenor_years(p) for p in facts.values() if not p.get('disputed')}
            allowed=re.sub(r'(?<![\d.])(\d{1,2})\s*年期',
                           lambda m:'' if int(m[1]) in tenors else m[0],allowed)
        if any(p.get('field')=='benchmark' for p in facts.values()):
            allowed=re.sub(r'沪深\s*300(?!\d)','沪深指数',allowed)
        slots = SLOT.findall(text)
        if any(k not in facts or facts[k].get('disputed') for k in slots):
            return reject('unavailable_evidence')
        if re.search(r'\}\s*(?:万?亿?元|万元|美元|人民币|[%％]|个百分点|个基点)',text):
            return reject('wrong_unit')
        if slots and not matches_measure(text,facts,subjects['companies']):
            return reject('wrong_measure_or_issuer')
        for year,rid in re.findall(r'(20\d\d)\s*年[^，。；{}从由\d]{0,16}\{(S\d+)\}', text):
            if year not in facts[rid]['period'] and facts[rid]['api'] not in ('web','filing','material_text'):
                return reject('wrong_period')
        if node and node not in nodes:
            return reject('unknown_node')
        if kind:
            if node not in nodes:
                return reject('unknown_node')
            selected=nodes[node]['adopted']
            if kind=='fact' and not selected:
                selected=nodes[node]['refs']
            if any(r not in selected for r in slots+refs):
                return reject('unadopted_reference')
            if kind in ('inference','scenario') and not (slots or refs):
                return reject('missing_reference')
            if kind=='hypothesis' and not (slots or refs) and not re.search('无法验证|尚待验证|有待核实',text):
                return reject('missing_reference')
        if node in nodes:
            target=nodes[node]
            owned=set(target['refs']+target.get('inherited',[]))|peer_cells(state,node)
            if not owned.issuperset(slots):
                return reject('outside_node')
            refs=[r for r in refs if isinstance(r,str) and r in owned]
        if not slots and ('基点' in text or '利差' in text and '由于' in text):
            visible=list(dict.fromkeys(r for r in refs if isinstance(r,str) and r in facts and not facts[r].get('disputed')))
            if checked:=checked_curve(text,state,visible,prior):
                return text,[cite(r) for r in checked]
        if re.search(r'\d|\{S',allowed):
            return reject('literal_number')
        accepted=nodes.get(node,{}).get('conclusion','')
        refs=sentence_refs(text,refs,facts,reject=reject,adopted=accepted,individual=bool(kind))
        if refs is None:
            return False
        if not checked_rates(text,refs,facts):
            return reject('unverified_rate')
        if not refs and not re.search('无法|缺|不足|没有|未能|尚未|不能|未取|暂无|不明|未披露|若有[^，]{1,32}，才能|仅基于[^，]{1,32}，不代表',text):
            return reject('missing_reference')
        if refs and not re.search('预告|预计|预期|预测|快报|初步|尚未|无法',text):
            kinds={facts[r].get('kind') for r in refs}
            if kinds=={'业绩预告'} or kinds=={'业绩快报'}:
                text='据公司'+next(iter(kinds))+'，'+text
        values=[source_value(text,m,facts[m[1]]) for m in SLOT.finditer(text)]
        if any(v is None for v in values):
            return reject('text_as_number')
        rendered=iter(values)
        text=SLOT.sub(lambda m:next(rendered),text)
        return text,[cite(k) for k in refs]

    # A writer may omit the references on its opening outlook or reversal condition.
    # Prefer the already adopted wording to publishing the unsupported sentence.
    recovered=set()
    def adopted_outlook(text,node):
        if node not in nodes or SLOT.search(text):
            return
        root=root_for(nodes,node)
        target=nodes[root]
        if not target['adopted'] or any(facts[r].get('disputed') for r in target['adopted']):
            return
        condition=r'若|假如|如果|一旦|改变判断'
        outlook=r'展望|未来|基准判断|基准情景|更可能|倾向'
        pattern=condition if re.search(condition,text) else outlook
        if (root,pattern) in recovered or not re.search(pattern,text):
            return
        accepted=[]
        for part in re.split(r'(?<=[。！？])',target['conclusion']):
            if (re.search(pattern,part) and not SLOT.search(part)
                    and (pattern==condition or not re.search(condition,part))):
                value=sentence(part,target['adopted'],root)
                if value:
                    accepted.append(value)
        if accepted:
            recovered.add((root,pattern))
            return ''.join(v for v,_ in accepted),list(dict.fromkeys(i for _,ids in accepted for i in ids))

    caveats=set()
    def add(text,refs,node,*,claims=None):
        nonlocal skipped
        parts,spans=[],[]
        written=False
        offset=0
        def sentences():
            nonlocal skipped
            for item in claims if claims is not None else [dict(text=text,refs=refs)]:
                if (not isinstance(item,dict) or not isinstance(item.get('text'),str)
                        or not isinstance(item.get('refs',[]),list) or not item['text'].strip()):
                    skipped+=1
                    continue
                kind=(item.get('kind') or 'fact') if claims is not None else None
                value=item['text'].strip()
                if '```' in value and any(p['code'] in value for p in programs) and not SLOT.search(value):
                    skipped+=1
                    continue
                for part in re.split(r'(?<=[。！？])',value):
                    if part.strip():
                        yield part,item.get('refs',[]),kind

        prior=None
        for number,(part,ids,kind) in enumerate(sentences(),1):
            reasons=[]
            result=sentence(part,ids,node,reasons.append,kind,prior)
            prior=SLOT.findall(part) if result else None
            if not result:
                edits.append(dict(node=node,sentence=number,rule=reasons[0] if reasons else 'unsupported_claim'))
            if result:
                written=True
            elif not ids:
                result=adopted_outlook(part,node)
            pairs=[result] if result else []
            if not result:
                skipped+=1
                # Recover independent, explicitly sourced clauses. Never infer missing figures.
                if '；' in part or MOVE.search(part):
                    for clause in part.split('；'):
                        if not clause.strip() or not (SLOT.search(clause) or ids):
                            continue
                        safe=clause.rstrip('。')+'。'
                        checked=sentence(safe,ids,node,kind=kind)
                        if not checked and SLOT.search(safe) and MOVE.search(safe):
                            checked=sentence(MOVE.sub('',safe),ids,node,kind=kind)
                        if checked:
                            written=True
                            pairs.append(checked)
            for value,nums in pairs:
                if kind=='limit' or not nums:
                    if value in caveats:
                        continue
                    caveats.add(value)
                parts.append(value)
                spans.append(dict(display_start=offset,display_end=offset+len(value),
                                  citation_numbers=nums,display_citation_numbers=nums))
                offset+=len(value)
        if not parts:
            return False
        blocks.append(dict(id=str(len(blocks)+1),text=''.join(parts),node=node,spans=spans))
        return written

    writer_count = skipped = 0
    for paragraph in (packet.get('paragraphs') or [])[:25]:
        if not isinstance(paragraph,dict):
            continue
        claims=paragraph.get('claims')
        if claims is not None and (not isinstance(claims,list) or not claims):
            skipped+=1
            continue
        if add(paragraph.get('text'),paragraph.get('refs',[]),str(paragraph.get('node','')),claims=claims):
            writer_count+=1
    # Keep an accepted explanation when the writer omitted that topic or its only sentence
    # failed. Run it through the same checks. It is never counted as a writer paragraph.
    covered_nodes={b['node'] for b in blocks if any(s['citation_numbers'] for s in b['spans'])}
    if writer_count:
        # A parent paragraph often carries the actual evidence for a whole
        # subquestion. Do not append its raw companion columns as a second article.
        covered_nodes.update(key for key,n in nodes.items() if n.get('parent') and
                             any(r in numbers for r in n.get('adopted',[])))
        for node,data in nodes.items():
            adopted=data.get('adopted',[])
            if (node not in covered_nodes and data.get('conclusion') and adopted
                    and any(r not in numbers and facts[r]['api'] in ('filing','web','material_text') for r in adopted)
                    and all(not facts[r].get('disputed') for r in adopted)
                    and set(SLOT.findall(data['conclusion'])).issubset(adopted)):
                add(data['conclusion'],adopted,node)
    if (skipped or not writer_count) and facts:
        limits.append(dict(title='写作',text='未能核实的句子已略去。可核对的数字保留在对应问题下。'))
    # Preserve supported answers when a writer omits a company or a partly available measure.
    for rid,p in facts.items():
        if not p.get('fxComparison') or not p['field'].endswith('_change') or rid in numbers:
            continue
        dates=['-'.join((d[:4],d[4:6],d[6:])) for d in p['period'].split('–')]
        add('至'.join(dates)+'，'+p['label']+'为{'+rid+'}。',[rid],p['nodes'][0])
    for node,data in nodes.items():
        for rid in data['refs']:
            p=facts[rid]
            if not p.get('performance') or p.get('disputed') or rid in numbers:
                continue
            if p['field']=='quote_return' or (p['field']=='adjusted_return' and '复权' not in study['question']
                    and any(facts[s]['field']=='holding_return' for s in data['refs'])):
                continue
            company=next((c['name'] for c in subjects['companies'] if c['code']==p['company']),p['company'])
            prefix='同期' if p['field']=='benchmark' else company+'的'
            add(prefix+p['label']+'为{'+rid+'}。',[rid],node)
    covered = {facts[k]['key'] for k in numbers}
    seen = set()
    for node, data in nodes.items():
        for rid in data['refs']:
            p = facts[rid]
            if p.get('materialId') or p.get('disputed') or p.get('sampleInput') or p.get('comparisonOnly') or p['api'] in ('formula','filing','web','index_member_all','assumption'):
                continue
            # A wider source may carry companion fields which were never used in the judgment.
            if node in covered_nodes and data['adopted'] and rid not in data['adopted']:
                continue
            group = (p['company'],p['field'],p.get('item'))
            if group in seen:
                continue
            seen.add(group)
            same = [s for s in data['refs'] if not facts[s].get('disputed') and not facts[s].get('comparisonOnly') and (facts[s]['company'],facts[s]['field'],facts[s].get('item')) == group]
            values = sorted([s for s in same if facts[s]['api']!='formula'],key=lambda s:facts[s]['period'])
            if facts[values[-1]]['key'] in covered or any(facts[s]['api']=='formula' and facts[s]['key'] in covered for s in same):
                continue
            comparable=next((facts[s] for s in same if facts[s].get('basis')=='按本期年报追溯调整后基数'
                             and facts[s]['inputs']['after']==values[-1]),None)
            if comparable:
                values=[comparable['inputs']['before'],values[-1]]
            elif len(values)>2:
                values = [values[0],values[-1]]
            company = next((r['name'] for r in subjects['companies'] if r['code']==p['company']),p['company'])
            label = p.get('item','')+p['label']+('（按年报调整后口径）' if comparable else '')
            details = '，'.join(period_label(facts[k])+'为{'+k+'}' for k in values)
            subject=label if label.startswith(company) else f'{company}的{label}'
            add(f'{subject}，{details}。',values,node)
    sample=None
    if 'sector' in state:
        sector=state['sector']
        sample={k:sector[k] for k in ('name','source','classification','sha256','obtained','periods','metrics','candidates') if k in sector}
        sample['note']=subjects['sample']
        if not blocks:
            for metric in sector.get('metrics',{}).values():
                m=metric['refs']
                if m and all(r in facts for r in m.values()):
                    add(metric['label']+'，两期可比{'+m['count']+'}，合计从{'+m['before']+'}变为{'+m['after']+'}。',[],facts[m['count']]['nodes'][0])
        sample['links']={rid:cite(rid) for r in sector['candidates'] for cells in r.get('cells',{}).values() for rid in cells.values() if rid in facts}
    if not blocks and facts:
        for rid,proof in facts.items():
            if proof['api']=='formula' and proof['company']=='用户给定情景':
                add('按题设，'+proof['label']+'为{'+rid+'}。',[rid],proof['nodes'][0])
    if not blocks and facts:
        for node,data in nodes.items():
            rid = next((r for r in data['refs'] if facts[r]['api'] in ('filing','web','material_text','material_cell')
                        and not facts[r].get('disputed')),None)
            if rid:
                excerpt=facts[rid].get('excerpt') if facts[rid]['api']=='material_cell' else facts[rid]['value']
                blocks.append(dict(id=str(len(blocks)+1),title=data['title'],text=excerpt,node=node,
                    spans=[dict(display_start=0,display_end=len(excerpt),citation_numbers=[cite(rid)])]))
    if not blocks:
        reason=next((l['text'] for l in limits if l.get('node') and l['text']),None)
        reason=reason or next((l['text'] for l in limits if l['text']),None)
        text=(reason or '当前资料不足以回答这个问题').rstrip('。')+'。'+next_step(study,nodes)
        blocks.append(dict(id='1',text=text,spans=[]))
    kind = ('NO_MATERIAL' if not any(not p.get('disputed') for p in facts.values()) else 'DATA_SUMMARY' if not writer_count else
            'LIMITED' if limits else 'PUBLISHED')
    label = dict(NO_MATERIAL='缺项说明', DATA_SUMMARY='数据简报', LIMITED='有限报告', PUBLISHED='研究报告')[kind]
    markdown = ['# '+study['question']]
    if sample:
        markdown.append(sample['note']+'。'+sample['source']+'，'+sample['classification'])
    for block in blocks:
        line=block['text']
        for span in reversed(block['spans']):
            pos=span['display_end']
            line=line[:pos]+''.join(f'[{n}]' for n in span['citation_numbers'])+line[pos:]
        markdown.append(line)
    if limits:
        markdown.extend(['## 尚不能判断的部分', *[l['title']+'　'+l['text'] for l in limits]])
    if citations:
        markdown.append('## 数据出处')
        for c in citations:
            p = c['evidence']
            source = p.get('formula') or p.get('url') or p.get('document') or p.get('excerpt') or 'Tushare '+p['api']+'.'+p['field']
            if p.get('materialId'):
                source+=f" 第 {p['row']} 行"+(f" 第 {p['column']} 列" if p.get('column') else '')
            markdown.append(f"[{c['number']}] {p['company']} {p['period']} {p.get('item','')}{p['label']} {p['display']} · {source}")
    return dict(runId=name, runTitle=study['question'], title=study['question'], question=study['question'],
                scope=dict(companies=[s['code'] for s in subjects['companies']],years=subjects.get('localYears',study['time']['fiscalYears']),
                           asOf=study['asOf']), sourceOnly=False, status=label, resultKind=kind,
                writerParagraphs=writer_count, functions=programs, blocks=blocks, sample=sample, limitations=limits, calculations=[],
                judgments=judgments,
                citations=citations, markdown='\n\n'.join(markdown))


def root_for(nodes, node):
    seen = set()
    while nodes[node].get('parent') in nodes and node not in seen:
        seen.add(node)
        node = nodes[node]['parent']
    return node
