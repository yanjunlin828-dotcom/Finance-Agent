"""Project adaptive decisions onto the same question tree, timeline and source inspector."""
from .actions import limitations
from .review import frontier
from .market import REASONS
# Load the same user-facing explanations when reopening an archive in a fresh process.
from . import industry, gold, performance, public_read, releases, materials
from .publication import root_for, display_text
from finresearch.contracts.metrics import stable_sha256


def events(state):
    """Use saved receipts only. Group related reads within a turn, never invent intermediate steps."""
    nodes=state['nodes']
    items=[]
    # Older tasks did not save a creation round. Do not guess one from a later read.
    for key,n in nodes.items():
        if n.get('introduced',0)>1 and n.get('parent') in nodes:
            kind='follow' if n.get('reason') or n.get('basedOn') else 'added'
            items.append(dict(round=n['introduced'],node=key,kind=kind,
                              text=display_text(n.get('reason') or n.get('check') or n['title'],state['proofs'])))
    groups={}
    for action in state['actions']:
        key=action['node']
        if key not in nodes or action.get('reused'):
            continue
        request=action['request']
        op=request.get('op')
        step=action['round']
        if op=='conclude':
            if not action['issues'] and action.get('acceptedText',request.get('text'))==nodes[key].get('conclusion') and nodes[key]['adopted']:
                groups[key,'decision']=dict(round=step,node=key,kind='decision')
            continue
        if op=='gap':
            if nodes[key].get('gap') and isinstance(request.get('text'),str) and request['text'].strip()==nodes[key]['gap']:
                groups[key,'gap']=dict(round=step,node=key,kind='gap',text=nodes[key]['gap'])
            continue
        if op in ('merge','reuse','search') or not action['refs']:
            continue
        facts=[state['proofs'][r] for r in action['refs'] if not state['proofs'][r].get('disputed')]
        if facts:
            event=groups.setdefault((step,key,'read'),dict(round=step,node=key,kind='read',sources=[]))
            for p in facts:
                label=p.get('document') if p.get('materialId') else p.get('publisher') or p.get('label')
                if label and label not in event['sources']:
                    event['sources'].append(label)
    items.extend(groups.values())
    return sorted(items,key=lambda item:item['round'])


def followup_effect(nodes,n):
    """Report actual shared citations, without attributing a change of mind."""
    parent=nodes.get(n.get('parent'))
    if not parent or n.get('introduced',0)<=1 or not (n.get('reason') or n.get('basedOn')):
        return
    if n.get('gap') and not n['adopted']:
        return '这次追问仍有缺口，不能据此确认上一级判断。'
    if not parent['adopted'] or not n['adopted']:
        return
    fresh=set(n['adopted'])-set(n.get('basedOn',[]))
    if fresh.intersection(parent['adopted']):
        return '上一级判断引用了这次追问核实的资料。'
    if not fresh:
        if set(n['adopted']).intersection(parent['adopted']):
            return '上一级判断也引用了这次追问复核的原有资料。'
        return '上一级判断未直接引用这次追问复核的原有资料。'
    return '上一级判断未直接引用这次追问的新资料。'


def project(state, study):
    facts, nodes, subjects = state['proofs'],state['nodes'],state['resolution']
    note = [subjects['sample'], *subjects['unresolved']]
    if subjects.get('choices'):
        choice=subjects['choices'][0]
        note.append(choice.get('prompt') or '请在待办中确认“'+choice['name']+'”对应的公司')
    note.extend(subjects.get('clarifications',[]))
    if not facts or any(not n['refs'] and not n.get('inherited') for n in nodes.values()):
        note.extend(state.get('pendingGaps',[]))
    if window:=study['time'].get('statements'):
        note.append(window['basis']+'报表 · '+'、'.join(window['periods'])+'，资产负债取期末')
    elif subjects.get('localYears'):
        note.append('按本地已收录年报核对 '+ '、'.join(map(str,subjects['localYears'])))
    elif study['time'].get('implicit') and study['time']['fiscalYears']:
        note.append('参考财年 '+'、'.join(map(str,study['time']['fiscalYears'])))
    if study['time'].get('start'):
        note.append(study['time']['start']+' 至 '+study['time']['end'])
    if subjects.get('directorySource')=='巨潮发行人名录':
        note.append('巨潮发行人名录，仅用于核对公司身份')
    if not subjects['companies'] and not any(note):
        note.append(dict(GOLD='黄金',MACRO='宏观',BOND='债券').get(subjects['kind'],'正在核对研究对象'))
    needs, reads, versions, trees, items = [], [], [], {}, []
    board = dict(versions=versions, supplements=[], events=events(state), revision=stable_sha256(state))
    nodes=dict(sorted(nodes.items(),key=lambda pair:pair[1].get('position',0)))
    # One model turn sees the whole batch. A parent can use its children's
    # decisions only after they have evidence or a recorded limitation.
    if (state.get('pending') or {}).get('identity',{}).get('role')=='ANALYSIS':
        board['analysisNodes'] = list(dict.fromkeys(frontier(nodes)+list(state.get('agenda',{}).get('unresolved',{}))))
    for node,n in nodes.items():
        root = root_for(nodes,node)
        refs = list(dict.fromkeys(r for r in n['refs']+n.get('inherited',[]) if not facts[r].get('disputed')))
        if len(refs)>45:
            refs = [r for r in refs if facts[r]['api']!='daily' or any(r in facts[t].get('inputs',{}).values() for t in n['refs'])]
        shape = trees.setdefault(root,dict(root_id=root,answer_item_id=root,nodes=[]))
        sample=state.get('sector') if any(a['node']==node and a['request'].get('op')=='panel' for a in state['actions']) else None
        shape['nodes'].append(dict(id=node,question=n['title'],check=n['check'],
            introduced=n.get('introduced'),effect=followup_effect(nodes,n),
            **{k:display_text(n[k],facts) for k in ('impact','weakens','reason') if n.get(k)},
            basedOn=[r for r in n.get('basedOn',[]) if r in facts and not facts[r].get('disputed')],
            sample=sample and [dict(name=r['name'],code=r['code'],status=r['status'],reason=r['reason'],
                cells=[facts[rid]['label']+' '+d[:4]+' '+facts[rid]['display'] for cells in r.get('cells',{}).values()
                       for d,rid in cells.items()]) for r in sample['candidates']],
            activities=[dict(request=a['request'],round=a['round'],refs=[r for r in a['refs'] if not facts[r].get('disputed')],
                        candidates=[dict(id=k,**{v:c.get(v) for v in ('title','publisher','dateHint','revised','partial')})
                                    for k in a.get('candidates',[]) if (c:=state['candidates'].get(k))],
                        issues=[REASONS.get(i,i) for i in a['issues']],milliseconds=a['milliseconds'],
                        reads=[dict(r,status=REASONS.get(r['status'],r['status'])) for r in a.get('reads',[])])
                        for a in state['actions'] if a['node']==node and a['request'].get('op')!='conclude'],
            child_ids=[k for k,v in nodes.items() if v.get('parent')==node],evidence_ids=refs))
        company = '、'.join(dict.fromkeys(facts[r]['company'] for r in refs)) or '本题'
        if n.get('conclusion') or n['issues'] or state['status']=='PUBLISHED':
            limits = limitations(n)
            conclusion = display_text(n.get('conclusion',''),facts)
            label=None
            if not conclusion and 'BAD_REF' in n['issues']:
                label='引用未核准' if state['status']=='PUBLISHED' else '核对引用'
                conclusion='引用与可核对的资料不匹配，未采纳这项判断。'
            elif not conclusion and 'AWAIT_CHILD' in n['issues']:
                label='子结论待核实' if state['status']=='PUBLISHED' else '等待子结论'
                conclusion='部分子问题还没有可用判断，未完成汇总。'
            elif n.get('missing') and limits:
                label='部分资料缺失' if refs else '资料不足'
                if not conclusion:
                    conclusion='。'.join(limits)
            elif not conclusion and n.get('gap'):
                label='证据不足'
                conclusion=n['gap']
            if not conclusion and refs:
                available = [facts[r] for r in refs if r in n['adopted'] and facts[r].get('display')]
                if available:
                    first = available[0]
                    conclusion = ' · '.join(filter(None, [first.get('item'),first['label'],first['period'],first['display']]))
                else:
                    conclusion = '可查看相关资料，尚无独立判断。'
            versions.append(dict(itemId=root,nodeId=node,companyId=company, proofId=node,inputRevision=state['round'],
                hasConclusion=bool(n.get('conclusion')),statusLabel=label,
                status='LIMITED' if limits or not refs else 'ANSWERED',
                conclusion=conclusion or '。'.join(limits) or '。'.join(state.get('pendingGaps',[])) or '未找到可核对的资料',
                limitations=limits, sources=[dict(recordId=r,version=1) for r in (n['adopted'] or refs)]))
    for key in trees:
        items.append(dict(item_id=key,question=nodes[key]['title'],company_ids=[]))
    for rid,p in facts.items():
        if not any(rid in entry['evidence_ids'] or rid in entry['basedOn'] for tree in trees.values() for entry in tree['nodes']):
            continue
        title = ' '.join([p['period'],p.get('item',''),p['label']])
        item = dict(id=rid,kind='CALCULATION' if p['api']=='formula' else 'OBSERVATION',purpose=title,
                    company_id=p['company'],mandatory=True,input_ids=list(p.get('inputs',{}).values()))
        needs.append(item)
        # Keep display fields separate from the technical locator. Never infer
        # periods, products or units by splitting a translated title.
        source = dict(category=p['api'], label=p['label'], period=p['period'], product=p.get('item'),
            field=p.get('field'), basis=p.get('basis'), display=p.get('display'), inputs=p.get('inputs'),
            formula=p.get('formula'), provider='用户原问' if p['api']=='assumption' else 'Tushare' if p['api'] not in ('filing','web','formula') else p['label'],
            json_pointer=p.get('formula') or p['api']+'.'+p['field'],version_date=p.get('versionDate'),
            response_sha256=p.get('sha256'), unit=p['unit'])
        if p.get('materialId'):
            source.update(provider=p['publisher'],json_pointer=p['document']+' · 第 '+str(p['row'])+' 行')
            if p['api']=='material_cell':
                source['value']=p['value']
            source['row']=dict(text=p.get('excerpt',p['value']),document_id=p['document'],line_start=p['row'],
                               line_end=p['row'],column=p.get('column'),document_sha256=p['sha256'])
        elif p['api']=='web':
            source.update(url=p['url'],publisher=p['publisher'],paragraph=p['row'])
            source['row']=dict(text=p['value'],document_id=p['document'],document_sha256=p['sha256'],pdf_page=p.get('page'))
            if p.get('page') and p.get('lines'):
                source['row'].update(line_start=p['lines'][0],line_end=p['lines'][1])
        elif p['api']=='filing_cell':
            cell=p['cell']
            source.update(provider=p['publisher'],url=p['url'],value=p['value'])
            source['row']=dict(text=cell.get('excerpt') or facts[cell['ref']]['value'],document_id=p['document'],document_sha256=p['sha256'],
                               pdf_page=cell['row'],line_start=cell['line'],line_end=cell.get('lastLine',cell['line']))
        elif p['api']=='filing':
            source['url']=p.get('url')
            source['row'] = dict(text=p['value'],document_id=p['document'],document_sha256=p['sha256'],pdf_page=p['row'],
                                 line_start=p['lines'][0],line_end=p['lines'][1])
        else:
            source['value'] = p['value']
            check = p.get('crosscheck') or {}
            original = facts.get(check.get('ref')) if check.get('match') else None
            if original and original['api']=='filing' and not original.get('disputed'):
                source['row'] = dict(text=original['value'], document_id=original['document'],
                    document_sha256=original['sha256'], pdf_page=check['row'], line_start=check['line'])
            if p['api']=='assumption':
                source['row'] = dict(text=p.get('excerpt'))
            if p.get('publisher'):
                source.update(provider=p['publisher'],url=p['url'])
            if p['api']=='nbs':
                source.update(paragraph=p['row'],row=dict(text=p['excerpt']))
        reads.append(dict(need=item,trace=dict(evidence_id=rid),outcome=dict(channel=source['provider']),
                     actual_reads=[dict(action_id=rid,status='FOUND',source_verification=source,refs=[dict(record_id=rid,version=1)])]))
    plan = dict(proposal=dict(answer_items=items, question_trees=list(trees.values()),evidence_needs=needs),
                reviewed_execution=reads, evidence_status=[],blocking=[])
    return plan if nodes else None,board,' · '.join(filter(None,note))
