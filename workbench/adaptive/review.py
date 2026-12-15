"""The current evidence frontier, shared by the planner, progress view and executor."""


def round_limit(study):
    return min(6,max(1,study['budget']['maximumCalls']-1))


def settled(n):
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
        if k in children or parent not in nodes or nodes[k]['refs']:
            continue
        peers=[p for p in children[parent] if p in done and nodes[p]['adopted']]
        if peers:
            integrate[k]=peers
    return dict(newEvidence=new_refs,decided=results,reopened=invalidated,gaps=gaps,integrate=integrate,
                conflicts=[k for k,n in nodes.items() if 'CONFLICT' in n['issues']],
                summarize=parents,ready=ready)


def needs_review(state):
    """Don't skip a newly ready parent even if a child asked to write immediately."""
    agenda=state['agenda']
    nodes=state['nodes']
    changed=set(agenda['decided']+agenda['gaps']+agenda['reopened'])
    parents={nodes[k].get('parent') for k in changed}
    if any(k in parents or k in changed for k in agenda['summarize']):
        return True
    if any(set(peers).intersection(agenda['decided']) for peers in agenda.get('integrate',{}).values()):
        return True
    # A supplement opened under an existing node still needs a decision.
    return any(nodes[k].get('parent') and not settled(nodes[k]) for k in agenda['newEvidence'])


def context_slice(state,info):
    """Only pending judgments get raw observations. Hand off summaries for completed children."""
    from .actions import limitations
    nodes=state['nodes']
    agenda=state.get('agenda',{})
    ready=set(frontier(nodes))
    done=completed(nodes)
    recipients=ready | {nodes[k]['parent'] for k in agenda.get('integrate',{}) if k in ready}
    info['agenda']=dict(agenda,ready=sorted(ready))
    info['nodes']={}
    info['childResults']={}
    raw,compact=set(),set()
    for key,n in nodes.items():
        pending=key in ready
        parent=n.get('parent')
        entry={k:n[k] for k in ('title','parent') if n.get(k)}
        if pending:
            entry.update({k:n[k] for k in ('check','impact','weakens','reason','basedOn','refs','inherited') if n.get(k)})
            raw.update(n['refs'])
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
        if key in done and (parent in recipients or not parent):
            result=dict(node=key,title=n['title'],conclusion=n['conclusion'],
                        adopted=n['adopted'],limitations=limitations(n))
            if parent in recipients:
                info['childResults'].setdefault(parent,[]).append(result)
            else:
                entry.update(result)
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
