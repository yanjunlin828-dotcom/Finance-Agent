"""The current evidence frontier, shared by the planner, progress view and executor."""
from finresearch.contracts.metrics import stable_sha256


def round_limit(study):
    return min(6,max(1,study['budget']['maximumCalls']-1))


def _path(action):
    return stable_sha256({k:v for k,v in action.items() if k not in ('node','purpose')})


def followups(state,packet,guidance):
    """Screen new investigations before they can invalidate a completed branch."""
    nodes=state['nodes']
    actions=[a for a in packet.get('actions',[])[:32] if isinstance(a,dict)]
    proposals=[i for i in packet.get('nodes',[])[:16] if isinstance(i,dict)]
    skipped={}
    limits=[]
    paths={}
    failures=set()
    for a in state['actions']:
        request=a['request']
        key=a['node']
        path=_path(request)
        paths.setdefault(key,set()).add(path)
        if a['issues'] and not a['refs'] and not a.get('candidates'):
            failures.add((nodes.get(key,{}).get('parent'),path))
    seen=dict(nodes)
    for item in proposals:
        key=str(item.get('id',''))
        parent=item.get('parent')
        if key in seen or not isinstance(parent,str):
            continue
        if parent in skipped:
            skipped[key]='parent_skipped'
            continue
        jobs=[a for a in actions if a.get('node')==key]
        if isinstance(item.get('needs'),list):
            jobs.extend(a for a in item['needs'][:8] if isinstance(a,dict) and a.get('op'))
        # Preserve late synthesis leaves that can use accepted sibling judgments.
        if not (item.get('basedOn') or item.get('reason') or jobs):
            continue
        raw=item.get('basedOn')
        refs={r for r in raw[:32] if isinstance(r,str) and r in state['proofs']
              and not state['proofs'][r].get('disputed')} if isinstance(raw,list) else set()
        work={_path(a) for a in jobs if a.get('op') not in ('gap','conclude')}
        if raw and not refs:
            skipped[key]='invalid_trigger'
        elif not jobs and not any(c.get('parent')==key for c in proposals):
            skipped[key]='no_action'
        elif work and all((parent,p) in failures for p in work):
            skipped[key]='failed_path'
        elif any(n.get('parent')==parent and refs and set(n.get('basedOn',[]))==refs
                 and (n.get('title')==item.get('title') or
                      (item.get('check') and item['check']==n.get('check') and work and work<=paths.get(k,set())))
                 for k,n in seen.items()):
            skipped[key]='duplicate'
        elif jobs and all(a.get('op') not in ('conclude','reuse','compute','gap') and
                          guidance['roundsLeft']<(3 if a.get('op')=='search' else 2) for a in jobs):
            skipped[key]='round_limit'
            if parent in nodes:
                limits.append(dict(op='gap',node=parent,text='剩余轮次不足以核对以下问题。'+str(item.get('title',''))[:180]))
        if key not in skipped:
            seen[key]=dict(item,basedOn=list(refs))
            paths[key]=work
    if not skipped:
        return packet
    state['history'][-1]['skipped']=skipped
    return dict(packet,nodes=[i for i in proposals if str(i.get('id')) not in skipped],
                actions=[a for a in actions if str(a.get('node')) not in skipped]+limits)


def visible_inputs(info):
    """Record delivered values, not links, pending ids or compact citation metadata."""
    raw={r for r,f in info.get('facts',{}).items() if 'value' in f}
    visible={}
    for key,node in info.get('nodes',{}).items():
        facts=[r for r in node.get('refs',[]) if r in raw]
        children={c['node']:stable_sha256(c) for c in info.get('childResults',{}).get(key,[])}
        if facts or children:
            visible[key]=dict(facts=facts,children=children)
    return visible


def unseen(state,key,previous,delivered,slots=()):
    # A batch supplied directly by a caller has no model input boundary.
    if delivered is None:
        return []
    fresh=[]
    for r in state['nodes'][key]['refs']:
        fact=state['proofs'][r]
        if r in previous or r in delivered or fact.get('disputed'):
            continue
        if (r in slots and fact['api']=='formula' and fact.get('inputs')
                and set(fact['inputs'].values())<=delivered):
            continue
        fresh.append(r)
    return fresh


def settled(n):
    if n.get('unreviewed') or n.get('correcting'):
        return False
    if n['adopted'] or n.get('gap'):
        return True
    # A bad submission or a waiting grandchild is not a decision.
    terminal=set(n['issues'])-{'BAD_PLAN','BAD_QUERY','BAD_FUNCTION','AWAIT_CHILD','BAD_REF','TOO_MANY_CELLS'}
    return bool(terminal and not n.get('refs') and not n.get('inherited'))


def children_of(nodes):
    children={}
    for k,n in nodes.items():
        if n.get('parent') in nodes:
            children.setdefault(n['parent'],[]).append(k)
    return children


def completed(nodes):
    """A local gap does not cancel outstanding work farther down the branch."""
    done={k for k,n in nodes.items() if settled(n)}
    for k in nodes.keys()-done:
        parent=nodes[k].get('parent')
        while parent in done:
            done.remove(parent)
            parent=nodes[parent].get('parent')
    return done


def frontier(nodes):
    children=children_of(nodes)
    done=completed(nodes)
    return [k for k in nodes if k not in done and all(c in done for c in children.get(k,()))]


def checkpoint(state):
    return {k:(tuple(n['refs']),tuple(n['adopted']),n.get('gap'),tuple(n['issues']))
            for k,n in state['nodes'].items()}


def accepted_inputs(nodes,keys):
    """Only a change to a handoff (including its limitations) invalidates a summary."""
    return stable_sha256({k:[nodes[k].get(f) for f in ('conclusion','adopted','gap','issues','missing')]
                          for k in keys})


def save_decisions(state):
    nodes=state['nodes']
    children=children_of(nodes)
    return {k:dict(text=n['conclusion'],refs=n['adopted'],
                   inputs=accepted_inputs(nodes,children.get(k,[])))
            for k,n in nodes.items() if n['adopted']}


def review_supplements(state,before,accepted,examined,delivered):
    """Keep old summaries off the active path until the new leaf has been checked."""
    nodes=state['nodes']
    saved=state.setdefault('savedSummaries',{})
    children=children_of(nodes)
    log=state['history'][-1]
    for k,n in nodes.items():
        prior=accepted.get(k)
        if prior and not n['adopted'] and 'CONFLICT' not in n['issues']:
            fresh=unseen(state,k,before[k][0],delivered)
            if fresh and not n.get('unreviewed') and not n.get('gap'):
                n['provisional']=dict(text=prior['text'],refs=prior['refs'])
                n['unreviewed']=fresh
            elif not fresh and k in children and (n.get('gap'),tuple(n['issues']))==before[k][2:]:
                saved[k]=prior
        if k in examined:
            unused=[r for r in examined[k]['unreviewed'] if r not in n['adopted']]
            decision=next((a['request'] for a in reversed(state['actions']) if a['node']==k
                           and a['round']==state['round'] and a['request'].get('op')=='conclude'),{})
            if not n['adopted'] and not n.get('gap'):
                n['unreviewed']=list(dict.fromkeys(examined[k]['unreviewed']+n.get('unreviewed',[])))
                n.setdefault('provisional',examined[k]['provisional'])
            reason=decision.get('reviewReason') or n.get('gap') or ('未说明未采纳原因' if n['adopted'] else '尚未核对')
            log.setdefault('reviews',{})[k]=dict(unused=unused,reason=str(reason)[:300] if unused else '已采纳')
    if saved:
        restore_summaries(state)


def restore_summaries(state):
    from .actions import inherited
    nodes=state['nodes']
    saved=state['savedSummaries']
    children=children_of(nodes)
    # A chain may become reusable bottom-up in the same turn.
    while saved:
        done=completed(nodes)
        ready=[k for k in saved if k not in nodes or set(children.get(k,()))<=done]
        if not ready:
            break
        for k in ready:
            prior=saved.pop(k)
            n=nodes.get(k)
            if (n and not n['adopted'] and not n.get('unreviewed') and 'CONFLICT' not in n['issues']
                    and prior['inputs']==accepted_inputs(nodes,children.get(k,[]))
                    and not any(state['proofs'][r].get('disputed') for r in prior['refs'])):
                n.update(conclusion=prior['text'],adopted=prior['refs'],inherited=inherited(state,k,prior['refs']))
                state['history'][-1].setdefault('reusedSummaries',[]).append(k)


def writing_snapshot(state,as_of=None):
    """Restrict both the writer and publication checks without changing the stored originals."""
    blocked={r for n in state['nodes'].values() for r in n.get('unreviewed',[])}
    late=set()
    for r,p in state['proofs'].items():
        day=str(p.get('versionDate') or '')[:10].replace('-','')
        if as_of and len(day)==8 and day.isdecimal() and day>as_of.replace('-',''):
            late.add(r)
        if p.get('disputed'):
            blocked.add(r)
    blocked.update(late)
    if not blocked:
        return state
    # Archived keys need not be in calculation order. Walk dependencies once.
    dependents={}
    for r,p in state['proofs'].items():
        for source in p.get('inputs',{}).values():
            dependents.setdefault(source,set()).add(r)
    pending=list(blocked)
    while pending:
        for r in dependents.get(pending.pop(),()):
            if r not in blocked:
                blocked.add(r)
                pending.append(r)
    facts={r:p for r,p in state['proofs'].items() if r not in blocked}
    nodes={}
    for k,n in state['nodes'].items():
        item=nodes[k]=dict(n)
        item.pop('provisional',None)
        item.pop('unreviewed',None)
        for field in ('refs','adopted','inherited','basedOn'):
            if field in n:
                item[field]=[r for r in n[field] if r in facts]
        if blocked.intersection(n['adopted']):
            reason='LATE' if late.intersection(n['refs']+n['adopted']) else 'UNREVIEWED'
            item.update(adopted=[],inherited=[],conclusion='',issues=list(dict.fromkeys(n['issues']+[reason])))
    return dict(state,nodes=nodes,proofs=facts)


def changes(state,before):
    """Notice new links, decisions and invalidations, including ones with no new source call."""
    nodes=state['nodes']
    results,invalidated,gaps,new_refs=[],[],[],{}
    for k,n in nodes.items():
        refs,adopted,gap,issues=before.get(k,((),(),None,()))
        if extra:=[r for r in n['refs'] if r not in refs and not state['proofs'][r].get('disputed')]:
            new_refs[k]=extra
        if n['adopted'] and set(n['adopted'])!=set(adopted):
            results.append(k)
        if adopted and not n['adopted']:
            invalidated.append(k)
        if n.get('gap')!=gap or set(n['issues'])-set(issues):
            gaps.append(k)
    ready=frontier(nodes)
    children=children_of(nodes)
    parents=[k for k in ready if k in children and (nodes[k]['refs'] or nodes[k].get('inherited'))]
    # A remaining synthesis leaf (e.g. an outlook) can now use decisions made beside it.
    # An empty new title or a repeated request alone never earns another model turn.
    integrate={}
    done=completed(nodes)
    for k in ready:
        parent=nodes[k].get('parent')
        if k in children or parent not in nodes or nodes[k]['refs'] or nodes[k].get('correcting'):
            continue
        peers=[p for p in children[parent] if p in done and nodes[p]['adopted']]
        if peers:
            integrate[k]=peers
    return dict(newEvidence=new_refs,decided=results,reopened=invalidated,gaps=gaps,integrate=integrate,
                unreviewed={k:n['unreviewed'] for k,n in nodes.items() if n.get('unreviewed')},
                conflicts=[k for k,n in nodes.items() if 'CONFLICT' in n['issues']],
                summarize=parents,ready=ready)


def repairable_references(state,agenda):
    """One focused correction per failed decision, with existing observations only."""
    attempted={k for h in state['history'] for k in h.get('changes',{}).get('repairRefs',{})}
    failed={a['node'] for a in state['actions'] if a['round']==state['round']
            and a['request'].get('op')=='conclude' and 'BAD_REF' in a['issues']}
    repairs={}
    for k in agenda['ready']:
        n=state['nodes'][k]
        if k in attempted or k not in failed or 'BAD_REF' not in n['issues'] or n.get('unreviewed'):
            continue
        available=[r for r in n['refs']+n.get('inherited',[]) if not state['proofs'][r].get('disputed')]
        if available:
            repairs[k]=list(dict.fromkeys(available))
    return repairs


def needs_review(state):
    """Don't skip a newly ready parent even if a child asked to write immediately."""
    agenda=state['agenda']
    if state.get('corrections') or agenda.get('repairRefs'):
        return True
    nodes=state['nodes']
    changed=set(agenda['decided']+agenda['gaps']+agenda['reopened'])
    parents={nodes[k].get('parent') for k in changed}
    if any(k in parents or k in changed for k in agenda['summarize']):
        return True
    if any(set(peers).intersection(agenda['decided']) for peers in agenda.get('integrate',{}).values()):
        return True
    # A supplement opened under an existing node still needs a decision.
    return any((nodes[k].get('parent') or nodes[k].get('unreviewed')) and not settled(nodes[k])
               for k in agenda['newEvidence'])


def missed_contrasts(state,guidance):
    """One last joint check for a skipped side of a demonstrated opposition."""
    nodes=state['nodes']
    missed={}
    for signal in guidance.get('signals',[]):
        if signal['driver'] not in ('opposite','diverging'):
            continue
        refs=signal['refs']
        if not all(r in guidance['facts'] and not state['proofs'][r].get('disputed') for r in refs):
            continue
        for key in guidance.get('investigation',{}).get('inspect',[]):
            n=nodes.get(key)
            if not n or n.get('gap') or not set(refs)<=set(n['refs']):
                continue
            # A calculation on this branch is a concrete investigation, not a
            # one-sided claim. Its new observations follow the normal handoff.
            if not n['adopted'] and key in state['agenda']['newEvidence']:
                continue
            if any(c.get('parent')==key and set(refs).intersection(c.get('basedOn',[]))
                   for c in nodes.values()):
                continue
            used=set(n['adopted'])
            for r in n['adopted']:
                used.update(state['proofs'][r].get('inputs',{}).values())
            half=len(refs)//2
            if not (used.intersection(refs[:half]) and used.intersection(refs[half:])):
                missed[key]=list(dict.fromkeys(missed.get(key,[])+refs))
    return missed


def stalled_tables(state,guidance):
    """After a repeated full read, close outstanding judgments in one batch."""
    covered=guidance.get('investigation',{}).get('completeTables',[])
    nodes=state['nodes']
    if not covered or not any(n['adopted'] for n in nodes.values()):
        return []
    blocked={a['node'] for a in state['actions'] if a['round']==state['round'] and a.get('reused')
             and a['request'].get('op')=='material' and a['request'].get('id') in covered}
    return [k for k in state['agenda']['ready'] if k in blocked and nodes[k].get('parent') in nodes]


def investigation(state,info):
    """Give each changed premise a turn, independently of the depth of its siblings."""
    agenda=info['agenda']
    inspect=set(agenda['newEvidence']) | set(agenda['unreviewed']) | set(agenda['conflicts'])
    inspect.update(info['childResults'])
    inspect.update(agenda['integrate'])
    inspect.update(agenda.get('finish',[]))
    attempted={a['request'].get('id') for a in state['actions'] if a['request'].get('op')=='material'
               and isinstance(a['request'].get('id'),str)}
    unresolved=agenda.get('unresolved',{})
    complete={a['request']['id'] for a in state['actions'] if a['request'].get('op')=='material'
              and a['refs'] and not a['issues'] and not a['request'].get('keywords')
              and not {'columns','startRow','endRow'}.intersection(a['request'])}
    return dict(inspect=[k for k,n in info['nodes'].items() if k in unresolved or (k in inspect and not n.get('done'))],
                unresolved=unresolved,
                completeTables=[m['id'] for m in info.get('materials',[]) if m['id'] in complete
                                and m['name'].lower().endswith(('.csv','.tsv'))],
                unreadMaterials=[m['id'] for m in info.get('materials',[]) if m['id'] not in attempted],
                canRead=info['roundsLeft']>=2,canSearch=info['roundsLeft']>=3)


def context_slice(state,info):
    """Only pending judgments get raw observations. Hand off summaries for completed children."""
    from .actions import limitations
    nodes=state['nodes']
    agenda=state.get('agenda',{})
    ready=set(frontier(nodes))
    done=completed(nodes)
    recipients=ready | {nodes[k]['parent'] for k in agenda.get('integrate',{}) if k in ready}
    for key in agenda.get('finish',[]):
        parent=nodes[key].get('parent')
        while parent in nodes:
            recipients.add(parent)
            parent=nodes[parent].get('parent')
    # The model can submit a parent in the same reply as its last children.
    # Include earlier decisions at that point, without sending the old documents.
    children=children_of(nodes)
    joint={k for k,keys in children.items() if k not in done and set(keys)<=ready|done}
    info['synthesis']={}
    for key,keys in children.items():
        if key not in joint:
            continue
        own=[r for r in nodes[key]['refs'] if not state['proofs'][r].get('disputed')]
        approved=[r for c in keys if c in done for r in nodes[c]['adopted']
                  if not state['proofs'][r].get('disputed')]
        summary=info['synthesis'][key]=dict(available=list(dict.fromkeys(own+approved)),
                                           awaiting=[c for c in keys if c not in done])
        if 'BAD_REF' in nodes[key]['issues'] and summary['available']:
            summary['selectAgain']=True
    info['agenda']=dict(agenda,ready=sorted(ready))
    info['nodes']={}
    info['childResults']={}
    raw,compact=set(),set()
    for key,n in nodes.items():
        pending=key in ready
        parent=n.get('parent')
        entry={k:n[k] for k in ('title','parent') if n.get(k)}
        if focus:=agenda.get('unresolved',{}).get(key):
            entry.update(refs=focus,conclusion=n['conclusion'],adopted=n['adopted'])
            raw.update(focus)
            compact.update(n['adopted'])
        elif pending:
            entry.update({k:n[k] for k in ('check','impact','weakens','reason','basedOn','refs','inherited') if n.get(k)})
            if n.get('unreviewed'):
                entry['provisional']=n['provisional']
                raw.update(n['unreviewed'])
                compact.update(n['provisional']['refs'])
            else:
                handed={r for c in children.get(key,()) if c in done for r in nodes[c]['adopted']}
                raw.update(r for r in n['refs'] if r not in handed)
            compact.update(n.get('basedOn',[]))
            compact.update(n.get('inherited',[]))
        elif key in done:
            entry['done']=True
        else:
            fresh=agenda.get('newEvidence',{}).get(key,[])
            if n['refs']:
                entry['refs']=n['refs']
                compact.update(n['refs'])
                raw.update(fresh)
        if key in done and (parent in recipients or parent in joint or not parent):
            result=dict(node=key,title=n['title'],conclusion=n['conclusion'],
                        adopted=n['adopted'],limitations=limitations(n))
            result.update({field:n[field] for field in ('weakens','impact') if n.get(field)})
            if parent in recipients or parent in joint:
                info['childResults'].setdefault(parent,[]).append(result)
            else:
                entry.update(result)
            if parent in recipients or not parent:
                compact.update(n['adopted'])
        info['nodes'][key]=entry
    # Keep the actual inputs visible when investigating a conflict, never as adoptable observations.
    conflicts={rid:dict(label=p['label'],period=p['period'],source=p['api'],affected=p['nodes'])
               for rid,p in state['proofs'].items() if p.get('disputed')}
    if conflicts:
        info['conflictingSources']=conflicts
    info['lastActions']=[a for a in info['lastActions'] if a['node'] in ready or a['issues']]
    leads=set(info.get('readNext',{}).get('candidates',[]))
    info['linksOnly']={k:v for k,v in info.get('linksOnly',{}).items() if k in leads}
    for key in ('comparisons','sample'):
        if key in info and not any(a['node'] in ready and a['request'].get('op')=='panel' for a in state['actions']):
            info.pop(key)
    return raw,compact-raw
